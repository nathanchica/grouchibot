import asyncio
from collections.abc import Iterator
from dataclasses import dataclass
from unittest.mock import AsyncMock

import pytest

from data import client
from data.common.cache import AuthoritativeCache


@dataclass(frozen=True, slots=True)
class _Entry:
    version: int
    items: tuple[int, ...] = ()


@pytest.fixture
def scoped_client(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[tuple[bool, int]]]:
    current_scope = [(True, 1)]
    monkeypatch.setattr(client, "get_client_cache_scope", lambda: current_scope[0])
    yield current_scope


async def test_authoritative_cache_injectable_scope_provider_isolated_from_client(
    monkeypatch: pytest.MonkeyPatch,
):
    current_scope = [(True, 10)]
    # Scope the monkeypatch to the test body so autouse teardown in conftest.py can clear singletons.
    with monkeypatch.context() as mp:
        mp.setattr(
            client,
            "get_client_cache_scope",
            lambda: (_ for _ in ()).throw(AssertionError("should not call client.get_client_cache_scope")),
        )
        cache: AuthoritativeCache[int, _Entry] = AuthoritativeCache(
            default_factory=lambda _key: _Entry(version=0),
            scope_provider=lambda: current_scope[0],
        )

        assert cache.is_loaded() is False
        assert cache.set(1, value=_Entry(version=1, items=(10,))) is True
        assert cache.peek(1) == (True, _Entry(version=1, items=(10,)))

        current_scope[0] = (True, 11)
        assert cache.peek(1) == (False, None)
        assert await cache.load_all(loader=AsyncMock(return_value={1: _Entry(version=2)})) is True
        assert cache.is_loaded() is True
        assert cache.peek(1) == (True, _Entry(version=2))


async def test_authoritative_cache_fallback_isolation_and_per_key_inflight_invalidation(
    scoped_client: list[tuple[bool, int]],
):
    cache: AuthoritativeCache[int, _Entry] = AuthoritativeCache(
        default_factory=lambda key: _Entry(version=0, items=(key,)),
    )

    assert cache.is_loaded() is False
    assert cache.peek(1) == (False, None)

    started_a = asyncio.Event()
    release_a = asyncio.Event()
    started_b = asyncio.Event()
    release_b = asyncio.Event()
    calls_a = 0
    calls_b = 0

    async def _load_a() -> _Entry:
        nonlocal calls_a
        calls_a += 1
        if calls_a == 1:
            started_a.set()
            await release_a.wait()
            return _Entry(version=1, items=(10,))
        return _Entry(version=2, items=(20,))

    async def _load_b() -> _Entry:
        nonlocal calls_b
        calls_b += 1
        started_b.set()
        await release_b.wait()
        return _Entry(version=1, items=(99,))

    events: list[str] = []
    task_a = asyncio.create_task(
        cache.get_or_load(
            1,
            loader=_load_a,
            on_hit=lambda: events.append("hit"),
            on_miss=lambda: events.append("miss"),
        )
    )
    task_b = asyncio.create_task(cache.get_or_load(2, loader=_load_b))
    await started_a.wait()
    await started_b.wait()

    # Invalidating key 2 does NOT drop key 1's concurrent fallback load.
    assert cache.invalidate(2) is False
    release_a.set()
    release_b.set()

    assert (await task_a).version == 1
    assert (await task_b).version == 1
    assert cache.peek(1) == (True, _Entry(version=1, items=(10,)))
    assert cache.peek(2) == (False, None)

    # Scope isolation: advancing scope hides previous fallback entry.
    scoped_client[0] = (True, 2)
    assert cache.peek(1) == (False, None)
    assert (await cache.get_or_load(1, loader=_load_a)).version == 2
    assert calls_a == 2
    assert events == ["miss"]


async def test_authoritative_cache_load_all_defaults_dirty_reload_and_bypass(
    scoped_client: list[tuple[bool, int]],
):
    cache: AuthoritativeCache[int, _Entry] = AuthoritativeCache(
        default_factory=lambda key: _Entry(version=0),
        is_default=lambda entry: entry.version == 0 and not entry.items,
    )

    # load_all discards result if client scope changed mid-load.
    async def _stale_load_all() -> dict[int, _Entry]:
        scoped_client[0] = (True, 2)
        return {1: _Entry(version=1, items=(1,))}

    assert await cache.load_all(loader=_stale_load_all) is False
    assert cache.is_loaded() is False

    # Normal load_all commits snapshot, synthesizes absent keys as defaults, and detaches fallback inflight.
    fallback_started = asyncio.Event()
    fallback_release = asyncio.Event()

    async def _slow_fallback() -> _Entry:
        fallback_started.set()
        await fallback_release.wait()
        return _Entry(version=99, items=(99,))

    inflight_fallback = asyncio.create_task(cache.get_or_load(1, loader=_slow_fallback))
    await fallback_started.wait()

    async def _good_load_all() -> dict[int, _Entry]:
        return {1: _Entry(version=1, items=(1,))}

    assert await cache.load_all(loader=_good_load_all) is True
    assert cache.is_loaded() is True
    fallback_release.set()
    await inflight_fallback

    # Snapshot was not overwritten by the pre-load_all fallback loader.
    assert cache.peek(1) == (True, _Entry(version=1, items=(1,)))
    # Unpersisted key synthesizes default with zero DB reads.
    assert cache.peek(2) == (True, _Entry(version=0))
    hits = 0
    misses = 0

    def _hit() -> None:
        nonlocal hits
        hits += 1

    def _miss() -> None:
        nonlocal misses
        misses += 1

    loaded_default = await cache.get_or_load(
        2,
        loader=AsyncMock(return_value=_Entry(version=99)),
        on_hit=_hit,
        on_miss=_miss,
    )
    assert loaded_default == _Entry(version=0)
    assert hits == 1
    assert misses == 0

    # Invalidating a dirty key while its authoritative reload is in flight keeps it dirty.
    assert cache.invalidate(1) is True
    assert cache.peek(1) == (False, None)

    reload_started = asyncio.Event()
    reload_release = asyncio.Event()
    reload_calls = 0

    async def _dirty_reload() -> _Entry:
        nonlocal reload_calls
        reload_calls += 1
        if reload_calls == 1:
            reload_started.set()
            await reload_release.wait()
            return _Entry(version=1, items=(10,))
        return _Entry(version=2, items=(20,))

    reload_task = asyncio.create_task(cache.get_or_load(1, loader=_dirty_reload))
    await reload_started.wait()
    assert cache.invalidate(1) is False
    reload_release.set()
    assert (await reload_task).version == 1
    assert cache.peek(1) == (False, None)
    assert (await cache.get_or_load(1, loader=_dirty_reload)).version == 2
    assert cache.peek(1) == (True, _Entry(version=2, items=(20,)))

    # is_valid returning False on a clean authoritative entry bypasses without mutating RAM or acquiring key lock.
    async def _bypass_loader() -> _Entry:
        assert cache._locks.is_locked(1) is False
        return _Entry(version=0, items=(77,))

    bypassed = await cache.get_or_load(
        1,
        loader=_bypass_loader,
        is_valid=lambda entry: entry.version >= 10,
        on_hit=_hit,
        on_miss=_miss,
    )
    assert bypassed == _Entry(version=0, items=(77,))
    assert misses == 1
    assert cache.peek(1) == (True, _Entry(version=2, items=(20,)))


async def test_authoritative_cache_scope_refresh_on_waiter_and_mutations(
    scoped_client: list[tuple[bool, int]],
):
    cache: AuthoritativeCache[int, _Entry] = AuthoritativeCache(
        default_factory=lambda _key: _Entry(version=0),
        is_default=lambda entry: entry.version == 0 and not entry.items,
    )

    # Waiter blocked on key lock refreshes scope when it acquires the lock.
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def _scope_changing_loader() -> _Entry:
        nonlocal calls
        calls += 1
        if calls == 1:
            started.set()
            await release.wait()
            scoped_client[0] = (True, 2)
            return _Entry(version=1, items=(1,))
        return _Entry(version=2, items=(2,))

    first = asyncio.create_task(cache.get_or_load(1, loader=_scope_changing_loader))
    await started.wait()
    waiter = asyncio.create_task(cache.get_or_load(1, loader=_scope_changing_loader))
    await asyncio.sleep(0)
    release.set()
    assert (await first).version == 1
    assert (await waiter).version == 2
    assert cache.peek(1) == (True, _Entry(version=2, items=(2,)))

    # update_if_cached in fallback skips uncached keys and updates cached ones.
    assert cache.update_if_cached(99, updater=lambda e: _Entry(version=e.version + 1)) is False
    assert cache.update_if_cached(1, updater=lambda e: _Entry(version=e.version + 1, items=e.items)) is True
    assert cache.peek(1) == (True, _Entry(version=3, items=(2,)))

    # transform_active_entries updates fallback entries in active scope only.
    assert (
        cache.transform_active_entries(
            updater=lambda e: _Entry(version=e.version + 10, items=e.items) if e.version < 10 else None
        )
        == 1
    )
    assert cache.peek(1) == (True, _Entry(version=13, items=(2,)))

    # Switch to authoritative mode and test sparse default removal, delete, and set.
    assert await cache.load_all(loader=AsyncMock(return_value={1: _Entry(version=1, items=(1,))})) is True
    assert cache.update_if_cached(1, updater=lambda _e: _Entry(version=0)) is True
    assert 1 not in cache._entries  # sparse default pruned from backing dict
    assert cache.peek(1) == (True, _Entry(version=0))

    assert cache.set(1, value=_Entry(version=4, items=(4,))) is True
    assert cache.peek(1) == (True, _Entry(version=4, items=(4,)))
    assert cache.delete(1) is True
    assert cache.peek(1) == (True, _Entry(version=0))


async def test_authoritative_cache_mutation_scope_handles_and_load_all_coordination():
    current_scope = [(True, 1)]
    cache: AuthoritativeCache[int, _Entry] = AuthoritativeCache(
        default_factory=lambda _key: _Entry(version=0),
        scope_provider=lambda: current_scope[0],
    )
    assert await cache.load_all(loader=AsyncMock(return_value={1: _Entry(version=1)})) is True

    # 1. ScopedKeyMutation exposes key/scope and applies set/update/delete/invalidate under lock.
    async with cache.mutation_scope(1) as tx:
        assert tx.key == 1
        assert tx.scope == (True, 1)
        assert tx.set(_Entry(version=2, items=(2,))) is True
        assert cache.peek(1) == (True, _Entry(version=2, items=(2,)))
        assert tx.update_if_cached(updater=lambda e: _Entry(version=e.version + 1, items=e.items)) is True
        assert cache.peek(1) == (True, _Entry(version=3, items=(2,)))
        assert tx.delete() is True
        assert cache.peek(1) == (True, _Entry(version=0))
        assert tx.invalidate() is True
        assert cache.peek(1) == (False, None)

    # 2. Same-scope mutation_scope serializes callers on the same key.
    order: list[str] = []
    first_entered = asyncio.Event()
    first_release = asyncio.Event()

    async def _first() -> None:
        async with cache.mutation_scope(5) as tx:
            order.append("first_enter")
            first_entered.set()
            await first_release.wait()
            tx.set(_Entry(version=5))
            order.append("first_exit")

    async def _second() -> None:
        async with cache.mutation_scope(5) as tx:
            order.append("second_enter")
            tx.set(_Entry(version=6))

    t1 = asyncio.create_task(_first())
    await first_entered.wait()
    t2 = asyncio.create_task(_second())
    await asyncio.sleep(0)
    assert order == ["first_enter"]
    first_release.set()
    await asyncio.gather(t1, t2)
    assert order == ["first_enter", "first_exit", "second_enter"]
    assert cache.peek(5) == (True, _Entry(version=6))

    # 3. Stale-scope mutation_scope handle ignores writes after scope advances.
    scope_started = asyncio.Event()
    scope_release = asyncio.Event()

    async def _stale_writer() -> None:
        async with cache.mutation_scope(2) as tx:
            scope_started.set()
            await scope_release.wait()
            assert tx.set(_Entry(version=99)) is False
            assert tx.invalidate() is False

    stale_task = asyncio.create_task(_stale_writer())
    await scope_started.wait()
    current_scope[0] = (True, 2)
    assert await cache.load_all(loader=AsyncMock(return_value={2: _Entry(version=20)})) is True
    scope_release.set()
    await stale_task
    assert cache.peek(2) == (True, _Entry(version=20))

    # 4. Concurrent load_all taints keys entered via mutation_scope.
    load_started = asyncio.Event()
    load_release = asyncio.Event()

    async def _slow_load_all() -> dict[int, _Entry]:
        load_started.set()
        await load_release.wait()
        return {1: _Entry(version=1), 2: _Entry(version=2)}

    load_task = asyncio.create_task(cache.load_all(loader=_slow_load_all))
    await load_started.wait()
    async with cache.mutation_scope(1) as tx:
        assert tx.set(_Entry(version=10)) is True
    load_release.set()
    assert await load_task is True
    assert cache.peek(1) == (False, None)
    assert cache.peek(2) == (True, _Entry(version=2))

    # 5. Direct set() and invalidate() during load_all also taint those keys.
    cache.clear()
    load_started.clear()
    load_release.clear()
    load_task_direct = asyncio.create_task(cache.load_all(loader=_slow_load_all))
    await load_started.wait()
    assert cache.set(1, value=_Entry(version=3, items=(3,))) is True
    assert cache.invalidate(2) is False
    load_release.set()
    assert await load_task_direct is True
    assert cache.peek(1) == (False, None)
    assert cache.peek(2) == (False, None)


async def test_authoritative_cache_global_mutation_scope_tracks_overlapping_keys():
    current_scope = [(True, 1)]
    cache: AuthoritativeCache[int, _Entry] = AuthoritativeCache(
        default_factory=lambda _key: _Entry(version=0),
        scope_provider=lambda: current_scope[0],
    )
    assert (
        await cache.load_all(
            loader=AsyncMock(
                return_value={
                    1: _Entry(version=1),
                    2: _Entry(version=1),
                    3: _Entry(version=1),
                }
            )
        )
        is True
    )

    pending_started = asyncio.Event()
    pending_release = asyncio.Event()

    async def _pending_key_mutation() -> None:
        async with cache.mutation_scope(2) as tx:
            pending_started.set()
            await pending_release.wait()
            tx.set(_Entry(version=2))

    async with cache.global_mutation_scope() as global_tx:
        assert global_tx.scope == (True, 1)
        assert sorted(global_tx.peek_active_entries(), key=lambda pair: pair[0]) == [
            (1, _Entry(version=1)),
            (2, _Entry(version=1)),
            (3, _Entry(version=1)),
        ]
        # Key 1 finishes while global scope is open.
        async with cache.mutation_scope(1) as tx1:
            tx1.set(_Entry(version=2))
        # Key 2 is still in flight when invalidate_concurrent_mutations runs.
        pending_task = asyncio.create_task(_pending_key_mutation())
        await pending_started.wait()

        updated = global_tx.transform_active_entries(
            updater=lambda e: _Entry(version=e.version + 10) if e.version == 1 else None
        )
        assert updated == 2
        assert global_tx.invalidate_concurrent_mutations() == 2

    assert cache.peek(1) == (False, None)
    assert cache.peek(2) == (False, None)
    assert cache.peek(3) == (True, _Entry(version=11))

    pending_release.set()
    await pending_task

    # Stale global handle cannot clear, read, or report invalidated keys for a newer scope.
    async with cache.global_mutation_scope() as stale_global:
        # Record an overlapping mutation in the old scope before advancing to a new scope.
        assert cache.set(3, value=_Entry(version=5)) is True
        current_scope[0] = (True, 2)
        assert await cache.load_all(loader=AsyncMock(return_value={3: _Entry(version=9)})) is True
        assert stale_global.peek_active_entries() == []
        assert stale_global.invalidate_concurrent_mutations() == 0
        assert stale_global.clear() is False
    assert cache.is_loaded() is True
    assert cache.peek(3) == (True, _Entry(version=9))


async def test_authoritative_cache_overlapping_global_watchers_remove_by_identity():
    current_scope = [(True, 1)]
    cache: AuthoritativeCache[int, _Entry] = AuthoritativeCache(
        default_factory=lambda _key: _Entry(version=0),
        scope_provider=lambda: current_scope[0],
    )

    # 1. load_all starts first, global_mutation_scope starts second and finishes first,
    #    then a key mutates while load_all is still open.
    load_started = asyncio.Event()
    load_release = asyncio.Event()

    async def _slow_load_all() -> dict[int, _Entry]:
        load_started.set()
        await load_release.wait()
        return {1: _Entry(version=1), 2: _Entry(version=2)}

    load_task = asyncio.create_task(cache.load_all(loader=_slow_load_all))
    await load_started.wait()

    async with cache.global_mutation_scope():
        pass

    assert cache.set(1, value=_Entry(version=10)) is True
    load_release.set()
    assert await load_task is True
    assert not cache._global_op_watchers
    assert cache.peek(1) == (False, None)
    assert cache.peek(2) == (True, _Entry(version=2))

    # 2. Two overlapping global_mutation_scope contexts where the inner one exits first,
    #    followed by a key mutation while the outer one is still open.
    async with cache.global_mutation_scope() as outer_tx:
        async with cache.global_mutation_scope():
            pass
        assert cache.set(2, value=_Entry(version=20)) is True
        assert outer_tx.invalidate_concurrent_mutations() == 1

    assert not cache._global_op_watchers
    assert cache.peek(2) == (False, None)


async def test_authoritative_cache_peek_active_entries_non_mutating(
    scoped_client: list[tuple[bool, int]],
):
    cache: AuthoritativeCache[int, _Entry] = AuthoritativeCache(
        default_factory=lambda _key: _Entry(version=0),
    )
    # Fallback mode returns only active-scope entries without clearing _inflight.
    cache.set(1, value=_Entry(version=1, items=(10,)))
    sentinel = object()
    cache._inflight[99] = sentinel
    assert cache.peek_active_entries() == [(1, _Entry(version=1, items=(10,)))]
    assert cache._inflight.get(99) is sentinel
    assert cache.peek_active_entries(scope=(True, 999)) == []

    # Authoritative mode returns stored entries for active scope and [] on scope mismatch.
    assert (
        await cache.load_all(
            loader=AsyncMock(return_value={2: _Entry(version=2), 3: _Entry(version=3)}),
        )
        is True
    )
    assert sorted(cache.peek_active_entries(), key=lambda pair: pair[0]) == [
        (2, _Entry(version=2)),
        (3, _Entry(version=3)),
    ]
    assert cache.peek_active_entries(scope=(True, 999)) == []
    scoped_client[0] = (True, 2)
    assert cache.peek_active_entries() == []


async def test_authoritative_cache_update_if_cached_discards_inflight_load(
    scoped_client: list[tuple[bool, int]],
):
    del scoped_client
    cache: AuthoritativeCache[int, _Entry] = AuthoritativeCache(
        default_factory=lambda _key: _Entry(version=0),
    )

    # Fallback mode: update_if_cached returning False on an uncached key still cancels inflight get_or_load.
    fb_started = asyncio.Event()
    fb_release = asyncio.Event()

    async def _stale_fallback() -> _Entry:
        fb_started.set()
        await fb_release.wait()
        return _Entry(version=1, items=(1,))

    fb_task = asyncio.create_task(cache.get_or_load(1, loader=_stale_fallback))
    await fb_started.wait()
    assert cache.update_if_cached(1, updater=lambda e: _Entry(version=e.version + 1)) is False
    fb_release.set()
    assert (await fb_task).version == 1
    assert cache.peek(1) == (False, None)

    # Authoritative dirty mode: update_if_cached returning False still cancels inflight reload.
    assert await cache.load_all(loader=AsyncMock(return_value={1: _Entry(version=1, items=(1,))})) is True
    assert cache.invalidate(1) is True

    auth_started = asyncio.Event()
    auth_release = asyncio.Event()

    async def _stale_auth() -> _Entry:
        auth_started.set()
        await auth_release.wait()
        return _Entry(version=2, items=(2,))

    auth_task = asyncio.create_task(cache.get_or_load(1, loader=_stale_auth))
    await auth_started.wait()
    assert cache.update_if_cached(1, updater=lambda e: _Entry(version=e.version + 1)) is False
    auth_release.set()
    assert (await auth_task).version == 2
    assert cache.peek(1) == (False, None)
