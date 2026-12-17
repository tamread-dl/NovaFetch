"""The multi-connection download core.

Design (see ARCHITECTURE.md):

- **Offset writes, no merge step.** The file is created as ``<name>.part``,
  preallocated to full size; each connection worker writes its segment at
  its byte offset through its own file handle. Completion is an atomic
  rename ``.part`` → final name.
- **Dynamic segmentation.** Idle workers steal the tail of the largest
  remaining segment, so a slow connection never stalls the tail.
- **Graceful fallback.** No range support (or unknown size) → single-stream
  mode. A server that advertises ranges but answers ``200`` to a ranged
  request triggers an automatic restart in single-stream mode.
- **Respect the server.** 429/503 halve the active connection limit and
  honour ``Retry-After``; other transient failures retry per segment with
  exponential backoff and jitter. A process-wide per-host cap bounds total
  connections to one origin across concurrent downloads.
- **Auto-tuning.** Ranged downloads start at a modest connection count and
  scale up only while aggregate throughput measurably improves; when extra
  connections stop helping, the limit settles back (see
  :mod:`novafetch.engine.tuning`). A 429/503 reduction becomes a hard
  ceiling the tuner never re-exceeds.
- **Stall detection.** A connection delivering no bytes for
  ``spec.stall_timeout`` seconds is aborted and its segment retried,
  instead of hanging on a slow-drip server forever.
- **Resume / crash recovery.** Segment state persists to SQLite
  periodically during the download (time- and byte-triggered) and on
  every pause/cancel/failure, in one transaction with the download row.
  Write-then-record ordering is strict: buffered bytes are flushed to the
  OS before they count toward segment progress, and the ``.part`` file
  is fsynced before any persist records those counts — so neither a
  process crash (kill -9) nor a power loss can leave the DB claiming
  bytes the disk doesn't have. Persists are coalesced by the
  interval/byte thresholds, which bounds the fsync rate; periodic
  persists run in a thread so workers never block on fsync. A fresh
  :class:`Downloader` given the same spec (or an explicit ``record_id``)
  revalidates the remote file (see :func:`_partial_is_trusted`) and
  continues from the ``.part`` file; if the remote file changed, the
  partial is discarded and the download restarts cleanly — two versions
  of a file are never spliced. A missing ``.part`` restarts from zero
  keeping the record; a truncated ``.part`` clamps segment counts to
  bytes that can actually be present.
- **Memory discipline.** Fixed 256 KiB chunks, coalesced into bounded
  write buffers streamed to disk; file size does not affect RAM use.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import time
from collections import deque
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlparse

import httpx

from ..storage.db import DownloadRecord, DownloadStore
from .filenames import resolve_collision, sanitize_filename
from .hostlimit import HostConnectionLimiter, HostKey, default_host_limiter, host_key
from .models import (
    DownloadError,
    DownloadResult,
    DownloadSpec,
    DownloadState,
    InvalidURLError,
    ProgressSnapshot,
    Segment,
)
from .planner import (
    DEFAULT_MIN_SEGMENT_SIZE,
    DEFAULT_MIN_SPLIT_REMAINING,
    plan_segments,
    split_segment,
)
from .probe import IDENTITY_ENCODING, ProbeResult, probe
from .ratelimit import TokenBucket
from .retry import RetryPolicy, is_retryable_status, parse_retry_after
from .tuning import ConnectionTuner

logger = logging.getLogger(__name__)

CHUNK_SIZE = 256 * 1024
#: Coalesce network chunks into disk writes of at least this size.
WRITE_BUFFER_SIZE = 256 * 1024
from .. import __version__ as _APP_VERSION

USER_AGENT = f"NovaFetch/{_APP_VERSION}"

ProgressCallback = Callable[[ProgressSnapshot], None]


class _TransientError(Exception):
    """Retryable failure (connection drop, 5xx, 429...)."""

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


class _FatalError(Exception):
    """Non-retryable failure (404, 403, size mismatch...)."""


class _RangeNotHonoured(Exception):
    """Server claimed range support but answered a ranged GET with 200."""


def _comparable_etag(etag: str | None) -> str | None:
    """Strong ETag or None. Weak ETags (``W/...``) don't guarantee byte
    identity, so they are not trusted for resume decisions."""
    if not etag or etag.startswith("W/"):
        return None
    return etag


def _partial_is_trusted(
    existing: DownloadRecord, probed: ProbeResult
) -> bool:
    """May bytes from a previous run be kept, given a fresh probe?

    Policy (never splice two versions of a file):

    - Size known on both sides and different → changed, restart.
    - Strong ETag on both sides → trust iff equal.
    - ETag on both sides but weak on either: byte identity is not
      guaranteed, so only a matching Last-Modified can vouch for the
      partial; size alone cannot.
    - Else Last-Modified on both sides → trust iff equal.
    - Else size known on both sides (and equal, per above) → trust.
    - Else (no comparable validator and size unknown on either side)
      → restart: there is no evidence the partial matches the remote.
    """
    if (
        existing.total_size is not None
        and probed.total_size is not None
        and existing.total_size != probed.total_size
    ):
        return False
    if existing.etag and probed.etag:
        old_etag = _comparable_etag(existing.etag)
        new_etag = _comparable_etag(probed.etag)
        if old_etag is not None and new_etag is not None:
            return old_etag == new_etag
        if existing.last_modified and probed.last_modified:
            return existing.last_modified == probed.last_modified
        return False
    if existing.last_modified and probed.last_modified:
        return existing.last_modified == probed.last_modified
    return existing.total_size is not None and probed.total_size is not None


class _SpeedTracker:
    """Exponentially-weighted moving average of throughput."""

    def __init__(self) -> None:
        self._ema = 0.0
        self._last_time = time.monotonic()
        self._last_bytes = 0

    def reset(self, downloaded: int) -> None:
        self._ema = 0.0
        self._last_time = time.monotonic()
        self._last_bytes = downloaded

    def sample(self, downloaded: int) -> float:
        now = time.monotonic()
        dt = now - self._last_time
        if dt >= 0.1:
            instant = max(0, downloaded - self._last_bytes) / dt
            self._ema = instant if self._ema == 0 else 0.7 * self._ema + 0.3 * instant
            self._last_time = now
            self._last_bytes = downloaded
        return self._ema


def validate_url(url: str) -> None:
    """Reject malformed URLs and unsupported schemes before any I/O."""
    parsed = urlparse(url)
    if parsed.scheme == "ftp":
        raise NotImplementedError(
            "FTP downloads are not supported yet (planned for a later stage); "
            "only http:// and https:// URLs can be downloaded."
        )
    if parsed.scheme not in ("http", "https"):
        raise InvalidURLError(
            f"Unsupported URL scheme {parsed.scheme!r}: only http and https "
            "are supported."
        )
    if not parsed.netloc:
        raise InvalidURLError(f"URL has no host: {url!r}")


class Downloader:
    """Downloads one file at a time; create one instance per download.

    ``store`` defaults to the per-user SQLite database. ``shared_rate_limiter``
    optionally caps aggregate bandwidth across downloaders; a per-download
    cap comes from :attr:`DownloadSpec.rate_limit_bps`. ``host_limiter``
    defaults to the process-wide per-host connection limiter, so concurrent
    downloaders share one cap per origin. ``tune_interval`` is how often
    the connection-count auto-tuner re-evaluates throughput.
    ``persist_interval`` / ``persist_bytes`` bound how much progress a
    hard crash can lose: segment state is flushed to SQLite (after an
    fsync of the ``.part`` file) at least every ``persist_interval``
    seconds and every ``persist_bytes`` downloaded, whichever comes
    first. ``persist_bytes=None`` disables the byte trigger.
    """

    def __init__(
        self,
        store: DownloadStore | None = None,
        shared_rate_limiter: TokenBucket | None = None,
        *,
        host_limiter: HostConnectionLimiter | None = None,
        chunk_size: int = CHUNK_SIZE,
        write_buffer_size: int = WRITE_BUFFER_SIZE,
        min_segment_size: int = DEFAULT_MIN_SEGMENT_SIZE,
        min_split_remaining: int = DEFAULT_MIN_SPLIT_REMAINING,
        retry_policy: RetryPolicy | None = None,
        progress_interval: float = 0.25,
        persist_interval: float = 2.0,
        persist_bytes: int | None = 8 * 1024 * 1024,
        tune_interval: float = 2.0,
    ) -> None:
        self._store = store
        self._owns_store = store is None
        self._shared_limiter = shared_rate_limiter
        self._host_limiter = host_limiter or default_host_limiter()
        self._chunk_size = chunk_size
        self._write_buffer_size = max(1, int(write_buffer_size))
        self._min_segment_size = min_segment_size
        self._min_split_remaining = min_split_remaining
        self._retry_policy = retry_policy or RetryPolicy()
        self._progress_interval = progress_interval
        self._persist_interval = max(0.05, float(persist_interval))
        self._persist_bytes = (
            max(1, int(persist_bytes)) if persist_bytes else None
        )
        self._tune_interval = max(0.05, float(tune_interval))

        self._running = False
        self._last_spec: DownloadSpec | None = None
        self._last_callback: ProgressCallback | None = None
        self._last_record_id: int | None = None

        # Per-run state, (re)initialised in run().
        self._stop_event: asyncio.Event | None = None
        self._stop_reason: str | None = None  # pause | cancel | error | range
        self._fatal_error: str | None = None
        self._record_id: int | None = None
        self._segments: list[Segment] = []
        self._total_size: int | None = None
        self._downloaded = 0
        # Network bytes received (incl. buffered/discarded/re-fetched).
        # The auto-tuner samples this, not flushed bytes: write buffering
        # would otherwise make early intervals look artificially slow.
        self._received = 0
        self._active_connections = 0
        self._speed = _SpeedTracker()
        self._tuner: ConnectionTuner | None = None
        self._host_key: HostKey | None = None
        self._host_cap: int | None = None
        self._part_path: Path | None = None
        # Segments loaded from the store for a resumed record.
        self._resumed_segments: list[Segment] = []
        # True once _prepare_part_file made self._segments authoritative;
        # before that, _persist must not overwrite stored segment state
        # (e.g. cancellation during the probe).
        self._state_loaded = False
        self._last_persist_at = 0.0
        self._last_persist_bytes = 0
        self._last_fsynced_bytes = -1

    # -- public control ----------------------------------------------------

    def pause(self) -> None:
        """Stop workers after their current chunk; state stays resumable.

        The pending :meth:`run` call returns a result with state
        :attr:`DownloadState.PAUSED`. Safe to call from a progress callback
        or another thread/task.
        """
        self._request_stop("pause")

    def cancel(self) -> None:
        """Stop workers; the ``.part`` file and state are kept on disk.

        The pending :meth:`run` call returns state
        :attr:`DownloadState.CANCELLED` and no final file is produced.
        """
        self._request_stop("cancel")

    async def resume(
        self, on_progress: ProgressCallback | None = None
    ) -> DownloadResult:
        """Continue the most recent spec given to :meth:`run` on this instance."""
        if self._last_spec is None:
            raise RuntimeError("Nothing to resume: run() has not been called yet")
        return await self.run(
            self._last_spec,
            on_progress or self._last_callback,
            record_id=self._last_record_id,
        )

    def close(self) -> None:
        """Close the internally-created store, if any."""
        if self._owns_store and self._store is not None:
            self._store.close()
            self._store = None

    def _request_stop(self, reason: str) -> None:
        # First stop wins, except cancel may override a pending pause.
        if self._stop_reason is None or (
            reason == "cancel" and self._stop_reason == "pause"
        ):
            self._stop_reason = reason
        if self._stop_event is not None:
            self._stop_event.set()

    @property
    def _store_or_default(self) -> DownloadStore:
        if self._store is None:
            self._store = DownloadStore()
        return self._store

    def _log(self, message: str, *, level: str = "info") -> None:
        """Persist a per-download log entry (Stage 7); never fatal,
        never contains credentials (statuses/attempts only)."""
        if self._record_id is None:
            return
        try:
            self._store_or_default.log_event(
                self._record_id, message, level=level
            )
        except Exception:
            logger.exception("download log write failed")

    # -- main entry point --------------------------------------------------

    async def run(
        self,
        spec: DownloadSpec,
        on_progress: ProgressCallback | None = None,
        *,
        record_id: int | None = None,
    ) -> DownloadResult:
        """Download ``spec`` to completion, pause, cancel, or failure.

        Resumes automatically when a matching unfinished download (same
        URL, destination, and filename) exists in the store with its
        ``.part`` file intact and the remote file unchanged. With
        ``record_id`` the exact stored record is resumed instead (the
        manager/CLI path): its stored filename/paths are authoritative,
        and a record left in ``downloading`` state by a dead process is
        recovered as interrupted and continued.

        Raises :class:`InvalidURLError` for bad URLs,
        :class:`NotImplementedError` for FTP, and ``ValueError`` for an
        unknown ``record_id``. Network/HTTP failures are reported as a
        result with state ``FAILED``, not raised. If the surrounding
        task is cancelled, state is persisted as paused and
        ``CancelledError`` propagates.
        """
        validate_url(spec.url)
        from ..services.proxy import proxy_error

        bad_proxy = proxy_error(spec.proxy)
        if bad_proxy:
            raise DownloadError(bad_proxy)
        if self._running:
            raise RuntimeError("This Downloader is already running a download")
        self._running = True
        self._last_spec = spec
        self._last_callback = on_progress
        self._last_record_id = record_id
        self._stop_event = asyncio.Event()
        self._stop_reason = None
        self._fatal_error = None
        self._record_id = None
        self._segments = []
        self._resumed_segments = []
        self._state_loaded = False
        self._part_path = None
        self._downloaded = 0
        self._received = 0
        self._active_connections = 0
        self._tuner = None
        self._last_persist_at = 0.0
        self._last_persist_bytes = 0
        self._last_fsynced_bytes = -1
        try:
            return await self._run_inner(spec, on_progress, record_id)
        except asyncio.CancelledError:
            self._persist(DownloadState.PAUSED)
            raise
        except OSError as exc:
            # Backstop for disk errors outside the segment loops
            # (mkdir, preallocation, finalize rename): run() reports
            # failures as results, never raw OSErrors.
            message = f"Disk error: {exc}"
            self._log(f"Failed: {message}", level="error")
            try:
                self._persist(DownloadState.FAILED, error=message)
            except Exception:
                logger.exception("could not persist disk-failure state")
            return DownloadResult(
                DownloadState.FAILED, None, self._downloaded,
                getattr(self, "_total_size", None), error=message,
            )
        finally:
            self._running = False

    async def _run_inner(
        self,
        spec: DownloadSpec,
        on_progress: ProgressCallback | None,
        record_id: int | None = None,
    ) -> DownloadResult:
        store = self._store_or_default
        record = None
        if record_id is not None:
            record = store.get_download(record_id)
            if record is None:
                raise ValueError(f"No download with id {record_id}")
            self._record_id = record.id
            if record.state is DownloadState.COMPLETED and Path(
                record.final_path
            ).exists():
                return DownloadResult(
                    DownloadState.COMPLETED,
                    Path(record.final_path),
                    record.downloaded_bytes,
                    record.total_size,
                )
        spec.dest_dir.mkdir(parents=True, exist_ok=True)
        dest_key = str(spec.dest_dir.resolve())

        client = httpx.AsyncClient(
            follow_redirects=True,
            # Proxy comes from explicit app/spec settings, never ambient
            # environment variables (which may also be malformed).
            trust_env=False,
            proxy=spec.proxy or None,
            auth=_spec_auth(spec),
            cookies=spec.cookies or None,
            headers={"User-Agent": USER_AGENT, **spec.headers, **IDENTITY_ENCODING},
            # httpx timeouts are the backstop (connect, header wait); the
            # primary stall guard is an asyncio timeout around chunk reads
            # in _stream_into_segment, which also catches slow-drip stalls.
            timeout=httpx.Timeout(
                connect=spec.connect_timeout,
                read=spec.stall_timeout,
                write=15.0,
                pool=15.0,
            ),
            limits=httpx.Limits(
                max_connections=spec.connections + 2,
                max_keepalive_connections=spec.connections + 2,
            ),
        )
        try:
            try:
                probed = await probe(spec.url, client=client)
            except DownloadError as exc:
                result = self._fail_before_start(spec, dest_key, str(exc))
                self._log(f"Probe failed: {exc}", level="error")
                return result

            # A provisional stored filename (manager-queued, not
            # user-chosen) must not shadow the server's probed name.
            if record is not None and not record.filename_explicit:
                filename = sanitize_filename(probed.filename)
            else:
                filename = sanitize_filename(
                    spec.filename or probed.filename
                )
            final_path, part_path, resumed = self._prepare_record(
                spec, dest_key, filename, probed, record_id
            )
            self._part_path = part_path
            self._total_size = probed.total_size
            ranged = bool(probed.supports_ranges and probed.total_size)
            self._prepare_part_file(spec, part_path, probed, ranged, resumed)
            self._state_loaded = True
            self._downloaded = sum(seg.downloaded for seg in self._segments)
            self._speed.reset(self._downloaded)
            self._persist(DownloadState.DOWNLOADING)
            self._log(
                "Downloading "
                f"({probed.total_size if probed.total_size is not None else '?'} bytes, "
                f"ranges={'yes' if ranged else 'no'}, "
                f"connections={spec.connections})"
            )
            self._emit(on_progress, DownloadState.DOWNLOADING)

            if probed.total_size == 0:
                return self._finalize(spec, final_path, part_path, on_progress)

            outcome = await self._execute(spec, client, probed, part_path, ranged, on_progress)
            if outcome == "range":
                self._log(
                    "Server ignored Range requests; restarting "
                    "single-stream", level="warning",
                )
                # Server lied about ranges: restart cleanly, single-stream.
                self._stop_reason = None
                self._stop_event = asyncio.Event()
                self._segments = [Segment(0, probed.total_size or 0)]
                self._downloaded = 0
                self._speed.reset(0)
                with open(part_path, "wb"):
                    pass
                self._persist(DownloadState.DOWNLOADING)
                outcome = await self._execute(
                    spec, client, probed, part_path, False, on_progress
                )

            if outcome == "error":
                message = self._fatal_error or "Download failed"
                self._log(f"Failed: {message}", level="error")
                self._persist(DownloadState.FAILED, error=message)
                self._emit(on_progress, DownloadState.FAILED)
                return DownloadResult(
                    DownloadState.FAILED, None, self._downloaded,
                    self._total_size, error=message,
                )
            if outcome in ("pause", "cancel"):
                state = (
                    DownloadState.PAUSED
                    if outcome == "pause"
                    else DownloadState.CANCELLED
                )
                self._persist(state)
                self._log(f"State: {state.value}")
                self._emit(on_progress, state)
                return DownloadResult(
                    state, None, self._downloaded, self._total_size
                )
            # outcome == "complete"
            if self._total_size is not None and self._downloaded != self._total_size:
                message = (
                    f"Size mismatch: got {self._downloaded} bytes, "
                    f"expected {self._total_size}"
                )
                self._persist(DownloadState.FAILED, error=message)
                self._emit(on_progress, DownloadState.FAILED)
                return DownloadResult(
                    DownloadState.FAILED, None, self._downloaded,
                    self._total_size, error=message,
                )
            return await self._verify_and_finalize(
                spec, final_path, part_path, on_progress
            )
        finally:
            await client.aclose()

    # -- setup helpers -----------------------------------------------------

    def _fail_before_start(
        self, spec: DownloadSpec, dest_key: str, message: str
    ) -> DownloadResult:
        """Record a probe failure so it shows in history, then report it."""
        store = self._store_or_default
        from .filenames import filename_from_url

        filename = sanitize_filename(spec.filename or filename_from_url(spec.url))
        existing = store.find_resumable(spec.url, dest_key, filename)
        if existing is not None:
            self._record_id = existing.id
            store.mark_failed(existing.id, message)
        else:
            final_path = spec.dest_dir / filename
            record_id = store.create_download(
                url=spec.url,
                filename=filename,
                dest_dir=dest_key,
                part_path=final_path.with_name(filename + ".part"),
                final_path=final_path,
                connections=spec.connections,
                priority=spec.priority,
                state=DownloadState.FAILED,
                expected_sha256=spec.expected_sha256,
            )
            self._record_id = record_id
            store.mark_failed(record_id, message)
        return DownloadResult(DownloadState.FAILED, None, 0, None, error=message)

    def _prepare_record(
        self,
        spec: DownloadSpec,
        dest_key: str,
        filename: str,
        probed: ProbeResult,
        record_id: int | None = None,
    ) -> tuple[Path, Path, bool]:
        """Find/create the DB record; return (final, part, resumed?).

        Resume is only offered when the partial bytes are *trusted*
        (:func:`_partial_is_trusted`) and the ``.part`` file still
        exists. Otherwise the record is kept but reset to a clean
        restart — including the missing-``.part`` case, where there is
        simply nothing left to resume from.
        """
        store = self._store_or_default
        existing = (
            store.get_download(record_id)
            if record_id is not None
            else store.find_resumable(spec.url, dest_key, filename)
        )

        if existing is not None:
            self._record_id = existing.id
            self._resumed_segments = store.load_segments(existing.id)
            has_progress = existing.downloaded_bytes > 0 or any(
                seg.downloaded > 0 for seg in self._resumed_segments
            )
            if existing.state is DownloadState.DOWNLOADING:
                # Left behind by a process that no longer exists (or a
                # racing second instance, which will re-persist its own
                # state): recover as interrupted and continue from disk.
                logger.info(
                    "Recovering interrupted download #%d (%s)",
                    existing.id,
                    existing.filename,
                )
                store.update_download(
                    existing.id, state=DownloadState.INTERRUPTED
                )
            trusted = not has_progress or _partial_is_trusted(
                existing, probed
            )
            part_path = Path(existing.part_path)
            if trusted and (part_path.exists() or not has_progress):
                # Adopt the probed filename for a not-yet-started record
                # (manager queued it under a provisional URL-derived
                # name; the server's Content-Disposition wins). Never
                # rename once bytes are on disk.
                final_path = Path(existing.final_path)
                if (
                    not has_progress
                    and not existing.filename_explicit
                    and filename != existing.filename
                ):
                    part_path.unlink(missing_ok=True)
                    final_path = self._free_final_path(
                        Path(existing.dest_dir), filename
                    )
                    part_path = final_path.with_name(
                        final_path.name + ".part"
                    )
                    store.update_download(
                        existing.id,
                        filename=filename,
                        final_path=str(final_path),
                        part_path=str(part_path),
                    )
                store.update_download(
                    existing.id,
                    state=DownloadState.DOWNLOADING,
                    final_url=probed.final_url,
                    total_size=probed.total_size
                    if probed.total_size is not None
                    else existing.total_size,
                    etag=probed.etag or existing.etag,
                    last_modified=probed.last_modified
                    or existing.last_modified,
                    connections=spec.connections,
                    rate_limit_bps=spec.rate_limit_bps,
                    error=None,
                )
                return final_path, part_path, has_progress
            if has_progress and not trusted:
                logger.info(
                    "Remote file changed for download #%d; discarding "
                    "partial and restarting",
                    existing.id,
                )
            elif has_progress and not part_path.exists():
                logger.info(
                    "Partial file missing for download #%d; restarting "
                    "from zero",
                    existing.id,
                )

        # Fresh start (or untrusted/missing partial): collision-free name.
        if existing is not None:
            Path(existing.part_path).unlink(missing_ok=True)
            dest_dir = Path(existing.dest_dir)
            # Restart under the stored name when resuming by id (the
            # user/manager chose it); probed name for a fresh match.
            restart_name = (
                existing.filename if record_id is not None else filename
            )
        else:
            dest_dir = spec.dest_dir
            restart_name = filename
        final_path = self._free_final_path(dest_dir, restart_name)
        part_path = final_path.with_name(final_path.name + ".part")
        if existing is not None:
            self._resumed_segments = []
            # filename stays as stored: it is the find_resumable() key,
            # while final_path may carry a collision suffix.
            store.save_state(
                existing.id,
                [],
                state=DownloadState.DOWNLOADING,
                final_url=probed.final_url,
                final_path=str(final_path),
                part_path=str(part_path),
                total_size=probed.total_size,
                downloaded_bytes=0,
                etag=probed.etag,
                last_modified=probed.last_modified,
                connections=spec.connections,
                rate_limit_bps=spec.rate_limit_bps,
                error=None,
            )
        else:
            self._record_id = store.create_download(
                url=spec.url,
                # Requested/probed name (find_resumable key); final_path
                # may differ by a collision suffix.
                filename=filename,
                dest_dir=dest_key,
                part_path=part_path,
                final_path=final_path,
                total_size=probed.total_size,
                final_url=probed.final_url,
                etag=probed.etag,
                last_modified=probed.last_modified,
                connections=spec.connections,
                rate_limit_bps=spec.rate_limit_bps,
                filename_explicit=spec.filename is not None,
                priority=spec.priority,
                state=DownloadState.DOWNLOADING,
                expected_sha256=spec.expected_sha256,
            )
        return final_path, part_path, False

    @staticmethod
    def _free_final_path(dest_dir: Path, filename: str) -> Path:
        """First ``filename`` / ``name (n).ext`` with no final or .part file."""
        candidate = dest_dir / filename
        if not candidate.exists() and not candidate.with_name(
            candidate.name + ".part"
        ).exists():
            return candidate
        stem, suffix = candidate.stem, candidate.suffix
        for index in range(1, 10_000):
            candidate = dest_dir / f"{stem} ({index}){suffix}"
            if not candidate.exists() and not candidate.with_name(
                candidate.name + ".part"
            ).exists():
                return candidate
        raise FileExistsError(f"Could not find a free filename in {dest_dir}")

    def _prepare_part_file(
        self,
        spec: DownloadSpec,
        part_path: Path,
        probed: ProbeResult,
        ranged: bool,
        resumed: bool,
    ) -> None:
        """Create/resume the .part file and initialise segment state."""
        total = probed.total_size
        if total == 0:
            part_path.write_bytes(b"")
            self._segments = []
            return

        if not ranged:
            # Single-stream: no byte-range resume is possible, restart at 0.
            # Keeping a trusted prefix would save nothing — without
            # ranges the server sends the whole body anyway — and
            # splicing prefix + streamed tail risks mixing versions if
            # validators were absent. (If the server later gains range
            # support, the persisted prefix segment lets a future run
            # convert to ranged resume and keep the prefix.)
            with open(part_path, "wb"):
                pass
            self._segments = [Segment(0, total or 0)]
            return

        assert total is not None  # ranged implies known size
        loaded = self._resumed_segments if resumed else []
        part_size = part_path.stat().st_size if part_path.exists() else 0

        # Clamp recorded counts to bytes that can actually be in the
        # file. Sparse preallocation means part_size == total proves
        # nothing about holes, but a *truncated* .part (part_size <
        # total) proves bytes at offsets >= part_size are gone, so any
        # segment count reaching past it must be rewound. Counts below
        # part_size are trusted: they were flushed (and fsynced before
        # being recorded) by the previous run.
        clamped = [
            Segment(
                seg.start,
                seg.end,
                max(0, min(seg.downloaded, seg.length, part_size - seg.start)),
            )
            for seg in loaded
        ]
        if clamped != loaded:
            logger.info(
                "Partial file truncated (%d bytes on disk); clamped "
                "segment progress for download #%s",
                part_size,
                self._record_id,
            )

        if self._segments_valid(clamped, total):
            self._segments = clamped
        elif (
            len(clamped) == 1
            and clamped[0].start == 0
            and 0 < clamped[0].downloaded < total
        ):
            # Previous single-stream prefix: keep those bytes, plan the rest.
            self._segments = self._segments_with_prefix(
                total, spec.connections, clamped[0].downloaded
            )
        else:
            self._segments = plan_segments(
                total, spec.connections, self._min_segment_size
            )

        # Preallocate to full size (sparse where the FS supports it);
        # truncate() preserves any resumed bytes below the new size.
        with open(part_path, "r+b" if part_path.exists() else "w+b") as fh:
            fh.truncate(total)
            try:
                os.posix_fallocate(fh.fileno(), 0, total)  # type: ignore[attr-defined]
            except (AttributeError, OSError):
                pass  # Windows / unsupported FS: sparse file is fine

    @staticmethod
    def _segments_valid(segments: list[Segment], total: int) -> bool:
        if not segments:
            return False
        position = 0
        for seg in sorted(segments, key=lambda s: s.start):
            if seg.start != position or seg.end <= seg.start or seg.end > total:
                return False
            if not 0 <= seg.downloaded <= seg.length:
                return False
            position = seg.end
        return position == total

    def _segments_with_prefix(
        self, total: int, connections: int, prefix: int
    ) -> list[Segment]:
        segments = plan_segments(total, connections, self._min_segment_size)
        remaining_prefix = prefix
        for seg in segments:
            take = min(seg.length, remaining_prefix)
            seg.downloaded = take
            remaining_prefix -= take
        return segments

    # -- execution ---------------------------------------------------------

    async def _execute(
        self,
        spec: DownloadSpec,
        client: httpx.AsyncClient,
        probed: ProbeResult,
        part_path: Path,
        ranged: bool,
        on_progress: ProgressCallback | None,
    ) -> str:
        """Run workers to completion/stop; return the outcome keyword."""
        buckets = [
            bucket
            for bucket in (
                self._shared_limiter,
                TokenBucket(spec.rate_limit_bps)
                if spec.rate_limit_bps
                else None,
            )
            if bucket is not None and not bucket.is_unlimited
        ]
        # Cap applies to the host actually serving bytes (post-redirect).
        self._host_key = host_key(probed.final_url)
        self._host_cap = spec.max_connections_per_host

        helpers = [
            asyncio.create_task(self._progress_loop(on_progress)),
            asyncio.create_task(self._persist_loop()),
        ]
        if ranged:
            self._pending: deque[Segment] = deque(
                seg for seg in self._segments if not seg.is_complete
            )
            self._in_progress: set[int] = set()  # id(segment)
            self._tuner = (
                ConnectionTuner(spec.connections)
                if spec.auto_tune and spec.connections > 1
                else None
            )
            self._connection_limit = (
                self._tuner.limit if self._tuner is not None else spec.connections
            )
            self._gate = asyncio.Event()
            workers = [
                asyncio.create_task(
                    self._worker(spec, client, probed, part_path, buckets)
                )
                for _ in range(spec.connections)
            ]
            if self._tuner is not None:
                helpers.append(asyncio.create_task(self._tune_loop()))
        else:
            self._tuner = None
            workers = [
                asyncio.create_task(
                    self._download_single(spec, client, probed, part_path, buckets)
                )
            ]
        try:
            await asyncio.gather(*workers)
        finally:
            for helper in helpers:
                helper.cancel()
            await asyncio.gather(*helpers, return_exceptions=True)

        if self._fatal_error is not None:
            return "error"
        if self._stop_reason in ("pause", "cancel", "range"):
            return self._stop_reason
        if all(seg.is_complete for seg in self._segments):
            return "complete"
        self._fatal_error = "Download ended incomplete"
        return "error"

    async def _worker(
        self,
        spec: DownloadSpec,
        client: httpx.AsyncClient,
        probed: ProbeResult,
        part_path: Path,
        buckets: list[TokenBucket],
    ) -> None:
        while True:
            segment = await self._claim_segment()
            if segment is None:
                return
            try:
                await self._download_segment(
                    spec, client, probed, part_path, segment, buckets
                )
            finally:
                self._in_progress.discard(id(segment))
                self._gate.set()
            if self._stop_reason is not None:
                return

    async def _claim_segment(self) -> Segment | None:
        """Take the next segment, stealing a tail when the queue is empty.

        Returns ``None`` when no work remains that this worker could ever
        take (queue empty and nothing splittable), or when stopping.
        Workers blocked only by the (possibly reduced) connection limit
        wait instead of exiting, so pending segments are never orphaned.
        """
        while True:
            if self._stop_reason is not None:
                return None
            active = len(self._in_progress)
            if self._pending:
                if active < self._connection_limit:
                    segment = self._pending.popleft()
                    self._in_progress.add(id(segment))
                    return segment
            else:
                candidate = max(
                    (s for s in self._segments if id(s) in self._in_progress),
                    key=lambda s: s.remaining,
                    default=None,
                )
                splittable = (
                    candidate is not None
                    and candidate.remaining >= self._min_split_remaining
                )
                if splittable and active < self._connection_limit:
                    tail = split_segment(candidate, self._min_split_remaining)
                    if tail is not None:
                        self._segments.append(tail)
                        self._in_progress.add(id(tail))
                        return tail
                if not splittable:
                    return None
            # Blocked by the connection limit: wait for a release/limit
            # change/stop, with a timeout as a safety net.
            self._gate.clear()
            try:
                await asyncio.wait_for(self._gate.wait(), timeout=0.1)
            except TimeoutError:
                pass

    async def _download_segment(
        self,
        spec: DownloadSpec,
        client: httpx.AsyncClient,
        probed: ProbeResult,
        part_path: Path,
        segment: Segment,
        buckets: list[TokenBucket],
    ) -> None:
        attempt = 0
        while not segment.is_complete:
            if self._stop_reason is not None:
                return
            try:
                await self._fetch_range(
                    spec, client, probed, part_path, segment, buckets
                )
                if segment.is_complete:
                    return
                if self._stop_reason is not None:
                    return
                raise _TransientError(
                    f"Connection closed early at byte {segment.next_offset} "
                    f"of segment [{segment.start}, {segment.end})"
                )
            except _RangeNotHonoured:
                self._request_stop("range")
                return
            except OSError as exc:
                # Disk full / permission / vanished folder: retrying
                # the segment cannot heal it. Fail the download with
                # a clear message instead of leaking a raw OSError
                # out of run() (found by the Stage 8 1 GiB soak on a
                # small tmpfs).
                self._fatal_error = f"Disk write failed: {exc}"
                self._log(f"Fatal error: {self._fatal_error}",
                          level="error")
                self._request_stop("error")
                return
            except _FatalError as exc:
                self._fatal_error = str(exc)
                self._log(f"Fatal error: {exc}", level="error")
                self._request_stop("error")
                return
            except _TransientError as exc:
                if attempt >= spec.max_retries:
                    self._fatal_error = (
                        f"Segment [{segment.start}, {segment.end}) failed "
                        f"after {attempt + 1} attempts: {exc}"
                    )
                    self._request_stop("error")
                    return
                if exc.status in (429, 503):
                    # Server is overloaded: back off and use fewer
                    # connections for the rest of this download. The
                    # reduced limit becomes a hard ceiling so the
                    # auto-tuner never climbs back into the throttle.
                    reduced = max(1, self._connection_limit // 2)
                    if self._tuner is not None:
                        reduced = self._tuner.set_ceiling(reduced)
                    if reduced != self._connection_limit:
                        logger.info(
                            "HTTP %s: connection limit %d -> %d "
                            "(hard ceiling for this download)",
                            exc.status,
                            self._connection_limit,
                            reduced,
                        )
                    self._connection_limit = reduced
                    self._gate.set()
                delay = self._retry_policy.delay_for(attempt, exc.retry_after)
                self._log(
                    f"Segment [{segment.start}, {segment.end}) attempt "
                    f"{attempt + 1} failed ({exc}); retrying in "
                    f"{delay:.1f}s", level="warning",
                )
                attempt += 1
                if not await self._interruptible_sleep(delay):
                    return

    async def _fetch_range(
        self,
        spec: DownloadSpec,
        client: httpx.AsyncClient,
        probed: ProbeResult,
        part_path: Path,
        segment: Segment,
        buckets: list[TokenBucket],
    ) -> None:
        offset = segment.next_offset
        headers = {"Range": f"bytes={offset}-{segment.end - 1}"}
        if not await self._acquire_host_slot():
            return  # stopping; caller observes the stop reason
        self._active_connections += 1
        try:
            async with client.stream(
                "GET", probed.final_url, headers=headers
            ) as response:
                self._check_status(response)
                if response.status_code == 200:
                    # Range ignored. Only acceptable if this segment is the
                    # whole file from byte 0; otherwise offsets would corrupt.
                    if not (
                        len(self._segments) == 1
                        and segment.start == 0
                        and offset == 0
                    ):
                        raise _RangeNotHonoured()
                elif response.status_code == 416:
                    if self._total_size is not None and offset >= self._total_size:
                        segment.downloaded = segment.length
                        return
                    raise _FatalError(
                        f"Server rejected range bytes={offset}- (HTTP 416)"
                    )
                elif response.status_code != 206:
                    raise _FatalError(
                        f"Unexpected HTTP {response.status_code} for ranged request"
                    )
                encoding = response.headers.get("content-encoding", "identity")
                if encoding.lower() != "identity":
                    # Offsets would refer to encoded bytes: fall back.
                    raise _RangeNotHonoured()
                await self._stream_into_segment(
                    response, part_path, segment, buckets,
                    stall_timeout=spec.stall_timeout,
                )
        except httpx.HTTPError as exc:
            raise _TransientError(f"Connection error: {exc}") from exc
        finally:
            self._active_connections -= 1
            await self._release_host_slot()

    async def _download_single(
        self,
        spec: DownloadSpec,
        client: httpx.AsyncClient,
        probed: ProbeResult,
        part_path: Path,
        buckets: list[TokenBucket],
    ) -> None:
        """Single-stream fallback: sequential write, retry restarts at 0."""
        segment = self._segments[0]
        attempt = 0
        while True:
            if self._stop_reason is not None:
                return
            try:
                await self._fetch_single(
                    spec, client, probed, part_path, segment, buckets
                )
                if self._stop_reason is not None:
                    return
                if (
                    self._total_size is not None
                    and segment.downloaded < self._total_size
                ):
                    raise _TransientError(
                        f"Connection closed early at {segment.downloaded} "
                        f"of {self._total_size} bytes"
                    )
                if self._total_size is None:
                    self._total_size = segment.downloaded
                    # Trim the grow-ahead end used for write buffering.
                    segment.end = segment.start + segment.downloaded
                else:
                    segment.end = max(segment.end, segment.downloaded)
                return
            except OSError as exc:
                # Disk full / permission: see _download_segment.
                self._fatal_error = f"Disk write failed: {exc}"
                self._log(f"Fatal error: {self._fatal_error}",
                          level="error")
                self._request_stop("error")
                return
            except _FatalError as exc:
                self._fatal_error = str(exc)
                self._request_stop("error")
                return
            except _TransientError as exc:
                if attempt >= spec.max_retries:
                    self._fatal_error = (
                        f"Download failed after {attempt + 1} attempts: {exc}"
                    )
                    self._request_stop("error")
                    return
                delay = self._retry_policy.delay_for(attempt, exc.retry_after)
                self._log(
                    f"Attempt {attempt + 1} failed ({exc}); retrying "
                    f"in {delay:.1f}s", level="warning",
                )
                attempt += 1
                if not await self._interruptible_sleep(delay):
                    return
                # No ranges: the only safe retry is from byte 0.
                segment.downloaded = 0
                self._downloaded = 0
                self._speed.reset(0)
                with open(part_path, "wb"):
                    pass

    async def _fetch_single(
        self,
        spec: DownloadSpec,
        client: httpx.AsyncClient,
        probed: ProbeResult,
        part_path: Path,
        segment: Segment,
        buckets: list[TokenBucket],
    ) -> None:
        if not await self._acquire_host_slot():
            return  # stopping; caller observes the stop reason
        self._active_connections += 1
        try:
            async with client.stream("GET", probed.final_url) as response:
                self._check_status(response)
                if response.status_code not in (200, 206):
                    raise _FatalError(
                        f"Unexpected HTTP {response.status_code}"
                    )
                await self._stream_into_segment(
                    response, part_path, segment, buckets, sequential=True,
                    stall_timeout=spec.stall_timeout,
                )
        except httpx.HTTPError as exc:
            raise _TransientError(f"Connection error: {exc}") from exc
        finally:
            self._active_connections -= 1
            await self._release_host_slot()

    async def _stream_into_segment(
        self,
        response: httpx.Response,
        part_path: Path,
        segment: Segment,
        buckets: list[TokenBucket],
        *,
        sequential: bool = False,
        stall_timeout: float = 30.0,
    ) -> None:
        """Stream a response body into the .part file at the segment offset.

        Network chunks are coalesced in a bounded buffer and flushed to
        disk in writes of at least ``write_buffer_size`` (or on segment
        end, stop, or error), so slow-drip servers don't cause a syscall
        per dribble. Buffered bytes are only counted in
        ``segment.downloaded`` once written, keeping persisted state
        consistent with what is actually on disk.

        Never writes past ``segment.end`` (which may shrink mid-stream when
        a tail is stolen) except in sequential mode with unknown total size,
        where the segment grows with the data. The boundary is re-checked
        at flush time, after any rate-limit wait.

        Raises :class:`_TransientError` if no bytes arrive for
        ``stall_timeout`` seconds (slow-drip stall), so the caller retries
        the segment instead of hanging.
        """
        buffer = bytearray()
        with open(part_path, "r+b") as fh:
            fh.seek(segment.next_offset)

            def flush() -> None:
                if not buffer:
                    return
                # Truncate to the (possibly shrunken) segment boundary;
                # excess bytes belong to a stolen tail and are discarded.
                # No await between the check and the write, so the
                # boundary cannot move again underneath us.
                writable = min(len(buffer), segment.remaining)
                if writable > 0:
                    fh.write(bytes(buffer[:writable]))
                    # Flush userspace -> OS *before* counting the bytes:
                    # after this, a process crash (kill -9) cannot lose
                    # bytes that segment state claims are on disk.
                    # (Power-loss safety is the fsync in _persist.)
                    fh.flush()
                    segment.downloaded += writable
                    self._downloaded += writable
                del buffer[:]

            iterator = response.aiter_bytes(self._chunk_size).__aiter__()
            try:
                while True:
                    if self._stop_reason is not None:
                        return
                    try:
                        chunk = await asyncio.wait_for(
                            iterator.__anext__(), timeout=stall_timeout
                        )
                    except StopAsyncIteration:
                        return
                    except TimeoutError:
                        raise _TransientError(
                            f"Connection stalled: no data for "
                            f"{stall_timeout:g}s at byte "
                            f"{segment.next_offset}"
                        ) from None
                    if not chunk:
                        continue
                    self._received += len(chunk)
                    if sequential and self._total_size is None:
                        # Unknown total: let the segment grow ahead of the
                        # write buffer; _download_single trims end back to
                        # the true size when the stream finishes.
                        segment.end = (
                            segment.next_offset
                            + len(buffer)
                            + len(chunk)
                            + self._write_buffer_size
                        )
                    if not await self._acquire_rate(buckets, len(chunk)):
                        return  # chunk dropped uncounted; buffer flushed below
                    buffer += chunk
                    if (
                        len(buffer) >= self._write_buffer_size
                        or len(buffer) >= segment.remaining
                    ):
                        flush()
                    if segment.is_complete and not sequential:
                        return
            finally:
                flush()

    @staticmethod
    def _check_status(response: httpx.Response) -> None:
        status = response.status_code
        if status < 400:
            return
        if is_retryable_status(status):
            raise _TransientError(
                f"HTTP {status}",
                status=status,
                retry_after=parse_retry_after(
                    response.headers.get("retry-after")
                ),
            )
        if status == 416:
            return  # handled by the ranged caller
        raise _FatalError(f"Server returned HTTP {status}")

    async def _acquire_rate(
        self, buckets: list[TokenBucket], amount: int
    ) -> bool:
        """Acquire rate-limit tokens; False if a stop was requested."""
        for bucket in buckets:
            acquire = asyncio.ensure_future(bucket.acquire(amount))
            assert self._stop_event is not None
            stop = asyncio.ensure_future(self._stop_event.wait())
            done, pending = await asyncio.wait(
                {acquire, stop}, return_when=asyncio.FIRST_COMPLETED
            )
            for task in pending:
                task.cancel()
            if acquire not in done:
                return False
        return True

    async def _acquire_host_slot(self) -> bool:
        """Wait for a per-host connection slot; False if stopping.

        Pause/cancel release waiters cleanly: the acquire is raced against
        the stop event, and if the slot was granted in the same instant as
        the stop, it is handed straight back.
        """
        assert self._host_key is not None and self._stop_event is not None
        acquire = asyncio.ensure_future(
            self._host_limiter.acquire(self._host_key, self._host_cap)
        )
        stop = asyncio.ensure_future(self._stop_event.wait())
        done, pending = await asyncio.wait(
            {acquire, stop}, return_when=asyncio.FIRST_COMPLETED
        )
        for task in pending:
            task.cancel()
        if acquire in done and not acquire.cancelled():
            if acquire.exception() is not None:
                raise acquire.exception()  # type: ignore[misc]
            if self._stop_reason is not None:
                await self._release_host_slot()
                return False
            return True
        return False

    async def _release_host_slot(self) -> None:
        assert self._host_key is not None
        # Shielded: the slot must be returned even if this task is being
        # cancelled, or the host cap would leak for the whole process.
        await asyncio.shield(self._host_limiter.release(self._host_key))

    async def _tune_loop(self) -> None:
        """Periodically feed aggregate throughput to the auto-tuner.

        Throughput is measured on network bytes received, not bytes
        flushed to disk, so write buffering cannot distort the samples.
        """
        last_bytes = self._received
        last_time = time.monotonic()
        while True:
            await asyncio.sleep(self._tune_interval)
            now = time.monotonic()
            elapsed = now - last_time
            throughput = (
                max(0, self._received - last_bytes) / elapsed
                if elapsed > 0
                else 0.0
            )
            last_bytes = self._received
            last_time = now
            if self._tuner is None or self._stop_reason is not None:
                continue
            new_limit = self._tuner.evaluate(
                throughput, self._active_connections
            )
            if new_limit != self._connection_limit:
                logger.info(
                    "Auto-tune: connection limit %d -> %d "
                    "(throughput %.1f KiB/s, ceiling %d)",
                    self._connection_limit,
                    new_limit,
                    throughput / 1024,
                    self._tuner.ceiling,
                )
                self._connection_limit = new_limit
                self._gate.set()

    async def _interruptible_sleep(self, delay: float) -> bool:
        """Sleep ``delay`` seconds; False if a stop was requested meanwhile."""
        if delay <= 0:
            return self._stop_reason is None
        assert self._stop_event is not None
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=delay)
            return False
        except TimeoutError:
            return True

    # -- progress / persistence --------------------------------------------

    def _snapshot(self, state: DownloadState) -> ProgressSnapshot:
        speed = self._speed.sample(self._downloaded)
        eta = None
        if self._total_size is not None and speed > 0:
            eta = max(0, self._total_size - self._downloaded) / speed
        return ProgressSnapshot(
            downloaded_bytes=self._downloaded,
            total_bytes=self._total_size,
            speed_bps=speed,
            eta_seconds=eta,
            active_connections=self._active_connections,
            state=state,
        )

    def _emit(
        self, on_progress: ProgressCallback | None, state: DownloadState
    ) -> None:
        if on_progress is None:
            return
        try:
            on_progress(self._snapshot(state))
        except Exception:
            pass  # a broken UI callback must not kill the download

    async def _progress_loop(
        self, on_progress: ProgressCallback | None
    ) -> None:
        while True:
            await asyncio.sleep(self._progress_interval)
            self._emit(on_progress, DownloadState.DOWNLOADING)

    async def _persist_loop(self) -> None:
        """Flush segment state periodically while downloading.

        Triggers on whichever comes first: ``persist_interval`` seconds
        elapsed, or ``persist_bytes`` downloaded since the last persist.
        A hard crash therefore loses at most that much progress
        accounting (the bytes themselves are re-fetched, never trusted
        blindly). The fsync + SQLite write run in a thread so workers
        never block on disk; the segment snapshot is taken here, on the
        loop thread, so it cannot tear against a concurrent tail-steal.
        """
        tick = min(0.25, self._persist_interval)
        while True:
            await asyncio.sleep(tick)
            now = time.monotonic()
            due = now - self._last_persist_at >= self._persist_interval or (
                self._persist_bytes is not None
                and self._downloaded - self._last_persist_bytes
                >= self._persist_bytes
            )
            if due:
                snapshot = self._segment_snapshot()
                await asyncio.to_thread(
                    self._persist, DownloadState.DOWNLOADING, None, snapshot
                )

    def _segment_snapshot(self) -> list[Segment]:
        return [
            Segment(seg.start, seg.end, seg.downloaded)
            for seg in self._segments
        ]

    def _persist(
        self,
        state: DownloadState,
        error: str | None = None,
        snapshot: list[Segment] | None = None,
    ) -> None:
        """Record segment state + row state atomically, fsync first.

        Ordering guarantee: counts in ``snapshot`` only include bytes
        already flushed to the OS (see ``flush()`` in
        :meth:`_stream_into_segment`); fsyncing the ``.part`` file
        before the DB transaction extends that to power loss — a
        surviving commit never claims bytes the disk doesn't have, and
        a lost commit only rewinds progress. Fsync rate is bounded by
        the persist triggers (interval/bytes), and unchanged progress
        skips the fsync entirely.
        """
        if self._record_id is None or not self._state_loaded:
            return
        if snapshot is None:
            snapshot = self._segment_snapshot()
        downloaded = sum(seg.downloaded for seg in snapshot)
        self._fsync_part(downloaded)
        fields: dict[str, object] = {
            "state": state,
            "downloaded_bytes": downloaded,
        }
        if error is not None:
            fields["error"] = error
        self._store_or_default.save_state(
            self._record_id, snapshot, **fields
        )
        self._last_persist_at = time.monotonic()
        self._last_persist_bytes = downloaded

    def _fsync_part(self, downloaded: int) -> None:
        if (
            self._part_path is None
            or downloaded == self._last_fsynced_bytes
        ):
            return
        try:
            with open(self._part_path, "r+b") as fh:
                os.fsync(fh.fileno())
        except OSError:
            return  # missing/renamed already; DB clamp logic covers us
        self._last_fsynced_bytes = downloaded

    # -- finalisation --------------------------------------------------------

    async def _verify_and_finalize(
        self,
        spec: DownloadSpec,
        final_path: Path,
        part_path: Path,
        on_progress: ProgressCallback | None,
    ) -> DownloadResult:
        sha256: str | None = None
        if spec.expected_sha256:
            sha256 = await asyncio.to_thread(_sha256_file, part_path)
            if sha256.lower() != spec.expected_sha256.lower():
                message = (
                    f"SHA-256 mismatch: got {sha256}, "
                    f"expected {spec.expected_sha256}"
                )
                self._persist(DownloadState.FAILED, error=message)
                self._log(message, level="error")
                self._emit(on_progress, DownloadState.FAILED)
                return DownloadResult(
                    DownloadState.FAILED, None, self._downloaded,
                    self._total_size, error=message,
                )
            self._log("SHA-256 verified against expected hash")
        return self._finalize(spec, final_path, part_path, on_progress, sha256)

    def _finalize(
        self,
        spec: DownloadSpec,
        final_path: Path,
        part_path: Path,
        on_progress: ProgressCallback | None,
        sha256: str | None = None,
    ) -> DownloadResult:
        """Flush, atomically rename .part → final, mark completed."""
        with open(part_path, "r+b") as fh:
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        if final_path.exists():
            # Something external claimed the name during the download.
            final_path = resolve_collision(final_path)
        os.replace(part_path, final_path)  # atomic on the same volume
        assert self._record_id is not None
        self._persist(DownloadState.COMPLETED)
        self._store_or_default.mark_completed(
            self._record_id, final_path, sha256=sha256
        )
        self._log(f"Completed: {final_path.name}")
        self._emit(on_progress, DownloadState.COMPLETED)
        return DownloadResult(
            DownloadState.COMPLETED, final_path, self._downloaded,
            self._total_size,
        )


def _spec_auth(spec: DownloadSpec):
    """httpx auth for a spec's per-download credentials (or None)."""
    from ..services.proxy import httpx_auth

    return httpx_auth(
        spec.auth_username, spec.auth_password, spec.auth_method
    )


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        while chunk := fh.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()
