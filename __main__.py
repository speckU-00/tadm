"""
tadm/__main__.py — CLI Entry Point

No Click, no Typer — just argparse from stdlib.
This keeps the dependency tree minimal (aria2c + yt-dlp + python stdlib only)
and means `python -m tadm` works on a stock Termux Python install.

Command structure:
  tadm init                      — Setup wizard
  tadm add <url> [url...]        — Queue download(s)
  tadm run                       — Start daemon (blocking)
  tadm start                     — Run daemon in background (nohup)
  tadm list                      — Show queue
  tadm pause <id>                — Pause a download
  tadm cancel <id>               — Cancel and remove
  tadm retry <id>                — Re-queue a failed download
  tadm schedule --when=HH:MM     — Start queue at scheduled time
  tadm url-opener-setup          — Install termux-url-opener script
  tadm status                    — Show aria2c + wake lock status

Usage examples:
  tadm add https://example.com/file.zip
  tadm add https://youtube.com/watch?v=dQw4w9WgXcQ
  tadm schedule --when=02:30     # Queue runs at 2:30 AM
  tadm list
"""

import sys
import argparse
import logging
from pathlib import Path

# ─── Bootstrap logging early so any import-time warnings are visible ─────────

logging.basicConfig(
    level=logging.WARNING,
    format="%(asctime)s [%(name)s] %(levelname)s  %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("tadm")


def main():
    parser = argparse.ArgumentParser(
        prog="tadm",
        description="TADM — Termux Advanced Download Manager",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  tadm init                            # First-time setup
  tadm add https://example.com/big.zip
  tadm add https://youtu.be/dQw4w9WgXcQ
  tadm run                             # Start download daemon
  tadm schedule --when=02:30           # Run queue at 2:30 AM
  tadm list                            # Show all queued downloads
  tadm cancel 3                        # Cancel download #3
        """,
    )

    parser.add_argument(
        "--debug", action="store_true",
        help="Enable debug logging",
    )
    parser.add_argument(
        "--no-smart-route", action="store_true",
        help="Disable URL heuristics — force direct aria2c download",
    )

    sub = parser.add_subparsers(dest="command", metavar="<command>")

    # ── init ──────────────────────────────────────────────────────────────
    sub.add_parser("init", help="First-time setup — create config and directories")

    # ── add ───────────────────────────────────────────────────────────────
    p_add = sub.add_parser("add", help="Queue one or more URLs for download")
    p_add.add_argument("urls", nargs="+", metavar="URL")
    p_add.add_argument(
        "--dest", "-d", metavar="DIR",
        help="Override destination directory for this download",
    )
    p_add.add_argument(
        "--no-smart-route", action="store_true",
        help="Force aria2c direct download (skip yt-dlp routing)",
    )

    # ── run ───────────────────────────────────────────────────────────────
    sub.add_parser(
        "run",
        help="Start the download daemon (blocking — runs in foreground)",
    )

    # ── start (background) ────────────────────────────────────────────────
    sub.add_parser(
        "start",
        help="Start daemon in background via nohup (returns immediately)",
    )

    # ── list ──────────────────────────────────────────────────────────────
    sub.add_parser("list", help="List all queued and completed downloads")

    # ── pause ─────────────────────────────────────────────────────────────
    p_pause = sub.add_parser("pause", help="Pause an active download")
    p_pause.add_argument("id", type=int, metavar="ID")

    # ── cancel ────────────────────────────────────────────────────────────
    p_cancel = sub.add_parser("cancel", help="Cancel and remove a download")
    p_cancel.add_argument("id", type=int, metavar="ID")

    # ── retry ─────────────────────────────────────────────────────────────
    p_retry = sub.add_parser("retry", help="Re-queue a failed download")
    p_retry.add_argument("id", type=int, metavar="ID")

    # ── schedule ──────────────────────────────────────────────────────────
    p_sched = sub.add_parser(
        "schedule",
        help="Start download queue at a scheduled wall-clock time",
    )
    p_sched.add_argument(
        "--when", required=True, metavar="HH:MM",
        help="Time to start downloads (24-hour format, e.g. 02:30)",
    )

    # ── url-opener-setup ──────────────────────────────────────────────────
    sub.add_parser(
        "url-opener-setup",
        help="Install ~/bin/termux-url-opener for Android Share menu integration",
    )

    # ── status ────────────────────────────────────────────────────────────
    sub.add_parser("status", help="Show daemon and queue status")

    # ── clear-completed ───────────────────────────────────────────────────
    sub.add_parser("clear-completed", help="Remove all COMPLETE/CANCELLED entries from DB")

    # ─────────────────────────────────────────────────────────────────────
    args = parser.parse_args()

    if args.debug:
        logging.getLogger().setLevel(logging.DEBUG)
        logging.getLogger("tadm").setLevel(logging.DEBUG)

    if args.command is None:
        parser.print_help()
        sys.exit(0)

    # ── Dispatch ─────────────────────────────────────────────────────────

    if args.command == "init":
        _cmd_init()

    elif args.command == "add":
        _cmd_add(args)

    elif args.command == "run":
        _cmd_run()

    elif args.command == "start":
        _cmd_start()

    elif args.command == "list":
        _cmd_list()

    elif args.command == "pause":
        _cmd_modify(args.id, "pause")

    elif args.command == "cancel":
        _cmd_modify(args.id, "cancel")

    elif args.command == "retry":
        _cmd_modify(args.id, "retry")

    elif args.command == "schedule":
        _cmd_schedule(args)

    elif args.command == "url-opener-setup":
        from .config import setup_url_opener
        setup_url_opener()

    elif args.command == "status":
        _cmd_status()

    elif args.command == "clear-completed":
        _cmd_clear_completed()

    else:
        parser.print_help()
        sys.exit(1)


# ─── Command implementations ──────────────────────────────────────────────────

def _cmd_init():
    from .config import init_config, setup_url_opener
    init_config()
    print()
    answer = input("[TADM] Also install termux-url-opener for Share menu integration? [Y/n] ").lower()
    if answer in ("", "y", "yes"):
        setup_url_opener()
    print("\n[TADM] Setup complete. Run `tadm run` to start downloading.")


def _cmd_add(args):
    cfg = _load_cfg()
    from .core import DownloadManager
    dm = DownloadManager(config=cfg)

    smart = not args.no_smart_route
    dest  = getattr(args, "dest", None)

    for url in args.urls:
        try:
            row_id = dm.add_url(url, smart_route=smart, destination=dest)
            # If daemon isn't running, inform user
        except ValueError as e:
            print(f"[TADM] Skipped: {e}")
        except Exception as e:
            print(f"[TADM] ERROR adding {url}: {e}", file=sys.stderr)

    dm.db.close()
    print("\n[TADM] URL(s) queued. Run `tadm run` to start downloading.")


def _cmd_run():
    cfg = _load_cfg()
    _configure_logging(cfg)

    from .core import DownloadManager
    dm = DownloadManager(config=cfg)
    dm.startup_check()
    dm.run()


def _cmd_start():
    """
    Launch TADM daemon in the background using nohup.

    We use nohup + setsid to fully detach from the terminal. This means
    the download will continue even if the Termux terminal window is closed
    (swiped away from the recents screen), as long as:
      1. The wake lock is held (TADM acquires it automatically)
      2. Android hasn't killed the process under memory pressure

    For guaranteed background survival, recommend the user start Termux
    as a foreground service (Termux → Acquire Wakelock in the notification).
    """
    import subprocess
    import os

    log_file = Path.home() / ".config" / "tadm" / "daemon.log"
    pid_file = Path.home() / ".config" / "tadm" / "daemon.pid"

    # Check if already running
    if pid_file.exists():
        try:
            pid = int(pid_file.read_text().strip())
            os.kill(pid, 0)  # Signal 0 = check if process exists
            print(f"[TADM] Daemon already running (pid={pid})")
            return
        except (ProcessLookupError, ValueError):
            pid_file.unlink()  # Stale PID file

    cmd = f"nohup python -m tadm run > {log_file} 2>&1 & echo $! > {pid_file}"
    subprocess.run(["bash", "-c", cmd])

    import time
    time.sleep(1)
    if pid_file.exists():
        pid = pid_file.read_text().strip()
        print(f"[TADM] Daemon started (pid={pid})")
        print(f"[TADM] Logs: tail -f {log_file}")
    else:
        print("[TADM] ERROR: Daemon failed to start. Check logs.", file=sys.stderr)


def _cmd_list():
    from .db import DatabaseHandler
    db = DatabaseHandler()
    dm_lite = type("DMLite", (), {"db": db, "list_downloads": lambda s: None})()

    from .core import DownloadManager
    cfg = _load_cfg()
    dm = DownloadManager(config=cfg)
    dm.list_downloads()
    dm.db.close()


def _cmd_modify(row_id: int, action: str):
    cfg = _load_cfg()
    from .core import DownloadManager
    dm = DownloadManager(config=cfg)
    getattr(dm, action)(row_id)
    dm.db.close()


def _cmd_schedule(args):
    # Validate time format
    import re
    if not re.match(r"^\d{1,2}:\d{2}$", args.when):
        print("[TADM] ERROR: --when must be HH:MM (e.g., 02:30)", file=sys.stderr)
        sys.exit(1)

    cfg = _load_cfg()
    _configure_logging(cfg)

    from .core import DownloadManager
    from .android_hooks import ScheduleTimer

    dm = DownloadManager(config=cfg)
    timer = ScheduleTimer(dm.lock)
    timer.sleep_until(args.when)

    dm.startup_check()
    dm.run()


def _cmd_status():
    from .db import DatabaseHandler
    from .db import Status

    db = DatabaseHandler()
    all_records = db.get_all()
    db.close()

    counts = {s.value: 0 for s in Status}
    for r in all_records:
        counts[r.status] = counts.get(r.status, 0) + 1

    print("\n[TADM] Queue Status")
    print("─" * 30)
    for status, count in counts.items():
        if count > 0:
            print(f"  {status:12s}  {count}")

    print()

    # Check aria2c daemon
    try:
        from .aria2c import Aria2cController
        aria = Aria2cController()
        if aria.is_running():
            stats = aria.get_global_stats()
            speed = int(stats.get("downloadSpeed", 0)) // 1024
            active = stats.get("numActive", 0)
            print(f"  aria2c daemon:  running  ({active} active, {speed} KB/s)")
        else:
            print("  aria2c daemon:  not running")
    except Exception:
        print("  aria2c daemon:  unknown (RPC unreachable)")

    print()


def _cmd_clear_completed():
    from .db import DatabaseHandler, Status
    db = DatabaseHandler()
    records = db.get_all()
    removed = 0
    for r in records:
        if r.status in (Status.COMPLETE, Status.CANCELLED):
            db.delete(r.id)
            removed += 1
    db.close()
    print(f"[TADM] Removed {removed} completed/cancelled entries.")


# ─── Helpers ─────────────────────────────────────────────────────────────────

def _load_cfg() -> dict:
    try:
        from .config import load_config
        return load_config()
    except Exception as e:
        log.debug("Config load failed: %s — using defaults", e)
        return {}


def _configure_logging(cfg: dict):
    level_name = cfg.get("logging.level", "INFO").upper()
    level = getattr(logging, level_name, logging.INFO)
    log_file = cfg.get("logging.log_file", "")

    handlers = [logging.StreamHandler(sys.stderr)]
    if log_file:
        handlers.append(logging.FileHandler(log_file))

    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(name)s] %(levelname)s  %(message)s",
        datefmt="%H:%M:%S",
        handlers=handlers,
        force=True,
    )


if __name__ == "__main__":
    main()
