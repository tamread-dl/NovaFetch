"""Unit tests for the per-host connection limiter."""

from __future__ import annotations

import asyncio

import pytest

from novafetch.engine.hostlimit import HostConnectionLimiter, host_key


def test_host_key_normalisation():
    assert host_key("http://Example.COM/file.bin") == ("http", "example.com", 80)
    assert host_key("https://example.com:443/file.bin") == (
        "https",
        "example.com",
        443,
    )
    assert host_key("http://127.0.0.1:8080/file.bin") == ("http", "127.0.0.1", 8080)
    # Scheme is part of the key: http and https are separate origins.
    assert host_key("http://example.com/") != host_key("https://example.com/")


def test_cap_blocks_until_release():
    async def scenario():
        limiter = HostConnectionLimiter(default_cap=2)
        key = host_key("http://example.com/file.bin")
        await limiter.acquire(key)
        await limiter.acquire(key)
        waiter = asyncio.create_task(limiter.acquire(key))
        await asyncio.sleep(0.05)
        assert not waiter.done()
        assert limiter.in_use(key) == 2
        await limiter.release(key)
        await asyncio.wait_for(waiter, timeout=1)
        assert limiter.in_use(key) == 2
        await limiter.release(key)
        await limiter.release(key)
        assert limiter.in_use(key) == 0

    asyncio.run(scenario())


def test_differing_caps_share_one_count():
    async def scenario():
        limiter = HostConnectionLimiter(default_cap=16)
        key = host_key("http://example.com/file.bin")
        for _ in range(3):
            await limiter.acquire(key, cap=16)
        # A cap-4 waiter may proceed while the total is below 4...
        await asyncio.wait_for(limiter.acquire(key, cap=4), timeout=1)
        assert limiter.in_use(key) == 4
        # ...but never pushes the host total above its own cap.
        waiter = asyncio.create_task(limiter.acquire(key, cap=4))
        await asyncio.sleep(0.05)
        assert not waiter.done()
        await limiter.release(key)
        await asyncio.wait_for(waiter, timeout=1)
        assert limiter.in_use(key) == 4

    asyncio.run(scenario())


def test_cancelled_waiter_leaks_nothing():
    async def scenario():
        limiter = HostConnectionLimiter(default_cap=1)
        key = host_key("http://example.com/file.bin")
        await limiter.acquire(key)
        waiter = asyncio.create_task(limiter.acquire(key))
        await asyncio.sleep(0.05)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert limiter.in_use(key) == 1  # only the original holder
        await limiter.release(key)
        # Limiter still fully functional after the cancellation.
        await asyncio.wait_for(limiter.acquire(key), timeout=1)
        await limiter.release(key)
        assert limiter.in_use(key) == 0

    asyncio.run(scenario())


def test_slot_context_manager_releases_on_error():
    async def scenario():
        limiter = HostConnectionLimiter(default_cap=1)
        key = host_key("http://example.com/file.bin")
        with pytest.raises(RuntimeError):
            async with limiter.slot(key):
                assert limiter.in_use(key) == 1
                raise RuntimeError("boom")
        assert limiter.in_use(key) == 0

    asyncio.run(scenario())


def test_independent_hosts_do_not_block_each_other():
    async def scenario():
        limiter = HostConnectionLimiter(default_cap=1)
        await limiter.acquire(host_key("http://a.example/file"))
        # Different host: its own cap, no waiting.
        await asyncio.wait_for(
            limiter.acquire(host_key("http://b.example/file")), timeout=1
        )

    asyncio.run(scenario())


def test_limiter_survives_sequential_event_loops():
    # The process-wide singleton outlives asyncio.run() calls (CLI, tests);
    # an idle limiter rebinds to the new loop instead of failing.
    limiter = HostConnectionLimiter(default_cap=1)
    key = host_key("http://example.com/file.bin")

    async def use_once():
        async with limiter.slot(key):
            assert limiter.in_use(key) == 1
        assert limiter.in_use(key) == 0

    asyncio.run(use_once())
    asyncio.run(use_once())
