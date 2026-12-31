import asyncio
from collections.abc import Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from unittest.mock import AsyncMock, MagicMock

import pytest

from data import client
from data.common import cache_mutations
from data.common.cache import AuthoritativeCache, ScopedGlobalMutation, ScopedKeyMutation
from data.common.cache_mutations import (
    delete_through_cache,
    invoke_ambiguous_error_safely,
    run_cached_global_transaction,
    run_cached_transaction,
    run_serialized_cache_mutation,
    save_through_cache,
    should_invalidate_cache_on_error,
    update_through_cache,
)
from data.common.errors import PG_SERIALIZATION_FAILURE_SQLSTATE, mark_commit_ambiguous


@dataclass(frozen=True, slots=True)
class _Entry:
    version: int
    items: tuple[int, ...] = ()


class _FakePGError(Exception):
    def __init__(self, *, sqlstate: str) -> None:
        super().__init__(f"fake pg error {sqlstate}")
        self.sqlstate = sqlstate


@pytest.fixture
def scoped_client(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[tuple[bool, int]]]:
    current_lifecycle_state = [(True, 1)]
    monkeypatch.setattr(client, "get_db_lifecycle_state", lambda: current_lifecycle_state[0])

    @asynccontextmanager
    async def _fake_tx_ctx():
        yield MagicMock()

    monkeypatch.setattr(client, "get_transaction", _fake_tx_ctx)
    yield current_lifecycle_state


def test_should_invalidate_cache_on_error():
    assert should_invalidate_cache_on_error(exc=RuntimeError("clean rollback")) is False
    assert should_invalidate_cache_on_error(exc=mark_commit_ambiguous(RuntimeError("ack lost"))) is True
    assert should_invalidate_cache_on_error(exc=asyncio.CancelledError()) is True


def test_invoke_ambiguous_error_safely(caplog: pytest.LogCaptureFixture):
    invoke_ambiguous_error_safely(on_ambiguous_error=None, lifecycle_state=(True, 1))

    seen: list[tuple[bool, int]] = []
    invoke_ambiguous_error_safely(
        on_ambiguous_error=lambda lifecycle_state: seen.append(lifecycle_state), lifecycle_state=(True, 1)
    )
    assert seen == [(True, 1)]

    with caplog.at_level("WARNING", logger="grouchibot.data.cache_mutations"):
        invoke_ambiguous_error_safely(
            on_ambiguous_error=lambda _lifecycle_state: (_ for _ in ()).throw(RuntimeError("callback boom")),
            lifecycle_state=(True, 2),
        )
    assert any("on_ambiguous_error" in record.getMessage() for record in caplog.records)


async def test_run_serialized_cache_mutation(scoped_client: list[tuple[bool, int]]):
    cache: AuthoritativeCache[int, _Entry] = AuthoritativeCache(
        default_factory=lambda _key: _Entry(version=0),
    )
    assert await cache.load_all(loader=AsyncMock(return_value={1: _Entry(version=1, items=(1,))})) is True

    # 1. Clean rollback preserves cache and skips on_ambiguous_error.
    ambiguous_lifecycle_states: list[tuple[bool, int]] = []
    with pytest.raises(RuntimeError, match="clean rollback"):
        await run_serialized_cache_mutation(
            cache,
            1,
            runner=AsyncMock(side_effect=RuntimeError("clean rollback")),
            on_commit=lambda _res, _tx: None,
            on_ambiguous_error=lambda lifecycle_state: ambiguous_lifecycle_states.append(lifecycle_state),
        )
    assert ambiguous_lifecycle_states == []
    assert cache.peek(1) == (True, _Entry(version=1, items=(1,)))

    # 2. Ambiguous commit and cancellation invalidate only the targeted key and invoke callback.
    with pytest.raises(ConnectionResetError, match="ack lost"):
        await run_serialized_cache_mutation(
            cache,
            1,
            runner=AsyncMock(side_effect=mark_commit_ambiguous(ConnectionResetError("ack lost"))),
            on_commit=lambda _res, _tx: None,
            on_ambiguous_error=lambda lifecycle_state: ambiguous_lifecycle_states.append(lifecycle_state),
        )
    assert ambiguous_lifecycle_states == [(True, 1)]
    assert cache.peek(1) == (False, None)

    assert cache.set(1, value=_Entry(version=2, items=(2,))) is True
    with pytest.raises(asyncio.CancelledError):
        await run_serialized_cache_mutation(
            cache,
            1,
            runner=AsyncMock(side_effect=asyncio.CancelledError()),
            on_commit=lambda _res, _tx: None,
            on_ambiguous_error=lambda lifecycle_state: ambiguous_lifecycle_states.append(lifecycle_state),
        )
    assert ambiguous_lifecycle_states == [(True, 1), (True, 1)]
    assert cache.peek(1) == (False, None)

    # 3. Concurrent load_all taints keys mutated by run_serialized_cache_mutation.
    load_started = asyncio.Event()
    load_release = asyncio.Event()

    async def _slow_load_all() -> dict[int, _Entry]:
        load_started.set()
        await load_release.wait()
        return {1: _Entry(version=1), 2: _Entry(version=2)}

    load_task = asyncio.create_task(cache.load_all(loader=_slow_load_all))
    await load_started.wait()
    await run_serialized_cache_mutation(
        cache,
        1,
        runner=AsyncMock(return_value=_Entry(version=10)),
        on_commit=lambda res, tx: tx.set(res),
    )
    load_release.set()
    assert await load_task is True
    assert cache.peek(1) == (False, None)
    assert cache.peek(2) == (True, _Entry(version=2))

    # 4. Stale lifecycle state guard prevents mutating a newer lifecycle state after it changes mid-runner.
    runner_started = asyncio.Event()
    runner_release = asyncio.Event()

    async def _slow_runner() -> _Entry:
        runner_started.set()
        await runner_release.wait()
        return _Entry(version=99)

    mut_task = asyncio.create_task(
        run_serialized_cache_mutation(
            cache,
            2,
            runner=_slow_runner,
            on_commit=lambda res, tx: tx.set(res),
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

    def _boom_on_commit(_res: _Entry, _tx: ScopedKeyMutation[int, _Entry]) -> None:
        raise ValueError("on_commit boom")

    with pytest.raises(ValueError, match="on_commit boom"):
        await run_serialized_cache_mutation(
            cache,
            2,
            runner=AsyncMock(return_value=_Entry(version=31)),
            on_commit=_boom_on_commit,
            on_ambiguous_error=lambda lifecycle_state: on_commit_ambiguous.append(lifecycle_state),
        )
    assert on_commit_ambiguous == [(True, 2)]
    assert cache.peek(2) == (False, None)

    # 6. Failing on_ambiguous_error never masks the original DB or on_commit failure.
    assert cache.set(2, value=_Entry(version=40)) is True
    with pytest.raises(ConnectionResetError, match="ack lost"):
        await run_serialized_cache_mutation(
            cache,
            2,
            runner=AsyncMock(side_effect=mark_commit_ambiguous(ConnectionResetError("ack lost"))),
            on_commit=lambda _res, _tx: None,
            on_ambiguous_error=lambda _lifecycle_state: (_ for _ in ()).throw(RuntimeError("callback boom")),
        )
    assert cache.peek(2) == (False, None)

    assert cache.set(2, value=_Entry(version=41)) is True
    with pytest.raises(ValueError, match="on_commit boom"):
        await run_serialized_cache_mutation(
            cache,
            2,
            runner=AsyncMock(return_value=_Entry(version=42)),
            on_commit=_boom_on_commit,
            on_ambiguous_error=lambda _lifecycle_state: (_ for _ in ()).throw(RuntimeError("callback boom")),
        )
    assert cache.peek(2) == (False, None)


async def test_run_cached_transaction_error_handling_and_load_all_overlap(
    scoped_client: list[tuple[bool, int]],
):
    cache: AuthoritativeCache[int, _Entry] = AuthoritativeCache(
        default_factory=lambda _key: _Entry(version=0),
    )
    assert await cache.load_all(loader=AsyncMock(return_value={1: _Entry(version=1), 2: _Entry(version=5)})) is True

    ambiguous_lifecycle_states: list[tuple[bool, int]] = []
    with pytest.raises(RuntimeError, match="clean rollback"):
        await run_cached_transaction(
            cache,
            1,
            operation=AsyncMock(side_effect=RuntimeError("clean rollback")),
            on_commit=lambda _res, _tx: None,
            on_ambiguous_error=lambda lifecycle_state: ambiguous_lifecycle_states.append(lifecycle_state),
        )
    assert ambiguous_lifecycle_states == []
    assert cache.peek(1) == (True, _Entry(version=1))

    with pytest.raises(ConnectionResetError, match="ack lost"):
        await run_cached_transaction(
            cache,
            1,
            operation=AsyncMock(side_effect=mark_commit_ambiguous(ConnectionResetError("ack lost"))),
            on_commit=lambda _res, _tx: None,
            on_ambiguous_error=lambda lifecycle_state: ambiguous_lifecycle_states.append(lifecycle_state),
        )
    assert ambiguous_lifecycle_states == [(True, 1)]
    assert cache.peek(1) == (False, None)
    assert cache.peek(2) == (True, _Entry(version=5))

    # Mutation started before load_all and committing after load_all:
    # full-entry set writes through cleanly, while partial update_if_cached leaves key dirty for reload.
    cache.clear()
    load_started = asyncio.Event()
    load_release = asyncio.Event()
    set_started = asyncio.Event()
    set_release = asyncio.Event()
    partial_started = asyncio.Event()
    partial_release = asyncio.Event()

    async def _slow_load_all() -> dict[int, _Entry]:
        load_started.set()
        await load_release.wait()
        return {1: _Entry(version=1), 2: _Entry(version=1)}

    async def _slow_set_op(_session) -> _Entry:
        set_started.set()
        await set_release.wait()
        return _Entry(version=5, items=(5,))

    async def _slow_partial_op(_session) -> _Entry:
        partial_started.set()
        await partial_release.wait()
        return _Entry(version=6, items=(6,))

    set_task = asyncio.create_task(
        run_cached_transaction(
            cache,
            1,
            operation=_slow_set_op,
            on_commit=lambda res, tx: tx.set(res),
        )
    )
    partial_task = asyncio.create_task(
        run_cached_transaction(
            cache,
            2,
            operation=_slow_partial_op,
            on_commit=lambda res, tx: tx.update_if_cached(updater=lambda _cur: res),
        )
    )
    await set_started.wait()
    await partial_started.wait()

    load_task = asyncio.create_task(cache.load_all(loader=_slow_load_all))
    await load_started.wait()
    load_release.set()
    assert await load_task is True
    assert cache.peek(1) == (False, None)
    assert cache.peek(2) == (False, None)

    set_release.set()
    partial_release.set()
    await asyncio.gather(set_task, partial_task)
    assert cache.peek(1) == (True, _Entry(version=5, items=(5,)))
    assert cache.peek(2) == (False, None)

    # Stale ambiguous error does not invalidate a newer lifecycle state.
    tx_started = asyncio.Event()
    tx_release = asyncio.Event()

    async def _ambiguous_old_scope(_session) -> None:
        tx_started.set()
        await tx_release.wait()
        raise mark_commit_ambiguous(ConnectionResetError("ack lost"))

    old_tx = asyncio.create_task(
        run_cached_transaction(
            cache,
            1,
            operation=_ambiguous_old_scope,
            on_commit=lambda _res, _tx: None,
        )
    )
    await tx_started.wait()
    scoped_client[0] = (True, 2)
    assert await cache.load_all(loader=AsyncMock(return_value={1: _Entry(version=7)})) is True
    tx_release.set()
    with pytest.raises(ConnectionResetError):
        await old_tx
    assert cache.peek(1) == (True, _Entry(version=7))


async def test_run_cached_global_transaction_coordinates_and_handles_errors(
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

    # 1. Overlapping mutations are invalidated when on_commit returns True.
    global_task = asyncio.create_task(
        run_cached_global_transaction(
            cache,
            operation=_global_tx,
            on_commit=lambda count, _tx: count > 0,
        )
    )
    await global_started.wait()
    await save_through_cache(
        cache,
        1,
        operation=AsyncMock(return_value=_Entry(version=2, items=(10,))),
    )
    pending_task = asyncio.create_task(
        save_through_cache(
            cache,
            2,
            operation=_pending_tx,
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
    assert cache.peek(2) == (False, None)

    # 2. When on_commit returns False, concurrent mutations stay cached.
    assert cache.set(1, value=_Entry(version=3, items=(10,))) is True
    assert cache.set(2, value=_Entry(version=3, items=(20,))) is True
    global_started.clear()
    global_release.clear()

    noop_global_task = asyncio.create_task(
        run_cached_global_transaction(
            cache,
            operation=_global_tx,
            on_commit=lambda _count, _tx: False,
        )
    )
    await global_started.wait()
    await save_through_cache(
        cache,
        1,
        operation=AsyncMock(return_value=_Entry(version=4, items=(11,))),
    )
    global_release.set()
    await noop_global_task
    assert cache.peek(1) == (True, _Entry(version=4, items=(11,)))
    assert cache.peek(2) == (True, _Entry(version=3, items=(20,)))

    # 3. Failing on_commit clears cache when no on_ambiguous_error is supplied.
    def _boom_global(_count: int, _tx: ScopedGlobalMutation[int, _Entry]) -> bool:
        raise ValueError("global on_commit boom")

    with pytest.raises(ValueError, match="global on_commit boom"):
        await run_cached_global_transaction(
            cache,
            operation=AsyncMock(return_value=1),
            on_commit=_boom_global,
        )
    assert cache.is_loaded() is False

    # 4. Failing on_ambiguous_error on global on_commit failure still clears cache and never masks the error.
    assert await cache.load_all(loader=AsyncMock(return_value={1: _Entry(version=1)})) is True
    with pytest.raises(ValueError, match="global on_commit boom"):
        await run_cached_global_transaction(
            cache,
            operation=AsyncMock(return_value=1),
            on_commit=_boom_global,
            on_ambiguous_error=lambda _lifecycle_state: (_ for _ in ()).throw(RuntimeError("cb boom")),
        )
    assert cache.is_loaded() is False

    # 5. Clean rollback preserves cache and skips on_ambiguous_error; CancelledError clears and notifies.
    assert await cache.load_all(loader=AsyncMock(return_value={1: _Entry(version=1)})) is True
    rollback_calls: list[tuple[bool, int]] = []
    with pytest.raises(RuntimeError, match="clean rollback"):
        await run_cached_global_transaction(
            cache,
            operation=AsyncMock(side_effect=RuntimeError("clean rollback")),
            on_commit=lambda _count, _tx: True,
            on_ambiguous_error=lambda lifecycle_state: rollback_calls.append(lifecycle_state),
        )
    assert rollback_calls == []
    assert cache.is_loaded() is True
    assert cache.peek(1) == (True, _Entry(version=1))

    cancel_calls: list[tuple[bool, int]] = []
    with pytest.raises(asyncio.CancelledError):
        await run_cached_global_transaction(
            cache,
            operation=AsyncMock(side_effect=asyncio.CancelledError()),
            on_commit=lambda _count, _tx: True,
            on_ambiguous_error=lambda lifecycle_state: cancel_calls.append(lifecycle_state),
        )
    assert cancel_calls == [(True, 1)]
    assert cache.is_loaded() is False

    # 6. Ambiguous failure invokes on_ambiguous_error with captured state without clearing a newer one,
    #    and clears the active lifecycle state when unchanged.
    assert await cache.load_all(loader=AsyncMock(return_value={1: _Entry(version=1)})) is True
    ambiguous_calls: list[tuple[bool, int]] = []
    err_started = asyncio.Event()
    err_release = asyncio.Event()

    async def _failing_global_tx(_session) -> int:
        err_started.set()
        await err_release.wait()
        raise mark_commit_ambiguous(ConnectionResetError("ack lost"))

    failing_old_scope = asyncio.create_task(
        run_cached_global_transaction(
            cache,
            operation=_failing_global_tx,
            on_commit=lambda _count, _tx: True,
            on_ambiguous_error=lambda lifecycle_state: ambiguous_calls.append(lifecycle_state),
        )
    )
    await err_started.wait()
    scoped_client[0] = (True, 2)
    assert await cache.load_all(loader=AsyncMock(return_value={1: _Entry(version=9)})) is True
    err_release.set()
    with pytest.raises(ConnectionResetError):
        await failing_old_scope
    assert ambiguous_calls == [(True, 1)]
    assert cache.is_loaded() is True
    assert cache.peek(1) == (True, _Entry(version=9))

    err_started.clear()
    err_release.clear()
    failing_active_scope = asyncio.create_task(
        run_cached_global_transaction(
            cache,
            operation=_failing_global_tx,
            on_commit=lambda _count, _tx: True,
        )
    )
    await err_started.wait()
    err_release.set()
    with pytest.raises(ConnectionResetError):
        await failing_active_scope
    assert cache.is_loaded() is False


async def test_write_through_helpers_save_update_delete_and_retry_log(
    scoped_client: list[tuple[bool, int]],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
):
    del scoped_client
    cache: AuthoritativeCache[int, _Entry] = AuthoritativeCache(
        default_factory=lambda _key: _Entry(version=0),
    )
    assert await cache.load_all(loader=AsyncMock(return_value={})) is True

    # save_through_cache defaults to idempotent=False to match other transaction helpers.
    recorded_idempotent: list[bool] = []
    real_run_transaction = cache_mutations.run_transaction

    async def _spy_run_transaction(operation, *, idempotent=False, operation_name=None):
        recorded_idempotent.append(idempotent)
        return await real_run_transaction(
            operation,
            idempotent=idempotent,
            operation_name=operation_name,
        )

    # save_through_cache with identity value (to_cache_value omitted).
    with monkeypatch.context() as mp:
        mp.setattr(cache_mutations, "run_transaction", _spy_run_transaction)
        saved = await save_through_cache(
            cache,
            1,
            operation=AsyncMock(return_value=_Entry(version=1, items=(1,))),
        )
    assert recorded_idempotent == [False]
    assert saved == _Entry(version=1, items=(1,))
    assert cache.peek(1) == (True, _Entry(version=1, items=(1,)))

    # save_through_cache with custom mapping (e.g., detaching/cloning).
    raw_saved = await save_through_cache(
        cache,
        2,
        operation=AsyncMock(return_value=7),
        to_cache_value=lambda version: _Entry(version=version, items=(version,)),
    )
    assert raw_saved == 7
    assert cache.peek(2) == (True, _Entry(version=7, items=(7,)))

    # update_through_cache updates clean entries and respects updater returning None.
    await update_through_cache(
        cache,
        1,
        operation=AsyncMock(return_value=9),
        updater=lambda cur, item: _Entry(version=cur.version + 1, items=(*cur.items, item)),
    )
    assert cache.peek(1) == (True, _Entry(version=2, items=(1, 9)))

    await update_through_cache(
        cache,
        1,
        operation=AsyncMock(return_value=99),
        updater=lambda _cur, _item: None,
    )
    assert cache.peek(1) == (True, _Entry(version=2, items=(1, 9)))

    # update_through_cache leaves dirty authoritative keys uncached (reloaded on next read).
    assert cache.invalidate(1) is True
    await update_through_cache(
        cache,
        1,
        operation=AsyncMock(return_value=10),
        updater=lambda cur, item: _Entry(version=cur.version + 1, items=(item,)),
    )
    assert cache.peek(1) == (False, None)

    # delete_through_cache reverts to default on commit, preserves cache on clean rollback.
    with pytest.raises(RuntimeError, match="clean rollback"):
        await delete_through_cache(
            cache,
            2,
            operation=AsyncMock(side_effect=RuntimeError("clean rollback")),
        )
    assert cache.peek(2) == (True, _Entry(version=7, items=(7,)))

    deleted = await delete_through_cache(
        cache,
        2,
        operation=AsyncMock(return_value="removed"),
    )
    assert deleted == "removed"
    assert cache.peek(2) == (True, _Entry(version=0))

    # Retry log preserves the caller's operation name rather than internal helper wrappers.
    attempts = 0

    async def _named_flaky_save(_session) -> _Entry:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise _FakePGError(sqlstate=PG_SERIALIZATION_FAILURE_SQLSTATE)
        return _Entry(version=3)

    with caplog.at_level("WARNING", logger="grouchibot.data.retry"):
        res = await save_through_cache(
            cache,
            3,
            operation=_named_flaky_save,
        )
    assert res == _Entry(version=3)
    assert attempts == 2
    assert any(
        "test_write_through_helpers_save_update_delete_and_retry_log" in record.getMessage()
        for record in caplog.records
    )
    assert not any("save_through_cache" in record.getMessage() for record in caplog.records)


async def test_run_cached_global_transaction_coordinates_with_inflight_load_all(
    scoped_client: list[tuple[bool, int]],
):
    del scoped_client
    cache: AuthoritativeCache[int, _Entry] = AuthoritativeCache(
        default_factory=lambda _key: _Entry(version=0),
    )

    async def _controlled_load(
        started: asyncio.Event,
        release: asyncio.Event,
        payload: dict[int, _Entry],
    ) -> dict[int, _Entry]:
        started.set()
        await release.wait()
        return payload

    # 1. Global commit (on_commit=True) with zero overlapping per-key mutations aborts in-flight load_all.
    started = asyncio.Event()
    release = asyncio.Event()
    load_task = asyncio.create_task(
        cache.load_all(loader=lambda: _controlled_load(started, release, {1: _Entry(version=1)}))
    )
    await started.wait()
    await run_cached_global_transaction(
        cache,
        operation=AsyncMock(return_value=1),
        on_commit=lambda count, _tx: count > 0,
    )
    release.set()
    assert await load_task is False
    assert cache.is_loaded() is False
    assert cache.peek(1) == (False, None)

    # 2. Ambiguous commit error during in-flight load_all clears cache and prevents stale repopulation.
    assert await cache.load_all(loader=AsyncMock(return_value={1: _Entry(version=2)})) is True
    started.clear()
    release.clear()
    load_task = asyncio.create_task(
        cache.load_all(loader=lambda: _controlled_load(started, release, {1: _Entry(version=2)}))
    )
    await started.wait()
    with pytest.raises(ConnectionResetError, match="ack lost"):
        await run_cached_global_transaction(
            cache,
            operation=AsyncMock(side_effect=mark_commit_ambiguous(ConnectionResetError("ack lost"))),
            on_commit=lambda _count, _tx: True,
        )
    assert cache.is_loaded() is False
    release.set()
    assert await load_task is False
    assert cache.is_loaded() is False
    assert cache.peek(1) == (False, None)

    # 3. CancelledError during in-flight load_all clears cache and prevents stale repopulation.
    assert await cache.load_all(loader=AsyncMock(return_value={1: _Entry(version=3)})) is True
    started.clear()
    release.clear()
    load_task = asyncio.create_task(
        cache.load_all(loader=lambda: _controlled_load(started, release, {1: _Entry(version=3)}))
    )
    await started.wait()
    with pytest.raises(asyncio.CancelledError):
        await run_cached_global_transaction(
            cache,
            operation=AsyncMock(side_effect=asyncio.CancelledError()),
            on_commit=lambda _count, _tx: True,
        )
    assert cache.is_loaded() is False
    release.set()
    assert await load_task is False
    assert cache.is_loaded() is False
    assert cache.peek(1) == (False, None)

    # 4. Clean rollback or on_commit=False finishing before load_all completes allows load_all to commit.
    started.clear()
    release.clear()
    load_task = asyncio.create_task(
        cache.load_all(loader=lambda: _controlled_load(started, release, {1: _Entry(version=4)}))
    )
    await started.wait()
    with pytest.raises(RuntimeError, match="clean rollback"):
        await run_cached_global_transaction(
            cache,
            operation=AsyncMock(side_effect=RuntimeError("clean rollback")),
            on_commit=lambda _count, _tx: True,
        )
    await run_cached_global_transaction(
        cache,
        operation=AsyncMock(return_value=0),
        on_commit=lambda count, _tx: count > 0,
    )
    release.set()
    assert await load_task is True
    assert cache.is_loaded() is True
    assert cache.peek(1) == (True, _Entry(version=4))


async def test_key_write_through_does_not_repopulate_after_concurrent_global_invalidation_or_clear(
    scoped_client: list[tuple[bool, int]],
):
    del scoped_client
    cache: AuthoritativeCache[int, _Entry] = AuthoritativeCache(
        default_factory=lambda _key: _Entry(version=0),
    )
    assert (
        await cache.load_all(
            loader=AsyncMock(return_value={1: _Entry(version=1), 2: _Entry(version=2), 3: _Entry(version=3)})
        )
        is True
    )

    # 1. delete_through_cache overlapping a committed global transaction leaves key dirty instead of caching default.
    del_started = asyncio.Event()
    del_release = asyncio.Event()

    async def _slow_delete(_session) -> str:
        del_started.set()
        await del_release.wait()
        return "deleted"

    del_task = asyncio.create_task(delete_through_cache(cache, 1, operation=_slow_delete))
    await del_started.wait()
    assert (
        await run_cached_global_transaction(
            cache,
            operation=AsyncMock(return_value=1),
            on_commit=lambda count, _tx: count > 0,
        )
        == 1
    )
    assert cache.peek(1) == (False, None)
    del_release.set()
    assert await del_task == "deleted"
    assert cache.peek(1) == (False, None)

    # 2. Ambiguous global failure overlapping save_through_cache does not repopulate fallback.
    save_started = asyncio.Event()
    save_release = asyncio.Event()

    async def _slow_save(_session) -> _Entry:
        save_started.set()
        await save_release.wait()
        return _Entry(version=99, items=(99,))

    save_task = asyncio.create_task(save_through_cache(cache, 2, operation=_slow_save))
    await save_started.wait()
    with pytest.raises(ConnectionResetError, match="ack lost"):
        await run_cached_global_transaction(
            cache,
            operation=AsyncMock(side_effect=mark_commit_ambiguous(ConnectionResetError("ack lost"))),
            on_commit=lambda _count, _tx: True,
        )
    assert cache.is_loaded() is False
    save_release.set()
    assert await save_task == _Entry(version=99, items=(99,))
    assert cache.is_loaded() is False
    assert cache.peek(2) == (False, None)

    # 3. update_through_cache overlapping transform_active_entries invalidates key and skips stale partial update.
    assert await cache.load_all(loader=AsyncMock(return_value={3: _Entry(version=3)})) is True
    upd_started = asyncio.Event()
    upd_release = asyncio.Event()
    updater_called = False

    async def _slow_update(_session) -> int:
        upd_started.set()
        await upd_release.wait()
        return 10

    def _record_updater(cur: _Entry, delta: int) -> _Entry:
        nonlocal updater_called
        updater_called = True
        return _Entry(version=cur.version + delta)

    upd_task = asyncio.create_task(update_through_cache(cache, 3, operation=_slow_update, updater=_record_updater))
    await upd_started.wait()
    assert cache.transform_active_entries(updater=lambda e: _Entry(version=e.version + 1)) == 1
    assert cache.peek(3) == (True, _Entry(version=4))
    upd_release.set()
    assert await upd_task == 10
    assert updater_called is False
    assert cache.peek(3) == (False, None)
