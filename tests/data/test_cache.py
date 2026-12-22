import asyncio
from collections.abc import Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from unittest.mock import AsyncMock, MagicMock

import pytest

from data import client
from data.common.cache import AuthoritativeCache, should_invalidate_cache_on_error
from data.common.errors import mark_commit_ambiguous


@dataclass(frozen=True, slots=True)
class _Entry:
    version: int
    items: tuple[int, ...] = ()


@pytest.fixture
def scoped_client(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[tuple[bool, int]]]:
    current_scope = [(True, 1)]
    monkeypatch.setattr(client, "get_client_cache_scope", lambda: current_scope[0])

    @asynccontextmanager
    async def _fake_tx_ctx():
        yield MagicMock()

    monkeypatch.setattr(client, "get_transaction", _fake_tx_ctx)
    yield current_scope


def test_should_invalidate_cache_on_error():
    assert should_invalidate_cache_on_error(exc=RuntimeError("clean rollback")) is False
    assert should_invalidate_cache_on_error(exc=mark_commit_ambiguous(RuntimeError("ack lost"))) is True
    assert should_invalidate_cache_on_error(exc=asyncio.CancelledError()) is True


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

    # Invalidating key 2 does NOT drop key 1's concurrent fallback load
    assert cache.invalidate(2) is False
    release_a.set()
    release_b.set()

    assert (await task_a).version == 1
    assert (await task_b).version == 1
    assert cache.peek(1) == (True, _Entry(version=1, items=(10,)))
    assert cache.peek(2) == (False, None)

    # Scope isolation: advancing scope hides previous fallback entry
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

    # load_all discards result if client scope changed mid-load
    async def _stale_load_all() -> dict[int, _Entry]:
        scoped_client[0] = (True, 2)
        return {1: _Entry(version=1, items=(1,))}

    assert await cache.load_all(loader=_stale_load_all) is False
    assert cache.is_loaded() is False

    # Normal load_all commits snapshot, synthesizes absent keys as defaults, and detaches fallback inflight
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

    # Snapshot was not overwritten by the pre-load_all fallback loader
    assert cache.peek(1) == (True, _Entry(version=1, items=(1,)))
    # Unpersisted key synthesizes default with zero DB reads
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

    # Invalidating a dirty key while its authoritative reload is in flight keeps it dirty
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

    # is_valid returning False on a clean authoritative entry bypasses without mutating RAM or acquiring key lock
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
        default_factory=lambda key: _Entry(version=0),
        is_default=lambda entry: entry.version == 0 and not entry.items,
    )

    # Waiter blocked on key lock refreshes scope when it acquires the lock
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

    # update_if_cached in fallback skips uncached keys and updates cached ones
    assert cache.update_if_cached(99, updater=lambda e: _Entry(version=e.version + 1)) is False
    assert cache.update_if_cached(1, updater=lambda e: _Entry(version=e.version + 1, items=e.items)) is True
    assert cache.peek(1) == (True, _Entry(version=3, items=(2,)))

    # transform_active_entries updates fallback entries in active scope only
    assert (
        cache.transform_active_entries(
            updater=lambda e: _Entry(version=e.version + 10, items=e.items) if e.version < 10 else None
        )
        == 1
    )
    assert cache.peek(1) == (True, _Entry(version=13, items=(2,)))

    # Switch to authoritative mode and test sparse default removal, delete, set, and run_mutation
    assert await cache.load_all(loader=AsyncMock(return_value={1: _Entry(version=1, items=(1,))})) is True
    assert cache.update_if_cached(1, updater=lambda _e: _Entry(version=0)) is True
    assert 1 not in cache._entries  # sparse default pruned from backing dict
    assert cache.peek(1) == (True, _Entry(version=0))

    assert cache.set(1, value=_Entry(version=4, items=(4,))) is True
    assert cache.peek(1) == (True, _Entry(version=4, items=(4,)))
    assert cache.delete(1) is True
    assert cache.peek(1) == (True, _Entry(version=0))

    # run_mutation: clean rollback preserves cache; cancellation and ambiguous commit invalidate only that key
    assert cache.set(2, value=_Entry(version=5, items=(5,))) is True
    with pytest.raises(RuntimeError, match="clean rollback"):
        await cache.run_mutation(
            2,
            operation=AsyncMock(side_effect=RuntimeError("clean rollback")),
            on_commit=lambda _res, _scope: None,
        )
    assert cache.peek(2) == (True, _Entry(version=5, items=(5,)))

    with pytest.raises(asyncio.CancelledError):
        await cache.run_mutation(
            2,
            operation=AsyncMock(side_effect=asyncio.CancelledError()),
            on_commit=lambda _res, _scope: None,
        )
    assert cache.peek(2) == (False, None)
    assert cache.peek(1) == (True, _Entry(version=0))

    # Stale-scope mutation failure does not invalidate newer scope
    assert cache.set(2, value=_Entry(version=6, items=(6,))) is True
    tx_started = asyncio.Event()
    tx_release = asyncio.Event()

    async def _ambiguous_old_scope(_session) -> None:
        tx_started.set()
        await tx_release.wait()
        raise mark_commit_ambiguous(ConnectionResetError("ack lost"))

    old_tx = asyncio.create_task(
        cache.run_mutation(
            2,
            operation=_ambiguous_old_scope,
            on_commit=lambda _res, _scope: None,
        )
    )
    await tx_started.wait()
    scoped_client[0] = (True, 3)
    assert await cache.load_all(loader=AsyncMock(return_value={2: _Entry(version=7, items=(7,))})) is True
    tx_release.set()
    with pytest.raises(ConnectionResetError):
        await old_tx
    assert cache.peek(2) == (True, _Entry(version=7, items=(7,)))


async def test_authoritative_cache_load_all_coordinates_with_concurrent_same_scope_mutations(
    scoped_client: list[tuple[bool, int]],
):
    del scoped_client
    cache: AuthoritativeCache[int, _Entry] = AuthoritativeCache(
        default_factory=lambda _key: _Entry(version=0),
    )

    # 1. Same-scope run_mutation commits while load_all is in flight -> key marked dirty, untouched keys clean
    load_started = asyncio.Event()
    load_release = asyncio.Event()

    async def _slow_load_all() -> dict[int, _Entry]:
        load_started.set()
        await load_release.wait()
        return {1: _Entry(version=1, items=(1,)), 2: _Entry(version=1, items=(2,))}

    load_task = asyncio.create_task(cache.load_all(loader=_slow_load_all))
    await load_started.wait()

    await cache.run_mutation(
        1,
        operation=AsyncMock(return_value=_Entry(version=2, items=(99,))),
        on_commit=lambda res, scope: cache.set(1, value=res, scope=scope),
    )
    assert cache.peek(1) == (True, _Entry(version=2, items=(99,)))

    load_release.set()
    assert await load_task is True
    assert cache.peek(1) == (False, None)
    assert cache.peek(2) == (True, _Entry(version=1, items=(2,)))

    # 2. Direct set() and invalidate() during load_all mark those keys dirty rather than overwriting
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

    # 3. run_mutation started before load_all and committing after load_all:
    #    full-entry set writes through cleanly, while partial update_if_cached leaves key dirty for reload.
    cache.clear()
    load_started.clear()
    load_release.clear()
    set_started = asyncio.Event()
    set_release = asyncio.Event()
    partial_started = asyncio.Event()
    partial_release = asyncio.Event()

    async def _slow_set_op(_session) -> _Entry:
        set_started.set()
        await set_release.wait()
        return _Entry(version=5, items=(5,))

    async def _slow_partial_op(_session) -> _Entry:
        partial_started.set()
        await partial_release.wait()
        return _Entry(version=6, items=(6,))

    set_task = asyncio.create_task(
        cache.run_mutation(
            1,
            operation=_slow_set_op,
            on_commit=lambda res, scope: cache.set(1, value=res, scope=scope),
        )
    )
    partial_task = asyncio.create_task(
        cache.run_mutation(
            2,
            operation=_slow_partial_op,
            on_commit=lambda res, scope: cache.update_if_cached(2, updater=lambda _cur: res, scope=scope),
        )
    )
    await set_started.wait()
    await partial_started.wait()

    load_task_overlap = asyncio.create_task(cache.load_all(loader=_slow_load_all))
    await load_started.wait()
    load_release.set()
    assert await load_task_overlap is True
    assert cache.peek(1) == (False, None)
    assert cache.peek(2) == (False, None)

    set_release.set()
    partial_release.set()
    await asyncio.gather(set_task, partial_task)
    assert cache.peek(1) == (True, _Entry(version=5, items=(5,)))
    assert cache.peek(2) == (False, None)


async def test_authoritative_cache_run_global_mutation_coordinates_concurrent_mutations(
    scoped_client: list[tuple[bool, int]],
):
    cache: AuthoritativeCache[int, _Entry] = AuthoritativeCache(
        default_factory=lambda _key: _Entry(version=0),
    )
    assert (
        await cache.load_all(
            loader=AsyncMock(
                return_value={
                    1: _Entry(version=1, items=(1,)),
                    2: _Entry(version=1, items=(2,)),
                    3: _Entry(version=1, items=(3,)),
                }
            )
        )
        is True
    )

    # 1. Overlapping mutations (committing during global tx AND started before global tx finishes)
    #    are invalidated when on_commit returns True, while untouched key 3 remains cached.
    global_started = asyncio.Event()
    global_release = asyncio.Event()
    pending_started = asyncio.Event()
    pending_release = asyncio.Event()

    async def _global_tx(_session) -> int:
        global_started.set()
        await global_release.wait()
        return 1

    async def _pending_tx(_session) -> _Entry:
        pending_started.set()
        await pending_release.wait()
        return _Entry(version=2, items=(20,))

    global_task = asyncio.create_task(
        cache.run_global_mutation(
            operation=_global_tx,
            on_commit=lambda count, _scope: count > 0,
        )
    )
    await global_started.wait()

    # Mutation on key 1 commits during global tx
    await cache.run_mutation(
        1,
        operation=AsyncMock(return_value=_Entry(version=2, items=(10,))),
        on_commit=lambda res, scope: cache.set(1, value=res, scope=scope),
    )
    # Mutation on key 2 is still in flight when global tx commits
    pending_task = asyncio.create_task(
        cache.run_mutation(
            2,
            operation=_pending_tx,
            on_commit=lambda res, scope: cache.set(2, value=res, scope=scope),
        )
    )
    await pending_started.wait()

    global_release.set()
    assert await global_task == 1
    assert cache.peek(1) == (False, None)
    assert cache.peek(2) == (False, None)
    assert cache.peek(3) == (True, _Entry(version=1, items=(3,)))

    pending_release.set()
    await pending_task

    # 2. When on_commit returns False, concurrent mutations are not invalidated
    assert cache.set(1, value=_Entry(version=3, items=(10,))) is True
    assert cache.set(2, value=_Entry(version=3, items=(20,))) is True
    global_started.clear()
    global_release.clear()

    noop_global_task = asyncio.create_task(
        cache.run_global_mutation(
            operation=_global_tx,
            on_commit=lambda _count, _scope: False,
        )
    )
    await global_started.wait()
    await cache.run_mutation(
        1,
        operation=AsyncMock(return_value=_Entry(version=4, items=(11,))),
        on_commit=lambda res, scope: cache.set(1, value=res, scope=scope),
    )
    global_release.set()
    await noop_global_task
    assert cache.peek(1) == (True, _Entry(version=4, items=(11,)))
    assert cache.peek(2) == (True, _Entry(version=3, items=(20,)))

    # 3. Ambiguous failure invokes on_ambiguous_error only if scope still matches
    ambiguous_calls: list[tuple[bool, int]] = []
    err_started = asyncio.Event()
    err_release = asyncio.Event()

    async def _failing_global_tx(_session) -> int:
        err_started.set()
        await err_release.wait()
        raise mark_commit_ambiguous(ConnectionResetError("ack lost"))

    failing_old_scope = asyncio.create_task(
        cache.run_global_mutation(
            operation=_failing_global_tx,
            on_commit=lambda _count, _scope: True,
            on_ambiguous_error=lambda scope: ambiguous_calls.append(scope),
        )
    )
    await err_started.wait()
    scoped_client[0] = (True, 2)
    err_release.set()
    with pytest.raises(ConnectionResetError):
        await failing_old_scope
    assert ambiguous_calls == [(True, 1)]
    assert cache.clear(scope=(True, 1)) is False

    err_started.clear()
    err_release.clear()
    failing_active_scope = asyncio.create_task(
        cache.run_global_mutation(
            operation=_failing_global_tx,
            on_commit=lambda _count, _scope: True,
        )
    )
    await err_started.wait()
    err_release.set()
    with pytest.raises(ConnectionResetError):
        await failing_active_scope
    assert cache.is_loaded() is False


async def test_authoritative_cache_run_mutation_invokes_on_ambiguous_error(
    scoped_client: list[tuple[bool, int]],
):
    del scoped_client
    cache: AuthoritativeCache[int, _Entry] = AuthoritativeCache(
        default_factory=lambda _key: _Entry(version=0),
    )
    assert await cache.load_all(loader=AsyncMock(return_value={1: _Entry(version=1, items=(1,))})) is True

    ambiguous_scopes: list[tuple[bool, int]] = []

    with pytest.raises(RuntimeError, match="clean rollback"):
        await cache.run_mutation(
            1,
            operation=AsyncMock(side_effect=RuntimeError("clean rollback")),
            on_commit=lambda _res, _scope: None,
            on_ambiguous_error=lambda scope: ambiguous_scopes.append(scope),
        )
    assert ambiguous_scopes == []
    assert cache.peek(1) == (True, _Entry(version=1, items=(1,)))

    with pytest.raises(ConnectionResetError, match="ack lost"):
        await cache.run_mutation(
            1,
            operation=AsyncMock(side_effect=mark_commit_ambiguous(ConnectionResetError("ack lost"))),
            on_commit=lambda _res, _scope: None,
            on_ambiguous_error=lambda scope: ambiguous_scopes.append(scope),
        )
    assert ambiguous_scopes == [(True, 1)]
    assert cache.peek(1) == (False, None)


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


async def test_authoritative_cache_run_serialized_mutation(
    scoped_client: list[tuple[bool, int]],
):
    cache: AuthoritativeCache[int, _Entry] = AuthoritativeCache(
        default_factory=lambda _key: _Entry(version=0),
    )
    assert await cache.load_all(loader=AsyncMock(return_value={1: _Entry(version=1, items=(1,))})) is True

    # 1. Clean rollback preserves cache and does not call on_ambiguous_error.
    ambiguous_scopes: list[tuple[bool, int]] = []
    with pytest.raises(RuntimeError, match="clean rollback"):
        await cache.run_serialized_mutation(
            1,
            runner=AsyncMock(side_effect=RuntimeError("clean rollback")),
            on_commit=lambda _res, _scope: None,
            on_ambiguous_error=lambda scope: ambiguous_scopes.append(scope),
        )
    assert ambiguous_scopes == []
    assert cache.peek(1) == (True, _Entry(version=1, items=(1,)))

    # 2. Ambiguous commit and cancellation invalidate only the targeted key and invoke callback.
    with pytest.raises(ConnectionResetError, match="ack lost"):
        await cache.run_serialized_mutation(
            1,
            runner=AsyncMock(side_effect=mark_commit_ambiguous(ConnectionResetError("ack lost"))),
            on_commit=lambda _res, _scope: None,
            on_ambiguous_error=lambda scope: ambiguous_scopes.append(scope),
        )
    assert ambiguous_scopes == [(True, 1)]
    assert cache.peek(1) == (False, None)

    assert cache.set(1, value=_Entry(version=2, items=(2,))) is True
    with pytest.raises(asyncio.CancelledError):
        await cache.run_serialized_mutation(
            1,
            runner=AsyncMock(side_effect=asyncio.CancelledError()),
            on_commit=lambda _res, _scope: None,
            on_ambiguous_error=lambda scope: ambiguous_scopes.append(scope),
        )
    assert ambiguous_scopes == [(True, 1), (True, 1)]
    assert cache.peek(1) == (False, None)

    # 3. Concurrent load_all taints keys mutated by run_serialized_mutation.
    load_started = asyncio.Event()
    load_release = asyncio.Event()

    async def _slow_load_all() -> dict[int, _Entry]:
        load_started.set()
        await load_release.wait()
        return {1: _Entry(version=1), 2: _Entry(version=2)}

    load_task = asyncio.create_task(cache.load_all(loader=_slow_load_all))
    await load_started.wait()
    await cache.run_serialized_mutation(
        1,
        runner=AsyncMock(return_value=_Entry(version=10)),
        on_commit=lambda res, scope: cache.set(1, value=res, scope=scope),
    )
    load_release.set()
    assert await load_task is True
    assert cache.peek(1) == (False, None)
    assert cache.peek(2) == (True, _Entry(version=2))

    # 4. Stale scope guard prevents mutating a newer scope after scope change mid-runner.
    runner_started = asyncio.Event()
    runner_release = asyncio.Event()

    async def _slow_runner() -> _Entry:
        runner_started.set()
        await runner_release.wait()
        return _Entry(version=99)

    mut_task = asyncio.create_task(
        cache.run_serialized_mutation(
            2,
            runner=_slow_runner,
            on_commit=lambda res, scope: cache.set(2, value=res, scope=scope),
        )
    )
    await runner_started.wait()
    scoped_client[0] = (True, 2)
    assert await cache.load_all(loader=AsyncMock(return_value={2: _Entry(version=20)})) is True
    runner_release.set()
    await mut_task
    assert cache.peek(2) == (True, _Entry(version=20))

    # 5. Failing on_commit invalidates the key and calls on_ambiguous_error without masking the error.
    assert cache.set(2, value=_Entry(version=30)) is True
    on_commit_ambiguous: list[tuple[bool, int]] = []

    def _boom_on_commit(_res: _Entry, _scope: tuple[bool, int]) -> None:
        raise ValueError("on_commit boom")

    with pytest.raises(ValueError, match="on_commit boom"):
        await cache.run_serialized_mutation(
            2,
            runner=AsyncMock(return_value=_Entry(version=31)),
            on_commit=_boom_on_commit,
            on_ambiguous_error=lambda scope: on_commit_ambiguous.append(scope),
        )
    assert on_commit_ambiguous == [(True, 2)]
    assert cache.peek(2) == (False, None)

    # 6. Failing on_ambiguous_error never masks the original DB or on_commit failure.
    assert cache.set(2, value=_Entry(version=40)) is True
    with pytest.raises(ConnectionResetError, match="ack lost"):
        await cache.run_serialized_mutation(
            2,
            runner=AsyncMock(side_effect=mark_commit_ambiguous(ConnectionResetError("ack lost"))),
            on_commit=lambda _res, _scope: None,
            on_ambiguous_error=lambda _scope: (_ for _ in ()).throw(RuntimeError("callback boom")),
        )
    assert cache.peek(2) == (False, None)

    assert cache.set(2, value=_Entry(version=41)) is True
    with pytest.raises(ValueError, match="on_commit boom"):
        await cache.run_serialized_mutation(
            2,
            runner=AsyncMock(return_value=_Entry(version=42)),
            on_commit=_boom_on_commit,
            on_ambiguous_error=lambda _scope: (_ for _ in ()).throw(RuntimeError("callback boom")),
        )
    assert cache.peek(2) == (False, None)
