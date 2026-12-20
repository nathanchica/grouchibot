import asyncio
import contextlib
from datetime import UTC, date, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

from pydantic import BaseModel

from data.metrics.constants import GLOBAL_METRIC_SERVER_ID, MetricActorType, MetricName, MetricUserType
from data.metrics.types import FlushUsageMetricsResult
from data.metrics.validators import FlushUsageMetricsInput
from utils.metrics import (
    MetricsCollector,
    get_metrics_collector,
    increment_metric,
    latency_bucket_suffix,
    normalize_metric_segment,
    observe_latency_ms,
    record_actor_activity,
    set_metrics_collector,
)


def test_latency_bucket_and_normalize_metric_segment():
    assert latency_bucket_suffix(duration_ms=0.0) == "lt_100ms"
    assert latency_bucket_suffix(duration_ms=99.9) == "lt_100ms"
    assert latency_bucket_suffix(duration_ms=100.0) == "100_250ms"
    assert latency_bucket_suffix(duration_ms=250.0) == "250_500ms"
    assert latency_bucket_suffix(duration_ms=500.0) == "500_1000ms"
    assert latency_bucket_suffix(duration_ms=1000.0) == "ge_1000ms"

    assert normalize_metric_segment(raw="fame check") == "fame.check"
    assert normalize_metric_segment(raw="Party/Join!") == "party.join"
    assert normalize_metric_segment(raw="Party@1") == "party_1"
    assert normalize_metric_segment(raw="   ") == "unknown"


def test_global_metric_helpers_noop_safely_when_unconfigured():
    assert get_metrics_collector() is None
    increment_metric(server_id=None, metric_key="db.retry.attempted")
    record_actor_activity(server_id=111, user_id=222, user_type=MetricActorType.REGULAR)
    observe_latency_ms(
        server_id=111,
        metric_prefix="latency.cmd_slash",
        duration_ms=42.0,
        user_type=MetricUserType.REGULAR,
    )


async def test_collector_buffers_merges_and_flushes_only_when_dirty():
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    flush_mock = AsyncMock(return_value=FlushUsageMetricsResult(counters_upserted=2, actors_upserted=1))
    collector = MetricsCollector(flush_fn=flush_mock, now_fn=lambda: t0)

    # Empty flush skips DB call
    empty = await collector.flush_once()
    assert empty == FlushUsageMetricsResult(0, 0)
    flush_mock.assert_not_awaited()

    set_metrics_collector(collector)
    increment_metric(server_id=None, metric_key="db.retry.attempted")
    increment_metric(server_id=111, metric_key="cmd.slash.time.ok", user_type=MetricUserType.REGULAR, delta=2)
    observe_latency_ms(
        server_id=111,
        metric_prefix="latency.cmd_slash",
        duration_ms=55.0,
        user_type=MetricUserType.REGULAR,
    )
    record_actor_activity(server_id=111, user_id=222, user_type=MetricActorType.UNKNOWN)
    record_actor_activity(server_id=111, user_id=222, user_type=MetricActorType.REGULAR)
    record_actor_activity(server_id=111, user_id=222, user_type=MetricActorType.ADMIN)

    assert collector.buffered_counter_count == 3
    assert collector.buffered_actor_count == 1

    res = await collector.flush_once()
    assert res == FlushUsageMetricsResult(2, 1)
    assert collector.buffered_counter_count == 0
    assert collector.buffered_actor_count == 0
    flush_mock.assert_awaited_once()

    assert flush_mock.await_args is not None
    counters_arg, actors_arg, _ = flush_mock.await_args.args
    assert {c.server_id for c in counters_arg} == {GLOBAL_METRIC_SERVER_ID, 111}
    assert actors_arg[0].user_type is MetricActorType.ADMIN


async def test_collector_requeues_on_flush_failure_respects_caps_and_drains_on_aclose():
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    should_fail = True

    async def _flush(counters, actors, curr_time):
        del curr_time
        if should_fail:
            raise RuntimeError("pg down")
        return FlushUsageMetricsResult(len(counters), len(actors))

    collector = MetricsCollector(
        flush_fn=_flush,
        max_buffered_counters=2,
        max_buffered_actors=1,
        now_fn=lambda: t0,
    )
    collector.increment(server_id=111, metric_key="k1", user_type=MetricUserType.REGULAR)
    collector.increment(server_id=111, metric_key="k2", user_type=MetricUserType.REGULAR)
    collector.increment(server_id=111, metric_key="k3", user_type=MetricUserType.REGULAR)  # capped
    collector.record_actor(server_id=111, user_id=10, user_type=MetricActorType.REGULAR)
    collector.record_actor(server_id=111, user_id=20, user_type=MetricActorType.REGULAR)  # capped

    assert collector.buffered_counter_count == 2
    assert collector.buffered_actor_count == 1

    failed = await collector.flush_once()
    assert failed == FlushUsageMetricsResult(0, 0)
    assert collector.buffered_counter_count == 2
    assert collector.buffered_actor_count == 1

    should_fail = False
    collector.start()
    await collector.aclose()
    assert collector.buffered_counter_count == 0
    assert collector.buffered_actor_count == 0


async def test_collector_snapshot_runs_once_per_utc_day_unless_forced():
    current_time = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    snapshot_mock = AsyncMock(return_value=2)
    collector = MetricsCollector(
        snapshot_fn=snapshot_mock,
        now_fn=lambda: current_time,
    )

    assert await collector.capture_snapshot_if_due() is True
    assert await collector.capture_snapshot_if_due() is False
    assert snapshot_mock.await_count == 1

    assert await collector.capture_snapshot_if_due(force=True) is True
    assert snapshot_mock.await_count == 2

    current_time = current_time + timedelta(days=1)
    assert await collector.capture_snapshot_if_due() is True
    assert snapshot_mock.await_count == 3
    assert snapshot_mock.await_args is not None
    assert snapshot_mock.await_args.args[0] == date(2026, 12, 10)


async def test_collector_preserves_first_seen_at_drops_validation_errors_and_rolls_over_snapshots():
    t1 = datetime(2026, 12, 9, 1, 0, 0, tzinfo=UTC)
    t2 = datetime(2026, 12, 9, 5, 0, 0, tzinfo=UTC)
    t3 = datetime(2026, 12, 9, 9, 0, 0, tzinfo=UTC)
    flush_calls = 0

    async def _flaky_flush(counters, actors, curr_time):
        nonlocal flush_calls
        del counters, curr_time
        flush_calls += 1
        if flush_calls == 1:
            raise RuntimeError("transient db blip")
        return FlushUsageMetricsResult(0, len(actors))

    collector = MetricsCollector(flush_fn=_flaky_flush, now_fn=lambda: t3)
    collector.record_actor(server_id=111, user_id=222, user_type=MetricActorType.REGULAR, curr_time=t2)
    collector.record_actor(server_id=111, user_id=222, user_type=MetricActorType.ADMIN, curr_time=t1)
    collector.record_actor(server_id=111, user_id=222, user_type=MetricActorType.REGULAR, curr_time=t3)

    # First flush fails -> re-merges preserving earliest first_seen_at and latest seen_at
    assert await collector.flush_once() == FlushUsageMetricsResult(0, 0)
    assert collector.buffered_actor_count == 1

    captured_actors = []

    async def _capturing_flush(counters, actors, curr_time):
        del counters, curr_time
        captured_actors.extend(actors)
        return FlushUsageMetricsResult(0, len(actors))

    collector._flush_fn = _capturing_flush
    assert await collector.flush_once() == FlushUsageMetricsResult(0, 1)
    assert captured_actors[0].first_seen_at == t1
    assert captured_actors[0].seen_at == t3
    assert captured_actors[0].user_type is MetricActorType.ADMIN

    # Unrecoverable ValidationError batch is dropped (not re-queued) so later healthy batches flush
    class _DummyModel(BaseModel):
        x: int

    async def _validation_failing_flush(counters, actors, curr_time):
        del counters, actors, curr_time
        _DummyModel(x="not_an_int")  # type: ignore[arg-type]
        return FlushUsageMetricsResult(0, 0)

    collector._flush_fn = _validation_failing_flush
    collector.increment(server_id=111, metric_key="cmd.slash.time.ok", user_type=MetricUserType.REGULAR)
    assert await collector.flush_once() == FlushUsageMetricsResult(0, 0)
    assert collector.buffered_counter_count == 0

    collector._flush_fn = AsyncMock(return_value=FlushUsageMetricsResult(1, 0))
    collector.increment(server_id=111, metric_key="cmd.slash.time.ok", user_type=MetricUserType.REGULAR)
    assert await collector.flush_once() == FlushUsageMetricsResult(1, 0)

    # Worker loop captures startup snapshot immediately (even with large snapshot_interval_seconds)
    # and captures again immediately upon UTC midnight rollover, while backing off on failures.
    now_holder = [datetime(2026, 12, 9, 23, 59, 0, tzinfo=UTC)]
    snapshot_days: list[date] = []
    fail_snapshot = False

    async def _snapshot(day: date, curr_time: datetime) -> int:
        del curr_time
        if fail_snapshot:
            raise RuntimeError("snapshot error")
        snapshot_days.append(day)
        return 1

    loop_collector = MetricsCollector(
        snapshot_fn=_snapshot,
        flush_interval_seconds=0.01,
        snapshot_interval_seconds=3600.0,
        now_fn=lambda: now_holder[0],
    )
    loop_collector.start()
    await asyncio.sleep(0.03)
    assert snapshot_days == [date(2026, 12, 9)]

    # Advance across UTC midnight -> immediate next-day snapshot
    now_holder[0] = datetime(2026, 12, 10, 0, 1, 0, tzinfo=UTC)
    await asyncio.sleep(0.03)
    assert snapshot_days == [date(2026, 12, 9), date(2026, 12, 10)]

    # Failure sets backoff so it does not spin every 10ms
    fail_snapshot = True
    now_holder[0] = datetime(2026, 12, 11, 0, 1, 0, tzinfo=UTC)
    await asyncio.sleep(0.03)
    assert loop_collector._last_snapshot_failure_monotonic is not None
    await loop_collector.aclose()


async def test_collector_defers_none_snapshot_and_bounds_aclose_drain_budget():
    current_time = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    ready = False

    async def _snapshot(day: date, curr_time: datetime) -> int | None:
        del day, curr_time
        if not ready:
            return None
        return 3

    collector = MetricsCollector(snapshot_fn=_snapshot, now_fn=lambda: current_time)
    assert await collector.capture_snapshot_if_due() is False
    assert collector._last_snapshot_day is None
    assert collector._last_snapshot_failure_monotonic is None

    ready = True
    assert await collector.capture_snapshot_if_due() is True
    assert collector._last_snapshot_day == date(2026, 12, 9)

    # aclose shares a single drain_timeout budget across worker shutdown and final flush
    flush_called = False

    async def _slow_flush(counters, actors, curr_time):
        nonlocal flush_called
        del counters, actors, curr_time
        flush_called = True
        await asyncio.sleep(0.2)
        return FlushUsageMetricsResult(0, 0)

    bounded_collector = MetricsCollector(
        flush_fn=_slow_flush,
        flush_interval_seconds=60.0,
        now_fn=lambda: current_time,
    )
    bounded_collector.start()
    bounded_collector.increment(server_id=111, metric_key="cmd.slash.time.ok", user_type=MetricUserType.REGULAR)

    # Make worker_task slow to exit when stop_event is set so it consumes almost the entire budget
    async def _slow_worker() -> None:
        try:
            await asyncio.sleep(10.0)
        except asyncio.CancelledError:
            await asyncio.sleep(0.04)
            raise

    assert bounded_collector._worker_task is not None
    bounded_collector._worker_task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await bounded_collector._worker_task
    bounded_collector._worker_task = asyncio.create_task(_slow_worker())
    await asyncio.sleep(0)

    loop = asyncio.get_running_loop()
    started = loop.time()
    await bounded_collector.aclose(drain_timeout=0.05)
    elapsed = loop.time() - started
    assert elapsed < 0.15
    assert flush_called is False or elapsed < 0.15


async def test_collector_drops_counters_but_requeues_actors_on_commit_ambiguous_flush_error(monkeypatch):
    from contextlib import asynccontextmanager
    from unittest.mock import MagicMock

    from data import client
    from data.common import retry
    from data.metrics import executors
    from data.metrics.mutations import flush_usage_metrics

    monkeypatch.setattr(retry, "DEFAULT_DB_RETRY_INITIAL_WAIT_SECONDS", 0.0)
    monkeypatch.setattr(retry, "DEFAULT_DB_RETRY_MAX_WAIT_SECONDS", 0.0)
    monkeypatch.setattr(retry, "DEFAULT_DB_RETRY_JITTER_SECONDS", 0.0)

    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    phase = "body"

    @asynccontextmanager
    async def flaky_tx():
        if phase == "pre_commit":
            raise ConnectionResetError("pre-commit connect failure")
        yield MagicMock()
        if phase == "commit_ambiguous":
            raise ConnectionResetError("commit ack dropped after server write")

    monkeypatch.setattr(client, "get_transaction", flaky_tx)
    upsert_counters_mock = AsyncMock(side_effect=lambda *, session, rows, curr_time: len(rows))
    upsert_actors_mock = AsyncMock(side_effect=lambda *, session, rows: len(rows))
    monkeypatch.setattr(executors, "upsert_daily_counter_rows", upsert_counters_mock)
    monkeypatch.setattr(executors, "upsert_daily_actor_rows", upsert_actors_mock)

    collector = MetricsCollector(
        flush_fn=lambda counters, actors, curr_time: flush_usage_metrics(
            counters=counters,
            actors=actors,
            curr_time=curr_time,
        ),
        now_fn=lambda: t0,
    )

    # 1. Pre-commit failure re-queues both counters and actors
    phase = "pre_commit"
    collector.increment(server_id=111, metric_key="cmd.slash.time.ok", user_type=MetricUserType.REGULAR)
    collector.record_actor(server_id=111, user_id=222, user_type=MetricActorType.REGULAR)
    await collector.flush_once()
    assert collector.buffered_counter_count == 1
    assert collector.buffered_actor_count == 1

    # 2. Commit-ambiguous failure drops additive counters (no double-count) while re-queuing idempotent actors
    phase = "commit_ambiguous"
    await collector.flush_once()
    assert collector.buffered_counter_count == 0
    assert collector.buffered_actor_count == 1

    # 3. Subsequent healthy flush persists the preserved actor row
    phase = "ok"
    res = await collector.flush_once()
    assert res == FlushUsageMetricsResult(counters_upserted=0, actors_upserted=1)
    assert collector.buffered_actor_count == 0


async def test_collector_passive_only_buffering_caps_and_active_piggyback():
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    flush_mock = AsyncMock(return_value=FlushUsageMetricsResult(counters_upserted=2, actors_upserted=0))
    collector = MetricsCollector(flush_fn=flush_mock, now_fn=lambda: t0)

    # Recording only passive counters leaves has_active_activity=False and skips only_if_active flushes.
    collector.increment(
        server_id=111,
        metric_key=MetricName.REACTION_FAST_PATH_DROPPED,
        user_type=MetricUserType.SYSTEM,
    )
    collector.increment(
        server_id=111,
        metric_key=MetricName.CACHE_SERVER_CONFIG_HIT,
        user_type=MetricUserType.SYSTEM,
    )
    assert collector.buffered_counter_count == 2
    assert collector.has_active_activity is False

    skipped = await collector.flush_once(only_if_active=True)
    assert skipped == FlushUsageMetricsResult(0, 0)
    assert collector.buffered_counter_count == 2
    flush_mock.assert_not_awaited()

    # Unconditional flush_once() still persists accumulated passive counters.
    flushed_passive = await collector.flush_once()
    assert flushed_passive == FlushUsageMetricsResult(2, 0)
    assert collector.buffered_counter_count == 0
    assert collector.has_active_activity is False
    assert flush_mock.await_count == 1

    # Buffer passive metrics, then trigger active counter -> only_if_active flushes both together.
    collector.increment(
        server_id=111,
        metric_key=MetricName.REACTION_FAST_PATH_DROPPED,
        user_type=MetricUserType.SYSTEM,
    )
    assert collector.has_active_activity is False
    collector.increment(
        server_id=111,
        metric_key="cmd.slash.time.ok",
        user_type=MetricUserType.REGULAR,
    )
    assert collector.has_active_activity is True
    await collector.flush_once(only_if_active=True)
    assert flush_mock.await_count == 2
    assert flush_mock.await_args is not None
    last_counters, _, _ = flush_mock.await_args.args
    assert {c.metric_key for c in last_counters} == {
        MetricName.REACTION_FAST_PATH_DROPPED.value,
        "cmd.slash.time.ok",
    }
    assert collector.has_active_activity is False

    # Recording an actor also marks active activity and aclose() drains passive-only metrics.
    collector.record_actor(server_id=111, user_id=222, user_type=MetricActorType.REGULAR)
    assert collector.has_active_activity is True
    await collector.flush_once(only_if_active=True)
    assert flush_mock.await_count == 3
    assert collector.has_active_activity is False

    collector.increment(
        server_id=111,
        metric_key=MetricName.CACHE_AVATAR_HIT,
        user_type=MetricUserType.SYSTEM,
    )
    assert collector.has_active_activity is False
    await collector.aclose()
    assert flush_mock.await_count == 4
    assert collector.buffered_counter_count == 0

    # Dropped active counters/actors at buffer capacity must not flip has_active_activity to True.
    capped = MetricsCollector(
        flush_fn=flush_mock,
        max_buffered_counters=1,
        max_buffered_actors=1,
        now_fn=lambda: t0,
    )
    capped.increment(server_id=111, metric_key=MetricName.REACTION_FAST_PATH_DROPPED, user_type=MetricUserType.SYSTEM)
    capped.increment(server_id=111, metric_key="cmd.slash.time.ok", user_type=MetricUserType.REGULAR)  # dropped
    assert capped.buffered_counter_count == 1
    assert capped.has_active_activity is False

    capped.record_actor(server_id=111, user_id=1, user_type=MetricActorType.REGULAR)
    await capped.flush_once(only_if_active=True)
    assert capped.has_active_activity is False


async def test_collector_requeue_restores_has_active_activity_accurately(monkeypatch):
    from contextlib import asynccontextmanager
    from unittest.mock import MagicMock

    from data import client
    from data.common import retry
    from data.metrics import executors
    from data.metrics.mutations import flush_usage_metrics

    monkeypatch.setattr(retry, "DEFAULT_DB_RETRY_INITIAL_WAIT_SECONDS", 0.0)
    monkeypatch.setattr(retry, "DEFAULT_DB_RETRY_MAX_WAIT_SECONDS", 0.0)
    monkeypatch.setattr(retry, "DEFAULT_DB_RETRY_JITTER_SECONDS", 0.0)

    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    phase = "pre_commit"

    @asynccontextmanager
    async def flaky_tx():
        if phase == "pre_commit":
            raise ConnectionResetError("pre-commit failure")
        yield MagicMock()
        if phase == "commit_ambiguous":
            raise ConnectionResetError("commit ack dropped")

    monkeypatch.setattr(client, "get_transaction", flaky_tx)
    monkeypatch.setattr(
        executors, "upsert_daily_counter_rows", AsyncMock(side_effect=lambda *, session, rows, curr_time: len(rows))
    )
    monkeypatch.setattr(executors, "upsert_daily_actor_rows", AsyncMock(side_effect=lambda *, session, rows: len(rows)))

    collector = MetricsCollector(
        flush_fn=lambda counters, actors, curr_time: flush_usage_metrics(
            counters=counters,
            actors=actors,
            curr_time=curr_time,
        ),
        now_fn=lambda: t0,
    )

    # 1. Pre-commit error on passive-only batch keeps has_active_activity=False.
    collector.increment(server_id=111, metric_key=MetricName.CACHE_SERVER_CONFIG_HIT, user_type=MetricUserType.SYSTEM)
    await collector.flush_once()
    assert collector.buffered_counter_count == 1
    assert collector.has_active_activity is False

    # 2. Pre-commit error on active batch restores has_active_activity=True.
    collector.increment(server_id=111, metric_key="cmd.slash.time.ok", user_type=MetricUserType.REGULAR)
    await collector.flush_once()
    assert collector.buffered_counter_count == 2
    assert collector.has_active_activity is True

    # 3. Commit-ambiguous error with no actors drops counters -> has_active_activity=False.
    phase = "commit_ambiguous"
    await collector.flush_once()
    assert collector.buffered_counter_count == 0
    assert collector.buffered_actor_count == 0
    assert collector.has_active_activity is False

    # 4. Commit-ambiguous error with an actor re-queues actor -> has_active_activity=True.
    collector.record_actor(server_id=111, user_id=222, user_type=MetricActorType.REGULAR)
    await collector.flush_once()
    assert collector.buffered_actor_count == 1
    assert collector.has_active_activity is True


async def test_worker_loop_skips_passive_ticks_and_piggybacks_on_snapshot_and_active_events():
    now_holder = [datetime(2026, 12, 9, 23, 59, 0, tzinfo=UTC)]
    flushed_batches: list[list[str]] = []
    snapshot_days: list[date] = []
    midnight_flushed = asyncio.Event()
    active_flushed = asyncio.Event()

    async def _flush(counters, actors, curr_time):
        del curr_time
        flushed_batches.append([c.metric_key for c in counters])
        if len(flushed_batches) == 1:
            midnight_flushed.set()
        elif len(flushed_batches) == 2:
            active_flushed.set()
        return FlushUsageMetricsResult(len(counters), len(actors))

    async def _snapshot(day: date, curr_time: datetime) -> int:
        del curr_time
        snapshot_days.append(day)
        return 1

    collector = MetricsCollector(
        flush_fn=_flush,
        snapshot_fn=_snapshot,
        flush_interval_seconds=0.01,
        snapshot_interval_seconds=3600.0,
        now_fn=lambda: now_holder[0],
    )
    # Seed passive metric before starting; startup snapshot already runs on day 1 unless marked done.
    collector._last_snapshot_day = date(2026, 12, 9)
    collector.increment(
        server_id=111,
        metric_key=MetricName.REACTION_FAST_PATH_DROPPED,
        user_type=MetricUserType.SYSTEM,
    )
    collector.start()
    await asyncio.sleep(0.04)

    # Periodic ticks must NOT flush passive-only metrics when no snapshot ran.
    assert flushed_batches == []
    assert collector.buffered_counter_count == 1

    # Roll over UTC midnight: capture_snapshot_if_due() runs and piggybacks an unconditional flush.
    now_holder[0] = datetime(2026, 12, 10, 0, 1, 0, tzinfo=UTC)
    await asyncio.wait_for(midnight_flushed.wait(), timeout=1.0)
    assert snapshot_days == [date(2026, 12, 10)]
    assert flushed_batches == [[MetricName.REACTION_FAST_PATH_DROPPED.value]]
    assert collector.buffered_counter_count == 0

    # Passive metric recorded after snapshot stays buffered on idle ticks.
    collector.increment(
        server_id=111,
        metric_key=MetricName.CACHE_SERVER_CONFIG_HIT,
        user_type=MetricUserType.SYSTEM,
    )
    await asyncio.sleep(0.03)
    assert len(flushed_batches) == 1

    # Recording an active metric flushes both active and buffered passive metrics on the next tick.
    collector.increment(
        server_id=111,
        metric_key="cmd.slash.time.ok",
        user_type=MetricUserType.REGULAR,
    )
    await asyncio.wait_for(active_flushed.wait(), timeout=1.0)
    assert set(flushed_batches[1]) == {MetricName.CACHE_SERVER_CONFIG_HIT.value, "cmd.slash.time.ok"}
    await collector.aclose()


async def test_capture_snapshot_if_due_drains_passive_metrics_independently_without_double_flushing():
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    ready = False
    flushed_batches: list[list[str]] = []

    async def _flush(counters, actors, curr_time):
        del curr_time
        flushed_batches.append([c.metric_key for c in counters])
        return FlushUsageMetricsResult(len(counters), len(actors))

    async def _snapshot(day: date, curr_time: datetime) -> int | None:
        del day, curr_time
        return 2 if ready else None

    collector = MetricsCollector(
        flush_fn=_flush,
        snapshot_fn=_snapshot,
        flush_interval_seconds=0.01,
        snapshot_interval_seconds=3600.0,
        now_fn=lambda: t0,
    )

    # 1. When snapshot returns None (not ready), passive counters remain buffered and are not flushed.
    collector.increment(
        server_id=111,
        metric_key=MetricName.REACTION_FAST_PATH_DROPPED,
        user_type=MetricUserType.SYSTEM,
    )
    assert await collector.capture_snapshot_if_due() is False
    assert flushed_batches == []
    assert collector.buffered_counter_count == 1

    # 2. Independent capture_snapshot_if_due() (like GrouchiBot.on_ready) drains buffered passive counters.
    ready = True
    assert await collector.capture_snapshot_if_due() is True
    assert flushed_batches == [[MetricName.REACTION_FAST_PATH_DROPPED.value]]
    assert collector.buffered_counter_count == 0

    # 3. Subsequent skipped capture_snapshot_if_due() for the same UTC day does NOT flush passive counters.
    collector.increment(
        server_id=111,
        metric_key=MetricName.CACHE_SERVER_CONFIG_HIT,
        user_type=MetricUserType.SYSTEM,
    )
    assert await collector.capture_snapshot_if_due() is False
    assert len(flushed_batches) == 1
    assert collector.buffered_counter_count == 1

    # 4. Starting the worker loop afterward neither re-captures nor flushes the passive counter on idle ticks.
    collector.start()
    await asyncio.sleep(0.03)
    assert len(flushed_batches) == 1
    assert collector.buffered_counter_count == 1

    await collector.aclose()
    assert flushed_batches == [
        [MetricName.REACTION_FAST_PATH_DROPPED.value],
        [MetricName.CACHE_SERVER_CONFIG_HIT.value],
    ]


async def test_collector_ignores_non_int_inputs_without_poisoning_flush_batch():
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    validated_batches: list[FlushUsageMetricsInput] = []

    async def _validating_flush(counters, actors, curr_time):
        validated = FlushUsageMetricsInput(counters=tuple(counters), actors=tuple(actors), curr_time=curr_time)
        validated_batches.append(validated)
        return FlushUsageMetricsResult(len(validated.counters), len(validated.actors))

    collector = MetricsCollector(flush_fn=_validating_flush, now_fn=lambda: t0)
    collector.increment(server_id=111, metric_key="cmd.slash.time.ok", user_type=MetricUserType.REGULAR, delta=1)
    collector.record_actor(server_id=111, user_id=222, user_type=MetricActorType.REGULAR)

    # Non-int values (floats, nan, inf, strings, bools, None) must be ignored rather than raising or poisoning flush.
    invalid_values: tuple[Any, ...] = (1.5, 1.0, float("nan"), float("inf"), "111", True, False, None)
    for bad in invalid_values:
        collector.increment(server_id=bad, metric_key="cmd.slash.bad.server", user_type=MetricUserType.REGULAR)
        collector.increment(
            server_id=111, metric_key="cmd.slash.bad.delta", user_type=MetricUserType.REGULAR, delta=bad
        )
        collector.record_actor(server_id=bad, user_id=333, user_type=MetricActorType.REGULAR)
        collector.record_actor(server_id=111, user_id=bad, user_type=MetricActorType.REGULAR)

    assert collector.buffered_counter_count == 1
    assert collector.buffered_actor_count == 1

    result = await collector.flush_once()
    assert result == FlushUsageMetricsResult(1, 1)
    assert len(validated_batches) == 1
    assert collector.buffered_counter_count == 0
    assert collector.buffered_actor_count == 0
