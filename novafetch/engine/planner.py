"""Segment planning and dynamic splitting (work stealing).

A file starts split into up to ``connections`` contiguous segments. When a
worker finishes early it steals the tail of the largest remaining segment
via :func:`split_segment`, so one slow connection never stalls the end of a
download.
"""

from __future__ import annotations

from .models import Segment

#: Segments smaller than this are not worth a separate connection.
DEFAULT_MIN_SEGMENT_SIZE = 1024 * 1024  # 1 MiB

#: A segment is only split when at least this many bytes remain, so both
#: halves stay large enough to amortise a new HTTP request.
DEFAULT_MIN_SPLIT_REMAINING = 512 * 1024  # 512 KiB

MAX_CONNECTIONS = 32


def plan_segments(
    total_size: int,
    connections: int,
    min_segment_size: int = DEFAULT_MIN_SEGMENT_SIZE,
) -> list[Segment]:
    """Split ``[0, total_size)`` into contiguous segments.

    The segment count is ``connections`` (clamped to 1..32), reduced so no
    segment is smaller than ``min_segment_size`` — a 3 MiB file with the
    1 MiB default gets at most 3 segments however many connections were
    requested. Segments differ in length by at most one byte.
    """
    if total_size <= 0:
        return []
    connections = max(1, min(MAX_CONNECTIONS, int(connections)))
    min_segment_size = max(1, int(min_segment_size))
    count = min(connections, max(1, total_size // min_segment_size))

    base, remainder = divmod(total_size, count)
    segments: list[Segment] = []
    offset = 0
    for index in range(count):
        length = base + (1 if index < remainder else 0)
        segments.append(Segment(start=offset, end=offset + length))
        offset += length
    return segments


def split_segment(
    segment: Segment,
    min_remaining: int = DEFAULT_MIN_SPLIT_REMAINING,
) -> Segment | None:
    """Steal the tail of ``segment``'s remaining bytes as a new segment.

    The split point is the midpoint of the *remaining* (not yet downloaded)
    portion, so bytes already on disk are never reassigned. ``segment`` is
    mutated in place — its ``end`` shrinks to the split point — and the new
    tail segment is returned. Returns ``None`` when too little remains to
    be worth splitting.

    Safe to call while another worker is downloading ``segment``: asyncio is
    single-threaded, this function never awaits, and the owning worker
    re-checks ``segment.end`` after every chunk before writing.
    """
    remaining = segment.remaining
    if remaining < max(2, min_remaining):
        return None
    split_at = segment.next_offset + remaining // 2
    if split_at <= segment.next_offset or split_at >= segment.end:
        return None
    tail = Segment(start=split_at, end=segment.end)
    segment.end = split_at
    return tail
