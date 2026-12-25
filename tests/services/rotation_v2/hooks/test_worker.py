"""Unit tests for the event-driven `RotationHookWorker`."""

import asyncio
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from services.rotation_hooks import (
    clear_rotation_hook_listeners,
    notify_rotation_server_config_updated,
    notify_rotation_user_updated,
    register_rotation_hook_listeners,
)
from services.rotation_v2.eligibility import ServerMembershipSnapshot
from services.rotation_v2.hooks import worker as worker_mod
from services.rotation_v2.hooks.types import (
    OfflineDepartureReconcileSummary,
    RotationHookReconcileSummary,
)
from services.rotation_v2.hooks.worker import RotationHookWorker


async def _wait_until(predicate: object, *, timeout: float = 1.0) -> None:
    """Polls a sync predicate briefly until background worker processing completes."""
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():  # type: ignore[operator]
        if asyncio.get_running_loop().time() >= deadline:
            raise AssertionError("Timed out waiting for RotationHookWorker condition")
        await asyncio.sleep(0.005)


async def test_worker_lifecycle_idempotency_and_closed_guard():
    worker = RotationHookWorker()
    assert not worker.is_running
    assert not worker.has_pending_work

    worker.start()
    assert worker.is_running
    first_task = worker._worker_task
    # Calling start() while already running is a no-op.
    worker.start()
    assert worker._worker_task is first_task

    await worker.aclose()
    assert not worker.is_running
    assert not worker.has_pending_work

    # Enqueues after close are ignored; restarting raises RuntimeError.
    worker.enqueue_user_update(10)
    worker.enqueue_server_config_update(100)
    worker.enqueue_member_departure(server_id=100, user_id=10)
    assert not worker.has_pending_work

    with pytest.raises(RuntimeError, match="Cannot start a closed RotationHookWorker"):
        worker.start()


async def test_worker_waits_for_ready_and_runs_startup_offline_sweep(monkeypatch: pytest.MonkeyPatch):
    ready = asyncio.Event()
    offline_done = asyncio.Event()
    offline_summaries: list[OfflineDepartureReconcileSummary] = []

    async def _wait_ready() -> None:
        await ready.wait()

    expected = OfflineDepartureReconcileSummary(guilds_checked=1, departed_users_cleaned=2, rotations_updated=1)
    offline_mock = AsyncMock(return_value=expected)
    monkeypatch.setattr(worker_mod, "reconcile_offline_departures", offline_mock)

    def _on_offline(summary: OfflineDepartureReconcileSummary) -> None:
        offline_summaries.append(summary)
        offline_done.set()

    worker = RotationHookWorker(
        wait_until_ready_fn=_wait_ready,
        offline_memberships_provider=lambda: (),
        on_offline_departure_summary=_on_offline,
    )
    worker.start()
    try:
        await asyncio.sleep(0.02)
        offline_mock.assert_not_awaited()
        ready.set()
        await asyncio.wait_for(offline_done.wait(), timeout=1.0)
        assert offline_summaries == [expected]
    finally:
        await worker.aclose()


async def test_worker_priority_order_coalescing_and_scope_upgrade(monkeypatch: pytest.MonkeyPatch):
    order: list[str] = []
    changed_summary = RotationHookReconcileSummary(changed_rotation_ids=(uuid4(),))

    async def _fake_departed(**kwargs: object) -> RotationHookReconcileSummary:
        order.append(f"depart:{kwargs['server_id']}:{kwargs['user_ids']}")
        return changed_summary

    async def _fake_server(**kwargs: object) -> RotationHookReconcileSummary:
        order.append(f"server:{kwargs['server_id']}")
        return changed_summary

    async def _fake_user(**kwargs: object) -> RotationHookReconcileSummary:
        order.append(f"user:{kwargs['user_id']}:{kwargs['server_id']}")
        return changed_summary

    monkeypatch.setattr(worker_mod, "reconcile_departed_guild_members", AsyncMock(side_effect=_fake_departed))
    monkeypatch.setattr(worker_mod, "reconcile_server_config_update", AsyncMock(side_effect=_fake_server))
    monkeypatch.setattr(worker_mod, "reconcile_user_update", AsyncMock(side_effect=_fake_user))

    callbacks_seen: list[RotationHookReconcileSummary] = []

    async def _async_cb(summary: RotationHookReconcileSummary) -> None:
        callbacks_seen.append(summary)

    worker = RotationHookWorker(on_reconcile_summary=_async_cb)
    # Enqueue before start to assert exact priority order and coalescing:
    worker.enqueue_user_update(20, 100)
    worker.enqueue_user_update(20, 200)
    worker.enqueue_user_update(20, None)  # Upgrades scope to global (None).
    worker.enqueue_server_config_update(100)
    worker.enqueue_server_config_update(100)  # Deduplicated.
    worker.enqueue_member_departure(server_id=100, user_id=11)
    worker.enqueue_member_departure(server_id=100, user_id=10)
    worker.enqueue_member_departure(server_id=100, user_id=10)  # Deduplicated.

    worker.start()
    try:
        await _wait_until(lambda: len(order) == 3)
        assert order == [
            "depart:100:(10, 11)",
            "server:100",
            "user:20:None",
        ]
        await _wait_until(lambda: len(callbacks_seen) == 3)
        assert not worker.has_pending_work
    finally:
        await worker.aclose()


async def test_worker_uninitialized_db_retries_and_aclose_interrupts(monkeypatch: pytest.MonkeyPatch):
    initialized = False
    processed = asyncio.Event()
    server_mock = AsyncMock(side_effect=lambda **_kw: (processed.set(), RotationHookReconcileSummary())[1])
    monkeypatch.setattr(worker_mod, "reconcile_server_config_update", server_mock)

    worker = RotationHookWorker(
        is_client_initialized_fn=lambda: initialized,
        uninitialized_retry_seconds=10.0,
    )
    worker.enqueue_server_config_update(100)
    worker.start()
    try:
        await asyncio.sleep(0.03)
        server_mock.assert_not_awaited()
        # Closing must interrupt the 10-second retry sleep promptly.
        await asyncio.wait_for(worker.aclose(), timeout=1.0)
    finally:
        await worker.aclose()


async def test_worker_isolates_item_and_callback_errors_and_handles_reenqueue(monkeypatch: pytest.MonkeyPatch):
    calls: list[int] = []
    first_entered = asyncio.Event()
    allow_first_exit = asyncio.Event()

    async def _fake_server(**kwargs: object) -> RotationHookReconcileSummary:
        sid = kwargs["server_id"]
        assert isinstance(sid, int)
        calls.append(sid)
        if len(calls) == 1:
            first_entered.set()
            await allow_first_exit.wait()
            raise RuntimeError("transient server failure")
        return RotationHookReconcileSummary(changed_rotation_ids=(uuid4(),))

    monkeypatch.setattr(worker_mod, "reconcile_server_config_update", AsyncMock(side_effect=_fake_server))

    def _boom_cb(_summary: RotationHookReconcileSummary) -> None:
        raise RuntimeError("callback error should be isolated")

    worker = RotationHookWorker(on_reconcile_summary=_boom_cb)
    worker.enqueue_server_config_update(100)
    worker.start()
    try:
        await asyncio.wait_for(first_entered.wait(), timeout=1.0)
        # Re-enqueue the same server while its first attempt is in flight.
        worker.enqueue_server_config_update(100)
        allow_first_exit.set()
        await _wait_until(lambda: len(calls) == 2 and not worker.has_pending_work)
        assert calls == [100, 100]
    finally:
        await worker.aclose()


async def test_worker_integrates_with_rotation_hook_listeners(monkeypatch: pytest.MonkeyPatch):
    seen: list[str] = []

    async def _fake_user(**kwargs: object) -> RotationHookReconcileSummary:
        seen.append(f"u:{kwargs['user_id']}:{kwargs['server_id']}")
        return RotationHookReconcileSummary()

    async def _fake_server(**kwargs: object) -> RotationHookReconcileSummary:
        seen.append(f"s:{kwargs['server_id']}")
        return RotationHookReconcileSummary()

    monkeypatch.setattr(worker_mod, "reconcile_user_update", AsyncMock(side_effect=_fake_user))
    monkeypatch.setattr(worker_mod, "reconcile_server_config_update", AsyncMock(side_effect=_fake_server))

    worker = RotationHookWorker()
    worker.start()
    register_rotation_hook_listeners(
        on_user_updated=worker.enqueue_user_update,
        on_server_config_updated=worker.enqueue_server_config_update,
    )
    try:
        notify_rotation_server_config_updated(server_id=100)
        notify_rotation_user_updated(user_id=42, server_id=100)
        await _wait_until(lambda: len(seen) == 2)
        assert seen == ["s:100", "u:42:100"]
    finally:
        clear_rotation_hook_listeners(
            on_user_updated=worker.enqueue_user_update,
            on_server_config_updated=worker.enqueue_server_config_update,
        )
        await worker.aclose()


async def test_worker_recovers_when_db_initializes_and_drains_multi_server_scope(monkeypatch: pytest.MonkeyPatch):
    initialized = False
    processed = asyncio.Event()
    server_mock = AsyncMock(side_effect=lambda **_kw: (processed.set(), RotationHookReconcileSummary())[1])
    monkeypatch.setattr(worker_mod, "reconcile_server_config_update", server_mock)

    user_calls: list[tuple[int, int | None]] = []

    async def _fake_user(**kwargs: object) -> RotationHookReconcileSummary:
        uid = kwargs["user_id"]
        sid = kwargs["server_id"]
        assert isinstance(uid, int)
        assert sid is None or isinstance(sid, int)
        user_calls.append((uid, sid))
        if sid == 100:
            raise RuntimeError("transient failure on server 100")
        return RotationHookReconcileSummary()

    monkeypatch.setattr(worker_mod, "reconcile_user_update", AsyncMock(side_effect=_fake_user))

    worker = RotationHookWorker(
        is_client_initialized_fn=lambda: initialized,
        uninitialized_retry_seconds=0.01,
        retry_initial_seconds=0.01,
        retry_max_seconds=0.05,
        max_retries=2,
    )
    worker.enqueue_server_config_update(100)
    worker.enqueue_user_update(42, 100)
    worker.enqueue_user_update(42, 200)
    worker.start()
    try:
        await asyncio.sleep(0.025)
        server_mock.assert_not_awaited()
        initialized = True
        await asyncio.wait_for(processed.wait(), timeout=1.0)
        await _wait_until(lambda: len(user_calls) == 2)
        assert user_calls == [(42, 100), (42, 200)]

        # (42, 100) stays queued for retry and succeeds on retry #1 (when sid=100 stops failing).
        async def _recovered_user(**kwargs: object) -> RotationHookReconcileSummary:
            uid = kwargs["user_id"]
            sid = kwargs["server_id"]
            assert isinstance(uid, int)
            assert sid is None or isinstance(sid, int)
            user_calls.append((uid, sid))
            return RotationHookReconcileSummary()

        monkeypatch.setattr(worker_mod, "reconcile_user_update", AsyncMock(side_effect=_recovered_user))
        await _wait_until(lambda: len(user_calls) == 3 and not worker.has_pending_work)
        assert user_calls == [(42, 100), (42, 200), (42, 100)]
    finally:
        await worker.aclose()


async def test_worker_aclose_retrieves_done_task_exception(caplog: pytest.LogCaptureFixture):
    async def _boom_ready() -> None:
        raise RuntimeError("ready hook crashed")

    worker = RotationHookWorker(wait_until_ready_fn=_boom_ready)
    worker.start()
    assert worker._worker_task is not None
    await _wait_until(lambda: worker._worker_task is not None and worker._worker_task.done())

    with caplog.at_level("WARNING"):
        await worker.aclose()

    assert "exited with error during shutdown" in caplog.text


async def test_worker_waits_for_db_init_before_startup_offline_sweep(monkeypatch: pytest.MonkeyPatch):
    initialized = False
    offline_done = asyncio.Event()
    offline_mock = AsyncMock(
        side_effect=lambda **_kw: (
            offline_done.set(),
            OfflineDepartureReconcileSummary(guilds_checked=1, departed_users_cleaned=0, rotations_updated=0),
        )[1]
    )
    monkeypatch.setattr(worker_mod, "reconcile_offline_departures", offline_mock)

    worker = RotationHookWorker(
        offline_memberships_provider=lambda: (),
        is_client_initialized_fn=lambda: initialized,
        uninitialized_retry_seconds=0.01,
    )
    worker.start()
    try:
        await asyncio.sleep(0.03)
        offline_mock.assert_not_awaited()
        initialized = True
        await asyncio.wait_for(offline_done.wait(), timeout=1.0)
        offline_mock.assert_awaited_once()
    finally:
        await worker.aclose()


async def test_worker_aclose_interrupts_startup_offline_db_wait(monkeypatch: pytest.MonkeyPatch):
    offline_mock = AsyncMock()
    monkeypatch.setattr(worker_mod, "reconcile_offline_departures", offline_mock)

    worker = RotationHookWorker(
        offline_memberships_provider=lambda: (),
        is_client_initialized_fn=lambda: False,
        uninitialized_retry_seconds=10.0,
    )
    worker.start()
    try:
        await asyncio.sleep(0.03)
        offline_mock.assert_not_awaited()
        await asyncio.wait_for(worker.aclose(), timeout=1.0)
    finally:
        await worker.aclose()


async def test_worker_start_retrieves_previous_failed_task_exception(caplog: pytest.LogCaptureFixture):
    attempts = 0
    second_started = asyncio.Event()

    async def _flaky_ready() -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("first ready boom")
        second_started.set()

    worker = RotationHookWorker(wait_until_ready_fn=_flaky_ready)
    worker.start()
    await _wait_until(lambda: worker._worker_task is not None and worker._worker_task.done())
    first_task = worker._worker_task
    assert first_task is not None

    with caplog.at_level("WARNING"):
        worker.start()

    try:
        await asyncio.wait_for(second_started.wait(), timeout=1.0)
        assert "exited with error before restart" in caplog.text
        assert first_task.exception() is not None
    finally:
        await worker.aclose()


async def test_worker_retry_config_validation():
    with pytest.raises(ValueError, match="retry_max_seconds must be at least retry_initial_seconds"):
        RotationHookWorker(retry_initial_seconds=5.0, retry_max_seconds=1.0)
    with pytest.raises(ValueError, match="max_retries must be a non-negative integer"):
        RotationHookWorker(max_retries=-1)
    with pytest.raises(ValueError, match="max_retries must be a non-negative integer"):
        RotationHookWorker(max_retries=True)


async def test_worker_retries_failed_offline_sweep_servers_with_fresh_snapshots(monkeypatch: pytest.MonkeyPatch):
    provider_calls = 0
    seen_server_batches: list[tuple[int, ...]] = []

    def _provider() -> tuple[ServerMembershipSnapshot, ...]:
        nonlocal provider_calls
        provider_calls += 1
        return (
            ServerMembershipSnapshot(server_id=100, is_complete=True, member_role_ids_by_user={}),
            ServerMembershipSnapshot(server_id=200, is_complete=True, member_role_ids_by_user={}),
        )

    async def _fake_offline(**kwargs: Any) -> OfflineDepartureReconcileSummary:
        snapshots = kwargs["server_memberships"]
        batch = tuple(s.server_id for s in snapshots)
        seen_server_batches.append(batch)
        if len(seen_server_batches) == 1:
            return OfflineDepartureReconcileSummary(
                guilds_checked=2,
                departed_users_cleaned=1,
                rotations_updated=1,
                failed_server_ids=(200,),
            )
        return OfflineDepartureReconcileSummary(guilds_checked=1, departed_users_cleaned=1, rotations_updated=1)

    monkeypatch.setattr(worker_mod, "reconcile_offline_departures", AsyncMock(side_effect=_fake_offline))

    worker = RotationHookWorker(
        offline_memberships_provider=_provider,
        retry_initial_seconds=0.01,
        retry_max_seconds=0.05,
        max_retries=2,
    )
    worker.start()
    try:
        await _wait_until(lambda: len(seen_server_batches) == 2 and not worker.has_pending_work)
        assert seen_server_batches == [(100, 200), (200,)]
        assert provider_calls == 2
    finally:
        await worker.aclose()


async def test_worker_retries_cross_server_user_failures_scoped_and_coalesces_departures(
    monkeypatch: pytest.MonkeyPatch,
):
    user_calls: list[tuple[int, int | None]] = []

    async def _fake_user(**kwargs: Any) -> RotationHookReconcileSummary:
        uid = kwargs["user_id"]
        sid = kwargs["server_id"]
        user_calls.append((uid, sid))
        if sid is None:
            return RotationHookReconcileSummary(failed_server_ids=(100,))
        return RotationHookReconcileSummary()

    departure_calls: list[tuple[int, tuple[int, ...]]] = []

    async def _fake_departed(**kwargs: Any) -> RotationHookReconcileSummary:
        sid = kwargs["server_id"]
        uids = kwargs["user_ids"]
        departure_calls.append((sid, uids))
        if len(departure_calls) == 1:
            raise RuntimeError("transient departure failure")
        return RotationHookReconcileSummary()

    monkeypatch.setattr(worker_mod, "reconcile_user_update", AsyncMock(side_effect=_fake_user))
    monkeypatch.setattr(worker_mod, "reconcile_departed_guild_members", AsyncMock(side_effect=_fake_departed))

    worker = RotationHookWorker(
        retry_initial_seconds=0.05,
        retry_max_seconds=0.1,
        max_retries=2,
    )
    worker.enqueue_member_departure(server_id=100, user_id=10)
    worker.enqueue_user_update(42, None)
    worker.start()
    try:
        # Wait for first departure failure to enter backoff, then verify a fresh live event merges user 10.
        await _wait_until(lambda: len(departure_calls) == 1 and 100 in worker._departure_retries)
        worker.enqueue_member_departure(server_id=100, user_id=20)
        await _wait_until(lambda: len(departure_calls) == 2 and len(user_calls) == 2 and not worker.has_pending_work)
        assert departure_calls == [(100, (10,)), (100, (10, 20))]
        # Cross-server isolated failure on server 100 retries strictly as (42, 100).
        assert user_calls == [(42, None), (42, 100)]
    finally:
        await worker.aclose()


async def test_worker_exhausts_bounded_retries_and_drops_item(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    attempts = 0

    async def _always_fail(**_kwargs: Any) -> RotationHookReconcileSummary:
        nonlocal attempts
        attempts += 1
        raise RuntimeError("permanent failure")

    monkeypatch.setattr(worker_mod, "reconcile_server_config_update", AsyncMock(side_effect=_always_fail))

    worker = RotationHookWorker(
        retry_initial_seconds=0.01,
        retry_max_seconds=0.02,
        max_retries=2,
    )
    worker.enqueue_server_config_update(100)
    worker.start()
    try:
        with caplog.at_level("ERROR"):
            await _wait_until(lambda: attempts == 3 and not worker.has_pending_work)
        assert "Exhausted 2 retries" in caplog.text
        assert not worker.has_pending_work
    finally:
        await worker.aclose()
