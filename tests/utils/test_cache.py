import asyncio
from typing import Any

import pytest

from utils.cache import AsyncTTLCache


def test_async_ttl_cache_validates_maxsize_and_ttl() -> None:
    bad_maxsizes: tuple[Any, ...] = (0, -1, True, False, 2.5, float("nan"), float("inf"), "4", None)
    for bad_maxsize in bad_maxsizes:
        with pytest.raises(ValueError, match="maxsize"):
            AsyncTTLCache(maxsize=bad_maxsize, ttl=10.0)

    bad_ttls: tuple[Any, ...] = (0, -5, True, False, float("nan"), float("inf"), -float("inf"), "10", None)
    for bad_ttl in bad_ttls:
        with pytest.raises(ValueError, match="ttl"):
            AsyncTTLCache(maxsize=4, ttl=bad_ttl)


async def test_async_ttl_cache_supports_non_coroutine_awaitable_loader() -> None:
    cache: AsyncTTLCache[str, int] = AsyncTTLCache(maxsize=4, ttl=60.0)
    loop = asyncio.get_running_loop()

    def _future_loader() -> asyncio.Future[int]:
        fut: asyncio.Future[int] = loop.create_future()
        fut.set_result(42)
        return fut

    assert await cache.get_or_load("k", loader=_future_loader) == 42
    assert cache.peek("k") == (True, 42)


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


def test_async_ttl_cache_generation_and_expected_generation():
    cache: AsyncTTLCache[str, str] = AsyncTTLCache(maxsize=4, ttl=60.0)
    gen0 = cache.generation
    assert cache.set("a", "v1", expected_generation=gen0) is True
    assert cache.peek("a") == (True, "v1")

    cache.clear()
    gen1 = cache.generation
    assert gen1 == gen0 + 1
    assert cache.set("b", "stale", expected_generation=gen0) is False
    assert cache.peek("b") == (False, None)
    assert cache.set("b", "fresh", expected_generation=gen1) is True
    assert cache.peek("b") == (True, "fresh")


async def test_async_ttl_cache_set_stores_overwrites_and_supersedes_inflight():
    cache: AsyncTTLCache[str, str] = AsyncTTLCache(maxsize=4, ttl=60.0)
    cache.set("a", "v1")
    assert cache.peek("a") == (True, "v1")

    cache.set("a", "v2")
    assert cache.peek("a") == (True, "v2")

    started = asyncio.Event()
    release = asyncio.Event()

    async def _slow_loader() -> str:
        started.set()
        await release.wait()
        return "stale-load"

    inflight = asyncio.create_task(cache.get_or_load("b", loader=_slow_loader))
    await started.wait()

    cache.set("b", "newer-write")
    release.set()
    assert await inflight == "stale-load"
    assert cache.peek("b") == (True, "newer-write")


async def test_async_ttl_cache_get_many_or_load_partial_coalescing_and_supersede():
    cache: AsyncTTLCache[str, str | None] = AsyncTTLCache(maxsize=10, ttl=60.0)
    cache.set("cached", "v-cached")

    single_started = asyncio.Event()
    single_release = asyncio.Event()

    async def _single_loader() -> str | None:
        single_started.set()
        await single_release.wait()
        return "v-single"

    single_task = asyncio.create_task(cache.get_or_load("single", loader=_single_loader))
    await single_started.wait()

    batch_started = asyncio.Event()
    batch_release = asyncio.Event()
    batch_calls: list[list[str]] = []

    async def _batch_loader(keys: list[str]) -> dict[str, str | None]:
        batch_calls.append(list(keys))
        batch_started.set()
        await batch_release.wait()
        return {k: f"v-{k}" for k in keys if k != "missing"}

    events: list[str] = []
    batch_task = asyncio.create_task(
        cache.get_many_or_load(
            ["cached", "single", "m1", "m2", "missing", "m1"],
            loader=_batch_loader,
            missing_value=None,
            on_hit=lambda: events.append("hit"),
            on_miss=lambda: events.append("miss"),
        )
    )
    await batch_started.wait()
    assert batch_calls == [["m1", "m2", "missing"]]
    assert events == ["hit", "hit", "miss", "miss", "miss"]

    # Concurrent get_or_load and get_many_or_load coalesce onto the in-flight batch futures
    coalesced_single = asyncio.create_task(
        cache.get_or_load("m1", loader=_single_loader, on_hit=lambda: events.append("hit"))
    )
    coalesced_batch = asyncio.create_task(
        cache.get_many_or_load(
            ["m2", "missing"],
            loader=_batch_loader,
            missing_value=None,
            on_hit=lambda: events.append("hit"),
        )
    )
    await asyncio.sleep(0)

    # Supersede m2 via set() and missing via invalidate() while batch is in flight
    cache.set("m2", "newer-m2")
    assert cache.invalidate("missing") is True

    single_release.set()
    batch_release.set()

    res_batch = await batch_task
    assert res_batch == {
        "cached": "v-cached",
        "single": "v-single",
        "m1": "v-m1",
        "m2": "v-m2",
        "missing": None,
    }
    assert await single_task == "v-single"
    assert await coalesced_single == "v-m1"
    assert await coalesced_batch == {"m2": "v-m2", "missing": None}
    assert len(batch_calls) == 1
    assert cache.peek("m1") == (True, "v-m1")
    assert cache.peek("m2") == (True, "newer-m2")
    assert cache.peek("missing") == (False, None)


async def test_async_ttl_cache_get_many_or_load_errors_do_not_leak_unretrieved_futures():
    loop = asyncio.get_running_loop()
    loop_errors: list[dict[str, object]] = []
    previous_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, context: loop_errors.append(context))
    try:
        cache: AsyncTTLCache[str, str | None] = AsyncTTLCache(maxsize=4, ttl=60.0)

        async def _unexpected_loader(_keys: list[str]) -> dict[str, str | None]:
            raise AssertionError("loader should not be called for empty keys")

        assert await cache.get_many_or_load([], loader=_unexpected_loader, missing_value=None) == {}

        started = asyncio.Event()
        release = asyncio.Event()

        async def _failing_loader(_keys: list[str]) -> dict[str, str | None]:
            started.set()
            await release.wait()
            raise RuntimeError("batch boom")

        caller = asyncio.create_task(
            asyncio.wait_for(
                cache.get_many_or_load(["k1", "k2"], loader=_failing_loader, missing_value=None),
                timeout=0.01,
            )
        )
        await started.wait()
        with pytest.raises(TimeoutError):
            await caller

        release.set()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert cache.peek("k1") == (False, None)
        assert cache.peek("k2") == (False, None)
        assert loop_errors == []

        async def _immediate_fail(_keys: list[str]) -> dict[str, str | None]:
            raise RuntimeError("boom2")

        with pytest.raises(RuntimeError, match="boom2"):
            await cache.get_many_or_load(["k3"], loader=_immediate_fail, missing_value=None)
        assert cache.peek("k3") == (False, None)
    finally:
        loop.set_exception_handler(previous_handler)
