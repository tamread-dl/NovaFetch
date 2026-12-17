"""DASH MPD parsing (ISO/IEC 23009-1 subset NovaFetch needs).

Parses static MPDs: Periods, AdaptationSets (audio/video/text),
Representations (bandwidth/resolution/codecs), and segment
addressing via ``SegmentTemplate`` (``$Number$`` / ``$Time$`` /
``$Bandwidth$`` / ``$RepresentationID$``, incl. ``%0Nd`` widths and
``$$`` escapes) with ``SegmentTimeline``, ``SegmentList``, and basic
``SegmentBase``. ``BaseURL`` is resolved at MPD / Period /
AdaptationSet / Representation levels.

Policy:

- Any ``ContentProtection`` element (any level) raises
  :class:`~novafetch.media.models.DrmProtectedError`. That element
  is how Widevine/PlayReady/FairPlay (and CENC generally) is
  signalled; NovaFetch does not bypass DRM.
- Dynamic (live) MPDs (``type="dynamic"``) raise
  :class:`~novafetch.media.models.LiveStreamError`: NovaFetch
  downloads complete VOD assets, it does not record live streams.
  Static-only support is deliberate and documented.
- Segment counts for ``SegmentTemplate`` without a timeline are
  derived from the presentation/period duration; a template whose
  count cannot be determined is a clear parse error, not a guess.
"""

from __future__ import annotations

import math
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from urllib.parse import urljoin

from .models import (
    DRM_REFUSAL_MESSAGE,
    DrmProtectedError,
    LiveStreamError,
    MediaError,
)


@dataclass(frozen=True)
class DashSegment:
    url: str
    duration: float | None = None
    number: int | None = None
    time: int | None = None
    #: (offset, length) for SegmentList mediaRange / SegmentBase.
    byte_range: tuple[int, int] | None = None


@dataclass(frozen=True)
class _SegmentTemplate:
    media: str | None = None
    initialization: str | None = None
    start_number: int = 1
    timescale: int = 1
    duration: int | None = None
    presentation_time_offset: int = 0
    timeline: tuple[tuple[int | None, int, int], ...] = ()  # (t, d, r)

    def merged(self, other: "_SegmentTemplate | None") -> "_SegmentTemplate":
        """Inherit unset fields from a parent-level template."""
        if other is None:
            return self
        return _SegmentTemplate(
            media=self.media or other.media,
            initialization=self.initialization or other.initialization,
            start_number=self.start_number,
            timescale=self.timescale if self.timescale != 1 else other.timescale,
            duration=self.duration if self.duration is not None else other.duration,
            presentation_time_offset=self.presentation_time_offset,
            timeline=self.timeline or other.timeline,
        )


@dataclass
class DashRepresentation:
    id: str
    bandwidth: int | None = None
    width: int | None = None
    height: int | None = None
    codecs: str | None = None
    mime_type: str | None = None
    frame_rate: float | None = None
    audio_sampling_rate: int | None = None
    base_url: str = ""
    #: Filled by the parser: init segment URL + media segments.
    initialization_url: str | None = None
    initialization_range: tuple[int, int] | None = None
    segments: list[DashSegment] = field(default_factory=list)

    @property
    def total_duration(self) -> float | None:
        durations = [s.duration for s in self.segments if s.duration]
        return sum(durations) if durations else None


@dataclass
class DashAdaptationSet:
    id: str | None
    content_type: str | None  # video | audio | text | ...
    mime_type: str | None
    codecs: str | None
    lang: str | None
    representations: list[DashRepresentation] = field(default_factory=list)
    period_index: int = 0

    @property
    def is_video(self) -> bool:
        return (self.content_type or "").startswith("video") or (
            self.mime_type or ""
        ).startswith("video/")

    @property
    def is_audio(self) -> bool:
        return (self.content_type or "").startswith("audio") or (
            self.mime_type or ""
        ).startswith("audio/")


@dataclass
class DashManifest:
    base_url: str
    duration_seconds: float | None
    adaptation_sets: list[DashAdaptationSet]
    is_dynamic: bool = False
    profiles: str | None = None

    @property
    def video_sets(self) -> list[DashAdaptationSet]:
        return [s for s in self.adaptation_sets if s.is_video]

    @property
    def audio_sets(self) -> list[DashAdaptationSet]:
        return [s for s in self.adaptation_sets if s.is_audio]

    def representation(self, rep_id: str | None) -> DashRepresentation | None:
        for adaptation in self.adaptation_sets:
            for rep in adaptation.representations:
                if rep.id == rep_id:
                    return rep
        return None

    def best_audio(self) -> DashRepresentation | None:
        reps = [
            rep
            for adaptation in self.audio_sets
            for rep in adaptation.representations
        ]
        if not reps:
            return None
        return max(reps, key=lambda r: r.bandwidth or 0)


# ---------------------------------------------------------------------------
# XML helpers (namespace-agnostic: match on local names)
# ---------------------------------------------------------------------------


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _children(element: ET.Element, name: str) -> list[ET.Element]:
    return [child for child in element if _local(child.tag) == name]


def _child(element: ET.Element, name: str) -> ET.Element | None:
    for child in element:
        if _local(child.tag) == name:
            return child
    return None


def _base_url(element: ET.Element, parent_base: str) -> str:
    node = _child(element, "BaseURL")
    if node is not None and node.text and node.text.strip():
        return urljoin(parent_base, node.text.strip())
    return parent_base


def _int_attr(element: ET.Element, name: str) -> int | None:
    value = element.get(name)
    if value is None:
        return None
    try:
        return int(float(value))
    except ValueError:
        return None


def _frame_rate(element: ET.Element) -> float | None:
    value = element.get("frameRate")
    if not value:
        return None
    try:
        if "/" in value:
            num, _, den = value.partition("/")
            return float(num) / float(den) if float(den) else None
        return float(value)
    except ValueError:
        return None


_DURATION_RE = re.compile(
    r"^P(?:(?P<days>\d+(?:\.\d+)?)D)?"
    r"(?:T(?:(?P<hours>\d+(?:\.\d+)?)H)?"
    r"(?:(?P<minutes>\d+(?:\.\d+)?)M)?"
    r"(?:(?P<seconds>\d+(?:\.\d+)?)S)?)?$"
)


def parse_iso8601_duration(value: str | None) -> float | None:
    """``PT1H2M3.5S`` -> seconds. None if absent/unparseable."""
    if not value:
        return None
    match = _DURATION_RE.match(value.strip())
    if not match:
        return None
    parts = {k: float(v or 0) for k, v in match.groupdict().items()}
    return (
        parts["days"] * 86400
        + parts["hours"] * 3600
        + parts["minutes"] * 60
        + parts["seconds"]
    )


def _parse_range(value: str | None) -> tuple[int, int] | None:
    """``start-end`` (inclusive end) -> (offset, length)."""
    if not value or "-" not in value:
        return None
    start_s, _, end_s = value.partition("-")
    try:
        start, end = int(start_s), int(end_s)
    except ValueError:
        return None
    if end < start:
        return None
    return start, end - start + 1


# ---------------------------------------------------------------------------
# Segment addressing
# ---------------------------------------------------------------------------

_TEMPLATE_RE = re.compile(
    r"\$(Number|Time|Bandwidth|RepresentationID)(%0\d+d)?\$|\$\$"
)


def expand_template(
    template: str,
    *,
    representation_id: str,
    bandwidth: int | None,
    number: int | None = None,
    time: int | None = None,
) -> str:
    """Expand $...$ identifiers in a SegmentTemplate URL."""

    def replace(match: re.Match) -> str:
        if match.group(0) == "$$":
            return "$"
        name, width = match.group(1), match.group(2)
        value: object = {
            "Number": number,
            "Time": time,
            "Bandwidth": bandwidth,
            "RepresentationID": representation_id,
        }[name]
        if value is None:
            raise MediaError(
                f"DASH segment template uses ${name}$ but no value "
                "is available for it."
            )
        if width and isinstance(value, int):
            return format(value, width[1:])  # "%05d" -> "05d"
        return str(value)

    return _TEMPLATE_RE.sub(replace, template)


def _parse_template(element: ET.Element | None) -> _SegmentTemplate | None:
    if element is None:
        return None
    timeline: list[tuple[int | None, int, int]] = []
    timeline_node = _child(element, "SegmentTimeline")
    if timeline_node is not None:
        for s_node in _children(timeline_node, "S"):
            d = _int_attr(s_node, "d")
            if d is None:
                continue
            timeline.append(
                (_int_attr(s_node, "t"), d, _int_attr(s_node, "r") or 0)
            )
    return _SegmentTemplate(
        media=element.get("media"),
        initialization=element.get("initialization"),
        start_number=_int_attr(element, "startNumber") or 1,
        timescale=_int_attr(element, "timescale") or 1,
        duration=_int_attr(element, "duration"),
        presentation_time_offset=(
            _int_attr(element, "presentationTimeOffset") or 0
        ),
        timeline=tuple(timeline),
    )


def _template_segments(
    template: _SegmentTemplate,
    *,
    rep: DashRepresentation,
    period_duration: float | None,
) -> tuple[str | None, list[DashSegment]]:
    init_url = None
    if template.initialization:
        init_url = urljoin(
            rep.base_url,
            expand_template(
                template.initialization,
                representation_id=rep.id,
                bandwidth=rep.bandwidth,
            ),
        )
    if not template.media:
        raise MediaError("DASH SegmentTemplate has no media template.")
    segments: list[DashSegment] = []
    number = template.start_number

    def add(time_value: int | None, duration_units: int | None) -> None:
        nonlocal number
        url = urljoin(
            rep.base_url,
            expand_template(
                template.media or "",
                representation_id=rep.id,
                bandwidth=rep.bandwidth,
                number=number,
                time=time_value,
            ),
        )
        segments.append(
            DashSegment(
                url=url,
                duration=(
                    duration_units / template.timescale
                    if duration_units
                    else None
                ),
                number=number,
                time=time_value,
            )
        )
        number += 1

    if template.timeline:
        current_time: int | None = None
        entries = list(template.timeline)
        for index, (t_value, d_value, r_value) in enumerate(entries):
            if t_value is not None:
                current_time = t_value
            elif current_time is None:
                current_time = template.presentation_time_offset
            repeats = r_value
            if repeats < 0:
                # Repeat until the next S start or the period end.
                if index + 1 < len(entries) and entries[index + 1][0] is not None:
                    end_time = entries[index + 1][0] or current_time
                elif period_duration is not None:
                    end_time = int(
                        period_duration * template.timescale
                    ) + template.presentation_time_offset
                else:
                    raise MediaError(
                        "DASH SegmentTimeline repeats indefinitely "
                        "(r=-1) with no period duration to bound it."
                    )
                repeats = max(
                    0, math.ceil((end_time - current_time) / d_value) - 1
                )
            for _ in range(repeats + 1):
                add(current_time, d_value)
                current_time += d_value
    elif template.duration:
        if period_duration is None:
            raise MediaError(
                "DASH SegmentTemplate with fixed duration needs a "
                "presentation/period duration to count segments; "
                "this MPD does not provide one."
            )
        segment_seconds = template.duration / template.timescale
        count = max(1, math.ceil(period_duration / segment_seconds - 1e-9))
        for i in range(count):
            add(
                template.presentation_time_offset + i * template.duration,
                template.duration,
            )
    else:
        raise MediaError(
            "DASH SegmentTemplate has neither a SegmentTimeline nor "
            "a fixed duration; cannot enumerate segments."
        )
    return init_url, segments


def _list_segments(
    element: ET.Element, rep: DashRepresentation
) -> tuple[str | None, tuple[int, int] | None, list[DashSegment]]:
    init_url = None
    init_range = None
    init_node = _child(element, "Initialization")
    if init_node is not None and init_node.get("sourceURL"):
        init_url = urljoin(rep.base_url, init_node.get("sourceURL") or "")
        init_range = _parse_range(init_node.get("range"))
    segments: list[DashSegment] = []
    for index, node in enumerate(_children(element, "SegmentURL")):
        media = node.get("media")
        if not media:
            continue
        segments.append(
            DashSegment(
                url=urljoin(rep.base_url, media),
                number=index + 1,
                byte_range=_parse_range(node.get("mediaRange")),
            )
        )
    return init_url, init_range, segments


def _base_segments(
    element: ET.Element, rep: DashRepresentation
) -> tuple[str | None, tuple[int, int] | None, list[DashSegment]]:
    """SegmentBase: one file (the Representation BaseURL)."""
    init_url = None
    init_range = None
    init_node = _child(element, "Initialization")
    if init_node is not None:
        if init_node.get("sourceURL"):
            init_url = urljoin(
                rep.base_url, init_node.get("sourceURL") or ""
            )
        init_range = _parse_range(init_node.get("range"))
    segments = [DashSegment(url=rep.base_url, number=1)]
    return init_url, init_range, segments


# ---------------------------------------------------------------------------
# MPD parsing
# ---------------------------------------------------------------------------


def _check_drm(root: ET.Element) -> None:
    for element in root.iter():
        if _local(element.tag) == "ContentProtection":
            scheme = element.get("schemeIdUri") or "unknown scheme"
            raise DrmProtectedError(
                f"{DRM_REFUSAL_MESSAGE} "
                f"(DASH ContentProtection: {scheme})"
            )


def parse_mpd(text: str, base_url: str) -> DashManifest:
    """Parse a static MPD; refuse DRM and dynamic/live manifests."""
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise MediaError(f"Not a valid DASH manifest (MPD): {exc}") from exc
    if _local(root.tag) != "MPD":
        raise MediaError("Not a DASH manifest (root element is not MPD).")
    _check_drm(root)
    if (root.get("type") or "static").lower() == "dynamic":
        raise LiveStreamError(
            "This is a live (dynamic) DASH stream. NovaFetch "
            "downloads complete on-demand streams, not live ones."
        )

    mpd_base = _base_url(root, base_url)
    total_duration = parse_iso8601_duration(
        root.get("mediaPresentationDuration")
    )
    adaptation_sets: list[DashAdaptationSet] = []

    periods = _children(root, "Period") or [root]
    for period_index, period in enumerate(periods):
        period_base = _base_url(period, mpd_base)
        period_duration = (
            parse_iso8601_duration(period.get("duration"))
            or total_duration
        )
        period_template = _parse_template(_child(period, "SegmentTemplate"))
        for adaptation_node in _children(period, "AdaptationSet"):
            adaptation_base = _base_url(adaptation_node, period_base)
            adaptation_template = _parse_template(
                _child(adaptation_node, "SegmentTemplate")
            )
            if adaptation_template is not None and period_template:
                adaptation_template = adaptation_template.merged(
                    period_template
                )
            elif adaptation_template is None:
                adaptation_template = period_template
            adaptation_list = _child(adaptation_node, "SegmentList")
            adaptation_base_node = _child(adaptation_node, "SegmentBase")

            mime_type = adaptation_node.get("mimeType")
            content_type = adaptation_node.get("contentType")
            if not content_type and mime_type:
                content_type = mime_type.split("/", 1)[0]
            adaptation = DashAdaptationSet(
                id=adaptation_node.get("id"),
                content_type=content_type,
                mime_type=mime_type,
                codecs=adaptation_node.get("codecs"),
                lang=adaptation_node.get("lang"),
                period_index=period_index,
            )
            for rep_node in _children(adaptation_node, "Representation"):
                rep = DashRepresentation(
                    id=rep_node.get("id") or "",
                    bandwidth=_int_attr(rep_node, "bandwidth"),
                    width=_int_attr(rep_node, "width"),
                    height=_int_attr(rep_node, "height"),
                    codecs=rep_node.get("codecs") or adaptation.codecs,
                    mime_type=rep_node.get("mimeType") or mime_type,
                    frame_rate=_frame_rate(rep_node),
                    audio_sampling_rate=_int_attr(
                        rep_node, "audioSamplingRate"
                    ),
                    base_url=_base_url(rep_node, adaptation_base),
                )
                rep_template = _parse_template(
                    _child(rep_node, "SegmentTemplate")
                )
                template = (
                    rep_template.merged(adaptation_template)
                    if rep_template is not None
                    else adaptation_template
                )
                rep_list = _child(rep_node, "SegmentList")
                if rep_list is None:
                    rep_list = adaptation_list
                rep_base_node = _child(rep_node, "SegmentBase")
                if rep_base_node is None:
                    rep_base_node = adaptation_base_node
                if template is not None and template.media:
                    (
                        rep.initialization_url,
                        rep.segments,
                    ) = _template_segments(
                        template,
                        rep=rep,
                        period_duration=period_duration,
                    )
                elif rep_list is not None:
                    (
                        rep.initialization_url,
                        rep.initialization_range,
                        rep.segments,
                    ) = _list_segments(rep_list, rep)
                elif rep_base_node is not None:
                    (
                        rep.initialization_url,
                        rep.initialization_range,
                        rep.segments,
                    ) = _base_segments(rep_base_node, rep)
                else:
                    raise MediaError(
                        "DASH representation "
                        f"{rep.id or '(unnamed)'} has no segment "
                        "addressing (SegmentTemplate/List/Base)."
                    )
                if not rep.segments:
                    raise MediaError(
                        f"DASH representation {rep.id or '(unnamed)'} "
                        "has no segments."
                    )
                adaptation.representations.append(rep)
            if adaptation.representations:
                adaptation_sets.append(adaptation)

    if not adaptation_sets:
        raise MediaError("DASH manifest contains no adaptation sets.")
    return DashManifest(
        base_url=mpd_base,
        duration_seconds=total_duration,
        adaptation_sets=adaptation_sets,
        is_dynamic=False,
        profiles=root.get("profiles"),
    )
