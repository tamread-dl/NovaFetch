"""Stage 3: crash recovery, revalidation, queue restore, manager, CLI."""

from __future__ import annotations

import asyncio
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

from novafetch import cli
from novafetch.engine.downloader import Downloader
from novafetch.engine.models import DownloadSpec, DownloadState, Segment
from novafetch.services.manager import DownloadManager
from novafetch.storage.db import DownloadStore

from conftest import HttpTestServer, make_bytes
from test_downloader import FAST_RETRY, MIB, make_downloader, sha256

REPO_ROOT = Path(__file__).resolve().parent.parent
MANAGER_KWARGS = dict(
    min_segment_size=64 * 1024,
    min_split_remaining=128 * 1024,
    retry_policy=FAST_RETRY,
    progress_interval=0.05,
    persist_interval=0.2,
)


def paused_download(
    http_server: HttpTestServer,
    store: DownloadStore,
    dest_dir: Path,
    path: str,
    data: bytes,
    *,
    threshold: int = 512 * 1024,
    rate: int = MIB,
    connections: int = 4,
    **add_kwargs,
):
    """Start a rate-limited download and pause it mid-flight."""
    url = http_server.add_file(path, data, **add_kwargs)
    spec = DownloadSpec(
        url=url,
        dest_dir=dest_dir,
        connections=connections,
        rate_limit_bps=rate,
    )
    downloader = make_downloader(store)

    def pause_at(snapshot) -> None:
        if snapshot.downloaded_bytes >= threshold:
            downloader.pause()

    result = asyncio.run(downloader.run(spec, on_progress=pause_at))
    assert result.state is DownloadState.PAUSED
    assert 0 < result.downloaded_bytes < len(data)
    return url, result


def resume_fresh(
    store: DownloadStore, url: str, dest_dir: Path, connections: int = 4
):
    spec = DownloadSpec(url=url, dest_dir=dest_dir, connections=connections)
    return asyncio.run(make_downloader(store).run(spec))


# -- periodic persistence ----------------------------------------------------


def test_periodic_persistence_during_download(
    http_server: HttpTestServer, store: DownloadStore, dest_dir: Path
):
    """State reaches SQLite while downloading, not only on pause."""
    data = make_bytes(4 * MIB, seed=41)
    url = http_server.add_file("/periodic.bin", data)
    spec = DownloadSpec(
        url=url, dest_dir=dest_dir, connections=4,
        rate_limit_bps=512 * 1024,
    )
    downloader = make_downloader(
        store, persist_interval=0.2, persist_bytes=64 * 1024
    )

    async def main() -> None:
        task = asyncio.create_task(downloader.run(spec))
        deadline = time.monotonic() + 10
        recorded = 0
        while time.monotonic() < deadline:
            records = store.list_downloads()
            if records and records[0].downloaded_bytes > 0:
                recorded = records[0].downloaded_bytes
                segments = store.load_segments(records[0].id)
                assert sum(s.downloaded for s in segments) == recorded
                assert records[0].state is DownloadState.DOWNLOADING
                break
            await asyncio.sleep(0.05)
        assert recorded > 0, "no periodic persistence observed"
        assert not task.done()
        downloader.pause()
        result = await task
        assert result.state is DownloadState.PAUSED
        assert result.downloaded_bytes >= recorded

    asyncio.run(main())


def test_store_wal_and_atomic_save_state(
    store: DownloadStore, dest_dir: Path
):
    journal = store._conn.execute("PRAGMA journal_mode").fetchone()[0]
    synchronous = store._conn.execute("PRAGMA synchronous").fetchone()[0]
    assert journal == "wal"
    assert synchronous == 1  # NORMAL

    record_id = store.create_download(
        url="http://example.com/f.bin",
        filename="f.bin",
        dest_dir=dest_dir,
        part_path=dest_dir / "f.bin.part",
        final_path=dest_dir / "f.bin",
        total_size=1000,
        state=DownloadState.DOWNLOADING,
    )
    store.save_state(
        record_id,
        [Segment(0, 500, 200), Segment(500, 1000, 0)],
        state=DownloadState.PAUSED,
        downloaded_bytes=200,
    )
    record = store.get_download(record_id)
    assert record.state is DownloadState.PAUSED
    assert record.downloaded_bytes == 200
    assert store.load_segments(record_id)[0].downloaded == 200

    # Interrupted recovery honours exclusions.
    store.update_download(record_id, state=DownloadState.DOWNLOADING)
    assert store.recover_interrupted(exclude_ids={record_id}) == []
    assert store.recover_interrupted() == [record_id]
    assert store.get_download(record_id).state is DownloadState.INTERRUPTED


# -- hard crash ---------------------------------------------------------------


def test_hard_crash_kill9_then_resume(
    http_server: HttpTestServer, tmp_path: Path, dest_dir: Path
):
    data = make_bytes(6 * MIB, seed=31)
    url = http_server.add_file("/crash.bin", data)
    db_path = tmp_path / "crash.db"
    proc = subprocess.Popen(
        [
            sys.executable, "-m", "novafetch", "download", url,
            "-o", str(dest_dir), "-c", "4",
            "--rate-limit", "512", "--db", str(db_path),
        ],
        cwd=REPO_ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    record_id = None
    recorded = 0
    try:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            assert proc.poll() is None, "download exited before kill"
            try:
                with sqlite3.connect(
                    f"file:{db_path}?mode=ro", uri=True
                ) as conn:
                    row = conn.execute(
                        "SELECT id, downloaded_bytes FROM downloads"
                    ).fetchone()
            except sqlite3.Error:
                row = None
            if row and row[1] >= 2 * MIB:
                record_id, recorded = row
                break
            time.sleep(0.1)
        assert record_id is not None, "periodic persistence never reached 2 MiB"
    finally:
        proc.kill()  # SIGKILL: no cleanup handlers run
        proc.wait(timeout=10)

    # The dead process left the record 'downloading' with a .part file.
    with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True) as conn:
        state = conn.execute(
            "SELECT state FROM downloads WHERE id = ?", (record_id,)
        ).fetchone()[0]
    assert state == "downloading"
    assert (dest_dir / "crash.bin.part").exists()
    assert not (dest_dir / "crash.bin").exists()

    served_before = http_server.bytes_served["/crash.bin"]
    # Single connection on resume: no tail-stealing, so server-side
    # byte accounting measures exactly what resume re-fetched.
    completed = subprocess.run(
        [
            sys.executable, "-m", "novafetch", "resume", str(record_id),
            "-c", "1", "--rate-limit", "65536", "--db", str(db_path),
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    refetched = http_server.bytes_served["/crash.bin"] - served_before
    print(
        f"\ncrash test: file={len(data)} recorded_at_kill={recorded} "
        f"refetched_on_resume={refetched}"
    )
    assert sha256((dest_dir / "crash.bin").read_bytes()) == sha256(data)
    # Resume fetched the tail, not the whole file again.
    assert refetched < len(data) - recorded + MIB
    assert refetched < len(data) * 0.8


# -- revalidation ---------------------------------------------------------------


def test_etag_change_restarts_without_splicing(
    http_server: HttpTestServer, store: DownloadStore, dest_dir: Path
):
    v1 = make_bytes(2 * MIB, seed=51)
    v2 = make_bytes(2 * MIB, seed=52)  # same size, different bytes
    url, _ = paused_download(http_server, store, dest_dir, "/etag.bin", v1)
    entry = http_server.files["/etag.bin"]
    entry.data = v2
    entry.etag = '"test-etag-2"'
    http_server.reset_counters()

    result = resume_fresh(store, url, dest_dir)
    assert result.succeeded
    assert sha256(result.final_path.read_bytes()) == sha256(v2)
    # Full re-fetch: no v1 prefix was spliced onto v2.
    assert http_server.bytes_served["/etag.bin"] >= len(v2) * 0.95


def test_last_modified_change_restarts(
    http_server: HttpTestServer, store: DownloadStore, dest_dir: Path
):
    v1 = make_bytes(2 * MIB, seed=53)
    v2 = make_bytes(2 * MIB, seed=54)
    url, _ = paused_download(
        http_server, store, dest_dir, "/lm.bin", v1,
        etag=None, last_modified="Wed, 01 Jan 2025 00:00:00 GMT",
    )
    entry = http_server.files["/lm.bin"]
    entry.data = v2
    entry.last_modified = "Thu, 02 Jan 2025 00:00:00 GMT"
    http_server.reset_counters()

    result = resume_fresh(store, url, dest_dir)
    assert result.succeeded
    assert sha256(result.final_path.read_bytes()) == sha256(v2)
    assert http_server.bytes_served["/lm.bin"] >= len(v2) * 0.95


def test_size_change_restarts_even_with_same_etag(
    http_server: HttpTestServer, store: DownloadStore, dest_dir: Path
):
    v1 = make_bytes(2 * MIB, seed=55)
    v2 = make_bytes(3 * MIB, seed=56)
    url, _ = paused_download(http_server, store, dest_dir, "/size.bin", v1)
    http_server.files["/size.bin"].data = v2  # etag unchanged

    result = resume_fresh(store, url, dest_dir)
    assert result.succeeded
    assert result.final_path.stat().st_size == len(v2)
    assert sha256(result.final_path.read_bytes()) == sha256(v2)


def test_weak_etag_does_not_vouch_for_partial(
    http_server: HttpTestServer, store: DownloadStore, dest_dir: Path
):
    v1 = make_bytes(2 * MIB, seed=57)
    v2 = make_bytes(2 * MIB, seed=58)
    url, _ = paused_download(
        http_server, store, dest_dir, "/weak.bin", v1, etag='W/"same"'
    )
    http_server.files["/weak.bin"].data = v2  # weak etag unchanged
    http_server.reset_counters()

    result = resume_fresh(store, url, dest_dir)
    assert result.succeeded
    assert sha256(result.final_path.read_bytes()) == sha256(v2)
    assert http_server.bytes_served["/weak.bin"] >= len(v2) * 0.95


def test_no_validators_size_only_trust(
    http_server: HttpTestServer, store: DownloadStore, dest_dir: Path
):
    data = make_bytes(2 * MIB, seed=59)
    url, paused = paused_download(
        http_server, store, dest_dir, "/noval.bin", data, etag=None
    )
    http_server.reset_counters()

    # Single connection: no tail-steal overlap in server byte counts.
    result = resume_fresh(store, url, dest_dir, connections=1)
    assert result.succeeded
    assert sha256(result.final_path.read_bytes()) == sha256(data)
    # Trusted by matching size: only the tail was re-fetched.
    assert http_server.bytes_served["/noval.bin"] < (
        len(data) - paused.downloaded_bytes + 256 * 1024
    )


def test_unknown_size_resume_restarts(
    http_server: HttpTestServer, store: DownloadStore, dest_dir: Path
):
    data = make_bytes(2 * MIB, seed=60)
    url, _ = paused_download(
        http_server, store, dest_dir, "/chunked.bin", data,
        support_range=False, omit_content_length=True, etag=None,
        connections=1,
    )
    assert store.list_downloads()[0].total_size is None
    http_server.reset_counters()

    result = resume_fresh(store, url, dest_dir, connections=1)
    assert result.succeeded
    assert sha256(result.final_path.read_bytes()) == sha256(data)
    # No size, no validators: partial cannot be trusted, full re-fetch.
    assert http_server.bytes_served["/chunked.bin"] >= len(data) * 0.95


def test_ranges_lost_restarts_single_stream(
    http_server: HttpTestServer, store: DownloadStore, dest_dir: Path
):
    data = make_bytes(2 * MIB, seed=61)
    url, _ = paused_download(http_server, store, dest_dir, "/lost.bin", data)
    http_server.files["/lost.bin"].support_range = False
    http_server.reset_counters()

    result = resume_fresh(store, url, dest_dir)
    assert result.succeeded
    assert sha256(result.final_path.read_bytes()) == sha256(data)
    assert http_server.bytes_served["/lost.bin"] >= len(data) * 0.95


def test_ranges_gained_keeps_prefix(
    http_server: HttpTestServer, store: DownloadStore, dest_dir: Path
):
    data = make_bytes(2 * MIB, seed=62)
    url, paused = paused_download(
        http_server, store, dest_dir, "/gained.bin", data,
        support_range=False, connections=1,
    )
    http_server.files["/gained.bin"].support_range = True
    http_server.reset_counters()

    # Single connection: no tail-steal overlap in server byte counts.
    result = resume_fresh(store, url, dest_dir, connections=1)
    assert result.succeeded
    assert sha256(result.final_path.read_bytes()) == sha256(data)
    # Single-stream prefix was kept; only the tail came over the wire.
    assert http_server.bytes_served["/gained.bin"] < (
        len(data) - paused.downloaded_bytes + 256 * 1024
    )


# -- damaged .part ---------------------------------------------------------------


def test_missing_part_restarts_keeping_record(
    http_server: HttpTestServer, store: DownloadStore, dest_dir: Path
):
    data = make_bytes(2 * MIB, seed=63)
    url, _ = paused_download(http_server, store, dest_dir, "/gone.bin", data)
    record_id = store.list_downloads()[0].id
    (dest_dir / "gone.bin.part").unlink()

    result = resume_fresh(store, url, dest_dir)
    assert result.succeeded
    assert sha256(result.final_path.read_bytes()) == sha256(data)
    records = store.list_downloads()
    assert len(records) == 1 and records[0].id == record_id
    assert records[0].state is DownloadState.COMPLETED


def test_truncated_part_clamps_and_completes(
    http_server: HttpTestServer, store: DownloadStore, dest_dir: Path
):
    data = make_bytes(4 * MIB, seed=64)
    url, paused = paused_download(
        http_server, store, dest_dir, "/trunc.bin", data,
        threshold=MIB,
    )
    part = dest_dir / "trunc.bin.part"
    with open(part, "r+b") as fh:
        fh.truncate(512 * 1024)  # below recorded progress
    http_server.reset_counters()

    result = resume_fresh(store, url, dest_dir)
    assert result.succeeded
    assert sha256(result.final_path.read_bytes()) == sha256(data)
    # Clamping forced re-fetch of bytes the DB had claimed but the
    # truncated file no longer held: more than the naive remainder.
    remaining = len(data) - paused.downloaded_bytes
    assert http_server.bytes_served["/trunc.bin"] > remaining


# -- DownloadManager ---------------------------------------------------------------


async def _wait_until(predicate, timeout: float = 15) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("condition not met within timeout")


def test_manager_fifo_max_parallel_one(
    http_server: HttpTestServer, store: DownloadStore, dest_dir: Path
):
    events: list[tuple[int, DownloadState]] = []
    manager = DownloadManager(
        store,
        max_parallel=1,
        on_state_change=lambda i, s: events.append((i, s)),
        downloader_kwargs=MANAGER_KWARGS,
    )
    datas = [make_bytes(768 * 1024, seed=70 + i) for i in range(3)]
    urls = [
        http_server.add_file(f"/fifo{i}.bin", data)
        for i, data in enumerate(datas)
    ]

    async def main() -> list[int]:
        await manager.start()
        ids = [
            manager.add(
                DownloadSpec(
                    url=url, dest_dir=dest_dir, connections=2,
                    rate_limit_bps=512 * 1024,
                )
            )
            for url in urls
        ]
        await asyncio.sleep(0.25)
        states = {d.id: d.state for d in manager.list()}
        assert states[ids[0]] is DownloadState.DOWNLOADING
        assert states[ids[1]] is DownloadState.QUEUED
        assert states[ids[2]] is DownloadState.QUEUED
        await manager.wait_idle(timeout=30)
        return ids

    ids = asyncio.run(main())
    assert all(
        d.state is DownloadState.COMPLETED for d in manager.list()
    )
    completion_order = [
        i for i, s in events if s is DownloadState.COMPLETED
    ]
    assert completion_order == ids  # strict FIFO
    for i, data in enumerate(datas):
        assert sha256((dest_dir / f"fifo{i}.bin").read_bytes()) == sha256(data)


def test_manager_pause_resume_cancel_remove(
    http_server: HttpTestServer, store: DownloadStore, dest_dir: Path
):
    data = make_bytes(MIB, seed=73)
    url = http_server.add_file("/mgr.bin", data)
    url_b = http_server.add_file("/mgr-b.bin", make_bytes(MIB, seed=74))
    manager = DownloadManager(
        store, max_parallel=2, downloader_kwargs=MANAGER_KWARGS
    )

    async def main() -> None:
        await manager.start()
        a = manager.add(
            DownloadSpec(
                url=url, dest_dir=dest_dir, connections=2,
                rate_limit_bps=512 * 1024,
            )
        )
        b = manager.add(
            DownloadSpec(url=url_b, dest_dir=dest_dir), autostart=False
        )
        await _wait_until(
            lambda: (manager.get(a).downloaded_bytes or 0) > 256 * 1024
        )
        await manager.pause(a)
        view = manager.get(a)
        assert view.state is DownloadState.PAUSED
        assert view.downloaded_bytes > 0
        assert store.get_download(a).state is DownloadState.PAUSED

        await manager.resume(a)
        await manager.wait_idle(timeout=30)
        assert manager.get(a).state is DownloadState.COMPLETED
        assert sha256((dest_dir / "mgr.bin").read_bytes()) == sha256(data)

        await manager.cancel(b)
        assert manager.get(b).state is DownloadState.CANCELLED
        assert not (dest_dir / "mgr-b.bin").exists()

        assert await manager.remove(b, delete_files=True)
        assert manager.get(b) is None
        assert store.get_download(b) is None

    asyncio.run(main())


def test_manager_restore_queue_and_interrupted(
    http_server: HttpTestServer, store: DownloadStore, dest_dir: Path
):
    small = make_bytes(128 * 1024, seed=75)
    data_a = make_bytes(MIB, seed=76)
    url_d = http_server.add_file("/done.bin", small)
    url_a = http_server.add_file(
        "/x.bin", data_a, download_filename="real-name.bin"
    )
    url_b = http_server.add_file("/b.bin", make_bytes(MIB, seed=77))
    url_e = http_server.add_file("/e.bin", make_bytes(MIB, seed=78))

    manager1 = DownloadManager(
        store, max_parallel=1, downloader_kwargs=MANAGER_KWARGS
    )

    async def phase1() -> tuple[int, int, int, int]:
        await manager1.start()
        d = manager1.add(DownloadSpec(url=url_d, dest_dir=dest_dir))
        await manager1.wait_idle(timeout=30)
        a = manager1.add(
            DownloadSpec(url=url_a, dest_dir=dest_dir), autostart=False
        )
        b = manager1.add(
            DownloadSpec(url=url_b, dest_dir=dest_dir), autostart=False
        )
        await manager1.pause(b)  # queued -> paused
        e = manager1.add(
            DownloadSpec(url=url_e, dest_dir=dest_dir), autostart=False
        )
        await manager1.shutdown()
        return d, a, b, e

    d, a, b, e = asyncio.run(phase1())
    # Simulate a crash: A was mid-download when the process died.
    store.update_download(a, state=DownloadState.DOWNLOADING)

    manager2 = DownloadManager(
        store, max_parallel=2, downloader_kwargs=MANAGER_KWARGS
    )
    restored = manager2.restore()
    assert [view.id for view in restored] == [d, a, b, e]  # FIFO order
    states = {view.id: view.state for view in restored}
    assert states[d] is DownloadState.COMPLETED
    assert states[a] is DownloadState.INTERRUPTED
    assert states[b] is DownloadState.PAUSED
    assert states[e] is DownloadState.QUEUED

    async def phase2() -> None:
        await manager2.start()
        body_gets = sum(http_server.body_get_counts.values())
        await asyncio.sleep(0.3)
        # Restore must not auto-start anything.
        assert sum(http_server.body_get_counts.values()) == body_gets
        assert manager2.get(a).state is DownloadState.INTERRUPTED

        await manager2.resume(a)
        await _wait_until(
            lambda: manager2.get(a).state is DownloadState.COMPLETED
        )
        await manager2.shutdown()

    asyncio.run(phase2())
    # Content-Disposition filename adopted for the queued record.
    assert sha256((dest_dir / "real-name.bin").read_bytes()) == sha256(data_a)


def test_manager_shutdown_pauses_active_then_restore_resumes(
    http_server: HttpTestServer, store: DownloadStore, dest_dir: Path
):
    data = make_bytes(MIB, seed=79)
    url = http_server.add_file("/shutdown.bin", data)
    manager = DownloadManager(
        store, max_parallel=1, downloader_kwargs=MANAGER_KWARGS
    )

    async def phase1() -> int:
        await manager.start()
        download_id = manager.add(
            DownloadSpec(
                url=url, dest_dir=dest_dir, connections=2,
                rate_limit_bps=512 * 1024,
            )
        )
        await _wait_until(
            lambda: (manager.get(download_id).downloaded_bytes or 0) > 0
        )
        await manager.shutdown()
        return download_id

    download_id = asyncio.run(phase1())
    record = store.get_download(download_id)
    assert record.state is DownloadState.PAUSED
    assert record.downloaded_bytes > 0

    manager2 = DownloadManager(
        store, max_parallel=1, downloader_kwargs=MANAGER_KWARGS
    )
    manager2.restore()
    assert manager2.get(download_id).state is DownloadState.PAUSED

    async def phase2() -> None:
        await manager2.start()
        await manager2.resume(download_id)
        await manager2.wait_idle(timeout=30)
        await manager2.shutdown()

    asyncio.run(phase2())
    assert manager2.get(download_id).state is DownloadState.COMPLETED
    assert sha256((dest_dir / "shutdown.bin").read_bytes()) == sha256(data)


def test_manager_start_in_thread(
    http_server: HttpTestServer, store: DownloadStore, dest_dir: Path
):
    data = make_bytes(256 * 1024, seed=80)
    url = http_server.add_file("/thread.bin", data)
    manager = DownloadManager(
        store, max_parallel=1, downloader_kwargs=MANAGER_KWARGS
    )
    manager.start_in_thread()
    try:
        download_id = manager.add(DownloadSpec(url=url, dest_dir=dest_dir))
        manager.submit(manager.wait_idle(timeout=30)).result(timeout=35)
        assert manager.get(download_id).state is DownloadState.COMPLETED
        manager.submit(manager.shutdown()).result(timeout=10)
    finally:
        manager.close()
    assert sha256((dest_dir / "thread.bin").read_bytes()) == sha256(data)


# -- CLI ---------------------------------------------------------------------------


def test_cli_list_recovers_interrupted_pause_cancel(
    http_server: HttpTestServer,
    store: DownloadStore,
    dest_dir: Path,
    capsys,
):
    url = http_server.add_file("/cli.bin", make_bytes(MIB, seed=81))
    record_id = store.create_download(
        url=url,
        filename="cli.bin",
        dest_dir=dest_dir,
        part_path=dest_dir / "cli.bin.part",
        final_path=dest_dir / "cli.bin",
        total_size=MIB,
        state=DownloadState.DOWNLOADING,  # left by a dead process
    )
    db = str(store.db_path)

    assert cli.main(["list", "--db", db]) == 0
    out = capsys.readouterr().out
    assert "interrupted" in out
    assert store.get_download(record_id).state is DownloadState.INTERRUPTED

    assert cli.main(["pause", str(record_id), "--db", db]) == 0
    assert store.get_download(record_id).state is DownloadState.PAUSED
    assert cli.main(["cancel", str(record_id), "--db", db]) == 0
    assert store.get_download(record_id).state is DownloadState.CANCELLED

    assert cli.main(["pause", "9999", "--db", db]) == 1
    assert cli.main(["resume", "9999", "--db", db]) == 1


def test_cli_resume_completes_paused_download(
    http_server: HttpTestServer,
    store: DownloadStore,
    dest_dir: Path,
    capsys,
):
    data = make_bytes(2 * MIB, seed=82)
    paused_download(http_server, store, dest_dir, "/resume.bin", data)
    record_id = store.list_downloads()[0].id
    db = str(store.db_path)

    assert cli.main(["resume", str(record_id), "--db", db]) == 0
    assert sha256((dest_dir / "resume.bin").read_bytes()) == sha256(data)
    assert store.get_download(record_id).state is DownloadState.COMPLETED

    # Already completed: resume is a no-op success, pause is an error.
    assert cli.main(["resume", str(record_id), "--db", db]) == 0
    assert cli.main(["pause", str(record_id), "--db", db]) == 1
    capsys.readouterr()
