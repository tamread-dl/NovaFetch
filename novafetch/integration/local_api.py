"""Localhost API between the browser native host and the running GUI.

Security model
--------------
- Bound to **127.0.0.1 only** (never 0.0.0.0): nothing off-machine can
  reach it, and the bind address is asserted in tests.
- Every request needs the per-install random token in the
  ``X-NovaFetch-Token`` header, compared in constant time. The token
  lives in a discovery file in the app-data dir (mode 0600 where the
  OS supports it), so only processes running as the user can read it.
  This stops other local users and, importantly, drive-by web pages:
  a malicious site POSTing to 127.0.0.1 doesn't know the token (and
  the custom header forces a CORS preflight we never approve).
- Payloads are size-capped and rate-limited; the download payload is
  validated field by field (http/https only, bounded strings, bounded
  cookie count). Nothing from the payload is ever executed.
- Cookies/referrer/User-Agent travel in memory into that one
  download's spec and are **never persisted** (Stage 3 policy).

The server is stdlib ``ThreadingHTTPServer`` on its own thread: the
traffic is a handful of tiny JSON messages, so an async server would
add a second event loop to integrate with Qt for no benefit. The
``on_download`` / ``on_show`` callbacks fire on HTTP handler threads;
the GUI marshals them to its thread via Qt signals (same pattern as
the manager bridge). Headless callers must do their own marshalling.

Single instance: the GUI writes the discovery file on startup. A
second launch reads it, probes ``GET /status``; a live answer means
"forward the URL (or just /show) and exit". A dead port means the
file is stale (crash/kill) and the new instance takes over cleanly.
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import secrets
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from ..engine.downloader import validate_url
from ..engine.models import InvalidURLError
from ..storage.db import app_data_dir

logger = logging.getLogger(__name__)

TOKEN_HEADER = "X-NovaFetch-Token"
MAX_PAYLOAD_BYTES = 256 * 1024
MAX_COOKIES = 200
MAX_FIELD_CHARS = 8192
#: Simple sliding-window rate limit: generous for a human clicking
#: download links, hostile to a local process spraying requests.
RATE_LIMIT_REQUESTS = 60
RATE_LIMIT_WINDOW_SECONDS = 10.0

DISCOVERY_FILENAME = "instance.json"


# ---------------------------------------------------------------------------
# Capture payload
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CaptureRequest:
    """One download handed over by the browser (validated)."""

    url: str
    filename: str | None = None
    referrer: str | None = None
    cookies: dict[str, str] = field(default_factory=dict)
    user_agent: str | None = None
    #: Explicit per-request start override from the extension popup /
    #: context menu. None = use the app's browser_on_capture setting.
    autostart: bool | None = None
    #: "capture" (automatic) or "context-menu" (explicit user click).
    source: str = "capture"

    def headers(self) -> dict[str, str]:
        """Referrer/User-Agent as request headers for this download."""
        headers: dict[str, str] = {}
        if self.referrer:
            headers["Referer"] = self.referrer
        if self.user_agent:
            headers["User-Agent"] = self.user_agent
        return headers

    def to_dict(self) -> dict:
        return {
            "url": self.url,
            "filename": self.filename,
            "referrer": self.referrer,
            "cookies": dict(self.cookies),
            "userAgent": self.user_agent,
            "autostart": self.autostart,
            "source": self.source,
        }


class PayloadError(ValueError):
    """The capture payload failed validation."""


def _clean_optional_str(value: object, field_name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise PayloadError(f"{field_name} must be a string")
    value = value.strip()
    if len(value) > MAX_FIELD_CHARS:
        raise PayloadError(f"{field_name} is too long")
    # Header injection guard: these values end up in HTTP headers.
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise PayloadError(f"{field_name} contains control characters")
    return value or None


def parse_capture_payload(data: object) -> CaptureRequest:
    """Validate an untrusted JSON payload into a CaptureRequest."""
    if not isinstance(data, dict):
        raise PayloadError("payload must be a JSON object")
    url = _clean_optional_str(data.get("url"), "url")
    if not url:
        raise PayloadError("url is required")
    try:
        validate_url(url)
    except (InvalidURLError, NotImplementedError) as exc:
        raise PayloadError(str(exc)) from exc

    raw_cookies = data.get("cookies") or {}
    if not isinstance(raw_cookies, dict):
        raise PayloadError("cookies must be an object")
    if len(raw_cookies) > MAX_COOKIES:
        raise PayloadError("too many cookies")
    cookies: dict[str, str] = {}
    for name, value in raw_cookies.items():
        clean_name = _clean_optional_str(str(name), "cookie name")
        clean_value = _clean_optional_str(str(value), "cookie value")
        if clean_name and clean_value is not None:
            cookies[clean_name] = clean_value

    autostart = data.get("autostart")
    if autostart is not None and not isinstance(autostart, bool):
        raise PayloadError("autostart must be a boolean")
    source = _clean_optional_str(data.get("source"), "source") or "capture"
    if source not in ("capture", "context-menu", "single-instance"):
        source = "capture"

    return CaptureRequest(
        url=url,
        filename=_clean_optional_str(data.get("filename"), "filename"),
        referrer=_clean_optional_str(data.get("referrer"), "referrer"),
        cookies=cookies,
        user_agent=_clean_optional_str(
            data.get("userAgent"), "userAgent"
        ),
        autostart=autostart,
        source=source,
    )


# ---------------------------------------------------------------------------
# Media capture payload (Stage 7)
# ---------------------------------------------------------------------------

MAX_MEDIA_STREAMS = 50
_MEDIA_KINDS = ("direct", "hls", "dash", "segment_stream")


@dataclass(frozen=True)
class MediaStreamRef:
    """One detected stream handed over by the extension."""

    url: str
    kind: str = "unknown"
    label: str | None = None
    mime: str | None = None
    itag: str | None = None
    quality_hint: str | None = None

    def to_dict(self) -> dict:
        return {
            "url": self.url,
            "kind": self.kind,
            "label": self.label,
            "mime": self.mime,
            "itag": self.itag,
            "qualityHint": self.quality_hint,
        }


@dataclass(frozen=True)
class MediaCaptureRequest:
    """Detected media streams from one tab (validated).

    Cookies/referrer/UA travel in memory to the media dialog/spec
    and are never persisted; the offline-queue form
    (:meth:`to_persisted_dict`) drops them.
    """

    streams: tuple[MediaStreamRef, ...]
    page_url: str | None = None
    page_title: str | None = None
    referrer: str | None = None
    cookies: dict[str, str] = field(default_factory=dict)
    user_agent: str | None = None
    source: str = "media-button"

    def headers(self) -> dict[str, str]:
        headers: dict[str, str] = {}
        referrer = self.referrer or self.page_url
        if referrer:
            headers["Referer"] = referrer
        if self.user_agent:
            headers["User-Agent"] = self.user_agent
        return headers

    def preferred_stream(self) -> MediaStreamRef:
        """Best single stream for queue/autostart without a dialog.

        Manifests (HLS/DASH) win — they carry every quality — then
        segment-streams, then direct files.
        """
        rank = {"hls": 0, "dash": 0, "segment_stream": 1, "direct": 2}
        return min(
            self.streams, key=lambda stream: rank.get(stream.kind, 3)
        )

    def to_dict(self) -> dict:
        return {
            "streams": [stream.to_dict() for stream in self.streams],
            "pageUrl": self.page_url,
            "pageTitle": self.page_title,
            "referrer": self.referrer,
            "cookies": dict(self.cookies),
            "userAgent": self.user_agent,
            "source": self.source,
        }

    def to_persisted_dict(self) -> dict:
        """Offline-queue form: no cookies, no UA (credential policy)."""
        data = self.to_dict()
        data["cookies"] = {}
        data["userAgent"] = None
        return data


def parse_media_payload(data: object) -> MediaCaptureRequest:
    """Validate an untrusted media-capture JSON payload."""
    if not isinstance(data, dict):
        raise PayloadError("payload must be a JSON object")
    raw_streams = data.get("streams")
    if not isinstance(raw_streams, list) or not raw_streams:
        raise PayloadError("streams must be a non-empty list")
    if len(raw_streams) > MAX_MEDIA_STREAMS:
        raise PayloadError("too many streams")
    streams: list[MediaStreamRef] = []
    seen: set[str] = set()
    for raw in raw_streams:
        if not isinstance(raw, dict):
            raise PayloadError("each stream must be an object")
        url = _clean_optional_str(raw.get("url"), "stream url")
        if not url:
            raise PayloadError("stream url is required")
        try:
            validate_url(url)
        except (InvalidURLError, NotImplementedError) as exc:
            raise PayloadError(str(exc)) from exc
        if url in seen:
            continue
        seen.add(url)
        kind = _clean_optional_str(raw.get("kind"), "stream kind") or "unknown"
        if kind not in _MEDIA_KINDS:
            kind = "unknown"
        streams.append(
            MediaStreamRef(
                url=url,
                kind=kind,
                label=_clean_optional_str(raw.get("label"), "stream label"),
                mime=_clean_optional_str(raw.get("mime"), "stream mime"),
                itag=_clean_optional_str(raw.get("itag"), "stream itag"),
                quality_hint=_clean_optional_str(
                    raw.get("qualityHint"), "stream qualityHint"
                ),
            )
        )
    if not streams:
        raise PayloadError("no valid streams")
    raw_cookies = data.get("cookies") or {}
    if not isinstance(raw_cookies, dict):
        raise PayloadError("cookies must be an object")
    if len(raw_cookies) > MAX_COOKIES:
        raise PayloadError("too many cookies")
    cookies: dict[str, str] = {}
    for name, value in raw_cookies.items():
        clean_name = _clean_optional_str(str(name), "cookie name")
        clean_value = _clean_optional_str(str(value), "cookie value")
        if clean_name and clean_value is not None:
            cookies[clean_name] = clean_value
    source = _clean_optional_str(data.get("source"), "source") or "media-button"
    if source not in ("media-button", "popup", "context-menu"):
        source = "media-button"
    return MediaCaptureRequest(
        streams=tuple(streams),
        page_url=_clean_optional_str(data.get("pageUrl"), "pageUrl"),
        page_title=_clean_optional_str(data.get("pageTitle"), "pageTitle"),
        referrer=_clean_optional_str(data.get("referrer"), "referrer"),
        cookies=cookies,
        user_agent=_clean_optional_str(data.get("userAgent"), "userAgent"),
        source=source,
    )


# ---------------------------------------------------------------------------
# Discovery file
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DiscoveryInfo:
    port: int
    token: str
    pid: int

    def to_dict(self) -> dict:
        return {"port": self.port, "token": self.token, "pid": self.pid}


def discovery_path(app_data: Path | None = None) -> Path:
    return (app_data or app_data_dir()) / DISCOVERY_FILENAME


def write_discovery(info: DiscoveryInfo, path: Path | None = None) -> Path:
    """Write the discovery file atomically, owner-only where possible."""
    path = path or discovery_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(info.to_dict()) + "\n", encoding="utf-8")
    if os.name != "nt":
        os.chmod(tmp, 0o600)
    tmp.replace(path)
    if os.name != "nt":
        os.chmod(path, 0o600)
    return path


def read_discovery(path: Path | None = None) -> DiscoveryInfo | None:
    path = path or discovery_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return DiscoveryInfo(
            port=int(data["port"]),
            token=str(data["token"]),
            pid=int(data.get("pid") or 0),
        )
    except (OSError, ValueError, KeyError, TypeError):
        return None


def remove_discovery(
    info: DiscoveryInfo | None, path: Path | None = None
) -> None:
    """Remove the discovery file, but only if it's still ours.

    A newer instance may have taken over (stale-file takeover); the
    old instance exiting late must not delete the new one's file.
    Token comparison identifies ownership.
    """
    path = path or discovery_path()
    current = read_discovery(path)
    if current is None:
        return
    if info is not None and not hmac.compare_digest(
        current.token, info.token
    ):
        return
    try:
        path.unlink()
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Client helpers (native host / second GUI launch)
# ---------------------------------------------------------------------------


def _api_request(
    info: DiscoveryInfo,
    method: str,
    route: str,
    payload: dict | None = None,
    *,
    timeout: float = 3.0,
) -> dict | None:
    """One API call; returns parsed JSON or None if unreachable/failed."""
    body = (
        json.dumps(payload).encode("utf-8") if payload is not None else None
    )
    request = urllib.request.Request(
        f"http://127.0.0.1:{info.port}{route}",
        data=body,
        method=method,
        headers={
            TOKEN_HEADER: info.token,
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except (OSError, ValueError, urllib.error.URLError):
        return None


def probe_instance(
    info: DiscoveryInfo | None, *, timeout: float = 1.5
) -> dict | None:
    """GET /status; None means no live instance (stale file / closed)."""
    if info is None:
        return None
    result = _api_request(info, "GET", "/status", timeout=timeout)
    if result is not None and result.get("app") == "novafetch":
        return result
    return None


def send_download(
    info: DiscoveryInfo, capture: CaptureRequest, *, timeout: float = 5.0
) -> dict | None:
    return _api_request(
        info, "POST", "/download", capture.to_dict(), timeout=timeout
    )


def send_media(
    info: DiscoveryInfo, capture: MediaCaptureRequest, *, timeout: float = 5.0
) -> dict | None:
    return _api_request(
        info, "POST", "/media", capture.to_dict(), timeout=timeout
    )


def send_show(info: DiscoveryInfo, *, timeout: float = 3.0) -> dict | None:
    return _api_request(info, "POST", "/show", {}, timeout=timeout)


def forward_to_running_instance(
    *,
    url: str | None = None,
    app_data: Path | None = None,
) -> bool:
    """Single-instance check for GUI launch.

    Returns True when a live instance accepted the forward (caller
    should exit). False means no live instance — the caller becomes
    the instance, taking over any stale discovery file.
    """
    info = read_discovery(discovery_path(app_data))
    if probe_instance(info) is None:
        return False
    assert info is not None
    if url:
        try:
            capture = parse_capture_payload(
                {"url": url, "source": "single-instance"}
            )
        except PayloadError:
            return send_show(info) is not None
        return send_download(info, capture) is not None
    return send_show(info) is not None


# ---------------------------------------------------------------------------
# Server
# ---------------------------------------------------------------------------

DownloadCallback = Callable[[CaptureRequest], dict]
MediaCallback = Callable[[MediaCaptureRequest], dict]
ShowCallback = Callable[[], None]
StatusCallback = Callable[[], dict]


class _RateLimiter:
    """Sliding-window request counter (all routes share one budget)."""

    def __init__(
        self,
        limit: int = RATE_LIMIT_REQUESTS,
        window: float = RATE_LIMIT_WINDOW_SECONDS,
    ) -> None:
        self._limit = limit
        self._window = window
        self._hits: list[float] = []
        self._lock = threading.Lock()

    def allow(self) -> bool:
        now = time.monotonic()
        with self._lock:
            self._hits = [t for t in self._hits if now - t < self._window]
            if len(self._hits) >= self._limit:
                return False
            self._hits.append(now)
            return True


class LocalApiServer:
    """Token-authenticated 127.0.0.1 HTTP API for browser captures.

    ``on_download(capture) -> dict`` is called on a handler thread and
    its return value is sent back as JSON (e.g. ``{"ok": True,
    "id": 12, "action": "dialog"}``). ``status_extra()`` merges extra
    fields into GET /status (the GUI reports capture settings there,
    which the extension adopts).
    """

    def __init__(
        self,
        on_download: DownloadCallback,
        *,
        on_media: MediaCallback | None = None,
        on_show: ShowCallback | None = None,
        status_extra: StatusCallback | None = None,
        app_data: Path | None = None,
        token: str | None = None,
    ) -> None:
        self._on_download = on_download
        self._on_media = on_media
        self._on_show = on_show
        self._status_extra = status_extra
        self._app_data = app_data
        self.token = token or secrets.token_urlsafe(32)
        self._rate_limiter = _RateLimiter()
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._discovery: DiscoveryInfo | None = None

    @property
    def port(self) -> int:
        assert self._httpd is not None, "server not started"
        return int(self._httpd.server_address[1])

    @property
    def bind_address(self) -> tuple[str, int]:
        assert self._httpd is not None, "server not started"
        host, port = self._httpd.server_address[:2]
        return str(host), int(port)

    def start(self) -> DiscoveryInfo:
        """Bind 127.0.0.1 on an ephemeral port; write discovery file."""
        if self._httpd is not None:
            assert self._discovery is not None
            return self._discovery
        handler = self._make_handler()
        # Loopback only — see module docstring security model.
        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self._httpd.daemon_threads = True
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            name="novafetch-local-api",
            daemon=True,
        )
        self._thread.start()
        self._discovery = DiscoveryInfo(
            port=self.port, token=self.token, pid=os.getpid()
        )
        write_discovery(
            self._discovery, discovery_path(self._app_data)
        )
        logger.info("Local API listening on 127.0.0.1:%d", self.port)
        return self._discovery

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None
        remove_discovery(self._discovery, discovery_path(self._app_data))
        self._discovery = None

    # -- HTTP handling ------------------------------------------------------

    def _make_handler(self) -> type[BaseHTTPRequestHandler]:
        server = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: object) -> None:
                logger.debug("local-api %s", args[0] % args[1:])

            def do_GET(self) -> None:  # noqa: N802 (stdlib name)
                self._dispatch()

            def do_POST(self) -> None:  # noqa: N802 (stdlib name)
                self._dispatch()

            def _dispatch(self) -> None:
                if not server._rate_limiter.allow():
                    return self._reply(429, {"error": "rate limited"})
                token = self.headers.get(TOKEN_HEADER, "")
                if not hmac.compare_digest(token, server.token):
                    return self._reply(401, {"error": "bad token"})
                route = self.path.split("?", 1)[0]
                if self.command == "GET" and route == "/status":
                    body: dict = {
                        "app": "novafetch",
                        "version": _app_version(),
                        "pid": os.getpid(),
                    }
                    if server._status_extra is not None:
                        try:
                            body.update(server._status_extra())
                        except Exception:
                            logger.exception("status_extra failed")
                    return self._reply(200, body)
                if self.command == "POST" and route == "/show":
                    self._read_body()  # drain (may be empty)
                    if server._on_show is not None:
                        try:
                            server._on_show()
                        except Exception:
                            logger.exception("on_show failed")
                    return self._reply(200, {"ok": True})
                if self.command == "POST" and route == "/download":
                    raw = self._read_body()
                    if raw is None:
                        return  # error reply already sent
                    try:
                        capture = parse_capture_payload(
                            json.loads(raw.decode("utf-8"))
                        )
                    except (ValueError, PayloadError) as exc:
                        return self._reply(400, {"error": str(exc)})
                    try:
                        result = server._on_download(capture)
                    except Exception:
                        logger.exception("on_download failed")
                        return self._reply(
                            500, {"error": "app failed to accept download"}
                        )
                    return self._reply(200, {"ok": True, **result})
                if self.command == "POST" and route == "/media":
                    raw = self._read_body()
                    if raw is None:
                        return
                    try:
                        media_capture = parse_media_payload(
                            json.loads(raw.decode("utf-8"))
                        )
                    except (ValueError, PayloadError) as exc:
                        return self._reply(400, {"error": str(exc)})
                    if server._on_media is None:
                        return self._reply(
                            501, {"error": "media capture not supported"}
                        )
                    try:
                        result = server._on_media(media_capture)
                    except Exception:
                        logger.exception("on_media failed")
                        return self._reply(
                            500, {"error": "app failed to accept media"}
                        )
                    return self._reply(200, {"ok": True, **result})
                return self._reply(404, {"error": "unknown route"})

            def _read_body(self) -> bytes | None:
                length = self.headers.get("Content-Length")
                try:
                    size = int(length) if length else 0
                except ValueError:
                    self._reply(400, {"error": "bad Content-Length"})
                    return None
                if size > MAX_PAYLOAD_BYTES:
                    self._reply(413, {"error": "payload too large"})
                    return None
                return self.rfile.read(size) if size else b""

            def _reply(self, status: int, body: dict) -> None:
                data = json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        return Handler


def _app_version() -> str:
    from .. import __version__

    return __version__
