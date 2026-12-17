"""Retry policy: exponential backoff with jitter, honouring Retry-After."""

from __future__ import annotations

import random
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

#: HTTP statuses worth retrying (transient server/overload conditions).
RETRYABLE_STATUSES = frozenset({408, 425, 429, 500, 502, 503, 504})

#: Never wait longer than this for a single retry, even if the server asks.
MAX_RETRY_AFTER_SECONDS = 120.0


def is_retryable_status(status: int) -> bool:
    """True if an HTTP status represents a transient failure."""
    return status in RETRYABLE_STATUSES


def parse_retry_after(value: str | None) -> float | None:
    """Parse a ``Retry-After`` header (delta-seconds or HTTP-date).

    Returns seconds to wait, or ``None`` if absent/unparseable.
    """
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())


@dataclass
class RetryPolicy:
    """Exponential backoff: ``base_delay * 2**attempt``, capped, jittered.

    A server-provided ``Retry-After`` overrides the computed delay (still
    capped at :data:`MAX_RETRY_AFTER_SECONDS` so a hostile or broken server
    cannot park a download forever).
    """

    base_delay: float = 0.5
    max_delay: float = 30.0
    jitter: float = 0.25  # fraction of the delay randomised, ±

    def delay_for(self, attempt: int, retry_after: float | None = None) -> float:
        """Seconds to wait before retry number ``attempt`` (0-based)."""
        if retry_after is not None:
            return min(max(0.0, retry_after), MAX_RETRY_AFTER_SECONDS)
        delay = min(self.max_delay, self.base_delay * (2**attempt))
        if self.jitter > 0:
            delay *= random.uniform(1.0 - self.jitter, 1.0 + self.jitter)
        return max(0.0, delay)
