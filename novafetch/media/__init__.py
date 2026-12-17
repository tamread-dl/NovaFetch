"""Media stream capture (Stage 7): detection, HLS/DASH, downloading.

Policy: streams the browser itself resolved, downloaded as served.
No cipher cracking, no DRM bypass — DRM-protected streams are
refused with a clear message (see ``models.DrmProtectedError``).
ffmpeg is an optional external tool for muxing separate audio+video
tracks; AES-128 HLS needs the optional ``cryptography`` package
(the ``media`` extra).
"""

from .detect import (
    MediaDetection,
    MediaKind,
    classify,
    dedupe_key,
    is_media_url,
    normalize_segment_stream_url,
)
from .downloader import (
    MediaDownloader,
    build_mux_command,
    fetch_media_info,
    fetch_media_info_sync,
    find_ffmpeg,
)
from .models import (
    DrmProtectedError,
    LiveStreamError,
    MediaError,
    MediaInfo,
    MediaSpec,
    MediaVariant,
    MissingMediaDependencyError,
)

__all__ = [
    "DrmProtectedError",
    "LiveStreamError",
    "MediaDetection",
    "MediaDownloader",
    "MediaError",
    "MediaInfo",
    "MediaKind",
    "MediaSpec",
    "MediaVariant",
    "MissingMediaDependencyError",
    "build_mux_command",
    "classify",
    "dedupe_key",
    "fetch_media_info",
    "fetch_media_info_sync",
    "find_ffmpeg",
    "is_media_url",
    "normalize_segment_stream_url",
]
