"""Unit tests for `RotationChannelCache`."""

import asyncio
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from data import client
from data.common.errors import PG_SERIALIZATION_FAILURE_SQLSTATE
from data.metrics.constants import MetricName, MetricUserType
from data.rotation_v2 import cache as v2_cache_module
from data.rotation_v2.cache import (
    RotationChannelCache,
    clear_rotation_channel_cache,
    get_rotation_channel_cache,
    load_rotation_channel_cache,
)
from data.rotation_v2.constants import RotationStatus
from data.rotation_v2.types import CachedRotationChannelBinding
from data.rotation_v2.uow import SqlAlchemyRotationUnitOfWork
from tests.data.helpers import FakePGError
from tests.data.rotation_v2.repo_helpers import make_mock_session


def _binding(
    *,
    server_id: int = 100,
    channel_id: int = 200,
    rotation_id=None,
    alias: str = "main",
    status: RotationStatus = RotationStatus.STOPPED,
) -> CachedRotationChannelBinding:
    return CachedRotationChannelBinding(
        server_id=server_id,
        channel_id=channel_id,
        rotation_id=rotation_id or uuid4(),
        alias=alias,
        status=status,
    )


def test_channel_cache_fallback_mutations_and_validation():
    cache = RotationChannelCache()
    b1 = _binding(server_id=100, channel_id=200, alias="main")

    # Uncached server misses and refuses partial put_binding/set_status/delete_binding
    assert cache.lookup_binding(server_id=100, channel_id=200) == (False, None)
    assert cache.peek_server_bindings(server_id=100) is None
    assert cache.put_binding(b1) is False
    assert cache.set_status(server_id=100, rotation_id=b1.rotation_id, status=RotationStatus.RUNNING) is False
    assert cache.delete_binding(server_id=100, rotation_id=b1.rotation_id) is False
    with pytest.raises(ValueError, match="Either rotation_id or channel_id"):
        cache.delete_binding(server_id=100)

    # Empty tuple negatively caches the server
    assert cache.put_server_bindings(server_id=100, bindings=()) is True
    assert cache.lookup_binding(server_id=100, channel_id=200) == (True, None)

    # Now put_binding updates the cached server and evicts stale channel on move
    assert cache.put_binding(b1) is True
    assert cache.lookup_binding(server_id=100, channel_id=200) == (True, b1)
    moved = _binding(server_id=100, channel_id=201, rotation_id=b1.rotation_id, alias="main")
    assert cache.put_binding(moved) is True
    assert cache.lookup_binding(server_id=100, channel_id=200) == (True, None)
    assert cache.lookup_binding(server_id=100, channel_id=201) == (True, moved)

    assert cache.set_status(server_id=100, rotation_id=b1.rotation_id, status=RotationStatus.RUNNING) is True
    _, updated = cache.lookup_binding(server_id=100, channel_id=201)
    assert updated is not None and updated.is_running is True

    assert cache.delete_binding(server_id=100, channel_id=201) is True
    assert cache.lookup_binding(server_id=100, channel_id=201) == (True, None)

    # Validation rejects mismatched server_id, duplicate channel_id, duplicate rotation_id
    with pytest.raises(ValueError, match="expected '100'"):
        cache.put_server_bindings(server_id=100, bindings=(_binding(server_id=999),))
    with pytest.raises(ValueError, match="Duplicate channel_id"):
        cache.put_server_bindings(server_id=100, bindings=(_binding(channel_id=200), _binding(channel_id=200)))
    dup_rot_id = uuid4()
    with pytest.raises(ValueError, match="Duplicate rotation_id"):
        cache.put_server_bindings(
            server_id=100,
            bindings=(
                _binding(channel_id=200, rotation_id=dup_rot_id),
                _binding(channel_id=201, rotation_id=dup_rot_id),
            ),
        )


async def test_channel_cache_load_all_scope_and_metrics(monkeypatch: pytest.MonkeyPatch):
    metric_calls: list[tuple[int, str, MetricUserType]] = []
    monkeypatch.setattr(
        v2_cache_module,
        "increment_metric",
        lambda *, server_id, metric_key, user_type: metric_calls.append((server_id, metric_key, user_type)),
    )

    lifecycle_id = 1
    monkeypatch.setattr(client, "is_client_initialized", lambda: True)
    monkeypatch.setattr(client, "get_db_lifecycle_id", lambda: lifecycle_id)

    cache = RotationChannelCache()
    b1 = _binding(server_id=100, channel_id=200, alias="main", status=RotationStatus.RUNNING)
    b2 = _binding(server_id=200, channel_id=300, alias="side", status=RotationStatus.STOPPED)

    # Scope change mid-load discards the snapshot
    async def _stale_loader():
        nonlocal lifecycle_id
        lifecycle_id = 2
        return (b1,)

    assert await cache.load_all(loader=_stale_loader) == 0
    assert cache.is_loaded() is False

    # Normal load_all negatively caches empty servers and emits zero metrics on synchronous lookup
    assert await cache.load_all(loader=AsyncMock(return_value=(b1, b2))) == 2
    assert cache.is_loaded() is True
    assert cache.lookup_binding(server_id=100, channel_id=200) == (True, b1)
    assert cache.lookup_binding(server_id=999, channel_id=111) == (True, None)
    assert metric_calls == []

    # Async reads hit cache and emit HIT metrics without calling loader
    loader_mock = AsyncMock(return_value=(b1,))
    assert await cache.get_or_load_binding(server_id=100, channel_id=200, loader=loader_mock) == b1
    assert loader_mock.await_count == 0
    assert metric_calls == [(100, MetricName.CACHE_ROTATION_CHANNEL_HIT, MetricUserType.SYSTEM)]

    # Invalidated server misses, loads once under single-flight, and records MISS metric
    assert cache.invalidate_server(server_id=100) is True
    assert cache.lookup_binding(server_id=100, channel_id=200) == (False, None)
    load_started = asyncio.Event()
    load_release = asyncio.Event()
    call_count = 0

    async def _slow_loader():
        nonlocal call_count
        call_count += 1
        load_started.set()
        await load_release.wait()
        return (b1,)

    task_a = asyncio.create_task(cache.get_or_load_server_bindings(server_id=100, loader=_slow_loader))
    await load_started.wait()
    task_b = asyncio.create_task(cache.get_or_load_binding(server_id=100, channel_id=200, loader=_slow_loader))
    await asyncio.sleep(0)
    load_release.set()
    res_a, res_b = await asyncio.gather(task_a, task_b)
    assert res_a == {200: b1}
    assert res_b == b1
    assert call_count == 1
    assert cache.clear() is True
    assert cache.is_loaded() is False


async def test_channel_cache_concurrent_mutation_taints_only_touched_server():
    cache = RotationChannelCache()
    b1 = _binding(server_id=100, channel_id=200, alias="main")
    b1_updated = _binding(server_id=100, channel_id=201, rotation_id=b1.rotation_id, alias="main")
    b2 = _binding(server_id=200, channel_id=300, alias="side")

    load_started = asyncio.Event()
    load_release = asyncio.Event()

    async def _slow_load_all():
        load_started.set()
        await load_release.wait()
        return (b1, b2)

    load_task = asyncio.create_task(cache.load_all(loader=_slow_load_all))
    await load_started.wait()

    # Mutate server 100 while load_all is in flight; server 200 stays untouched.
    assert cache.put_server_bindings(server_id=100, bindings=(b1_updated,)) is True
    load_release.set()

    assert await load_task == 2
    assert cache.lookup_binding(server_id=100, channel_id=200) == (False, None)
    assert cache.lookup_binding(server_id=200, channel_id=300) == (True, b2)


@pytest.mark.parametrize("mode", ["authoritative_dirty", "fallback"])
@pytest.mark.parametrize("mutation", ["put_binding", "set_status", "delete_binding"])
async def test_channel_cache_concurrent_mutation_discards_inflight_get_or_load(
    mode: str,
    mutation: str,
):
    cache = RotationChannelCache()
    b1 = _binding(server_id=100, channel_id=200, alias="main", status=RotationStatus.STOPPED)
    b_new = _binding(server_id=100, channel_id=201, alias="new", status=RotationStatus.STOPPED)

    if mode == "authoritative_dirty":
        assert await cache.load_all(loader=AsyncMock(return_value=(b1,))) == 1
        assert cache.invalidate_server(server_id=100) is True

    started = asyncio.Event()
    release = asyncio.Event()

    async def _stale_loader():
        started.set()
        await release.wait()
        return (b1,)

    load_task = asyncio.create_task(cache.get_or_load_server_bindings(server_id=100, loader=_stale_loader))
    await started.wait()

    if mutation == "put_binding":
        assert cache.put_binding(b_new) is False
    elif mutation == "set_status":
        assert cache.set_status(server_id=100, rotation_id=b1.rotation_id, status=RotationStatus.RUNNING) is False
    else:
        assert cache.delete_binding(server_id=100, rotation_id=b1.rotation_id) is False

    release.set()
    await load_task

    # In-flight stale snapshot must not be committed after a concurrent mutation ran.
    assert cache.lookup_binding(server_id=100, channel_id=200) == (False, None)
    assert cache.lookup_binding(server_id=100, channel_id=201) == (False, None)


@pytest.mark.parametrize("mode", ["authoritative", "fallback"])
async def test_channel_cache_set_status_missing_rotation_invalidates_drifted_server(mode: str):
    cache = RotationChannelCache()
    existing = _binding(server_id=100, channel_id=200, alias="main", status=RotationStatus.STOPPED)
    missing_rot_id = uuid4()

    if mode == "authoritative":
        assert await cache.load_all(loader=AsyncMock(return_value=(existing,))) == 1
    else:
        assert cache.put_server_bindings(server_id=100, bindings=(existing,)) is True

    assert cache.lookup_binding(server_id=100, channel_id=200) == (True, existing)
    assert cache.set_status(server_id=100, rotation_id=missing_rot_id, status=RotationStatus.RUNNING) is False
    # Clean server entry must be invalidated so the next read reloads from DB.
    assert cache.lookup_binding(server_id=100, channel_id=200) == (False, None)


def test_channel_cache_peek_binding_and_two_selector_delete_drift():
    cache = RotationChannelCache()
    b1 = _binding(server_id=100, channel_id=200, alias="main")
    other_rot_id = uuid4()

    assert cache.peek_binding(server_id=100, channel_id=200) is None
    assert cache.put_server_bindings(server_id=100, bindings=(b1,)) is True
    assert cache.peek_binding(server_id=100, channel_id=200) == b1
    assert cache.peek_binding(server_id=100, channel_id=999) is None

    # Matching both selectors deletes the single entry cleanly.
    assert cache.delete_binding(server_id=100, rotation_id=b1.rotation_id, channel_id=200) is True
    assert cache.peek_binding(server_id=100, channel_id=200) is None

    # Drift: channel 200 holds b1, but caller deletes (other_rot_id, channel_id=200).
    # Must invalidate the server map rather than silently deleting b1.
    assert cache.put_binding(b1) is True
    assert cache.delete_binding(server_id=100, rotation_id=other_rot_id, channel_id=200) is False
    assert cache.lookup_binding(server_id=100, channel_id=200) == (False, None)

    # Reverse drift: channel 999 is absent, but b1.rotation_id is cached under channel 200.
    # Must invalidate the server map instead of deleting channel 200 while staying clean.
    assert cache.put_server_bindings(server_id=100, bindings=(b1,)) is True
    assert cache.delete_binding(server_id=100, rotation_id=b1.rotation_id, channel_id=999) is False
    assert cache.lookup_binding(server_id=100, channel_id=200) == (False, None)


async def test_channel_cache_default_uow_loaders():
    b1 = _binding(server_id=100, channel_id=200, alias="main", status=RotationStatus.RUNNING)
    b2 = _binding(server_id=200, channel_id=300, alias="side", status=RotationStatus.STOPPED)
    calls: list[int | None] = []

    class _FakeRotationsRepo:
        async def list_channel_bindings(self, *, server_id: int | None = None):
            calls.append(server_id)
            if server_id is None:
                return (b1, b2)
            return tuple(b for b in (b1, b2) if b.server_id == server_id)

    class _FakeUoW:
        def __init__(self) -> None:
            self.is_committed = False
            self.rotations = _FakeRotationsRepo()

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            del exc_type, exc, tb

        async def commit(self) -> None:
            self.is_committed = True

        async def rollback(self) -> None:
            pass

    cache = RotationChannelCache(uow_factory=_FakeUoW)  # type: ignore[arg-type]
    assert await cache.load_all() == 2
    assert calls == [None]
    assert cache.peek_binding(server_id=100, channel_id=200) == b1
    assert cache.peek_binding(server_id=200, channel_id=300) == b2

    assert cache.invalidate_server(server_id=100) is True
    assert await cache.get_or_load_server_bindings(server_id=100) == {200: b1}
    assert calls == [None, 100]

    assert cache.invalidate_server(server_id=200) is True
    assert await cache.get_or_load_binding(server_id=200, channel_id=300) == b2
    assert calls == [None, 100, 200]


async def test_channel_cache_run_mutation_serialization_errors_and_retry_log(
    caplog: pytest.LogCaptureFixture,
):
    def _uow_factory():
        return SqlAlchemyRotationUnitOfWork(session_factory=make_mock_session)

    cache = RotationChannelCache(uow_factory=_uow_factory)
    b1 = _binding(server_id=100, channel_id=200, alias="main", status=RotationStatus.STOPPED)
    b2 = _binding(
        server_id=100, channel_id=200, rotation_id=b1.rotation_id, alias="main", status=RotationStatus.RUNNING
    )

    assert await cache.load_all(loader=AsyncMock(return_value=(b1,))) == 1

    # Serialization: second mutation waits until first commits and updates cache.
    first_entered = asyncio.Event()
    first_release = asyncio.Event()
    order: list[str] = []

    async def _op_one(uow):
        order.append("op1_start")
        first_entered.set()
        await first_release.wait()
        await uow.commit()
        order.append("op1_commit")
        return b2

    async def _op_two(uow):
        order.append("op2_start")
        await uow.commit()
        return b1

    task1 = asyncio.create_task(
        cache.run_mutation(
            server_id=100,
            operation=_op_one,
            on_commit=lambda res, lifecycle_state: cache.put_binding(res, lifecycle_state=lifecycle_state),
        )
    )
    await first_entered.wait()
    task2 = asyncio.create_task(
        cache.run_mutation(
            server_id=100,
            operation=_op_two,
            on_commit=lambda res, lifecycle_state: cache.put_binding(res, lifecycle_state=lifecycle_state),
        )
    )
    await asyncio.sleep(0)
    assert order == ["op1_start"]
    first_release.set()
    await asyncio.gather(task1, task2)
    assert order == ["op1_start", "op1_commit", "op2_start"]
    assert cache.peek_binding(server_id=100, channel_id=200) == b1

    # Clean rollback preserves cached binding and skips on_ambiguous_error.
    ambiguous_calls: list[tuple[bool, int]] = []
    with pytest.raises(RuntimeError, match="clean boom"):
        await cache.run_mutation(
            server_id=100,
            operation=AsyncMock(side_effect=RuntimeError("clean boom")),
            on_commit=lambda _res, _lifecycle_state: None,
            on_ambiguous_error=lambda lifecycle_state: ambiguous_calls.append(lifecycle_state),
        )
    assert ambiguous_calls == []
    assert cache.peek_binding(server_id=100, channel_id=200) == b1

    # Post-commit failure marks error ambiguous and invalidates the server cache.
    async def _post_commit_boom(uow):
        await uow.commit()
        raise RuntimeError("post commit boom")

    with pytest.raises(RuntimeError, match="post commit boom"):
        await cache.run_mutation(
            server_id=100,
            operation=_post_commit_boom,
            on_commit=lambda _res, _lifecycle_state: None,
            on_ambiguous_error=lambda lifecycle_state: ambiguous_calls.append(lifecycle_state),
        )
    assert len(ambiguous_calls) == 1
    assert cache.lookup_binding(server_id=100, channel_id=200) == (False, None)

    # CancelledError also invalidates and invokes on_ambiguous_error.
    assert cache.put_server_bindings(server_id=100, bindings=(b1,)) is True
    with pytest.raises(asyncio.CancelledError):
        await cache.run_mutation(
            server_id=100,
            operation=AsyncMock(side_effect=asyncio.CancelledError()),
            on_commit=lambda _res, _lifecycle_state: None,
            on_ambiguous_error=lambda lifecycle_state: ambiguous_calls.append(lifecycle_state),
        )
    assert len(ambiguous_calls) == 2
    assert cache.lookup_binding(server_id=100, channel_id=200) == (False, None)

    # Retry log preserves the caller's operation name rather than logging an internal wrapper.
    attempts = 0

    async def _named_flaky_op(uow):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise FakePGError(sqlstate=PG_SERIALIZATION_FAILURE_SQLSTATE)
        await uow.commit()
        return "done"

    with caplog.at_level("WARNING", logger="grouchibot.data.retry"):
        result = await cache.run_mutation(
            server_id=100,
            operation=_named_flaky_op,
            on_commit=lambda _res, _lifecycle_state: None,
        )
    assert result == "done"
    assert attempts == 2
    assert any(
        "test_channel_cache_run_mutation_serialization_errors_and_retry_log" in record.getMessage()
        for record in caplog.records
    )
    assert not any("RotationChannelCache.run_mutation" in record.getMessage() for record in caplog.records)


def test_default_rotation_channel_cache_singleton():
    default_cache = get_rotation_channel_cache()
    assert default_cache is get_rotation_channel_cache()
    b1 = _binding(server_id=100, channel_id=200, alias="main")
    assert default_cache.put_server_bindings(server_id=100, bindings=(b1,)) is True
    assert default_cache.peek_binding(server_id=100, channel_id=200) == b1
    assert clear_rotation_channel_cache() is True
    assert default_cache.lookup_binding(server_id=100, channel_id=200) == (False, None)


async def test_load_rotation_channel_cache_populates_default_cache(monkeypatch: pytest.MonkeyPatch):
    default_cache = get_rotation_channel_cache()
    b1 = _binding(server_id=100, channel_id=200, alias="main", status=RotationStatus.RUNNING)
    b2 = _binding(server_id=200, channel_id=300, alias="side", status=RotationStatus.STOPPED)

    class _FakeRotationsRepo:
        async def list_channel_bindings(self, *, server_id: int | None = None):
            assert server_id is None
            return (b1, b2)

    class _FakeUoW:
        def __init__(self) -> None:
            self.is_committed = False
            self.rotations = _FakeRotationsRepo()

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            del exc_type, exc, tb

        async def commit(self) -> None:
            self.is_committed = True

        async def rollback(self) -> None:
            pass

    monkeypatch.setattr(default_cache, "_uow_factory", _FakeUoW)

    loaded_count = await load_rotation_channel_cache()
    assert loaded_count == 2
    assert default_cache.is_loaded() is True
    assert default_cache.peek_binding(server_id=100, channel_id=200) == b1
    assert default_cache.peek_binding(server_id=200, channel_id=300) == b2


async def test_channel_cache_run_mutation_uncommitted_and_ambiguous_retry_and_on_commit_error():
    def _uow_factory():
        return SqlAlchemyRotationUnitOfWork(session_factory=make_mock_session)

    cache = RotationChannelCache(uow_factory=_uow_factory)
    b1 = _binding(server_id=100, channel_id=200, alias="main", status=RotationStatus.STOPPED)
    assert cache.put_server_bindings(server_id=100, bindings=(b1,)) is True

    # Uncommitted return skips on_commit and leaves cached state intact.
    on_commit_calls = 0

    def _on_commit(_res, _lifecycle_state) -> None:
        nonlocal on_commit_calls
        on_commit_calls += 1

    async def _uncommitted_op(_uow):
        return "noop"

    assert (
        await cache.run_mutation(
            server_id=100,
            operation=_uncommitted_op,
            on_commit=_on_commit,
        )
        == "noop"
    )
    assert on_commit_calls == 0
    assert cache.peek_binding(server_id=100, channel_id=200) == b1

    # Ambiguous commit on attempt 1 followed by uncommitted clean return on attempt 2
    # skips on_commit, invalidates the server cache, and calls on_ambiguous_error.
    retry_attempts = 0
    ambiguous_calls: list[tuple[bool, int]] = []

    def _ambiguous_first_factory():
        nonlocal retry_attempts
        retry_attempts += 1
        s = make_mock_session()
        if retry_attempts == 1:
            s.commit.side_effect = ConnectionResetError("ack lost")
        return SqlAlchemyRotationUnitOfWork(session_factory=lambda: s)

    async def _commit_then_noop(uow):
        if retry_attempts == 1:
            await uow.commit()
        return "already_done"

    assert (
        await cache.run_mutation(
            server_id=100,
            operation=_commit_then_noop,
            on_commit=_on_commit,
            on_ambiguous_error=lambda lifecycle_state: ambiguous_calls.append(lifecycle_state),
            idempotent=True,
            uow_factory=_ambiguous_first_factory,
        )
        == "already_done"
    )
    assert retry_attempts == 2
    assert on_commit_calls == 0
    assert len(ambiguous_calls) == 1
    assert cache.lookup_binding(server_id=100, channel_id=200) == (False, None)

    # Failing on_ambiguous_error after ambiguous retry return does not hide the return value.
    assert cache.put_server_bindings(server_id=100, bindings=(b1,)) is True
    retry_attempts = 0
    assert (
        await cache.run_mutation(
            server_id=100,
            operation=_commit_then_noop,
            on_commit=_on_commit,
            on_ambiguous_error=lambda _lifecycle_state: (_ for _ in ()).throw(RuntimeError("cb boom")),
            idempotent=True,
            uow_factory=_ambiguous_first_factory,
        )
        == "already_done"
    )
    assert cache.lookup_binding(server_id=100, channel_id=200) == (False, None)

    # Failing on_commit invalidates cache and calls on_ambiguous_error.
    assert cache.put_server_bindings(server_id=100, bindings=(b1,)) is True
    on_commit_fail_ambiguous: list[tuple[bool, int]] = []

    async def _commit_op(uow):
        await uow.commit()
        return "committed"

    with pytest.raises(ValueError, match="on_commit boom"):
        await cache.run_mutation(
            server_id=100,
            operation=_commit_op,
            on_commit=lambda _res, _lifecycle_state: (_ for _ in ()).throw(ValueError("on_commit boom")),
            on_ambiguous_error=lambda lifecycle_state: on_commit_fail_ambiguous.append(lifecycle_state),
        )
    assert len(on_commit_fail_ambiguous) == 1
    assert cache.lookup_binding(server_id=100, channel_id=200) == (False, None)
