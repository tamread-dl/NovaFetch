"""Per-host connection caps, shared across all downloads in the process.

IDM-class managers can open 32 connections per file, but two downloads from
the same host must not double that against one origin. This limiter keeps a
count of open connections per host (scheme + host + port) and makes workers
wait for a slot before opening a new connection.

Semantics when downloads disagree about the cap: each waiter carries its own
cap and proceeds only while the host's total in-use count is below it. A
download asking for cap 4 therefore never pushes the host total above 4,
even if another download would allow 16 (it may have to wait for the other
download's connections to drain first — conservative, never harmful).

The default limiter is a process-wide singleton so concurrent
:class:`~novafetch.engine.downloader.Downloader` instances share caps
without wiring; tests and embedders may inject their own instance.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from urllib.parse import urlparse

#: Default maximum concurrent connections to a single host.
DEFAULT_MAX_CONNECTIONS_PER_HOST = 16

_DEFAULT_PORTS = {"http": 80, "https": 443}

#: (scheme, hostname, port) — the unit a cap applies to.
HostKey = tuple[str, str, int]


def host_key(url: str) -> HostKey:
    """Normalise ``url`` to its (scheme, host, port) limiter key."""
    parsed = urlparse(url)
    scheme = (parsed.scheme or "http").lower()
    host = (parsed.hostname or "").lower()
    port = parsed.port or _DEFAULT_PORTS.get(scheme, 80)
    return (scheme, host, port)


class HostConnectionLimiter:
    """Async per-host connection counter with wait-for-slot semantics.

    ``default_cap`` applies when a caller passes ``cap=None``. Acquire is
    cancellation-safe: a waiter cancelled while queued never held a slot,
    so nothing leaks. Release should be shielded by callers that may be
    cancelled mid-cleanup (``await asyncio.shield(limiter.release(key))``).
    """

    def __init__(
        self, default_cap: int = DEFAULT_MAX_CONNECTIONS_PER_HOST
    ) -> None:
        self._default_cap = max(1, int(default_cap))
        self._in_use: dict[HostKey, int] = {}
        self._condition: asyncio.Condition | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    @property
    def default_cap(self) -> int:
        return self._default_cap

    def in_use(self, key: HostKey) -> int:
        """Connections currently held against ``key`` (for tests/logging)."""
        return self._in_use.get(key, 0)

    def _condition_for_current_loop(self) -> asyncio.Condition:
        """Condition bound to the running loop.

        The process-wide singleton outlives individual event loops (CLI
        runs, tests). An idle limiter may therefore be re-bound to a new
        loop; a limiter with slots held by another loop is a programming
        error and raises instead of corrupting counts.
        """
        loop = asyncio.get_running_loop()
        if self._condition is None or self._loop is not loop:
            if self._in_use:
                raise RuntimeError(
                    "HostConnectionLimiter has slots held by another "
                    "event loop; use one limiter per loop or release "
                    "all slots before switching loops."
                )
            self._condition = asyncio.Condition()
            self._loop = loop
        return self._condition

    async def acquire(self, key: HostKey, cap: int | None = None) -> None:
        """Wait until opening one more connection to ``key`` respects ``cap``."""
        effective_cap = max(1, int(cap)) if cap is not None else self._default_cap
        condition = self._condition_for_current_loop()
        async with condition:
            while self._in_use.get(key, 0) >= effective_cap:
                await condition.wait()
            self._in_use[key] = self._in_use.get(key, 0) + 1

    async def release(self, key: HostKey) -> None:
        """Return one slot for ``key`` and wake all waiters to re-check."""
        condition = self._condition_for_current_loop()
        async with condition:
            remaining = self._in_use.get(key, 0) - 1
            if remaining > 0:
                self._in_use[key] = remaining
            else:
                self._in_use.pop(key, None)
            # notify_all (not notify): waiters have different caps/keys,
            # and a cancelled waiter can never swallow the only wakeup.
            condition.notify_all()

    @asynccontextmanager
    async def slot(
        self, key: HostKey, cap: int | None = None
    ) -> AsyncIterator[None]:
        """Hold one connection slot for the duration of the block."""
        await self.acquire(key, cap)
        try:
            yield
        finally:
            await asyncio.shield(self.release(key))


_default_limiter: HostConnectionLimiter | None = None


def default_host_limiter() -> HostConnectionLimiter:
    """The process-wide limiter shared by downloaders that don't inject one."""
    global _default_limiter
    if _default_limiter is None:
        _default_limiter = HostConnectionLimiter()
    return _default_limiter
