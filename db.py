"""
tadm/db.py — Persistent Queue Database

Uses raw sqlite3 (no ORM) to stay well under the ~100MB RAM ceiling
that Android's LMK (Low Memory Killer) enforces on background Termux
processes. SQLAlchemy Core would add ~15MB of overhead for zero gain here.

State Machine for download status:
  PENDING → DOWNLOADING → PAUSED → DOWNLOADING  (resume loop)
                        → COMPLETE
                        → FAILED   → PENDING     (retry loop, max 5)
                        → CANCELLED

The session_gid column stores aria2c's internal GID so we can issue
RPC commands (pause, remove, status) without losing track of a download
across TADM restarts.
"""

import sqlite3
import json
import time
import logging
from pathlib import Path
from typing import Optional
from dataclasses import dataclass, field, asdict
from enum import Enum

log = logging.getLogger("tadm.db")

DB_PATH = Path.home() / ".config" / "tadm" / "queue.db"


class Status(str, Enum):
    PENDING    = "pending"
    DOWNLOADING = "downloading"
    PAUSED     = "paused"
    COMPLETE   = "complete"
    FAILED     = "failed"
    CANCELLED  = "cancelled"


@dataclass
class DownloadRecord:
    url:            str
    destination:    str         = ""
    status:         str         = Status.PENDING
    progress_bytes: int         = 0
    total_bytes:    int         = 0
    retry_count:    int         = 0
    session_gid:    str         = ""          # aria2c GID, empty until dispatched
    extra_opts:     dict        = field(default_factory=dict)  # yt-dlp flags, headers, etc.
    created_at:     float       = field(default_factory=time.time)
    updated_at:     float       = field(default_factory=time.time)
    id:             Optional[int] = None

    def progress_pct(self) -> float:
        if self.total_bytes == 0:
            return 0.0
        return (self.progress_bytes / self.total_bytes) * 100.0

    def is_orphaned(self) -> bool:
        """
        An orphaned download has partial progress but status DOWNLOADING —
        meaning the previous Termux session was killed (SIGKILL from Android's
        Activity Manager) before TADM could update the state to PAUSED.

        Android's OOM killer sends SIGKILL, not SIGTERM, so we never get a
        chance to run cleanup handlers. The only safe recovery mechanism is
        detecting this inconsistency at startup.
        """
        return self.status == Status.DOWNLOADING and self.progress_bytes > 0


# ─────────────────────────────────────────────────────────
#  Schema
# ─────────────────────────────────────────────────────────

_DDL = """
CREATE TABLE IF NOT EXISTS downloads (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    url             TEXT    NOT NULL,
    destination     TEXT    NOT NULL DEFAULT '',
    status          TEXT    NOT NULL DEFAULT 'pending',
    progress_bytes  INTEGER NOT NULL DEFAULT 0,
    total_bytes     INTEGER NOT NULL DEFAULT 0,
    retry_count     INTEGER NOT NULL DEFAULT 0,
    session_gid     TEXT    NOT NULL DEFAULT '',
    extra_opts      TEXT    NOT NULL DEFAULT '{}',   -- JSON blob
    created_at      REAL    NOT NULL,
    updated_at      REAL    NOT NULL
);

-- Index on status so queue polling (WHERE status='pending') is O(log n)
CREATE INDEX IF NOT EXISTS idx_status ON downloads(status);

-- Ensure we never double-queue the exact same URL while it's active
CREATE UNIQUE INDEX IF NOT EXISTS idx_url_active
    ON downloads(url)
    WHERE status IN ('pending', 'downloading', 'paused');
"""


# ─────────────────────────────────────────────────────────
#  DatabaseHandler
# ─────────────────────────────────────────────────────────

class DatabaseHandler:
    """
    Thread-safe SQLite wrapper.

    We use check_same_thread=False + WAL journal mode so the clipboard
    monitor thread and the main download loop can both write without
    serialization errors. WAL is safe for this single-writer / occasional-
    reader pattern and dramatically reduces lock contention vs. the default
    DELETE journal.
    """

    def __init__(self, path: Path = DB_PATH):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(
            str(self.path),
            check_same_thread=False,
            isolation_level=None,   # autocommit; we handle transactions manually
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA synchronous=NORMAL;")  # safe + fast enough
        self._conn.execute("PRAGMA foreign_keys=ON;")
        self._conn.executescript(_DDL)
        log.debug("Database initialized at %s", self.path)

    # ── CRUD ─────────────────────────────────────────────

    def add(self, record: DownloadRecord) -> int:
        """Insert a new download. Returns the assigned row id."""
        sql = """
            INSERT INTO downloads
              (url, destination, status, progress_bytes, total_bytes,
               retry_count, session_gid, extra_opts, created_at, updated_at)
            VALUES (?,?,?,?,?,?,?,?,?,?)
        """
        try:
            cur = self._conn.execute(sql, (
                record.url,
                record.destination,
                record.status,
                record.progress_bytes,
                record.total_bytes,
                record.retry_count,
                record.session_gid,
                json.dumps(record.extra_opts),
                record.created_at,
                record.updated_at,
            ))
            row_id = cur.lastrowid
            log.info("Queued #%d  %s", row_id, record.url)
            return row_id
        except sqlite3.IntegrityError:
            # Violated idx_url_active — duplicate active URL
            raise ValueError(f"URL already in active queue: {record.url}")

    def update_status(self, row_id: int, status: Status):
        self._conn.execute(
            "UPDATE downloads SET status=?, updated_at=? WHERE id=?",
            (status.value, time.time(), row_id),
        )

    def update_progress(self, row_id: int, progress_bytes: int, total_bytes: int):
        self._conn.execute(
            "UPDATE downloads SET progress_bytes=?, total_bytes=?, updated_at=? WHERE id=?",
            (progress_bytes, total_bytes, time.time(), row_id),
        )

    def update_gid(self, row_id: int, gid: str):
        """Store aria2c's GID so we can issue RPC commands after a restart."""
        self._conn.execute(
            "UPDATE downloads SET session_gid=?, updated_at=? WHERE id=?",
            (gid, time.time(), row_id),
        )

    def increment_retry(self, row_id: int) -> int:
        self._conn.execute(
            "UPDATE downloads SET retry_count=retry_count+1, updated_at=? WHERE id=?",
            (time.time(), row_id),
        )
        row = self._conn.execute(
            "SELECT retry_count FROM downloads WHERE id=?", (row_id,)
        ).fetchone()
        return row["retry_count"]

    def get_by_id(self, row_id: int) -> Optional[DownloadRecord]:
        row = self._conn.execute(
            "SELECT * FROM downloads WHERE id=?", (row_id,)
        ).fetchone()
        return self._row_to_record(row) if row else None

    def get_pending(self) -> list[DownloadRecord]:
        rows = self._conn.execute(
            "SELECT * FROM downloads WHERE status='pending' ORDER BY created_at ASC"
        ).fetchall()
        return [self._row_to_record(r) for r in rows]

    def get_orphaned(self) -> list[DownloadRecord]:
        """
        Orphaned = status is DOWNLOADING but TADM isn't running.
        Called at startup before aria2c is launched so we can prompt
        the user to resume.
        """
        rows = self._conn.execute(
            "SELECT * FROM downloads WHERE status='downloading'"
        ).fetchall()
        records = [self._row_to_record(r) for r in rows]
        return [r for r in records if r.progress_bytes > 0]

    def get_all(self) -> list[DownloadRecord]:
        rows = self._conn.execute(
            "SELECT * FROM downloads ORDER BY created_at DESC"
        ).fetchall()
        return [self._row_to_record(r) for r in rows]

    def delete(self, row_id: int):
        self._conn.execute("DELETE FROM downloads WHERE id=?", (row_id,))

    # ── Helpers ──────────────────────────────────────────

    @staticmethod
    def _row_to_record(row: sqlite3.Row) -> DownloadRecord:
        d = dict(row)
        d["extra_opts"] = json.loads(d.get("extra_opts") or "{}")
        return DownloadRecord(**d)

    def close(self):
        self._conn.close()
