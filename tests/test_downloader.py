"""Engine integration tests against the local HTTP server fixture."""

from __future__ import annotations

import asyncio
import hashlib
import time
from pathlib import Path

import pytest

from novafetch.engine.downloader import Downloader
from novafetch.engine.models import (
    DownloadSpec,
    DownloadState,
    InvalidURLError,
)
from novafetch.engine.probe import probe
from novafetch.engine.retry import RetryPolicy
from novafetch.storage.db import DownloadStore

from conftest import HttpTestServer, make_bytes

MIB = 1024 * 1024
FAST_RETRY = RetryPolicy(base_delay=0.05, max_delay=0.2, jitter=0)


def make_downloader(store: DownloadStore, **kwargs) -> Downloader:
    kwargs.setdefault("min_segment_size", 64 * 1024)
    kwargs.setdefault("min_split_remaining", 128 * 1024)
    kwargs.setdefault("retry_policy", FAST_RETRY)
    kwargs.setdefault("progress_interval", 0.05)
    kwargs.setdefault("persist_interval", 0.2)
    return Downloader(store, **kwargs)


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def test_single_connection_integrity(
    http_server: HttpTestServer, store: DownloadStore, dest_dir: Path
):
    data = make_bytes(MIB, seed=1)
    url = http_server.add_file("/file.bin", data)
    spec = DownloadSpec(url=url, dest_dir=dest_dir, connections=1)
    result = asyncio.run(make_downloader(store).run(spec))
    assert result.succeeded
    assert result.final_path == dest_dir / "file.bin"
    assert sha256(result.final_path.read_bytes()) == sha256(data)
    assert not (dest_dir / "file.bin.part").exists()


def test_multi_connection_integrity(
    http_server: HttpTestServer, store: DownloadStore, dest_dir: Path
):
    data = make_bytes(4 * MIB, seed=2)
    url = http_server.add_file("/big.bin", data)
    spec = DownloadSpec(url=url, dest_dir=dest_dir, connections=8)
    result = asyncio.run(make_downloader(store).run(spec))
    assert result.succeeded
    assert sha256(result.final_path.read_bytes()) == sha256(data)
    # The file really was fetched in parallel ranges, not one stream.
    assert http_server.request_count("GET", "/big.bin") >= 4


def test_pause_then_resume_with_fresh_instance(
    http_server: HttpTestServer, store: DownloadStore, dest_dir: Path
):
    data = make_bytes(2 * MIB, seed=3)
    url = http_server.add_file("/slow.bin", data)
    spec = DownloadSpec(
        url=url,
        dest_dir=dest_dir,
        connections=4,
        rate_limit_bps=256 * 1024,  # slow enough to pause mid-flight
    )
    downloader = make_downloader(store)

    def pause_early(snapshot) -> None:
        if snapshot.downloaded_bytes >= 128 * 1024:
            downloader.pause()

    result = asyncio.run(downloader.run(spec, on_progress=pause_early))
    assert result.state is DownloadState.PAUSED
    assert 0 < result.downloaded_bytes < len(data)
    assert (dest_dir / "slow.bin.part").exists()
    assert not (dest_dir / "slow.bin").exists()
    assert store.list_downloads()[0].state is DownloadState.PAUSED

    # A brand-new Downloader instance resumes from .part + SQLite state.
    resume_spec = DownloadSpec(url=url, dest_dir=dest_dir, connections=4)
    result = asyncio.run(make_downloader(store).run(resume_spec))
    assert result.succeeded
    assert sha256(result.final_path.read_bytes()) == sha256(data)
    assert not (dest_dir / "slow.bin.part").exists()
    assert store.list_downloads()[0].state is DownloadState.COMPLETED


def test_no_range_fallback_integrity(
    http_server: HttpTestServer, store: DownloadStore, dest_dir: Path
):
    data = make_bytes(MIB, seed=4)
    url = http_server.add_file("/stream.bin", data, support_range=False)
    spec = DownloadSpec(url=url, dest_dir=dest_dir, connections=8)
    result = asyncio.run(make_downloader(store).run(spec))
    assert result.succeeded
    assert sha256(result.final_path.read_bytes()) == sha256(data)


def test_retry_after_500_succeeds(
    http_server: HttpTestServer, store: DownloadStore, dest_dir: Path
):
    data = make_bytes(512 * 1024, seed=5)
    url = http_server.add_file("/flaky.bin", data, fail_first_gets=2)
    spec = DownloadSpec(url=url, dest_dir=dest_dir, connections=1, max_retries=5)
    result = asyncio.run(make_downloader(store).run(spec))
    assert result.succeeded
    assert sha256(result.final_path.read_bytes()) == sha256(data)
    assert http_server.request_count("GET", "/flaky.bin") >= 3


def test_rate_limit_roughly_honoured(
    http_server: HttpTestServer, store: DownloadStore, dest_dir: Path
):
    data = make_bytes(MIB, seed=6)
    url = http_server.add_file("/limited.bin", data)
    spec = DownloadSpec(
        url=url, dest_dir=dest_dir, connections=1, rate_limit_bps=256 * 1024
    )
    started = time.monotonic()
    result = asyncio.run(make_downloader(store).run(spec))
    elapsed = time.monotonic() - started
    assert result.succeeded
    assert sha256(result.final_path.read_bytes()) == sha256(data)
    # 1 MiB at 256 KiB/s with a 1-second burst allowance takes ~3 s.
    # Generous bounds: must be clearly throttled, must not hang.
    assert elapsed >= 2.0
    assert elapsed <= 9.0


def test_cancel_leaves_part_and_state_no_final_file(
    http_server: HttpTestServer, store: DownloadStore, dest_dir: Path
):
    data = make_bytes(2 * MIB, seed=7)
    url = http_server.add_file("/cancel.bin", data)
    spec = DownloadSpec(
        url=url,
        dest_dir=dest_dir,
        connections=4,
        rate_limit_bps=256 * 1024,
    )
    downloader = make_downloader(store)

    def cancel_early(snapshot) -> None:
        if snapshot.downloaded_bytes >= 128 * 1024:
            downloader.cancel()

    result = asyncio.run(downloader.run(spec, on_progress=cancel_early))
    assert result.state is DownloadState.CANCELLED
    assert (dest_dir / "cancel.bin.part").exists()
    assert not (dest_dir / "cancel.bin").exists()
    record = store.list_downloads()[0]
    assert record.state is DownloadState.CANCELLED
    assert store.load_segments(record.id)  # segment state persisted


def test_filename_collision_auto_rename(
    http_server: HttpTestServer, store: DownloadStore, dest_dir: Path
):
    (dest_dir / "file.bin").write_bytes(b"pre-existing")
    data = make_bytes(256 * 1024, seed=8)
    url = http_server.add_file("/file.bin", data)
    spec = DownloadSpec(url=url, dest_dir=dest_dir, connections=2)
    result = asyncio.run(make_downloader(store).run(spec))
    assert result.succeeded
    assert result.final_path == dest_dir / "file (1).bin"
    assert (dest_dir / "file.bin").read_bytes() == b"pre-existing"
    assert sha256(result.final_path.read_bytes()) == sha256(data)


def test_404_reports_failed(
    http_server: HttpTestServer, store: DownloadStore, dest_dir: Path
):
    spec = DownloadSpec(
        url=http_server.url("/missing.bin"), dest_dir=dest_dir, connections=2
    )
    result = asyncio.run(make_downloader(store).run(spec))
    assert result.state is DownloadState.FAILED
    assert result.error and "404" in result.error
    assert store.list_downloads()[0].state is DownloadState.FAILED


def test_sha256_verification(
    http_server: HttpTestServer, store: DownloadStore, dest_dir: Path
):
    data = make_bytes(256 * 1024, seed=9)
    url = http_server.add_file("/checked.bin", data)
    good = DownloadSpec(
        url=url, dest_dir=dest_dir, connections=2,
        expected_sha256=sha256(data),
    )
    assert asyncio.run(make_downloader(store).run(good)).succeeded

    url2 = http_server.add_file("/checked2.bin", data)
    bad = DownloadSpec(
        url=url2, dest_dir=dest_dir, connections=2,
        expected_sha256="0" * 64,
    )
    result = asyncio.run(make_downloader(store).run(bad))
    assert result.state is DownloadState.FAILED
    assert result.error and "SHA-256" in result.error
    assert not (dest_dir / "checked2.bin").exists()
    assert (dest_dir / "checked2.bin.part").exists()


def test_ftp_and_bad_scheme_rejected(store: DownloadStore, dest_dir: Path):
    downloader = make_downloader(store)
    with pytest.raises(NotImplementedError, match="FTP"):
        asyncio.run(
            downloader.run(
                DownloadSpec(url="ftp://example.com/file.zip", dest_dir=dest_dir)
            )
        )
    with pytest.raises(InvalidURLError):
        asyncio.run(
            downloader.run(
                DownloadSpec(url="file:///etc/passwd", dest_dir=dest_dir)
            )
        )


def test_probe_detects_capabilities(http_server: HttpTestServer):
    data = make_bytes(123_456, seed=10)
    ranged = http_server.add_file(
        "/probe.bin", data, download_filename="renamed.bin"
    )
    result = asyncio.run(probe(ranged))
    assert result.total_size == len(data)
    assert result.supports_ranges is True
    assert result.filename == "renamed.bin"
    assert result.etag == '"test-etag-1"'

    plain = http_server.add_file("/plain.bin", data, support_range=False)
    result = asyncio.run(probe(plain))
    assert result.total_size == len(data)
    assert result.supports_ranges is False
    assert result.filename == "plain.bin"
