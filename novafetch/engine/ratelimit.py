"""Async token-bucket rate limiting.

One bucket can be shared across all downloads (global bandwidth cap) while
each download may additionally have its own bucket (per-download cap);
workers acquire tokens from both before writing each chunk.
"""

from __future__ import annotations

import asyncio
import time


class TokenBucket:
    """A continuously-refilling token bucket, safe for concurrent acquirers.

    ``rate_bps`` is the sustained rate in bytes/second; ``None`` or ``0``
    means unlimited. The bucket holds at most one second's worth of tokens
    (the burst allowance) and starts full, so short downloads are not
    penalised but the sustained rate is honoured.

    Acquirers reserve tokens under a lock and may drive the balance
    negative; the wait for a reservation is ``debt / rate``. This keeps
    concurrent workers fairly ordered without a central scheduler.
    """

    def __init__(self, rate_bps: float | None) -> None:
        self._rate = float(rate_bps) if rate_bps else 0.0
        self._capacity = self._rate  # one second of burst
        self._tokens = self._capacity
        self._updated = time.monotonic()
        self._lock = asyncio.Lock()

    @property
    def rate_bps(self) -> float:
        """Current sustained rate in bytes/second (0 = unlimited)."""
        return self._rate

    @property
    def is_unlimited(self) -> bool:
        return self._rate <= 0

    def set_rate(self, rate_bps: float | None) -> None:
        """Change the sustained rate; takes effect for future acquires."""
        self._refill()
        self._rate = float(rate_bps) if rate_bps else 0.0
        self._capacity = self._rate
        self._tokens = min(self._tokens, self._capacity)

    def _refill(self) -> None:
        now = time.monotonic()
        if self._rate > 0:
            self._tokens = min(
                self._capacity, self._tokens + (now - self._updated) * self._rate
            )
        self._updated = now

    async def acquire(self, amount: int) -> None:
        """Wait until ``amount`` bytes may be transferred.

        Requests larger than the burst capacity are allowed; they simply
        wait proportionally longer (the balance goes negative).
        """
        if self._rate <= 0 or amount <= 0:
            return
        async with self._lock:
            self._refill()
            self._tokens -= amount
            wait = -self._tokens / self._rate if self._tokens < 0 else 0.0
        if wait > 0:
            await asyncio.sleep(wait)
