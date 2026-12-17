"""Segment planning and dynamic splitting edge cases."""

from novafetch.engine.models import Segment
from novafetch.engine.planner import plan_segments, split_segment

MIB = 1024 * 1024


def assert_covers(segments: list[Segment], total: int) -> None:
    position = 0
    for seg in segments:
        assert seg.start == position
        assert seg.end > seg.start
        position = seg.end
    assert position == total


def test_empty_file_has_no_segments():
    assert plan_segments(0, 8) == []


def test_small_file_gets_one_segment():
    segments = plan_segments(500 * 1024, connections=8, min_segment_size=MIB)
    assert len(segments) == 1
    assert_covers(segments, 500 * 1024)


def test_exact_division():
    segments = plan_segments(8 * MIB, connections=8, min_segment_size=MIB)
    assert len(segments) == 8
    assert all(seg.length == MIB for seg in segments)
    assert_covers(segments, 8 * MIB)


def test_min_segment_size_caps_segment_count():
    # 3 MiB file, 1 MiB minimum -> at most 3 segments even with 32 conns.
    segments = plan_segments(3 * MIB, connections=32, min_segment_size=MIB)
    assert len(segments) == 3
    assert_covers(segments, 3 * MIB)


def test_connections_clamped_to_32():
    segments = plan_segments(64 * MIB, connections=100, min_segment_size=MIB)
    assert len(segments) == 32
    assert_covers(segments, 64 * MIB)


def test_single_connection():
    segments = plan_segments(10 * MIB, connections=1, min_segment_size=MIB)
    assert len(segments) == 1
    assert_covers(segments, 10 * MIB)


def test_uneven_division_differs_by_at_most_one_byte():
    total = 10 * MIB + 3
    segments = plan_segments(total, connections=4, min_segment_size=MIB)
    lengths = [seg.length for seg in segments]
    assert max(lengths) - min(lengths) <= 1
    assert_covers(segments, total)


def test_split_steals_tail_of_remaining():
    segment = Segment(start=0, end=4 * MIB, downloaded=MIB)
    tail = split_segment(segment, min_remaining=512 * 1024)
    assert tail is not None
    # Split point is the midpoint of the remaining 3 MiB.
    assert segment.end == MIB + (3 * MIB) // 2
    assert tail.start == segment.end
    assert tail.end == 4 * MIB
    assert tail.downloaded == 0
    assert segment.downloaded == MIB  # already-fetched bytes untouched
    assert segment.remaining + tail.remaining == 3 * MIB


def test_split_refused_when_too_little_remains():
    segment = Segment(start=0, end=MIB, downloaded=MIB - 1000)
    assert split_segment(segment, min_remaining=512 * 1024) is None
    assert segment.end == MIB  # unchanged


def test_split_refused_when_complete():
    segment = Segment(start=0, end=MIB, downloaded=MIB)
    assert split_segment(segment, min_remaining=1) is None


def test_repeated_splits_still_cover_file():
    segments = plan_segments(16 * MIB, connections=2, min_segment_size=MIB)
    for _ in range(6):
        largest = max(segments, key=lambda s: s.remaining)
        tail = split_segment(largest, min_remaining=256 * 1024)
        assert tail is not None
        segments.append(tail)
    assert_covers(sorted(segments, key=lambda s: s.start), 16 * MIB)
