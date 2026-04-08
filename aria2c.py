"""
tadm/aria2c.py — Aria2c RPC Controller

Why RPC instead of CLI invocations?
─────────────────────────────────────
Running aria2c as a subprocess per download (aria2c <url>) is simple but
fragile in Android's environment:

1. Each subprocess can be individually SIGKILL'd by the OOM killer.
2. There's no way to pause/resume without killing and re-launching.
3. Concurrent downloads require complex PID management.

Instead, we launch a single aria2c daemon with --enable-rpc and control
it entirely through JSON-RPC over localhost. This is aria2c's intended
architecture for use with GUI front-ends (like webui-aria2). TADM is
essentially a CLI front-end with Android-specific glue.

RPC Security:
─────────────
We bind to 127.0.0.1 (loopback only) and generate a random RPC secret
at init time. This prevents other apps on the device from issuing commands
to our aria2c daemon. On a rooted device this is still a trust boundary
(root can sniff loopback), but for stock Termux it's sufficient.

Session Persistence:
────────────────────
aria2c's --save-session flag writes all active/paused/waiting downloads to
a session file every N seconds. On TADM restart, we feed this file back
with --input-file. This is our primary recovery mechanism for SIGKILL'd
sessions — aria2c will resume from byte offsets stored in .aria2 control
files alongside the partial downloads.
"""

import os
import json
import time
import secrets
import logging
import subprocess
import urllib.request
import urllib.error
from pathlib import Path
from typing import Optional, Any

log = logging.getLogger("tadm.aria2c")

# ─── Paths ───────────────────────────────────────────────────────────────────

TADM_CONFIG_DIR = Path.home() / ".config" / "tadm"
ARIA2_SESSION   = TADM_CONFIG_DIR / "aria2.session"
ARIA2_LOG       = TADM_CONFIG_DIR / "aria2.log"
ARIA2_CONF      = TADM_CONFIG_DIR / "aria2.conf"

RPC_HOST = "127.0.0.1"
RPC_PORT = 6800


# ─── Aria2c Controller ───────────────────────────────────────────────────────

class Aria2cController:
    """
    Manages the aria2c daemon lifecycle and provides a typed interface
    over its JSON-RPC API.

    RPC method reference: https://aria2.github.io/manual/en/html/aria2c.html#rpc-interface
    The full API is ~40 methods; we implement the subset TADM needs.
    """

    def __init__(self, rpc_secret: Optional[str] = None, port: int = RPC_PORT):
        self.port = port
        self.rpc_url = f"http://{RPC_HOST}:{port}/jsonrpc"
        self._secret = rpc_secret or self._load_or_create_secret()
        self._auth   = f"token:{self._secret}"
        self._proc: Optional[subprocess.Popen] = None

    # ── Daemon Lifecycle ─────────────────────────────────────────────────────

    def start(self):
        """
        Launch aria2c as a background daemon.

        Key flags explained:
        --save-session-interval=5       Write session file every 5 seconds.
                                        This is our SIGKILL recovery window.
        --input-file                    Resume from previous session on startup.
                                        aria2c skips entries that are already
                                        complete (has .aria2 control file = done).
        --continue=true                 Enable HTTP range requests for resuming
                                        partial downloads. Not all servers support
                                        Accept-Ranges, but aria2c falls back
                                        gracefully.
        --max-concurrent-downloads=3    Don't hammer the connection. Enough for
                                        typical mobile bandwidth (50-100 Mbps).
        --split=4                       4 connections per file for segmented HTTP
                                        download. Effectively 4x speedup on
                                        servers that support it.
        --min-split-size=5M             Don't split files smaller than 5MB —
                                        splitting tiny files wastes handshake
                                        overhead.
        --retry-wait=10                 Wait 10s between retries — prevents
                                        hammering a server after network drops
                                        (common on mobile connections).
        --max-tries=0                   Unlimited retries — TADM handles the
                                        retry cap logic in db.py (max 5 per entry).
        --auto-file-renaming=false      Don't silently rename files if they
                                        already exist. We want to know about
                                        collisions.
        --daemon=false                  Keep aria2c in the foreground as a child
                                        process of TADM. If TADM dies, aria2c
                                        dies too — preventing zombie aria2c
                                        instances from persisting across Termux
                                        restarts and consuming resources.
        """
        if self.is_running():
            log.debug("aria2c already running on port %d", self.port)
            return

        TADM_CONFIG_DIR.mkdir(parents=True, exist_ok=True)

        cmd = [
            "aria2c",
            f"--enable-rpc=true",
            f"--rpc-listen-port={self.port}",
            f"--rpc-listen-all=false",          # Loopback only — security
            f"--rpc-secret={self._secret}",
            f"--save-session={ARIA2_SESSION}",
            f"--save-session-interval=5",
            f"--log={ARIA2_LOG}",
            f"--log-level=warn",
            "--continue=true",
            "--max-concurrent-downloads=3",
            "--split=4",
            "--min-split-size=5M",
            "--retry-wait=10",
            "--max-tries=0",
            "--auto-file-renaming=false",
            "--daemon=false",                   # Stay as our child process
            "--quiet=true",
        ]

        # Resume from previous session if one exists
        if ARIA2_SESSION.exists() and ARIA2_SESSION.stat().st_size > 0:
            cmd.append(f"--input-file={ARIA2_SESSION}")
            log.info("Loading previous aria2 session from %s", ARIA2_SESSION)

        try:
            self._proc = subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            log.info("aria2c started (pid=%d, rpc_port=%d)", self._proc.pid, self.port)

            # Give the daemon time to bind its RPC port
            self._wait_for_rpc(timeout=10)

        except FileNotFoundError:
            raise RuntimeError(
                "aria2c not found. Install it: pkg install aria2"
            )

    def stop(self):
        """Gracefully shut down aria2c via RPC, then SIGTERM the process."""
        try:
            self._rpc("aria2.shutdown")
        except Exception:
            pass  # RPC may be unreachable if aria2c already died

        if self._proc and self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                log.warning("aria2c didn't stop cleanly — sending SIGKILL")
                self._proc.kill()

    def is_running(self) -> bool:
        if self._proc is None:
            return False
        if self._proc.poll() is not None:
            return False  # Process exited
        # Verify RPC is actually responding
        try:
            self._rpc("aria2.getVersion")
            return True
        except Exception:
            return False

    # ── Download Control ─────────────────────────────────────────────────────

    def add_uri(
        self,
        url: str,
        download_dir: str,
        filename: Optional[str] = None,
        extra_headers: Optional[dict] = None,
        row_id: Optional[int] = None,
    ) -> str:
        """
        Queue a URL in aria2c. Returns the GID (Global ID) assigned by aria2c.

        The GID is a 16-hex-digit string that uniquely identifies this download
        within the aria2c session. We store it in SQLite so we can issue
        pause/cancel/status commands later, even after TADM restarts (as long
        as aria2c is still running with the same session).
        """
        options: dict[str, Any] = {
            "dir": download_dir,
            "continue": "true",
        }
        if filename:
            options["out"] = filename

        # HTTP headers (e.g., cookies, custom User-Agent for sites that
        # block default aria2c UA)
        if extra_headers:
            header_list = [f"{k}: {v}" for k, v in extra_headers.items()]
            options["header"] = header_list

        result = self._rpc("aria2.addUri", [[url], options])
        gid = result
        log.info("aria2c GID %s assigned for URL: %s", gid, url[:80])
        return gid

    def pause(self, gid: str):
        """Pause a specific download. The .aria2 control file is preserved."""
        self._rpc("aria2.pause", [gid])

    def resume(self, gid: str):
        self._rpc("aria2.unpause", [gid])

    def cancel(self, gid: str):
        """
        Cancel and remove a download. Deletes the .aria2 control file.
        The partial download file is left on disk — user must delete manually.
        """
        try:
            self._rpc("aria2.remove", [gid])
        except Exception:
            # If aria2c doesn't know about this GID (e.g., after a restart),
            # try forceRemove which bypasses active-download checks
            try:
                self._rpc("aria2.forceRemove", [gid])
            except Exception as e:
                log.debug("cancel failed for GID %s: %s", gid, e)

    def get_status(self, gid: str) -> dict:
        """
        Fetch detailed status for a GID.
        Returns a dict with keys: status, completedLength, totalLength,
        downloadSpeed, errorCode, errorMessage, files.
        """
        try:
            return self._rpc("aria2.tellStatus", [gid])
        except Exception as e:
            log.debug("tellStatus failed for GID %s: %s", gid, e)
            return {}

    def get_active_downloads(self) -> list[dict]:
        """Returns status dicts for all currently downloading GIDs."""
        try:
            return self._rpc("aria2.tellActive") or []
        except Exception:
            return []

    def get_global_stats(self) -> dict:
        """Overall speed stats — useful for deciding when to release wake lock."""
        try:
            return self._rpc("aria2.getGlobalStat") or {}
        except Exception:
            return {}

    # ── RPC Transport ────────────────────────────────────────────────────────

    def _rpc(self, method: str, params: Optional[list] = None) -> Any:
        """
        Execute a JSON-RPC 2.0 call against aria2c.

        We use urllib instead of requests to avoid external dependencies
        and stay within the memory budget. The JSON-RPC spec requires
        the secret token as the first element of the params array,
        prefixed with "token:".
        """
        payload = {
            "jsonrpc": "2.0",
            "id":      "tadm",
            "method":  method,
            "params":  [self._auth] + (params or []),
        }
        data = json.dumps(payload).encode("utf-8")
        req  = urllib.request.Request(
            self.rpc_url,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                result = json.loads(resp.read())
        except urllib.error.URLError as e:
            raise ConnectionError(f"aria2c RPC unreachable at {self.rpc_url}: {e}")

        if "error" in result:
            raise RuntimeError(f"aria2c RPC error: {result['error']}")

        return result.get("result")

    def _wait_for_rpc(self, timeout: int = 10):
        """Poll until aria2c's RPC port is accepting connections."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                self._rpc("aria2.getVersion")
                return
            except ConnectionError:
                time.sleep(0.3)
        raise RuntimeError(
            f"aria2c RPC did not become available within {timeout}s. "
            f"Check {ARIA2_LOG} for errors."
        )

    # ── Session File Parser ──────────────────────────────────────────────────

    @staticmethod
    def parse_session_file(path: Path = ARIA2_SESSION) -> list[str]:
        """
        Parse the aria2.session file to extract URLs of in-progress downloads.

        The session file is a text file in aria2 input format:
          https://example.com/file.zip
           out=file.zip
           dir=/sdcard/Download

        This is used at startup to detect orphaned downloads that aria2c
        knows about but TADM's DB might have as status=DOWNLOADING after
        a SIGKILL. We cross-reference with the DB to present the resume prompt.
        """
        if not path.exists():
            return []

        urls = []
        try:
            for line in path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line.startswith("http://") or line.startswith("https://") \
                        or line.startswith("magnet:"):
                    urls.append(line)
        except Exception as e:
            log.warning("Could not parse session file: %s", e)
        return urls

    # ── Helpers ──────────────────────────────────────────────────────────────

    @staticmethod
    def _load_or_create_secret() -> str:
        secret_file = TADM_CONFIG_DIR / "rpc.secret"
        TADM_CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        if secret_file.exists():
            return secret_file.read_text().strip()
        secret = secrets.token_hex(16)
        secret_file.write_text(secret)
        secret_file.chmod(0o600)  # Owner read-only
        return secret
