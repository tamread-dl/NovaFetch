"""Scheduler: time windows, one-time starts, post-completion actions.

Stage 5 service sitting beside :class:`DownloadManager` on the same
asyncio loop. It owns:

- **Schedules** — recurring local-time windows (e.g. 23:00–07:00 on
  weekdays) during which queued downloads run, optionally with
  bandwidth / parallelism overrides.
- **One-time scheduled starts** — a download's ``scheduled_at``; the
  queue pump holds it back until due and the scheduler starts it.
- **Post-completion actions** — opt-in notify / run-command / shutdown
  when the last pending download completes.

Window semantics
----------------
``days`` names the weekday the window *starts* (Mon=0 … Sun=6). A
window whose stop is earlier than its start crosses midnight: Fri
23:00–07:00 runs into Saturday morning and belongs to Friday. Windows
are start-inclusive, stop-exclusive. ``start == stop`` is rejected
(zero-length / ambiguous 24 h).

Conflict rules (multiple enabled schedules)
------------------------------------------
- Downloading is allowed during the **union** of active windows.
- Rate limit: the **most restrictive** active override wins
  (``0`` = unlimited counts as least restrictive; no override at all
  leaves the user's global limit in place).
- Max parallel: the **largest** active override wins.
- Pause-on-window-end fires only when the union closes (no window
  remains active) and **any** schedule active just before closing had
  the ``pause_active`` policy — stopping outside the window is the
  conservative reading; ``let_finish`` is leniency, not a veto.

Manual override
---------------
The scheduler only *starts* downloads in ``queued``/``interrupted``
state and only *pauses* downloads it started itself. A download the
user pauses moves to ``paused``, which the scheduler never
auto-starts, so a manual pause inside a window is never fought by a
tick. Downloads the user started manually are not paused when a
window closes. Queued downloads are eligible in a window even if
added with autostart off — queueing *is* the intent to run; pause a
download to hold it back. A future ``scheduled_at`` also holds a
download out of windows until due.

Missed windows: starting the app inside a window behaves as entering
it; a window that passed entirely while closed does nothing
retroactively.

Persistence: schedules live in the same SQLite store as the queue
(one crash-safe file, restored together). Post-completion settings
live in the JSON settings. All command/shutdown execution goes
through an injectable executor so tests never run real commands.
"""

from __future__ import annotations

import asyncio
import logging
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, time
from enum import Enum

from ..engine.models import DownloadState
from ..engine.ratelimit import TokenBucket
from ..storage.db import DownloadStore, ScheduleRecord
from .manager import DownloadManager

logger = logging.getLogger(__name__)

DAY_NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


class WindowEndPolicy(str, Enum):
    """What happens to scheduler-started downloads when a window ends."""

    PAUSE_ACTIVE = "pause_active"
    LET_FINISH = "let_finish"

    @property
    def label(self) -> str:
        return {
            WindowEndPolicy.PAUSE_ACTIVE: "Pause downloads",
            WindowEndPolicy.LET_FINISH: "Let downloads finish",
        }[self]

    @classmethod
    def coerce(cls, value: "WindowEndPolicy | str") -> "WindowEndPolicy":
        if isinstance(value, cls):
            return value
        try:
            return cls(str(value))
        except ValueError:
            return cls.PAUSE_ACTIVE


@dataclass
class Schedule:
    """One recurring download window (service-level model)."""

    name: str
    days: frozenset[int]
    start: time
    stop: time
    enabled: bool = True
    on_window_end: WindowEndPolicy = WindowEndPolicy.PAUSE_ACTIVE
    max_parallel_override: int | None = None
    #: None = leave global limit; 0 = unlimited; >0 = bytes/sec cap.
    rate_limit_override_bps: int | None = None
    id: int | None = None

    def __post_init__(self) -> None:
        self.name = str(self.name).strip()
        if not self.name:
            raise ValueError("Schedule name must not be empty")
        self.days = frozenset(int(d) for d in self.days)
        if not self.days or not self.days <= set(range(7)):
            raise ValueError("Schedule days must be a non-empty set of 0..6")
        # Minute precision: windows are a wall-clock concept.
        self.start = self.start.replace(second=0, microsecond=0)
        self.stop = self.stop.replace(second=0, microsecond=0)
        if self.start == self.stop:
            raise ValueError(
                "Schedule start and stop must differ "
                "(use e.g. 00:00–23:59 for an all-day window)"
            )
        self.enabled = bool(self.enabled)
        self.on_window_end = WindowEndPolicy.coerce(self.on_window_end)
        if self.max_parallel_override is not None:
            self.max_parallel_override = max(
                1, min(32, int(self.max_parallel_override))
            )
        if self.rate_limit_override_bps is not None:
            self.rate_limit_override_bps = max(
                0, int(self.rate_limit_override_bps)
            )

    @property
    def crosses_midnight(self) -> bool:
        return self.stop < self.start

    @property
    def days_label(self) -> str:
        if self.days == frozenset(range(7)):
            return "Every day"
        if self.days == frozenset(range(5)):
            return "Weekdays"
        if self.days == frozenset({5, 6}):
            return "Weekends"
        return ", ".join(DAY_NAMES[d] for d in sorted(self.days))

    @property
    def window_label(self) -> str:
        return (
            f"{self.start:%H:%M}–{self.stop:%H:%M}"
            + (" (+1d)" if self.crosses_midnight else "")
        )

    @classmethod
    def from_record(cls, record: ScheduleRecord) -> "Schedule":
        return cls(
            id=record.id,
            name=record.name,
            enabled=record.enabled,
            days=record.days,
            start=record.start_time,
            stop=record.stop_time,
            on_window_end=WindowEndPolicy.coerce(record.on_window_end),
            max_parallel_override=record.max_parallel_override,
            rate_limit_override_bps=record.rate_limit_bps_override,
        )

    def store_kwargs(self) -> dict:
        """Kwargs for DownloadStore.create_schedule/update_schedule."""
        return {
            "name": self.name,
            "enabled": self.enabled,
            "days": self.days,
            "start_time": self.start,
            "stop_time": self.stop,
            "on_window_end": self.on_window_end.value,
            "max_parallel_override": self.max_parallel_override,
            "rate_limit_bps_override": self.rate_limit_override_bps,
        }


# -- pure window evaluation ---------------------------------------------------


def schedule_active_at(schedule: Schedule, moment: datetime) -> bool:
    """Is ``schedule``'s window open at local ``moment``? (pure)"""
    if not schedule.enabled:
        return False
    current = moment.time().replace(second=0, microsecond=0)
    weekday = moment.weekday()
    if not schedule.crosses_midnight:
        return weekday in schedule.days and schedule.start <= current < schedule.stop
    # Cross-midnight: evening part belongs to today, morning part to
    # the window that started yesterday.
    evening = weekday in schedule.days and current >= schedule.start
    morning = (weekday - 1) % 7 in schedule.days and current < schedule.stop
    return evening or morning


@dataclass(frozen=True)
class ScheduleState:
    """Resolved effect of all schedules at one moment (pure result)."""

    active: tuple[Schedule, ...] = ()
    #: None = no override; 0 = unlimited; >0 = bytes/sec cap.
    rate_override_bps: int | None = None
    max_parallel_override: int | None = None
    #: If the union closes after this state, pause scheduler-started?
    pause_on_end: bool = False

    @property
    def any_active(self) -> bool:
        return bool(self.active)

    @property
    def active_ids(self) -> frozenset[int]:
        return frozenset(s.id for s in self.active if s.id is not None)


def evaluate(schedules: list[Schedule], moment: datetime) -> ScheduleState:
    """Resolve conflict rules for ``schedules`` at ``moment`` (pure)."""
    active = tuple(s for s in schedules if schedule_active_at(s, moment))
    if not active:
        return ScheduleState()
    rate_overrides = [
        s.rate_limit_override_bps
        for s in active
        if s.rate_limit_override_bps is not None
    ]
    caps = [r for r in rate_overrides if r > 0]
    if caps:
        rate_override: int | None = min(caps)  # most restrictive
    elif rate_overrides:
        rate_override = 0  # only "unlimited" overrides present
    else:
        rate_override = None
    parallel_overrides = [
        s.max_parallel_override
        for s in active
        if s.max_parallel_override is not None
    ]
    return ScheduleState(
        active=active,
        rate_override_bps=rate_override,
        max_parallel_override=(
            max(parallel_overrides) if parallel_overrides else None
        ),
        pause_on_end=any(
            s.on_window_end is WindowEndPolicy.PAUSE_ACTIVE for s in active
        ),
    )


# -- scheduler service ----------------------------------------------------------

#: States the scheduler may auto-start (never user-paused/failed/etc.).
_STARTABLE_BY_SCHEDULER = frozenset(
    {DownloadState.QUEUED, DownloadState.INTERRUPTED}
)
#: States that mean "no longer scheduler-started" for tracking.
_TRACKING_DONE = frozenset(
    {
        DownloadState.COMPLETED,
        DownloadState.FAILED,
        DownloadState.CANCELLED,
        DownloadState.PAUSED,
    }
)

_UNSET = object()


class Scheduler:
    """Tick-driven window engine bound to a DownloadManager.

    Runs on the manager's asyncio loop: ``await scheduler.start()``
    after ``manager.start()``, or ``manager.submit(scheduler.start())``
    in the GUI driving. CRUD methods are thread-safe and take effect
    on the next tick (requested immediately).

    ``base_rate_limit_bps`` / ``base_max_parallel`` are the user's
    global settings, as values or callables re-read each tick (the GUI
    passes lambdas over its settings object so edits apply live).
    Overrides are applied on top and restored to base when no window
    overrides them.
    """

    def __init__(
        self,
        manager: DownloadManager,
        store: DownloadStore,
        *,
        clock: Callable[[], datetime] | None = None,
        tick_interval: float = 20.0,
        rate_limiter: TokenBucket | None = None,
        base_rate_limit_bps: int | None | Callable[[], int | None] = None,
        base_max_parallel: int | Callable[[], int] | None = None,
        on_change: Callable[[ScheduleState], None] | None = None,
    ) -> None:
        self._manager = manager
        self._store = store
        self._clock = clock or manager.now
        self._tick_interval = max(0.05, float(tick_interval))
        self._rate_limiter = rate_limiter
        self._base_rate = base_rate_limit_bps
        self._base_parallel = (
            base_max_parallel
            if base_max_parallel is not None
            else manager.max_parallel
        )
        self._on_change = on_change
        self._state = ScheduleState()
        self._started_ids: set[int] = set()
        self._applied_rate: object = _UNSET
        self._applied_parallel: object = _UNSET
        self._task: asyncio.Task | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._tick_lock = asyncio.Lock()

    # -- inspection ---------------------------------------------------------

    @property
    def state(self) -> ScheduleState:
        """Last evaluated schedule state (for status-bar display)."""
        return self._state

    def set_on_change(
        self, callback: Callable[[ScheduleState], None] | None
    ) -> None:
        self._on_change = callback

    def set_base_rate_limit_bps(
        self, value: int | None | Callable[[], int | None]
    ) -> None:
        self._base_rate = value
        self._applied_rate = _UNSET  # force re-apply next tick
        self.request_tick()

    def set_base_max_parallel(
        self, value: int | Callable[[], int]
    ) -> None:
        self._base_parallel = value
        self._applied_parallel = _UNSET
        self.request_tick()

    # -- CRUD (thread-safe) ---------------------------------------------------

    def list_schedules(self) -> list[Schedule]:
        return [Schedule.from_record(r) for r in self._store.list_schedules()]

    def add_schedule(self, schedule: Schedule) -> int:
        schedule_id = self._store.create_schedule(**schedule.store_kwargs())
        schedule.id = schedule_id
        self.request_tick()
        return schedule_id

    def update_schedule(self, schedule: Schedule) -> None:
        if schedule.id is None:
            raise ValueError("Cannot update a schedule without an id")
        self._store.update_schedule(schedule.id, **schedule.store_kwargs())
        self.request_tick()

    def delete_schedule(self, schedule_id: int) -> bool:
        deleted = self._store.delete_schedule(schedule_id)
        self.request_tick()
        return deleted

    # -- lifecycle --------------------------------------------------------------

    async def start(self) -> None:
        """Bind to the running loop, evaluate now, tick periodically.

        The first evaluation treats an open window as just-entered
        (queued downloads start); a window that passed while the app
        was closed does nothing.
        """
        self._loop = asyncio.get_running_loop()
        await self.tick_once()
        if self._task is None or self._task.done():
            self._task = asyncio.ensure_future(self._tick_loop())

    async def stop(self) -> None:
        """Stop ticking and restore base rate/parallel settings.

        Downloads are left as they are — pausing them is the manager
        shutdown's job, not the scheduler's.
        """
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        self._apply_overrides(ScheduleState())
        self._state = ScheduleState()

    def refresh_overrides(self) -> None:
        """Re-apply rate/parallel overrides for the current state now.

        Synchronous and thread-safe (bucket/manager setters are), so
        the settings dialog can make base-setting edits take effect
        immediately instead of at the next tick.
        """
        self._apply_overrides(self._state)

    def request_tick(self) -> None:
        """Ask for an out-of-band tick (thread-safe, best-effort)."""
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        loop.call_soon_threadsafe(
            lambda: asyncio.ensure_future(self.tick_once())
        )

    async def _tick_loop(self) -> None:
        while True:
            await asyncio.sleep(self._tick_interval)
            try:
                await self.tick_once()
            except Exception:
                logger.exception("Scheduler tick failed")

    # -- the tick -----------------------------------------------------------------

    async def tick_once(self) -> ScheduleState:
        """Evaluate windows once and act. Deterministic with fake clock."""
        async with self._tick_lock:
            return await self._tick_locked()

    async def _tick_locked(self) -> ScheduleState:
        now = self._clock()
        previous = self._state
        state = evaluate(self.list_schedules(), now)
        self._state = state

        self._reconcile_started()
        self._apply_overrides(state)

        leaving = previous.any_active and not state.any_active
        if leaving and previous.pause_on_end:
            await self._pause_scheduler_started()

        if state.any_active:
            await self._start_eligible(now)
        await self._start_due(now)
        self._manager.pump()

        if state.active_ids != previous.active_ids and self._on_change:
            try:
                self._on_change(state)
            except Exception:
                logger.exception("Scheduler on_change callback failed")
        return state

    def _reconcile_started(self) -> None:
        """Forget scheduler-started ids that finished or were paused."""
        if not self._started_ids:
            return
        states = {m.id: m.state for m in self._manager.list()}
        self._started_ids = {
            download_id
            for download_id in self._started_ids
            if states.get(download_id) not in _TRACKING_DONE
            and download_id in states
        }

    def _base_rate_value(self) -> int | None:
        value = self._base_rate() if callable(self._base_rate) else self._base_rate
        return value or None

    def _base_parallel_value(self) -> int:
        value = (
            self._base_parallel()
            if callable(self._base_parallel)
            else self._base_parallel
        )
        return max(1, int(value))

    def _apply_overrides(self, state: ScheduleState) -> None:
        if state.rate_override_bps is None:
            effective_rate = self._base_rate_value()
        elif state.rate_override_bps == 0:
            effective_rate = None  # unlimited during window
        else:
            effective_rate = state.rate_override_bps
        if self._rate_limiter is not None and effective_rate != self._applied_rate:
            self._rate_limiter.set_rate(effective_rate)
            self._applied_rate = effective_rate
            logger.info(
                "Scheduler rate limit -> %s",
                f"{effective_rate} B/s" if effective_rate else "unlimited",
            )
        effective_parallel = (
            state.max_parallel_override
            if state.max_parallel_override is not None
            else self._base_parallel_value()
        )
        if effective_parallel != self._applied_parallel:
            self._manager.set_max_parallel(effective_parallel)
            self._applied_parallel = effective_parallel
            logger.info(
                "Scheduler max parallel -> %d", effective_parallel
            )

    async def _pause_scheduler_started(self) -> None:
        """Window closed with pause policy: pause only what we started."""
        states = {m.id: m.state for m in self._manager.list()}
        for download_id in sorted(self._started_ids):
            if states.get(download_id) in (
                DownloadState.DOWNLOADING,
                DownloadState.QUEUED,
            ):
                logger.info(
                    "Window ended; pausing scheduler-started #%d",
                    download_id,
                )
                await self._manager.pause(download_id)
        self._started_ids.clear()

    async def _start_eligible(self, now: datetime) -> None:
        """Start queued/interrupted downloads during an open window."""
        for managed in self._manager.list():
            if managed.state not in _STARTABLE_BY_SCHEDULER:
                continue
            if managed.scheduled_at is not None and managed.scheduled_at > now:
                continue  # one-time schedule still in the future
            if managed.wanted and managed.state is DownloadState.QUEUED:
                continue  # already queued to run; pump handles it
            await self._manager.start_download(managed.id)
            self._started_ids.add(managed.id)

    async def _start_due(self, now: datetime) -> None:
        """Start one-time scheduled downloads whose time has come."""
        for managed in self._manager.list():
            if managed.scheduled_at is None or managed.scheduled_at > now:
                continue
            if managed.state not in _STARTABLE_BY_SCHEDULER:
                continue  # user paused/cancelled it: respect that
            logger.info(
                "Scheduled start due for #%d (%s)",
                managed.id,
                managed.filename,
            )
            await self._manager.start_download(managed.id)
            self._started_ids.add(managed.id)


# -- post-completion actions ------------------------------------------------------

#: Executor signature: (action, command) -> None. Injectable for tests.
Executor = Callable[[str, str], None]

#: States that block "all downloads complete".
_PENDING_STATES = frozenset(
    {
        DownloadState.DOWNLOADING,
        DownloadState.QUEUED,
        DownloadState.INTERRUPTED,
    }
)


def default_executor(
    action: str,
    command: str,
    *,
    notify: Callable[[], None] | None = None,
) -> None:
    """Real post-completion execution (never called by tests).

    ``notify`` is delegated to the UI callback. ``run_command`` runs
    the user's own configured shell command. ``shutdown`` issues the
    OS shutdown with a grace period where supported (Windows:
    ``shutdown /s /t 60`` — cancel with ``shutdown /a``).
    """
    if action == "notify":
        if notify is not None:
            notify()
        return
    if action == "run_command":
        if command.strip():
            logger.info("Post-completion command: %s", command)
            subprocess.Popen(command, shell=True)
        return
    if action == "shutdown":
        if sys.platform == "win32":
            argv = ["shutdown", "/s", "/t", "60"]
        elif sys.platform == "darwin":
            argv = [
                "osascript", "-e",
                'tell application "System Events" to shut down',
            ]
        elif sys.platform.startswith("linux"):
            argv = ["systemctl", "poweroff"]
        else:  # pragma: no cover - exotic platform
            logger.warning(
                "Shutdown action not supported on %s; skipping",
                sys.platform,
            )
            return
        logger.info("Post-completion shutdown: %s", " ".join(argv))
        subprocess.Popen(argv)
        return
    logger.warning("Unknown post-completion action %r", action)


class PostCompletionWatcher:
    """Fire the configured action once when a batch of downloads ends.

    Arming rule (what makes this safe): the watcher arms only after
    observing a download actually ``downloading``; it fires only on a
    ``completed`` transition that leaves nothing pending
    (downloading/queued/interrupted). Paused/cancelled/failed
    downloads don't block — the user set them aside. Consequences:
    restoring an already-empty or all-completed queue never fires,
    and emptying the queue by pausing/cancelling never fires.
    """

    def __init__(
        self,
        manager: DownloadManager,
        settings_provider: Callable[[], tuple[str, str]],
        *,
        executor: Executor | None = None,
        notify: Callable[[], None] | None = None,
    ) -> None:
        self._manager = manager
        self._settings_provider = settings_provider
        self._notify = notify
        self._executor = executor or (
            lambda action, command: default_executor(
                action, command, notify=self._notify
            )
        )
        self._armed = False
        manager.add_state_listener(self._on_state)

    @property
    def armed(self) -> bool:
        return self._armed

    def _on_state(self, download_id: int, state: DownloadState) -> None:
        if state is DownloadState.DOWNLOADING:
            self._armed = True
            return
        if state is not DownloadState.COMPLETED or not self._armed:
            return
        pending = any(
            m.state in _PENDING_STATES for m in self._manager.list()
        )
        if pending:
            return
        self._armed = False
        action, command = self._settings_provider()
        if action in (None, "", "none"):
            return
        logger.info("All downloads complete; action=%s", action)
        self._executor(action, command)
