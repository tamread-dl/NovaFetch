"""DownloadManager: queue, lifecycle, and restore for many downloads.

UI-agnostic application service between the dashboard (Stage 4) /
scheduler (Stage 5) and the engine. It owns:

- the FIFO queue (order persisted in SQLite ``queue_position``),
- the ``max_parallel`` concurrency limit,
- per-download lifecycle: add / start / pause / resume / cancel / remove,
- progress + state-change callbacks,
- startup restore: completed stay completed, paused stay paused, queued
  stay queued, and downloads left ``downloading`` by a dead process come
  back ``interrupted`` (resumable, never auto-started unless the caller
  explicitly asks) — IDM's "resume on launch?" behaviour.

Threading model (for the Qt UI): the manager's async work runs on one
asyncio event loop. Two supported drivings:

1. **Same loop** (tests, CLI): ``await manager.start()`` binds the
   running loop; async methods (``pause``, ``shutdown``, ...) are
   awaited directly.
2. **Dedicated thread** (GUI): ``manager.start_in_thread()`` runs the
   loop on its own thread so the UI thread never blocks. From any
   thread, use the synchronous ``add()`` / ``list()`` / ``get()`` /
   ``restore()`` (DB-backed, lock-guarded) and ``submit(coro)`` for
   async operations, which returns a ``concurrent.futures.Future``.
   Callbacks fire on the manager's loop thread — a Qt UI must marshal
   them to the UI thread (e.g. emit a Qt signal with a queued
   connection); they must not touch widgets directly.

Spec persistence: URL, destination, filename, connections, and rate
limit are stored in SQLite and restored. Headers/cookies/proxy are
*not* persisted (credentials never sit in plaintext SQLite), so a
restored download that needed auth must be re-supplied via
:meth:`DownloadManager.update_spec` before resuming.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import logging
import shutil
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from ..engine.downloader import Downloader, validate_url
from ..engine.filenames import filename_from_url, sanitize_filename
from ..engine.models import (
    DownloadResult,
    DownloadSpec,
    DownloadState,
    Priority,
    ProgressSnapshot,
)
from ..engine.ratelimit import TokenBucket
from ..media.downloader import MediaDownloader
from ..media.models import MediaSpec
from ..storage.db import DownloadStore

logger = logging.getLogger(__name__)

ProgressEventCallback = Callable[[int, ProgressSnapshot], None]
StateEventCallback = Callable[[int, DownloadState], None]

#: States from which start()/resume() will (re)queue a download.
_STARTABLE = frozenset(
    {
        DownloadState.QUEUED,
        DownloadState.PAUSED,
        DownloadState.INTERRUPTED,
        DownloadState.FAILED,
        DownloadState.CANCELLED,
    }
)


@dataclass
class ManagedDownload:
    """Snapshot of one managed download, for UI/CLI listing."""

    id: int
    url: str
    filename: str
    dest_dir: Path
    state: DownloadState
    total_bytes: int | None
    downloaded_bytes: int
    queue_position: int | None
    error: str | None = None
    snapshot: ProgressSnapshot | None = None
    priority: Priority = Priority.NORMAL
    #: One-time scheduled start (local), None once started/cleared.
    scheduled_at: datetime | None = None
    #: True when the user/scheduler wants this running as slots free.
    wanted: bool = False
    #: 'file' | 'media' (Stage 7 stream capture).
    kind: str = "file"
    #: Result note (e.g. unmuxed separate tracks), when finished.
    note: str | None = None

    @property
    def percent(self) -> float | None:
        if not self.total_bytes:
            return None
        return min(100.0, self.downloaded_bytes * 100.0 / self.total_bytes)


@dataclass
class _Entry:
    id: int
    spec: DownloadSpec
    state: DownloadState
    queue_position: int | None
    priority: Priority = Priority.NORMAL
    scheduled_at: datetime | None = None
    wanted: bool = False  # user wants this running when a slot frees
    task: asyncio.Task | None = None
    downloader: Downloader | None = None
    snapshot: ProgressSnapshot | None = None
    result: DownloadResult | None = None
    error: str | None = None
    total_bytes: int | None = None
    downloaded_bytes: int = 0
    kind: str = "file"
    media_spec: MediaSpec | None = None
    note: str | None = None


class DownloadManager:
    """Queue + lifecycle manager. See module docstring for threading."""

    def __init__(
        self,
        store: DownloadStore | None = None,
        *,
        max_parallel: int = 3,
        on_progress: ProgressEventCallback | None = None,
        on_state_change: StateEventCallback | None = None,
        shared_rate_limiter: TokenBucket | None = None,
        downloader_kwargs: dict | None = None,
        clock: Callable[[], datetime] | None = None,
        media_kwargs: dict | None = None,
    ) -> None:
        self._store = store
        self._owns_store = store is None
        self._max_parallel = max(1, int(max_parallel))
        self._on_progress = on_progress
        self._on_state_change = on_state_change
        self._state_listeners: list[StateEventCallback] = []
        # Injectable clock (local naive datetimes) so scheduled-start
        # behaviour is deterministic in tests.
        self._clock = clock or datetime.now
        self._shared_limiter = shared_rate_limiter
        self._downloader_kwargs = dict(downloader_kwargs or {})
        # Stage 7: ffmpeg_path / ffmpeg_executor / parallelism for
        # media downloads (settings-driven in the GUI).
        self._media_kwargs = dict(media_kwargs or {})
        # Stage 7: global proxy URL (credentials embedded, memory
        # only). Applied at run time to specs whose proxy is None
        # (inherit); "" on a spec means explicitly no proxy.
        self._global_proxy: str | None = None
        self._entries: dict[int, _Entry] = {}
        self._pending_state_events: list[tuple[int, DownloadState]] = []
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._shutting_down = False

    # -- setup -------------------------------------------------------------

    @property
    def _store_or_default(self) -> DownloadStore:
        if self._store is None:
            self._store = DownloadStore()
        return self._store

    @property
    def max_parallel(self) -> int:
        return self._max_parallel

    def set_max_parallel(self, value: int) -> None:
        self._max_parallel = max(1, int(value))
        self._schedule_pump()

    def set_network_options(
        self, *, proxy_url: str | None = None
    ) -> None:
        """Set the global proxy applied to inheriting downloads."""
        self._global_proxy = proxy_url or None

    @property
    def global_proxy(self) -> str | None:
        return self._global_proxy

    def overall_speed_bps(self) -> float:
        """Sum of live speeds of downloading entries (speed graph)."""
        with self._lock:
            return sum(
                entry.snapshot.speed_bps
                for entry in self._entries.values()
                if entry.state is DownloadState.DOWNLOADING
                and entry.snapshot is not None
            )

    def _log(self, download_id: int, message: str, level: str = "info") -> None:
        try:
            self._store_or_default.log_event(
                download_id, message, level=level
            )
        except Exception:
            logger.exception("download log write failed")

    def set_media_options(
        self,
        *,
        ffmpeg_path: str | None = None,
        parallelism: int | None = None,
    ) -> None:
        """Update media-download options (Settings → Media)."""
        if ffmpeg_path is not None:
            self._media_kwargs["ffmpeg_path"] = ffmpeg_path
        if parallelism is not None:
            self._media_kwargs["parallelism"] = parallelism

    def set_callbacks(
        self,
        on_progress: ProgressEventCallback | None = None,
        on_state_change: StateEventCallback | None = None,
    ) -> None:
        """Attach/replace event callbacks after construction.

        Lets the GUI build its signal bridge first and hand the manager
        in from elsewhere. Callbacks still fire on the manager's loop
        thread — see the module docstring's threading model.
        """
        self._on_progress = on_progress
        self._on_state_change = on_state_change

    def add_state_listener(self, callback: StateEventCallback) -> None:
        """Register an extra state-change listener (e.g. scheduler).

        Listeners fire on the manager loop thread, after the primary
        ``on_state_change`` callback, and never under the manager lock.
        """
        self._state_listeners.append(callback)

    def now(self) -> datetime:
        """Current local time per the manager's (injectable) clock."""
        return self._clock()

    async def start(self) -> None:
        """Bind to the running loop and start pumping the queue."""
        self._loop = asyncio.get_running_loop()
        self._pump()

    def start_in_thread(self) -> threading.Thread:
        """Run the manager loop on a dedicated thread (GUI driving)."""
        if self._thread is not None and self._thread.is_alive():
            return self._thread
        ready = threading.Event()

        def _run() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self._loop = loop
            ready.set()
            try:
                loop.run_forever()
            finally:
                loop.close()

        self._thread = threading.Thread(
            target=_run, name="novafetch-manager", daemon=True
        )
        self._thread.start()
        ready.wait(timeout=5)
        self._schedule_pump()
        return self._thread

    def submit(self, coro) -> concurrent.futures.Future:
        """Run an async manager operation on the manager loop, thread-safely."""
        if self._loop is None:
            raise RuntimeError(
                "Manager loop not started: call start() or start_in_thread()"
            )
        return asyncio.run_coroutine_threadsafe(coro, self._loop)

    def restore(self, *, autostart: bool = False) -> list[ManagedDownload]:
        """Load the persisted queue from SQLite (startup path).

        Downloads left ``downloading`` by a dead process become
        ``interrupted``. Nothing starts unless ``autostart=True``, which
        starts queued + interrupted downloads (crash victims) but leaves
        deliberately paused/cancelled/failed ones alone. Safe to call
        before the loop starts; pumping is scheduled once it does.
        """
        store = self._store_or_default
        active = {
            entry.id
            for entry in self._entries.values()
            if entry.task is not None and not entry.task.done()
        }
        recovered = store.recover_interrupted(exclude_ids=active)
        if recovered:
            logger.info(
                "Recovered %d interrupted download(s): %s",
                len(recovered),
                recovered,
            )
        records = store.list_downloads(queue_order=True)
        with self._lock:
            for record in records:
                if record.id in active:
                    continue  # already managed and running
                spec = DownloadSpec(
                    url=record.url,
                    dest_dir=Path(record.dest_dir),
                    filename=record.filename,
                    connections=record.connections,
                    rate_limit_bps=record.rate_limit_bps,
                    priority=record.priority,
                    scheduled_at=record.scheduled_at,
                    expected_sha256=getattr(
                        record, "expected_sha256", None
                    ),
                )
                wanted = autostart and record.state in (
                    DownloadState.QUEUED,
                    DownloadState.INTERRUPTED,
                )
                media_spec = None
                if record.kind == "media":
                    media_spec = self._media_spec_from_record(record)
                    if media_spec is not None:
                        spec.kind = "media"
                        spec.media = media_spec.to_persisted_dict()
                self._entries[record.id] = _Entry(
                    id=record.id,
                    spec=spec,
                    state=record.state,
                    queue_position=record.queue_position,
                    priority=record.priority,
                    scheduled_at=record.scheduled_at,
                    wanted=wanted,
                    error=record.error,
                    total_bytes=record.total_size,
                    downloaded_bytes=record.downloaded_bytes,
                    kind=record.kind or "file",
                    media_spec=media_spec,
                )
        if autostart:
            self._schedule_pump()
        return self.list()

    # -- queue operations ----------------------------------------------------

    def add(self, spec: DownloadSpec, *, autostart: bool = True) -> int:
        """Queue a download and return its id.

        The record is persisted immediately (state ``queued``, FIFO
        position assigned), so the queue survives a crash before the
        download ever starts. The filename is provisional (spec name or
        URL-derived) until the engine probes the server; a
        Content-Disposition name is adopted then if the user didn't
        choose a name. Thread-safe.
        """
        validate_url(spec.url)
        if spec.kind == "media":
            media_spec = MediaSpec.from_persisted_dict(spec.media) or MediaSpec(
                url=spec.url, dest_dir=spec.dest_dir,
                filename=spec.filename,
            )
            media_spec.headers = dict(spec.headers)
            media_spec.cookies = dict(spec.cookies)
            media_spec.proxy = spec.proxy
            media_spec.auth_username = spec.auth_username
            media_spec.auth_password = spec.auth_password
            media_spec.auth_method = spec.auth_method
            media_spec.priority = spec.priority
            media_spec.scheduled_at = spec.scheduled_at
            media_spec.rate_limit_bps = spec.rate_limit_bps
            return self.add_media(media_spec, autostart=autostart)
        spec.dest_dir.mkdir(parents=True, exist_ok=True)
        filename = sanitize_filename(
            spec.filename or filename_from_url(spec.url)
        )
        final_path = spec.dest_dir / filename
        store = self._store_or_default
        record_id = store.create_download(
            url=spec.url,
            filename=filename,
            dest_dir=str(spec.dest_dir.resolve()),
            part_path=final_path.with_name(filename + ".part"),
            final_path=final_path,
            connections=spec.connections,
            rate_limit_bps=spec.rate_limit_bps,
            filename_explicit=spec.filename is not None,
            priority=spec.priority,
            scheduled_at=spec.scheduled_at,
            state=DownloadState.QUEUED,
            expected_sha256=spec.expected_sha256,
        )
        record = store.get_download(record_id)
        assert record is not None
        self._log(record_id, f"Added: {filename} ({spec.url})")
        with self._lock:
            self._entries[record_id] = _Entry(
                id=record_id,
                spec=spec,
                state=DownloadState.QUEUED,
                queue_position=record.queue_position,
                priority=spec.priority,
                scheduled_at=spec.scheduled_at,
                wanted=autostart,
            )
        self._emit_state(record_id, DownloadState.QUEUED)
        if autostart:
            self._schedule_pump()
        return record_id

    @staticmethod
    def _media_spec_from_record(record) -> MediaSpec | None:
        """Rebuild a MediaSpec from its persisted JSON (no creds)."""
        data = None
        if record.media_spec:
            try:
                data = json.loads(record.media_spec)
            except ValueError:
                data = None
        media_spec = MediaSpec.from_persisted_dict(data)
        if media_spec is None:
            # Row predates/corrupted media JSON: fall back to the
            # row's own URL/destination so it can still resume.
            media_spec = MediaSpec(
                url=record.url,
                dest_dir=Path(record.dest_dir),
                filename=record.filename,
            )
        media_spec.priority = record.priority
        media_spec.scheduled_at = record.scheduled_at
        media_spec.rate_limit_bps = record.rate_limit_bps
        return media_spec

    def add_media(
        self, media_spec: MediaSpec, *, autostart: bool = True
    ) -> int:
        """Queue a media (HLS/DASH/direct-stream) download.

        Same queue/state machine as file downloads; the media choice
        persists as JSON (headers/cookies stay in memory only).
        Thread-safe.
        """
        validate_url(media_spec.url)
        media_spec.dest_dir.mkdir(parents=True, exist_ok=True)
        filename = sanitize_filename(
            media_spec.filename
            or media_spec.title
            or filename_from_url(media_spec.url)
            or "media.mp4"
        )
        if "." not in filename:
            filename = f"{filename}.{media_spec.extension or 'mp4'}"
        media_spec.filename = filename
        final_path = media_spec.dest_dir / filename
        store = self._store_or_default
        record_id = store.create_download(
            url=media_spec.url,
            filename=filename,
            dest_dir=str(media_spec.dest_dir.resolve()),
            part_path=final_path.with_name(filename + ".part"),
            final_path=final_path,
            connections=media_spec.parallelism,
            rate_limit_bps=media_spec.rate_limit_bps,
            filename_explicit=True,
            priority=media_spec.priority,
            scheduled_at=media_spec.scheduled_at,
            state=DownloadState.QUEUED,
            kind="media",
            media_spec=json.dumps(media_spec.to_persisted_dict()),
        )
        record = store.get_download(record_id)
        assert record is not None
        self._log(record_id, f"Added media: {filename} ({media_spec.url})")
        spec = DownloadSpec(
            url=media_spec.url,
            dest_dir=media_spec.dest_dir,
            filename=filename,
            connections=media_spec.parallelism,
            headers=dict(media_spec.headers),
            cookies=dict(media_spec.cookies),
            proxy=media_spec.proxy,
            auth_username=media_spec.auth_username,
            auth_password=media_spec.auth_password,
            auth_method=media_spec.auth_method,
            rate_limit_bps=media_spec.rate_limit_bps,
            priority=media_spec.priority,
            scheduled_at=media_spec.scheduled_at,
            kind="media",
            media=media_spec.to_persisted_dict(),
        )
        with self._lock:
            self._entries[record_id] = _Entry(
                id=record_id,
                spec=spec,
                state=DownloadState.QUEUED,
                queue_position=record.queue_position,
                priority=media_spec.priority,
                scheduled_at=media_spec.scheduled_at,
                wanted=autostart,
                kind="media",
                media_spec=media_spec,
            )
        self._emit_state(record_id, DownloadState.QUEUED)
        if autostart:
            self._schedule_pump()
        return record_id

    def update_spec(self, download_id: int, spec: DownloadSpec) -> None:
        """Replace the in-memory spec (e.g. re-supply auth after restore).

        Only for downloads not currently running.
        """
        with self._lock:
            entry = self._require(download_id)
            if entry.task is not None and not entry.task.done():
                raise RuntimeError(
                    f"Download {download_id} is running; pause it first"
                )
            entry.spec = spec
            entry.priority = spec.priority
            entry.scheduled_at = spec.scheduled_at
            if entry.kind == "media" and entry.media_spec is not None:
                # Re-supplied auth (headers/cookies) for a restored
                # media download; persisted choice stays as stored.
                entry.media_spec.headers = dict(spec.headers)
                entry.media_spec.cookies = dict(spec.cookies)
                entry.media_spec.proxy = spec.proxy
                entry.media_spec.auth_username = spec.auth_username
                entry.media_spec.auth_password = spec.auth_password
                entry.media_spec.auth_method = spec.auth_method
        self._store_or_default.update_download(
            download_id,
            priority=spec.priority,
            scheduled_at=spec.scheduled_at,
            expected_sha256=spec.expected_sha256,
        )

    def set_priority(
        self, download_id: int, priority: Priority | int | str
    ) -> None:
        """Set queue priority (persisted; non-preemptive — see Priority).

        Takes effect the next time a slot frees: a queued High download
        jumps ahead of queued Normal/Low ones, but running downloads
        are never paused to make room. Thread-safe.
        """
        priority = Priority.coerce(priority)
        with self._lock:
            entry = self._require(download_id)
            entry.priority = priority
            entry.spec.priority = priority
        self._store_or_default.update_download(
            download_id, priority=priority
        )
        self._schedule_pump()

    def move_in_queue(self, download_id: int, direction: int) -> bool:
        """Swap queue position with the neighbour above/below.

        ``direction`` is -1 (up) or +1 (down) in queue order. The swap
        is persisted, so manual ordering survives restart. Within one
        priority band this is the FIFO tie-breaker; it does not change
        priority. Returns False when already at the edge. Thread-safe.
        """
        if direction not in (-1, 1):
            raise ValueError("direction must be -1 (up) or +1 (down)")
        with self._lock:
            entry = self._require(download_id)
            ordered = sorted(
                self._entries.values(),
                key=lambda e: (
                    e.queue_position is None,
                    e.queue_position or 0,
                    e.id,
                ),
            )
            index = ordered.index(entry)
            neighbour_index = index + direction
            if not 0 <= neighbour_index < len(ordered):
                return False
            neighbour = ordered[neighbour_index]
            entry.queue_position, neighbour.queue_position = (
                neighbour.queue_position,
                entry.queue_position,
            )
            positions = (
                (entry.id, entry.queue_position),
                (neighbour.id, neighbour.queue_position),
            )
        store = self._store_or_default
        for entry_id, position in positions:
            store.update_download(entry_id, queue_position=position)
        self._schedule_pump()
        return True

    async def start_download(self, download_id: int) -> None:
        """Queue a paused/interrupted/failed/cancelled download to run.

        Starting (manually, or by the scheduler when due) clears any
        one-time ``scheduled_at``: the schedule has fired or the user
        overrode it, and it must not re-trigger after a later pause.
        """
        self._bind_loop()
        clear_schedule = False
        with self._lock:
            entry = self._require(download_id)
            if entry.state is DownloadState.COMPLETED:
                return
            if entry.task is not None and not entry.task.done():
                entry.wanted = True
                return
            if entry.state not in _STARTABLE:
                return
            entry.wanted = True
            entry.error = None
            if entry.scheduled_at is not None:
                entry.scheduled_at = None
                entry.spec.scheduled_at = None
                clear_schedule = True
            self._set_state_locked(entry, DownloadState.QUEUED)
        if clear_schedule:
            self._store_or_default.update_download(
                download_id, scheduled_at=None
            )
        self._flush_state_events()
        self._pump()

    # resume is the user-facing name for the same operation.
    resume = start_download

    async def pause(self, download_id: int) -> None:
        """Pause a download; returns once state is persisted as paused."""
        self._bind_loop()
        with self._lock:
            entry = self._require(download_id)
            entry.wanted = False
            task, downloader = entry.task, entry.downloader
            if task is None or task.done():
                if entry.state in (
                    DownloadState.QUEUED,
                    DownloadState.INTERRUPTED,
                ):
                    self._set_state_locked(entry, DownloadState.PAUSED)
                task = None
        self._flush_state_events()
        if task is None:
            return
        assert downloader is not None
        downloader.pause()
        await asyncio.shield(task)

    async def cancel(self, download_id: int) -> None:
        """Cancel a download; partial file + state are kept (resumable)."""
        self._bind_loop()
        with self._lock:
            entry = self._require(download_id)
            entry.wanted = False
            task, downloader = entry.task, entry.downloader
            if task is None or task.done():
                if entry.state is not DownloadState.COMPLETED:
                    self._set_state_locked(entry, DownloadState.CANCELLED)
                task = None
        self._flush_state_events()
        if task is None:
            return
        assert downloader is not None
        downloader.cancel()
        await asyncio.shield(task)

    async def remove(
        self, download_id: int, *, delete_files: bool = False
    ) -> bool:
        """Remove from the queue/history; optionally delete files."""
        self._bind_loop()
        with self._lock:
            entry = self._entries.get(download_id)
            if entry is None:
                return self._store_or_default.delete_download(download_id)
            entry.wanted = False
            task, downloader = entry.task, entry.downloader
        if task is not None and not task.done():
            assert downloader is not None
            downloader.cancel()
            await asyncio.shield(task)
        record = self._store_or_default.get_download(download_id)
        deleted = self._store_or_default.delete_download(download_id)
        with self._lock:
            self._entries.pop(download_id, None)
        if delete_files and record is not None:
            Path(record.part_path).unlink(missing_ok=True)
            Path(record.final_path).unlink(missing_ok=True)
            if record.kind == "media":
                dest = Path(record.dest_dir)
                shutil.rmtree(
                    dest / f".novafetch-media-{download_id}",
                    ignore_errors=True,
                )
                stem = Path(record.filename).stem
                for track_file in dest.glob(f"{stem}.video.*"):
                    track_file.unlink(missing_ok=True)
                for track_file in dest.glob(f"{stem}.audio.*"):
                    track_file.unlink(missing_ok=True)
        self._pump()
        return deleted

    async def shutdown(self) -> None:
        """Pause all active downloads cleanly and persist everything.

        Queued downloads stay queued (wanted flags are in-memory only,
        so a later restore won't auto-start them unless asked). After
        shutdown the manager can be started again with :meth:`start`.
        """
        self._bind_loop()
        self._shutting_down = True
        try:
            with self._lock:
                active = [
                    entry
                    for entry in self._entries.values()
                    if entry.task is not None and not entry.task.done()
                ]
                for entry in self._entries.values():
                    entry.wanted = False
            for entry in active:
                if entry.downloader is not None:
                    entry.downloader.pause()
            if active:
                await asyncio.gather(
                    *(entry.task for entry in active),
                    return_exceptions=True,
                )
        finally:
            self._shutting_down = False

    def close(self) -> None:
        """Stop the manager thread (if any) and close an owned store.

        Call :meth:`shutdown` first for a clean pause; close() alone
        does not wait for active downloads.
        """
        if self._loop is not None and self._thread is not None:
            loop = self._loop

            def _cancel_and_stop() -> None:
                # Cancel pending tasks (downloads persist paused via
                # their CancelledError path; scheduler tick ends)
                # instead of abandoning them mid-flight.
                for task in asyncio.all_tasks(loop):
                    task.cancel()
                loop.call_later(0.2, loop.stop)

            loop.call_soon_threadsafe(_cancel_and_stop)
            self._thread.join(timeout=5)
            self._thread = None
            self._loop = None
        if self._owns_store and self._store is not None:
            self._store.close()
            self._store = None

    # -- inspection ----------------------------------------------------------

    def get(self, download_id: int) -> ManagedDownload | None:
        with self._lock:
            entry = self._entries.get(download_id)
            return self._view(entry) if entry is not None else None

    def list(self) -> list[ManagedDownload]:
        """All managed downloads in FIFO queue order."""
        with self._lock:
            entries = sorted(
                self._entries.values(),
                key=lambda e: (
                    e.queue_position is None,
                    e.queue_position or 0,
                    e.id,
                ),
            )
            return [self._view(entry) for entry in entries]

    async def wait_idle(self, timeout: float | None = None) -> None:
        """Wait until nothing is running or waiting to run."""
        self._bind_loop()

        async def _wait() -> None:
            while True:
                now = self._clock()
                with self._lock:
                    busy = any(
                        (e.task is not None and not e.task.done())
                        or (
                            e.wanted
                            and e.state is DownloadState.QUEUED
                            and (
                                e.scheduled_at is None
                                or e.scheduled_at <= now
                            )
                        )
                        for e in self._entries.values()
                    )
                if not busy:
                    return
                await asyncio.sleep(0.02)

        await asyncio.wait_for(_wait(), timeout=timeout)

    def pump(self) -> None:
        """Re-run the queue pump (thread-safe).

        The scheduler calls this when a scheduled start comes due or
        overrides change, so wanted queued downloads start without
        waiting for another state change.
        """
        self._schedule_pump()

    # -- internals -------------------------------------------------------------

    def _require(self, download_id: int) -> _Entry:
        entry = self._entries.get(download_id)
        if entry is None:
            raise KeyError(f"No managed download with id {download_id}")
        return entry

    def _view(self, entry: _Entry) -> ManagedDownload:
        snapshot = entry.snapshot
        return ManagedDownload(
            id=entry.id,
            url=entry.spec.url,
            filename=entry.spec.filename
            or filename_from_url(entry.spec.url)
            or f"download-{entry.id}",
            dest_dir=entry.spec.dest_dir,
            state=entry.state,
            total_bytes=(
                snapshot.total_bytes
                if snapshot is not None
                else entry.total_bytes
            ),
            downloaded_bytes=(
                snapshot.downloaded_bytes
                if snapshot is not None
                else entry.downloaded_bytes
            ),
            queue_position=entry.queue_position,
            error=entry.error,
            snapshot=snapshot,
            priority=entry.priority,
            scheduled_at=entry.scheduled_at,
            wanted=entry.wanted,
            kind=entry.kind,
            note=entry.note,
        )

    def _bind_loop(self) -> None:
        try:
            self._loop = asyncio.get_running_loop()
        except RuntimeError:
            pass

    def _schedule_pump(self) -> None:
        loop = self._loop
        if loop is None or loop.is_closed():
            try:
                loop = asyncio.get_running_loop()
                self._loop = loop
            except RuntimeError:
                return  # pump happens when the loop starts
        if _in_loop() and loop is asyncio.get_running_loop():
            self._pump()
        else:
            loop.call_soon_threadsafe(self._pump)

    def _set_state_locked(self, entry: _Entry, state: DownloadState) -> None:
        """Set entry + DB state; queue the event. Caller holds the lock.

        Events are flushed after the lock is released
        (:meth:`_flush_state_events`) so user callbacks never run under
        the manager lock.
        """
        entry.state = state
        self._store_or_default.update_download(entry.id, state=state)
        self._log(entry.id, f"State: {state.value}")
        self._pending_state_events.append((entry.id, state))

    def _emit_state(self, download_id: int, state: DownloadState) -> None:
        callbacks = []
        if self._on_state_change is not None:
            callbacks.append(self._on_state_change)
        callbacks.extend(self._state_listeners)
        for callback in callbacks:
            try:
                callback(download_id, state)
            except Exception:
                logger.exception("state-change callback failed")

    def _flush_state_events(self) -> None:
        while self._pending_state_events:
            download_id, state = self._pending_state_events.pop(0)
            self._emit_state(download_id, state)

    def _pump(self) -> None:
        """Start wanted queued downloads while slots are free.

        Order: priority descending, then FIFO queue position. A
        download whose one-time ``scheduled_at`` is still in the
        future is skipped (the scheduler re-pumps when it comes due).
        """
        if self._shutting_down:
            return
        self._bind_loop()
        now = self._clock()
        with self._lock:
            active = sum(
                1
                for e in self._entries.values()
                if e.task is not None and not e.task.done()
            )
            queued = sorted(
                (
                    e
                    for e in self._entries.values()
                    if e.wanted
                    and e.state is DownloadState.QUEUED
                    # A live task means already started even if it
                    # hasn't run yet to flip state to DOWNLOADING;
                    # starting again would run two downloaders on
                    # one .part file.
                    and (e.task is None or e.task.done())
                    and (e.scheduled_at is None or e.scheduled_at <= now)
                ),
                key=lambda e: (
                    -int(e.priority),
                    e.queue_position is None,
                    e.queue_position or 0,
                    e.id,
                ),
            )
            for entry in queued:
                if active >= self._max_parallel:
                    break
                entry.task = asyncio.ensure_future(self._run_entry(entry))
                active += 1
        self._flush_state_events()

    async def _run_entry(self, entry: _Entry) -> None:
        if entry.kind == "media":
            downloader = MediaDownloader(
                self._store_or_default,
                self._shared_limiter,
                **self._media_kwargs,
            )
        else:
            downloader = Downloader(
                self._store_or_default,
                self._shared_limiter,
                **self._downloader_kwargs,
            )
        clear_schedule = False
        with self._lock:
            entry.downloader = downloader
            if entry.scheduled_at is not None:
                # It is starting now; the one-time schedule is spent.
                entry.scheduled_at = None
                entry.spec.scheduled_at = None
                clear_schedule = True
            self._set_state_locked(entry, DownloadState.DOWNLOADING)
        if clear_schedule:
            self._store_or_default.update_download(
                entry.id, scheduled_at=None
            )
        self._flush_state_events()

        def _progress(snapshot: ProgressSnapshot) -> None:
            entry.snapshot = snapshot
            entry.downloaded_bytes = snapshot.downloaded_bytes
            entry.total_bytes = snapshot.total_bytes
            if self._on_progress is not None:
                try:
                    self._on_progress(entry.id, snapshot)
                except Exception:
                    logger.exception("on_progress callback failed")

        # Global proxy inheritance (Stage 7): spec.proxy None means
        # inherit; "" means explicitly direct. Applied per run so
        # Settings changes reach already-queued downloads. The
        # entry's own spec is left untouched (still "inherit").
        import dataclasses

        if entry.kind == "media" and entry.media_spec is not None:
            run_spec = entry.media_spec
            if run_spec.proxy is None and self._global_proxy:
                run_spec = dataclasses.replace(
                    run_spec, proxy=self._global_proxy
                )
        else:
            run_spec = entry.spec
            if run_spec.proxy is None and self._global_proxy:
                run_spec = dataclasses.replace(
                    run_spec, proxy=self._global_proxy
                )
        try:
            result = await downloader.run(
                run_spec, on_progress=_progress, record_id=entry.id
            )
        except asyncio.CancelledError:
            # Manager task cancelled externally: engine persisted paused.
            with self._lock:
                entry.wanted = False
                self._set_state_locked(entry, DownloadState.PAUSED)
            self._flush_state_events()
            # call_soon: this task still counts as active until it ends.
            asyncio.get_running_loop().call_soon(self._pump)
            raise
        except Exception as exc:  # validation errors etc.
            logger.exception("Download %d raised", entry.id)
            result = DownloadResult(
                DownloadState.FAILED,
                None,
                entry.downloaded_bytes,
                entry.total_bytes,
                error=str(exc),
            )
            self._log(entry.id, f"Failed: {exc}", level="error")
            self._store_or_default.mark_failed(entry.id, str(exc))
        with self._lock:
            entry.result = result
            entry.error = result.error
            entry.note = result.note
            if result.final_path is not None:
                entry.spec.filename = result.final_path.name
            entry.downloaded_bytes = result.downloaded_bytes
            entry.total_bytes = result.total_bytes
            if result.state is not DownloadState.PAUSED:
                entry.wanted = False
            # Engine already persisted this state; mirror it in memory
            # without rewriting the DB row.
            entry.state = result.state
            self._pending_state_events.append((entry.id, result.state))
        self._flush_state_events()
        # call_soon: this task still counts as active until it ends,
        # so pumping now would see no free slot and stall the queue.
        asyncio.get_running_loop().call_soon(self._pump)


def _in_loop() -> bool:
    try:
        asyncio.get_running_loop()
        return True
    except RuntimeError:
        return False
