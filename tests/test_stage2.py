"""Stage 2 integration: per-host caps, auto-tuning, stall recovery, soak.

Timing assertions use generous tolerances: these tests prove behaviour
(scale up / scale down / cap respected / stall recovered), not exact rates.
"""

from __future__ import annotations

import asyncio
import hashlib
import time
import tracemalloc
from pathlib import Path

from novafetch.engine.downloader import Downloader
from novafetch.engine.hostlimit import HostConnectionLimiter
from novafetch.engine.models import DownloadSpec, ProgressSnapshot
from novafetch.engine.retry import RetryPolicy
from novafetch.storage.db import DownloadStore

from conftest import HttpTestServer, make_bytes

MIB = 1024 * 1024
FAST_RETRY = RetryPolicy(base_delay=0.05, max_delay=0.2, jitter=0)


def make_downloader(store: DownloadStore, **kwargs) -> Downloader:
    kwargs.setdefault("retry_policy", FAST_RETRY)
    kwargs.setdefault("progress_interval", 0.05)
    kwargs.setdefault("persist_interval", 0.5)
    return Downloader(store, **kwargs)


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        while chunk := fh.read(4 * MIB):
            digest.update(chunk)
    return digest.hexdigest()


def test_per_host_cap_shared_across_downloads(
    http_server: HttpTestServer, store: DownloadStore, dest_dir: Path
):
    """Two downloads from one host, cap 4: server never sees >4 at once."""
    # Per-connection drip keeps connections busy long enough to overlap.
    data_a = make_bytes(8 * MIB, seed=21)
    data_b = make_bytes(8 * MIB, seed=22)
    url_a = http_server.add_file(
        "/a.bin", data_a, drip_delay=0.02, drip_chunk=64 * 1024
    )
    url_b = http_server.add_file(
        "/b.bin", data_b, drip_delay=0.02, drip_chunk=64 * 1024
    )
    shared_limiter = HostConnectionLimiter()
    # auto_tune off and tail-stealing disabled so every request body is
    # fully consumed: a stolen tail abandons its range body early and the
    # server handler keeps drip-writing into the closed socket for a
    # while, which would inflate the server-side count beyond the
    # client's slot count through no fault of the limiter.
    spec_a = DownloadSpec(
        url=url_a, dest_dir=dest_dir, connections=8,
        max_connections_per_host=4, auto_tune=False,
    )
    spec_b = DownloadSpec(
        url=url_b, dest_dir=dest_dir, connections=8,
        max_connections_per_host=4, auto_tune=False,
    )

    async def run_both():
        return await asyncio.gather(
            make_downloader(
                store, host_limiter=shared_limiter,
                min_split_remaining=64 * MIB,
            ).run(spec_a),
            make_downloader(
                store, host_limiter=shared_limiter,
                min_split_remaining=64 * MIB,
            ).run(spec_b),
        )

    result_a, result_b = asyncio.run(run_both())
    assert result_a.succeeded and result_b.succeeded
    assert sha256(result_a.final_path.read_bytes()) == sha256(data_a)
    assert sha256(result_b.final_path.read_bytes()) == sha256(data_b)
    # The cap held server-side, and was actually saturated (not vacuous).
    assert http_server.max_concurrent_connections <= 4
    assert http_server.max_concurrent_connections >= 3


def test_auto_tune_scales_up_under_per_connection_throttle(
    http_server: HttpTestServer, store: DownloadStore, dest_dir: Path
):
    """Server throttles each connection: tuner must add connections."""
    data = make_bytes(24 * MIB, seed=23)
    # 64 KiB every 50 ms = 1.25 MiB/s per connection.
    url = http_server.add_file(
        "/throttled.bin", data, drip_delay=0.05, drip_chunk=64 * 1024
    )
    spec = DownloadSpec(url=url, dest_dir=dest_dir, connections=8)
    snapshots: list[ProgressSnapshot] = []
    downloader = make_downloader(store, tune_interval=0.5)

    started = time.monotonic()
    result = asyncio.run(downloader.run(spec, on_progress=snapshots.append))
    elapsed = time.monotonic() - started

    assert result.succeeded
    assert sha256(result.final_path.read_bytes()) == sha256(data)
    # Started at 4 connections; scaling to ~8 must be observable.
    max_active = max(s.active_connections for s in snapshots)
    assert max_active >= 7
    # Fixed 4 connections would take ~4.8 s, one connection ~19 s.
    assert elapsed < 4.0


def test_auto_tune_scales_down_under_global_cap(
    http_server: HttpTestServer, store: DownloadStore, dest_dir: Path, caplog
):
    """Aggregate cap: extra connections gain nothing, tuner settles back."""
    data = make_bytes(12 * MIB, seed=24)
    url = http_server.add_file(
        "/capped.bin", data, global_rate_bps=2 * MIB, drip_chunk=64 * 1024
    )
    spec = DownloadSpec(url=url, dest_dir=dest_dir, connections=8)
    snapshots: list[ProgressSnapshot] = []
    downloader = make_downloader(store, tune_interval=1.0)

    started = time.monotonic()
    with caplog.at_level("INFO", logger="novafetch.engine.downloader"):
        result = asyncio.run(downloader.run(spec, on_progress=snapshots.append))
    elapsed = time.monotonic() - started

    assert result.succeeded
    assert sha256(result.final_path.read_bytes()) == sha256(data)
    # The aggregate cap really bound the download (~6 s at 2 MiB/s).
    assert elapsed >= 5.0
    # The tuner probed above the 4-connection start...
    assert max(s.active_connections for s in snapshots) >= 5
    # ...then decided the probe gained nothing and scaled back, without
    # climbing again afterwards.
    decisions = [
        record.getMessage()
        for record in caplog.records
        if "Auto-tune" in record.getMessage()
    ]
    assert any("connection limit 6 -> 4" in d for d in decisions)
    last_scale_down = max(
        i for i, d in enumerate(decisions) if "connection limit 6 -> 4" in d
    )
    assert not any("-> 6" in d or "-> 8" in d for d in decisions[last_scale_down:])
    # Limit reduction is not preemptive (in-flight segments finish), so
    # active connections drain gradually; by the final quarter the
    # download runs at the settled limit instead of the maximum of 8.
    late = [s for s in snapshots if s.downloaded_bytes > len(data) * 3 // 4]
    assert late
    assert max(s.active_connections for s in late) <= 4


def test_stall_timeout_recovers_via_retry(
    http_server: HttpTestServer, store: DownloadStore, dest_dir: Path
):
    """First connection hangs mid-body; stall timeout + retry completes."""
    data = make_bytes(4 * MIB, seed=25)
    url = http_server.add_file(
        "/stall.bin",
        data,
        stall_first_gets=1,
        stall_after_bytes=128 * 1024,
        stall_seconds=6.0,
    )
    spec = DownloadSpec(
        url=url, dest_dir=dest_dir, connections=2,
        stall_timeout=1.0, max_retries=3,
    )
    started = time.monotonic()
    result = asyncio.run(make_downloader(store).run(spec))
    elapsed = time.monotonic() - started

    assert result.succeeded
    assert sha256(result.final_path.read_bytes()) == sha256(data)
    # Waited for the stall timeout (~1 s) but not the server's 6 s hang.
    assert 0.9 <= elapsed < 5.0
    # Two initial segment GETs plus at least one retry.
    assert http_server.body_get_counts["/stall.bin"] >= 3


def test_large_file_soak_bounded_memory(
    http_server: HttpTestServer, store: DownloadStore, dest_dir: Path
):
    """512 MiB over 16 connections; peak Python memory stays bounded."""
    size = 512 * MIB
    data = make_bytes(size, seed=99)
    expected = sha256(data)
    url = http_server.add_file("/soak.bin", data)
    spec = DownloadSpec(url=url, dest_dir=dest_dir, connections=16)
    downloader = make_downloader(store, tune_interval=0.25)

    tracemalloc.start()
    started = time.monotonic()
    try:
        result = asyncio.run(downloader.run(spec))
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    elapsed = time.monotonic() - started

    assert result.succeeded
    assert result.total_bytes == size
    assert sha256_file(result.final_path) == expected
    print(
        f"\nsoak: {size / MIB:.0f} MiB in {elapsed:.2f}s "
        f"({size / elapsed / MIB:.0f} MiB/s), "
        f"tracemalloc peak {peak / MIB:.1f} MiB"
    )
    # No whole-file buffering: peak is a small fraction of the file size.
    assert peak < 64 * MIB
    result.final_path.unlink()  # don't leave 512 MiB in the basetemp dir
