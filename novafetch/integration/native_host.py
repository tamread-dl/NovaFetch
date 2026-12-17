"""Browser native-messaging host: extension ⇄ NovaFetch app.

Chrome/Edge/Firefox launch this process (via the host manifest the
installer writes) and speak length-prefixed JSON over stdio: a 4-byte
little-endian length, then that many bytes of UTF-8 JSON, both ways.

Message types from the extension:

- ``{"type": "ping"}`` → ``{"ok": true, "appRunning": bool,
  "capture": {...rules...}}``. The extension adopts the app's capture
  rules from here, so app settings are authoritative while the app
  (or at least this host) can read them.
- ``{"type": "status"}`` → same as ping, plus version.
- ``{"type": "download", "url": ..., "filename": ..., "referrer":
  ..., "cookies": {...}, "userAgent": ..., "source": ...}`` →
  ``{"ok": true, "action": "dialog"|"autostart"|"queue"|"queued-
  offline", "id": <id or null>}`` or ``{"ok": false, "error": ...}``.
  The extension only cancels the browser's own download after an
  ``ok`` reply — that ordering is the fail-open guarantee.
- ``{"type": "show"}`` → bring the GUI forward (launching it if the
  launch-on-capture setting allows, else report not running).
- ``{"type": "media", "streams": [{url, kind, ...}], "pageUrl": ...,
  "pageTitle": ..., "cookies": {...}, ...}`` (Stage 7) → detected
  media streams from a tab. Forwarded to the GUI media dialog when
  running; when closed, queued in ``pending_media_requests``
  (cookies stripped) so the dialog opens on next launch.

Routing: if the GUI is running (discovery file + /status probe), the
download is forwarded over the localhost API and cookies/referrer/UA
reach that download's spec in memory. If the GUI is closed, the
download is queued directly into SQLite (state ``queued``; it shows
in the list on next launch and starts when the user/scheduler starts
it — cookies are *not* persisted, per the Stage 3 credential policy,
so an offline-queued download that needed auth may need a retry from
the browser). With ``browser_launch_on_capture`` enabled, the GUI is
launched instead and the capture is retried over the API for a few
seconds before falling back to the offline queue.

Trust boundary: the browser only starts this host for the extension
IDs in the host manifest, but payloads are still treated as
untrusted — size-capped framing, field validation via
:func:`parse_capture_payload`, http/https only, nothing executed.
"""

from __future__ import annotations

import json
import logging
import struct
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import BinaryIO

from ..engine.filenames import filename_from_url, sanitize_filename
from ..engine.models import DownloadState
from ..services.categories import detect_category
from ..storage.db import DownloadStore, app_data_dir
from ..storage.settings import AppSettings, SettingsStore
from .local_api import (
    CaptureRequest,
    MediaCaptureRequest,
    PayloadError,
    discovery_path,
    parse_capture_payload,
    parse_media_payload,
    probe_instance,
    read_discovery,
    send_download,
    send_media,
    send_show,
)

logger = logging.getLogger(__name__)

HOST_NAME = "com.novafetch.host"
#: Chrome allows 64 MiB extension→host; we need nowhere near that.
MAX_MESSAGE_BYTES = 1024 * 1024
_LENGTH = struct.Struct("<I")


# ---------------------------------------------------------------------------
# Framing
# ---------------------------------------------------------------------------


def read_message(stream: BinaryIO) -> dict | None:
    """Read one length-prefixed JSON message; None on clean EOF.

    Raises ValueError on a malformed/oversized frame — the caller
    replies with an error and stops, since the stream can't be
    resynchronised after a framing error.
    """
    header = stream.read(_LENGTH.size)
    if not header:
        return None
    if len(header) < _LENGTH.size:
        raise ValueError("truncated message header")
    (length,) = _LENGTH.unpack(header)
    if length > MAX_MESSAGE_BYTES:
        raise ValueError(f"message too large: {length} bytes")
    body = stream.read(length)
    if len(body) < length:
        raise ValueError("truncated message body")
    try:
        message = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"invalid JSON message: {exc}") from exc
    if not isinstance(message, dict):
        raise ValueError("message must be a JSON object")
    return message


def write_message(stream: BinaryIO, message: dict) -> None:
    body = json.dumps(message).encode("utf-8")
    stream.write(_LENGTH.pack(len(body)) + body)
    stream.flush()


# ---------------------------------------------------------------------------
# Host logic
# ---------------------------------------------------------------------------

Launcher = Callable[[], None]


def _default_launcher() -> None:
    """Launch the GUI detached (packaged build: the app executable)."""
    kwargs: dict = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    if sys.platform == "win32":
        kwargs["creationflags"] = (
            subprocess.DETACHED_PROCESS  # type: ignore[attr-defined]
            | subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]
        )
    else:
        kwargs["start_new_session"] = True
    subprocess.Popen(
        [sys.executable, "-m", "novafetch", "gui"], **kwargs
    )


class NativeHost:
    """Dispatch extension messages; injectable paths/launcher for tests."""

    def __init__(
        self,
        *,
        app_data: Path | None = None,
        launcher: Launcher | None = None,
        launch_wait_seconds: float = 10.0,
    ) -> None:
        self._app_data = app_data or app_data_dir()
        self._launcher = launcher or _default_launcher
        self._launch_wait = launch_wait_seconds

    # -- settings / status ---------------------------------------------------

    def _settings(self) -> AppSettings:
        return SettingsStore(self._app_data / "settings.json").load()

    def _running_instance(self):
        info = read_discovery(discovery_path(self._app_data))
        status = probe_instance(info)
        return (info, status) if status is not None else (None, None)

    def handle(self, message: dict) -> dict:
        """Handle one extension message; always returns a reply dict."""
        kind = message.get("type")
        try:
            if kind in ("ping", "status"):
                return self._status_reply()
            if kind == "download":
                return self._download(message)
            if kind == "media":
                return self._media(message)
            if kind == "show":
                return self._show()
            return {"ok": False, "error": f"unknown message type {kind!r}"}
        except PayloadError as exc:
            return {"ok": False, "error": str(exc)}
        except Exception:
            logger.exception("native host failed handling %r", kind)
            return {"ok": False, "error": "native host error"}

    def _status_reply(self) -> dict:
        from .. import __version__

        _info, status = self._running_instance()
        return {
            "ok": True,
            "app": "novafetch",
            "version": __version__,
            "appRunning": status is not None,
            "capture": self._settings().capture_rules_dict(),
        }

    # -- download routing ------------------------------------------------------

    def _download(self, message: dict) -> dict:
        capture = parse_capture_payload(message)
        settings = self._settings()
        info, status = self._running_instance()
        if info is not None:
            result = send_download(info, capture)
            if result is not None and result.get("ok"):
                return {
                    "ok": True,
                    "action": result.get("action", "queue"),
                    "id": result.get("id"),
                }
            # App died between probe and send: fall through to queue.
            logger.warning("GUI vanished mid-capture; queueing offline")
        if settings.browser_launch_on_capture:
            result = self._launch_and_send(capture)
            if result is not None:
                return result
        download_id = self._queue_offline(capture, settings)
        return {"ok": True, "action": "queued-offline", "id": download_id}

    def _launch_and_send(self, capture: CaptureRequest) -> dict | None:
        try:
            self._launcher()
        except Exception:
            logger.exception("failed to launch GUI on capture")
            return None
        deadline = time.monotonic() + self._launch_wait
        while time.monotonic() < deadline:
            info, status = self._running_instance()
            if info is not None:
                result = send_download(info, capture)
                if result is not None and result.get("ok"):
                    return {
                        "ok": True,
                        "action": result.get("action", "queue"),
                        "id": result.get("id"),
                    }
                return None  # up but refused; queue offline instead
            time.sleep(0.25)
        logger.warning("GUI did not come up within %.0fs", self._launch_wait)
        return None

    def _queue_offline(
        self, capture: CaptureRequest, settings: AppSettings
    ) -> int:
        """Insert a queued record directly into SQLite (app closed).

        Mirrors DownloadManager.add()'s record shape so restore()
        picks it up unchanged. Cookies/referrer/UA are dropped here —
        never persisted (Stage 3 credential policy).
        """
        filename = sanitize_filename(
            capture.filename or filename_from_url(capture.url)
        )
        category = detect_category(filename)
        dest_dir = settings.folder_for_category(category)
        dest_dir.mkdir(parents=True, exist_ok=True)
        final_path = dest_dir / filename
        store = DownloadStore(self._app_data / "novafetch.db")
        try:
            return store.create_download(
                url=capture.url,
                filename=filename,
                dest_dir=str(dest_dir.resolve()),
                part_path=final_path.with_name(filename + ".part"),
                final_path=final_path,
                connections=settings.default_connections,
                filename_explicit=capture.filename is not None,
                state=DownloadState.QUEUED,
            )
        finally:
            store.close()

    def _media(self, message: dict) -> dict:
        capture = parse_media_payload(message)
        settings = self._settings()
        info, _status = self._running_instance()
        if info is not None:
            result = send_media(info, capture)
            if result is not None and result.get("ok"):
                return {
                    "ok": True,
                    "action": result.get("action", "dialog"),
                    "id": result.get("id"),
                }
            logger.warning("GUI vanished mid-media-capture; queueing")
        if settings.browser_launch_on_capture:
            result = self._launch_and_send_media(capture)
            if result is not None:
                return result
        request_id = self._queue_media_offline(capture)
        return {"ok": True, "action": "queued-offline", "id": request_id}

    def _launch_and_send_media(
        self, capture: MediaCaptureRequest
    ) -> dict | None:
        try:
            self._launcher()
        except Exception:
            logger.exception("failed to launch GUI on media capture")
            return None
        deadline = time.monotonic() + self._launch_wait
        while time.monotonic() < deadline:
            info, _status = self._running_instance()
            if info is not None:
                result = send_media(info, capture)
                if result is not None and result.get("ok"):
                    return {
                        "ok": True,
                        "action": result.get("action", "dialog"),
                        "id": result.get("id"),
                    }
                return None
            time.sleep(0.25)
        logger.warning("GUI did not come up within %.0fs", self._launch_wait)
        return None

    def _queue_media_offline(self, capture: MediaCaptureRequest) -> int:
        """Queue a media request for the next GUI launch.

        Cookies/UA are stripped before persisting (Stage 3 credential
        policy); the media dialog opens from this on next launch.
        """
        store = DownloadStore(self._app_data / "novafetch.db")
        try:
            return store.create_pending_media(
                json.dumps(capture.to_persisted_dict())
            )
        finally:
            store.close()

    def _show(self) -> dict:
        info, status = self._running_instance()
        if info is not None and send_show(info) is not None:
            return {"ok": True, "appRunning": True}
        if self._settings().browser_launch_on_capture:
            try:
                self._launcher()
                return {"ok": True, "appRunning": False, "launched": True}
            except Exception:
                logger.exception("failed to launch GUI on show")
        return {"ok": False, "appRunning": False,
                "error": "NovaFetch is not running"}


def serve(
    stdin: BinaryIO | None = None,
    stdout: BinaryIO | None = None,
    *,
    host: NativeHost | None = None,
) -> int:
    """Native-messaging main loop: framed JSON in, framed JSON out."""
    stdin = stdin if stdin is not None else sys.stdin.buffer
    stdout = stdout if stdout is not None else sys.stdout.buffer
    host = host or NativeHost()
    while True:
        try:
            message = read_message(stdin)
        except ValueError as exc:
            # Framing is unrecoverable; report and exit so the browser
            # can restart the host on the next message.
            try:
                write_message(stdout, {"ok": False, "error": str(exc)})
            except OSError:
                pass
            return 1
        if message is None:
            return 0
        write_message(stdout, host.handle(message))


def main() -> int:
    # stdout is the protocol channel — logs must go to stderr/file.
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    return serve()


if __name__ == "__main__":
    raise SystemExit(main())
