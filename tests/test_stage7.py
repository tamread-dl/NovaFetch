"""Stage 7 part 2 tests: clipboard, batch, import/export, proxy/auth,
speed graph, error log, SHA-256 verify, updater, offscreen UI.

All network traffic is to local stub servers (proxy/auth/feed) or
the conftest range server; no external network, no real keyring
(fake backend injected), no real clipboard desktop (offscreen Qt).
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import http.client
import json
import os
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

from novafetch import __version__
from novafetch.engine.downloader import Downloader
from novafetch.engine.models import DownloadSpec, DownloadState, Priority
from novafetch.engine.retry import RetryPolicy
from novafetch.services.batch import (
    MAX_BATCH_URLS,
    expand_pattern,
    parse_batch_text,
)
from novafetch.services.clipboard import (
    ClipboardMonitorLogic,
    extract_urls,
)
from novafetch.services.credentials import (
    PROXY_PASSWORD_ACCOUNT,
    CredentialStore,
)
from novafetch.services.manager import DownloadManager
from novafetch.services.proxy import (
    ProxyConfig,
    httpx_auth,
    proxy_error,
    socks_available,
)
from novafetch.services.speed_history import SpeedHistory
from novafetch.services.transfer import (
    export_json,
    export_txt,
    import_entries,
    parse_import_text,
)
from novafetch.services.updater import (
    UpdateError,
    check_for_update,
    is_newer,
    parse_version,
)
from novafetch.services.verify import compute_sha256, verify_download
from novafetch.storage.db import MAX_LOG_ENTRIES_PER_DOWNLOAD
from novafetch.storage.settings import AppSettings, SettingsStore

from conftest import make_bytes

FAST_RETRY = RetryPolicy(base_delay=0.02, max_delay=0.1, jitter=0)
SECRET = "s3cr3t-proxy-password-xyz"


def make_downloader(store, **kwargs) -> Downloader:
    kwargs.setdefault("min_segment_size", 64 * 1024)
    kwargs.setdefault("min_split_remaining", 128 * 1024)
    kwargs.setdefault("retry_policy", FAST_RETRY)
    return Downloader(store, **kwargs)


# -- clipboard (pure logic) ---------------------------------------------------


def test_extract_urls_cases():
    assert extract_urls(None) == []
    assert extract_urls("no links here") == []
    assert extract_urls("get https://example.com/file.zip now") == [
        "https://example.com/file.zip"
    ]
    # Trailing prose punctuation trimmed; query kept.
    assert extract_urls("(see https://example.com/a.zip?x=1).") == [
        "https://example.com/a.zip?x=1"
    ]
    # Balanced parens kept (Wikipedia style).
    assert extract_urls(
        "https://en.wikipedia.org/wiki/File_(format)"
    ) == ["https://en.wikipedia.org/wiki/File_(format)"]
    # Multiple + duplicates collapse, order preserved.
    assert extract_urls(
        "http://a.example.com/1.bin and https://b.example.com/2.bin "
        "again http://a.example.com/1.bin"
    ) == ["http://a.example.com/1.bin", "https://b.example.com/2.bin"]
    # Non-http schemes ignored.
    assert extract_urls("ftp://example.com/x mailto:a@b.com") == []


def test_clipboard_dedupe_lru_and_expiry():
    now = [1000.0]
    logic = ClipboardMonitorLogic(
        window_seconds=60, capacity=3, clock=lambda: now[0]
    )
    url = "https://example.com/file.zip"
    assert logic.urls_to_prompt(url) == [url]
    assert logic.urls_to_prompt(url) == []  # dedupe within window
    now[0] += 61
    assert logic.urls_to_prompt(url) == [url]  # window expired
    # Capacity bound: oldest evicted.
    for i in range(5):
        logic.urls_to_prompt(f"https://example.com/{i}.bin")
    assert len(logic._seen) <= 3


def test_clipboard_self_copy_and_existing_suppression():
    logic = ClipboardMonitorLogic(
        existing_urls=lambda: ["https://example.com/already.zip"]
    )
    logic.mark_self_copied("https://example.com/copied.zip")
    assert logic.urls_to_prompt("https://example.com/copied.zip") == []
    assert logic.urls_to_prompt("https://example.com/already.zip") == []
    assert logic.urls_to_prompt("https://example.com/new.zip") == [
        "https://example.com/new.zip"
    ]
    # ignore_existing off → prompts even if in list.
    logic2 = ClipboardMonitorLogic(
        ignore_existing=False,
        existing_urls=lambda: ["https://example.com/already.zip"],
    )
    assert logic2.urls_to_prompt(
        "https://example.com/already.zip"
    ) == ["https://example.com/already.zip"]
    # Seeded startup clipboard never prompts.
    logic3 = ClipboardMonitorLogic()
    logic3.seed("https://example.com/old.zip")
    assert logic3.urls_to_prompt("https://example.com/old.zip") == []


# -- batch (pure logic) ---------------------------------------------------------


def test_batch_numeric_padding_and_descending():
    result = expand_pattern("https://e.com/file[001-004].zip")
    assert result.urls == [
        f"https://e.com/file00{i}.zip" for i in range(1, 5)
    ]
    assert expand_pattern("https://e.com/f[1-3].zip").urls == [
        "https://e.com/f1.zip",
        "https://e.com/f2.zip",
        "https://e.com/f3.zip",
    ]
    assert expand_pattern("https://e.com/f[03-01].zip").urls == [
        "https://e.com/f03.zip",
        "https://e.com/f02.zip",
        "https://e.com/f01.zip",
    ]
    # Padding width from the wider end.
    assert expand_pattern("https://e.com/f[098-100].zip").urls[-1] == (
        "https://e.com/f100.zip"
    )


def test_batch_letters_multi_range_and_escapes():
    assert expand_pattern("https://e.com/part[a-c].mp3").urls == [
        "https://e.com/parta.mp3",
        "https://e.com/partb.mp3",
        "https://e.com/partc.mp3",
    ]
    multi = expand_pattern("https://e.com/[a-b][1-2].bin")
    assert multi.urls == [
        "https://e.com/a1.bin", "https://e.com/a2.bin",
        "https://e.com/b1.bin", "https://e.com/b2.bin",
    ]
    assert expand_pattern(r"https://e.com/file\[1\].zip").urls == [
        "https://e.com/file[1].zip"
    ]
    assert expand_pattern("https://e.com/plain.zip").urls == [
        "https://e.com/plain.zip"
    ]


def test_batch_invalid_and_cap():
    for bad in (
        "https://e.com/f[abc].zip",
        "https://e.com/f[1-].zip",
        "https://e.com/f[a-Z].zip",
        "https://e.com/f[001-010.zip",
    ):
        result = expand_pattern(bad)
        assert result.errors and not result.urls, bad
    capped = expand_pattern(
        "https://e.com/f[001-9999].zip", cap=100
    )
    assert capped.capped and len(capped.urls) == 100
    parsed = parse_batch_text(
        "# comment\n\nhttps://e.com/a.zip\nnot-a-url\n"
        "https://e.com/b[1-2].zip\n"
    )
    assert parsed.urls == [
        "https://e.com/a.zip",
        "https://e.com/b1.zip",
        "https://e.com/b2.zip",
    ]
    assert parsed.errors  # the non-URL line
    big = parse_batch_text(
        f"https://e.com/f[001-{MAX_BATCH_URLS + 5}].zip"
    )
    assert big.capped and len(big.urls) == MAX_BATCH_URLS
    assert any("capped" in e for e in big.errors)


# -- speed history ---------------------------------------------------------------


def test_speed_history_push_prune_peak():
    now = [0.0]
    history = SpeedHistory(window_seconds=10, clock=lambda: now[0])
    history.push(100)
    now[0] = 5
    history.push(300)
    assert history.current == 300
    assert history.peak == 300
    now[0] = 11  # first sample expires
    assert [s for _t, s in history.samples()] == [300]
    now[0] = 100
    assert history.samples() == []
    assert history.current == 0 and history.peak == 0
    history.push(-5)  # clamped
    assert history.current == 0


# -- updater ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "candidate,current,expected",
    [
        ("0.2.0", "0.1.0", True),
        ("0.1.0", "0.1.0", False),
        ("0.0.9", "0.1.0", False),
        ("1.0", "0.9.9", True),
        ("v1.2.3", "1.2.2", True),
        ("1.2", "1.2.0", False),
        ("1.2.0.1", "1.2.0", True),
        ("2.0.0-rc1", "1.9.9", True),
        ("garbage", "1.0.0", False),
        ("1.0.0", "garbage", False),
    ],
)
def test_version_compare(candidate, current, expected):
    assert is_newer(candidate, current) is expected


def test_parse_version():
    assert parse_version("v1.2.3") == (1, 2, 3)
    assert parse_version("1.2") == (1, 2)
    assert parse_version("") is None
    assert parse_version("x.y") is None


def test_updater_fake_feed(http_server):
    newer = json.dumps({
        "version": "99.0.0",
        "url": "https://example.com/download",
        "notes": "Big release",
    }).encode()
    url = http_server.add_file("/update.json", newer)
    info = check_for_update(url)
    assert info is not None
    assert info.version == "99.0.0" and info.notes == "Big release"

    same = json.dumps({
        "version": __version__, "url": "https://example.com/dl",
    }).encode()
    assert check_for_update(
        http_server.add_file("/same.json", same)
    ) is None

    older = json.dumps({
        "version": "0.0.1", "url": "https://example.com/dl",
    }).encode()
    assert check_for_update(
        http_server.add_file("/older.json", older)
    ) is None

    malformed = http_server.add_file("/bad.json", b"{not json")
    with pytest.raises(UpdateError):
        check_for_update(malformed)
    missing_fields = http_server.add_file(
        "/missing.json", json.dumps({"version": "9.9.9"}).encode()
    )
    with pytest.raises(UpdateError):
        check_for_update(missing_fields)
    with pytest.raises(UpdateError):
        check_for_update(http_server.url("/nope.json"))  # 404


# -- credentials / proxy config ----------------------------------------------------


class FakeKeyring:
    def __init__(self):
        self.store: dict[tuple[str, str], str] = {}

    def get_password(self, service, account):
        return self.store.get((service, account))

    def set_password(self, service, account, password):
        self.store[(service, account)] = password

    def delete_password(self, service, account):
        self.store.pop((service, account), None)


def test_credential_store_keyring_and_session():
    fake = FakeKeyring()
    store = CredentialStore(backend=fake)
    assert store.is_persistent
    store.set(PROXY_PASSWORD_ACCOUNT, SECRET)
    assert store.get(PROXY_PASSWORD_ACCOUNT) == SECRET
    assert fake.store  # went to the (fake) OS store
    store.set(PROXY_PASSWORD_ACCOUNT, "")
    assert store.get(PROXY_PASSWORD_ACCOUNT) == ""

    session = CredentialStore(backend=None)
    assert not session.is_persistent
    session.set(PROXY_PASSWORD_ACCOUNT, SECRET)
    assert session.get(PROXY_PASSWORD_ACCOUNT) == SECRET


def test_proxy_config_url_and_redaction():
    config = ProxyConfig(
        type="http", host="proxy.example.com", port=8080,
        username="user@corp",
    )
    url = config.url(SECRET)
    assert url == (
        "http://user%40corp:s3cr3t-proxy-password-xyz"
        "@proxy.example.com:8080"
    )
    assert SECRET not in config.redacted()
    assert ProxyConfig().url(SECRET) is None
    assert ProxyConfig(type="socks5", host="", port=0).validation_error()
    # socks error is graceful/actionable when socksio is absent.
    error = proxy_error("socks5://127.0.0.1:1080")
    if socks_available():
        assert error is None
    else:
        assert error and "socksio" in error
    assert proxy_error("ftp://127.0.0.1:21")
    assert httpx_auth("", "") is None
    assert httpx_auth("u", "p", "basic") is not None
    assert httpx_auth("u", "p", "digest") is not None


def test_settings_round_trip_no_password(tmp_path):
    store = SettingsStore(tmp_path / "settings.json")
    settings = AppSettings(
        download_dir=str(tmp_path / "dl"),
        clipboard_monitor_enabled=True,
        clipboard_prompt_style="dialog",
        clipboard_ignore_existing=False,
        proxy_type="socks5",
        proxy_host="127.0.0.1",
        proxy_port=1080,
        proxy_username="alice",
        show_speed_graph=False,
        update_feed_url="https://example.com/update.json",
        update_check_on_startup=False,
    )
    store.save(settings)
    raw = (tmp_path / "settings.json").read_bytes()
    assert SECRET.encode() not in raw
    assert b"password" not in raw.lower()
    loaded = store.load()
    assert loaded == settings
    config = loaded.proxy_config()
    assert config.type == "socks5" and config.username == "alice"
    # A hand-edited password key is ignored, never loaded.
    data = json.loads(raw)
    data["proxy_password"] = SECRET
    (tmp_path / "settings.json").write_text(json.dumps(data))
    assert SECRET not in repr(store.load().to_dict())


def test_spec_carries_proxy_and_auth(dest_dir):
    spec = DownloadSpec(
        url="https://example.com/f.zip",
        dest_dir=dest_dir,
        proxy="http://127.0.0.1:8080",
        auth_username="alice",
        auth_password=SECRET,
        auth_method="digest",
        expected_sha256="a" * 64,
    )
    assert spec.proxy and spec.auth_method == "digest"
    # Defaults: inherit global proxy, no auth.
    plain = DownloadSpec(url="https://example.com/f.zip", dest_dir=dest_dir)
    assert plain.proxy is None and plain.auth_username == ""


# -- proxy / auth end-to-end (local stubs) -----------------------------------------


class _StubServer:
    """ThreadingHTTPServer wrapper with a handler class factory."""

    def __init__(self, handler_factory):
        self.requests: list[dict] = []
        outer = self

        class Handler(handler_factory):  # type: ignore[valid-type,misc]
            pass

        Handler.outer = outer  # type: ignore[attr-defined]
        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(
            target=lambda: self._httpd.serve_forever(poll_interval=0.05),
            daemon=True,
        )

    @property
    def port(self) -> int:
        return self._httpd.server_address[1]

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._httpd.shutdown()
        self._httpd.server_close()


def _proxy_handler():
    """Minimal HTTP forward proxy: absolute-URI GET/HEAD → origin."""

    class ProxyHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_GET(self):
            self._forward(head_only=False)

        def do_HEAD(self):
            self._forward(head_only=True)

        def _forward(self, head_only):
            self.outer.requests.append({  # type: ignore[attr-defined]
                "method": "HEAD" if head_only else "GET",
                "target": self.path,
                "proxy_auth": self.headers.get("Proxy-Authorization"),
                "range": self.headers.get("Range"),
            })
            parsed = urlparse(self.path)
            conn = http.client.HTTPConnection(
                parsed.hostname, parsed.port, timeout=10
            )
            path = parsed.path or "/"
            if parsed.query:
                path += "?" + parsed.query
            headers = {
                k: v for k, v in self.headers.items()
                if k.lower() not in (
                    "proxy-connection", "proxy-authorization", "host",
                )
            }
            conn.request(
                "HEAD" if head_only else "GET", path, headers=headers
            )
            response = conn.getresponse()
            body = b"" if head_only else response.read()
            self.send_response(response.status)
            for key, value in response.getheaders():
                if key.lower() in ("transfer-encoding", "connection"):
                    continue
                if head_only and key.lower() == "content-length":
                    self.send_header(key, value)
                    continue
                if key.lower() == "content-length":
                    self.send_header(key, str(len(body)))
                    continue
                self.send_header(key, value)
            if head_only and not any(
                k.lower() == "content-length"
                for k, _v in response.getheaders()
            ):
                self.send_header("Content-Length", "0")
            self.end_headers()
            if body:
                self.wfile.write(body)
            conn.close()

    return ProxyHandler


def test_download_through_http_proxy(http_server, store, dest_dir):
    data = make_bytes(300_000, seed=7)
    url = http_server.add_file("/proxied.bin", data)
    with _StubServer(_proxy_handler()) as proxy:
        spec = DownloadSpec(
            url=url,
            dest_dir=dest_dir,
            connections=2,
            proxy=f"http://alice:{SECRET}@127.0.0.1:{proxy.port}",
        )
        result = asyncio.run(make_downloader(store).run(spec))
    assert result.succeeded, result.error
    assert result.final_path.read_bytes() == data
    assert proxy.requests, "proxy was not used"
    # Proxy credentials were presented to the proxy (Basic).
    auth = proxy.requests[0]["proxy_auth"]
    assert auth and auth.startswith("Basic ")
    decoded = base64.b64decode(auth.split()[1]).decode()
    assert decoded == f"alice:{SECRET}"
    # …but the password never landed in the DB (incl. WAL) or log.
    for suffix in ("", "-wal", "-shm"):
        db_file = Path(str(store.db_path) + suffix)
        if db_file.exists():
            assert SECRET.encode() not in db_file.read_bytes()
    entries = store.list_log()
    assert all(SECRET not in e.message for e in entries)


def _auth_handler(data: bytes, *, digest: bool):
    class AuthHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        nonce = "0123456789abcdef"

        def log_message(self, *args):
            pass

        def do_HEAD(self):
            self._handle(head_only=True)

        def do_GET(self):
            self._handle(head_only=False)

        def _authorized(self) -> bool:
            header = self.headers.get("Authorization", "")
            if not digest:
                expected = "Basic " + base64.b64encode(
                    f"alice:{SECRET}".encode()
                ).decode()
                return header == expected
            if not header.startswith("Digest "):
                return False
            fields = dict(re.findall(r'(\w+)="?([^",]+)"?', header[7:]))
            ha1 = hashlib.md5(
                f"alice:novafetch:{SECRET}".encode()
            ).hexdigest()
            ha2 = hashlib.md5(
                f"{self.command}:{fields.get('uri', '')}".encode()
            ).hexdigest()
            if fields.get("qop"):
                expected = hashlib.md5(
                    f"{ha1}:{fields.get('nonce')}:{fields.get('nc')}:"
                    f"{fields.get('cnonce')}:{fields.get('qop')}:{ha2}"
                    .encode()
                ).hexdigest()
            else:
                expected = hashlib.md5(
                    f"{ha1}:{fields.get('nonce')}:{ha2}".encode()
                ).hexdigest()
            return fields.get("response") == expected

        def _handle(self, head_only):
            if not self._authorized():
                self.send_response(401)
                if digest:
                    self.send_header(
                        "WWW-Authenticate",
                        'Digest realm="novafetch", '
                        f'nonce="{self.nonce}", qop="auth"',
                    )
                else:
                    self.send_header(
                        "WWW-Authenticate", 'Basic realm="novafetch"'
                    )
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            body = data
            status = 200
            range_header = self.headers.get("Range")
            if range_header:
                match = re.match(r"bytes=(\d+)-(\d*)", range_header)
                start = int(match.group(1))
                end = (
                    int(match.group(2)) + 1
                    if match.group(2) else len(data)
                )
                body = data[start:end]
                status = 206
                self.send_response(status)
                self.send_header(
                    "Content-Range",
                    f"bytes {start}-{end - 1}/{len(data)}",
                )
            else:
                self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("ETag", '"auth-etag"')
            self.end_headers()
            if not head_only:
                self.wfile.write(body)

    return AuthHandler


@pytest.mark.parametrize("method", ["basic", "digest"])
def test_download_with_http_auth(store, dest_dir, method):
    data = make_bytes(200_000, seed=11)
    with _StubServer(_auth_handler(data, digest=method == "digest")) as srv:
        spec = DownloadSpec(
            url=f"http://127.0.0.1:{srv.port}/secret.bin",
            dest_dir=dest_dir,
            connections=2,
            auth_username="alice",
            auth_password=SECRET,
            auth_method=method,
        )
        result = asyncio.run(make_downloader(store).run(spec))
    assert result.succeeded, result.error
    assert result.final_path.read_bytes() == data
    assert SECRET.encode() not in Path(store.db_path).read_bytes()


def test_global_proxy_applied_by_manager(http_server, store, dest_dir):
    """Spec proxy=None inherits the manager's global proxy."""
    data = make_bytes(120_000, seed=13)
    url = http_server.add_file("/global-proxy.bin", data)

    async def main(proxy_port):
        manager = DownloadManager(
            store,
            downloader_kwargs={
                "retry_policy": FAST_RETRY,
                "min_segment_size": 64 * 1024,
                "min_split_remaining": 128 * 1024,
            },
        )
        manager.set_network_options(
            proxy_url=f"http://127.0.0.1:{proxy_port}"
        )
        await manager.start()
        download_id = manager.add(
            DownloadSpec(url=url, dest_dir=dest_dir, connections=1)
        )
        await manager.wait_idle(timeout=30)
        return manager.get(download_id)

    with _StubServer(_proxy_handler()) as proxy:
        managed = asyncio.run(main(proxy.port))
    assert managed.state is DownloadState.COMPLETED
    assert proxy.requests


# -- import / export -----------------------------------------------------------------


def _seed_records(store, dest_dir):
    ids = []
    for name, url in (
        ("movie.mp4", "https://example.com/movie.mp4"),
        ("song.flac", "https://example.com/song.flac"),
    ):
        ids.append(store.create_download(
            url=url, filename=name, dest_dir=str(dest_dir),
            part_path=dest_dir / f"{name}.part",
            final_path=dest_dir / name, total_size=1234,
            state=DownloadState.COMPLETED,
            priority=Priority.HIGH,
            expected_sha256="b" * 64,
        ))
    media_id = store.create_download(
        url="https://example.com/master.m3u8", filename="clip.mp4",
        dest_dir=str(dest_dir), part_path=dest_dir / "clip.mp4.part",
        final_path=dest_dir / "clip.mp4", kind="media",
        media_spec=json.dumps({
            "url": "https://example.com/master.m3u8",
            "dest_dir": str(dest_dir), "filename": "clip.mp4",
            "kind": "hls", "headers": {"Authorization": SECRET},
            "cookies": {"session": SECRET},
        }),
    )
    return ids + [media_id]


def test_export_import_round_trip_json(store, dest_dir, tmp_path):
    _seed_records(store, dest_dir)
    records = store.list_downloads(queue_order=True)
    text = export_json(records)
    assert SECRET not in text
    assert "headers" not in text and "cookies" not in text
    payload = json.loads(text)
    assert payload["format"] == "novafetch-export"
    assert len(payload["downloads"]) == 3
    first = payload["downloads"][0]
    assert first["category"] == "Videos"
    assert first["priority"] == "high"
    assert first["expected_sha256"] == "b" * 64

    entries = parse_import_text(text)
    assert len(entries) == 3
    assert entries[2].kind == "media" and entries[2].media

    # Import into a fresh manager: all added, queued (not started).
    from novafetch.storage.db import DownloadStore

    fresh = DownloadStore(tmp_path / "fresh.db")
    try:
        manager = DownloadManager(fresh)
        report = import_entries(
            manager, entries, default_folder=tmp_path / "dl",
            autostart=False,
        )
        assert (report.added, report.skipped_duplicates,
                report.invalid) == (3, 0, 0)
        assert all(
            m.state is DownloadState.QUEUED for m in manager.list()
        )
        # Re-import with skip policy: all duplicates.
        report2 = import_entries(
            manager, parse_import_text(text),
            default_folder=tmp_path / "dl", autostart=False,
        )
        assert (report2.added, report2.skipped_duplicates) == (0, 3)
        # Add-anyway policy duplicates them.
        report3 = import_entries(
            manager, parse_import_text(text),
            default_folder=tmp_path / "dl", autostart=False,
            skip_duplicates=False,
        )
        assert report3.added == 3
    finally:
        fresh.close()


def test_export_import_txt(store, dest_dir, tmp_path):
    _seed_records(store, dest_dir)
    records = store.list_downloads(queue_order=True)[:2]
    text = export_txt(records)
    assert text.splitlines()[0].startswith("#")
    assert "https://example.com/movie.mp4 # movie.mp4" in text
    entries = parse_import_text(text)
    assert [(e.url, e.filename) for e in entries] == [
        ("https://example.com/movie.mp4", "movie.mp4"),
        ("https://example.com/song.flac", "song.flac"),
    ]
    # Hand-written variants: filename: prefix, comments, blanks.
    manual = parse_import_text(
        "# comment\n\nhttps://e.com/a.zip # filename: renamed.zip\n"
        "https://e.com/b.zip\n"
    )
    assert manual[0].filename == "renamed.zip"
    assert manual[1].filename is None


def test_import_dedupe_within_file_and_invalid(store, dest_dir):
    manager = DownloadManager(store)
    entries = parse_import_text(
        "https://e.com/a.zip\nhttps://e.com/a.zip\nftp://e.com/b.zip\n"
    )
    report = import_entries(
        manager, entries, default_folder=dest_dir, autostart=False
    )
    assert (report.added, report.skipped_duplicates,
            report.invalid) == (1, 1, 1)


# -- error log ------------------------------------------------------------------------


def test_error_log_failed_and_flaky(http_server, store, dest_dir):
    async def main():
        manager = DownloadManager(
            store,
            downloader_kwargs={
                "retry_policy": FAST_RETRY,
                "min_segment_size": 64 * 1024,
                "min_split_remaining": 128 * 1024,
            },
        )
        await manager.start()
        missing = manager.add(DownloadSpec(
            url=http_server.url("/missing.bin"),
            dest_dir=dest_dir, connections=1,
        ))
        flaky_url = http_server.add_file(
            "/flaky.bin", make_bytes(150_000, seed=3),
            fail_first_gets=2,
        )
        flaky = manager.add(DownloadSpec(
            url=flaky_url, dest_dir=dest_dir, connections=1,
        ))
        await manager.wait_idle(timeout=30)
        return manager, missing, flaky

    manager, missing, flaky = asyncio.run(main())
    assert manager.get(missing).state is DownloadState.FAILED
    entries = store.list_log(missing)
    messages = [e.message for e in entries]
    assert any("Added" in m for m in messages)
    assert any("404" in m for m in messages)
    assert any(e.level == "error" for e in entries)
    assert all(e.created_at for e in entries)

    assert manager.get(flaky).state is DownloadState.COMPLETED
    flaky_messages = [e.message for e in store.list_log(flaky)]
    assert any("retrying" in m for m in flaky_messages)
    assert any("Completed" in m for m in flaky_messages)


def test_error_log_cap_pruning(store, dest_dir):
    download_id = store.create_download(
        url="https://e.com/f.zip", filename="f.zip",
        dest_dir=str(dest_dir), part_path=dest_dir / "f.zip.part",
        final_path=dest_dir / "f.zip",
    )
    for i in range(MAX_LOG_ENTRIES_PER_DOWNLOAD + 50):
        store.log_event(download_id, f"entry {i}")
    entries = store.list_log(download_id, limit=1000)
    assert len(entries) == MAX_LOG_ENTRIES_PER_DOWNLOAD
    assert entries[0].message == "entry 50"
    assert entries[-1].message == (
        f"entry {MAX_LOG_ENTRIES_PER_DOWNLOAD + 49}"
    )
    # Deleting the download cascades the log away.
    store.delete_download(download_id)
    assert store.list_log(download_id) == []


# -- SHA-256 verify ---------------------------------------------------------------------


def test_verify_sha256_match_mismatch_and_storage(
    http_server, store, dest_dir
):
    data = make_bytes(100_000, seed=5)
    digest = hashlib.sha256(data).hexdigest()
    url = http_server.add_file("/verify.bin", data)
    spec = DownloadSpec(
        url=url, dest_dir=dest_dir, connections=1,
        expected_sha256=digest,
    )
    result = asyncio.run(make_downloader(store).run(spec))
    assert result.succeeded
    record = store.list_downloads()[0]
    assert record.expected_sha256 == digest

    verified = verify_download(store, record.id)
    assert verified.computed == digest
    assert verified.matches is True
    assert store.get_download(record.id).sha256 == digest
    assert compute_sha256(result.final_path) == digest

    # Tamper: mismatch is reported, computed hash still stored.
    result.final_path.write_bytes(b"tampered")
    verified2 = verify_download(store, record.id)
    assert verified2.matches is False
    assert verified2.computed != digest

    with pytest.raises(ValueError):
        verify_download(store, 99999)


# -- UI (offscreen) ---------------------------------------------------------------------

pytest.importorskip("PySide6")


@pytest.fixture(scope="session")
def qapp():
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication(["novafetch-tests"])
    yield app


def _make_window(qapp, tmp_path, **settings_kwargs):
    from novafetch.storage.db import DownloadStore
    from novafetch.ui.main_window import MainWindow

    store = DownloadStore(tmp_path / "state.db")
    manager = DownloadManager(store)
    settings = AppSettings(
        download_dir=str(tmp_path / "dl"),
        minimize_to_tray=False,
        **settings_kwargs,
    )
    window = MainWindow(
        manager,
        settings=settings,
        settings_store=SettingsStore(tmp_path / "settings.json"),
        store=store,
        credential_store=CredentialStore(backend=None),
    )
    return window, manager, store


def _close_window(window, manager, store):
    window._quitting = True
    window.close()
    manager.close()
    store.close()


def test_batch_dialog_preview(qapp, tmp_path):
    from novafetch.ui.dialogs import BatchDownloadDialog

    settings = AppSettings(download_dir=str(tmp_path / "dl"))
    dialog = BatchDownloadDialog(settings)
    dialog.urls_edit.setPlainText(
        "https://e.com/file[001-010].zip\n# comment\n"
        "https://e.com/other.bin"
    )
    assert dialog.preview_label.text() == "11 URLs"
    assert "file001.zip" in dialog.preview_view.toPlainText()
    assert "… and 1 more" in dialog.preview_view.toPlainText()
    assert dialog.start_button.isEnabled()
    specs = dialog.build_specs()
    assert len(specs) == 11
    # Auto category: .zip → Archives folder.
    assert specs[0].dest_dir.name == "Archives"

    dialog.urls_edit.setPlainText("https://e.com/f[001-9999].zip")
    assert "capped" in dialog.preview_label.text()
    assert dialog.error_label.text()
    assert not dialog.start_button.isEnabled()
    dialog.close()


def test_settings_dialog_proxy_and_clipboard(qapp, tmp_path):
    from novafetch.ui.dialogs import SettingsDialog

    settings = AppSettings(download_dir=str(tmp_path / "dl"))
    dialog = SettingsDialog(
        settings, proxy_password=SECRET, keyring_available=False
    )
    # Session-only warning is shown when keyring is unavailable.
    from PySide6.QtWidgets import QLabel

    texts = [label.text() for label in dialog.findChildren(QLabel)]
    assert any("session only" in t for t in texts)
    dialog.proxy_type_combo.setCurrentIndex(1)  # HTTP
    dialog.proxy_host_edit.setText("proxy.example.com")
    dialog.proxy_port_spin.setValue(8080)
    dialog.proxy_username_edit.setText("alice")
    dialog.clipboard_style_combo.setCurrentIndex(1)  # dialog
    dialog.update_feed_edit.setText("https://e.com/update.json")
    dialog.apply_to(settings)
    assert settings.proxy_type == "http"
    assert settings.proxy_host == "proxy.example.com"
    assert settings.clipboard_prompt_style == "dialog"
    assert settings.update_feed_url == "https://e.com/update.json"
    assert dialog.proxy_password == SECRET
    assert SECRET not in repr(settings.to_dict())
    dialog.close()


def test_add_dialog_advanced_spec(qapp, tmp_path):
    from novafetch.ui.dialogs import AddDownloadDialog

    settings = AppSettings(download_dir=str(tmp_path / "dl"))
    dialog = AddDownloadDialog(
        settings, initial_url="https://e.com/file.zip"
    )
    dialog.sha256_edit.setText("A" * 64)
    dialog.proxy_mode_combo.setCurrentIndex(2)
    dialog.custom_proxy_edit.setText("socks5://127.0.0.1:1080")
    dialog.auth_username_edit.setText("alice")
    dialog.auth_password_edit.setText(SECRET)
    dialog.auth_method_combo.setCurrentIndex(1)
    assert dialog.is_valid()
    spec = dialog.build_spec()
    assert spec.expected_sha256 == "a" * 64
    assert spec.proxy == "socks5://127.0.0.1:1080"
    assert spec.auth_username == "alice"
    assert spec.auth_password == SECRET
    assert spec.auth_method == "digest"
    dialog.sha256_edit.setText("not-a-hash")
    assert not dialog.is_valid()
    dialog.close()


def test_speed_graph_paints(qapp):
    from novafetch.ui.speed_graph import SpeedGraphWidget

    history = SpeedHistory()
    base = history._clock()
    for index, speed in enumerate((0, 1e6, 5e6, 3e6, 8e6, 4e6)):
        history.push(speed, at=base - 50 + index * 10)
    widget = SpeedGraphWidget(history=history)
    widget.resize(640, 140)
    widget.show()
    qapp.processEvents()
    pixmap = widget.grab()
    assert not pixmap.isNull()
    assert pixmap.width() == 640 and pixmap.height() == 140
    # Non-blank: more than one distinct colour in a sample row.
    image = pixmap.toImage()
    colours = {
        image.pixelColor(x, 70).rgba() for x in range(0, 640, 16)
    }
    assert len(colours) > 1
    widget.close()


def test_log_viewer_constructs_with_entries(qapp, store, dest_dir):
    from novafetch.ui.dialogs import LogViewerDialog

    download_id = store.create_download(
        url="https://e.com/f.zip", filename="f.zip",
        dest_dir=str(dest_dir), part_path=dest_dir / "f.zip.part",
        final_path=dest_dir / "f.zip",
    )
    store.log_event(download_id, "Added: f.zip")
    store.log_event(download_id, "Failed: HTTP 404", level="error")
    dialog = LogViewerDialog(
        lambda did, level: store.list_log(did, level=level),
        [(download_id, "f.zip")],
        download_id=download_id,
    )
    assert "HTTP 404" in dialog.log_text()
    dialog.level_combo.setCurrentIndex(3)  # Error
    assert "Added" not in dialog.log_text()
    assert "HTTP 404" in dialog.log_text()
    dialog.close()


def test_sha256_dialog_match_mismatch(qapp):
    from novafetch.ui.dialogs import Sha256Dialog

    digest = "a" * 64
    dialog = Sha256Dialog("file.zip", digest, expected=digest)
    assert "Match" in dialog.result_label.text()
    dialog.expected_edit.setText("b" * 64)
    assert "MISMATCH" in dialog.result_label.text()
    dialog.expected_edit.setText("")
    assert "No expected hash" in dialog.result_label.text()
    dialog.close()


def test_main_window_stage7_wiring(qapp, tmp_path):
    window, manager, store = _make_window(qapp, tmp_path)
    try:
        window.show()
        qapp.processEvents()
        # Speed graph visible by default, toggle persists.
        assert window.speed_graph.isVisible()
        window._toggle_speed_graph()
        assert not window.speed_graph.isVisible()
        assert window.settings.show_speed_graph is False
        window._toggle_speed_graph()
        assert window.speed_graph.isVisible()
        # Menus exist.
        menus = [a.text() for a in window.menuBar().actions()]
        assert menus == ["File", "View", "Help"]
        # Clipboard prompt suppression: self-copy + existing + dedupe
        # through the window's logic (no desktop clipboard needed).
        window.clipboard_logic.mark_self_copied(
            "https://e.com/copied.zip"
        )
        assert window.clipboard_logic.urls_to_prompt(
            "https://e.com/copied.zip"
        ) == []
        # Session-only credential store: proxy password not in
        # settings file after a save through the window path.
        window.credentials.set(PROXY_PASSWORD_ACCOUNT, SECRET)
        window.settings.proxy_type = "http"
        window.settings.proxy_host = "127.0.0.1"
        window.settings.proxy_port = 8080
        window.settings.proxy_username = "alice"
        window._apply_network_settings()
        assert window._global_proxy_url == (
            f"http://alice:{SECRET}@127.0.0.1:8080"
        )
        assert manager.global_proxy == window._global_proxy_url
        window._settings_store.save(window.settings)
        raw = (tmp_path / "settings.json").read_bytes()
        assert SECRET.encode() not in raw
    finally:
        _close_window(window, manager, store)


def test_clipboard_prompt_dialog_signal(qapp):
    from novafetch.ui.dialogs import ClipboardPromptDialog

    prompt = ClipboardPromptDialog("https://e.com/file.zip")
    received = []
    prompt.download_requested.connect(received.append)
    prompt._download()
    assert received == ["https://e.com/file.zip"]
