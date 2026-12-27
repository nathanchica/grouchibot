"""Unit tests for the event-driven `RotationWakeScheduler`."""

import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from data.rotation_v2.constants import RotationWakeKind
from data.rotation_v2.types import NextWakeDescriptor
from services.rotation_v2.effects import (
    EffectDispatchFailure,
    EffectDispatchResult,
    SchedulerWakeEffect,
    StickyBoardEffect,
)
from services.rotation_v2.playtime import PlaytimeBoundaryResult
from services.rotation_v2.scheduler import runner as runner_mod
from services.rotation_v2.scheduler.runner import RotationWakeScheduler
from services.rotation_v2.scheduler.types import (
    RotationStartupRecoveryResult,
    RotationWakeDispatchResult,
)
from tests.services.rotation_v2.shift_fakes import make_rotation, utc_at


async def _wait_until(predicate: object, *, timeout: float = 1.0) -> None:
    """Polls a sync predicate briefly until the background scheduler reaches the expected state."""
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():  # type: ignore[operator]
        if asyncio.get_running_loop().time() >= deadline:
            raise AssertionError("Timed out waiting for RotationWakeScheduler condition")
        await asyncio.sleep(0.005)


def test_scheduler_validates_constructor_bounds():
    with pytest.raises(ValueError, match="uninitialized_retry_seconds"):
        RotationWakeScheduler(uninitialized_retry_seconds=0)
    with pytest.raises(ValueError, match="initial_error_backoff_seconds"):
        RotationWakeScheduler(initial_error_backoff_seconds=-1)
    with pytest.raises(ValueError, match="max_error_backoff_seconds"):
        RotationWakeScheduler(initial_error_backoff_seconds=10, max_error_backoff_seconds=5)
    with pytest.raises(ValueError, match="max_sleep_slice_seconds"):
        RotationWakeScheduler(max_sleep_slice_seconds=0)
    with pytest.raises(ValueError, match="max_no_change_streak"):
        RotationWakeScheduler(max_no_change_streak=0)
    with pytest.raises(ValueError, match="max_startup_recovery_retries"):
        RotationWakeScheduler(max_startup_recovery_retries=-1)
    with pytest.raises(ValueError, match="max_startup_recovery_retries"):
        RotationWakeScheduler(max_startup_recovery_retries=True)


async def test_scheduler_lifecycle_idempotency_and_closed_guards():
    scheduler = RotationWakeScheduler(run_startup_recovery=False)
    assert not scheduler.is_running
    assert scheduler.next_wake is None

    scheduler.start()
    assert scheduler.is_running
    first_task = scheduler._worker_task
    scheduler.start()
    assert scheduler._worker_task is first_task

    await scheduler.aclose()
    assert not scheduler.is_running

    scheduler.notify_wake(SchedulerWakeEffect(RotationWakeKind.FILL_EXPIRE, utc_at(7, 0), uuid4()))
    scheduler.invalidate_wake()
    assert scheduler.next_wake is None

    with pytest.raises(RuntimeError, match="Cannot start a closed RotationWakeScheduler"):
        scheduler.start()


async def test_scheduler_waits_for_ready_db_and_retries_startup_recovery(monkeypatch: pytest.MonkeyPatch):
    ready = asyncio.Event()
    db_ready = False
    recovery_done = asyncio.Event()
    seen_recoveries: list[RotationStartupRecoveryResult] = []
    attempts = 0
    expected = RotationStartupRecoveryResult(recovered_at_utc=utc_at(6, 0), running_rotations_checked=2)

    async def _wait_ready() -> None:
        await ready.wait()

    async def _fake_recovery(**_kwargs: object) -> RotationStartupRecoveryResult:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("transient startup failure")
        return expected

    def _on_recovery(result: RotationStartupRecoveryResult) -> None:
        seen_recoveries.append(result)
        recovery_done.set()

    monkeypatch.setattr(runner_mod, "recover_running_rotations_on_startup", AsyncMock(side_effect=_fake_recovery))
    monkeypatch.setattr(runner_mod, "load_next_rotation_wake", AsyncMock(return_value=None))

    scheduler = RotationWakeScheduler(
        wait_until_ready_fn=_wait_ready,
        is_client_initialized_fn=lambda: db_ready,
        on_startup_recovery=_on_recovery,
        uninitialized_retry_seconds=0.01,
        initial_error_backoff_seconds=0.01,
        max_error_backoff_seconds=0.02,
    )
    scheduler.start()
    try:
        await asyncio.sleep(0.02)
        assert attempts == 0
        ready.set()
        await asyncio.sleep(0.025)
        assert attempts == 0
        db_ready = True
        await asyncio.wait_for(recovery_done.wait(), timeout=1.0)
        assert attempts == 2
        assert seen_recoveries == [expected]
    finally:
        await scheduler.aclose()


async def test_scheduler_zero_idle_polling_and_notify_wake_behavior(monkeypatch: pytest.MonkeyPatch):
    loads = 0
    synced_once = asyncio.Event()
    clock = utc_at(6, 0)

    async def _fake_load(**_kwargs: object) -> NextWakeDescriptor | None:
        nonlocal loads
        loads += 1
        synced_once.set()
        return None

    monkeypatch.setattr(runner_mod, "load_next_rotation_wake", AsyncMock(side_effect=_fake_load))
    scheduler = RotationWakeScheduler(
        run_startup_recovery=False,
        now_fn=lambda: clock,
        max_sleep_slice_seconds=0.02,
    )
    scheduler.start()
    try:
        await asyncio.wait_for(synced_once.wait(), timeout=1.0)
        await asyncio.sleep(0.04)
        # Idle scheduler must stay at exactly 1 initial DB read even across sleep slices.
        assert loads == 1

        # Earlier future wake updates next_wake without firing an extra DB read immediately.
        rot_id = uuid4()
        earlier = utc_at(6, 30)
        scheduler.notify_wake(SchedulerWakeEffect(RotationWakeKind.CHECKIN_DUE, earlier, rot_id))
        await asyncio.sleep(0.02)
        assert loads == 1
        assert scheduler.next_wake is not None
        assert scheduler.next_wake.wake_at_utc == earlier

        # Later wake is ignored.
        scheduler.notify_wake(SchedulerWakeEffect(RotationWakeKind.HORIZON_REPLENISH, utc_at(9, 0), rot_id))
        await asyncio.sleep(0.02)
        assert loads == 1
        assert scheduler.next_wake.wake_at_utc == earlier

        # When the synthetic wake becomes due, scheduler syncs DB first without needing invalidate_wake().
        clock = utc_at(6, 30)
        await _wait_until(lambda: loads == 2)
    finally:
        await scheduler.aclose()


async def test_scheduler_merges_concurrent_notify_during_db_read(monkeypatch: pytest.MonkeyPatch):
    entered_load = asyncio.Event()
    release_load = asyncio.Event()
    load_count = 0
    rot_id = uuid4()
    stale_wake = NextWakeDescriptor(RotationWakeKind.HORIZON_REPLENISH, utc_at(10, 0), rot_id)
    earlier_nudged_at = utc_at(7, 0)

    async def _fake_load(**_kwargs: object) -> NextWakeDescriptor | None:
        nonlocal load_count
        load_count += 1
        if load_count == 1:
            entered_load.set()
            await release_load.wait()
            return stale_wake
        return None

    monkeypatch.setattr(runner_mod, "load_next_rotation_wake", AsyncMock(side_effect=_fake_load))
    scheduler = RotationWakeScheduler(run_startup_recovery=False, now_fn=lambda: utc_at(6, 0))
    scheduler.start()
    try:
        await asyncio.wait_for(entered_load.wait(), timeout=1.0)
        # Concurrent nudge arrives while the initial DB query is in flight.
        scheduler.notify_wake(SchedulerWakeEffect(RotationWakeKind.CHECKIN_DUE, earlier_nudged_at, rot_id))
        release_load.set()
        await _wait_until(
            lambda: scheduler.next_wake is not None and scheduler.next_wake.wake_at_utc == earlier_nudged_at
        )
        assert load_count == 1
    finally:
        await scheduler.aclose()


async def test_scheduler_suppresses_self_wake_but_preserves_external_wake(monkeypatch: pytest.MonkeyPatch):
    rot = make_rotation()
    due_wake = NextWakeDescriptor(RotationWakeKind.FILL_EXPIRE, utc_at(6, 0), rot.id, uuid4())
    post_db_wake = NextWakeDescriptor(RotationWakeKind.HORIZON_REPLENISH, utc_at(12, 0), rot.id)
    dispatched_done = asyncio.Event()
    load_calls = 0

    async def _fake_load(**_kwargs: object) -> NextWakeDescriptor | None:
        nonlocal load_calls
        load_calls += 1
        return due_wake if load_calls == 1 else post_db_wake

    async def _fake_dispatch(**kwargs: object) -> RotationWakeDispatchResult:
        # 1. Self-notification from inside the scheduler's own task must be suppressed.
        scheduler.notify_wake(SchedulerWakeEffect(RotationWakeKind.FILL_PING_DUE, utc_at(6, 5), rot.id))
        dispatched_done.set()
        return RotationWakeDispatchResult(wake=kwargs["wake"], dispatched_at_utc=utc_at(6, 0))  # type: ignore[arg-type]

    monkeypatch.setattr(runner_mod, "load_next_rotation_wake", AsyncMock(side_effect=_fake_load))
    monkeypatch.setattr(runner_mod, "dispatch_due_wake", AsyncMock(side_effect=_fake_dispatch))

    scheduler = RotationWakeScheduler(
        run_startup_recovery=False,
        now_fn=lambda: utc_at(6, 0),
        initial_error_backoff_seconds=0.05,
        max_error_backoff_seconds=0.1,
    )
    scheduler.start()
    try:
        await asyncio.wait_for(dispatched_done.wait(), timeout=1.0)
        await _wait_until(lambda: scheduler.next_wake == post_db_wake)
        # Suppressed self-wake did not overwrite post_db_wake.
        assert scheduler.next_wake == post_db_wake

        # 2. Now verify an external task's concurrent notify during dispatch IS preserved.
        entered_dispatch = asyncio.Event()
        release_dispatch = asyncio.Event()
        external_wake_at = utc_at(6, 2)
        load_calls = 0

        async def _fake_dispatch_blocking(**kwargs: object) -> RotationWakeDispatchResult:
            entered_dispatch.set()
            await release_dispatch.wait()
            return RotationWakeDispatchResult(wake=kwargs["wake"], dispatched_at_utc=utc_at(6, 0))  # type: ignore[arg-type]

        monkeypatch.setattr(runner_mod, "dispatch_due_wake", AsyncMock(side_effect=_fake_dispatch_blocking))
        scheduler.invalidate_wake()
        await asyncio.wait_for(entered_dispatch.wait(), timeout=1.0)
        # Called from test task (different ContextVar context from scheduler task).
        scheduler.notify_wake(SchedulerWakeEffect(RotationWakeKind.CHECKIN_DUE, external_wake_at, rot.id))
        release_dispatch.set()
        await _wait_until(
            lambda: scheduler.next_wake is not None and scheduler.next_wake.wake_at_utc == external_wake_at
        )
    finally:
        await scheduler.aclose()


async def test_scheduler_burst_dispatch_and_stuck_wake_backoff(monkeypatch: pytest.MonkeyPatch):
    rot = make_rotation()
    w1 = NextWakeDescriptor(RotationWakeKind.PLAYTIME_BOUNDARY, utc_at(6, 0), rot.id, uuid4())
    w2 = NextWakeDescriptor(RotationWakeKind.FILL_EXPIRE, utc_at(6, 0), rot.id, uuid4())
    dispatched: list[RotationWakeKind] = []
    burst_done = asyncio.Event()

    load_seq = [w1, w2, None]

    async def _fake_load(**_kwargs: object) -> NextWakeDescriptor | None:
        return load_seq.pop(0) if load_seq else None

    async def _fake_dispatch(**kwargs: object) -> RotationWakeDispatchResult:
        wake: NextWakeDescriptor = kwargs["wake"]  # type: ignore[assignment]
        dispatched.append(wake.wake_kind)
        if len(dispatched) == 2:
            burst_done.set()
        return RotationWakeDispatchResult(wake=wake, dispatched_at_utc=utc_at(6, 0))

    monkeypatch.setattr(runner_mod, "load_next_rotation_wake", AsyncMock(side_effect=_fake_load))
    monkeypatch.setattr(runner_mod, "dispatch_due_wake", AsyncMock(side_effect=_fake_dispatch))

    scheduler = RotationWakeScheduler(
        run_startup_recovery=False,
        now_fn=lambda: utc_at(6, 0),
        initial_error_backoff_seconds=5.0,
        max_error_backoff_seconds=10.0,
    )
    scheduler.start()
    try:
        # Both due wakes dispatch immediately without hitting the 5s error backoff.
        await asyncio.wait_for(burst_done.wait(), timeout=0.5)
        assert dispatched == [RotationWakeKind.PLAYTIME_BOUNDARY, RotationWakeKind.FILL_EXPIRE]
    finally:
        await scheduler.aclose()

    # Now verify same-wake stall backs off instead of spinning in a tight loop.
    stuck_calls = 0

    async def _stuck_load(**_kwargs: object) -> NextWakeDescriptor:
        return w1

    async def _stuck_dispatch(**kwargs: object) -> RotationWakeDispatchResult:
        nonlocal stuck_calls
        stuck_calls += 1
        return RotationWakeDispatchResult(wake=kwargs["wake"], dispatched_at_utc=utc_at(6, 0))  # type: ignore[arg-type]

    monkeypatch.setattr(runner_mod, "load_next_rotation_wake", AsyncMock(side_effect=_stuck_load))
    monkeypatch.setattr(runner_mod, "dispatch_due_wake", AsyncMock(side_effect=_stuck_dispatch))

    stuck_scheduler = RotationWakeScheduler(
        run_startup_recovery=False,
        now_fn=lambda: utc_at(6, 0),
        initial_error_backoff_seconds=0.2,
        max_error_backoff_seconds=0.4,
    )
    stuck_scheduler.start()
    try:
        await asyncio.sleep(0.08)
        assert stuck_calls == 1
    finally:
        await stuck_scheduler.aclose()


async def test_scheduler_no_change_streak_and_callback_isolation(monkeypatch: pytest.MonkeyPatch):
    rot = make_rotation()
    wakes = [
        NextWakeDescriptor(RotationWakeKind.FILL_EXPIRE, utc_at(6, 0) + timedelta(seconds=idx), rot.id, uuid4())
        for idx in range(5)
    ]
    idx_counter = 0
    dispatch_count = 0

    async def _fake_load(**_kwargs: object) -> NextWakeDescriptor:
        return wakes[min(idx_counter, len(wakes) - 1)]

    async def _fake_dispatch(**kwargs: object) -> RotationWakeDispatchResult:
        nonlocal idx_counter, dispatch_count
        dispatch_count += 1
        idx_counter += 1
        return RotationWakeDispatchResult(
            wake=kwargs["wake"],  # type: ignore[arg-type]
            dispatched_at_utc=utc_at(6, 10),
            expired_fill_message_ids=(123,),
        )

    monkeypatch.setattr(runner_mod, "load_next_rotation_wake", AsyncMock(side_effect=_fake_load))
    monkeypatch.setattr(runner_mod, "dispatch_due_wake", AsyncMock(side_effect=_fake_dispatch))

    callback_mock = AsyncMock(side_effect=RuntimeError("callback failure"))
    scheduler = RotationWakeScheduler(
        run_startup_recovery=False,
        now_fn=lambda: utc_at(6, 10),
        on_wake_dispatched=callback_mock,
        max_no_change_streak=2,
        initial_error_backoff_seconds=0.3,
        max_error_backoff_seconds=0.5,
    )
    scheduler.start()
    try:
        await asyncio.sleep(0.08)
        # Backs off right after hitting max_no_change_streak=2 despite callback raising.
        assert dispatch_count == 2
        assert callback_mock.await_count == 2
    finally:
        await scheduler.aclose()


async def test_scheduler_concurrent_invalidate_during_dispatch_skips_stuck_backoff(monkeypatch: pytest.MonkeyPatch):
    rot = make_rotation()
    wake = NextWakeDescriptor(RotationWakeKind.FILL_EXPIRE, utc_at(6, 0), rot.id, uuid4())
    load_calls = 0
    resynced_done = asyncio.Event()

    async def _fake_load(**_kwargs: object) -> NextWakeDescriptor | None:
        nonlocal load_calls
        load_calls += 1
        # Both initial load and post-dispatch inline load return the same wake; only the
        # subsequent resync after concurrent invalidation sees None.
        if load_calls <= 2:
            return wake
        resynced_done.set()
        return None

    async def _fake_dispatch(**kwargs: object) -> RotationWakeDispatchResult:
        scheduler.invalidate_wake()
        return RotationWakeDispatchResult(wake=kwargs["wake"], dispatched_at_utc=utc_at(6, 0))  # type: ignore[arg-type]

    monkeypatch.setattr(runner_mod, "load_next_rotation_wake", AsyncMock(side_effect=_fake_load))
    monkeypatch.setattr(runner_mod, "dispatch_due_wake", AsyncMock(side_effect=_fake_dispatch))

    scheduler = RotationWakeScheduler(
        run_startup_recovery=False,
        now_fn=lambda: utc_at(6, 0),
        initial_error_backoff_seconds=5.0,
        max_error_backoff_seconds=10.0,
    )
    scheduler.start()
    try:
        # Must resync immediately (< 0.5s) instead of entering the 5s stuck-wake backoff.
        await asyncio.wait_for(resynced_done.wait(), timeout=0.5)
        assert load_calls == 3
    finally:
        await scheduler.aclose()


async def test_scheduler_restart_after_task_error_resets_loop_state(monkeypatch: pytest.MonkeyPatch):
    future_wake = NextWakeDescriptor(RotationWakeKind.HORIZON_REPLENISH, utc_at(12, 0), uuid4())
    fresh_wake = NextWakeDescriptor(RotationWakeKind.CHECKIN_DUE, utc_at(6, 30), uuid4())
    synced_fresh = asyncio.Event()

    monkeypatch.setattr(runner_mod, "load_next_rotation_wake", AsyncMock(return_value=fresh_wake))

    scheduler = RotationWakeScheduler(run_startup_recovery=False, now_fn=lambda: utc_at(6, 0))

    async def _failing_loop() -> None:
        scheduler._next_wake = future_wake
        scheduler._next_wake_from_db = True
        scheduler._needs_db_sync = False
        scheduler._consecutive_errors = 4
        scheduler._consecutive_no_change_due = 2
        raise RuntimeError("boom")

    monkeypatch.setattr(scheduler, "_worker_loop", _failing_loop)
    scheduler.start()
    assert scheduler._worker_task is not None
    with pytest.raises(RuntimeError, match="boom"):
        await scheduler._worker_task

    monkeypatch.undo()
    monkeypatch.setattr(
        runner_mod,
        "load_next_rotation_wake",
        AsyncMock(side_effect=lambda **_kw: (synced_fresh.set(), fresh_wake)[1]),
    )
    scheduler.start()
    try:
        await asyncio.wait_for(synced_fresh.wait(), timeout=0.5)
        await _wait_until(lambda: scheduler.next_wake == fresh_wake)
        assert scheduler._consecutive_errors == 0
        assert scheduler._consecutive_no_change_due == 0
        assert scheduler._next_wake_from_db is True
    finally:
        await scheduler.aclose()


async def test_scheduler_dispatch_backoff_wakes_on_invalidate_and_earlier_notify(monkeypatch: pytest.MonkeyPatch):
    rot = make_rotation()
    stuck_wake = NextWakeDescriptor(RotationWakeKind.FILL_EXPIRE, utc_at(6, 0), rot.id, uuid4())
    resynced_after_invalidate = asyncio.Event()
    resynced_after_earlier_notify = asyncio.Event()
    phase = 1
    loads = 0

    async def _fake_load(**_kwargs: object) -> NextWakeDescriptor | None:
        nonlocal loads
        loads += 1
        if phase == 1:
            if loads <= 2:
                return stuck_wake
            resynced_after_invalidate.set()
            return None
        if loads <= 5:
            return stuck_wake
        resynced_after_earlier_notify.set()
        return None

    async def _fake_dispatch(**kwargs: object) -> RotationWakeDispatchResult:
        return RotationWakeDispatchResult(wake=kwargs["wake"], dispatched_at_utc=utc_at(6, 0))  # type: ignore[arg-type]

    monkeypatch.setattr(runner_mod, "load_next_rotation_wake", AsyncMock(side_effect=_fake_load))
    monkeypatch.setattr(runner_mod, "dispatch_due_wake", AsyncMock(side_effect=_fake_dispatch))

    scheduler = RotationWakeScheduler(
        run_startup_recovery=False,
        now_fn=lambda: utc_at(6, 0),
        initial_error_backoff_seconds=5.0,
        max_error_backoff_seconds=10.0,
    )
    scheduler.start()
    try:
        # 1. Entering stuck-wake backoff, a later wake does NOT interrupt backoff, while invalidate_wake() does.
        await _wait_until(lambda: loads == 2)
        await asyncio.sleep(0.02)
        scheduler.notify_wake(SchedulerWakeEffect(RotationWakeKind.HORIZON_REPLENISH, utc_at(9, 0), rot.id))
        await asyncio.sleep(0.02)
        assert loads == 2

        scheduler.invalidate_wake()
        await asyncio.wait_for(resynced_after_invalidate.wait(), timeout=0.5)

        # 2. Entering backoff again, an earlier notify_wake() interrupts the 5s backoff promptly.
        phase = 2
        scheduler.invalidate_wake()
        await _wait_until(lambda: loads == 5)
        await asyncio.sleep(0.02)
        scheduler.notify_wake(SchedulerWakeEffect(RotationWakeKind.PLAYTIME_BOUNDARY, utc_at(5, 55), rot.id))
        await asyncio.wait_for(resynced_after_earlier_notify.wait(), timeout=0.5)
    finally:
        await scheduler.aclose()


async def test_scheduler_invalidate_during_dispatch_callback_skips_backoff(monkeypatch: pytest.MonkeyPatch):
    rot = make_rotation()
    wake = NextWakeDescriptor(RotationWakeKind.FILL_EXPIRE, utc_at(6, 0), rot.id, uuid4())
    load_calls = 0
    resynced = asyncio.Event()

    async def _fake_load(**_kwargs: object) -> NextWakeDescriptor | None:
        nonlocal load_calls
        load_calls += 1
        if load_calls <= 2:
            return wake
        resynced.set()
        return None

    async def _fake_dispatch(**kwargs: object) -> RotationWakeDispatchResult:
        # Trigger callback execution while DB still returns the stuck wake.
        return RotationWakeDispatchResult(
            wake=kwargs["wake"],  # type: ignore[arg-type]
            dispatched_at_utc=utc_at(6, 0),
            expired_fill_message_ids=(999,),
        )

    def _on_dispatch(_result: RotationWakeDispatchResult) -> None:
        scheduler.invalidate_wake()

    monkeypatch.setattr(runner_mod, "load_next_rotation_wake", AsyncMock(side_effect=_fake_load))
    monkeypatch.setattr(runner_mod, "dispatch_due_wake", AsyncMock(side_effect=_fake_dispatch))

    scheduler = RotationWakeScheduler(
        run_startup_recovery=False,
        now_fn=lambda: utc_at(6, 0),
        on_wake_dispatched=_on_dispatch,
        initial_error_backoff_seconds=5.0,
        max_error_backoff_seconds=10.0,
    )
    scheduler.start()
    try:
        await asyncio.wait_for(resynced.wait(), timeout=0.5)
        assert load_calls == 3
    finally:
        await scheduler.aclose()


async def test_scheduler_startup_recovery_retries_only_failed_rotations(monkeypatch: pytest.MonkeyPatch):
    rot_a = uuid4()
    rot_b = uuid4()
    seen_calls: list[frozenset[object] | None] = []
    seen_callbacks: list[RotationStartupRecoveryResult] = []
    wake_loaded = asyncio.Event()

    partial = RotationStartupRecoveryResult(
        recovered_at_utc=utc_at(6, 0),
        running_rotations_checked=2,
        failed_rotation_ids=(rot_a,),
        effect_result=EffectDispatchResult(
            failures=(
                EffectDispatchFailure(
                    effect=StickyBoardEffect(server_id=100, channel_id=202, rotation_id=rot_b),
                    error=RuntimeError("discord 502"),
                ),
            )
        ),
    )
    clean = RotationStartupRecoveryResult(recovered_at_utc=utc_at(6, 0), running_rotations_checked=2)

    async def _fake_recovery(**kwargs: object) -> RotationStartupRecoveryResult:
        only_ids = kwargs.get("only_rotation_ids")
        seen_calls.append(frozenset(only_ids) if only_ids is not None else None)  # type: ignore[arg-type]
        if len(seen_calls) == 1:
            return partial
        return clean

    async def _fake_load(**_kwargs: object) -> NextWakeDescriptor | None:
        wake_loaded.set()
        return None

    monkeypatch.setattr(runner_mod, "recover_running_rotations_on_startup", AsyncMock(side_effect=_fake_recovery))
    monkeypatch.setattr(runner_mod, "load_next_rotation_wake", AsyncMock(side_effect=_fake_load))

    scheduler = RotationWakeScheduler(
        now_fn=lambda: utc_at(6, 0),
        on_startup_recovery=seen_callbacks.append,
        initial_error_backoff_seconds=0.01,
        max_error_backoff_seconds=0.02,
    )
    scheduler.start()
    try:
        await asyncio.wait_for(wake_loaded.wait(), timeout=1.0)
        assert seen_calls == [None, frozenset({rot_a, rot_b})]
        assert seen_callbacks == [partial, clean]
        assert scheduler._consecutive_errors == 0
    finally:
        await scheduler.aclose()


async def test_scheduler_startup_recovery_exhausts_partial_retries_and_continues(monkeypatch: pytest.MonkeyPatch):
    rot_a = uuid4()
    recovery_calls = 0
    wake_loaded = asyncio.Event()
    failing = RotationStartupRecoveryResult(
        recovered_at_utc=utc_at(6, 0),
        running_rotations_checked=1,
        failed_rotation_ids=(rot_a,),
    )

    async def _fake_recovery(**_kwargs: object) -> RotationStartupRecoveryResult:
        nonlocal recovery_calls
        recovery_calls += 1
        return failing

    async def _fake_load(**_kwargs: object) -> NextWakeDescriptor | None:
        wake_loaded.set()
        return None

    monkeypatch.setattr(runner_mod, "recover_running_rotations_on_startup", AsyncMock(side_effect=_fake_recovery))
    monkeypatch.setattr(runner_mod, "load_next_rotation_wake", AsyncMock(side_effect=_fake_load))

    scheduler = RotationWakeScheduler(
        now_fn=lambda: utc_at(6, 0),
        max_startup_recovery_retries=2,
        initial_error_backoff_seconds=0.01,
        max_error_backoff_seconds=0.02,
    )
    scheduler.start()
    try:
        await asyncio.wait_for(wake_loaded.wait(), timeout=1.0)
        assert recovery_calls == 3
        assert scheduler._consecutive_errors == 0
    finally:
        await scheduler.aclose()


async def test_scheduler_backs_off_on_nested_effect_failures(monkeypatch: pytest.MonkeyPatch):
    rot = make_rotation()
    due_wake = NextWakeDescriptor(RotationWakeKind.PLAYTIME_BOUNDARY, utc_at(6, 0), rot.id)
    later_wake = NextWakeDescriptor(RotationWakeKind.HORIZON_REPLENISH, utc_at(12, 0), rot.id)
    load_calls = 0
    dispatched_once = asyncio.Event()

    async def _fake_load(**_kwargs: object) -> NextWakeDescriptor | None:
        nonlocal load_calls
        load_calls += 1
        return due_wake if load_calls == 1 else later_wake

    async def _fake_dispatch(**kwargs: object) -> RotationWakeDispatchResult:
        dispatched_once.set()
        return RotationWakeDispatchResult(
            wake=kwargs["wake"],  # type: ignore[arg-type]
            dispatched_at_utc=utc_at(6, 0),
            playtime_results=(
                PlaytimeBoundaryResult(
                    rotation=rot,
                    effect_result=EffectDispatchResult(
                        failures=(
                            EffectDispatchFailure(
                                effect=StickyBoardEffect(server_id=100, channel_id=200, rotation_id=rot.id),
                                error=RuntimeError("discord 502"),
                            ),
                        )
                    ),
                ),
            ),
        )

    monkeypatch.setattr(runner_mod, "load_next_rotation_wake", AsyncMock(side_effect=_fake_load))
    monkeypatch.setattr(runner_mod, "dispatch_due_wake", AsyncMock(side_effect=_fake_dispatch))

    scheduler = RotationWakeScheduler(
        run_startup_recovery=False,
        now_fn=lambda: utc_at(6, 0),
        initial_error_backoff_seconds=0.3,
        max_error_backoff_seconds=0.5,
    )
    scheduler.start()
    try:
        await asyncio.wait_for(dispatched_once.wait(), timeout=1.0)
        await _wait_until(lambda: scheduler._consecutive_errors > 0)
        assert scheduler._consecutive_errors == 1
    finally:
        await scheduler.aclose()


async def test_scheduler_notify_before_invalidate_does_not_resurrect_cancelled_wake(monkeypatch: pytest.MonkeyPatch):
    rot_id = uuid4()
    initial_wake = NextWakeDescriptor(RotationWakeKind.HORIZON_REPLENISH, utc_at(10, 0), rot_id)
    cancelled_wake_at = utc_at(6, 30)
    resynced_none = asyncio.Event()
    load_calls = 0

    async def _fake_load(**_kwargs: object) -> NextWakeDescriptor | None:
        nonlocal load_calls
        load_calls += 1
        if load_calls == 1:
            return initial_wake
        resynced_none.set()
        return None

    monkeypatch.setattr(runner_mod, "load_next_rotation_wake", AsyncMock(side_effect=_fake_load))

    scheduler = RotationWakeScheduler(run_startup_recovery=False, now_fn=lambda: utc_at(6, 0))
    scheduler.start()
    try:
        await _wait_until(lambda: scheduler.next_wake == initial_wake)
        # Notify an earlier wake, then invalidate it while no DB read is in flight.
        scheduler.notify_wake(SchedulerWakeEffect(RotationWakeKind.CHECKIN_DUE, cancelled_wake_at, rot_id))
        scheduler.invalidate_wake()
        await asyncio.wait_for(resynced_none.wait(), timeout=1.0)
        await _wait_until(lambda: scheduler._needs_db_sync is False)
        assert scheduler.next_wake is None
    finally:
        await scheduler.aclose()


async def test_scheduler_delivers_callback_when_post_dispatch_refresh_fails(monkeypatch: pytest.MonkeyPatch):
    rot = make_rotation()
    due_wake = NextWakeDescriptor(RotationWakeKind.FILL_EXPIRE, utc_at(6, 0), rot.id, uuid4())
    dispatch_result = RotationWakeDispatchResult(
        wake=due_wake,
        dispatched_at_utc=utc_at(6, 0),
        expired_fill_message_ids=(555,),
    )
    load_calls = 0
    dispatch_calls = 0
    resynced_none = asyncio.Event()
    seen_callbacks: list[RotationWakeDispatchResult] = []

    async def _fake_load(**_kwargs: object) -> NextWakeDescriptor | None:
        nonlocal load_calls
        load_calls += 1
        if load_calls == 1:
            return due_wake
        if load_calls == 2:
            raise RuntimeError("transient db error")
        resynced_none.set()
        return None

    async def _fake_dispatch(**_kwargs: object) -> RotationWakeDispatchResult:
        nonlocal dispatch_calls
        dispatch_calls += 1
        return dispatch_result

    monkeypatch.setattr(runner_mod, "load_next_rotation_wake", AsyncMock(side_effect=_fake_load))
    monkeypatch.setattr(runner_mod, "dispatch_due_wake", AsyncMock(side_effect=_fake_dispatch))

    scheduler = RotationWakeScheduler(
        run_startup_recovery=False,
        now_fn=lambda: utc_at(6, 0),
        on_wake_dispatched=seen_callbacks.append,
        initial_error_backoff_seconds=0.01,
        max_error_backoff_seconds=0.02,
    )
    scheduler.start()
    try:
        await asyncio.wait_for(resynced_none.wait(), timeout=1.0)
        await _wait_until(lambda: scheduler._needs_db_sync is False)
        assert seen_callbacks == [dispatch_result]
        assert dispatch_calls == 1
        assert load_calls == 3
        assert scheduler.next_wake is None
        assert scheduler._consecutive_errors == 0
    finally:
        await scheduler.aclose()
