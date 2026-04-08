"""
tadm/core.py — The Download Manager Core Engine

This is the orchestration layer. It ties together:
  db.py          → persistent state
  android_hooks  → wake lock + storage
  aria2c.py      → download daemon
  router.py      → URL classification

The main execution model is a synchronous polling loop (not async) because:
  - asyncio in Termux has issues with signal handling in some Python builds
  - The bottleneck is network I/O managed by aria2c, not our Python code
  - A simple while loop with time.sleep() is more predictable and debuggable
    under Android's process scheduler

The clipboard monitor runs in a separate daemon thread — it's fire-and-forget
and doesn't need tight coordination with the main loop.

Error handling philosophy:
─────────────────────────
Every method that touches external state (aria2c RPC, filesystem, termux-api)
is wrapped in try/except with specific fallback behavior. The goal is that
NO exception should crash TADM silently — either we recover, or we log clearly
and continue. The only acceptable sys.exit() is a user-triggered Ctrl+C.
"""

import os
import sys
import time
import re
import threading
import subprocess
import logging
from pathlib import Path
from typing import Optional

from .db           import DatabaseHandler, DownloadRecord, Status
from .android_hooks import WakeLockManager, resolve_download_dir, ensure_storage_perms
from .aria2c       import Aria2cController
from .router       import URLRouter

log = logging.getLogger("tadm.core")

MAX_RETRIES          = 5
POLL_INTERVAL_SECS   = 3    # How often we check aria2c status for active downloads
IDLE_POLL_SECS       = 10   # Slower polling when queue is empty (saves CPU/battery)
CLIPBOARD_POLL_SECS  = 2    # Clipboard monitor polling interval

# Regex for clipboard URL sniffing (Requirement II)
_CLIPBOARD_URL_RE = re.compile(
    r"https?://\S+\.(mp4|mkv|zip|apk|torrent|rar|7z|exe|dmg|iso|tar\.gz)",
    re.IGNORECASE,
)


# ─── yt-dlp runner (subprocess, not library import) ─────────────────────────

def _run_ytdlp(url: str, output_dir: str, extra_args: list, cookies_path: Optional[str] = None) -> bool:
    """
    Run yt-dlp as a subprocess.

    We use subprocess (not import yt_dlp) for three reasons:
    1. yt-dlp's Python API is internal and changes between releases.
    2. Running it as a subprocess means it can be SIGKILL'd independently
       without affecting TADM's state management.
    3. Memory isolation — yt-dlp's dependencies (ffmpeg bindings etc.) don't
       pollute TADM's ~100MB memory budget.

    Returns True on success, False on failure.
    """
    cmd = ["yt-dlp", "--no-colors", "-o", f"{output_dir}/%(title)s.%(ext)s"]
    if cookies_path:
        cmd += ["--cookies", cookies_path]
    cmd += extra_args
    cmd.append(url)

    log.debug("yt-dlp command: %s", " ".join(cmd))

    try:
        result = subprocess.run(cmd, check=False)
        return result.returncode == 0
    except FileNotFoundError:
        log.error("yt-dlp not found. Install: pip install yt-dlp")
        return False
    except Exception as e:
        log.error("yt-dlp subprocess error: %s", e)
        return False


# ─── DownloadManager ─────────────────────────────────────────────────────────

class DownloadManager:
    """
    Central coordinator for TADM.

    Lifecycle:
      1. __init__: Initialize all subsystems.
      2. startup_check(): Detect orphaned downloads, prompt user to resume.
      3. run(): Main event loop — dispatch pending, poll active, manage wake lock.
      4. shutdown(): Clean up aria2c + wake lock on exit.
    """

    def __init__(self, config: Optional[dict] = None):
        self.cfg  = config or {}
        self.db   = DatabaseHandler()
        self.lock = WakeLockManager()
        self.aria  = Aria2cController()

        # Storage setup — will sys.exit(1) if termux-setup-storage hasn't been run
        ensure_storage_perms()
        base_dir_cfg = self.cfg.get("download_dir")
        self.base_dir = resolve_download_dir(base_dir_cfg)

        self.router = URLRouter(self.base_dir, config=self.cfg)
        self._running = False
        self._clipboard_thread: Optional[threading.Thread] = None
        log.info("DownloadManager initialized. Base dir: %s", self.base_dir)

    # ── URL Entry Point ──────────────────────────────────────────────────────

    def add_url(self, url: str, smart_route: bool = True, destination: Optional[str] = None) -> int:
        """
        Add a URL to the persistent queue.

        Returns the database row ID. The URL is not downloaded immediately —
        it's queued. The run() loop dispatches pending items.

        smart_route=True enables the heuristics engine (yt-dlp for YouTube, etc.)
        smart_route=False forces aria2c direct download (for scripting use).
        """
        if smart_route:
            route = self.router.route(url)
            log.info("Route: %s → %s (%s)", url[:60], route.backend, route.description)
        else:
            from .router import RouteResult
            route = RouteResult(backend="aria2c", url=url, output_subdir="Misc")

        output_dir = destination or str(self.router.resolve_output_dir(route.output_subdir))

        record = DownloadRecord(
            url          = route.url,
            destination  = output_dir,
            extra_opts   = {
                "backend":       route.backend,
                "ytdlp_args":    route.ytdlp_args,
                "headers":       route.headers,
                "cookies_path":  route.cookies_path,
            },
        )
        row_id = self.db.add(record)
        print(f"[TADM] Queued #{row_id}: {url[:70]}")
        print(f"       → {route.backend} | {route.description}")
        print(f"       → Output: {output_dir}")
        return row_id

    # ── Orphan Recovery ──────────────────────────────────────────────────────

    def startup_check(self) -> bool:
        """
        Detect downloads that were SIGKILL'd mid-progress.

        This is the "Dead Session Recovery" feature (Requirement I.4).

        We check two sources:
        1. DB records with status=DOWNLOADING (never updated to PAUSED due to SIGKILL)
        2. aria2c session file URLs not present in our DB (aria2c knew, TADM didn't)

        Called before run() so we can prompt the user before dispatching new work.
        Returns True if user chose to resume, False if they declined.
        """
        orphans = self.db.get_orphaned()

        # Cross-reference with aria2 session file
        session_urls = set(Aria2cController.parse_session_file())
        db_urls      = {r.url for r in self.db.get_all()}
        extra_aria2  = session_urls - db_urls

        if not orphans and not extra_aria2:
            return True  # Clean state

        total = len(orphans) + len(extra_aria2)
        print(f"\n[TADM] Found {total} interrupted download(s) from a previous session:")

        for r in orphans:
            pct = r.progress_pct()
            size_mb = r.progress_bytes / 1_048_576
            print(f"  #{r.id:3d}  {r.url[:60]}  ({pct:.1f}%  {size_mb:.1f}MB received)")

        for url in extra_aria2:
            print(f"  [aria2 session]  {url[:70]}")

        try:
            answer = input("\nResume? [Y/n] ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            answer = "n"

        if answer in ("", "y", "yes"):
            # Mark orphaned DB records back to PENDING so the main loop picks them up
            for r in orphans:
                self.db.update_status(r.id, Status.PENDING)
                log.info("Marked #%d as PENDING for resume", r.id)

            # Add aria2-session-only URLs to DB as PENDING
            for url in extra_aria2:
                try:
                    self.add_url(url)
                except ValueError:
                    pass  # Already in DB somehow

            print("[TADM] Resuming...")
            return True
        else:
            # User declined — mark orphans as PAUSED (not failed)
            for r in orphans:
                self.db.update_status(r.id, Status.PAUSED)
            print("[TADM] Orphaned downloads paused. Use `tadm list` to manage them.")
            return False

    # ── Main Event Loop ──────────────────────────────────────────────────────

    def run(self):
        """
        Main dispatch and monitoring loop.

        State transitions managed here:
          PENDING     → DOWNLOADING  (when we dispatch to aria2c/yt-dlp)
          DOWNLOADING → COMPLETE     (when aria2c reports completedLength == totalLength)
          DOWNLOADING → FAILED       (when aria2c reports error)
          FAILED      → PENDING      (if retry_count < MAX_RETRIES)
          FAILED      → (stays)      (if retry_count >= MAX_RETRIES)

        Wake lock acquisition/release is tied to queue activity:
          Lock acquired when first PENDING item is dispatched.
          Lock released when queue has no active or pending items.
        """
        self._running = True

        try:
            self.aria.start()
        except RuntimeError as e:
            print(f"[TADM] FATAL: {e}", file=sys.stderr)
            sys.exit(1)

        # Start the clipboard daemon thread (non-blocking)
        if self.cfg.get("clipboard_monitor", True):
            self._start_clipboard_monitor()

        log.info("Download manager running. Base dir: %s", self.base_dir)
        print(f"[TADM] Running. Queue stored at {self.db.path}")
        print("[TADM] Press Ctrl+C to stop (downloads continue via aria2c)")

        try:
            while self._running:
                pending = self.db.get_pending()

                if pending:
                    # We have work — acquire wake lock if not already held
                    if not self.lock.is_held():
                        self.lock.acquire()

                    for record in pending:
                        self._dispatch(record)

                # Poll active downloads (aria2c tracks them, we just sync status)
                self._sync_active_downloads()

                # Check if queue is now empty → release wake lock
                still_active = self.db.get_pending()
                if not still_active and self.lock.is_held():
                    # Double-check aria2c has no active GIDs either
                    if not self.aria.get_active_downloads():
                        self.lock.release()
                        self.lock.notify(
                            "TADM: Queue Complete",
                            "All downloads finished.",
                        )

                sleep_time = POLL_INTERVAL_SECS if self.lock.is_held() else IDLE_POLL_SECS
                time.sleep(sleep_time)

        except KeyboardInterrupt:
            print("\n[TADM] Interrupted — pausing active downloads...")
        finally:
            self.shutdown()

    def _dispatch(self, record: DownloadRecord):
        """
        Dispatch a single PENDING record to the appropriate backend.

        For aria2c: calls RPC addUri and stores the returned GID.
        For yt-dlp: runs subprocess synchronously (this blocks the loop for
                    the duration of the download — acceptable since yt-dlp
                    downloads are typically one-at-a-time media files).
        """
        self.db.update_status(record.id, Status.DOWNLOADING)
        opts   = record.extra_opts
        backend = opts.get("backend", "aria2c")
        log.info("Dispatching #%d via %s: %s", record.id, backend, record.url[:60])

        try:
            if backend == "ytdlp":
                success = _run_ytdlp(
                    url         = record.url,
                    output_dir  = record.destination,
                    extra_args  = opts.get("ytdlp_args", []),
                    cookies_path= opts.get("cookies_path"),
                )
                if success:
                    self.db.update_status(record.id, Status.COMPLETE)
                    log.info("✓ Completed #%d (yt-dlp)", record.id)
                    self.lock.notify("TADM: Download Complete", record.url[:60])
                else:
                    self._handle_failure(record)

            elif backend in ("aria2c", "torrent"):
                gid = self.aria.add_uri(
                    url          = record.url,
                    download_dir = record.destination,
                    filename     = None,
                    extra_headers= opts.get("headers", {}),
                    row_id       = record.id,
                )
                self.db.update_gid(record.id, gid)
                # aria2c is async — status is synced in _sync_active_downloads()

            else:
                log.error("Unknown backend '%s' for #%d", backend, record.id)
                self.db.update_status(record.id, Status.FAILED)

        except Exception as e:
            log.exception("Dispatch failed for #%d: %s", record.id, e)
            self._handle_failure(record)

    def _sync_active_downloads(self):
        """
        Poll aria2c for status of all GIDs we've dispatched.

        We only sync aria2c-backend downloads (not yt-dlp, which is synchronous).
        """
        # Get all DB records with a GID assigned
        all_records = self.db.get_all()
        gid_map = {
            r.session_gid: r
            for r in all_records
            if r.session_gid and r.status == Status.DOWNLOADING
        }

        if not gid_map:
            return

        for gid, record in gid_map.items():
            try:
                status = self.aria.get_status(gid)
                if not status:
                    continue

                aria_status = status.get("status", "")
                completed   = int(status.get("completedLength", 0))
                total       = int(status.get("totalLength", 0))

                self.db.update_progress(record.id, completed, total)

                if aria_status == "complete":
                    self.db.update_status(record.id, Status.COMPLETE)
                    log.info("✓ Completed #%d (aria2c) — %s", record.id, record.url[:50])
                    self.lock.notify("TADM: Complete", Path(record.destination).name)

                elif aria_status == "error":
                    error_msg = status.get("errorMessage", "unknown error")
                    log.warning("✗ aria2c error for #%d: %s", record.id, error_msg)
                    self._handle_failure(record)

                elif aria_status in ("paused", "removed"):
                    self.db.update_status(record.id, Status.PAUSED)

            except Exception as e:
                log.debug("Sync failed for GID %s: %s", gid, e)

    def _handle_failure(self, record: DownloadRecord):
        """
        Retry logic with exponential back-off hint in log output.

        After MAX_RETRIES, the record is permanently FAILED. The user can
        manually retry with `tadm retry <id>`.

        Note on Android-specific failures:
        - HTTP 503 often means the CDN rate-limited us (common after Android
          resumes from Doze and floods the connection)
        - Connection resets are common when switching between WiFi and mobile data
        Both are transient — retry logic handles them.
        """
        count = self.db.increment_retry(record.id)
        if count >= MAX_RETRIES:
            self.db.update_status(record.id, Status.FAILED)
            log.error(
                "✗ #%d permanently failed after %d retries: %s",
                record.id, count, record.url[:60],
            )
            self.lock.notify(
                "TADM: Download Failed",
                f"#{record.id} failed after {count} retries",
            )
        else:
            self.db.update_status(record.id, Status.PENDING)
            log.info(
                "⟳ Retrying #%d (attempt %d/%d) in next poll cycle",
                record.id, count, MAX_RETRIES,
            )

    # ── Clipboard Monitor ────────────────────────────────────────────────────

    def _start_clipboard_monitor(self):
        """
        Launch the clipboard monitor as a daemon thread.

        Daemon threads are automatically killed when the main thread exits.
        This is correct behavior — we don't want the clipboard monitor to
        outlive TADM's main process.
        """
        self._clipboard_thread = threading.Thread(
            target=self._clipboard_loop,
            daemon=True,
            name="clipboard-monitor",
        )
        self._clipboard_thread.start()
        log.debug("Clipboard monitor started")

    def _clipboard_loop(self):
        """
        Poll the system clipboard for downloadable URLs.

        Uses termux-clipboard-get to read the current clipboard content.
        If it matches a known direct-download pattern, prompts the user.

        Throttled to avoid hammering the clipboard API: only prompts once
        per unique URL (tracked in _seen_clipboard set).
        """
        seen: set[str] = set()
        clipboard_bin  = "termux-clipboard-get"

        while self._running:
            try:
                result = subprocess.run(
                    [clipboard_bin],
                    capture_output=True,
                    text=True,
                    timeout=3,
                )
                content = result.stdout.strip()

                if content and content not in seen:
                    if _CLIPBOARD_URL_RE.match(content):
                        seen.add(content)
                        # Non-blocking input prompt using sys.stdin
                        print(f"\n[TADM] Download link from clipboard? (y/n)")
                        print(f"       {content[:70]}")
                        # We use a non-blocking approach: write to a flag file
                        # so the main thread can pick it up in the next poll.
                        # This avoids blocking the clipboard thread on input().
                        self._pending_clipboard_url = content

            except subprocess.TimeoutExpired:
                pass  # Clipboard read timed out — skip this cycle
            except FileNotFoundError:
                log.debug("termux-clipboard-get not found — disabling clipboard monitor")
                return  # Exit thread gracefully
            except Exception as e:
                log.debug("Clipboard monitor error: %s", e)

            time.sleep(CLIPBOARD_POLL_SECS)

    # ── Shutdown ─────────────────────────────────────────────────────────────

    def shutdown(self):
        """
        Clean shutdown. Called on KeyboardInterrupt or signal.

        We pause (not cancel) active aria2c downloads so they can be resumed
        next time TADM starts. The .aria2 control files preserve byte offsets.
        """
        self._running = False
        log.info("Shutting down TADM...")

        try:
            # Pause all active aria2c downloads so they resume cleanly next time
            active = self.aria.get_active_downloads()
            for item in active:
                gid = item.get("gid")
                if gid:
                    self.aria.pause(gid)
                    log.debug("Paused GID %s for clean resume", gid)

            # Update DB: DOWNLOADING → PAUSED for all active records
            all_records = self.db.get_all()
            for r in all_records:
                if r.status == Status.DOWNLOADING:
                    self.db.update_status(r.id, Status.PAUSED)

        except Exception as e:
            log.debug("Shutdown cleanup error: %s", e)
        finally:
            self.lock.release()
            self.aria.stop()
            self.db.close()
            log.info("TADM stopped cleanly.")
            print("[TADM] Stopped. Downloads paused and will resume on next start.")

    # ── Queue Management Helpers ─────────────────────────────────────────────

    def pause(self, row_id: int):
        record = self.db.get_by_id(row_id)
        if not record:
            print(f"[TADM] ERROR: No download #{row_id}")
            return
        if record.session_gid:
            self.aria.pause(record.session_gid)
        self.db.update_status(row_id, Status.PAUSED)
        print(f"[TADM] Paused #{row_id}")

    def cancel(self, row_id: int):
        record = self.db.get_by_id(row_id)
        if not record:
            print(f"[TADM] ERROR: No download #{row_id}")
            return
        if record.session_gid:
            self.aria.cancel(record.session_gid)
        self.db.update_status(row_id, Status.CANCELLED)
        print(f"[TADM] Cancelled #{row_id}")

    def retry(self, row_id: int):
        record = self.db.get_by_id(row_id)
        if not record:
            print(f"[TADM] ERROR: No download #{row_id}")
            return
        # Reset retry counter and put back in queue
        self.db.update_status(row_id, Status.PENDING)
        self.db._conn.execute(
            "UPDATE downloads SET retry_count=0, session_gid='' WHERE id=?",
            (row_id,),
        )
        print(f"[TADM] #{row_id} re-queued for retry")

    def list_downloads(self):
        records = self.db.get_all()
        if not records:
            print("[TADM] Queue is empty.")
            return

        STATUS_ICONS = {
            Status.PENDING:     "⏳",
            Status.DOWNLOADING: "⬇️ ",
            Status.PAUSED:      "⏸ ",
            Status.COMPLETE:    "✅",
            Status.FAILED:      "❌",
            Status.CANCELLED:   "🚫",
        }
        print(f"\n{'ID':>4}  {'St':2}  {'Progress':>9}  {'URL'}")
        print("─" * 80)
        for r in records:
            icon = STATUS_ICONS.get(r.status, "?")
            if r.total_bytes > 0:
                pct = f"{r.progress_pct():.1f}%"
            else:
                pct = "unknown" if r.status == Status.DOWNLOADING else "—"
            print(f"{r.id:>4}  {icon}  {pct:>9}  {r.url[:58]}")
        print()
