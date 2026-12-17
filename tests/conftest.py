"""Local HTTP server fixture: range-capable, with flaky/no-range variants.

Binds 127.0.0.1 on an ephemeral port; no external network is touched.
"""

from __future__ import annotations

import random
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

import pytest

from novafetch.storage.db import DownloadStore


def make_bytes(size: int, seed: int = 1234) -> bytes:
    """Deterministic pseudo-random content of exactly ``size`` bytes.

    Generated in chunks: ``randbytes`` overflows on very large sizes
    (the 512 MiB soak file) because it builds one giant int.
    """
    rng = random.Random(seed)
    parts = []
    remaining = size
    while remaining > 0:
        take = min(remaining, 16 * 1024 * 1024)
        parts.append(rng.randbytes(take))
        remaining -= take
    return b"".join(parts)


@dataclass
class _FileEntry:
    data: bytes
    support_range: bool = True
    fail_first_gets: int = 0
    drip_delay: float = 0.0  # seconds to sleep between body chunks
    drip_chunk: int = 64 * 1024
    download_filename: str | None = None  # Content-Disposition filename
    etag: str | None = '"test-etag-1"'  # None: omit the header
    last_modified: str | None = None  # sent verbatim when set
    # Omit Content-Length and use chunked transfer encoding, so the
    # client cannot know the total size up front.
    omit_content_length: bool = False
    # Aggregate cap shared by all connections to this path (bytes/sec);
    # 0 = unlimited. Combined with drip_chunk this models a server/link
    # bottleneck that extra connections cannot beat. (Per-connection
    # throttling is drip_chunk / drip_delay.)
    global_rate_bps: float = 0.0
    # First N body GETs send stall_after_bytes then hang stall_seconds.
    stall_first_gets: int = 0
    stall_after_bytes: int = 0
    stall_seconds: float = 0.0
    # Stage 7 media tests serve playlists/manifests/segments.
    content_type: str = "application/octet-stream"


@dataclass
class HttpTestServer:
    """Controller for the fixture server; register files, then download."""

    files: dict[str, _FileEntry] = field(default_factory=dict)
    counts: Counter = field(default_factory=Counter)
    body_get_counts: Counter = field(default_factory=Counter)
    # Body bytes actually written per path (probe excluded): lets tests
    # prove a resume re-fetched only the tail, not the whole file.
    bytes_served: Counter = field(default_factory=Counter)
    current_connections: int = 0
    max_concurrent_connections: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _global_next_available: dict[str, float] = field(default_factory=dict)
    _httpd: ThreadingHTTPServer | None = None
    _thread: threading.Thread | None = None

    def add_file(
        self,
        path: str,
        data: bytes,
        *,
        support_range: bool = True,
        fail_first_gets: int = 0,
        drip_delay: float = 0.0,
        drip_chunk: int = 64 * 1024,
        download_filename: str | None = None,
        etag: str | None = '"test-etag-1"',
        last_modified: str | None = None,
        omit_content_length: bool = False,
        global_rate_bps: float = 0.0,
        stall_first_gets: int = 0,
        stall_after_bytes: int = 0,
        stall_seconds: float = 0.0,
        content_type: str = "application/octet-stream",
    ) -> str:
        self.files[path] = _FileEntry(
            data=data,
            support_range=support_range,
            fail_first_gets=fail_first_gets,
            drip_delay=drip_delay,
            drip_chunk=drip_chunk,
            download_filename=download_filename,
            etag=etag,
            last_modified=last_modified,
            omit_content_length=omit_content_length,
            global_rate_bps=global_rate_bps,
            stall_first_gets=stall_first_gets,
            stall_after_bytes=stall_after_bytes,
            stall_seconds=stall_seconds,
            content_type=content_type,
        )
        return self.url(path)

    def reset_counters(self) -> None:
        """Zero request/byte counters (e.g. between pause and resume)."""
        with self._lock:
            self.counts.clear()
            self.body_get_counts.clear()
            self.bytes_served.clear()
            self.max_concurrent_connections = 0

    def _reserve_global_slot(self, path: str, rate_bps: float, nbytes: int) -> None:
        """Block until this chunk's slot in the path's aggregate cap."""
        with self._lock:
            now = time.monotonic()
            start = max(now, self._global_next_available.get(path, 0.0))
            self._global_next_available[path] = start + nbytes / rate_bps
            wait = start - now
        if wait > 0:
            time.sleep(wait)

    def url(self, path: str) -> str:
        assert self._httpd is not None
        host, port = self._httpd.server_address[:2]
        return f"http://{host}:{port}{path}"

    def request_count(self, method: str, path: str) -> int:
        return self.counts[(method, path)]

    def start(self) -> None:
        controller = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: object) -> None:  # silence
                pass

            def do_HEAD(self) -> None:
                self._handle(head_only=True)

            def do_GET(self) -> None:
                self._handle(head_only=False)

            def _handle(self, head_only: bool) -> None:
                path = urlparse(self.path).path
                method = "HEAD" if head_only else "GET"
                with controller._lock:
                    controller.counts[(method, path)] += 1
                    count = controller.counts[(method, path)]
                entry = controller.files.get(path)
                if entry is None:
                    self._respond(404, b"not found", head_only)
                    return
                if (
                    not head_only
                    and entry.fail_first_gets
                    and count <= entry.fail_first_gets
                ):
                    self._respond(500, b"flaky failure", head_only)
                    return

                data = entry.data
                start, end = 0, len(data)  # end exclusive
                status = 200
                range_header = self.headers.get("Range")
                if entry.support_range and range_header:
                    parsed = self._parse_range(range_header, len(data))
                    if parsed is None:
                        self.send_response(416)
                        self.send_header(
                            "Content-Range", f"bytes */{len(data)}"
                        )
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    start, end = parsed
                    status = 206

                # memoryview: serving a 512 MiB soak file must not copy it
                # per connection (the test asserts bounded client memory
                # in this same process).
                body = memoryview(data)[start:end]
                chunked = entry.omit_content_length and not head_only
                self.send_response(status)
                if entry.omit_content_length:
                    if not head_only:
                        self.send_header("Transfer-Encoding", "chunked")
                else:
                    self.send_header("Content-Length", str(len(body)))
                self.send_header("Content-Type", entry.content_type)
                if entry.etag is not None:
                    self.send_header("ETag", entry.etag)
                if entry.last_modified is not None:
                    self.send_header("Last-Modified", entry.last_modified)
                if entry.support_range:
                    self.send_header("Accept-Ranges", "bytes")
                if status == 206:
                    self.send_header(
                        "Content-Range",
                        f"bytes {start}-{end - 1}/{len(data)}",
                    )
                if entry.download_filename:
                    self.send_header(
                        "Content-Disposition",
                        f'attachment; filename="{entry.download_filename}"',
                    )
                self.end_headers()
                if head_only:
                    return

                # The 1-byte ranged probe is not a download connection.
                is_probe = (range_header or "").strip() == "bytes=0-0"
                body_get_number = 0
                if not is_probe:
                    with controller._lock:
                        controller.body_get_counts[path] += 1
                        body_get_number = controller.body_get_counts[path]
                        controller.current_connections += 1
                        controller.max_concurrent_connections = max(
                            controller.max_concurrent_connections,
                            controller.current_connections,
                        )
                def write_chunk(chunk) -> None:
                    if not chunk:
                        return
                    if chunked:
                        self.wfile.write(f"{len(chunk):x}\r\n".encode())
                        self.wfile.write(chunk)
                        self.wfile.write(b"\r\n")
                    else:
                        self.wfile.write(chunk)
                    if not is_probe:
                        with controller._lock:
                            controller.bytes_served[path] += len(chunk)

                try:
                    if (
                        entry.stall_first_gets
                        and body_get_number <= entry.stall_first_gets
                    ):
                        # Send a prefix, then hang: client must time out
                        # and retry; later GETs serve normally.
                        prefix = body[: entry.stall_after_bytes]
                        if prefix:
                            write_chunk(prefix)
                            self.wfile.flush()
                        time.sleep(entry.stall_seconds)
                        return
                    offset = 0
                    while offset < len(body):
                        chunk = body[offset : offset + entry.drip_chunk]
                        if entry.global_rate_bps:
                            controller._reserve_global_slot(
                                path, entry.global_rate_bps, len(chunk)
                            )
                        write_chunk(chunk)
                        offset += len(chunk)
                        if entry.drip_delay and offset < len(body):
                            time.sleep(entry.drip_delay)
                    if chunked:
                        self.wfile.write(b"0\r\n\r\n")
                except (BrokenPipeError, ConnectionResetError):
                    pass  # client went away (probe / pause / cancel)
                finally:
                    if not is_probe:
                        with controller._lock:
                            controller.current_connections -= 1

            @staticmethod
            def _parse_range(
                header: str, total: int
            ) -> tuple[int, int] | None:
                try:
                    spec = header.strip().removeprefix("bytes=")
                    start_s, _, end_s = spec.partition("-")
                    if start_s == "":  # suffix range
                        length = int(end_s)
                        return (max(0, total - length), total)
                    start = int(start_s)
                    end = int(end_s) + 1 if end_s else total
                except ValueError:
                    return None
                if start >= total and total > 0:
                    return None
                return (start, min(end, total))

            def _respond(self, status: int, body: bytes, head_only: bool) -> None:
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if not head_only:
                    try:
                        self.wfile.write(body)
                    except (BrokenPipeError, ConnectionResetError):
                        pass

        class Server(ThreadingHTTPServer):
            daemon_threads = True

            def handle_error(self, request, client_address) -> None:
                # Clients routinely reset keep-alive connections on close
                # (probe aborts, pause/cancel); that is not a test failure.
                pass

        self._httpd = Server(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(
            target=lambda: self._httpd.serve_forever(poll_interval=0.05),
            daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None


@pytest.fixture()
def http_server():
    server = HttpTestServer()
    server.start()
    yield server
    server.stop()


@pytest.fixture()
def store(tmp_path: Path):
    download_store = DownloadStore(tmp_path / "state.db")
    yield download_store
    download_store.close()


@pytest.fixture()
def dest_dir(tmp_path: Path) -> Path:
    path = tmp_path / "downloads"
    path.mkdir()
    return path
