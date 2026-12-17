"""Media URL classification — reference implementation.

``extension/media_rules.js`` is a mirror of this module; the test
suite runs the same cases against both (Python directly, JS via node)
so the extension's per-tab detection and the app can never drift into
disagreeing about what a stream is.

Classification semantics (identical in both implementations):

- Non-http(s) or hostless URL -> ``unknown``.
- Path extension ``.m3u8`` -> ``hls``; ``.mpd`` -> ``dash`` (query
  strings ignored, case-insensitive). Manifest extensions win over
  everything else: a signed ``.m3u8?token=...`` is still a playlist.
- Manifest Content-Types (``application/vnd.apple.mpegurl``,
  ``application/x-mpegurl``, ``audio/mpegurl``,
  ``application/dash+xml``) -> ``hls`` / ``dash`` even when the URL
  path has no usable extension (common behind CDN rewrites).
- Segment-chunk extensions (``.ts``, ``.m4s``, ``.cmfv``, ``.cmfa``)
  and ``video/mp2t`` -> ``unknown``. A player fetches hundreds of
  these; they are pieces of a stream, not downloadable streams
  themselves, and listing them would flood the per-tab registry.
  (A direct ``.ts`` file link can still be captured as a plain file
  download via the context menu / Add dialog.)
- Segment-stream URLs (videoplayback-style): the final path segment
  is ``videoplayback``, or the query carries a ``mime=video/...`` /
  ``mime=audio/...`` parameter, or an ``itag`` together with a
  ``range``/``mime`` parameter -> ``segment_stream``. These are
  single-file media responses the browser resolved itself; see
  :func:`normalize_segment_stream_url` for the (careful) handling.
- Direct media extensions (mp4, webm, mkv, mp3, ...) or a
  ``video/*`` / ``audio/*`` Content-Type -> ``direct``.
- Anything else -> ``unknown``.

Quality hints (``itag``, ``mime``, ``clen``, ``quality``/``height``)
are extracted from query parameters when present so the extension
popup / media dialog can label streams without fetching them.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum
from urllib.parse import parse_qsl, unquote, urlencode, urlparse, urlunparse


class MediaKind(str, Enum):
    DIRECT = "direct"
    HLS = "hls"
    DASH = "dash"
    SEGMENT_STREAM = "segment_stream"
    UNKNOWN = "unknown"

    @property
    def is_media(self) -> bool:
        return self is not MediaKind.UNKNOWN

    @property
    def is_manifest(self) -> bool:
        return self in (MediaKind.HLS, MediaKind.DASH)


#: Extensions that are a complete media file on their own.
DIRECT_MEDIA_EXTENSIONS = frozenset(
    {
        # video
        "mp4", "m4v", "webm", "mov", "mkv", "avi", "wmv", "flv",
        "mpg", "mpeg", "3gp", "ogv", "rmvb",
        # audio
        "mp3", "m4a", "aac", "ogg", "oga", "opus", "flac", "wav",
        "wma", "aiff", "alac",
    }
)

#: Extensions that are one chunk of a segmented stream, never a
#: stream by themselves (see module docstring).
SEGMENT_CHUNK_EXTENSIONS = frozenset({"ts", "m4s", "cmfv", "cmfa", "m2ts"})

HLS_CONTENT_TYPES = frozenset(
    {
        "application/vnd.apple.mpegurl",
        "application/x-mpegurl",
        "audio/mpegurl",
        "audio/x-mpegurl",
        "application/mpegurl",
    }
)

DASH_CONTENT_TYPES = frozenset({"application/dash+xml"})

#: Query parameters that slice a segment-stream response into a byte
#: range of the whole file. Removing them (when the signature allows)
#: yields the complete file; see normalize_segment_stream_url.
RANGE_PARAMS = ("range", "sq", "rn")

_EXT_RE = re.compile(r"\.([A-Za-z0-9]{1,16})$")


def extension_of_url(url: str) -> str:
    """Lowercase path extension (no dot), or "" if none."""
    path = unquote(urlparse(url).path).rstrip("/")
    name = path.rsplit("/", 1)[-1]
    match = _EXT_RE.search(name)
    return match.group(1).lower() if match else ""


def _query_params(url: str) -> dict[str, str]:
    """First value per query key (keys lowercased)."""
    params: dict[str, str] = {}
    for key, value in parse_qsl(urlparse(url).query, keep_blank_values=True):
        params.setdefault(key.lower(), value)
    return params


def _clean_content_type(content_type: str | None) -> str:
    if not content_type:
        return ""
    return content_type.split(";", 1)[0].strip().lower()


@dataclass(frozen=True)
class MediaDetection:
    """Result of classifying one URL (+ optional Content-Type)."""

    kind: MediaKind
    url: str
    extension: str = ""
    content_type: str = ""
    #: e.g. "video/mp4" from a mime= parameter or the Content-Type.
    mime: str | None = None
    #: videoplayback-style format id, when present.
    itag: str | None = None
    #: Total size hint from a clen= parameter, when present.
    content_length: int | None = None
    #: Human quality hint ("720p", itag label, ...) when derivable.
    quality_hint: str | None = None

    @property
    def is_media(self) -> bool:
        return self.kind.is_media

    @property
    def is_audio_only(self) -> bool:
        if self.mime and self.mime.startswith("audio/"):
            return True
        return self.extension in {
            "mp3", "m4a", "aac", "ogg", "oga", "opus", "flac", "wav",
            "wma", "aiff", "alac",
        }

    def label(self) -> str:
        """Short human label for popup/dialog stream lists."""
        kind_label = {
            MediaKind.HLS: "HLS stream",
            MediaKind.DASH: "DASH stream",
            MediaKind.SEGMENT_STREAM: "Media stream",
            MediaKind.DIRECT: "Media file",
            MediaKind.UNKNOWN: "Unknown",
        }[self.kind]
        bits = [kind_label]
        if self.quality_hint:
            bits.append(self.quality_hint)
        elif self.itag:
            bits.append(f"itag {self.itag}")
        if self.mime:
            bits.append(self.mime)
        elif self.extension:
            bits.append(f".{self.extension}")
        return " · ".join(bits)


def classify(url: str, content_type: str | None = None) -> MediaDetection:
    """Classify ``url`` (and optional response Content-Type)."""
    ctype = _clean_content_type(content_type)
    parsed = urlparse(url or "")
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return MediaDetection(MediaKind.UNKNOWN, url or "", "", ctype)

    ext = extension_of_url(url)
    params = _query_params(url)
    mime_param = (params.get("mime") or "").split(";", 1)[0].strip().lower()
    mime = mime_param or (
        ctype if ctype.startswith(("video/", "audio/")) else None
    )
    itag = params.get("itag") or None
    clen_raw = params.get("clen") or ""
    content_length = int(clen_raw) if clen_raw.isdigit() else None
    quality_hint = None
    for key in ("quality", "height", "resolution"):
        value = (params.get(key) or "").strip()
        if value:
            quality_hint = (
                f"{value}p" if value.isdigit() and key != "quality"
                else value
            )
            break

    def result(kind: MediaKind) -> MediaDetection:
        return MediaDetection(
            kind=kind,
            url=url,
            extension=ext,
            content_type=ctype,
            mime=mime,
            itag=itag,
            content_length=content_length,
            quality_hint=quality_hint,
        )

    # 1. Manifests by extension, then by Content-Type.
    if ext == "m3u8":
        return result(MediaKind.HLS)
    if ext == "mpd":
        return result(MediaKind.DASH)
    if ctype in HLS_CONTENT_TYPES:
        return result(MediaKind.HLS)
    if ctype in DASH_CONTENT_TYPES:
        return result(MediaKind.DASH)

    # 2. Segment chunks are not streams.
    if ext in SEGMENT_CHUNK_EXTENSIONS or ctype == "video/mp2t":
        return result(MediaKind.UNKNOWN)

    # 3. Segment-stream (videoplayback-style) URLs.
    last_segment = unquote(parsed.path).rstrip("/").rsplit("/", 1)[-1]
    if (
        last_segment.lower() == "videoplayback"
        or mime_param.startswith(("video/", "audio/"))
        or (itag and ("range" in params or mime_param))
    ):
        return result(MediaKind.SEGMENT_STREAM)

    # 4. Direct media files.
    if ext in DIRECT_MEDIA_EXTENSIONS:
        return result(MediaKind.DIRECT)
    if ctype.startswith(("video/", "audio/")):
        return result(MediaKind.DIRECT)

    return result(MediaKind.UNKNOWN)


def is_media_url(url: str, content_type: str | None = None) -> bool:
    return classify(url, content_type).is_media


def normalize_segment_stream_url(url: str) -> tuple[str, bool]:
    """Strip byte-range slicing params from a segment-stream URL.

    Players fetch videoplayback-style URLs in ``range=``/``sq=``
    slices; the same URL without those parameters usually serves the
    whole file. **Careful:** many such URLs are signed, and the
    ``sparams`` parameter lists which parameters the signature covers.
    If a slicing parameter is listed in ``sparams``, removing it
    would invalidate the signature and the server would 403 — so in
    that case the URL is returned untouched and the download is
    best-effort (it fetches exactly the slice the browser asked for).

    Returns ``(url, stripped)``.
    """
    parsed = urlparse(url)
    pairs = parse_qsl(parsed.query, keep_blank_values=True)
    if not pairs:
        return url, False
    signed: set[str] = set()
    for key, value in pairs:
        if key.lower() == "sparams":
            signed = {p.strip().lower() for p in value.split(",")}
    kept = [
        (key, value)
        for key, value in pairs
        if not (
            key.lower() in RANGE_PARAMS and key.lower() not in signed
        )
    ]
    if len(kept) == len(pairs):
        return url, False
    return (
        urlunparse(parsed._replace(query=urlencode(kept))),
        True,
    )


def dedupe_key(url: str) -> str:
    """Registry key: segment-stream slices of one file dedupe together.

    The slicing parameters are removed regardless of signature (this
    key is only for de-duplication, never fetched), so the dozens of
    ``range=`` requests a player makes collapse into one registry
    entry. Other URLs key on themselves verbatim.
    """
    detection = classify(url)
    if detection.kind is not MediaKind.SEGMENT_STREAM:
        return url
    parsed = urlparse(url)
    kept = [
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if key.lower() not in RANGE_PARAMS
    ]
    return urlunparse(parsed._replace(query=urlencode(kept)))


#: Container extension by MIME type, for naming segment-stream and
#: direct downloads whose URL path has no filename.
MIME_EXTENSIONS = {
    "video/mp4": "mp4",
    "video/webm": "webm",
    "video/x-matroska": "mkv",
    "video/quicktime": "mov",
    "video/3gpp": "3gp",
    "audio/mp4": "m4a",
    "audio/mpeg": "mp3",
    "audio/webm": "webm",
    "audio/ogg": "ogg",
    "audio/opus": "opus",
    "audio/aac": "aac",
    "audio/flac": "flac",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
}


def extension_for_mime(mime: str | None) -> str | None:
    if not mime:
        return None
    return MIME_EXTENSIONS.get(mime.split(";", 1)[0].strip().lower())
