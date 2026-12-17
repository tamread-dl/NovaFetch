"""Media download models: spec, probed info, and errors.

DRM policy (applies to the whole media package): NovaFetch captures
streams the browser itself already resolved and downloads them as
served. It never cracks ciphers, extracts keys, or bypasses DRM.
Streams protected by Widevine / FairPlay / PlayReady (HLS
``SAMPLE-AES``, ``skd://`` key URIs, non-identity ``KEYFORMAT``;
DASH ``ContentProtection``) are refused with
:class:`DrmProtectedError` and a clear message. Plain HLS AES-128
(``METHOD=AES-128`` with a key URI the server hands to any client)
is transport encryption, not DRM, and is supported via the optional
``cryptography`` dependency (the ``media`` extra).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from ..engine.models import DownloadError, Priority, as_local_naive
from .detect import MediaKind


class MediaError(DownloadError):
    """A media download failed in a way the user should be told about."""


class DrmProtectedError(MediaError):
    """The stream is DRM-protected; NovaFetch refuses to download it.

    Raised for Widevine/FairPlay/PlayReady signalling (HLS
    SAMPLE-AES / skd:// / non-identity KEYFORMAT, DASH
    ContentProtection). There is deliberately no workaround.
    """


class LiveStreamError(MediaError):
    """Live/dynamic stream: no fixed end, so no complete file exists.

    NovaFetch downloads complete VOD assets. Live HLS (no
    ``EXT-X-ENDLIST``) and dynamic DASH MPDs are refused rather than
    recording indefinitely.
    """


class MissingMediaDependencyError(MediaError):
    """An optional dependency needed for this stream is not installed.

    Currently: ``cryptography`` for AES-128 HLS decryption (stdlib
    has no AES). The message tells the user exactly what to install.
    """


DRM_REFUSAL_MESSAGE = (
    "This stream is DRM-protected (Widevine/FairPlay/PlayReady). "
    "NovaFetch only downloads unprotected streams and does not "
    "bypass DRM."
)


@dataclass
class MediaVariant:
    """One selectable quality/track of a probed stream.

    Unified across HLS variants, DASH representations, and direct /
    segment-stream files so the media dialog has one list to show.
    ``url`` is the playlist/manifest/file URL to download;
    ``variant_id`` identifies a DASH representation (or HLS variant
    index) within it. ``audio_url``/``audio_id`` name a separate
    audio track that belongs with this variant, when the format
    splits audio and video.
    """

    id: str
    label: str
    url: str
    kind: MediaKind
    bandwidth: int | None = None  # bits/sec
    width: int | None = None
    height: int | None = None
    codecs: str | None = None
    frame_rate: float | None = None
    #: Output container extension for this track ("mp4", "ts", ...).
    extension: str = "mp4"
    audio_url: str | None = None
    audio_id: str | None = None
    is_audio_only: bool = False
    language: str | None = None

    @property
    def resolution_label(self) -> str | None:
        if self.width and self.height:
            return f"{self.width}×{self.height}"
        if self.height:
            return f"{self.height}p"
        return None

    def estimated_bytes(self, duration_seconds: float | None) -> int | None:
        if self.bandwidth and duration_seconds:
            return int(self.bandwidth * duration_seconds / 8)
        return None


@dataclass
class MediaInfo:
    """Probed stream description for the media dialog."""

    url: str
    kind: MediaKind
    title: str | None = None
    duration_seconds: float | None = None
    variants: list[MediaVariant] = field(default_factory=list)
    audio_tracks: list[MediaVariant] = field(default_factory=list)
    is_live: bool = False

    def best_variant(self) -> MediaVariant | None:
        if not self.variants:
            return None
        return max(
            self.variants,
            key=lambda v: (v.bandwidth or 0, v.height or 0),
        )


@dataclass
class MediaSpec:
    """Everything needed to start (or resume) one media download.

    Mirrors :class:`~novafetch.engine.models.DownloadSpec` fields the
    manager/queue care about (priority, scheduled start, rate limit)
    plus the media choice. ``variant_url``/``variant_id`` and
    ``audio_url``/``audio_id`` pin the quality chosen in the dialog;
    all ``None`` means "best available, with its default audio".
    ``include_audio=False`` explicitly opts out of a separate audio
    track. Headers/cookies ride in memory only — the persisted form
    (:meth:`to_persisted_dict`) never contains them.
    """

    url: str
    dest_dir: Path
    filename: str | None = None
    kind: MediaKind | None = None  # None = classify from URL
    variant_url: str | None = None
    variant_id: str | None = None
    audio_url: str | None = None
    audio_id: str | None = None
    include_audio: bool = True
    #: Output extension override (from the chosen variant).
    extension: str | None = None
    title: str | None = None
    page_url: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    cookies: dict[str, str] = field(default_factory=dict)
    #: Proxy/auth (Stage 7): None proxy = inherit global, "" = none.
    #: Memory only — never in to_persisted_dict().
    proxy: str | None = None
    auth_username: str = ""
    auth_password: str = ""
    auth_method: str = "basic"
    #: Parallel segment downloads for this stream (1..16).
    parallelism: int = 4
    max_retries: int = 5
    rate_limit_bps: int | None = None
    max_connections_per_host: int | None = None
    #: ffmpeg executable override; "" = auto-detect on PATH.
    ffmpeg_path: str = ""
    priority: Priority = Priority.NORMAL
    scheduled_at: object | None = None  # datetime | None

    def __post_init__(self) -> None:
        self.dest_dir = Path(self.dest_dir)
        if isinstance(self.kind, str):
            try:
                self.kind = MediaKind(self.kind)
            except ValueError:
                self.kind = None
        self.parallelism = max(1, min(16, int(self.parallelism)))
        self.max_retries = max(0, int(self.max_retries))
        if self.rate_limit_bps is not None and self.rate_limit_bps <= 0:
            self.rate_limit_bps = None
        self.priority = Priority.coerce(self.priority)
        self.scheduled_at = as_local_naive(self.scheduled_at)  # type: ignore[arg-type]

    # -- persistence (SQLite media_spec JSON; NO credentials) -----------

    def to_persisted_dict(self) -> dict:
        return {
            "url": self.url,
            "dest_dir": str(self.dest_dir),
            "filename": self.filename,
            "kind": self.kind.value if self.kind else None,
            "variant_url": self.variant_url,
            "variant_id": self.variant_id,
            "audio_url": self.audio_url,
            "audio_id": self.audio_id,
            "include_audio": self.include_audio,
            "extension": self.extension,
            "title": self.title,
            "page_url": self.page_url,
            "parallelism": self.parallelism,
            "max_retries": self.max_retries,
            "rate_limit_bps": self.rate_limit_bps,
            "ffmpeg_path": self.ffmpeg_path,
        }

    @classmethod
    def from_persisted_dict(cls, data: object) -> "MediaSpec | None":
        if not isinstance(data, dict) or not data.get("url"):
            return None
        try:
            return cls(
                url=str(data["url"]),
                dest_dir=Path(str(data.get("dest_dir") or ".")),
                filename=data.get("filename"),
                kind=data.get("kind"),
                variant_url=data.get("variant_url"),
                variant_id=data.get("variant_id"),
                audio_url=data.get("audio_url"),
                audio_id=data.get("audio_id"),
                include_audio=bool(data.get("include_audio", True)),
                extension=data.get("extension"),
                title=data.get("title"),
                page_url=data.get("page_url"),
                parallelism=int(data.get("parallelism") or 4),
                max_retries=int(data.get("max_retries") or 5),
                rate_limit_bps=data.get("rate_limit_bps"),
                ffmpeg_path=str(data.get("ffmpeg_path") or ""),
            )
        except (TypeError, ValueError):
            return None
