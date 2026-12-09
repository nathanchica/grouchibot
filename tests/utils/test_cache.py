import asyncio

import pytest

from utils.cache import AsyncTTLCache


async def test_async_ttl_cache_peek_hit_miss_and_ttl():
    clock = [0.0]
    cache: AsyncTTLCache[str, int] = AsyncTTLCache(maxsize=2, ttl=10.0, timer=lambda: clock[0])

    assert cache.peek("a") == (False, None)
    events: list[str] = []
    calls = 0

    async def _loader() -> int:
        nonlocal calls
        calls += 1
        return calls * 10

    v1 = await cache.get_or_load(
        "a",
        loader=_loader,
        on_hit=lambda: events.append("hit"),
        on_miss=lambda: events.append("miss"),
    )
    assert v1 == 10
    assert cache.peek("a") == (True, 10)

    v2 = await cache.get_or_load(
        "a",
        loader=_loader,
        on_hit=lambda: events.append("hit"),
        on_miss=lambda: events.append("miss"),
    )
    assert v2 == 10
    assert events == ["miss", "hit"]
    assert calls == 1

    clock[0] = 11.0
    assert cache.peek("a") == (False, None)
    v3 = await cache.get_or_load("a", loader=_loader)
    assert v3 == 20
    assert calls == 2


async def test_async_ttl_cache_coalesces_inflight_handles_invalidate_timeout_and_errors():
    cache: AsyncTTLCache[str, str] = AsyncTTLCache(maxsize=4, ttl=60.0)
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def _slow_loader() -> str:
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return f"val-{calls}"

    leader = asyncio.create_task(asyncio.wait_for(cache.get_or_load("k1", loader=_slow_loader), timeout=0.02))
    await started.wait()

    hits = 0
    misses = 0
    waiter = asyncio.create_task(
        cache.get_or_load(
            "k1",
            loader=_slow_loader,
            on_hit=lambda: _bump("hit"),
            on_miss=lambda: _bump("miss"),
        )
    )

    def _bump(kind: str) -> None:
        nonlocal hits, misses
        if kind == "hit":
            hits += 1
        else:
            misses += 1

    await asyncio.sleep(0)
    with pytest.raises(TimeoutError):
        await leader

    release.set()
    assert await waiter == "val-1"
    assert calls == 1
    assert hits == 1
    assert misses == 0
    assert cache.peek("k1") == (True, "val-1")

    # Invalidating while in-flight prevents stale value from populating cache
    started.clear()
    release.clear()
    inflight_task = asyncio.create_task(cache.get_or_load("k2", loader=_slow_loader))
    await started.wait()
    assert cache.invalidate("k2") is True
    assert cache.invalidate("k2") is False
    release.set()
    assert await inflight_task == "val-2"
    assert cache.peek("k2") == (False, None)

    # Errors are not cached
    async def _failing() -> str:
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        await cache.get_or_load("err", loader=_failing)
    assert cache.peek("err") == (False, None)

    cache.clear()
    assert cache.peek("k1") == (False, None)
