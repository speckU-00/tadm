"""
tadm/android_hooks.py — Android Lifecycle Integration

This module is the most Android-specific piece of TADM. It handles three
classes of Android-induced misery:

1. BACKGROUND PROCESS DEATH
   Android's Low Memory Killer (LMK) and the Termux-specific foreground
   service model mean our process can be SIGKILL'd at any moment with zero
   warning. Unlike a normal Linux SIGTERM, there is NO cleanup window.
   Strategy: write state to SQLite after every meaningful event, never rely
   on in-memory state surviving more than a few seconds.

2. WAKE LOCK MANAGEMENT
   Without a wake lock, the CPU enters deep sleep (Doze mode, introduced in
   Android 6.0) and network I/O is suspended. aria2c will stall silently —
   it won't error, it just stops writing bytes. The wake lock is acquired via
   Termux:API's `termux-wake-lock` shell command. This is a partial wake lock
   (CPU awake, screen off) which is sufficient for background downloads.
   IMPORTANT: Always pair acquire with release — leaked wake locks drain
   battery. We release in a `finally` block and also register signal handlers.

3. SCOPED STORAGE (Android 10+)
   Direct writes to /sdcard/Download via the kernel path fail with EACCES
   for processes without the MANAGE_EXTERNAL_STORAGE permission, which
   Termux doesn't have. The workaround is writing to the FUSE bridge at
   ~/storage/downloads/ — Android MediaStore manages the actual placement.
   We detect failures silently and fall back automatically.
"""

import os
import sys
import signal
import subprocess
import logging
import threading
from pathlib import Path
from typing import Optional

log = logging.getLogger("tadm.android")

# ─── Well-known Android/Termux paths ─────────────────────────────────────────

TERMUX_HOME       = Path(os.environ.get("HOME", "/data/data/com.termux/files/home"))
STORAGE_ROOT      = TERMUX_HOME / "storage"
FUSE_DOWNLOADS    = STORAGE_ROOT / "downloads"   # FUSE bridge — always works
DIRECT_DOWNLOADS  = Path("/sdcard/Download")     # Direct path — needs perms
TERMUX_PREFIX     = Path(os.environ.get("PREFIX", "/data/data/com.termux/files/usr"))

# Termux:API binary locations (may be in $PREFIX/bin or $HOME/../usr/bin)
_API_BINS = [
    TERMUX_PREFIX / "bin",
    Path("/data/data/com.termux/files/usr/bin"),
]


def _find_bin(name: str) -> Optional[str]:
    """Locate a Termux:API binary without assuming $PATH is set correctly.
    
    When TADM is launched from a background service (not an interactive shell),
    $PATH may not include Termux's bin directory. We check known locations
    explicitly rather than relying on PATH resolution.
    """
    for d in _API_BINS:
        candidate = d / name
        if candidate.exists():
            return str(candidate)
    # Last resort: let the shell find it
    return name


# ─── Storage Permission Guard ────────────────────────────────────────────────

def ensure_storage_perms():
    """
    Verify that termux-setup-storage has been run.

    This creates the ~/storage symlink tree that bridges Termux's private
    data directory to Android's shared storage via FUSE. Without it, any
    attempt to write to /sdcard/* fails with EACCES at the kernel level,
    not just a permissions error — the directory appears to exist but every
    write syscall returns -1 EACCES.

    Called once at `tadm init` and again on first download attempt.
    """
    if not STORAGE_ROOT.exists():
        print(
            "\n[TADM] ERROR: Shared storage not configured.\n"
            "       Run:  termux-setup-storage\n"
            "       Then restart TADM.\n",
            file=sys.stderr,
        )
        sys.exit(1)
    if not FUSE_DOWNLOADS.exists():
        log.warning(
            "~/storage/downloads missing — FUSE bridge may be broken. "
            "Files will be saved to ~/Downloads instead."
        )


def resolve_download_dir(preferred: Optional[str] = None) -> Path:
    """
    Return the best writable download directory given Android's constraints.

    Priority:
      1. User-specified path (if it's writable)
      2. /sdcard/Download (direct kernel path — fails on Android 10+ without MANAGE_EXTERNAL_STORAGE)
      3. ~/storage/downloads (FUSE bridge — always works in Termux)
      4. ~/Downloads (internal fallback — no external storage)

    The FUSE path (case 3) is actually what most users want: files show up
    in the standard Downloads folder in any file manager app, and TADM
    doesn't need special Android permissions.
    """
    candidates = []

    if preferred:
        candidates.append(Path(preferred).expanduser())

    candidates += [DIRECT_DOWNLOADS, FUSE_DOWNLOADS, TERMUX_HOME / "Downloads"]

    for path in candidates:
        try:
            path.mkdir(parents=True, exist_ok=True)
            # Probe write access: attempt to create and delete a temp file.
            # os.access() is unreliable on Android due to UID mapping quirks.
            probe = path / ".tadm_write_probe"
            probe.touch()
            probe.unlink()
            if path != Path(preferred or ""):
                log.warning(
                    "Falling back to %s for downloads "
                    "(preferred path not writable — likely SELinux/Scoped Storage)",
                    path,
                )
            return path
        except (PermissionError, OSError):
            log.debug("Write probe failed for %s, trying next", path)
            continue

    # Should never reach here on a functioning Termux install
    raise RuntimeError(
        "No writable download directory found. "
        "Run termux-setup-storage and try again."
    )


# ─── Wake Lock Manager ───────────────────────────────────────────────────────

class WakeLockManager:
    """
    Manages the Termux partial wake lock that keeps the CPU awake during
    active downloads.

    Architecture note:
    ─────────────────
    termux-wake-lock is a foreground process — it holds the wake lock for as
    long as it's running. We launch it as a subprocess and keep a reference.
    When we want to release the lock, we kill that subprocess and run
    termux-wake-unlock.

    Why not just run termux-wake-lock && termux-wake-unlock?
    Because if Android SIGKILL's our parent process, a subprocess that was
    started with Popen() will also be killed (they share the same process
    group in Termux's non-daemon execution model). This means wake locks
    auto-release on process death — which is the correct behavior.
    We do NOT use nohup or setsid for the wake-lock subprocess specifically
    because we WANT it to die with us.

    Thread safety:
    ─────────────
    The _lock threading.Lock() prevents double-acquire from the clipboard
    monitor and main download loop racing to acquire simultaneously.
    """

    def __init__(self):
        self._proc: Optional[subprocess.Popen] = None
        self._lock = threading.Lock()
        self._acquired = False
        self._wake_lock_bin  = _find_bin("termux-wake-lock")
        self._wake_unlock_bin = _find_bin("termux-wake-unlock")
        self._notify_bin = _find_bin("termux-notification")
        self._toast_bin  = _find_bin("termux-toast")

        # Register cleanup on all signals Android might send us.
        # SIGTERM  — clean shutdown requested by user/shell
        # SIGINT   — Ctrl+C in interactive session
        # SIGHUP   — terminal closed (Termux session swiped away)
        # SIGKILL cannot be caught — but the subprocess death handles that.
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(sig, self._signal_handler)

    def acquire(self):
        """
        Acquire a CPU partial wake lock.

        Called when the first download starts. Idempotent — multiple calls
        are safe and will not stack wake locks.

        On Android 12+ with aggressive battery optimization, even with a
        wake lock held, some OEMs (Samsung, Xiaomi) may throttle network
        I/O. The only workaround is advising users to add Termux to the
        battery optimization exemption list. We print a one-time advisory.
        """
        with self._lock:
            if self._acquired:
                log.debug("Wake lock already held — skipping re-acquire")
                return

            try:
                # Launch termux-wake-lock as a long-running subprocess.
                # stdout/stderr suppressed — it produces no useful output.
                self._proc = subprocess.Popen(
                    [self._wake_lock_bin],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                self._acquired = True
                log.info("⚡ Wake lock acquired (pid=%d)", self._proc.pid)
                self._toast("TADM: download active, wake lock held")

            except FileNotFoundError:
                # termux-wake-lock not found — Termux:API package not installed
                log.warning(
                    "termux-wake-lock not found. "
                    "Install Termux:API: pkg install termux-api\n"
                    "Downloads will continue but may stall in Doze mode."
                )
            except Exception as e:
                log.error("Failed to acquire wake lock: %s", e)

    def release(self):
        """
        Release the wake lock.

        Called when the download queue becomes empty or TADM shuts down.
        We run termux-wake-unlock explicitly in addition to killing the
        subprocess, because on some Android versions the wake lock is tracked
        by name in PowerManager and survives subprocess death briefly.
        """
        with self._lock:
            if not self._acquired:
                return

            try:
                if self._proc and self._proc.poll() is None:
                    self._proc.terminate()
                    self._proc.wait(timeout=3)

                subprocess.run(
                    [self._wake_unlock_bin],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5,
                )
                self._acquired = False
                log.info("💤 Wake lock released")
                self._toast("TADM: queue idle, wake lock released")

            except subprocess.TimeoutExpired:
                log.warning("Wake unlock timed out — forcing kill")
                if self._proc:
                    self._proc.kill()
            except FileNotFoundError:
                pass  # termux-wake-unlock not available — nothing to do
            except Exception as e:
                log.error("Failed to release wake lock: %s", e)

    def is_held(self) -> bool:
        return self._acquired

    def notify(self, title: str, message: str, ongoing: bool = False):
        """
        Post a Termux notification. Used for download completion and errors.

        ongoing=True produces a persistent notification (like a download
        progress bar) that the user must manually dismiss. Use sparingly —
        Android 13+ may prompt users to disable notification permission if
        we spam them.
        """
        try:
            cmd = [
                self._notify_bin,
                "--title", title,
                "--content", message,
                "--id", "tadm_main",
            ]
            if ongoing:
                cmd += ["--ongoing"]
            subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception as e:
            log.debug("Notification failed: %s", e)

    def _toast(self, message: str):
        """Short pop-up toast — non-blocking, fire-and-forget."""
        try:
            subprocess.Popen(
                [self._toast_bin, message],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception:
            pass  # Toast is cosmetic — never raise on failure

    def _signal_handler(self, signum, frame):
        """
        Graceful shutdown on SIGTERM/SIGINT/SIGHUP.

        Note: SIGKILL cannot be intercepted. When Android's Activity Manager
        sends SIGKILL (which it does under memory pressure without warning),
        this handler never runs. That's why every state mutation writes to
        SQLite immediately — we cannot rely on this cleanup path.
        """
        sig_names = {signal.SIGTERM: "SIGTERM", signal.SIGINT: "SIGINT", signal.SIGHUP: "SIGHUP"}
        log.info("Received %s — releasing wake lock and exiting cleanly", sig_names.get(signum, signum))
        self.release()
        sys.exit(0)


# ─── Schedule / Sleep Timer ──────────────────────────────────────────────────

class ScheduleTimer:
    """
    Implements `tadm schedule --when=HH:MM` — defers queue processing
    until a wall-clock time, then wakes up and acquires the wake lock.

    This is useful for:
    - Scheduling large downloads for off-peak hours (less cellular congestion)
    - Avoiding downloads during the day when the phone is needed for calls
    - Combining with `--when=idle` (network idle detection, future feature)

    During the sleep period, TADM holds NO wake lock — the phone can enter
    Doze mode freely. The wake lock is acquired only when the timer fires.
    """

    def __init__(self, wake_lock: WakeLockManager):
        self.wake_lock = wake_lock

    def sleep_until(self, target_time_str: str):
        """
        Sleep until HH:MM (24h format), then fire.

        Uses a polling loop with 30-second intervals rather than a single
        long sleep(), because Android's AlarmManager can reset the system
        clock, and a long time.sleep() may wake early or late after Doze.
        """
        import datetime

        h, m = map(int, target_time_str.split(":"))
        log.info("TADM scheduled — will start downloads at %02d:%02d", h, m)
        print(f"[TADM] Sleeping until {h:02d}:{m:02d}. Press Ctrl+C to cancel.")

        import time
        while True:
            now = datetime.datetime.now()
            target = now.replace(hour=h, minute=m, second=0, microsecond=0)
            if target <= now:
                # Target time already passed today — schedule for tomorrow
                target += datetime.timedelta(days=1)

            remaining = (target - now).total_seconds()
            if remaining <= 30:
                log.info("Schedule timer fired — activating download queue")
                self.wake_lock.acquire()
                return

            time.sleep(min(remaining - 15, 30))
