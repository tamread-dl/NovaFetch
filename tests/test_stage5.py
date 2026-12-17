"""Stage 5 tests: priorities, scheduler windows, scheduled starts,
post-completion actions, and the scheduler UI (offscreen).

Window evaluation is pure and tested against a fake clock; scheduler
behaviour runs against the real manager + local HTTP server with
manual ticks, so timing is deterministic.
"""

from __future__ import annotations

import asyncio
import os
import sqlite3
import time as time_module
from datetime import datetime, time, timedelta
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

from novafetch.engine.models import DownloadSpec, DownloadState, Priority
from novafetch.engine.ratelimit import TokenBucket
from novafetch.services.manager import DownloadManager
from novafetch.services.scheduler import (
    PostCompletionWatcher,
    Schedule,
    Scheduler,
    WindowEndPolicy,
    evaluate,
    schedule_active_at,
)
from novafetch.storage.db import DownloadStore

from conftest import make_bytes

# 2026-12-14 is a Monday (weekday 0); 18 Fri, 19 Sat, 20 Sun.
MON = datetime(2026, 12, 14)
FRI = datetime(2026, 12, 18)
SAT = datetime(2026, 12, 19)
SUN = datetime(2026, 12, 20)


def at(day: datetime, hour: int, minute: int = 0) -> datetime:
    return day.replace(hour=hour, minute=minute)


class FakeClock:
    def __init__(self, start: datetime) -> None:
        self._now = start

    def now(self) -> datetime:
        return self._now

    def set(self, moment: datetime) -> None:
        self._now = moment


def night_schedule(**kwargs) -> Schedule:
    defaults = dict(
        name="Night",
        days=frozenset({0}),  # Monday 23:00 -> Tuesday 07:00
        start=time(23, 0),
        stop=time(7, 0),
    )
    defaults.update(kwargs)
    return Schedule(**defaults)


async def wait_for_state(manager, download_id, state, timeout=10.0):
    deadline = time_module.monotonic() + timeout
    while time_module.monotonic() < deadline:
        managed = manager.get(download_id)
        if managed is not None and managed.state is state:
            return managed
        await asyncio.sleep(0.02)
    raise AssertionError(
        f"download {download_id} never reached {state}; "
        f"now {manager.get(download_id)}"
    )


# -- pure window evaluation -----------------------------------------------------


def test_same_day_window_boundaries():
    schedule = Schedule(
        name="Work", days=frozenset({0}), start=time(9, 0), stop=time(17, 0)
    )
    assert not schedule_active_at(schedule, at(MON, 8, 59))
    assert schedule_active_at(schedule, at(MON, 9, 0))  # start inclusive
    assert schedule_active_at(schedule, at(MON, 16, 59))
    assert not schedule_active_at(schedule, at(MON, 17, 0))  # stop exclusive
    assert not schedule_active_at(schedule, at(MON + timedelta(days=1), 10))


def test_cross_midnight_window_belongs_to_start_day():
    # Friday 23:00 -> Saturday 07:00.
    schedule = Schedule(
        name="Fri night", days=frozenset({4}),
        start=time(23, 0), stop=time(7, 0),
    )
    assert schedule.crosses_midnight
    assert not schedule_active_at(schedule, at(FRI, 22, 59))
    assert schedule_active_at(schedule, at(FRI, 23, 0))
    assert schedule_active_at(schedule, at(SAT, 3, 0))  # into Saturday
    assert schedule_active_at(schedule, at(SAT, 6, 59))
    assert not schedule_active_at(schedule, at(SAT, 7, 0))
    assert not schedule_active_at(schedule, at(SAT, 23, 30))  # not Sat's
    assert not schedule_active_at(schedule, at(SUN, 3, 0))


def test_disabled_schedule_never_active():
    schedule = night_schedule(enabled=False)
    assert not schedule_active_at(schedule, at(MON, 23, 30))
    assert not evaluate([schedule], at(MON, 23, 30)).any_active


def test_schedule_validation():
    with pytest.raises(ValueError):
        Schedule(name="x", days=frozenset({0}),
                 start=time(9, 0), stop=time(9, 0))
    with pytest.raises(ValueError):
        Schedule(name="x", days=frozenset(),
                 start=time(9, 0), stop=time(17, 0))
    with pytest.raises(ValueError):
        Schedule(name="  ", days=frozenset({0}),
                 start=time(9, 0), stop=time(17, 0))
    with pytest.raises(ValueError):
        Schedule(name="x", days=frozenset({7}),
                 start=time(9, 0), stop=time(17, 0))


def test_evaluate_conflict_rules():
    moment = at(MON, 23, 30)
    capped = night_schedule(
        name="capped", rate_limit_override_bps=500_000,
        max_parallel_override=2,
    )
    unlimited = night_schedule(
        name="unlimited", rate_limit_override_bps=0,
        max_parallel_override=5,
        on_window_end=WindowEndPolicy.LET_FINISH,
    )
    plain = night_schedule(name="plain")

    state = evaluate([capped, unlimited], moment)
    assert state.any_active and len(state.active) == 2
    assert state.rate_override_bps == 500_000  # most restrictive wins
    assert state.max_parallel_override == 5  # largest wins
    assert state.pause_on_end  # any pause_active wins

    assert evaluate([unlimited], moment).rate_override_bps == 0
    assert evaluate([plain], moment).rate_override_bps is None
    assert evaluate([plain], moment).max_parallel_override is None
    assert not evaluate([capped], at(MON, 12)).any_active


def test_schedule_labels():
    assert night_schedule(days=frozenset(range(7))).days_label == "Every day"
    assert night_schedule(days=frozenset(range(5))).days_label == "Weekdays"
    assert night_schedule(days=frozenset({5, 6})).days_label == "Weekends"
    assert night_schedule().window_label == "23:00–07:00 (+1d)"


# -- storage ---------------------------------------------------------------------


def test_schedule_crud_round_trip(store):
    schedule_id = store.create_schedule(
        name="Night", enabled=True, days=frozenset({0, 2, 4}),
        start_time=time(23, 0), stop_time=time(7, 0),
        on_window_end="let_finish", max_parallel_override=4,
        rate_limit_bps_override=0,
    )
    record = store.get_schedule(schedule_id)
    assert record is not None
    assert record.days == frozenset({0, 2, 4})
    assert record.start_time == time(23, 0)
    assert record.stop_time == time(7, 0)
    assert record.on_window_end == "let_finish"
    assert record.max_parallel_override == 4
    assert record.rate_limit_bps_override == 0

    store.update_schedule(schedule_id, enabled=False, days=frozenset({1}))
    record = store.get_schedule(schedule_id)
    assert not record.enabled and record.days == frozenset({1})

    assert store.delete_schedule(schedule_id)
    assert store.list_schedules() == []


def test_priority_scheduled_migration(tmp_path):
    """A pre-Stage-5 DB gains priority/scheduled_at columns on open."""
    db_path = tmp_path / "old.db"
    store = DownloadStore(db_path)
    record_id = store.create_download(
        url="https://example.com/a.bin", filename="a.bin",
        dest_dir=str(tmp_path), part_path=tmp_path / "a.bin.part",
        final_path=tmp_path / "a.bin",
    )
    store.close()
    with sqlite3.connect(db_path) as conn:
        conn.execute("ALTER TABLE downloads DROP COLUMN priority")
        conn.execute("ALTER TABLE downloads DROP COLUMN scheduled_at")
    reopened = DownloadStore(db_path)
    record = reopened.get_download(record_id)
    assert record.priority is Priority.NORMAL
    assert record.scheduled_at is None
    reopened.close()


# -- priorities + queue order ------------------------------------------------------


def test_priority_pump_order_non_preemptive(http_server, store, dest_dir):
    async def main():
        manager = DownloadManager(store, max_parallel=1)
        await manager.start()
        blocker_url = http_server.add_file(
            "/blocker.bin", make_bytes(1024 * 1024, seed=1)
        )
        normal_url = http_server.add_file(
            "/normal.bin", make_bytes(512 * 1024, seed=2)
        )
        high_url = http_server.add_file(
            "/high.bin", make_bytes(512 * 1024, seed=3)
        )
        slow = {"rate_limit_bps": 128 * 1024, "connections": 1}
        blocker = manager.add(
            DownloadSpec(url=blocker_url, dest_dir=dest_dir, **slow)
        )
        await wait_for_state(manager, blocker, DownloadState.DOWNLOADING)
        normal = manager.add(
            DownloadSpec(url=normal_url, dest_dir=dest_dir, **slow)
        )
        high = manager.add(
            DownloadSpec(
                url=high_url, dest_dir=dest_dir,
                priority=Priority.HIGH, **slow,
            )
        )
        # Non-preemptive: blocker keeps running despite the High add.
        await asyncio.sleep(0.2)
        assert manager.get(blocker).state is DownloadState.DOWNLOADING
        assert manager.get(high).state is DownloadState.QUEUED

        await manager.pause(blocker)
        # High jumps ahead of the earlier-queued Normal.
        await wait_for_state(manager, high, DownloadState.DOWNLOADING)
        assert manager.get(normal).state is DownloadState.QUEUED

        await manager.cancel(high)
        await wait_for_state(manager, normal, DownloadState.DOWNLOADING)
        await manager.cancel(normal)
        await manager.shutdown()

    asyncio.run(main())


def test_move_in_queue_and_priority_persist(store, dest_dir):
    manager = DownloadManager(store, max_parallel=1)
    ids = [
        manager.add(
            DownloadSpec(
                url=f"https://example.com/{name}.bin", dest_dir=dest_dir,
                priority=Priority.HIGH if name == "b" else Priority.NORMAL,
                scheduled_at=(
                    datetime(2026, 12, 20, 9, 0) if name == "c" else None
                ),
            ),
            autostart=False,
        )
        for name in ("a", "b", "c")
    ]
    assert [m.id for m in manager.list()] == ids
    assert manager.move_in_queue(ids[2], -1)
    assert manager.move_in_queue(ids[2], -1)
    assert not manager.move_in_queue(ids[2], -1)  # already at top
    assert [m.id for m in manager.list()] == [ids[2], ids[0], ids[1]]
    manager.set_priority(ids[0], Priority.LOW)

    restored = DownloadManager(store, max_parallel=1)
    restored.restore()
    listed = restored.list()
    assert [m.id for m in listed] == [ids[2], ids[0], ids[1]]
    by_id = {m.id: m for m in listed}
    assert by_id[ids[1]].priority is Priority.HIGH
    assert by_id[ids[0]].priority is Priority.LOW
    assert by_id[ids[2]].scheduled_at == datetime(2026, 12, 20, 9, 0)


# -- scheduler behaviour -------------------------------------------------------------


def make_scheduler(manager, store, clock, **kwargs):
    kwargs.setdefault("tick_interval", 3600)  # manual ticks in tests
    return Scheduler(manager, store, clock=clock.now, **kwargs)


def test_window_opens_starts_closes_pauses(http_server, store, dest_dir):
    async def main():
        clock = FakeClock(at(MON, 22, 0))
        manager = DownloadManager(store, max_parallel=2, clock=clock.now)
        scheduler = make_scheduler(manager, store, clock)
        scheduler.add_schedule(night_schedule())
        url = http_server.add_file(
            "/night.bin", make_bytes(1024 * 1024, seed=4)
        )
        download_id = manager.add(
            DownloadSpec(
                url=url, dest_dir=dest_dir,
                rate_limit_bps=128 * 1024, connections=1,
            ),
            autostart=False,
        )
        await manager.start()
        await scheduler.tick_once()  # 22:00, window closed
        assert manager.get(download_id).state is DownloadState.QUEUED

        clock.set(at(MON, 23, 5))
        await scheduler.tick_once()  # window opens
        await wait_for_state(manager, download_id, DownloadState.DOWNLOADING)

        clock.set(at(MON + timedelta(days=1), 7, 5))
        await scheduler.tick_once()  # window closed, pause_active
        assert manager.get(download_id).state is DownloadState.PAUSED
        await manager.shutdown()

    asyncio.run(main())


def test_let_finish_completes_past_window_end(http_server, store, dest_dir):
    async def main():
        clock = FakeClock(at(MON, 23, 5))
        manager = DownloadManager(store, max_parallel=2, clock=clock.now)
        scheduler = make_scheduler(manager, store, clock)
        scheduler.add_schedule(
            night_schedule(on_window_end=WindowEndPolicy.LET_FINISH)
        )
        url = http_server.add_file(
            "/finish.bin", make_bytes(256 * 1024, seed=5)
        )
        download_id = manager.add(
            DownloadSpec(
                url=url, dest_dir=dest_dir,
                rate_limit_bps=128 * 1024, connections=1,
            ),
            autostart=False,
        )
        await manager.start()
        await scheduler.tick_once()
        await wait_for_state(manager, download_id, DownloadState.DOWNLOADING)
        clock.set(at(MON + timedelta(days=1), 7, 5))
        await scheduler.tick_once()  # window ends, let_finish
        assert manager.get(download_id).state is DownloadState.DOWNLOADING
        await wait_for_state(manager, download_id, DownloadState.COMPLETED)
        await manager.shutdown()

    asyncio.run(main())


def test_manual_pause_inside_window_not_overridden(
    http_server, store, dest_dir
):
    async def main():
        clock = FakeClock(at(MON, 23, 5))
        manager = DownloadManager(store, max_parallel=2, clock=clock.now)
        scheduler = make_scheduler(manager, store, clock)
        scheduler.add_schedule(night_schedule())
        url = http_server.add_file(
            "/manual.bin", make_bytes(1024 * 1024, seed=6)
        )
        download_id = manager.add(
            DownloadSpec(
                url=url, dest_dir=dest_dir,
                rate_limit_bps=128 * 1024, connections=1,
            ),
            autostart=False,
        )
        await manager.start()
        await scheduler.tick_once()
        await wait_for_state(manager, download_id, DownloadState.DOWNLOADING)

        await manager.pause(download_id)  # user pause inside window
        await scheduler.tick_once()
        await scheduler.tick_once()
        assert manager.get(download_id).state is DownloadState.PAUSED
        await manager.shutdown()

    asyncio.run(main())


def test_manual_download_not_paused_at_window_end(
    http_server, store, dest_dir
):
    async def main():
        clock = FakeClock(at(MON, 22, 0))  # outside window
        manager = DownloadManager(store, max_parallel=2, clock=clock.now)
        scheduler = make_scheduler(manager, store, clock)
        scheduler.add_schedule(night_schedule())
        url = http_server.add_file(
            "/mine.bin", make_bytes(1024 * 1024, seed=7)
        )
        download_id = manager.add(
            DownloadSpec(
                url=url, dest_dir=dest_dir,
                rate_limit_bps=128 * 1024, connections=1,
            ),
            autostart=True,  # user-started, not scheduler-started
        )
        await manager.start()
        await wait_for_state(manager, download_id, DownloadState.DOWNLOADING)
        clock.set(at(MON, 23, 5))
        await scheduler.tick_once()  # window opens around it
        clock.set(at(MON + timedelta(days=1), 7, 5))
        await scheduler.tick_once()  # closes: must not pause user's
        assert manager.get(download_id).state is DownloadState.DOWNLOADING
        await manager.cancel(download_id)
        await manager.shutdown()

    asyncio.run(main())


def test_rate_and_parallel_overrides_applied_and_restored(store):
    async def main():
        clock = FakeClock(at(MON, 22, 0))
        bucket = TokenBucket(1024 * 1024)
        manager = DownloadManager(
            store, max_parallel=1, clock=clock.now,
            shared_rate_limiter=bucket,
        )
        scheduler = make_scheduler(
            manager, store, clock,
            rate_limiter=bucket,
            base_rate_limit_bps=1024 * 1024,
            base_max_parallel=1,
        )
        scheduler.add_schedule(
            night_schedule(
                rate_limit_override_bps=128 * 1024,
                max_parallel_override=3,
            )
        )
        await manager.start()
        await scheduler.tick_once()
        assert bucket.rate_bps == 1024 * 1024
        assert manager.max_parallel == 1

        clock.set(at(MON, 23, 5))
        await scheduler.tick_once()
        assert bucket.rate_bps == 128 * 1024
        assert manager.max_parallel == 3

        clock.set(at(MON + timedelta(days=1), 7, 5))
        await scheduler.tick_once()
        assert bucket.rate_bps == 1024 * 1024  # restored
        assert manager.max_parallel == 1
        await manager.shutdown()

    asyncio.run(main())


def test_unlimited_rate_override(store):
    async def main():
        clock = FakeClock(at(MON, 23, 5))
        bucket = TokenBucket(256 * 1024)
        manager = DownloadManager(store, clock=clock.now)
        scheduler = make_scheduler(
            manager, store, clock,
            rate_limiter=bucket,
            base_rate_limit_bps=256 * 1024,
        )
        scheduler.add_schedule(night_schedule(rate_limit_override_bps=0))
        await manager.start()
        await scheduler.tick_once()
        assert bucket.is_unlimited
        clock.set(at(MON + timedelta(days=1), 7, 5))
        await scheduler.tick_once()
        assert bucket.rate_bps == 256 * 1024
        await manager.shutdown()

    asyncio.run(main())


def test_scheduled_at_due_starts_future_waits(http_server, store, dest_dir):
    async def main():
        clock = FakeClock(at(MON, 10, 0))
        manager = DownloadManager(store, max_parallel=2, clock=clock.now)
        scheduler = make_scheduler(manager, store, clock)
        url = http_server.add_file(
            "/later.bin", make_bytes(64 * 1024, seed=8)
        )
        due_id = manager.add(
            DownloadSpec(
                url=url, dest_dir=dest_dir, connections=1,
                scheduled_at=at(MON, 11, 0),
            ),
            autostart=True,  # wanted, but pump must hold until due
        )
        future_id = manager.add(
            DownloadSpec(
                url=url, dest_dir=dest_dir, filename="future.bin",
                connections=1, scheduled_at=at(MON + timedelta(days=1), 11),
            ),
            autostart=False,
        )
        await manager.start()
        await asyncio.sleep(0.2)
        assert manager.get(due_id).state is DownloadState.QUEUED

        clock.set(at(MON, 10, 30))
        await scheduler.tick_once()
        assert manager.get(due_id).state is DownloadState.QUEUED

        clock.set(at(MON, 11, 0))
        await scheduler.tick_once()
        await wait_for_state(manager, due_id, DownloadState.COMPLETED)
        assert manager.get(due_id).scheduled_at is None  # cleared
        assert manager.get(future_id).state is DownloadState.QUEUED
        await manager.shutdown()

    asyncio.run(main())


def test_missed_window_and_start_inside_window(http_server, store, dest_dir):
    async def main():
        url = http_server.add_file(
            "/queued.bin", make_bytes(512 * 1024, seed=9)
        )
        spec = DownloadSpec(
            url=url, dest_dir=dest_dir,
            rate_limit_bps=128 * 1024, connections=1,
        )
        # Window already passed while "closed": nothing retroactive.
        clock = FakeClock(at(MON + timedelta(days=1), 12, 0))
        manager = DownloadManager(store, clock=clock.now)
        scheduler = make_scheduler(manager, store, clock)
        scheduler.add_schedule(night_schedule())
        download_id = manager.add(spec, autostart=False)
        await manager.start()
        await scheduler.start()  # initial evaluation outside window
        await asyncio.sleep(0.2)
        assert manager.get(download_id).state is DownloadState.QUEUED
        await scheduler.stop()

        # Restart inside the window: behaves as entering it.
        clock.set(at(MON + timedelta(days=7), 23, 30))  # next Monday
        await scheduler.start()
        await wait_for_state(manager, download_id, DownloadState.DOWNLOADING)
        await scheduler.stop()
        await manager.cancel(download_id)
        await manager.shutdown()

    asyncio.run(main())


# -- post-completion -------------------------------------------------------------


def test_post_completion_fires_once_per_batch(http_server, store, dest_dir):
    async def main():
        manager = DownloadManager(store, max_parallel=1)
        calls: list[tuple[str, str]] = []
        PostCompletionWatcher(
            manager,
            lambda: ("run_command", "echo done"),
            executor=lambda action, command: calls.append((action, command)),
        )
        await manager.start()
        url = http_server.add_file(
            "/one.bin", make_bytes(64 * 1024, seed=10)
        )
        first = manager.add(
            DownloadSpec(url=url, dest_dir=dest_dir, connections=1)
        )
        second = manager.add(
            DownloadSpec(
                url=url, dest_dir=dest_dir, filename="two.bin",
                connections=1,
            )
        )
        await wait_for_state(manager, first, DownloadState.COMPLETED)
        assert calls == []  # second still pending: no premature fire
        await wait_for_state(manager, second, DownloadState.COMPLETED)
        await asyncio.sleep(0.1)
        assert calls == [("run_command", "echo done")]

        third = manager.add(
            DownloadSpec(
                url=url, dest_dir=dest_dir, filename="three.bin",
                connections=1,
            )
        )
        await wait_for_state(manager, third, DownloadState.COMPLETED)
        await asyncio.sleep(0.1)
        assert len(calls) == 2  # new batch fires again
        await manager.shutdown()

    asyncio.run(main())


def test_post_completion_no_fire_on_pause_cancel_or_restore(
    http_server, store, dest_dir
):
    async def main():
        calls: list[tuple[str, str]] = []
        manager = DownloadManager(store, max_parallel=1)
        PostCompletionWatcher(
            manager,
            lambda: ("shutdown", ""),
            executor=lambda action, command: calls.append((action, command)),
        )
        url = http_server.add_file(
            "/slow.bin", make_bytes(1024 * 1024, seed=11)
        )
        download_id = manager.add(
            DownloadSpec(
                url=url, dest_dir=dest_dir,
                rate_limit_bps=128 * 1024, connections=1,
            )
        )
        await manager.start()
        await wait_for_state(manager, download_id, DownloadState.DOWNLOADING)
        await manager.pause(download_id)
        await asyncio.sleep(0.1)
        assert calls == []  # emptied by pause: no fire
        await manager.resume(download_id)
        await wait_for_state(manager, download_id, DownloadState.DOWNLOADING)
        await manager.cancel(download_id)
        await asyncio.sleep(0.1)
        assert calls == []  # emptied by cancel: no fire
        await manager.shutdown()

        # Restore of an all-completed queue never fires.
        done_id = store.create_download(
            url="https://example.com/done.bin", filename="done.bin",
            dest_dir=str(dest_dir), part_path=dest_dir / "done.bin.part",
            final_path=dest_dir / "done.bin",
            state=DownloadState.COMPLETED,
        )
        manager2 = DownloadManager(store)
        PostCompletionWatcher(
            manager2,
            lambda: ("shutdown", ""),
            executor=lambda action, command: calls.append((action, command)),
        )
        manager2.restore(autostart=True)
        await manager2.start()
        await asyncio.sleep(0.2)
        assert calls == []
        assert manager2.get(done_id).state is DownloadState.COMPLETED
        await manager2.shutdown()

    asyncio.run(main())


# -- UI (offscreen) ----------------------------------------------------------------

pytest.importorskip("PySide6")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from novafetch.storage.settings import AppSettings, SettingsStore  # noqa: E402
from novafetch.ui.dialogs import AddDownloadDialog, SettingsDialog  # noqa: E402
from novafetch.ui.download_list import build_context_menu  # noqa: E402
from novafetch.ui.main_window import MainWindow  # noqa: E402
from novafetch.ui.scheduler_dialog import (  # noqa: E402
    ScheduleEditDialog,
    SchedulerDialog,
)


@pytest.fixture(scope="session")
def qapp():
    app = QApplication.instance() or QApplication(["novafetch-tests"])
    yield app


@pytest.fixture()
def window(qapp, tmp_path):
    store = DownloadStore(tmp_path / "state.db")
    settings = AppSettings(
        download_dir=str(tmp_path / "dl"), minimize_to_tray=False
    )
    manager = DownloadManager(store, max_parallel=2)
    win = MainWindow(
        manager,
        settings=settings,
        settings_store=SettingsStore(tmp_path / "settings.json"),
        store=store,
    )
    win.show()
    qapp.processEvents()
    yield win
    win._quitting = True
    win.close()
    manager.close()
    store.close()
    qapp.processEvents()


def test_scheduler_dialog_add_edit_toggle(qapp, window):
    scheduler = window.scheduler
    first_id = scheduler.add_schedule(night_schedule(name="Night"))
    scheduler.add_schedule(
        Schedule(
            name="Weekend", days=frozenset({5, 6}),
            start=time(10, 0), stop=time(18, 0),
            on_window_end=WindowEndPolicy.LET_FINISH,
            rate_limit_override_bps=512 * 1024,
        )
    )
    dialog = SchedulerDialog(scheduler, window)
    assert dialog.list_widget.count() == 2
    assert "Night" in dialog.list_widget.item(0).text()
    assert "Weekends" in dialog.list_widget.item(1).text()

    # Edit round-trip through the edit dialog widgets.
    existing = scheduler.list_schedules()[0]
    edit = ScheduleEditDialog(existing, dialog)
    edit.name_edit.setText("Night owl")
    edit.day_checks[1].setChecked(True)  # add Tuesday
    edit.parallel_check.setChecked(True)
    edit.parallel_spin.setValue(6)
    edit.rate_combo.setCurrentIndex(2)
    edit.rate_spin.setValue(256)
    edited = edit.build_schedule()
    assert edited.id == first_id
    assert edited.name == "Night owl"
    assert edited.days == frozenset({0, 1})
    assert edited.max_parallel_override == 6
    assert edited.rate_limit_override_bps == 256 * 1024
    scheduler.update_schedule(edited)
    dialog.refresh()
    assert "Night owl" in dialog.list_widget.item(0).text()

    # Enabled checkbox in the list persists.
    item = dialog.list_widget.item(0)
    item.setCheckState(Qt.CheckState.Unchecked)
    qapp.processEvents()
    assert not scheduler.list_schedules()[0].enabled
    dialog.close()


def test_priority_menu_and_window_actions(qapp, window, tmp_path):
    manager = window.manager
    first = manager.add(
        DownloadSpec(
            url="https://example.com/a.bin", dest_dir=tmp_path / "dl"
        ),
        autostart=False,
    )
    second = manager.add(
        DownloadSpec(
            url="https://example.com/b.bin", dest_dir=tmp_path / "dl"
        ),
        autostart=False,
    )
    window.refresh_all()
    row = window.model.row_by_id(second)
    menu = build_context_menu(row)
    submenus = [a.menu() for a in menu.actions() if a.menu() is not None]
    assert len(submenus) == 1
    priority_actions = {
        a.data()[0]: a for a in submenus[0].actions() if a.data()
    }
    assert priority_actions["priority_normal"].isChecked()
    assert not priority_actions["priority_high"].isChecked()

    window.handle_action("priority_high", second)
    assert manager.get(second).priority is Priority.HIGH
    row = window.model.row_by_id(second)
    assert row.priority is Priority.HIGH

    window.handle_action("move_up", second)
    assert [m.id for m in manager.list()] == [second, first]
    window.handle_action("move_down", second)
    assert [m.id for m in manager.list()] == [first, second]


def test_add_dialog_priority_and_scheduled_start(qapp, tmp_path):
    settings = AppSettings(download_dir=str(tmp_path / "dl"))
    dialog = AddDownloadDialog(
        settings, initial_url="https://example.com/file.zip"
    )
    dialog.priority_combo.setCurrentIndex(0)  # High
    dialog.schedule_check.setChecked(True)
    spec = dialog.build_spec()
    assert spec.priority is Priority.HIGH
    assert spec.scheduled_at is not None
    assert spec.scheduled_at > datetime.now() - timedelta(minutes=1)
    dialog._accept(True)  # Start Now with a schedule -> still queues
    assert dialog.autostart is False


def test_settings_dialog_post_completion(qapp, tmp_path):
    settings = AppSettings(download_dir=str(tmp_path / "dl"))
    dialog = SettingsDialog(settings)
    dialog.completion_combo.setCurrentIndex(3)  # Shut down computer
    assert "shut down" in dialog.completion_warning.text()
    dialog.apply_to(settings)
    assert settings.on_all_complete == "shutdown"

    dialog.completion_combo.setCurrentIndex(2)  # Run a command
    dialog.completion_command_edit.setText("echo done")
    assert dialog.completion_command_edit.isEnabled()
    dialog.apply_to(settings)
    assert settings.on_all_complete == "run_command"
    assert settings.on_all_complete_command == "echo done"


def test_status_bar_schedule_indicator(qapp, window):
    from novafetch.services.scheduler import ScheduleState

    schedule = night_schedule(name="Night")
    window._on_schedule_change(ScheduleState(active=(schedule,)))
    assert "Night" in window._status_schedule.text()
    assert "23:00" in window._status_schedule.text()
    window._on_schedule_change(ScheduleState())
    assert window._status_schedule.text() == ""
