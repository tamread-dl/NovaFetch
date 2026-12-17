"""Core data models and exceptions for the NovaFetch download engine.

This module is deliberately dependency-free (stdlib only) so every other
engine module can import from it without creating cycles.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum, IntEnum
from pathlib import Path


class DownloadError(Exception):
    """A download failed in a way the user should be told about."""


class InvalidURLError(DownloadError, ValueError):
    """The supplied URL is malformed or uses an unsupported scheme."""


class DownloadState(str, Enum):
    """Lifecycle state of a download, persisted in SQLite.

    ``INTERRUPTED`` is a download found in ``DOWNLOADING`` state at
    startup whose owning process is gone (crash, kill, power loss). It is
    deliberately distinct from ``PAUSED`` (a deliberate user action) so
    the UI can offer "resume interrupted downloads?" on launch, IDM-style,
    while treating it as paused for scheduling purposes: it never
    auto-starts and resumes exactly like a paused download.
    """

    QUEUED = "queued"
    DOWNLOADING = "downloading"
    PAUSED = "paused"
    INTERRUPTED = "interrupted"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"

    @property
    def is_resumable(self) -> bool:
        """True if a download in this state may be resumed from disk."""
        return self in (
            DownloadState.QUEUED,
            DownloadState.DOWNLOADING,  # e.g. after a crash
            DownloadState.PAUSED,
            DownloadState.INTERRUPTED,
            DownloadState.FAILED,
            DownloadState.CANCELLED,
        )


class Priority(IntEnum):
    """Queue priority (Stage 5). Higher runs first when a slot frees.

    Non-preemptive by design: raising a queued download to ``HIGH``
    jumps it ahead of other *queued* downloads but never pauses one
    already running — preemption would churn connections and surprise
    the user mid-transfer.
    """

    LOW = 0
    NORMAL = 1
    HIGH = 2

    @property
    def label(self) -> str:
        return self.name.capitalize()

    @classmethod
    def coerce(cls, value: "Priority | int | str | None") -> "Priority":
        """Best-effort conversion from DB/UI values; NORMAL if unknown."""
        if isinstance(value, cls):
            return value
        if isinstance(value, str):
            try:
                return cls[value.strip().upper()]
            except KeyError:
                return cls.NORMAL
        try:
            return cls(int(value))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return cls.NORMAL


def as_local_naive(moment: datetime | None) -> datetime | None:
    """Normalise a datetime to local wall-clock (naive) for storage.

    Scheduled times are a local-time concept ("start at 23:00"), so the
    DB stores naive local ISO strings. Aware datetimes are converted to
    local time and stripped of tzinfo; naive ones pass through.
    """
    if moment is None:
        return None
    if moment.tzinfo is not None:
        moment = moment.astimezone().replace(tzinfo=None)
    return moment


@dataclass
class Segment:
    """One byte range of a file, downloaded by a single connection.

    ``end`` is exclusive, so the segment covers ``[start, end)`` and the
    HTTP Range header is ``bytes=<start+downloaded>-<end-1>``. ``end`` may
    shrink while the segment is being downloaded when an idle worker steals
    the tail (see :func:`novafetch.engine.planner.split_segment`); the owning
    worker re-checks ``end`` after every chunk and never writes past it.
    """

    start: int
    end: int
    downloaded: int = 0

    @property
    def length(self) -> int:
        """Total bytes in this segment."""
        return self.end - self.start

    @property
    def remaining(self) -> int:
        """Bytes still to fetch in this segment."""
        return max(0, self.length - self.downloaded)

    @property
    def next_offset(self) -> int:
        """Absolute file offset of the next byte to fetch/write."""
        return self.start + self.downloaded

    @property
    def is_complete(self) -> bool:
        """True when every byte of the segment is on disk."""
        return self.downloaded >= self.length


@dataclass
class DownloadSpec:
    """Everything needed to start (or resume) one download.

    ``filename`` is optional: when omitted it is derived from the server's
    ``Content-Disposition`` header or the URL. ``connections`` is the
    *maximum* parallel connections (clamped to 1..32); with ``auto_tune``
    the engine starts below it and only scales up while extra connections
    demonstrably help. ``rate_limit_bps`` caps this download only; a shared
    global limiter can additionally be passed to the downloader.

    ``max_connections_per_host`` caps concurrent connections to one host
    (scheme+host+port) across *all* downloads in the process; ``None`` uses
    the host limiter's default. ``connect_timeout`` bounds establishing a
    connection; ``stall_timeout`` bounds how long a connection may deliver
    no bytes before it is aborted and its segment retried.
    """

    url: str
    dest_dir: Path
    filename: str | None = None
    connections: int = 8
    headers: dict[str, str] = field(default_factory=dict)
    cookies: dict[str, str] = field(default_factory=dict)
    #: Proxy URL for this download. ``None`` = inherit the global
    #: proxy (manager applies it at run time); ``""`` = explicitly
    #: no proxy; otherwise the URL (credentials embedded, memory
    #: only — never persisted).
    proxy: str | None = None
    #: Per-download HTTP auth (Stage 7). Password is memory-only,
    #: like headers/cookies; ``auth_method`` is basic | digest.
    auth_username: str = ""
    auth_password: str = ""
    auth_method: str = "basic"
    max_retries: int = 5
    rate_limit_bps: int | None = None
    expected_sha256: str | None = None
    max_connections_per_host: int | None = None
    auto_tune: bool = True
    connect_timeout: float = 15.0
    stall_timeout: float = 30.0
    #: Queue priority; see :class:`Priority` (non-preemptive).
    priority: Priority = Priority.NORMAL
    #: One-time scheduled start (local time). The queue pump will not
    #: start the download before this moment; the scheduler service
    #: starts it when due while the app is running. Cleared once the
    #: download is started (manually or by the scheduler).
    scheduled_at: datetime | None = None
    #: "file" (engine) or "media" (Stage 7 stream capture). Media
    #: downloads carry their persisted media choice in ``media``
    #: (a JSON-able dict, never containing headers/cookies); the
    #: manager routes them to the media downloader.
    kind: str = "file"
    media: dict | None = None

    def __post_init__(self) -> None:
        self.dest_dir = Path(self.dest_dir)
        self.connections = max(1, min(32, int(self.connections)))
        self.max_retries = max(0, int(self.max_retries))
        if self.rate_limit_bps is not None and self.rate_limit_bps <= 0:
            self.rate_limit_bps = None
        if self.max_connections_per_host is not None:
            self.max_connections_per_host = max(
                1, int(self.max_connections_per_host)
            )
        self.connect_timeout = max(0.1, float(self.connect_timeout))
        self.stall_timeout = max(0.1, float(self.stall_timeout))
        if self.auth_method not in ("basic", "digest"):
            self.auth_method = "basic"
        self.auth_username = str(self.auth_username or "")
        self.auth_password = str(self.auth_password or "")
        self.priority = Priority.coerce(self.priority)
        self.scheduled_at = as_local_naive(self.scheduled_at)


@dataclass(frozen=True)
class ProgressSnapshot:
    """Point-in-time progress, handed to the UI/CLI progress callback."""

    downloaded_bytes: int
    total_bytes: int | None
    speed_bps: float
    eta_seconds: float | None
    active_connections: int
    state: DownloadState
    #: Media downloads only: segment-granularity progress.
    segments_done: int | None = None
    segments_total: int | None = None

    @property
    def percent(self) -> float | None:
        """Completion percentage, or None when the total size is unknown."""
        if not self.total_bytes:
            return None
        return min(100.0, self.downloaded_bytes * 100.0 / self.total_bytes)


@dataclass(frozen=True)
class DownloadResult:
    """Outcome of a :meth:`Downloader.run` call.

    ``run`` returns a result for every terminal/paused outcome instead of
    raising; it only raises for programming/validation errors (bad URL,
    unsupported scheme). ``final_path`` is set only when ``state`` is
    :attr:`DownloadState.COMPLETED`. ``error`` carries the failure message
    when ``state`` is :attr:`DownloadState.FAILED`.
    """

    state: DownloadState
    final_path: Path | None
    downloaded_bytes: int
    total_bytes: int | None
    error: str | None = None
    #: Media downloads with separate audio+video kept unmuxed: the
    #: additional track files beside ``final_path``.
    extra_paths: tuple[Path, ...] = ()
    #: Human note worth surfacing (e.g. "kept separate audio/video
    #: tracks because ffmpeg was not found").
    note: str | None = None

    @property
    def succeeded(self) -> bool:
        return self.state is DownloadState.COMPLETED
