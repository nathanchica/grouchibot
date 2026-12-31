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
    current_lifecycle_state = [(True, 1)]
    monkeypatch.setattr(client, "get_db_lifecycle_state", lambda: current_lifecycle_state[0])
    yield current_lifecycle_state


async def test_authoritative_cache_injectable_lifecycle_state_provider_isolated_from_client(
    monkeypatch: pytest.MonkeyPatch,
):
    current_lifecycle_state = [(True, 10)]
    # Scope the monkeypatch to the test body so autouse teardown in conftest.py can clear singletons.
    with monkeypatch.context() as mp:
        mp.setattr(
            client,
            "get_db_lifecycle_state",
            lambda: (_ for _ in ()).throw(AssertionError("should not call client.get_db_lifecycle_state")),
        )
        cache: AuthoritativeCache[int, _Entry] = AuthoritativeCache(
            default_factory=lambda _key: _Entry(version=0),
            lifecycle_state_provider=lambda: current_lifecycle_state[0],
        )

        assert cache.is_loaded() is False
        assert cache.set(1, value=_Entry(version=1, items=(10,))) is True
        assert cache.peek(1) == (True, _Entry(version=1, items=(10,)))

        current_lifecycle_state[0] = (True, 11)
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

    # Lifecycle isolation: advancing the lifecycle state hides the previous fallback entry.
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

    # load_all discards result if client lifecycle state changed mid-load.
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

    # Waiter blocked on key lock refreshes the lifecycle state when it acquires the lock.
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

    # transform_active_entries updates fallback entries in active lifecycle state only.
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
    current_lifecycle_state = [(True, 1)]
    cache: AuthoritativeCache[int, _Entry] = AuthoritativeCache(
        default_factory=lambda _key: _Entry(version=0),
        lifecycle_state_provider=lambda: current_lifecycle_state[0],
    )
    assert await cache.load_all(loader=AsyncMock(return_value={1: _Entry(version=1)})) is True

    # 1. ScopedKeyMutation exposes key/lifecycle_state and applies set/update/delete/invalidate under lock.
    async with cache.mutation_scope(1) as tx:
        assert tx.key == 1
        assert tx.lifecycle_state == (True, 1)
        assert tx.set(_Entry(version=2, items=(2,))) is True
        assert cache.peek(1) == (True, _Entry(version=2, items=(2,)))
        assert tx.update_if_cached(updater=lambda e: _Entry(version=e.version + 1, items=e.items)) is True
        assert cache.peek(1) == (True, _Entry(version=3, items=(2,)))
        assert tx.delete() is True
        assert cache.peek(1) == (True, _Entry(version=0))
        assert tx.invalidate() is True
        assert cache.peek(1) == (False, None)

    # 2. Same-lifecycle-state mutation_scope serializes callers on the same key.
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

    # 3. Stale mutation_scope handle ignores writes after the lifecycle state advances.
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
    current_lifecycle_state[0] = (True, 2)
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
    current_lifecycle_state = [(True, 1)]
    cache: AuthoritativeCache[int, _Entry] = AuthoritativeCache(
        default_factory=lambda _key: _Entry(version=0),
        lifecycle_state_provider=lambda: current_lifecycle_state[0],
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
    pending_set_result: list[bool] = []

    async def _pending_key_mutation() -> None:
        async with cache.mutation_scope(2) as tx:
            pending_started.set()
            await pending_release.wait()
            pending_set_result.append(tx.set(_Entry(version=2)))

    async with cache.global_mutation_scope() as global_tx:
        assert global_tx.lifecycle_state == (True, 1)
        assert sorted(global_tx.peek_active_entries(), key=lambda pair: pair[0]) == [
            (1, _Entry(version=1)),
            (2, _Entry(version=1)),
            (3, _Entry(version=1)),
        ]
        # Key 1 finishes while global_mutation_scope is open.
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
    assert pending_set_result == [False]
    assert cache.peek(2) == (False, None)

    # Stale global handle cannot clear, read, or report invalidated keys for a newer lifecycle state.
    async with cache.global_mutation_scope() as stale_global:
        # Record an overlapping mutation in the old lifecycle state before advancing to a new lifecycle state.
        assert cache.set(3, value=_Entry(version=5)) is True
        current_lifecycle_state[0] = (True, 2)
        assert await cache.load_all(loader=AsyncMock(return_value={3: _Entry(version=9)})) is True
        assert stale_global.peek_active_entries() == []
        assert stale_global.invalidate_concurrent_mutations() == 0
        assert stale_global.clear() is False
    assert cache.is_loaded() is True
    assert cache.peek(3) == (True, _Entry(version=9))


async def test_authoritative_cache_overlapping_global_watchers_remove_by_identity():
    current_lifecycle_state = [(True, 1)]
    cache: AuthoritativeCache[int, _Entry] = AuthoritativeCache(
        default_factory=lambda _key: _Entry(version=0),
        lifecycle_state_provider=lambda: current_lifecycle_state[0],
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
    # Fallback mode returns only active lifecycle state entries without clearing _inflight.
    cache.set(1, value=_Entry(version=1, items=(10,)))
    sentinel = object()
    cache._inflight[99] = sentinel
    assert cache.peek_active_entries() == [(1, _Entry(version=1, items=(10,)))]
    assert cache._inflight.get(99) is sentinel
    assert cache.peek_active_entries(lifecycle_state=(True, 999)) == []

    # Authoritative mode returns stored entries for active lifecycle state and [] on lifecycle state mismatch.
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
    assert cache.peek_active_entries(lifecycle_state=(True, 999)) == []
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


async def test_authoritative_cache_global_invalidation_and_active_scope_abort_load_all():
    current_lifecycle_state = [(True, 1)]
    cache: AuthoritativeCache[int, _Entry] = AuthoritativeCache(
        default_factory=lambda _key: _Entry(version=0),
        lifecycle_state_provider=lambda: current_lifecycle_state[0],
    )

    async def _controlled_load(
        started: asyncio.Event,
        release: asyncio.Event,
        payload: dict[int, _Entry],
    ) -> dict[int, _Entry]:
        started.set()
        await release.wait()
        return payload

    # 1. clear() during an in-flight load_all aborts the snapshot.
    started = asyncio.Event()
    release = asyncio.Event()
    load_task = asyncio.create_task(
        cache.load_all(loader=lambda: _controlled_load(started, release, {1: _Entry(version=1)}))
    )
    await started.wait()
    assert cache.clear() is True
    release.set()
    assert await load_task is False
    assert cache.is_loaded() is False
    assert cache.peek(1) == (False, None)

    # 2. Stale clear() does not abort a newer lifecycle state load_all.
    started.clear()
    release.clear()
    current_lifecycle_state[0] = (True, 2)
    load_task = asyncio.create_task(
        cache.load_all(loader=lambda: _controlled_load(started, release, {1: _Entry(version=2)}))
    )
    await started.wait()
    assert cache.clear(lifecycle_state=(True, 1)) is False
    release.set()
    assert await load_task is True
    assert cache.is_loaded() is True
    assert cache.peek(1) == (True, _Entry(version=2))

    # 3. global_mutation_scope committing with 0 tainted keys still aborts an in-flight load_all.
    started.clear()
    release.clear()
    load_task = asyncio.create_task(
        cache.load_all(loader=lambda: _controlled_load(started, release, {1: _Entry(version=3)}))
    )
    await started.wait()
    async with cache.global_mutation_scope() as global_tx:
        assert global_tx.invalidate_concurrent_mutations() == 0
    release.set()
    assert await load_task is False
    assert cache.peek(1) == (True, _Entry(version=2))
    assert not cache._active_global_mutations

    # 4. transform_active_entries updating 0 fallback entries still aborts an in-flight load_all.
    cache.clear()
    started.clear()
    release.clear()
    load_task = asyncio.create_task(
        cache.load_all(loader=lambda: _controlled_load(started, release, {1: _Entry(version=4)}))
    )
    await started.wait()
    assert cache.transform_active_entries(updater=lambda _entry: None) == 0
    release.set()
    assert await load_task is False
    assert cache.is_loaded() is False
    assert cache.peek(1) == (False, None)

    # 5. transform_active_entries in authoritative mode cancels an in-flight dirty-key get_or_load.
    assert await cache.load_all(loader=AsyncMock(return_value={1: _Entry(version=5)})) is True
    assert cache.invalidate(1) is True
    reload_started = asyncio.Event()
    reload_release = asyncio.Event()

    async def _slow_reload() -> _Entry:
        reload_started.set()
        await reload_release.wait()
        return _Entry(version=99)

    reload_task = asyncio.create_task(cache.get_or_load(1, loader=_slow_reload))
    await reload_started.wait()
    assert cache.transform_active_entries(updater=lambda _entry: None) == 0
    reload_release.set()
    assert (await reload_task).version == 99
    assert cache.peek(1) == (False, None)

    # 6. load_all finishing while a same-lifecycle-state global_mutation_scope is still open returns False.
    started.clear()
    release.clear()
    async with cache.global_mutation_scope():
        load_task = asyncio.create_task(
            cache.load_all(loader=lambda: _controlled_load(started, release, {1: _Entry(version=6)}))
        )
        await started.wait()
        release.set()
        assert await load_task is False
    assert not cache._active_global_mutations
    assert cache.peek(1) == (False, None)

    # 7. A stale global_mutation_scope (open or invoking mutators) does not abort a newer state's load_all.
    started.clear()
    release.clear()
    async with cache.global_mutation_scope() as stale_global:
        current_lifecycle_state[0] = (True, 3)
        load_task = asyncio.create_task(
            cache.load_all(loader=lambda: _controlled_load(started, release, {1: _Entry(version=7)}))
        )
        await started.wait()
        assert stale_global.transform_active_entries(updater=lambda _entry: _Entry(version=99)) == 0
        assert stale_global.invalidate_concurrent_mutations() == 0
        assert stale_global.clear() is False
        release.set()
        assert await load_task is True
    assert not cache._active_global_mutations
    assert cache.is_loaded() is True
    assert cache.peek(1) == (True, _Entry(version=7))


async def test_authoritative_cache_get_or_load_skips_caching_during_same_scope_global_mutation():
    current_lifecycle_state = [(True, 1)]
    cache: AuthoritativeCache[int, _Entry] = AuthoritativeCache(
        default_factory=lambda _key: _Entry(version=0),
        lifecycle_state_provider=lambda: current_lifecycle_state[0],
    )

    # 1. Fallback mode: get_or_load finishing while a global mutation is open does not populate cache.
    async with cache.global_mutation_scope() as global_tx:
        loaded = await cache.get_or_load(1, loader=AsyncMock(return_value=_Entry(version=1)))
        assert loaded == _Entry(version=1)
        assert cache.peek(1) == (False, None)
        assert global_tx.invalidate_concurrent_mutations() == 0
    assert cache.peek(1) == (False, None)

    # 2. Pre-existing in-flight get_or_load that finishes after global_mutation_scope opens also skips caching.
    read_started = asyncio.Event()
    read_release = asyncio.Event()

    async def _slow_read() -> _Entry:
        read_started.set()
        await read_release.wait()
        return _Entry(version=2)

    read_task = asyncio.create_task(cache.get_or_load(2, loader=_slow_read))
    await read_started.wait()
    async with cache.global_mutation_scope():
        read_release.set()
        assert await read_task == _Entry(version=2)
        assert cache.peek(2) == (False, None)
    assert cache.peek(2) == (False, None)

    # 3. Authoritative dirty key: neither a loaded value nor a None default clears dirty during global_mutation_scope.
    assert await cache.load_all(loader=AsyncMock(return_value={1: _Entry(version=10), 2: _Entry(version=20)})) is True
    assert cache.invalidate(1) is True
    assert cache.invalidate(2) is True
    async with cache.global_mutation_scope():
        assert await cache.get_or_load(1, loader=AsyncMock(return_value=_Entry(version=11))) == _Entry(version=11)
        assert await cache.get_or_load(2, loader=AsyncMock(return_value=None)) == _Entry(version=0)
        assert cache.peek(1) == (False, None)
        assert cache.peek(2) == (False, None)
    assert cache.peek(1) == (False, None)
    assert cache.peek(2) == (False, None)

    # 4. Stale global mutation does not prevent a newer lifecycle state get_or_load from caching.
    async with cache.global_mutation_scope():
        current_lifecycle_state[0] = (True, 2)
        assert await cache.get_or_load(3, loader=AsyncMock(return_value=_Entry(version=30))) == _Entry(version=30)
        assert cache.peek(3) == (True, _Entry(version=30))
    assert not cache._active_global_mutations

    # 5. In-flight get_or_load finishing after global_mutation_scope commits via
    #    invalidate_concurrent_mutations() and exits returns its loaded value without caching it.
    read_started.clear()
    read_release.clear()

    async def _slow_post_commit_read() -> _Entry:
        read_started.set()
        await read_release.wait()
        return _Entry(version=40)

    post_commit_read = asyncio.create_task(cache.get_or_load(4, loader=_slow_post_commit_read))
    await read_started.wait()
    async with cache.global_mutation_scope() as global_tx:
        assert global_tx.invalidate_concurrent_mutations() == 0
    assert not cache._active_global_mutations
    read_release.set()
    assert await post_commit_read == _Entry(version=40)
    assert cache.peek(4) == (False, None)


async def test_authoritative_cache_scoped_key_mutation_rejects_writes_after_global_invalidation():
    current_lifecycle_state = [(True, 1)]
    cache: AuthoritativeCache[int, _Entry] = AuthoritativeCache(
        default_factory=lambda _key: _Entry(version=0),
        lifecycle_state_provider=lambda: current_lifecycle_state[0],
    )
    assert await cache.load_all(loader=AsyncMock(return_value={1: _Entry(version=1), 2: _Entry(version=1)})) is True

    # 1. ScopedKeyMutation.delete() overlapping global invalidate_concurrent_mutations() leaves key dirty.
    del_started = asyncio.Event()
    del_release = asyncio.Event()
    del_results: list[bool] = []

    async def _pending_delete() -> None:
        async with cache.mutation_scope(1) as tx:
            del_started.set()
            await del_release.wait()
            del_results.append(tx.delete())

    del_task = asyncio.create_task(_pending_delete())
    await del_started.wait()
    async with cache.global_mutation_scope() as global_tx:
        assert global_tx.invalidate_concurrent_mutations() == 1
    assert cache.peek(1) == (False, None)
    del_release.set()
    await del_task
    assert del_results == [False]
    assert cache.peek(1) == (False, None)

    # 2. ScopedKeyMutation.update_if_cached() overlapping transform_active_entries() (without
    #    invalidate_concurrent_mutations) skips updater, invalidates key, and returns False.
    upd_started = asyncio.Event()
    upd_release = asyncio.Event()
    upd_results: list[bool] = []
    updater_called = False

    def _recording_updater(entry: _Entry) -> _Entry:
        nonlocal updater_called
        updater_called = True
        return _Entry(version=entry.version + 100)

    async def _pending_update() -> None:
        async with cache.mutation_scope(2) as tx:
            upd_started.set()
            await upd_release.wait()
            upd_results.append(tx.update_if_cached(updater=_recording_updater))

    upd_task = asyncio.create_task(_pending_update())
    await upd_started.wait()
    assert cache.transform_active_entries(updater=lambda e: _Entry(version=e.version + 10)) == 1
    assert cache.peek(2) == (True, _Entry(version=11))
    upd_release.set()
    await upd_task
    assert upd_results == [False]
    assert updater_called is False
    assert cache.peek(2) == (False, None)

    # 3. Same-lifecycle-state clear() overlapping in-flight set() / delete() does not repopulate fallback cache.
    assert await cache.load_all(loader=AsyncMock(return_value={1: _Entry(version=1), 2: _Entry(version=2)})) is True
    set_started = asyncio.Event()
    set_release = asyncio.Event()
    set_results: list[bool] = []

    async def _pending_set_after_clear() -> None:
        async with cache.mutation_scope(1) as tx:
            set_started.set()
            await set_release.wait()
            set_results.append(tx.set(_Entry(version=99)))
            set_results.append(tx.delete())

    set_task = asyncio.create_task(_pending_set_after_clear())
    await set_started.wait()
    assert cache.clear() is True
    set_release.set()
    await set_task
    assert set_results == [False, False]
    assert cache.is_loaded() is False
    assert cache.peek(1) == (False, None)

    # 4. Stale mutation after lifecycle state change + newer global invalidation leaves newer state intact.
    stale_started = asyncio.Event()
    stale_release = asyncio.Event()
    stale_results: list[bool] = []

    async def _stale_scope_mutation() -> None:
        async with cache.mutation_scope(1) as tx:
            stale_started.set()
            await stale_release.wait()
            stale_results.append(tx.set(_Entry(version=50)))
            stale_results.append(tx.delete())
            stale_results.append(tx.update_if_cached(updater=lambda e: _Entry(version=e.version + 1)))

    stale_task = asyncio.create_task(_stale_scope_mutation())
    await stale_started.wait()
    current_lifecycle_state[0] = (True, 2)
    assert await cache.load_all(loader=AsyncMock(return_value={1: _Entry(version=20)})) is True
    assert cache.transform_active_entries(updater=lambda e: _Entry(version=e.version + 1)) == 1
    stale_release.set()
    await stale_task
    assert stale_results == [False, False, False]
    assert cache.peek(1) == (True, _Entry(version=21))


async def test_authoritative_cache_scoped_handles_reject_use_after_exit():
    current_lifecycle_state = [(True, 1)]
    cache: AuthoritativeCache[int, _Entry] = AuthoritativeCache(
        default_factory=lambda _key: _Entry(version=0),
        lifecycle_state_provider=lambda: current_lifecycle_state[0],
    )
    assert await cache.load_all(loader=AsyncMock(return_value={1: _Entry(version=1)})) is True

    # 1. ScopedKeyMutation rejects all mutators after mutation_scope exits without altering cache.
    async with cache.mutation_scope(1) as key_tx:
        assert key_tx.set(_Entry(version=2)) is True

    assert key_tx.key == 1
    assert key_tx.lifecycle_state == (True, 1)
    with pytest.raises(RuntimeError, match="mutation_scope"):
        key_tx.set(_Entry(version=99))
    with pytest.raises(RuntimeError, match="mutation_scope"):
        key_tx.delete()
    with pytest.raises(RuntimeError, match="mutation_scope"):
        key_tx.update_if_cached(updater=lambda e: _Entry(version=e.version + 1))
    with pytest.raises(RuntimeError, match="mutation_scope"):
        key_tx.invalidate()
    assert cache.peek(1) == (True, _Entry(version=2))

    # 2. ScopedGlobalMutation rejects all operations after global_mutation_scope exits without altering cache.
    async with cache.global_mutation_scope() as global_tx:
        assert global_tx.peek_active_entries() == [(1, _Entry(version=2))]

    assert global_tx.lifecycle_state == (True, 1)
    with pytest.raises(RuntimeError, match="global_mutation_scope"):
        global_tx.peek_active_entries()
    with pytest.raises(RuntimeError, match="global_mutation_scope"):
        global_tx.transform_active_entries(updater=lambda e: _Entry(version=e.version + 1))
    with pytest.raises(RuntimeError, match="global_mutation_scope"):
        global_tx.clear()
    with pytest.raises(RuntimeError, match="global_mutation_scope"):
        global_tx.invalidate_concurrent_mutations()
    assert cache.is_loaded() is True
    assert cache.peek(1) == (True, _Entry(version=2))
