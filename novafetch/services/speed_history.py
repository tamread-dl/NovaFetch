"""Speed history ring buffer for the speed graph (Stage 7).

Pure logic, no Qt: the main window samples overall speed twice a
second into a ~2-minute window; the graph widget paints whatever
this holds. Per-download mini-graphs reuse the same buffer.
"""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Callable


class SpeedHistory:
    """Time-windowed (timestamp, bytes/sec) samples."""

    def __init__(
        self,
        window_seconds: float = 120.0,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.window_seconds = max(1.0, float(window_seconds))
        self._clock = clock
        self._samples: deque[tuple[float, float]] = deque()

    def push(self, speed_bps: float, *, at: float | None = None) -> None:
        now = self._clock() if at is None else at
        self._samples.append((now, max(0.0, float(speed_bps))))
        self._prune(now)

    def _prune(self, now: float) -> None:
        cutoff = now - self.window_seconds
        while self._samples and self._samples[0][0] < cutoff:
            self._samples.popleft()

    def samples(self) -> list[tuple[float, float]]:
        self._prune(self._clock())
        return list(self._samples)

    @property
    def current(self) -> float:
        return self._samples[-1][1] if self._samples else 0.0

    @property
    def peak(self) -> float:
        return max((speed for _t, speed in self._samples), default=0.0)

    def __len__(self) -> int:
        return len(self._samples)

    def clear(self) -> None:
        self._samples.clear()
