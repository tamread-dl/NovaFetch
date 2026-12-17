"""Stage 6 tests: browser integration.

Covers capture rules (Python reference + JS mirror via node), the
localhost API (auth, bind address, payload caps, end-to-end download
through the manager), native-messaging framing via a real subprocess,
queue-when-app-closed, single-instance forwarding/stale takeover,
extension manifest validity, the host installer, settings round-trip,
and the GUI capture paths (offscreen Qt).

No real browser exists in this VM: extension behaviour inside
Chrome/Firefox (onDeterminingFilename timing, native host launch by
the browser) is verified by code inspection + protocol tests, not by
driving a browser. See extension/README.md.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import struct
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

from novafetch.integration.local_api import (
    MAX_PAYLOAD_BYTES,
    TOKEN_HEADER,
    CaptureRequest,
    LocalApiServer,
    PayloadError,
    discovery_path,
    forward_to_running_instance,
    parse_capture_payload,
    probe_instance,
    read_discovery,
    send_download,
    write_discovery,
    DiscoveryInfo,
)
from novafetch.integration.native_host import NativeHost
from novafetch.integration.rules import (
    DEFAULT_CAPTURE_EXTENSIONS,
    CaptureRules,
    should_capture,
)
from novafetch.services.manager import DownloadManager
from novafetch.storage.db import DownloadStore
from novafetch.storage.settings import (
    DEFAULT_BROWSER_CAPTURE_EXTENSIONS,
    AppSettings,
    SettingsStore,
)
from tests.conftest import make_bytes

PROJECT_ROOT = Path(__file__).resolve().parents[1]
EXTENSION_DIR = PROJECT_ROOT / "extension"


# ---------------------------------------------------------------------------
# Capture rules (mirror of tests/js/rules.test.js)
# ---------------------------------------------------------------------------

def _rules(**over) -> CaptureRules:
    base = CaptureRules()
    return CaptureRules(
        enabled=over.get("enabled", base.enabled),
        extensions=tuple(over.get("extensions", base.extensions)),
        min_size_bytes=over.get("min_size_bytes", base.min_size_bytes),
        ignore_domains=tuple(over.get("ignore_domains", base.ignore_domains)),
    )


RULE_CASES = [
    (_rules(), "https://example.com/file.zip", "file.zip", 1000, True),
    (_rules(enabled=False), "https://example.com/file.zip", "file.zip", 1000, False),
    (_rules(), "ftp://example.com/file.zip", "file.zip", 1000, False),
    (_rules(), "https://example.com/page.html", "page.html", 1000, False),
    (_rules(), "https://example.com/download?id=3", "movie.mp4", 1000, True),
    (_rules(), "https://example.com/files/Setup.EXE?x=1", None, 1000, True),
    (_rules(), "https://example.com/noext", "noext", 1000, False),
    (_rules(extensions=()), "https://example.com/noext", "noext", 1000, True),
    (_rules(extensions=()), "https://example.com/page.html", "page.html", 1000, True),
    (_rules(ignore_domains=("example.com",)), "https://example.com/file.zip", "file.zip", 1000, False),
    (_rules(ignore_domains=("example.com",)), "https://cdn.example.com/file.zip", "file.zip", 1000, False),
    (_rules(ignore_domains=("example.com",)), "https://notexample.com/file.zip", "file.zip", 1000, True),
    (_rules(ignore_domains=("cdn.example.com",)), "https://example.com/file.zip", "file.zip", 1000, True),
    (_rules(min_size_bytes=1024), "https://example.com/file.zip", "file.zip", 512, False),
    (_rules(min_size_bytes=1024), "https://example.com/file.zip", "file.zip", 1024, True),
    (_rules(min_size_bytes=1024), "https://example.com/file.zip", "file.zip", None, True),
    (_rules(min_size_bytes=1024), "https://example.com/file.zip", "file.zip", -1, True),
    (_rules(), "https://example.com/archive.tar.gz", "archive.tar.gz", 1000, True),
    (_rules(), "not a url", "file.zip", 1000, False),
]


@pytest.mark.parametrize(
    "rules,url,filename,size,expected", RULE_CASES
)
def test_capture_rules(rules, url, filename, size, expected):
    assert (
        should_capture(rules, url=url, filename=filename, size_bytes=size)
        is expected
    )


def test_default_extensions_in_sync():
    assert DEFAULT_CAPTURE_EXTENSIONS == DEFAULT_BROWSER_CAPTURE_EXTENSIONS
    rules_js = (EXTENSION_DIR / "rules.js").read_text(encoding="utf-8")
    for ext in DEFAULT_CAPTURE_EXTENSIONS:
        assert f'"{ext}"' in rules_js, f"{ext} missing from rules.js"


@pytest.mark.skipif(shutil.which("node") is None, reason="node not available")
def test_js_rules_mirror():
    result = subprocess.run(
        ["node", str(PROJECT_ROOT / "tests/js/rules.test.js")],
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "cases passed" in result.stdout


def test_rules_dict_round_trip():
    rules = CaptureRules(
        enabled=False, extensions=("zip",), min_size_bytes=2048,
        ignore_domains=("example.com",),
    )
    assert CaptureRules.from_dict(rules.to_dict()) == rules
    assert CaptureRules.from_dict("junk") == CaptureRules()


# ---------------------------------------------------------------------------
# Payload validation
# ---------------------------------------------------------------------------

def test_payload_validation():
    capture = parse_capture_payload(
        {
            "url": "https://example.com/f.zip",
            "filename": "f.zip",
            "referrer": "https://example.com/page",
            "cookies": {"session": "abc"},
            "userAgent": "TestBrowser/1.0",
            "source": "context-menu",
        }
    )
    assert capture.headers() == {
        "Referer": "https://example.com/page",
        "User-Agent": "TestBrowser/1.0",
    }
    assert capture.cookies == {"session": "abc"}

    for bad in (
        {},
        {"url": "ftp://example.com/f.zip"},
        {"url": "javascript:alert(1)"},
        {"url": "https://example.com/f.zip", "cookies": ["x"]},
        {"url": "https://example.com/f.zip", "autostart": "yes"},
        {"url": "https://example.com/f.zip", "referrer": "a\r\nInjected: 1"},
        {"url": "https://example.com/" + "a" * 9000},
    ):
        with pytest.raises(PayloadError):
            parse_capture_payload(bad)


# ---------------------------------------------------------------------------
# Localhost API
# ---------------------------------------------------------------------------

@pytest.fixture()
def api(tmp_path):
    received: list[CaptureRequest] = []
    server = LocalApiServer(
        lambda capture: received.append(capture) or {"id": 7, "action": "queue"},
        status_extra=lambda: {"capture": {"enabled": True}},
        app_data=tmp_path,
    )
    info = server.start()
    yield server, info, received
    server.stop()


def _request(info, method, route, *, token=None, body=None):
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json"}
    if token is not None:
        headers[TOKEN_HEADER] = token
    request = urllib.request.Request(
        f"http://127.0.0.1:{info.port}{route}",
        data=data, method=method, headers=headers,
    )
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def test_api_binds_loopback_only(api):
    server, _info, _received = api
    assert server.bind_address[0] == "127.0.0.1"


def test_api_requires_token(api):
    _server, info, received = api
    assert _request(info, "GET", "/status")[0] == 401
    assert _request(info, "GET", "/status", token="wrong")[0] == 401
    status, body = _request(info, "GET", "/status", token=info.token)
    assert status == 200
    assert body["app"] == "novafetch"
    assert body["capture"] == {"enabled": True}
    status, _ = _request(
        info, "POST", "/download",
        body={"url": "https://example.com/f.zip"},
    )
    assert status == 401
    assert received == []


def test_api_download_and_validation(api):
    _server, info, received = api
    status, body = _request(
        info, "POST", "/download", token=info.token,
        body={"url": "https://example.com/f.zip", "filename": "f.zip"},
    )
    assert status == 200 and body["ok"] and body["id"] == 7
    assert received[0].url == "https://example.com/f.zip"

    status, _ = _request(
        info, "POST", "/download", token=info.token,
        body={"url": "ftp://example.com/f.zip"},
    )
    assert status == 400
    assert _request(info, "GET", "/nope", token=info.token)[0] == 404


def test_api_oversized_payload_rejected(api):
    _server, info, received = api
    big = {"url": "https://example.com/f.zip",
           "filename": "x" * (MAX_PAYLOAD_BYTES + 1)}
    status, _ = _request(info, "POST", "/download", token=info.token, body=big)
    assert status == 413
    assert received == []


def test_api_rate_limit(tmp_path):
    server = LocalApiServer(lambda c: {}, app_data=tmp_path)
    info = server.start()
    try:
        codes = [
            _request(info, "GET", "/status", token=info.token)[0]
            for _ in range(70)
        ]
    finally:
        server.stop()
    assert 200 in codes and 429 in codes


def test_discovery_file_round_trip_and_permissions(tmp_path):
    info = DiscoveryInfo(port=12345, token="secret-token", pid=42)
    path = write_discovery(info, discovery_path(tmp_path))
    assert read_discovery(path) == info
    if os.name != "nt":
        assert oct(path.stat().st_mode & 0o777) == "0o600"


def test_api_download_completes_through_manager(http_server, tmp_path):
    """Valid POST /download -> manager -> file on disk, hash verified."""
    import asyncio

    asyncio.run(_api_download_completes(http_server, tmp_path))


async def _api_download_completes(http_server, tmp_path):
    data = make_bytes(300_000, seed=6)
    url = http_server.add_file("/captured.bin", data)
    store = DownloadStore(tmp_path / "novafetch.db")
    manager = DownloadManager(store, max_parallel=2)
    await manager.start()

    def on_download(capture: CaptureRequest) -> dict:
        from novafetch.engine.models import DownloadSpec

        download_id = manager.add(
            DownloadSpec(
                url=capture.url,
                dest_dir=tmp_path / "downloads",
                filename=capture.filename,
                headers=capture.headers(),
                cookies=capture.cookies,
            ),
            autostart=True,
        )
        return {"id": download_id, "action": "autostart"}

    server = LocalApiServer(on_download, app_data=tmp_path)
    info = server.start()
    try:
        result = send_download(
            info,
            CaptureRequest(
                url=url, filename="captured.bin",
                referrer="https://example.com/", cookies={"s": "1"},
            ),
        )
        assert result and result["ok"]
        await manager.wait_idle(timeout=30)
    finally:
        server.stop()
        await manager.shutdown()
        manager.close()
    final = tmp_path / "downloads" / "captured.bin"
    assert hashlib.sha256(final.read_bytes()).hexdigest() == (
        hashlib.sha256(data).hexdigest()
    )
    # Cookies were used in memory only: nothing credential-like in DB.
    raw = (tmp_path / "novafetch.db").read_bytes()
    assert b'"s": "1"' not in raw and b"session" not in raw


# ---------------------------------------------------------------------------
# Single instance
# ---------------------------------------------------------------------------

def test_single_instance_forward_and_stale_takeover(tmp_path):
    received: list[CaptureRequest] = []
    shown: list[bool] = []
    server = LocalApiServer(
        lambda c: received.append(c) or {"id": 1, "action": "queue"},
        on_show=lambda: shown.append(True),
        app_data=tmp_path,
    )
    server.start()
    try:
        assert forward_to_running_instance(
            url="https://example.com/f.zip", app_data=tmp_path
        )
        assert received[0].url == "https://example.com/f.zip"
        assert forward_to_running_instance(app_data=tmp_path)
        assert shown == [True]
    finally:
        server.stop()
    # Discovery file removed on clean stop; nothing to forward to.
    assert read_discovery(discovery_path(tmp_path)) is None
    assert not forward_to_running_instance(app_data=tmp_path)

    # Stale file (dead port): probe fails, caller takes over.
    write_discovery(
        DiscoveryInfo(port=1, token="stale", pid=999999),
        discovery_path(tmp_path),
    )
    assert probe_instance(read_discovery(discovery_path(tmp_path))) is None
    assert not forward_to_running_instance(app_data=tmp_path)


# ---------------------------------------------------------------------------
# Native host (in-process logic + subprocess framing)
# ---------------------------------------------------------------------------

def test_native_host_status_and_unknown(tmp_path):
    host = NativeHost(app_data=tmp_path)
    reply = host.handle({"type": "ping"})
    assert reply["ok"] and reply["appRunning"] is False
    assert reply["capture"]["enabled"] is True
    assert "zip" in reply["capture"]["extensions"]
    assert host.handle({"type": "bogus"})["ok"] is False
    assert host.handle(
        {"type": "download", "url": "ftp://x.test/f.zip"}
    )["ok"] is False


def test_native_host_queues_when_app_closed(tmp_path):
    settings = AppSettings(
        download_dir=str(tmp_path / "dl"), browser_on_capture="autostart"
    )
    SettingsStore(tmp_path / "settings.json").save(settings)
    host = NativeHost(app_data=tmp_path)
    reply = host.handle(
        {
            "type": "download",
            "url": "https://example.com/movie.mp4",
            "filename": "movie.mp4",
            "cookies": {"session": "secret"},
        }
    )
    assert reply == {
        "ok": True, "action": "queued-offline", "id": reply["id"]
    }
    # Manager restore (next launch) sees it queued in the category folder.
    store = DownloadStore(tmp_path / "novafetch.db")
    manager = DownloadManager(store)
    restored = manager.restore()
    assert len(restored) == 1
    assert restored[0].filename == "movie.mp4"
    assert restored[0].state.value == "queued"
    assert restored[0].dest_dir == tmp_path / "dl" / "Videos"
    manager.close()
    # Cookie never persisted.
    assert b"secret" not in (tmp_path / "novafetch.db").read_bytes()


def test_native_host_forwards_to_running_app(tmp_path):
    received: list[CaptureRequest] = []
    server = LocalApiServer(
        lambda c: received.append(c) or {"id": 3, "action": "autostart"},
        app_data=tmp_path,
    )
    server.start()
    try:
        host = NativeHost(app_data=tmp_path)
        reply = host.handle(
            {"type": "download", "url": "https://example.com/f.zip",
             "cookies": {"a": "b"}}
        )
        assert reply == {"ok": True, "action": "autostart", "id": 3}
        assert received[0].cookies == {"a": "b"}
        assert host.handle({"type": "ping"})["appRunning"] is True
    finally:
        server.stop()


def test_native_host_launch_on_capture(tmp_path):
    settings = AppSettings(browser_launch_on_capture=True)
    SettingsStore(tmp_path / "settings.json").save(settings)
    launched: list[bool] = []
    server_holder: dict = {}

    def fake_launcher() -> None:
        launched.append(True)
        server = LocalApiServer(
            lambda c: {"id": 9, "action": "dialog"}, app_data=tmp_path
        )
        server.start()
        server_holder["server"] = server

    host = NativeHost(
        app_data=tmp_path, launcher=fake_launcher, launch_wait_seconds=5
    )
    try:
        reply = host.handle(
            {"type": "download", "url": "https://example.com/f.zip"}
        )
        assert launched == [True]
        assert reply == {"ok": True, "action": "dialog", "id": 9}
    finally:
        if "server" in server_holder:
            server_holder["server"].stop()


def _frame(message: dict) -> bytes:
    body = json.dumps(message).encode()
    return struct.pack("<I", len(body)) + body


def _read_frame(stream) -> dict:
    header = stream.read(4)
    assert len(header) == 4
    (length,) = struct.unpack("<I", header)
    return json.loads(stream.read(length))


def _host_process(tmp_path) -> subprocess.Popen:
    env = dict(os.environ, NOVAFETCH_HOME=str(tmp_path))
    return subprocess.Popen(
        [sys.executable, "-m", "novafetch", "native-host"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, cwd=PROJECT_ROOT, env=env,
    )


def test_native_host_subprocess_framing(tmp_path):
    proc = _host_process(tmp_path)
    try:
        proc.stdin.write(_frame({"type": "ping"}))
        proc.stdin.write(_frame(
            {"type": "download", "url": "https://example.com/f.zip",
             "filename": "f.zip"}
        ))
        proc.stdin.flush()
        ping = _read_frame(proc.stdout)
        assert ping["ok"] and ping["app"] == "novafetch"
        download = _read_frame(proc.stdout)
        assert download["ok"] and download["action"] == "queued-offline"
    finally:
        proc.stdin.close()
        assert proc.wait(timeout=10) == 0


def test_native_host_subprocess_malformed_and_oversized(tmp_path):
    proc = _host_process(tmp_path)
    try:
        proc.stdin.write(struct.pack("<I", 5) + b"not j")
        proc.stdin.flush()
        reply = _read_frame(proc.stdout)
        assert reply["ok"] is False
    finally:
        proc.stdin.close()
        assert proc.wait(timeout=10) == 1

    proc = _host_process(tmp_path)
    try:
        proc.stdin.write(struct.pack("<I", 50 * 1024 * 1024))
        proc.stdin.flush()
        reply = _read_frame(proc.stdout)
        assert reply["ok"] is False
        assert "too large" in reply["error"]
    finally:
        proc.stdin.close()
        assert proc.wait(timeout=10) == 1


# ---------------------------------------------------------------------------
# Extension manifests + installer
# ---------------------------------------------------------------------------

JUSTIFIED_PERMISSIONS = {
    "downloads", "contextMenus", "cookies", "storage", "nativeMessaging",
    # Stage 7 media detection: observe media requests per tab and
    # badge/message the tab (see extension/README.md).
    "webRequest", "tabs",
}


@pytest.mark.parametrize(
    "name", ["manifest.json", "manifest.firefox.json"]
)
def test_extension_manifest_valid(name):
    manifest = json.loads((EXTENSION_DIR / name).read_text())
    assert manifest["manifest_version"] == 3
    assert manifest["name"] == "NovaFetch"
    assert set(manifest["permissions"]) <= JUSTIFIED_PERMISSIONS
    assert manifest["action"]["default_popup"] == "popup.html"
    for icon in manifest["icons"].values():
        assert (EXTENSION_DIR / icon).exists(), icon
    for referenced in ("background.js", "rules.js", "popup.html",
                       "popup.js", "options.html", "options.js"):
        assert (EXTENSION_DIR / referenced).exists(), referenced


def test_chrome_manifest_pinned_id():
    manifest = json.loads((EXTENSION_DIR / "manifest.json").read_text())
    assert manifest["background"]["service_worker"] == "background.js"
    assert manifest["key"]  # pinned ID; see extension/README.md


def test_firefox_manifest():
    manifest = json.loads(
        (EXTENSION_DIR / "manifest.firefox.json").read_text()
    )
    assert manifest["background"]["scripts"] == [
        "rules.js", "media_rules.js", "background.js"
    ]
    gecko_id = manifest["browser_specific_settings"]["gecko"]["id"]
    assert gecko_id == "novafetch@novafetch.local"


def test_installer_writes_manifests(tmp_path):
    sys.path.insert(0, str(PROJECT_ROOT / "scripts"))
    try:
        import install_native_host as installer
    finally:
        sys.path.pop(0)
    written = installer.install(
        ["chrome", "firefox"], home=tmp_path, python="/usr/bin/python3"
    )
    assert written
    by_browser = {}
    for path in written:
        data = json.loads(path.read_text())
        assert data["name"] == "com.novafetch.host"
        assert data["type"] == "stdio"
        launcher = Path(data["path"])
        assert launcher.exists()
        if "allowed_origins" in data:
            by_browser["chrome"] = data
            assert data["allowed_origins"] == [
                "chrome-extension://"
                f"{installer.DEFAULT_CHROME_EXTENSION_ID}/"
            ]
        else:
            by_browser["firefox"] = data
            assert data["allowed_extensions"] == [
                "novafetch@novafetch.local"
            ]
    assert set(by_browser) == {"chrome", "firefox"}
    removed = installer.uninstall(["chrome", "firefox"], home=tmp_path)
    assert removed
    assert all(not p.exists() for p in written)


# ---------------------------------------------------------------------------
# Settings + GUI capture paths
# ---------------------------------------------------------------------------

def test_browser_settings_round_trip(tmp_path):
    store = SettingsStore(tmp_path / "settings.json")
    settings = AppSettings(
        browser_capture_enabled=False,
        browser_capture_extensions=["ZIP", ".Mp4", "zip"],
        browser_capture_min_size_kb=512,
        browser_ignore_domains=["Example.COM"],
        browser_on_capture="queue",
        browser_launch_on_capture=True,
    )
    store.save(settings)
    loaded = store.load()
    assert loaded.browser_capture_enabled is False
    assert loaded.browser_capture_extensions == ["zip", "mp4"]
    assert loaded.browser_capture_min_size_kb == 512
    assert loaded.browser_ignore_domains == ["example.com"]
    assert loaded.browser_on_capture == "queue"
    assert loaded.browser_launch_on_capture is True
    assert loaded.capture_rules_dict() == {
        "enabled": False,
        "extensions": ["zip", "mp4"],
        "minSizeBytes": 512 * 1024,
        "ignoreDomains": ["example.com"],
    }
    # Invalid on-capture value degrades to dialog.
    assert AppSettings(browser_on_capture="explode").browser_on_capture == (
        "dialog"
    )


@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def _make_window(tmp_path, settings):
    from novafetch.ui.main_window import MainWindow

    store = DownloadStore(tmp_path / "novafetch.db")
    return MainWindow(
        settings=settings,
        settings_store=SettingsStore(tmp_path / "settings.json"),
        store=store,
        app_data=tmp_path,
    )


def test_gui_capture_queue_and_autostart_modes(qapp, tmp_path):
    settings = AppSettings(
        download_dir=str(tmp_path / "dl"), browser_on_capture="queue"
    )
    window = _make_window(tmp_path, settings)
    try:
        reply = window._api_on_download(
            CaptureRequest(
                url="https://example.com/movie.mp4",
                filename="movie.mp4", cookies={"s": "1"},
            )
        )
        assert reply["action"] == "queue" and reply["id"] is not None
        managed = window.manager.get(reply["id"])
        assert managed is not None and managed.state.value == "queued"
        assert managed.dest_dir == tmp_path / "dl" / "Videos"

        settings.browser_on_capture = "autostart"
        reply = window._api_on_download(
            CaptureRequest(url="https://example.com/f.zip",
                           autostart=False)
        )
        assert reply["action"] == "queue"  # explicit override wins
    finally:
        window.local_api.stop()
        window.manager.close()


def test_gui_capture_dialog_mode_emits_signal(qapp, tmp_path):
    settings = AppSettings(browser_on_capture="dialog")
    window = _make_window(tmp_path, settings)
    try:
        seen: list[CaptureRequest] = []
        # Replace the real handler (it opens a modal Add dialog).
        window.bridge.capture_received.disconnect(window._on_capture)
        window.bridge.capture_received.connect(seen.append)
        reply = window._api_on_download(
            CaptureRequest(url="https://example.com/f.zip")
        )
        assert reply == {"action": "dialog", "id": None}
        qapp.processEvents()
        assert len(seen) == 1
        assert window.manager.list() == []  # nothing added before confirm
    finally:
        window.local_api.stop()
        window.manager.close()


def test_settings_dialog_browser_section(qapp, tmp_path):
    from novafetch.ui.dialogs import SettingsDialog

    settings = AppSettings()
    dialog = SettingsDialog(settings)
    dialog.browser_capture_check.setChecked(False)
    dialog.browser_extensions_edit.setText("zip, mp4")
    dialog.browser_min_size_spin.setValue(256)
    dialog.browser_ignore_edit.setText("example.com")
    dialog.browser_on_capture_combo.setCurrentIndex(1)  # autostart
    dialog.browser_launch_check.setChecked(True)
    dialog.apply_to(settings)
    assert settings.browser_capture_enabled is False
    assert settings.browser_capture_extensions == ["zip", "mp4"]
    assert settings.browser_capture_min_size_kb == 256
    assert settings.browser_ignore_domains == ["example.com"]
    assert settings.browser_on_capture == "autostart"
    assert settings.browser_launch_on_capture is True
    dialog.close()


def test_add_dialog_carries_capture_auth(qapp, tmp_path):
    from novafetch.ui.dialogs import AddDownloadDialog

    dialog = AddDownloadDialog(
        AppSettings(download_dir=str(tmp_path)),
        initial_url="https://example.com/dl?id=1",
        initial_filename="real-name.zip",
        headers={"Referer": "https://example.com/"},
        cookies={"session": "abc"},
    )
    assert dialog.filename_edit.text() == "real-name.zip"
    spec = dialog.build_spec()
    assert spec.headers == {"Referer": "https://example.com/"}
    assert spec.cookies == {"session": "abc"}
    dialog.close()
