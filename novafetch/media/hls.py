"""HLS playlist parsing (RFC 8216 subset NovaFetch needs).

Parses master playlists (``EXT-X-STREAM-INF`` variants,
``EXT-X-MEDIA`` audio/video/subtitle renditions) and media playlists
(segments, ``EXT-X-BYTERANGE``, ``EXT-X-DISCONTINUITY``,
``EXT-X-MAP`` init segments, ``EXT-X-KEY``).

Encryption policy:

- ``METHOD=NONE`` and ``METHOD=AES-128`` (key URI + optional IV,
  identity key format) are supported; AES-128 decryption lives in
  the media downloader and needs the optional ``cryptography``
  package.
- ``METHOD=SAMPLE-AES`` / ``SAMPLE-AES-CTR``, ``skd://`` key URIs
  (FairPlay), and any non-identity ``KEYFORMAT`` (Widevine /
  PlayReady / FairPlay signalling) raise
  :class:`~novafetch.media.models.DrmProtectedError`. NovaFetch does
  not bypass DRM — see ``media/models.py``.
- Any other METHOD is refused as unsupported rather than guessed at.

Live playlists (no ``EXT-X-ENDLIST``) parse fine but are flagged
``is_live``; the downloader refuses them (no complete file exists).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import urljoin

from .models import DRM_REFUSAL_MESSAGE, DrmProtectedError, MediaError

#: KEYFORMAT values that mean "plain AES-128, key as served".
_IDENTITY_KEY_FORMATS = {None, "", "identity"}


@dataclass(frozen=True)
class HlsKey:
    """One EXT-X-KEY declaration."""

    method: str  # NONE | AES-128 (others raise at parse time)
    uri: str | None = None
    iv: bytes | None = None
    key_format: str | None = None

    @property
    def is_encrypted(self) -> bool:
        return self.method == "AES-128"


@dataclass(frozen=True)
class HlsSegment:
    uri: str
    duration: float
    title: str = ""
    #: (offset, length) when EXT-X-BYTERANGE applies.
    byte_range: tuple[int, int] | None = None
    discontinuity: bool = False
    #: Key in force for this segment (None = unencrypted).
    key: HlsKey | None = None
    #: Media sequence number (for implicit-IV derivation).
    sequence: int = 0

    def iv_for(self) -> bytes | None:
        """AES-128 IV: explicit, else sequence number (RFC 8216 §5.2)."""
        if self.key is None or not self.key.is_encrypted:
            return None
        if self.key.iv is not None:
            return self.key.iv
        return self.sequence.to_bytes(16, "big")


@dataclass(frozen=True)
class HlsMediaPlaylist:
    segments: tuple[HlsSegment, ...]
    target_duration: float | None = None
    media_sequence: int = 0
    playlist_type: str | None = None
    endlist: bool = False
    version: int | None = None
    #: EXT-X-MAP init segment (fMP4), with optional byte range.
    map_uri: str | None = None
    map_byte_range: tuple[int, int] | None = None

    @property
    def is_live(self) -> bool:
        return not self.endlist

    @property
    def total_duration(self) -> float:
        return sum(seg.duration for seg in self.segments)

    @property
    def is_encrypted(self) -> bool:
        return any(
            seg.key is not None and seg.key.is_encrypted
            for seg in self.segments
        )


@dataclass(frozen=True)
class HlsVariant:
    """One EXT-X-STREAM-INF (or EXT-X-I-FRAME-STREAM-INF) entry."""

    uri: str
    bandwidth: int | None = None
    average_bandwidth: int | None = None
    width: int | None = None
    height: int | None = None
    codecs: str | None = None
    frame_rate: float | None = None
    audio_group: str | None = None
    video_group: str | None = None
    subtitles_group: str | None = None
    name: str | None = None
    iframe_only: bool = False


@dataclass(frozen=True)
class HlsRendition:
    """One EXT-X-MEDIA entry (audio/video/subtitles rendition)."""

    type: str  # AUDIO | VIDEO | SUBTITLES | CLOSED-CAPTIONS
    group_id: str
    name: str
    uri: str | None = None
    language: str | None = None
    default: bool = False
    autoselect: bool = False
    channels: str | None = None
    forced: bool = False


@dataclass(frozen=True)
class HlsMasterPlaylist:
    variants: tuple[HlsVariant, ...]
    renditions: tuple[HlsRendition, ...] = ()
    version: int | None = None
    independent_segments: bool = False

    def audio_renditions(self, group_id: str | None) -> list[HlsRendition]:
        return [
            r
            for r in self.renditions
            if r.type == "AUDIO" and r.group_id == group_id and r.uri
        ]

    def default_audio(self, group_id: str | None) -> HlsRendition | None:
        """The rendition a player would pick for an audio group."""
        candidates = self.audio_renditions(group_id)
        if not candidates:
            return None
        for rendition in candidates:
            if rendition.default:
                return rendition
        for rendition in candidates:
            if rendition.autoselect:
                return rendition
        return candidates[0]


# ---------------------------------------------------------------------------
# Attribute-list parsing (quoted strings may contain commas / equals)
# ---------------------------------------------------------------------------

_ATTR_RE = re.compile(
    r'([A-Za-z0-9-]+)=("[^"]*"|[^,]*)'
)


def parse_attribute_list(text: str) -> dict[str, str]:
    attrs: dict[str, str] = {}
    for match in _ATTR_RE.finditer(text):
        value = match.group(2)
        if len(value) >= 2 and value.startswith('"') and value.endswith('"'):
            value = value[1:-1]
        attrs[match.group(1).upper()] = value
    return attrs


def _int_attr(attrs: dict[str, str], name: str) -> int | None:
    value = attrs.get(name)
    if value is None:
        return None
    try:
        return int(float(value))
    except ValueError:
        return None


def _float_attr(attrs: dict[str, str], name: str) -> float | None:
    value = attrs.get(name)
    if value is None:
        return None
    try:
        return float(value)
    except ValueError:
        return None


def _bool_attr(attrs: dict[str, str], name: str) -> bool:
    return (attrs.get(name) or "").upper() == "YES"


def _parse_byte_range(value: str) -> tuple[int | None, int] | None:
    """``length[@offset]`` -> (offset-or-None, length)."""
    length_s, _, offset_s = value.partition("@")
    try:
        length = int(length_s)
        offset = int(offset_s) if offset_s else None
    except ValueError:
        return None
    if length <= 0 or (offset is not None and offset < 0):
        return None
    return offset, length


def _parse_iv(value: str | None) -> bytes | None:
    if not value:
        return None
    text = value.strip()
    if text.lower().startswith("0x"):
        text = text[2:]
    try:
        raw = bytes.fromhex(text.rjust(32, "0")[-32:])
    except ValueError:
        return None
    return raw if len(raw) == 16 else None


def _parse_key(attrs: dict[str, str], base_url: str) -> HlsKey | None:
    """Validate an EXT-X-KEY / EXT-X-SESSION-KEY; refuse DRM."""
    method = (attrs.get("METHOD") or "NONE").upper()
    key_format = attrs.get("KEYFORMAT")
    uri = attrs.get("URI")
    if method == "NONE":
        return None
    if (
        method in ("SAMPLE-AES", "SAMPLE-AES-CTR")
        or (uri or "").lower().startswith("skd://")
        or key_format not in _IDENTITY_KEY_FORMATS
    ):
        raise DrmProtectedError(
            f"{DRM_REFUSAL_MESSAGE} "
            f"(HLS key method {method}"
            + (f", key format {key_format}" if key_format else "")
            + ")"
        )
    if method != "AES-128":
        raise MediaError(
            f"Unsupported HLS encryption method {method!r}; "
            "NovaFetch supports unencrypted and AES-128 HLS only."
        )
    if not uri:
        raise MediaError("HLS AES-128 key tag has no URI.")
    return HlsKey(
        method=method,
        uri=urljoin(base_url, uri),
        iv=_parse_iv(attrs.get("IV")),
        key_format=key_format,
    )


def _lines(text: str) -> list[str]:
    lines = [line.strip() for line in text.replace("\r\n", "\n").split("\n")]
    lines = [line for line in lines if line]
    if not lines or lines[0] != "#EXTM3U":
        raise MediaError("Not an HLS playlist (missing #EXTM3U header).")
    return lines


def is_master_playlist(text: str) -> bool:
    return "#EXT-X-STREAM-INF" in text or "#EXT-X-I-FRAME-STREAM-INF" in text


def parse_master_playlist(text: str, base_url: str) -> HlsMasterPlaylist:
    lines = _lines(text)
    variants: list[HlsVariant] = []
    renditions: list[HlsRendition] = []
    version: int | None = None
    independent = False
    pending: dict[str, str] | None = None
    pending_iframe = False

    for line in lines[1:]:
        if line.startswith("#EXT-X-VERSION:"):
            version = _int_attr({"V": line.split(":", 1)[1]}, "V")
        elif line == "#EXT-X-INDEPENDENT-SEGMENTS":
            independent = True
        elif line.startswith("#EXT-X-MEDIA:"):
            attrs = parse_attribute_list(line.split(":", 1)[1])
            renditions.append(
                HlsRendition(
                    type=(attrs.get("TYPE") or "").upper(),
                    group_id=attrs.get("GROUP-ID", ""),
                    name=attrs.get("NAME", ""),
                    uri=(
                        urljoin(base_url, attrs["URI"])
                        if attrs.get("URI")
                        else None
                    ),
                    language=attrs.get("LANGUAGE"),
                    default=_bool_attr(attrs, "DEFAULT"),
                    autoselect=_bool_attr(attrs, "AUTOSELECT"),
                    channels=attrs.get("CHANNELS"),
                    forced=_bool_attr(attrs, "FORCED"),
                )
            )
        elif line.startswith("#EXT-X-STREAM-INF:"):
            pending = parse_attribute_list(line.split(":", 1)[1])
            pending_iframe = False
        elif line.startswith("#EXT-X-I-FRAME-STREAM-INF:"):
            attrs = parse_attribute_list(line.split(":", 1)[1])
            if attrs.get("URI"):
                variants.append(
                    _variant(attrs, urljoin(base_url, attrs["URI"]), True)
                )
        elif line.startswith("#EXT-X-SESSION-KEY:"):
            # Validates (and refuses DRM) even though session keys
            # only pre-declare media-playlist keys.
            _parse_key(parse_attribute_list(line.split(":", 1)[1]), base_url)
        elif line.startswith("#"):
            continue
        elif pending is not None:
            variants.append(
                _variant(pending, urljoin(base_url, line), pending_iframe)
            )
            pending = None

    if not variants:
        raise MediaError("HLS master playlist contains no variants.")
    return HlsMasterPlaylist(
        variants=tuple(variants),
        renditions=tuple(renditions),
        version=version,
        independent_segments=independent,
    )


def _variant(
    attrs: dict[str, str], uri: str, iframe_only: bool
) -> HlsVariant:
    width = height = None
    resolution = attrs.get("RESOLUTION") or ""
    if "x" in resolution.lower():
        w, _, h = resolution.lower().partition("x")
        if w.isdigit() and h.isdigit():
            width, height = int(w), int(h)
    return HlsVariant(
        uri=uri,
        bandwidth=_int_attr(attrs, "BANDWIDTH"),
        average_bandwidth=_int_attr(attrs, "AVERAGE-BANDWIDTH"),
        width=width,
        height=height,
        codecs=attrs.get("CODECS"),
        frame_rate=_float_attr(attrs, "FRAME-RATE"),
        audio_group=attrs.get("AUDIO"),
        video_group=attrs.get("VIDEO"),
        subtitles_group=attrs.get("SUBTITLES"),
        name=attrs.get("NAME"),
        iframe_only=iframe_only,
    )


def parse_media_playlist(text: str, base_url: str) -> HlsMediaPlaylist:
    lines = _lines(text)
    segments: list[HlsSegment] = []
    target_duration: float | None = None
    media_sequence = 0
    playlist_type: str | None = None
    endlist = False
    version: int | None = None
    map_uri: str | None = None
    map_byte_range: tuple[int, int] | None = None

    current_key: HlsKey | None = None
    pending_duration: float | None = None
    pending_title = ""
    pending_range: tuple[int | None, int] | None = None
    pending_discontinuity = False
    # For EXT-X-BYTERANGE without offset: continues where the
    # previous byte-ranged segment of the same resource ended.
    last_range_end: dict[str, int] = {}

    for line in lines[1:]:
        if line.startswith("#EXT-X-TARGETDURATION:"):
            try:
                target_duration = float(line.split(":", 1)[1])
            except ValueError:
                pass
        elif line.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            try:
                media_sequence = int(line.split(":", 1)[1])
            except ValueError:
                pass
        elif line.startswith("#EXT-X-PLAYLIST-TYPE:"):
            playlist_type = line.split(":", 1)[1].strip()
        elif line.startswith("#EXT-X-VERSION:"):
            try:
                version = int(line.split(":", 1)[1])
            except ValueError:
                pass
        elif line == "#EXT-X-ENDLIST":
            endlist = True
        elif line == "#EXT-X-DISCONTINUITY":
            pending_discontinuity = True
        elif line.startswith("#EXT-X-KEY:"):
            current_key = _parse_key(
                parse_attribute_list(line.split(":", 1)[1]), base_url
            )
        elif line.startswith("#EXT-X-MAP:"):
            attrs = parse_attribute_list(line.split(":", 1)[1])
            if attrs.get("URI"):
                map_uri = urljoin(base_url, attrs["URI"])
                if attrs.get("BYTERANGE"):
                    parsed_range = _parse_byte_range(attrs["BYTERANGE"])
                    if parsed_range is not None:
                        offset, length = parsed_range
                        map_byte_range = (offset or 0, length)
        elif line.startswith("#EXT-X-BYTERANGE:"):
            pending_range = _parse_byte_range(line.split(":", 1)[1].strip())
        elif line.startswith("#EXTINF:"):
            duration_s, _, title = line[len("#EXTINF:"):].partition(",")
            try:
                pending_duration = float(duration_s)
            except ValueError:
                pending_duration = 0.0
            pending_title = title.strip()
        elif line.startswith("#"):
            continue
        else:
            uri = urljoin(base_url, line)
            byte_range: tuple[int, int] | None = None
            if pending_range is not None:
                offset, length = pending_range
                if offset is None:
                    offset = last_range_end.get(uri, 0)
                byte_range = (offset, length)
                last_range_end[uri] = offset + length
            segments.append(
                HlsSegment(
                    uri=uri,
                    duration=pending_duration or 0.0,
                    title=pending_title,
                    byte_range=byte_range,
                    discontinuity=pending_discontinuity,
                    key=current_key,
                    sequence=media_sequence + len(segments),
                )
            )
            pending_duration = None
            pending_title = ""
            pending_range = None
            pending_discontinuity = False

    if not segments:
        raise MediaError("HLS media playlist contains no segments.")
    return HlsMediaPlaylist(
        segments=tuple(segments),
        target_duration=target_duration,
        media_sequence=media_sequence,
        playlist_type=playlist_type,
        endlist=endlist,
        version=version,
        map_uri=map_uri,
        map_byte_range=map_byte_range,
    )


def parse_playlist(
    text: str, base_url: str
) -> HlsMasterPlaylist | HlsMediaPlaylist:
    """Parse either playlist kind, dispatching on STREAM-INF."""
    if is_master_playlist(text):
        return parse_master_playlist(text, base_url)
    return parse_media_playlist(text, base_url)
