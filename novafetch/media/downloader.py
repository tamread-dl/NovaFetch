"""Media download orchestration: HLS / DASH / direct / segment-stream.

Given a :class:`~novafetch.media.models.MediaSpec` (URL + optional
chosen variant/audio track), this downloads a complete media file:

- **Direct / segment-stream** URLs delegate to the Stage 1 engine
  (multi-connection, resume, revalidation) — they are single files.
  Segment-stream (videoplayback-style) URLs first go through
  :func:`~novafetch.media.detect.normalize_segment_stream_url`:
  ``range=``/``sq=`` slicing parameters are stripped only when the
  signature (``sparams``) does not cover them; otherwise the URL is
  downloaded as-is, best-effort, and named from its ``mime=`` hint.
  This path is inherently best-effort — signed URLs expire and some
  servers only ever serve slices. HLS/DASH/direct are the solid
  paths.
- **HLS / DASH** manifests are parsed (``hls.py`` / ``dash.py``;
  DRM and live streams are refused there), the chosen variant (and
  separate audio track, when the format splits them) becomes a list
  of segment tasks, and segments download in parallel with the same
  discipline as the engine: httpx streaming, the shared
  :class:`~novafetch.engine.retry.RetryPolicy`, the shared global
  rate limiter plus a per-download bucket, and the process-wide
  per-host connection cap.

Resume is at **segment granularity**: each finished segment is a
file under ``<dest>/.novafetch-media-<id>/`` and the completed list
plus plan metadata persist in SQLite (``media_progress`` JSON —
never headers/cookies). Pause/cancel/crash then resume re-fetches
only unfinished segments. A plan fingerprint (segment paths, not
signed query strings) guards against splicing two different
streams: if the plan changed, stale segments are discarded.

Completion concatenates init + segments per track into a ``.part``
file, fsyncs, and atomically renames (collision-safe), exactly like
the engine. Separate audio+video tracks are muxed with ffmpeg
(``-c copy``) when available — detected via ``shutil.which`` or the
settings path override, never bundled or downloaded. Without
ffmpeg both tracks are kept as ``name.video.ext`` /
``name.audio.ext`` and that is surfaced in the result note / UI.
The ffmpeg executor is injectable so tests never need a real ffmpeg.

AES-128 HLS decryption needs the optional ``cryptography`` package
(``pip install "novafetch[media]"``) because the stdlib has no AES;
without it an encrypted stream fails up front with a clear,
actionable error instead of downloading garbage.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import shutil
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

import httpx

from ..engine.downloader import Downloader, validate_url
from ..engine.filenames import (
    filename_from_url,
    resolve_collision,
    sanitize_filename,
)
from ..engine.hostlimit import (
    HostConnectionLimiter,
    default_host_limiter,
    host_key,
)
from ..engine.models import (
    DownloadResult,
    DownloadSpec,
    DownloadState,
    ProgressSnapshot,
)
from ..engine.ratelimit import TokenBucket
from ..engine.retry import RetryPolicy, is_retryable_status, parse_retry_after
from ..storage.db import DownloadStore
from .dash import DashManifest, parse_mpd
from .detect import (
    MediaKind,
    classify,
    extension_for_mime,
    normalize_segment_stream_url,
)
from .hls import (
    HlsMasterPlaylist,
    HlsMediaPlaylist,
    parse_media_playlist,
    parse_playlist,
)
from .models import (
    LiveStreamError,
    MediaError,
    MediaInfo,
    MediaSpec,
    MediaVariant,
    MissingMediaDependencyError,
)

logger = logging.getLogger(__name__)

from .. import __version__ as _APP_VERSION

USER_AGENT = f"NovaFetch/{_APP_VERSION}"
CHUNK_SIZE = 256 * 1024

ProgressCallback = Callable[[ProgressSnapshot], None]
#: Runs an ffmpeg argv, returns its exit code. Injectable for tests.
FfmpegExecutor = Callable[[list[str]], int]


def find_ffmpeg(override: str = "") -> str | None:
    """Locate ffmpeg: explicit override, else PATH. Never downloads."""
    if override:
        candidate = Path(override)
        if candidate.is_file():
            return str(candidate)
        return shutil.which(override)
    return shutil.which("ffmpeg")


def _default_ffmpeg_executor(argv: list[str]) -> int:
    completed = subprocess.run(
        argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        check=False,
    )
    return completed.returncode


def build_mux_command(
    ffmpeg: str, video: Path, audio: Path, output: Path
) -> list[str]:
    """ffmpeg argv for stream-copy muxing (no re-encode)."""
    return [
        ffmpeg, "-y",
        "-i", str(video),
        "-i", str(audio),
        "-c", "copy",
        "-movflags", "+faststart",
        str(output),
    ]


# ---------------------------------------------------------------------------
# Track plans
# ---------------------------------------------------------------------------


@dataclass
class _SegmentTask:
    url: str
    byte_range: tuple[int, int] | None = None  # (offset, length)
    duration: float | None = None
    key_uri: str | None = None
    iv: bytes | None = None


@dataclass
class _TrackPlan:
    role: str  # "combined" | "video" | "audio"
    extension: str
    segments: list[_SegmentTask]
    bandwidth: int | None = None
    duration: float | None = None

    @property
    def estimated_bytes(self) -> int | None:
        if self.bandwidth and self.duration:
            return int(self.bandwidth * self.duration / 8)
        return None


def _extension_from_segment_url(url: str, fallback: str) -> str:
    name = urlparse(url).path.rstrip("/").rsplit("/", 1)[-1]
    if "." in name:
        ext = name.rsplit(".", 1)[-1].lower()
        if ext in ("ts", "m4s", "mp4", "m4a", "aac", "mp3", "webm", "cmfv", "cmfa"):
            return {"m4s": "mp4", "cmfv": "mp4", "cmfa": "m4a"}.get(ext, ext)
    return fallback


def _hls_track(
    playlist: HlsMediaPlaylist,
    *,
    role: str,
    bandwidth: int | None,
) -> _TrackPlan:
    if playlist.is_live:
        raise LiveStreamError(
            "This is a live HLS stream (no end marker). NovaFetch "
            "downloads complete on-demand streams, not live ones."
        )
    segments: list[_SegmentTask] = []
    if playlist.map_uri:
        segments.append(
            _SegmentTask(
                url=playlist.map_uri, byte_range=playlist.map_byte_range
            )
        )
    for segment in playlist.segments:
        segments.append(
            _SegmentTask(
                url=segment.uri,
                byte_range=segment.byte_range,
                duration=segment.duration,
                key_uri=(
                    segment.key.uri
                    if segment.key and segment.key.is_encrypted
                    else None
                ),
                iv=segment.iv_for(),
            )
        )
    if playlist.map_uri:
        extension = "mp4" if role != "audio" else "m4a"
    elif segments:
        extension = _extension_from_segment_url(
            segments[0].url, "ts" if role != "audio" else "aac"
        )
    else:
        extension = "ts"
    if role == "audio" and extension == "mp4":
        extension = "m4a"
    return _TrackPlan(
        role=role,
        extension=extension,
        segments=segments,
        bandwidth=bandwidth,
        duration=playlist.total_duration or None,
    )


# ---------------------------------------------------------------------------
# Probing (media dialog quality list)
# ---------------------------------------------------------------------------


def _variant_label(
    *,
    height: int | None,
    width: int | None,
    bandwidth: int | None,
    codecs: str | None,
    fallback: str,
) -> str:
    bits: list[str] = []
    if width and height:
        bits.append(f"{width}×{height}")
    elif height:
        bits.append(f"{height}p")
    if bandwidth:
        bits.append(f"{bandwidth / 1_000_000:.1f} Mbps")
    if codecs:
        bits.append(codecs.split(",")[0].strip())
    return " · ".join(bits) if bits else fallback


async def _fetch_text(
    client: httpx.AsyncClient, url: str, headers: dict[str, str]
) -> tuple[str, str]:
    """GET a manifest; returns (text, final_url)."""
    response = await client.get(url, headers=headers)
    response.raise_for_status()
    return response.text, str(response.url)


def _hls_info(
    master: HlsMasterPlaylist, url: str, title: str | None
) -> MediaInfo:
    variants: list[MediaVariant] = []
    audio_tracks: list[MediaVariant] = []
    seen_audio: set[str] = set()
    for index, variant in enumerate(master.variants):
        if variant.iframe_only:
            continue
        audio = master.default_audio(variant.audio_group)
        variants.append(
            MediaVariant(
                id=str(index),
                label=_variant_label(
                    height=variant.height, width=variant.width,
                    bandwidth=variant.bandwidth or variant.average_bandwidth,
                    codecs=variant.codecs,
                    fallback=variant.name or f"Variant {index + 1}",
                ),
                url=variant.uri,
                kind=MediaKind.HLS,
                bandwidth=variant.bandwidth or variant.average_bandwidth,
                width=variant.width,
                height=variant.height,
                codecs=variant.codecs,
                frame_rate=variant.frame_rate,
                extension="mp4",
                audio_url=audio.uri if audio else None,
                audio_id=(
                    f"{audio.group_id}:{audio.name}" if audio else None
                ),
            )
        )
        for rendition in master.audio_renditions(variant.audio_group):
            key = rendition.uri or ""
            if key in seen_audio:
                continue
            seen_audio.add(key)
            audio_tracks.append(
                MediaVariant(
                    id=f"{rendition.group_id}:{rendition.name}",
                    label=(
                        rendition.name
                        + (f" ({rendition.language})" if rendition.language else "")
                    ),
                    url=rendition.uri or "",
                    kind=MediaKind.HLS,
                    extension="m4a",
                    is_audio_only=True,
                    language=rendition.language,
                )
            )
    variants.sort(key=lambda v: (v.bandwidth or 0, v.height or 0), reverse=True)
    return MediaInfo(
        url=url, kind=MediaKind.HLS, title=title,
        variants=variants, audio_tracks=audio_tracks,
    )


def _dash_info(
    manifest: DashManifest, url: str, title: str | None
) -> MediaInfo:
    variants: list[MediaVariant] = []
    audio_tracks: list[MediaVariant] = []
    best_audio = manifest.best_audio()
    for adaptation in manifest.adaptation_sets:
        for rep in adaptation.representations:
            is_audio = adaptation.is_audio
            variant = MediaVariant(
                id=rep.id,
                label=_variant_label(
                    height=rep.height, width=rep.width,
                    bandwidth=rep.bandwidth, codecs=rep.codecs,
                    fallback=rep.id or "Representation",
                ),
                url=url,
                kind=MediaKind.DASH,
                bandwidth=rep.bandwidth,
                width=rep.width,
                height=rep.height,
                codecs=rep.codecs,
                frame_rate=rep.frame_rate,
                extension=(
                    extension_for_mime(rep.mime_type)
                    or ("m4a" if is_audio else "mp4")
                ),
                audio_id=(
                    best_audio.id
                    if best_audio is not None and not is_audio
                    else None
                ),
                is_audio_only=is_audio,
                language=adaptation.lang,
            )
            if is_audio:
                audio_tracks.append(variant)
            else:
                variants.append(variant)
    variants.sort(key=lambda v: (v.bandwidth or 0, v.height or 0), reverse=True)
    audio_tracks.sort(key=lambda v: v.bandwidth or 0, reverse=True)
    return MediaInfo(
        url=url, kind=MediaKind.DASH, title=title,
        duration_seconds=manifest.duration_seconds,
        variants=variants, audio_tracks=audio_tracks,
    )


async def fetch_media_info(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    cookies: dict[str, str] | None = None,
    title: str | None = None,
    proxy: str | None = None,
    auth=None,
) -> MediaInfo:
    """Probe a stream URL into a quality list for the media dialog.

    Raises MediaError subclasses (DRM / live / parse) with messages
    suitable for showing in the dialog.
    """
    validate_url(url)
    detection = classify(url)
    request_headers = {"User-Agent": USER_AGENT, **(headers or {})}
    if detection.kind in (MediaKind.DIRECT, MediaKind.SEGMENT_STREAM):
        extension = (
            detection.extension
            or extension_for_mime(detection.mime)
            or "mp4"
        )
        variant = MediaVariant(
            id="0",
            label=detection.label(),
            url=url,
            kind=detection.kind,
            extension=extension,
            is_audio_only=detection.is_audio_only,
        )
        return MediaInfo(
            url=url, kind=detection.kind, title=title, variants=[variant]
        )
    if detection.kind is MediaKind.UNKNOWN:
        raise MediaError(
            "This URL does not look like a media stream "
            "(no .m3u8/.mpd playlist or media file extension)."
        )
    from ..services.proxy import proxy_error

    bad_proxy = proxy_error(proxy)
    if bad_proxy:
        raise MediaError(bad_proxy)
    async with httpx.AsyncClient(
        follow_redirects=True, timeout=httpx.Timeout(30.0, connect=15.0),
        cookies=cookies or {},
        # Like the engine: environment proxies are not honoured
        # implicitly; only the explicit app/spec proxy applies.
        trust_env=False,
        proxy=proxy or None,
        auth=auth,
    ) as client:
        text, final_url = await _fetch_text(client, url, request_headers)
    if detection.kind is MediaKind.HLS:
        parsed = parse_playlist(text, final_url)
        if isinstance(parsed, HlsMasterPlaylist):
            return _hls_info(parsed, url, title)
        if parsed.is_live:
            raise LiveStreamError(
                "This is a live HLS stream (no end marker). "
                "NovaFetch downloads complete on-demand streams, "
                "not live ones."
            )
        track = _hls_track(parsed, role="combined", bandwidth=None)
        return MediaInfo(
            url=url, kind=MediaKind.HLS, title=title,
            duration_seconds=parsed.total_duration or None,
            variants=[
                MediaVariant(
                    id="0", label="HLS stream", url=url,
                    kind=MediaKind.HLS, extension=track.extension,
                )
            ],
        )
    manifest = parse_mpd(text, final_url)
    return _dash_info(manifest, url, title)


def fetch_media_info_sync(url: str, **kwargs) -> MediaInfo:
    """Blocking wrapper (GUI worker thread / CLI)."""
    return asyncio.run(fetch_media_info(url, **kwargs))


# ---------------------------------------------------------------------------
# AES-128 (optional cryptography dependency)
# ---------------------------------------------------------------------------


def _aes_cbc_decryptor(key: bytes, iv: bytes):
    """Streaming AES-128-CBC decryptor with PKCS#7 unpadding.

    Returns (update, finalize) callables. Raises
    MissingMediaDependencyError when ``cryptography`` is absent.
    """
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    except ImportError as exc:
        raise MissingMediaDependencyError(
            "This HLS stream is AES-128 encrypted, which needs the "
            "optional 'cryptography' package (the Python standard "
            "library has no AES). Install it with: "
            'pip install "novafetch[media]"'
        ) from exc
    if len(key) != 16:
        raise MediaError(
            f"HLS AES-128 key must be 16 bytes, got {len(key)}."
        )
    decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    buffer = bytearray()

    def update(chunk: bytes) -> bytes:
        # Hold back the final block: it carries the PKCS#7 padding.
        buffer.extend(chunk)
        if len(buffer) <= 16:
            return b""
        take = (len(buffer) - 16) // 16 * 16
        plain = decryptor.update(bytes(buffer[:take]))
        del buffer[:take]
        return plain

    def finalize() -> bytes:
        plain = decryptor.update(bytes(buffer)) + decryptor.finalize()
        if not plain:
            raise MediaError("AES-128 segment decrypted to nothing.")
        pad = plain[-1]
        if pad < 1 or pad > 16 or plain[-pad:] != bytes([pad]) * pad:
            raise MediaError(
                "AES-128 segment padding check failed (wrong key?)."
            )
        return plain[:-pad]

    return update, finalize


# ---------------------------------------------------------------------------
# The downloader
# ---------------------------------------------------------------------------


@dataclass
class _RunState:
    spec: MediaSpec
    record_id: int
    tracks: list[_TrackPlan]
    temp_dir: Path
    completed: list[set[int]] = field(default_factory=list)
    segment_sizes: list[dict[int, int]] = field(default_factory=list)
    in_flight_bytes: int = 0
    active: int = 0
    downloaded_bytes: int = 0
    total_estimate: int | None = None
    speed_ema: float = 0.0
    last_sample_time: float = 0.0
    last_sample_bytes: int = 0

    @property
    def segments_total(self) -> int:
        return sum(len(track.segments) for track in self.tracks)

    @property
    def segments_done(self) -> int:
        return sum(len(done) for done in self.completed)


class MediaDownloader:
    """Downloads one media stream; create one instance per download.

    Mirrors the engine Downloader's contract: ``run`` returns a
    :class:`DownloadResult` for terminal/paused outcomes, ``pause()``
    / ``cancel()`` request a stop, progress snapshots carry segment
    counts. ``ffmpeg_executor`` and ``ffmpeg_path`` are injectable
    for tests; ``downloader_kwargs`` pass through to the engine for
    direct/segment-stream delegation.
    """

    def __init__(
        self,
        store: DownloadStore | None = None,
        shared_rate_limiter: TokenBucket | None = None,
        *,
        host_limiter: HostConnectionLimiter | None = None,
        retry_policy: RetryPolicy | None = None,
        ffmpeg_path: str = "",
        ffmpeg_executor: FfmpegExecutor | None = None,
        parallelism: int | None = None,
        downloader_kwargs: dict | None = None,
    ) -> None:
        self._store = store
        self._owns_store = store is None
        self._shared_limiter = shared_rate_limiter
        self._host_limiter = host_limiter or default_host_limiter()
        self._retry_policy = retry_policy or RetryPolicy()
        self._ffmpeg_path = ffmpeg_path
        self._ffmpeg_executor = ffmpeg_executor
        self._parallelism = parallelism
        self._downloader_kwargs = dict(downloader_kwargs or {})
        self._stop_event: asyncio.Event | None = None
        self._stop_reason: str | None = None
        self._record_id: int | None = None
        self._delegate: Downloader | None = None
        self._key_cache: dict[str, bytes] = {}

    # -- control ---------------------------------------------------------

    def pause(self) -> None:
        self._request_stop("pause")

    def cancel(self) -> None:
        self._request_stop("cancel")

    def _request_stop(self, reason: str) -> None:
        self._stop_reason = reason
        if self._stop_event is not None:
            self._stop_event.set()
        if self._delegate is not None:
            if reason == "pause":
                self._delegate.pause()
            else:
                self._delegate.cancel()

    @property
    def _store_or_default(self) -> DownloadStore:
        if self._store is None:
            self._store = DownloadStore()
        return self._store

    def _log(self, message: str, *, level: str = "info") -> None:
        """Persist a per-download log entry (Stage 7); never fatal."""
        if self._record_id is None:
            return
        try:
            self._store_or_default.log_event(
                self._record_id, message, level=level
            )
        except Exception:
            logger.exception("download log write failed")

    def close(self) -> None:
        if self._owns_store and self._store is not None:
            self._store.close()
            self._store = None

    # -- main entry --------------------------------------------------------

    async def run(
        self,
        spec: MediaSpec,
        on_progress: ProgressCallback | None = None,
        *,
        record_id: int | None = None,
    ) -> DownloadResult:
        validate_url(spec.url)
        self._stop_event = asyncio.Event()
        self._stop_reason = None
        detection = classify(spec.url)
        kind = spec.kind or detection.kind
        if kind is MediaKind.UNKNOWN:
            # A manifest behind a rewritten URL: try HLS, then DASH,
            # by content — handled in _plan_tracks via sniffing.
            kind = MediaKind.HLS
        spec.dest_dir.mkdir(parents=True, exist_ok=True)
        record_id = self._ensure_record(spec, record_id, kind)
        self._record_id = record_id
        from ..services.proxy import proxy_error

        bad_proxy = proxy_error(spec.proxy)
        if bad_proxy:
            self._store_or_default.mark_failed(record_id, bad_proxy)
            self._log(f"Failed: {bad_proxy}", level="error")
            return DownloadResult(
                DownloadState.FAILED, None, 0, None, error=bad_proxy
            )
        self._log(f"Media download started ({kind.value})")
        try:
            if kind in (MediaKind.DIRECT, MediaKind.SEGMENT_STREAM):
                return await self._run_direct(
                    spec, kind, record_id, on_progress
                )
            return await self._run_segmented(
                spec, kind, record_id, on_progress
            )
        except asyncio.CancelledError:
            self._store_or_default.update_download(
                record_id, state=DownloadState.PAUSED, error=None
            )
            raise
        except MediaError as exc:
            self._log(f"Failed: {exc}", level="error")
            self._store_or_default.mark_failed(record_id, str(exc))
            return DownloadResult(
                DownloadState.FAILED, None, 0, None, error=str(exc)
            )
        except httpx.HTTPError as exc:
            message = f"Network error fetching stream: {exc}"
            self._log(f"Failed: {message}", level="error")
            self._store_or_default.mark_failed(record_id, message)
            return DownloadResult(
                DownloadState.FAILED, None, 0, None, error=message
            )

    def _ensure_record(
        self, spec: MediaSpec, record_id: int | None, kind: MediaKind
    ) -> int:
        store = self._store_or_default
        filename = self._output_filename(spec, kind, spec.extension)
        if record_id is not None:
            record = store.get_download(record_id)
            if record is not None:
                store.update_download(
                    record_id,
                    kind="media",
                    media_spec=json.dumps(spec.to_persisted_dict()),
                    state=DownloadState.DOWNLOADING,
                    error=None,
                )
                return record_id
        final_path = spec.dest_dir / filename
        return store.create_download(
            url=spec.url,
            filename=filename,
            dest_dir=str(spec.dest_dir.resolve()),
            part_path=final_path.with_name(filename + ".part"),
            final_path=final_path,
            connections=spec.parallelism,
            rate_limit_bps=spec.rate_limit_bps,
            filename_explicit=spec.filename is not None,
            priority=spec.priority,
            scheduled_at=spec.scheduled_at,  # type: ignore[arg-type]
            state=DownloadState.DOWNLOADING,
            kind="media",
            media_spec=json.dumps(spec.to_persisted_dict()),
        )

    def _output_filename(
        self, spec: MediaSpec, kind: MediaKind, extension: str | None
    ) -> str:
        raw = spec.filename or spec.title
        if not raw:
            detection = classify(spec.url)
            if kind is MediaKind.DIRECT:
                raw = filename_from_url(spec.url)
            if not raw:
                raw = "media"
                ext = extension or extension_for_mime(detection.mime)
                if ext:
                    raw = f"media.{ext}"
        filename = sanitize_filename(raw)
        if extension:
            stem = filename.rsplit(".", 1)[0] if "." in filename else filename
            filename = f"{stem}.{extension.lstrip('.')}"
        elif "." not in filename:
            filename = f"{filename}.mp4"
        return filename

    # -- direct / segment-stream (delegate to the engine) ------------------

    async def _run_direct(
        self,
        spec: MediaSpec,
        kind: MediaKind,
        record_id: int,
        on_progress: ProgressCallback | None,
    ) -> DownloadResult:
        url = spec.url
        note = None
        if kind is MediaKind.SEGMENT_STREAM:
            url, stripped = normalize_segment_stream_url(url)
            if not stripped and "range=" in spec.url:
                note = (
                    "Stream URL is signed including its byte range, "
                    "so it was downloaded exactly as the browser "
                    "requested it (may be a partial slice)."
                )
        detection = classify(spec.url)
        extension = (
            spec.extension
            or detection.extension
            or extension_for_mime(detection.mime)
            or "mp4"
        )
        filename = self._output_filename(spec, kind, extension)
        engine_spec = DownloadSpec(
            url=url,
            dest_dir=spec.dest_dir,
            filename=filename,
            connections=8,
            headers=dict(spec.headers),
            cookies=dict(spec.cookies),
            proxy=spec.proxy,
            auth_username=spec.auth_username,
            auth_password=spec.auth_password,
            auth_method=spec.auth_method,
            max_retries=spec.max_retries,
            rate_limit_bps=spec.rate_limit_bps,
            max_connections_per_host=spec.max_connections_per_host,
            priority=spec.priority,
        )
        self._delegate = Downloader(
            self._store_or_default,
            self._shared_limiter,
            host_limiter=self._host_limiter,
            retry_policy=self._retry_policy,
            **self._downloader_kwargs,
        )
        if self._stop_reason == "pause":
            self._delegate.pause()
        elif self._stop_reason == "cancel":
            self._delegate.cancel()
        result = await self._delegate.run(
            engine_spec, on_progress=on_progress, record_id=record_id
        )
        if note and result.succeeded:
            result = DownloadResult(
                result.state, result.final_path,
                result.downloaded_bytes, result.total_bytes,
                error=result.error, note=note,
            )
        return result

    # -- HLS / DASH segmented download --------------------------------------

    async def _run_segmented(
        self,
        spec: MediaSpec,
        kind: MediaKind,
        record_id: int,
        on_progress: ProgressCallback | None,
    ) -> DownloadResult:
        headers = {"User-Agent": USER_AGENT, **spec.headers}
        from ..services.proxy import httpx_auth

        async with httpx.AsyncClient(
            follow_redirects=True,
            timeout=httpx.Timeout(60.0, connect=15.0),
            cookies=spec.cookies,
            trust_env=False,  # see fetch_media_info
            proxy=spec.proxy or None,
            auth=httpx_auth(
                spec.auth_username, spec.auth_password, spec.auth_method
            ),
        ) as client:
            tracks = await self._plan_tracks(spec, kind, client, headers)
            if any(
                segment.key_uri
                for track in tracks
                for segment in track.segments
            ):
                # Fail before downloading anything if AES is missing.
                _aes_cbc_decryptor(b"\0" * 16, b"\0" * 16)
            state = self._prepare_state(spec, record_id, tracks)
            self._emit(state, on_progress, DownloadState.DOWNLOADING)
            outcome = await self._download_segments(
                spec, state, client, headers, on_progress
            )
            if outcome is not None:
                return outcome
            return await self._finalize(spec, kind, state, on_progress)

    async def _plan_tracks(
        self,
        spec: MediaSpec,
        kind: MediaKind,
        client: httpx.AsyncClient,
        headers: dict[str, str],
    ) -> list[_TrackPlan]:
        text, final_url = await self._fetch_manifest(
            spec, client, headers, spec.url
        )
        if kind is MediaKind.DASH or (
            kind is MediaKind.HLS and text.lstrip().startswith("<")
        ):
            return self._dash_tracks(spec, parse_mpd(text, final_url))
        parsed = parse_playlist(text, final_url)
        if isinstance(parsed, HlsMediaPlaylist):
            return [_hls_track(parsed, role="combined", bandwidth=None)]
        return await self._hls_master_tracks(
            spec, parsed, client, headers
        )

    async def _fetch_manifest(
        self,
        spec: MediaSpec,
        client: httpx.AsyncClient,
        headers: dict[str, str],
        url: str,
    ) -> tuple[str, str]:
        last_error: Exception | None = None
        for attempt in range(spec.max_retries + 1):
            try:
                async with self._host_limiter.slot(
                    host_key(url), spec.max_connections_per_host
                ):
                    response = await client.get(url, headers=headers)
                if is_retryable_status(response.status_code):
                    raise _RetryableHttp(
                        response.status_code,
                        parse_retry_after(
                            response.headers.get("Retry-After")
                        ),
                    )
                response.raise_for_status()
                return response.text, str(response.url)
            except (_RetryableHttp, httpx.TransportError) as exc:
                last_error = exc
                if attempt >= spec.max_retries:
                    break
                delay = self._retry_policy.delay_for(
                    attempt,
                    exc.retry_after if isinstance(exc, _RetryableHttp) else None,
                )
                self._log(
                    f"Manifest fetch attempt {attempt + 1} failed "
                    f"({exc}); retrying in {delay:.1f}s",
                    level="warning",
                )
                await asyncio.sleep(delay)
        raise MediaError(f"Could not fetch stream manifest: {last_error}")

    async def _hls_master_tracks(
        self,
        spec: MediaSpec,
        master: HlsMasterPlaylist,
        client: httpx.AsyncClient,
        headers: dict[str, str],
    ) -> list[_TrackPlan]:
        playable = [v for v in master.variants if not v.iframe_only]
        variant = None
        if spec.variant_url:
            variant = next(
                (v for v in playable if v.uri == spec.variant_url), None
            )
        if variant is None and spec.variant_id is not None:
            # variant_id is the index into master.variants (dialog).
            try:
                candidate = master.variants[int(spec.variant_id)]
                if not candidate.iframe_only:
                    variant = candidate
            except (ValueError, IndexError):
                variant = None
        if variant is None:
            variant = max(
                playable,
                key=lambda v: (v.bandwidth or 0, v.height or 0),
            )
        text, final_url = await self._fetch_manifest(
            spec, client, headers, variant.uri
        )
        playlist = parse_media_playlist(text, final_url)

        audio_url = spec.audio_url
        if audio_url is None and spec.audio_id:
            for rendition in master.renditions:
                if f"{rendition.group_id}:{rendition.name}" == spec.audio_id:
                    audio_url = rendition.uri
                    break
        if audio_url is None and spec.include_audio:
            rendition = master.default_audio(variant.audio_group)
            audio_url = rendition.uri if rendition else None
        if not spec.include_audio:
            audio_url = None

        if audio_url:
            audio_text, audio_final = await self._fetch_manifest(
                spec, client, headers, audio_url
            )
            audio_playlist = parse_media_playlist(audio_text, audio_final)
            return [
                _hls_track(
                    playlist, role="video", bandwidth=variant.bandwidth
                ),
                _hls_track(audio_playlist, role="audio", bandwidth=None),
            ]
        return [
            _hls_track(
                playlist, role="combined", bandwidth=variant.bandwidth
            )
        ]

    def _dash_tracks(
        self, spec: MediaSpec, manifest: DashManifest
    ) -> list[_TrackPlan]:
        video_reps = [
            rep
            for adaptation in manifest.video_sets
            for rep in adaptation.representations
        ]
        audio_reps = [
            rep
            for adaptation in manifest.audio_sets
            for rep in adaptation.representations
        ]
        chosen = manifest.representation(spec.variant_id)
        if chosen is None:
            pool = video_reps or audio_reps
            if not pool:
                raise MediaError("DASH manifest has no playable tracks.")
            chosen = max(pool, key=lambda r: r.bandwidth or 0)
        chosen_is_audio = chosen in audio_reps

        def to_track(rep, role: str) -> _TrackPlan:
            segments: list[_SegmentTask] = []
            if rep.initialization_url:
                segments.append(
                    _SegmentTask(
                        url=rep.initialization_url,
                        byte_range=rep.initialization_range,
                    )
                )
            segments.extend(
                _SegmentTask(
                    url=segment.url,
                    byte_range=segment.byte_range,
                    duration=segment.duration,
                )
                for segment in rep.segments
            )
            extension = extension_for_mime(rep.mime_type) or (
                "m4a" if role == "audio" else "mp4"
            )
            return _TrackPlan(
                role=role,
                extension=extension,
                segments=segments,
                bandwidth=rep.bandwidth,
                duration=rep.total_duration or manifest.duration_seconds,
            )

        if chosen_is_audio or not spec.include_audio or not audio_reps:
            role = "audio" if chosen_is_audio else "combined"
            return [to_track(chosen, role)]
        audio = manifest.representation(spec.audio_id)
        if audio is None or audio not in audio_reps:
            audio = manifest.best_audio()
        assert audio is not None
        return [to_track(chosen, "video"), to_track(audio, "audio")]

    # -- segment state / resume ----------------------------------------------

    def _temp_dir(self, spec: MediaSpec, record_id: int) -> Path:
        return spec.dest_dir / f".novafetch-media-{record_id}"

    @staticmethod
    def _plan_fingerprint(tracks: list[_TrackPlan]) -> str:
        digest = hashlib.sha256()
        for track in tracks:
            digest.update(track.role.encode())
            for segment in track.segments:
                parsed = urlparse(segment.url)
                # Path only: signed query strings rotate between
                # captures; the segment identity is its path+range.
                digest.update(parsed.path.encode())
                digest.update(repr(segment.byte_range).encode())
        return digest.hexdigest()

    def _prepare_state(
        self, spec: MediaSpec, record_id: int, tracks: list[_TrackPlan]
    ) -> _RunState:
        temp_dir = self._temp_dir(spec, record_id)
        fingerprint = self._plan_fingerprint(tracks)
        completed: list[set[int]] = [set() for _ in tracks]
        sizes: list[dict[int, int]] = [dict() for _ in tracks]

        record = self._store_or_default.get_download(record_id)
        saved = None
        if record is not None and record.media_progress:
            try:
                saved = json.loads(record.media_progress)
            except ValueError:
                saved = None
        if saved and saved.get("fingerprint") == fingerprint:
            for track_index, saved_track in enumerate(
                saved.get("tracks") or []
            ):
                if track_index >= len(tracks):
                    break
                for index_s, size in (saved_track.get("sizes") or {}).items():
                    index = int(index_s)
                    segment_file = self._segment_path(
                        temp_dir, track_index, index
                    )
                    # Trust a completed segment only if the file is
                    # really there with the recorded size.
                    if (
                        segment_file.is_file()
                        and segment_file.stat().st_size == int(size)
                    ):
                        completed[track_index].add(index)
                        sizes[track_index][index] = int(size)
        elif temp_dir.exists():
            # Plan changed (different variant/stream): stale segments
            # must never be spliced into the new plan.
            shutil.rmtree(temp_dir, ignore_errors=True)
        temp_dir.mkdir(parents=True, exist_ok=True)
        for track_index in range(len(tracks)):
            (temp_dir / f"track{track_index}").mkdir(exist_ok=True)

        estimates = [track.estimated_bytes for track in tracks]
        total_estimate = (
            sum(e for e in estimates if e is not None)
            if any(e is not None for e in estimates)
            else None
        )
        state = _RunState(
            spec=spec,
            record_id=record_id,
            tracks=tracks,
            temp_dir=temp_dir,
            completed=completed,
            segment_sizes=sizes,
            downloaded_bytes=sum(
                sum(track_sizes.values()) for track_sizes in sizes
            ),
            total_estimate=total_estimate,
            last_sample_time=time.monotonic(),
        )
        state.last_sample_bytes = state.downloaded_bytes
        self._persist_progress(state, DownloadState.DOWNLOADING)
        return state

    @staticmethod
    def _segment_path(temp_dir: Path, track: int, index: int) -> Path:
        return temp_dir / f"track{track}" / f"{index:06d}.seg"

    def _persist_progress(
        self, state: _RunState, download_state: DownloadState,
        *, error: str | None = None,
    ) -> None:
        payload = {
            "version": 1,
            "fingerprint": self._plan_fingerprint(state.tracks),
            "segments_done": state.segments_done,
            "segments_total": state.segments_total,
            "downloaded_bytes": state.downloaded_bytes,
            "total_estimate": state.total_estimate,
            "tracks": [
                {
                    "role": track.role,
                    "extension": track.extension,
                    "segments_total": len(track.segments),
                    "sizes": {
                        str(index): size
                        for index, size in state.segment_sizes[i].items()
                    },
                }
                for i, track in enumerate(state.tracks)
            ],
        }
        self._store_or_default.update_download(
            state.record_id,
            state=download_state,
            downloaded_bytes=state.downloaded_bytes,
            total_size=state.total_estimate,
            media_progress=json.dumps(payload),
            error=error,
        )

    def _emit(
        self,
        state: _RunState,
        on_progress: ProgressCallback | None,
        download_state: DownloadState,
    ) -> None:
        if on_progress is None:
            return
        shown_bytes = state.downloaded_bytes + state.in_flight_bytes
        now = time.monotonic()
        dt = now - state.last_sample_time
        if dt >= 0.1:
            instant = max(0, shown_bytes - state.last_sample_bytes) / dt
            state.speed_ema = (
                instant
                if state.speed_ema == 0
                else 0.7 * state.speed_ema + 0.3 * instant
            )
            state.last_sample_time = now
            state.last_sample_bytes = shown_bytes
        total = state.total_estimate
        eta = None
        if total and state.speed_ema > 0:
            eta = max(0, total - shown_bytes) / state.speed_ema
        try:
            on_progress(
                ProgressSnapshot(
                    downloaded_bytes=shown_bytes,
                    total_bytes=total,
                    speed_bps=state.speed_ema,
                    eta_seconds=eta,
                    active_connections=state.active,
                    state=download_state,
                    segments_done=state.segments_done,
                    segments_total=state.segments_total,
                )
            )
        except Exception:
            logger.exception("media progress callback failed")

    # -- segment downloading ---------------------------------------------------

    async def _download_segments(
        self,
        spec: MediaSpec,
        state: _RunState,
        client: httpx.AsyncClient,
        headers: dict[str, str],
        on_progress: ProgressCallback | None,
    ) -> DownloadResult | None:
        """Download all missing segments. None = all done, finalize."""
        parallelism = self._parallelism or spec.parallelism
        semaphore = asyncio.Semaphore(max(1, min(16, parallelism)))
        per_download_limiter = TokenBucket(spec.rate_limit_bps)
        work = [
            (track_index, index)
            for track_index, track in enumerate(state.tracks)
            for index in range(len(track.segments))
            if index not in state.completed[track_index]
        ]
        errors: list[Exception] = []

        async def worker(track_index: int, index: int) -> None:
            async with semaphore:
                if self._stop_event is not None and self._stop_event.is_set():
                    return
                if errors:
                    return
                state.active += 1
                try:
                    size = await self._fetch_segment(
                        spec, state, client, headers,
                        track_index, index, per_download_limiter,
                        on_progress,
                    )
                except _Stopped:
                    return
                except Exception as exc:  # surfaced after gather
                    errors.append(exc)
                    return
                finally:
                    state.active -= 1
                state.completed[track_index].add(index)
                state.segment_sizes[track_index][index] = size
                state.downloaded_bytes += size
                state.in_flight_bytes -= size
                self._persist_progress(state, DownloadState.DOWNLOADING)
                self._emit(state, on_progress, DownloadState.DOWNLOADING)

        tasks = [
            asyncio.ensure_future(worker(track_index, index))
            for track_index, index in work
        ]
        try:
            await asyncio.gather(*tasks)
        except asyncio.CancelledError:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self._persist_progress(state, DownloadState.PAUSED)
            raise

        if self._stop_reason in ("pause", "cancel"):
            download_state = (
                DownloadState.PAUSED
                if self._stop_reason == "pause"
                else DownloadState.CANCELLED
            )
            self._persist_progress(state, download_state)
            self._emit(state, on_progress, download_state)
            return DownloadResult(
                download_state, None,
                state.downloaded_bytes, state.total_estimate,
            )
        if errors:
            message = str(errors[0])
            self._persist_progress(
                state, DownloadState.FAILED, error=message
            )
            return DownloadResult(
                DownloadState.FAILED, None,
                state.downloaded_bytes, state.total_estimate,
                error=message,
            )
        return None

    async def _fetch_segment(
        self,
        spec: MediaSpec,
        state: _RunState,
        client: httpx.AsyncClient,
        headers: dict[str, str],
        track_index: int,
        index: int,
        per_download_limiter: TokenBucket,
        on_progress: ProgressCallback | None,
    ) -> int:
        segment = state.tracks[track_index].segments[index]
        final_path = self._segment_path(state.temp_dir, track_index, index)
        part_path = final_path.with_suffix(".seg.part")
        last_error: Exception | None = None
        for attempt in range(spec.max_retries + 1):
            if self._stop_event is not None and self._stop_event.is_set():
                raise _Stopped()
            try:
                return await self._fetch_segment_once(
                    spec, state, client, headers, segment,
                    part_path, final_path, per_download_limiter,
                    on_progress,
                )
            except _Stopped:
                part_path.unlink(missing_ok=True)
                raise
            except (_RetryableHttp, httpx.TransportError) as exc:
                last_error = exc
                part_path.unlink(missing_ok=True)
                if attempt >= spec.max_retries:
                    break
                delay = self._retry_policy.delay_for(
                    attempt,
                    exc.retry_after
                    if isinstance(exc, _RetryableHttp)
                    else None,
                )
                self._log(
                    f"Segment {index + 1} attempt {attempt + 1} "
                    f"failed ({exc}); retrying in {delay:.1f}s",
                    level="warning",
                )
                await self._interruptible_sleep(delay)
        raise MediaError(
            f"Segment {index + 1} failed after "
            f"{spec.max_retries + 1} attempts: {last_error}"
        )

    async def _interruptible_sleep(self, delay: float) -> None:
        if self._stop_event is None:
            await asyncio.sleep(delay)
            return
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=delay)
            raise _Stopped()
        except asyncio.TimeoutError:
            pass

    async def _fetch_segment_once(
        self,
        spec: MediaSpec,
        state: _RunState,
        client: httpx.AsyncClient,
        headers: dict[str, str],
        segment: _SegmentTask,
        part_path: Path,
        final_path: Path,
        per_download_limiter: TokenBucket,
        on_progress: ProgressCallback | None,
    ) -> int:
        request_headers = dict(headers)
        if segment.byte_range is not None:
            offset, length = segment.byte_range
            request_headers["Range"] = f"bytes={offset}-{offset + length - 1}"
        decrypt_update = decrypt_finalize = None
        if segment.key_uri:
            key = await self._fetch_key(
                spec, client, headers, segment.key_uri
            )
            decrypt_update, decrypt_finalize = _aes_cbc_decryptor(
                key, segment.iv or b"\0" * 16
            )

        # In-flight bytes are tracked separately from completed
        # bytes so a failed/paused attempt can roll its contribution
        # back exactly, even with parallel workers.
        attempt_bytes = [0]
        try:
            return await self._fetch_segment_body(
                spec, state, client, segment, part_path, final_path,
                per_download_limiter, on_progress, request_headers,
                decrypt_update, decrypt_finalize, attempt_bytes,
            )
        except BaseException:
            state.in_flight_bytes -= attempt_bytes[0]
            raise

    async def _fetch_segment_body(
        self, spec, state, client, segment, part_path, final_path,
        per_download_limiter, on_progress, request_headers,
        decrypt_update, decrypt_finalize, attempt_bytes,
    ) -> int:
        written = 0
        async with self._host_limiter.slot(
            host_key(segment.url), spec.max_connections_per_host
        ):
            async with client.stream(
                "GET", segment.url, headers=request_headers
            ) as response:
                if is_retryable_status(response.status_code):
                    raise _RetryableHttp(
                        response.status_code,
                        parse_retry_after(
                            response.headers.get("Retry-After")
                        ),
                    )
                if response.status_code >= 400:
                    raise MediaError(
                        f"HTTP {response.status_code} fetching "
                        f"segment {segment.url}"
                    )
                # Byte-range slicing fallback: server ignored Range
                # and sent the whole resource — take our slice.
                skip = 0
                take: int | None = None
                if segment.byte_range is not None:
                    offset, length = segment.byte_range
                    if response.status_code == 200 and offset > 0:
                        skip = offset
                    take = length
                with open(part_path, "wb") as handle:
                    async for chunk in response.aiter_bytes(CHUNK_SIZE):
                        if (
                            self._stop_event is not None
                            and self._stop_event.is_set()
                        ):
                            raise _Stopped()
                        if skip:
                            if len(chunk) <= skip:
                                skip -= len(chunk)
                                continue
                            chunk = chunk[skip:]
                            skip = 0
                        if take is not None:
                            if len(chunk) > take:
                                chunk = chunk[:take]
                            take -= len(chunk)
                        if not chunk:
                            if take == 0:
                                break
                            continue
                        if self._shared_limiter is not None:
                            await self._shared_limiter.acquire(len(chunk))
                        await per_download_limiter.acquire(len(chunk))
                        plain = (
                            decrypt_update(chunk)
                            if decrypt_update is not None
                            else chunk
                        )
                        if plain:
                            handle.write(plain)
                            written += len(plain)
                            attempt_bytes[0] += len(plain)
                            state.in_flight_bytes += len(plain)
                            self._emit(
                                state, on_progress,
                                DownloadState.DOWNLOADING,
                            )
                        if take == 0:
                            break
                    if decrypt_finalize is not None:
                        tail = decrypt_finalize()
                        handle.write(tail)
                        written += len(tail)
                        attempt_bytes[0] += len(tail)
                        state.in_flight_bytes += len(tail)
                    handle.flush()
                    os.fsync(handle.fileno())
        os.replace(part_path, final_path)
        return written

    async def _fetch_key(
        self,
        spec: MediaSpec,
        client: httpx.AsyncClient,
        headers: dict[str, str],
        key_uri: str,
    ) -> bytes:
        if key_uri in self._key_cache:
            return self._key_cache[key_uri]
        async with self._host_limiter.slot(
            host_key(key_uri), spec.max_connections_per_host
        ):
            response = await client.get(key_uri, headers=headers)
        response.raise_for_status()
        key = response.content
        self._key_cache[key_uri] = key
        return key

    # -- finalize ----------------------------------------------------------------

    async def _finalize(
        self,
        spec: MediaSpec,
        kind: MediaKind,
        state: _RunState,
        on_progress: ProgressCallback | None,
    ) -> DownloadResult:
        # Output extension: explicit choice wins for single-track;
        # otherwise the track's own container.
        track_paths: list[Path] = []
        single = len(state.tracks) == 1
        for track_index, track in enumerate(state.tracks):
            extension = (
                (spec.extension or track.extension)
                if single
                else track.extension
            )
            filename = self._output_filename(spec, kind, extension)
            if not single:
                stem = filename.rsplit(".", 1)[0]
                filename = f"{stem}.{track.role}.{extension}"
            final_path = resolve_collision(spec.dest_dir / filename)
            part_path = final_path.with_name(final_path.name + ".part")
            with open(part_path, "wb") as out:
                for index in range(len(track.segments)):
                    segment_file = self._segment_path(
                        state.temp_dir, track_index, index
                    )
                    with open(segment_file, "rb") as source:
                        shutil.copyfileobj(source, out, CHUNK_SIZE)
                out.flush()
                os.fsync(out.fileno())
            os.replace(part_path, final_path)
            track_paths.append(final_path)

        note: str | None = None
        extra_paths: tuple[Path, ...] = ()
        final_path = track_paths[0]
        if len(track_paths) == 2:
            video_path, audio_path = track_paths
            muxed, mux_note = await self._try_mux(
                spec, video_path, audio_path
            )
            if muxed is not None:
                final_path = muxed
                video_path.unlink(missing_ok=True)
                audio_path.unlink(missing_ok=True)
            else:
                extra_paths = (audio_path,)
                note = mux_note

        shutil.rmtree(state.temp_dir, ignore_errors=True)
        total = state.downloaded_bytes
        store = self._store_or_default
        store.update_download(
            state.record_id,
            filename=final_path.name,
            final_path=str(final_path),
            part_path=str(final_path.with_name(final_path.name + ".part")),
            total_size=total,
            downloaded_bytes=total,
            media_progress=None,
        )
        store.mark_completed(state.record_id, final_path)
        self._emit(state, on_progress, DownloadState.COMPLETED)
        return DownloadResult(
            DownloadState.COMPLETED, final_path, total, total,
            extra_paths=extra_paths, note=note,
        )

    async def _try_mux(
        self, spec: MediaSpec, video: Path, audio: Path
    ) -> tuple[Path | None, str | None]:
        """Mux separate tracks with ffmpeg when available.

        Returns (muxed_path, None) or (None, explanation) — a mux
        failure never loses the downloaded tracks.
        """
        override = spec.ffmpeg_path or self._ffmpeg_path
        ffmpeg = find_ffmpeg(override)
        if ffmpeg is None and self._ffmpeg_executor is None:
            return None, (
                "Separate audio and video tracks were kept as "
                f"{video.name} and {audio.name} because ffmpeg was "
                "not found. Install ffmpeg (or set its path in "
                "Settings → Media) to mux them into one file."
            )
        ffmpeg = ffmpeg or override or "ffmpeg"
        stem = video.name
        for suffix in (".video.mp4", ".video.ts", ".video.webm"):
            if stem.endswith(suffix):
                stem = stem[: -len(suffix)]
                break
        else:
            stem = video.stem
        output = resolve_collision(spec.dest_dir / f"{stem}.mp4")
        # ffmpeg picks the muxer from the extension, so the temp
        # output must end in .mp4 (not .part).
        temp_output = output.with_name(output.stem + ".mux.part.mp4")
        argv = build_mux_command(ffmpeg, video, audio, temp_output)
        executor = self._ffmpeg_executor or _default_ffmpeg_executor
        try:
            exit_code = await asyncio.to_thread(executor, argv)
        except OSError as exc:
            return None, (
                f"ffmpeg could not be run ({exc}); separate audio "
                f"and video tracks were kept as {video.name} and "
                f"{audio.name}."
            )
        if exit_code != 0 or not temp_output.is_file():
            temp_output.unlink(missing_ok=True)
            return None, (
                "ffmpeg failed to mux the audio and video tracks; "
                f"both were kept as {video.name} and {audio.name}."
            )
        os.replace(temp_output, output)
        return output, None


class _Stopped(Exception):
    """Pause/cancel requested mid-segment."""


class _RetryableHttp(Exception):
    def __init__(self, status: int, retry_after: float | None) -> None:
        super().__init__(f"HTTP {status}")
        self.status = status
        self.retry_after = retry_after
