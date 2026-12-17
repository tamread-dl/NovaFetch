#!/usr/bin/env python3
"""Smoke-test a PyInstaller bundle (dist/NovaFetch).

Checks, against the *bundled* executables only:
  1. novafetch-cli downloads a file from a local range server,
     SHA-256 matches, and `list` shows it completed.
  2. novafetch-host answers a native-messaging ping over stdio.
  3. NovaFetch GUI launches (offscreen Qt), writes its single-
     instance discovery file, and stays up until terminated.

Usage: python scripts/smoke_bundle.py [dist/NovaFetch]
Exit code 0 = all checks passed. Used locally and in CI.
"""

from __future__ import annotations

import hashlib
import json
import os
import struct
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PAYLOAD = (b"novafetch-bundle-smoke!" * 50000)[:1_000_003]
PAYLOAD_SHA256 = hashlib.sha256(PAYLOAD).hexdigest()


class RangeHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):  # silence
        pass

    def do_HEAD(self):
        self.send_response(200)
        self.send_header("Content-Length", str(len(PAYLOAD)))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("ETag", '"smoke1"')
        self.end_headers()

    def do_GET(self):
        range_header = self.headers.get("Range")
        if range_header and range_header.startswith("bytes="):
            start_s, _, end_s = range_header[6:].partition("-")
            start = int(start_s or 0)
            end = int(end_s) if end_s else len(PAYLOAD) - 1
            end = min(end, len(PAYLOAD) - 1)
            body = PAYLOAD[start : end + 1]
            self.send_response(206)
            self.send_header(
                "Content-Range",
                f"bytes {start}-{end}/{len(PAYLOAD)}",
            )
        else:
            body = PAYLOAD
            self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("ETag", '"smoke1"')
        self.end_headers()
        self.wfile.write(body)


def exe(bundle: Path, name: str) -> Path:
    candidate = bundle / (name + (".exe" if os.name == "nt" else ""))
    if not candidate.is_file():
        raise SystemExit(f"FAIL: missing {candidate}")
    return candidate


def check_cli(bundle: Path, url: str, work: Path, env: dict) -> None:
    out = work / "downloads"
    out.mkdir()
    started = time.perf_counter()
    result = subprocess.run(
        [
            str(exe(bundle, "novafetch-cli")),
            "download", url, "-o", str(out), "-c", "4",
        ],
        capture_output=True, text=True, timeout=120, env=env,
    )
    elapsed = time.perf_counter() - started
    if result.returncode != 0:
        raise SystemExit(
            f"FAIL: cli download rc={result.returncode}\n"
            f"{result.stdout}\n{result.stderr}"
        )
    downloaded = list(out.iterdir())
    assert len(downloaded) == 1, downloaded
    digest = hashlib.sha256(downloaded[0].read_bytes()).hexdigest()
    assert digest == PAYLOAD_SHA256, (digest, PAYLOAD_SHA256)
    listing = subprocess.run(
        [str(exe(bundle, "novafetch-cli")), "list"],
        capture_output=True, text=True, timeout=60, env=env,
    )
    assert listing.returncode == 0, listing.stderr
    assert "completed" in listing.stdout, listing.stdout
    print(
        f"OK cli download+list ({len(PAYLOAD)} bytes, "
        f"sha256 verified, {elapsed:.2f}s incl. startup)"
    )


def check_host(bundle: Path, env: dict) -> None:
    message = json.dumps({"type": "ping"}).encode()
    frame = struct.pack("<I", len(message)) + message
    started = time.perf_counter()
    proc = subprocess.run(
        [str(exe(bundle, "novafetch-host"))],
        input=frame, capture_output=True, timeout=60, env=env,
    )
    elapsed = time.perf_counter() - started
    assert proc.returncode == 0, proc.stderr
    (length,) = struct.unpack("<I", proc.stdout[:4])
    reply = json.loads(proc.stdout[4 : 4 + length])
    assert reply.get("ok") is True, reply
    print(f"OK native-host ping -> {reply} ({elapsed:.2f}s)")


def check_gui(bundle: Path, home: Path, env: dict) -> None:
    env = dict(env, QT_QPA_PLATFORM="offscreen")
    started = time.perf_counter()
    proc = subprocess.Popen(
        [str(exe(bundle, "NovaFetch"))],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, env=env,
    )
    discovery = home / "instance.json"
    try:
        deadline = started + 60
        while time.perf_counter() < deadline:
            if proc.poll() is not None:
                output = proc.stdout.read() if proc.stdout else ""
                raise SystemExit(
                    f"FAIL: GUI exited early rc={proc.returncode}\n"
                    f"{output}"
                )
            if discovery.is_file():
                break
            time.sleep(0.1)
        else:
            raise SystemExit("FAIL: GUI discovery file never appeared")
        startup = time.perf_counter() - started
        # Give the window a moment to finish constructing, then
        # confirm it is still alive (event loop running).
        time.sleep(1.0)
        assert proc.poll() is None, "GUI died after startup"
        print(
            f"OK GUI launched offscreen, discovery file written, "
            f"startup {startup:.2f}s"
        )
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)


def main(argv: list[str] | None = None) -> int:
    argv = argv if argv is not None else sys.argv[1:]
    bundle = Path(argv[0]) if argv else Path("dist/NovaFetch")
    if not bundle.is_dir():
        raise SystemExit(f"FAIL: bundle dir not found: {bundle}")

    server = ThreadingHTTPServer(("127.0.0.1", 0), RangeHandler)
    server.handle_error = lambda *args: None  # client resets are fine
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}/smoke.bin"
    try:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            home = work / "home"
            home.mkdir()
            env = dict(os.environ, NOVAFETCH_HOME=str(home))
            check_cli(bundle, url, work, env)
            check_host(bundle, env)
            check_gui(bundle, home, env)
    finally:
        server.shutdown()
    print("SMOKE OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
