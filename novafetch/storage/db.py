"""SQLite persistence for downloads and their segment state.

Segment byte-counts are written periodically during a download (time- and
byte-triggered) and on every pause/cancel/failure, so a crash or restart
resumes close to where the bytes on disk left off.

Crash-safety policy:

- WAL journal mode + ``synchronous=NORMAL``: the database itself can never
  be corrupted by a process crash or power loss; at worst the last commit
  is lost, which only rewinds recorded progress (safe: bytes get
  re-fetched, never trusted-but-missing).
- The engine fsyncs the ``.part`` file *before* recording segment counts
  that claim those bytes, so a surviving DB commit never points at data
  the disk doesn't have. See ``engine/downloader.py``.
- Segment state + download row update in one transaction
  (:meth:`DownloadStore.save_state`), so the two can never disagree.
"""

from __future__ import annotations

import os
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, time, timezone
from pathlib import Path

from ..engine.models import DownloadState, Priority, Segment, as_local_naive

_SCHEMA = """
CREATE TABLE IF NOT EXISTS downloads (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    url              TEXT NOT NULL,
    final_url        TEXT,
    filename         TEXT NOT NULL,
    dest_dir         TEXT NOT NULL,
    part_path        TEXT NOT NULL,
    final_path       TEXT NOT NULL,
    total_size       INTEGER,
    downloaded_bytes INTEGER NOT NULL DEFAULT 0,
    etag             TEXT,
    last_modified    TEXT,
    state            TEXT NOT NULL DEFAULT 'queued',
    connections      INTEGER NOT NULL DEFAULT 8,
    queue_position   INTEGER,
    rate_limit_bps   INTEGER,
    filename_explicit INTEGER NOT NULL DEFAULT 0,
    priority         INTEGER NOT NULL DEFAULT 1,
    scheduled_at     TEXT,
    error            TEXT,
    sha256           TEXT,
    expected_sha256  TEXT,
    kind             TEXT NOT NULL DEFAULT 'file',
    media_spec       TEXT,
    media_progress   TEXT,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL,
    completed_at     TEXT
);
CREATE TABLE IF NOT EXISTS schedules (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    name                    TEXT NOT NULL,
    enabled                 INTEGER NOT NULL DEFAULT 1,
    days                    TEXT NOT NULL,
    start_time              TEXT NOT NULL,
    stop_time               TEXT NOT NULL,
    on_window_end           TEXT NOT NULL DEFAULT 'pause_active',
    max_parallel_override   INTEGER,
    rate_limit_bps_override INTEGER,
    created_at              TEXT NOT NULL,
    updated_at              TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS segments (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    download_id INTEGER NOT NULL REFERENCES downloads(id) ON DELETE CASCADE,
    idx         INTEGER NOT NULL,
    start       INTEGER NOT NULL,
    end         INTEGER NOT NULL,
    downloaded  INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_segments_download ON segments(download_id);
CREATE INDEX IF NOT EXISTS idx_downloads_lookup
    ON downloads(url, dest_dir, filename);
CREATE TABLE IF NOT EXISTS download_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    download_id INTEGER NOT NULL REFERENCES downloads(id) ON DELETE CASCADE,
    level       TEXT NOT NULL DEFAULT 'info',
    message     TEXT NOT NULL,
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_download_log_download
    ON download_log(download_id, id);
CREATE TABLE IF NOT EXISTS pending_media_requests (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    payload    TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""

# Columns update_download() is allowed to write (guards against typos and
# keeps the f-string-built UPDATE safe).
_UPDATABLE = frozenset(
    {
        "final_url",
        "filename",
        "part_path",
        "final_path",
        "total_size",
        "downloaded_bytes",
        "etag",
        "last_modified",
        "state",
        "connections",
        "queue_position",
        "rate_limit_bps",
        "filename_explicit",
        "priority",
        "scheduled_at",
        "error",
        "sha256",
        "expected_sha256",
        "completed_at",
        "kind",
        "media_spec",
        "media_progress",
    }
)

# Columns added after the first release; applied to existing databases by
# _migrate() so an old novafetch.db keeps working.
_MIGRATIONS = {
    "queue_position": "ALTER TABLE downloads ADD COLUMN queue_position INTEGER",
    "rate_limit_bps": "ALTER TABLE downloads ADD COLUMN rate_limit_bps INTEGER",
    "filename_explicit": (
        "ALTER TABLE downloads ADD COLUMN filename_explicit "
        "INTEGER NOT NULL DEFAULT 0"
    ),
    "priority": (
        "ALTER TABLE downloads ADD COLUMN priority "
        "INTEGER NOT NULL DEFAULT 1"
    ),
    "scheduled_at": "ALTER TABLE downloads ADD COLUMN scheduled_at TEXT",
    # Stage 7 media capture: download kind + persisted media choice /
    # segment progress (JSON; never headers/cookies).
    "kind": (
        "ALTER TABLE downloads ADD COLUMN kind "
        "TEXT NOT NULL DEFAULT 'file'"
    ),
    "media_spec": "ALTER TABLE downloads ADD COLUMN media_spec TEXT",
    "media_progress": (
        "ALTER TABLE downloads ADD COLUMN media_progress TEXT"
    ),
    # Stage 7: user-supplied expected hash (not a credential; the
    # computed hash already lived in `sha256`).
    "expected_sha256": (
        "ALTER TABLE downloads ADD COLUMN expected_sha256 TEXT"
    ),
}

#: Per-download error/event log bound (Stage 7): oldest entries are
#: pruned beyond this, so a flaky download can't grow the DB forever.
MAX_LOG_ENTRIES_PER_DOWNLOAD = 200
LOG_LEVELS = ("info", "warning", "error")


def app_data_dir() -> Path:
    """Per-user NovaFetch app-data directory (DB, settings, discovery).

    ``NOVAFETCH_HOME`` overrides the location — used by tests and by
    the browser native-messaging host, which the browser launches with
    no arguments and which must find the same DB/settings/discovery
    files as the GUI.
    """
    override = os.environ.get("NOVAFETCH_HOME")
    if override:
        return Path(override)
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:  # Windows
        base = Path(local_app_data)
    elif os.name == "nt":
        base = Path.home() / "AppData" / "Local"
    else:
        base = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
    return base / "NovaFetch"


def default_db_path() -> Path:
    """Per-user application-data location for the NovaFetch database."""
    return app_data_dir() / "novafetch.db"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _parse_local_datetime(value: str | None) -> datetime | None:
    """Parse a stored naive-local ISO datetime; None if absent/bad."""
    if not value:
        return None
    try:
        return as_local_naive(datetime.fromisoformat(value))
    except ValueError:
        return None


def _format_local_datetime(value: datetime | None) -> str | None:
    moment = as_local_naive(value)
    return moment.isoformat(timespec="seconds") if moment else None


@dataclass
class ScheduleRecord:
    """One row of the ``schedules`` table (Stage 5).

    ``days`` uses Python weekday numbers (Mon=0 … Sun=6) and names the
    day the window *starts*: a Fri 23:00–07:00 window runs into
    Saturday morning and belongs to Friday. ``rate_limit_bps_override``
    is tri-state: ``None`` = leave the global limit alone, ``0`` =
    unlimited during the window, ``>0`` = cap in bytes/sec.
    """

    id: int
    name: str
    enabled: bool
    days: frozenset[int]
    start_time: time
    stop_time: time
    on_window_end: str  # 'pause_active' | 'let_finish'
    max_parallel_override: int | None
    rate_limit_bps_override: int | None

    @classmethod
    def _from_row(cls, row: sqlite3.Row) -> "ScheduleRecord":
        return cls(
            id=row["id"],
            name=row["name"],
            enabled=bool(row["enabled"]),
            days=frozenset(
                int(d) for d in row["days"].split(",") if d.strip() != ""
            ),
            start_time=time.fromisoformat(row["start_time"]),
            stop_time=time.fromisoformat(row["stop_time"]),
            on_window_end=row["on_window_end"],
            max_parallel_override=row["max_parallel_override"],
            rate_limit_bps_override=row["rate_limit_bps_override"],
        )


@dataclass
class LogEntry:
    """One row of the ``download_log`` table (Stage 7)."""

    id: int
    download_id: int
    level: str  # info | warning | error
    message: str
    created_at: str
    #: Joined filename for the global log viewer ("" when unknown).
    filename: str = ""

    @classmethod
    def _from_row(cls, row: sqlite3.Row) -> "LogEntry":
        keys = row.keys()
        return cls(
            id=row["id"],
            download_id=row["download_id"],
            level=row["level"],
            message=row["message"],
            created_at=row["created_at"],
            filename=row["filename"] if "filename" in keys else "",
        )

    def format(self) -> str:
        when = self.created_at.replace("T", " ")[:19]
        name = f" [{self.filename}]" if self.filename else ""
        return f"{when} {self.level.upper():7s}{name} {self.message}"


@dataclass
class DownloadRecord:
    """One row of the ``downloads`` table."""

    id: int
    url: str
    final_url: str | None
    filename: str
    dest_dir: str
    part_path: str
    final_path: str
    total_size: int | None
    downloaded_bytes: int
    etag: str | None
    last_modified: str | None
    state: DownloadState
    connections: int
    queue_position: int | None
    rate_limit_bps: int | None
    filename_explicit: bool
    priority: Priority
    scheduled_at: datetime | None
    error: str | None
    sha256: str | None
    created_at: str
    updated_at: str
    completed_at: str | None
    #: 'file' | 'media' (Stage 7). media_spec/media_progress are JSON
    #: strings (media choice / completed-segment state) or None.
    kind: str = "file"
    media_spec: str | None = None
    media_progress: str | None = None
    #: User-supplied expected SHA-256 (Stage 7), or None.
    expected_sha256: str | None = None

    @classmethod
    def _from_row(cls, row: sqlite3.Row) -> "DownloadRecord":
        return cls(
            id=row["id"],
            url=row["url"],
            final_url=row["final_url"],
            filename=row["filename"],
            dest_dir=row["dest_dir"],
            part_path=row["part_path"],
            final_path=row["final_path"],
            total_size=row["total_size"],
            downloaded_bytes=row["downloaded_bytes"],
            etag=row["etag"],
            last_modified=row["last_modified"],
            state=DownloadState(row["state"]),
            connections=row["connections"],
            queue_position=row["queue_position"],
            rate_limit_bps=row["rate_limit_bps"],
            filename_explicit=bool(row["filename_explicit"]),
            priority=Priority.coerce(row["priority"]),
            scheduled_at=_parse_local_datetime(row["scheduled_at"]),
            error=row["error"],
            sha256=row["sha256"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            completed_at=row["completed_at"],
            kind=row["kind"] or "file",
            media_spec=row["media_spec"],
            media_progress=row["media_progress"],
            expected_sha256=(
                row["expected_sha256"]
                if "expected_sha256" in row.keys() else None
            ),
        )


class DownloadStore:
    """Repository over the downloads/segments tables.

    A single connection guarded by a lock: writes are tiny and infrequent
    (a few per second at most), so this never bottlenecks the engine, and
    it is safe to call from the asyncio loop thread or a UI thread.
    """

    def __init__(self, db_path: Path | str | None = None) -> None:
        self.db_path = Path(db_path) if db_path else default_db_path()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            # WAL: readers never block the writer and a crash mid-write
            # cannot corrupt the DB. synchronous=NORMAL is the standard
            # WAL pairing: commits survive process crashes; a power loss
            # may drop the last commit, which only rewinds recorded
            # progress (safe direction). busy_timeout lets a second
            # process (e.g. CLI `list` during a download) wait instead
            # of failing with "database is locked".
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.executescript(_SCHEMA)
            self._migrate()
            self._conn.commit()

    def _migrate(self) -> None:
        """Add post-release columns to an existing database, if missing."""
        existing = {
            row["name"]
            for row in self._conn.execute("PRAGMA table_info(downloads)")
        }
        for column, ddl in _MIGRATIONS.items():
            if column not in existing:
                self._conn.execute(ddl)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> "DownloadStore":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- downloads ---------------------------------------------------------

    def create_download(
        self,
        *,
        url: str,
        filename: str,
        dest_dir: Path | str,
        part_path: Path | str,
        final_path: Path | str,
        total_size: int | None = None,
        final_url: str | None = None,
        etag: str | None = None,
        last_modified: str | None = None,
        connections: int = 8,
        state: DownloadState = DownloadState.QUEUED,
        queue_position: int | None = None,
        rate_limit_bps: int | None = None,
        filename_explicit: bool = False,
        priority: Priority = Priority.NORMAL,
        scheduled_at: datetime | None = None,
        kind: str = "file",
        media_spec: str | None = None,
        expected_sha256: str | None = None,
    ) -> int:
        """Insert a download row and return its id.

        ``queue_position`` defaults to the end of the queue (max + 1) so
        FIFO order survives restarts. Note headers/cookies are never
        persisted — credentials must not sit in plaintext SQLite.
        """
        now = _now()
        with self._lock:
            if queue_position is None:
                row = self._conn.execute(
                    "SELECT COALESCE(MAX(queue_position), 0) + 1 AS next "
                    "FROM downloads"
                ).fetchone()
                queue_position = int(row["next"])
            cursor = self._conn.execute(
                """
                INSERT INTO downloads (url, final_url, filename, dest_dir,
                    part_path, final_path, total_size, etag, last_modified,
                    state, connections, queue_position, rate_limit_bps,
                    filename_explicit, priority, scheduled_at,
                    kind, media_spec, expected_sha256,
                    created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    url,
                    final_url,
                    filename,
                    str(dest_dir),
                    str(part_path),
                    str(final_path),
                    total_size,
                    etag,
                    last_modified,
                    state.value,
                    connections,
                    queue_position,
                    rate_limit_bps,
                    int(filename_explicit),
                    int(Priority.coerce(priority)),
                    _format_local_datetime(scheduled_at),
                    kind if kind in ("file", "media") else "file",
                    media_spec,
                    expected_sha256,
                    now,
                    now,
                ),
            )
            self._conn.commit()
            return int(cursor.lastrowid)

    def update_download(self, download_id: int, **fields: object) -> None:
        """Update whitelisted columns on one download row."""
        with self._lock:
            self._update_download_locked(download_id, fields)
            self._conn.commit()

    def _update_download_locked(
        self, download_id: int, fields: dict[str, object]
    ) -> None:
        """UPDATE without lock/commit; caller owns both (for transactions)."""
        unknown = set(fields) - _UPDATABLE
        if unknown:
            raise ValueError(f"Unknown download columns: {sorted(unknown)}")
        if not fields:
            return
        assignments = ", ".join(f"{name} = ?" for name in fields)
        values = [self._db_value(value) for value in fields.values()]
        self._conn.execute(
            f"UPDATE downloads SET {assignments}, updated_at = ? WHERE id = ?",
            (*values, _now(), download_id),
        )

    @staticmethod
    def _db_value(value: object) -> object:
        """Convert model values to their stored representation."""
        if isinstance(value, DownloadState):
            return value.value
        if isinstance(value, Priority):
            return int(value)
        if isinstance(value, datetime):
            return _format_local_datetime(value)
        return value

    def get_download(self, download_id: int) -> DownloadRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM downloads WHERE id = ?", (download_id,)
            ).fetchone()
        return DownloadRecord._from_row(row) if row else None

    def list_downloads(
        self,
        state: DownloadState | None = None,
        *,
        queue_order: bool = False,
    ) -> list[DownloadRecord]:
        """All downloads, optionally filtered by state.

        Default order is newest first (history view). With
        ``queue_order=True`` rows come back in FIFO queue order
        (``queue_position``, then id) for queue restore.
        """
        query = "SELECT * FROM downloads"
        params: tuple[object, ...] = ()
        if state is not None:
            query += " WHERE state = ?"
            params = (state.value,)
        query += (
            " ORDER BY queue_position IS NULL, queue_position, id"
            if queue_order
            else " ORDER BY id DESC"
        )
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
        return [DownloadRecord._from_row(row) for row in rows]

    def recover_interrupted(
        self, exclude_ids: frozenset[int] | set[int] = frozenset()
    ) -> list[int]:
        """Mark downloads left ``downloading`` by a dead process interrupted.

        Call on startup paths (manager restore, CLI commands). A download
        genuinely running in another process re-persists ``downloading``
        within its persist interval, so a racing ``list`` can at worst
        show it as interrupted momentarily. ``exclude_ids`` protects
        downloads the caller itself is running. Returns recovered ids.
        """
        with self._lock:
            rows = self._conn.execute(
                "SELECT id FROM downloads WHERE state = ?",
                (DownloadState.DOWNLOADING.value,),
            ).fetchall()
            ids = [row["id"] for row in rows if row["id"] not in exclude_ids]
            if ids:
                placeholders = ", ".join("?" for _ in ids)
                self._conn.execute(
                    f"UPDATE downloads SET state = ?, updated_at = ? "
                    f"WHERE id IN ({placeholders})",
                    (DownloadState.INTERRUPTED.value, _now(), *ids),
                )
                self._conn.commit()
            return ids

    def delete_download(self, download_id: int) -> bool:
        """Delete a download row (segments cascade). True if it existed."""
        with self._lock:
            cursor = self._conn.execute(
                "DELETE FROM downloads WHERE id = ?", (download_id,)
            )
            self._conn.commit()
            return cursor.rowcount > 0

    def find_resumable(
        self, url: str, dest_dir: Path | str, filename: str
    ) -> DownloadRecord | None:
        """Latest unfinished download for this URL/destination/name, if any."""
        states = [s.value for s in DownloadState if s.is_resumable]
        placeholders = ", ".join("?" for _ in states)
        with self._lock:
            row = self._conn.execute(
                f"""
                SELECT * FROM downloads
                WHERE url = ? AND dest_dir = ? AND filename = ?
                  AND state IN ({placeholders})
                ORDER BY id DESC LIMIT 1
                """,
                (url, str(dest_dir), filename, *states),
            ).fetchone()
        return DownloadRecord._from_row(row) if row else None

    def mark_completed(
        self, download_id: int, final_path: Path | str, sha256: str | None = None
    ) -> None:
        self.update_download(
            download_id,
            state=DownloadState.COMPLETED,
            final_path=str(final_path),
            error=None,
            sha256=sha256,
            completed_at=_now(),
        )

    def mark_failed(self, download_id: int, error: str) -> None:
        self.update_download(
            download_id, state=DownloadState.FAILED, error=error
        )

    # -- segments ----------------------------------------------------------

    def save_segments(self, download_id: int, segments: list[Segment]) -> None:
        """Replace the stored segment state for a download, atomically."""
        with self._lock:
            with self._conn:  # transaction
                self._save_segments_locked(download_id, segments)

    def save_state(
        self,
        download_id: int,
        segments: list[Segment],
        **fields: object,
    ) -> None:
        """Persist segment state + download-row fields in ONE transaction.

        This is the engine's periodic/pause persistence path: a crash
        mid-write leaves either the whole old state or the whole new
        state, never segment counts that disagree with the row's
        ``downloaded_bytes``/``state``.
        """
        with self._lock:
            with self._conn:  # transaction
                self._save_segments_locked(download_id, segments)
                self._update_download_locked(download_id, fields)

    def _save_segments_locked(
        self, download_id: int, segments: list[Segment]
    ) -> None:
        self._conn.execute(
            "DELETE FROM segments WHERE download_id = ?", (download_id,)
        )
        self._conn.executemany(
            """
            INSERT INTO segments (download_id, idx, start, end, downloaded)
            VALUES (?, ?, ?, ?, ?)
            """,
            [
                (download_id, idx, seg.start, seg.end, seg.downloaded)
                for idx, seg in enumerate(segments)
            ],
        )

    def load_segments(self, download_id: int) -> list[Segment]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT start, end, downloaded FROM segments
                WHERE download_id = ? ORDER BY idx
                """,
                (download_id,),
            ).fetchall()
        return [
            Segment(start=row["start"], end=row["end"], downloaded=row["downloaded"])
            for row in rows
        ]

    # -- pending media requests (Stage 7) ----------------------------------
    # Media captures that arrive while the GUI is closed queue here
    # (payload JSON, cookies already stripped by the caller) so the
    # media dialog can open on next launch, mirroring Stage 6's
    # queue-when-closed for file captures.

    def create_pending_media(self, payload_json: str) -> int:
        with self._lock:
            cursor = self._conn.execute(
                "INSERT INTO pending_media_requests (payload, created_at) "
                "VALUES (?, ?)",
                (payload_json, _now()),
            )
            self._conn.commit()
            return int(cursor.lastrowid)

    def list_pending_media(self) -> list[tuple[int, str]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, payload FROM pending_media_requests ORDER BY id"
            ).fetchall()
        return [(row["id"], row["payload"]) for row in rows]

    def delete_pending_media(self, request_id: int) -> bool:
        with self._lock:
            cursor = self._conn.execute(
                "DELETE FROM pending_media_requests WHERE id = ?",
                (request_id,),
            )
            self._conn.commit()
            return cursor.rowcount > 0

    # -- per-download log (Stage 7) ------------------------------------------
    # Timestamped attempts/retries/errors/state changes, bounded per
    # download. Written by the manager/engine/media paths via
    # log_event(); read by the log viewer + Properties. Messages must
    # never contain credentials (callers log statuses, not headers).

    def log_event(
        self, download_id: int, message: str, *, level: str = "info"
    ) -> None:
        """Append a log entry, pruning beyond the per-download cap."""
        if level not in LOG_LEVELS:
            level = "info"
        with self._lock:
            self._conn.execute(
                "INSERT INTO download_log "
                "(download_id, level, message, created_at) "
                "VALUES (?, ?, ?, ?)",
                (download_id, level, str(message)[:2000], _now()),
            )
            self._conn.execute(
                """
                DELETE FROM download_log
                WHERE download_id = ? AND id NOT IN (
                    SELECT id FROM download_log
                    WHERE download_id = ?
                    ORDER BY id DESC LIMIT ?
                )
                """,
                (download_id, download_id, MAX_LOG_ENTRIES_PER_DOWNLOAD),
            )
            self._conn.commit()

    def list_log(
        self,
        download_id: int | None = None,
        *,
        level: str | None = None,
        limit: int = 1000,
    ) -> list[LogEntry]:
        """Log entries oldest-first, optionally filtered."""
        query = (
            "SELECT l.*, d.filename AS filename FROM download_log l "
            "LEFT JOIN downloads d ON d.id = l.download_id"
        )
        clauses: list[str] = []
        params: list[object] = []
        if download_id is not None:
            clauses.append("l.download_id = ?")
            params.append(download_id)
        if level in LOG_LEVELS:
            clauses.append("l.level = ?")
            params.append(level)
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        # Latest `limit` entries, presented chronologically.
        query += " ORDER BY l.id DESC LIMIT ?"
        params.append(max(1, int(limit)))
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
        return [LogEntry._from_row(row) for row in reversed(rows)]

    def clear_log(self, download_id: int | None = None) -> int:
        with self._lock:
            if download_id is None:
                cursor = self._conn.execute("DELETE FROM download_log")
            else:
                cursor = self._conn.execute(
                    "DELETE FROM download_log WHERE download_id = ?",
                    (download_id,),
                )
            self._conn.commit()
            return cursor.rowcount

    # -- schedules (Stage 5) -------------------------------------------------
    # Schedules live in SQLite alongside the queue they control: one
    # crash-safe store, restored together on launch, and editable from
    # CLI/GUI without settings-file merge semantics.

    def create_schedule(
        self,
        *,
        name: str,
        enabled: bool = True,
        days: frozenset[int] | set[int],
        start_time: time,
        stop_time: time,
        on_window_end: str = "pause_active",
        max_parallel_override: int | None = None,
        rate_limit_bps_override: int | None = None,
    ) -> int:
        now = _now()
        with self._lock:
            cursor = self._conn.execute(
                """
                INSERT INTO schedules (name, enabled, days, start_time,
                    stop_time, on_window_end, max_parallel_override,
                    rate_limit_bps_override, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    name,
                    int(enabled),
                    ",".join(str(d) for d in sorted(days)),
                    start_time.isoformat(timespec="minutes"),
                    stop_time.isoformat(timespec="minutes"),
                    on_window_end,
                    max_parallel_override,
                    rate_limit_bps_override,
                    now,
                    now,
                ),
            )
            self._conn.commit()
            return int(cursor.lastrowid)

    def update_schedule(self, schedule_id: int, **fields: object) -> None:
        """Update schedule columns (days/times converted as needed)."""
        allowed = {
            "name", "enabled", "days", "start_time", "stop_time",
            "on_window_end", "max_parallel_override",
            "rate_limit_bps_override",
        }
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"Unknown schedule columns: {sorted(unknown)}")
        if not fields:
            return
        converted: dict[str, object] = {}
        for key, value in fields.items():
            if key == "days":
                value = ",".join(str(d) for d in sorted(value))  # type: ignore[arg-type]
            elif key in ("start_time", "stop_time") and isinstance(value, time):
                value = value.isoformat(timespec="minutes")
            elif key == "enabled":
                value = int(bool(value))
            converted[key] = value
        assignments = ", ".join(f"{name} = ?" for name in converted)
        with self._lock:
            self._conn.execute(
                f"UPDATE schedules SET {assignments}, updated_at = ? "
                f"WHERE id = ?",
                (*converted.values(), _now(), schedule_id),
            )
            self._conn.commit()

    def get_schedule(self, schedule_id: int) -> ScheduleRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM schedules WHERE id = ?", (schedule_id,)
            ).fetchone()
        return ScheduleRecord._from_row(row) if row else None

    def list_schedules(self) -> list[ScheduleRecord]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM schedules ORDER BY id"
            ).fetchall()
        return [ScheduleRecord._from_row(row) for row in rows]

    def delete_schedule(self, schedule_id: int) -> bool:
        with self._lock:
            cursor = self._conn.execute(
                "DELETE FROM schedules WHERE id = ?", (schedule_id,)
            )
            self._conn.commit()
            return cursor.rowcount > 0
