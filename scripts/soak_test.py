#!/usr/bin/env python3
"""Stage 8 soak / stress / startup measurements (not part of pytest).

    .venv/bin/python scripts/soak_test.py [--size-mib 1024]

1. Large-file soak: 1 GiB over 16 connections from a local range
   server (pattern-generated, neither side holds the file in RAM),
   SHA-256 verified, tracemalloc peak reported.
2. Many-downloads stress: 50 queued small downloads through
   DownloadManager at max_parallel=5; open-fd and thread counts
   before/after must return to baseline (no leaks).
3. Startup: CLI import time + proof Qt is not imported on the CLI
   path; main-window construction time (offscreen subprocess).
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import os
import random
import subprocess
import sys
import tempfile
import threading
import time
import tracemalloc
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

MIB = 1024 * 1024
BLOCK = random.Random(20261217).randbytes(MIB)


def pattern_slice(start: int, end: int) -> bytes:
    """Bytes [start, end] of the virtual repeated-pattern file."""
    out = bytearray()
    pos = start
    while pos <= end:
        offset = pos % MIB
        take = min(MIB - offset, end - pos + 1)
        out += BLOCK[offset : offset + take]
        pos += take
    return bytes(out)


def pattern_sha256(size: int) -> str:
    digest = hashlib.sha256()
    remaining = size
    while remaining > 0:
        take = min(MIB, remaining)
        digest.update(BLOCK[:take])
        remaining -= take
    return digest.hexdigest()


class PatternServer:
    """Range server over a virtual pattern file of ``size`` bytes."""

    def __init__(self, size: int) -> None:
        self.size = size
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_HEAD(self):
                self._handle(head_only=True)

            def do_GET(self):
                self._handle(head_only=False)

            def _handle(self, head_only: bool):
                range_header = self.headers.get("Range")
                if range_header and range_header.startswith("bytes="):
                    start_s, _, end_s = range_header[6:].partition("-")
                    start = int(start_s or 0)
                    end = int(end_s) if end_s else outer.size - 1
                    end = min(end, outer.size - 1)
                    self.send_response(206)
                    self.send_header(
                        "Content-Range",
                        f"bytes {start}-{end}/{outer.size}",
                    )
                else:
                    start, end = 0, outer.size - 1
                    self.send_response(200)
                self.send_header("Content-Length", str(end - start + 1))
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("ETag", '"soak1"')
                self.end_headers()
                if head_only:
                    return
                pos = start
                while pos <= end:
                    chunk_end = min(pos + MIB - 1, end)
                    self.wfile.write(pattern_slice(pos, chunk_end))
                    pos = chunk_end + 1

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.handle_error = lambda *args: None
        self._thread = threading.Thread(
            target=self._server.serve_forever, daemon=True
        )

    @property
    def url(self) -> str:
        port = self._server.server_address[1]
        return f"http://127.0.0.1:{port}/soak.bin"

    def __enter__(self) -> "PatternServer":
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self._server.shutdown()
        self._server.server_close()


def open_fds() -> int | None:
    fd_dir = Path("/proc/self/fd")
    if not fd_dir.is_dir():
        return None
    return len(list(fd_dir.iterdir()))


async def soak(size: int, work: Path) -> None:
    from novafetch.engine.downloader import Downloader
    from novafetch.engine.models import DownloadSpec
    from novafetch.storage.db import DownloadStore

    with PatternServer(size) as server:
        store = DownloadStore(work / "soak.db")
        spec = DownloadSpec(
            url=server.url,
            dest_dir=work,
            filename="soak.bin",
            connections=16,
        )
        tracemalloc.start()
        started = time.perf_counter()
        result = await Downloader(store=store).run(spec)
        elapsed = time.perf_counter() - started
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
    assert result.state.value == "completed", result
    digest = hashlib.sha256()
    with open(work / "soak.bin", "rb") as handle:
        for chunk in iter(lambda: handle.read(MIB), b""):
            digest.update(chunk)
    assert digest.hexdigest() == pattern_sha256(size), "hash mismatch"
    print(
        f"soak: {size / MIB:.0f} MiB, 16 connections, {elapsed:.2f}s "
        f"({size / MIB / elapsed:.1f} MiB/s), tracemalloc peak "
        f"{peak / MIB:.1f} MiB, sha256 OK"
    )
    (work / "soak.bin").unlink()


async def stress(count: int, work: Path) -> None:
    from novafetch.engine.models import DownloadSpec
    from novafetch.services.manager import DownloadManager
    from novafetch.storage.db import DownloadStore

    size = 256 * 1024
    with PatternServer(size) as server:
        store = DownloadStore(work / "stress.db")
        manager = DownloadManager(store, max_parallel=5)
        fds_before = open_fds()
        threads_before = threading.active_count()
        started = time.perf_counter()
        ids = []
        for index in range(count):
            ids.append(
                manager.add(
                    DownloadSpec(
                        url=server.url,
                        dest_dir=work,
                        filename=f"stress-{index:02d}.bin",
                        connections=2,
                    ),
                    autostart=True,
                )
            )
        deadline = started + 300
        while time.perf_counter() < deadline:
            entries = manager.list()
            if all(
                e.state.value in ("completed", "failed")
                for e in entries
            ):
                break
            await asyncio.sleep(0.2)
        elapsed = time.perf_counter() - started
        await manager.shutdown()
        # Let loop threads/finalisers settle before counting.
        await asyncio.sleep(0.5)
        fds_after = open_fds()
        threads_after = threading.active_count()
    entries = manager.list()
    completed = sum(
        1 for e in entries if e.state.value == "completed"
    )
    print(
        f"stress: {completed}/{count} completed in {elapsed:.2f}s, "
        f"fds {fds_before} -> {fds_after}, "
        f"threads {threads_before} -> {threads_after}"
    )
    assert completed == count, [e.state for e in entries]
    if fds_before is not None and fds_after is not None:
        assert fds_after <= fds_before + 2, (fds_before, fds_after)
    assert threads_after <= threads_before + 2, (
        threads_before,
        threads_after,
    )


def startup() -> None:
    code = (
        "import sys, time; t=time.perf_counter();"
        "import novafetch.cli;"
        "print(f'{time.perf_counter()-t:.3f}');"
        "print('PySide6' in sys.modules)"
    )
    out = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True, text=True, cwd=ROOT, timeout=60,
    )
    seconds, qt_loaded = out.stdout.split()
    print(
        f"startup: CLI import {seconds}s, "
        f"Qt imported on CLI path: {qt_loaded}"
    )
    assert qt_loaded == "False", "CLI path must not import Qt"

    window_code = (
        "import os, time;"
        "os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen');"
        "t=time.perf_counter();"
        "from PySide6.QtWidgets import QApplication;"
        "import sys; app=QApplication(sys.argv);"
        "from novafetch.ui.main_window import MainWindow;"
        "w=MainWindow(); w.show(); app.processEvents();"
        "print(f'{time.perf_counter()-t:.3f}')"
    )
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen")
    with tempfile.TemporaryDirectory() as tmp:
        env["NOVAFETCH_HOME"] = tmp
        out = subprocess.run(
            [sys.executable, "-c", window_code],
            capture_output=True, text=True, cwd=ROOT, timeout=120,
            env=env,
        )
    if out.returncode != 0:
        print(f"startup: window construct FAILED\n{out.stderr}")
        raise SystemExit(1)
    print(
        f"startup: Qt import + window construct + show "
        f"{out.stdout.strip()}s (offscreen)"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--size-mib", type=int, default=1024)
    parser.add_argument("--stress-count", type=int, default=50)
    args = parser.parse_args(argv)
    # Work on the project disk: /tmp is often a small tmpfs that a
    # 1 GiB soak file overflows (same reason pytest uses basetemp).
    soak_root = ROOT / ".pytest-tmp" / "soak"
    soak_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=soak_root) as tmp:
        work = Path(tmp)
        asyncio.run(soak(args.size_mib * MIB, work))
        asyncio.run(stress(args.stress_count, work))
    startup()
    print("SOAK OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
