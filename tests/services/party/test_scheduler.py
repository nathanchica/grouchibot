import asyncio
import logging
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import pytest

from services.party.scheduler import (
    PartyExpirationScheduler,
    get_party_expiration_scheduler,
    invalidate_party_member_expiration,
    notify_party_member_expiration,
    set_party_expiration_scheduler,
)


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"initial_error_backoff_seconds": 0}, "initial_error_backoff_seconds"),
        ({"initial_error_backoff_seconds": -1.0}, "initial_error_backoff_seconds"),
        ({"initial_error_backoff_seconds": True}, "initial_error_backoff_seconds"),
        ({"initial_error_backoff_seconds": float("nan")}, "initial_error_backoff_seconds"),
        ({"max_error_backoff_seconds": 0}, "max_error_backoff_seconds"),
        ({"max_error_backoff_seconds": float("inf")}, "max_error_backoff_seconds"),
        (
            {"initial_error_backoff_seconds": 10.0, "max_error_backoff_seconds": 5.0},
            "max_error_backoff_seconds must be at least initial_error_backoff_seconds",
        ),
        ({"max_sleep_slice_seconds": 0}, "max_sleep_slice_seconds"),
        ({"max_sleep_slice_seconds": False}, "max_sleep_slice_seconds"),
    ],
)
def test_scheduler_constructor_validation(kwargs: dict[str, object], match: str):
    async def _noop_sweep(_now: datetime) -> None:
        return None

    async def _noop_next() -> datetime | None:
        return None

    with pytest.raises(ValueError, match=match):
        PartyExpirationScheduler(
            sweep_fn=_noop_sweep,
            next_expiry_fn=_noop_next,
            **kwargs,  # type: ignore[arg-type]
        )


async def test_scheduler_idle_startup_queries_once_and_sleeps():
    ready_called = False
    ready_gate = asyncio.Event()
    next_calls = 0
    sweep_calls: list[datetime] = []

    async def _wait_ready() -> None:
        nonlocal ready_called
        ready_called = True
        await ready_gate.wait()

    async def _next_expiry() -> datetime | None:
        nonlocal next_calls
        next_calls += 1
        return None

    async def _sweep(curr_time: datetime) -> None:
        sweep_calls.append(curr_time)

    scheduler = PartyExpirationScheduler(
        sweep_fn=_sweep,
        next_expiry_fn=_next_expiry,
        wait_until_ready_fn=_wait_ready,
    )
    scheduler.start()
    assert scheduler.is_running is True
    # Calling start() again while running is a safe no-op.
    scheduler.start()

    await asyncio.sleep(0)
    assert ready_called is True
    assert next_calls == 0

    ready_gate.set()
    for _ in range(10):
        if next_calls >= 1:
            break
        await asyncio.sleep(0)

    assert next_calls == 1
    assert sweep_calls == []
    assert scheduler.next_expires_at is None

    await asyncio.sleep(0.02)
    assert next_calls == 1
    assert sweep_calls == []

    await scheduler.aclose()
    assert scheduler.is_running is False
    # Calling aclose() again is a safe no-op.
    await scheduler.aclose()


async def test_scheduler_startup_already_expired_sweeps_immediately():
    t0 = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
    expired_at = t0 - timedelta(seconds=30)
    next_results: list[datetime | None] = [expired_at, None]
    sweep_calls: list[datetime] = []
    done = asyncio.Event()

    async def _next_expiry() -> datetime | None:
        res = next_results.pop(0)
        if not next_results:
            done.set()
        return res

    async def _sweep(curr_time: datetime) -> None:
        sweep_calls.append(curr_time)

    scheduler = PartyExpirationScheduler(
        sweep_fn=_sweep,
        next_expiry_fn=_next_expiry,
        now_fn=lambda: t0,
    )
    scheduler.start()
    await asyncio.wait_for(done.wait(), timeout=1.0)
    await asyncio.sleep(0)

    assert sweep_calls == [t0]
    assert scheduler.next_expires_at is None
    await scheduler.aclose()


async def test_scheduler_notify_expiry_wakes_and_sweeps():
    current_now = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
    target_expiry = current_now + timedelta(milliseconds=20)
    next_calls = 0
    sweep_calls: list[datetime] = []
    initial_sync_done = asyncio.Event()
    sweep_done = asyncio.Event()

    async def _next_expiry() -> datetime | None:
        nonlocal next_calls
        next_calls += 1
        if next_calls == 1:
            initial_sync_done.set()
        return None

    async def _sweep(curr_time: datetime) -> None:
        sweep_calls.append(curr_time)
        sweep_done.set()

    scheduler = PartyExpirationScheduler(
        sweep_fn=_sweep,
        next_expiry_fn=_next_expiry,
        now_fn=lambda: current_now,
    )
    scheduler.start()
    await asyncio.wait_for(initial_sync_done.wait(), timeout=1.0)
    await asyncio.sleep(0)

    scheduler.notify_expiry(expires_at=target_expiry)
    assert scheduler.next_expires_at == target_expiry

    await asyncio.sleep(0.03)
    current_now = target_expiry + timedelta(milliseconds=5)
    await asyncio.wait_for(sweep_done.wait(), timeout=1.0)
    await asyncio.sleep(0)

    assert sweep_calls == [current_now]
    assert next_calls == 2
    assert scheduler.next_expires_at is None
    await scheduler.aclose()


async def test_scheduler_earlier_notify_preempts_later_and_later_does_not_wake():
    current_now = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
    far_expiry = current_now + timedelta(hours=2)
    even_later_expiry = current_now + timedelta(hours=4)
    near_expiry = current_now + timedelta(milliseconds=15)

    next_calls = 0
    sweep_calls: list[datetime] = []
    synced = asyncio.Event()
    swept = asyncio.Event()

    async def _next_expiry() -> datetime | None:
        nonlocal next_calls
        next_calls += 1
        if next_calls == 1:
            synced.set()
            return far_expiry
        return None

    async def _sweep(curr_time: datetime) -> None:
        sweep_calls.append(curr_time)
        swept.set()

    scheduler = PartyExpirationScheduler(
        sweep_fn=_sweep,
        next_expiry_fn=_next_expiry,
        now_fn=lambda: current_now,
    )
    scheduler.start()
    await asyncio.wait_for(synced.wait(), timeout=1.0)
    await asyncio.sleep(0)
    assert scheduler.next_expires_at == far_expiry

    # Later expiry does not overwrite or trigger a wake.
    scheduler.notify_expiry(expires_at=even_later_expiry)
    assert scheduler.next_expires_at == far_expiry
    assert next_calls == 1

    # Earlier expiry preempts the 2-hour sleep and triggers sweep promptly.
    scheduler.notify_expiry(expires_at=near_expiry)
    assert scheduler.next_expires_at == near_expiry

    await asyncio.sleep(0.025)
    current_now = near_expiry + timedelta(milliseconds=5)
    await asyncio.wait_for(swept.wait(), timeout=1.0)
    await asyncio.sleep(0)

    assert sweep_calls == [current_now]
    assert next_calls == 2
    await scheduler.aclose()


async def test_scheduler_preserves_inflight_notify_during_db_sync():
    current_now = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
    inflight_expiry = current_now + timedelta(minutes=10)
    in_db_read = asyncio.Event()
    release_db_read = asyncio.Event()

    async def _next_expiry() -> datetime | None:
        in_db_read.set()
        await release_db_read.wait()
        return None

    async def _sweep(_curr_time: datetime) -> None:
        return None

    scheduler = PartyExpirationScheduler(
        sweep_fn=_sweep,
        next_expiry_fn=_next_expiry,
        now_fn=lambda: current_now,
    )
    scheduler.start()
    await asyncio.wait_for(in_db_read.wait(), timeout=1.0)

    # Notify arrives after DB snapshot was queried (which will return None) and before _sync_from_db finishes.
    scheduler.notify_expiry(expires_at=inflight_expiry)
    release_db_read.set()

    for _ in range(20):
        if not scheduler._needs_db_sync:
            break
        await asyncio.sleep(0)

    assert scheduler.next_expires_at == inflight_expiry
    await scheduler.aclose()


async def test_scheduler_sleep_slicing_does_not_query_db_before_target():
    t0 = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
    target = t0 + timedelta(minutes=10)
    next_calls = 0
    sweep_calls: list[datetime] = []
    synced = asyncio.Event()

    async def _next_expiry() -> datetime | None:
        nonlocal next_calls
        next_calls += 1
        synced.set()
        return target

    async def _sweep(curr_time: datetime) -> None:
        sweep_calls.append(curr_time)

    scheduler = PartyExpirationScheduler(
        sweep_fn=_sweep,
        next_expiry_fn=_next_expiry,
        now_fn=lambda: t0,
        max_sleep_slice_seconds=0.01,
    )
    scheduler.start()
    await asyncio.wait_for(synced.wait(), timeout=1.0)
    # Allow several 10ms sleep slices to elapse while clock remains at t0.
    await asyncio.sleep(0.05)

    assert next_calls == 1
    assert sweep_calls == []
    await scheduler.aclose()


async def test_scheduler_error_backoff_uninitialized_and_antispun_guard(caplog: pytest.LogCaptureFixture):
    current_now = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
    expired_ts = current_now - timedelta(seconds=1)
    stale_expiry = current_now - timedelta(seconds=5)
    initialized = False
    # Queue of outcomes for _next_expiry:
    # 1. RuntimeError in _sync_from_db -> backoff
    # 2. expired_ts in _sync_from_db -> triggers sweep #1 (which fails)
    # 3. expired_ts in _sync_from_db (re-sync after sweep error) -> triggers sweep #2
    # 4. stale_expiry in _run_sweep_and_refresh -> triggers anti-spin warning + backoff -> sweep #3
    # 5. None in _run_sweep_and_refresh -> recovered
    next_outcomes: list[datetime | Exception | None] = [
        RuntimeError("next expiry failure"),
        expired_ts,
        expired_ts,
        stale_expiry,
        None,
    ]
    sweep_calls: list[datetime] = []
    next_calls = 0
    recovered = asyncio.Event()

    def _is_init() -> bool:
        return initialized

    async def _next_expiry() -> datetime | None:
        nonlocal next_calls
        next_calls += 1
        outcome = next_outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        if not next_outcomes:
            recovered.set()
        return outcome

    async def _sweep(curr_time: datetime) -> None:
        sweep_calls.append(curr_time)
        if len(sweep_calls) == 1:
            raise RuntimeError("sweep failure")

    scheduler = PartyExpirationScheduler(
        sweep_fn=_sweep,
        next_expiry_fn=_next_expiry,
        is_client_initialized_fn=_is_init,
        now_fn=lambda: current_now,
        initial_error_backoff_seconds=0.005,
        max_error_backoff_seconds=0.02,
    )
    with caplog.at_level(logging.WARNING, logger="services.party.scheduler"):
        scheduler.start()
        # Let uninitialized backoff tick at least once before enabling DB client.
        await asyncio.sleep(0.015)
        assert next_calls == 0

        initialized = True
        await asyncio.wait_for(recovered.wait(), timeout=1.0)
        await asyncio.sleep(0)

    assert len(sweep_calls) == 3
    assert next_calls == 5
    assert scheduler.next_expires_at is None
    assert any("Failed to load next party member expiration" in r.message for r in caplog.records)
    assert any("Background party expiration sweep failed" in r.message for r in caplog.records)
    assert any("is at or before sweep cutoff" in r.message for r in caplog.records)
    await scheduler.aclose()


async def test_scheduler_notify_expiry_interrupts_db_sync_and_sweep_backoff():
    t0 = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
    past_expiry = t0 - timedelta(minutes=5)
    future_expiry = t0 + timedelta(minutes=10)

    # 1. Interrupts DB-error backoff after _sync_from_db() failure even with a long (60s) backoff.
    sync_failed = asyncio.Event()
    resynced = asyncio.Event()
    sync_attempts = 0

    async def _next_after_sync_err() -> datetime | None:
        nonlocal sync_attempts
        sync_attempts += 1
        if sync_attempts == 1:
            sync_failed.set()
            raise RuntimeError("transient sync failure")
        resynced.set()
        return future_expiry

    async def _noop_sweep(_curr_time: datetime) -> None:
        return None

    s_sync = PartyExpirationScheduler(
        sweep_fn=_noop_sweep,
        next_expiry_fn=_next_after_sync_err,
        now_fn=lambda: t0,
        initial_error_backoff_seconds=60.0,
        max_error_backoff_seconds=60.0,
    )
    s_sync.start()
    await asyncio.wait_for(sync_failed.wait(), timeout=1.0)
    await asyncio.sleep(0)

    s_sync.notify_expiry(expires_at=future_expiry)
    await asyncio.wait_for(resynced.wait(), timeout=1.0)
    assert sync_attempts == 2
    assert s_sync.next_expires_at == future_expiry
    await s_sync.aclose()

    # 2. Interrupts DB-error backoff after sweep failure even when _next_expires_at is an older past timestamp.
    sweep_failed = asyncio.Event()
    recovered_sweep = asyncio.Event()
    sweep_calls: list[datetime] = []
    next_calls = 0

    async def _next_after_sweep_err() -> datetime | None:
        nonlocal next_calls
        next_calls += 1
        if next_calls == 1:
            return past_expiry
        if next_calls == 2:
            # Simulates DB now only having the newly added past-due or immediate expiry on re-sync.
            return past_expiry
        return None

    async def _sweep_flaky(curr_time: datetime) -> None:
        sweep_calls.append(curr_time)
        if len(sweep_calls) == 1:
            sweep_failed.set()
            raise RuntimeError("transient sweep failure")
        recovered_sweep.set()

    s_sweep = PartyExpirationScheduler(
        sweep_fn=_sweep_flaky,
        next_expiry_fn=_next_after_sweep_err,
        now_fn=lambda: t0,
        initial_error_backoff_seconds=60.0,
        max_error_backoff_seconds=60.0,
    )
    s_sweep.start()
    await asyncio.wait_for(sweep_failed.wait(), timeout=1.0)
    await asyncio.sleep(0)
    # _next_expires_at still holds past_expiry (< future_expiry), so waking depends on _needs_db_sync.
    assert s_sweep.next_expires_at == past_expiry

    s_sweep.notify_expiry(expires_at=future_expiry)
    await asyncio.wait_for(recovered_sweep.wait(), timeout=1.0)
    await asyncio.sleep(0)
    assert len(sweep_calls) == 2
    assert next_calls == 3
    assert s_sweep.next_expires_at is None
    await s_sweep.aclose()


async def test_scheduler_inflight_notify_during_failing_db_skips_backoff():
    t0 = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
    future_expiry = t0 + timedelta(minutes=10)
    past_expiry = t0 - timedelta(minutes=1)

    # 1. Notification arriving during failing _next_expiry_fn skips 60s backoff for an immediate retry;
    #    if that retry also fails without another notification, the scheduler enters backoff.
    in_sync = asyncio.Event()
    release_sync = asyncio.Event()
    retried = asyncio.Event()
    sync_calls = 0

    async def _next_with_inflight_notify() -> datetime | None:
        nonlocal sync_calls
        sync_calls += 1
        if sync_calls == 1:
            in_sync.set()
            await release_sync.wait()
            raise RuntimeError("first sync failed")
        retried.set()
        raise RuntimeError("second sync failed")

    async def _noop_sweep(_curr_time: datetime) -> None:
        return None

    s_sync = PartyExpirationScheduler(
        sweep_fn=_noop_sweep,
        next_expiry_fn=_next_with_inflight_notify,
        now_fn=lambda: t0,
        initial_error_backoff_seconds=60.0,
        max_error_backoff_seconds=60.0,
    )
    s_sync.start()
    await asyncio.wait_for(in_sync.wait(), timeout=1.0)
    s_sync.notify_expiry(expires_at=future_expiry)
    release_sync.set()

    await asyncio.wait_for(retried.wait(), timeout=1.0)
    await asyncio.sleep(0.02)
    # Second failure had no new notification, so it must now be sleeping in backoff (no 3rd attempt).
    assert sync_calls == 2
    await s_sync.aclose()

    # 2. Notification arriving during failing _sweep_fn skips 60s backoff and recovers immediately.
    in_sweep = asyncio.Event()
    release_sweep = asyncio.Event()
    recovered = asyncio.Event()
    sweep_calls = 0
    next_calls = 0

    async def _next_for_sweep() -> datetime | None:
        nonlocal next_calls
        next_calls += 1
        if next_calls <= 2:
            return past_expiry
        return None

    async def _sweep_with_inflight_notify(_curr_time: datetime) -> None:
        nonlocal sweep_calls
        sweep_calls += 1
        if sweep_calls == 1:
            in_sweep.set()
            await release_sweep.wait()
            raise RuntimeError("sweep failed")
        recovered.set()

    s_sweep = PartyExpirationScheduler(
        sweep_fn=_sweep_with_inflight_notify,
        next_expiry_fn=_next_for_sweep,
        now_fn=lambda: t0,
        initial_error_backoff_seconds=60.0,
        max_error_backoff_seconds=60.0,
    )
    s_sweep.start()
    await asyncio.wait_for(in_sweep.wait(), timeout=1.0)
    s_sweep.notify_expiry(expires_at=future_expiry)
    release_sweep.set()

    await asyncio.wait_for(recovered.wait(), timeout=1.0)
    await asyncio.sleep(0)
    assert sweep_calls == 2
    assert next_calls == 3
    assert s_sweep.next_expires_at is None
    await s_sweep.aclose()


async def test_scheduler_notify_expiry_does_not_interrupt_uninitialized_or_antispin_backoff():
    t0 = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
    stale_expiry = t0 - timedelta(seconds=5)
    future_expiry = t0 + timedelta(minutes=5)

    # 1. Does not interrupt uninitialized-client backoff.
    uninit_checks = 0
    next_calls = 0

    def _always_uninit() -> bool:
        nonlocal uninit_checks
        uninit_checks += 1
        return False

    async def _next_none() -> datetime | None:
        nonlocal next_calls
        next_calls += 1
        return None

    async def _noop_sweep(_curr_time: datetime) -> None:
        return None

    s_uninit = PartyExpirationScheduler(
        sweep_fn=_noop_sweep,
        next_expiry_fn=_next_none,
        is_client_initialized_fn=_always_uninit,
        now_fn=lambda: t0,
        initial_error_backoff_seconds=60.0,
        max_error_backoff_seconds=60.0,
    )
    s_uninit.start()
    await asyncio.sleep(0.01)
    assert uninit_checks == 1

    s_uninit.notify_expiry(expires_at=future_expiry)
    await asyncio.sleep(0.02)
    assert uninit_checks == 1
    assert next_calls == 0
    await s_uninit.aclose()

    # 2. Does not interrupt anti-spin backoff (when DB still returns <= sweep_time after a successful sweep).
    antispin_sweeps = 0
    first_sweep_done = asyncio.Event()
    next_queue: list[datetime | None] = [stale_expiry, stale_expiry]

    async def _next_stale() -> datetime | None:
        return next_queue.pop(0) if next_queue else None

    async def _sweep_stale(_curr_time: datetime) -> None:
        nonlocal antispin_sweeps
        antispin_sweeps += 1
        first_sweep_done.set()

    s_antispin = PartyExpirationScheduler(
        sweep_fn=_sweep_stale,
        next_expiry_fn=_next_stale,
        now_fn=lambda: t0,
        initial_error_backoff_seconds=60.0,
        max_error_backoff_seconds=60.0,
    )
    s_antispin.start()
    await asyncio.wait_for(first_sweep_done.wait(), timeout=1.0)
    await asyncio.sleep(0)
    assert antispin_sweeps == 1

    s_antispin.notify_expiry(expires_at=future_expiry)
    await asyncio.sleep(0.02)
    assert antispin_sweeps == 1
    await s_antispin.aclose()


async def test_scheduler_aclose_cancels_across_states_and_prevents_restart():
    async def _never_ready() -> None:
        await asyncio.Event().wait()

    async def _next_none() -> datetime | None:
        return None

    async def _noop_sweep(_curr_time: datetime) -> None:
        return None

    # 1. Closed while awaiting readiness
    s1 = PartyExpirationScheduler(
        sweep_fn=_noop_sweep,
        next_expiry_fn=_next_none,
        wait_until_ready_fn=_never_ready,
    )
    s1.start()
    await asyncio.sleep(0)
    await s1.aclose()
    assert s1.is_running is False
    with pytest.raises(RuntimeError, match="Cannot start a closed"):
        s1.start()

    # 2. Closed while sleeping on a future timer; notify_expiry after close is ignored
    t0 = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
    synced = asyncio.Event()

    async def _next_future() -> datetime | None:
        synced.set()
        return t0 + timedelta(hours=1)

    s2 = PartyExpirationScheduler(
        sweep_fn=_noop_sweep,
        next_expiry_fn=_next_future,
        now_fn=lambda: t0,
    )
    s2.start()
    await asyncio.wait_for(synced.wait(), timeout=1.0)
    await asyncio.sleep(0)
    await s2.aclose()
    assert s2.is_running is False
    s2.notify_expiry(expires_at=t0 + timedelta(minutes=1))
    assert s2.next_expires_at == t0 + timedelta(hours=1)


def test_global_scheduler_helpers_and_exception_suppression():
    assert get_party_expiration_scheduler() is None
    # No-op when unset
    notify_party_member_expiration(expires_at=datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC))

    mock_scheduler = MagicMock(spec=PartyExpirationScheduler)
    set_party_expiration_scheduler(mock_scheduler)
    assert get_party_expiration_scheduler() is mock_scheduler

    # None expires_at is a no-op
    notify_party_member_expiration(expires_at=None)
    mock_scheduler.notify_expiry.assert_not_called()

    # Valid expires_at forwards to scheduler
    ts = datetime(2026, 12, 10, 12, 5, 0, tzinfo=UTC)
    notify_party_member_expiration(expires_at=ts)
    mock_scheduler.notify_expiry.assert_called_once_with(expires_at=ts)

    # Unexpected exceptions are suppressed
    mock_scheduler.notify_expiry.side_effect = RuntimeError("boom")
    notify_party_member_expiration(expires_at=ts)

    # invalidate_party_member_expiration forwards cleared_expires_at and suppresses errors
    invalidate_party_member_expiration(cleared_expires_at=ts)
    mock_scheduler.invalidate_expiry.assert_called_once_with(cleared_expires_at=ts)
    mock_scheduler.invalidate_expiry.reset_mock()
    invalidate_party_member_expiration()
    mock_scheduler.invalidate_expiry.assert_called_once_with(cleared_expires_at=None)
    mock_scheduler.invalidate_expiry.side_effect = RuntimeError("boom")
    invalidate_party_member_expiration(cleared_expires_at=ts)

    set_party_expiration_scheduler(None)
    assert get_party_expiration_scheduler() is None
    # No-op when unset
    invalidate_party_member_expiration(cleared_expires_at=ts)


async def test_scheduler_invalidate_expiry_resyncs_only_when_relevant():
    current_now = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
    earliest = current_now + timedelta(minutes=10)
    later = current_now + timedelta(minutes=30)

    next_results: list[datetime | None] = [earliest, later, None]
    synced_events = [asyncio.Event(), asyncio.Event(), asyncio.Event()]
    next_calls = 0
    sweep_calls: list[datetime] = []

    async def _next_expiry() -> datetime | None:
        nonlocal next_calls
        idx = next_calls
        next_calls += 1
        res = next_results[idx]
        synced_events[idx].set()
        return res

    async def _sweep(curr_time: datetime) -> None:
        sweep_calls.append(curr_time)

    scheduler = PartyExpirationScheduler(
        sweep_fn=_sweep,
        next_expiry_fn=_next_expiry,
        now_fn=lambda: current_now,
    )
    scheduler.start()
    await asyncio.wait_for(synced_events[0].wait(), timeout=1.0)
    await asyncio.sleep(0)
    assert scheduler.next_expires_at == earliest
    assert next_calls == 1

    # Invalidating a strictly later expiration does not trigger a DB resync.
    scheduler.invalidate_expiry(cleared_expires_at=later)
    await asyncio.sleep(0.02)
    assert next_calls == 1
    assert scheduler.next_expires_at == earliest

    # Invalidating the scheduled earliest expiration wakes and resyncs to `later` without sweeping.
    scheduler.invalidate_expiry(cleared_expires_at=earliest)
    await asyncio.wait_for(synced_events[1].wait(), timeout=1.0)
    await asyncio.sleep(0)
    assert next_calls == 2
    assert scheduler.next_expires_at == later
    assert sweep_calls == []

    # Invalidating with cleared_expires_at=None also wakes and resyncs to None.
    scheduler.invalidate_expiry()
    await asyncio.wait_for(synced_events[2].wait(), timeout=1.0)
    await asyncio.sleep(0)
    assert next_calls == 3
    assert scheduler.next_expires_at is None
    assert sweep_calls == []

    # Invalidating when next_expires_at is None is a zero-DB-query no-op.
    scheduler.invalidate_expiry(cleared_expires_at=earliest)
    await asyncio.sleep(0.02)
    assert next_calls == 3
    assert sweep_calls == []

    await scheduler.aclose()


async def test_scheduler_inflight_invalidate_triggers_immediate_resync_and_skips_backoff():
    t0 = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
    stale_expiry = t0 + timedelta(minutes=5)

    # 1. In-flight invalidation during successful _next_expiry_fn causes an immediate second sync.
    in_first_sync = asyncio.Event()
    release_first_sync = asyncio.Event()
    second_sync_done = asyncio.Event()
    sync_calls = 0

    async def _next_with_inflight_invalidate() -> datetime | None:
        nonlocal sync_calls
        sync_calls += 1
        if sync_calls == 1:
            in_first_sync.set()
            await release_first_sync.wait()
            return stale_expiry
        second_sync_done.set()
        return None

    async def _noop_sweep(_curr_time: datetime) -> None:
        return None

    s_ok = PartyExpirationScheduler(
        sweep_fn=_noop_sweep,
        next_expiry_fn=_next_with_inflight_invalidate,
        now_fn=lambda: t0,
    )
    s_ok.start()
    await asyncio.wait_for(in_first_sync.wait(), timeout=1.0)
    s_ok.invalidate_expiry(cleared_expires_at=stale_expiry)
    release_first_sync.set()

    await asyncio.wait_for(second_sync_done.wait(), timeout=1.0)
    await asyncio.sleep(0)
    assert sync_calls == 2
    assert s_ok.next_expires_at is None
    await s_ok.aclose()

    # 2. In-flight invalidation during failing _next_expiry_fn skips 60s backoff.
    in_fail_sync = asyncio.Event()
    release_fail_sync = asyncio.Event()
    recovered_sync = asyncio.Event()
    fail_sync_calls = 0

    async def _next_fail_then_recover() -> datetime | None:
        nonlocal fail_sync_calls
        fail_sync_calls += 1
        if fail_sync_calls == 1:
            in_fail_sync.set()
            await release_fail_sync.wait()
            raise RuntimeError("transient db error")
        recovered_sync.set()
        return None

    s_err = PartyExpirationScheduler(
        sweep_fn=_noop_sweep,
        next_expiry_fn=_next_fail_then_recover,
        now_fn=lambda: t0,
        initial_error_backoff_seconds=60.0,
        max_error_backoff_seconds=60.0,
    )
    s_err.start()
    await asyncio.wait_for(in_fail_sync.wait(), timeout=1.0)
    s_err.invalidate_expiry(cleared_expires_at=stale_expiry)
    release_fail_sync.set()

    await asyncio.wait_for(recovered_sync.wait(), timeout=1.0)
    await asyncio.sleep(0)
    assert fail_sync_calls == 2
    assert s_err.next_expires_at is None
    await s_err.aclose()
