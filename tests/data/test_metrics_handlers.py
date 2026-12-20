from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError

from data import client
from data.metrics import executors
from data.metrics.constants import MetricActorType, MetricUserType
from data.metrics.mutations import flush_usage_metrics, record_daily_guild_snapshots
from data.metrics.queries import (
    get_domain_usage_totals,
    get_usage_actor_days,
    get_usage_actors,
    get_usage_counter_totals,
    get_usage_counters,
    get_usage_snapshots,
)
from data.metrics.types import (
    ActorActivityInput,
    ActorDayRecord,
    CounterIncrementInput,
    DomainUsageTotals,
    GuildSnapshotInput,
)
from tests.data.helpers import await_kwargs


@pytest.fixture(autouse=True)
def _fake_db_sessions(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[bool]]:
    tx_idempotency_calls: list[bool] = []
    fake_session = MagicMock()

    @asynccontextmanager
    async def _fake_session_ctx() -> AsyncIterator[MagicMock]:
        yield fake_session

    async def _fake_run_transaction(operation, *, idempotent: bool = False, **_kwargs):
        tx_idempotency_calls.append(idempotent)
        return await operation(fake_session)

    monkeypatch.setattr(client, "get_session", _fake_session_ctx)
    monkeypatch.setattr(client, "get_transaction", _fake_session_ctx)
    monkeypatch.setattr("data.metrics.mutation_handlers.run_transaction", _fake_run_transaction)
    yield tx_idempotency_calls


async def test_flush_usage_metrics_merges_duplicates_skips_empty_and_uses_non_idempotent_tx(
    monkeypatch: pytest.MonkeyPatch,
    _fake_db_sessions: list[bool],
):
    curr_time = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)
    day = date(2026, 12, 9)

    upsert_counters_mock = AsyncMock(return_value=1)
    upsert_actors_mock = AsyncMock(return_value=1)
    monkeypatch.setattr(executors, "upsert_daily_counter_rows", upsert_counters_mock)
    monkeypatch.setattr(executors, "upsert_daily_actor_rows", upsert_actors_mock)

    empty_res = await flush_usage_metrics(counters=[], actors=[], curr_time=curr_time)
    assert empty_res.counters_upserted == 0
    assert empty_res.actors_upserted == 0
    assert _fake_db_sessions == []
    upsert_counters_mock.assert_not_awaited()

    res = await flush_usage_metrics(
        counters=[
            CounterIncrementInput(
                day=day,
                server_id=111,
                metric_key="cmd.slash.time.ok",
                user_type=MetricUserType.REGULAR,
                delta=2,
            ),
            CounterIncrementInput(
                day=day,
                server_id=111,
                metric_key="cmd.slash.time.ok",
                user_type=MetricUserType.REGULAR,
                delta=3,
            ),
        ],
        actors=[
            ActorActivityInput(
                day=day,
                server_id=111,
                user_id=222,
                user_type=MetricActorType.REGULAR,
                seen_at=curr_time - timedelta(seconds=10),
            ),
            ActorActivityInput(
                day=day,
                server_id=111,
                user_id=222,
                user_type=MetricActorType.ADMIN,
                seen_at=curr_time,
            ),
        ],
        curr_time=curr_time,
    )
    assert res.counters_upserted == 1
    assert res.actors_upserted == 1
    assert _fake_db_sessions == [False]

    merged_counters = await_kwargs(upsert_counters_mock)["rows"]
    assert len(merged_counters) == 1
    assert merged_counters[0].delta == 5

    merged_actors = await_kwargs(upsert_actors_mock)["rows"]
    assert len(merged_actors) == 1
    assert merged_actors[0].user_type is MetricActorType.ADMIN
    assert merged_actors[0].seen_at == curr_time


async def test_flush_and_snapshot_validation_and_idempotency(
    monkeypatch: pytest.MonkeyPatch,
    _fake_db_sessions: list[bool],
):
    curr_time = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)
    day = date(2026, 12, 9)

    invalid_day: Any = curr_time
    with pytest.raises(ValidationError):
        await flush_usage_metrics(
            counters=[
                CounterIncrementInput(
                    day=invalid_day,
                    server_id=111,
                    metric_key="cmd.slash.time.ok",
                    user_type=MetricUserType.REGULAR,
                    delta=1,
                )
            ],
            actors=[],
            curr_time=curr_time,
        )

    with pytest.raises(ValidationError):
        await flush_usage_metrics(
            counters=[
                CounterIncrementInput(
                    day=day,
                    server_id=111,
                    metric_key="bad key with spaces!",
                    user_type=MetricUserType.REGULAR,
                    delta=1,
                )
            ],
            actors=[],
            curr_time=curr_time,
        )

    snapshot_mock = AsyncMock(return_value=1)
    monkeypatch.setattr(executors, "upsert_daily_snapshot_rows", snapshot_mock)
    assert await record_daily_guild_snapshots(day=day, guilds=[], curr_time=curr_time) == 0
    assert (
        await record_daily_guild_snapshots(
            day=day,
            guilds=[
                GuildSnapshotInput(server_id=111, member_count=10),
                GuildSnapshotInput(server_id=111, member_count=15),
            ],
            curr_time=curr_time,
        )
        == 1
    )
    assert _fake_db_sessions == [True]
    assert await_kwargs(snapshot_mock)["guilds"] == [GuildSnapshotInput(server_id=111, member_count=15)]


async def test_query_handlers_validate_ranges_and_delegate(monkeypatch: pytest.MonkeyPatch):
    start_day = date(2026, 12, 1)
    end_day = date(2026, 12, 9)
    curr_time = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)

    monkeypatch.setattr(executors, "select_usage_counters", AsyncMock(return_value=[]))
    monkeypatch.setattr(executors, "select_usage_actors", AsyncMock(return_value=[]))
    monkeypatch.setattr(executors, "select_usage_snapshots", AsyncMock(return_value=[]))
    domain_mock = AsyncMock(
        return_value=DomainUsageTotals(
            fame_transactions_by_source=(),
            unique_fame_givers=0,
            unique_fame_receivers=0,
            fame_messages_created=0,
            avg_fame_message_joins=0.0,
            active_parties_by_category=(),
            active_party_members=0,
        )
    )
    monkeypatch.setattr(executors, "select_domain_usage_totals", domain_mock)

    assert await get_usage_counters(start_day=start_day, end_day=end_day, server_id=0) == []
    assert await get_usage_actors(start_day=start_day, end_day=end_day, server_id=111) == []
    assert await get_usage_snapshots(start_day=start_day, end_day=end_day) == []
    assert (
        await get_domain_usage_totals(
            start_time=curr_time - timedelta(days=1),
            end_time=curr_time,
            curr_time=curr_time,
        )
    ).unique_fame_givers == 0

    with pytest.raises(ValidationError):
        await get_usage_counters(start_day=end_day, end_day=start_day)

    with pytest.raises(ValidationError):
        await get_usage_actors(start_day=end_day, end_day=start_day)

    with pytest.raises(ValidationError):
        await get_usage_snapshots(start_day=end_day, end_day=start_day)

    with pytest.raises(ValidationError):
        await get_domain_usage_totals(
            start_time=curr_time, end_time=curr_time - timedelta(hours=1), curr_time=curr_time
        )


async def test_flush_preserves_earliest_first_seen_at_and_normalizes_metric_prefix(
    monkeypatch: pytest.MonkeyPatch,
):
    t_early = datetime(2026, 12, 9, 1, 0, 0, tzinfo=UTC)
    t_mid = datetime(2026, 12, 9, 6, 0, 0, tzinfo=UTC)
    t_late = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    day = date(2026, 12, 9)

    upsert_counters_mock = AsyncMock(return_value=0)
    upsert_actors_mock = AsyncMock(return_value=1)
    monkeypatch.setattr(executors, "upsert_daily_counter_rows", upsert_counters_mock)
    monkeypatch.setattr(executors, "upsert_daily_actor_rows", upsert_actors_mock)

    await flush_usage_metrics(
        counters=[],
        actors=[
            ActorActivityInput(
                day=day,
                server_id=111,
                user_id=222,
                user_type=MetricActorType.REGULAR,
                seen_at=t_late,
                first_seen_at=t_mid,
            ),
            ActorActivityInput(
                day=day,
                server_id=111,
                user_id=222,
                user_type=MetricActorType.ADMIN,
                seen_at=t_mid,
                first_seen_at=t_early,
            ),
        ],
        curr_time=t_late,
    )
    merged_actors = await_kwargs(upsert_actors_mock)["rows"]
    assert len(merged_actors) == 1
    assert merged_actors[0].first_seen_at == t_early
    assert merged_actors[0].seen_at == t_late

    with pytest.raises(ValidationError):
        await flush_usage_metrics(
            counters=[],
            actors=[
                ActorActivityInput(
                    day=day,
                    server_id=111,
                    user_id=222,
                    user_type=MetricActorType.REGULAR,
                    seen_at=t_early,
                    first_seen_at=t_late,
                )
            ],
            curr_time=t_late,
        )

    select_counters_mock = AsyncMock(return_value=[])
    monkeypatch.setattr(executors, "select_usage_counters", select_counters_mock)
    await get_usage_counters(start_day=day, end_day=day, metric_prefix="  CMD.SLASH.  ")
    assert await_kwargs(select_counters_mock)["metric_prefix"] == "cmd.slash."

    totals_mock = AsyncMock(return_value={"cmd.slash.time.ok": 3})
    actor_days_mock = AsyncMock(return_value=[ActorDayRecord(day=day, user_id=222, user_type=MetricActorType.REGULAR)])
    monkeypatch.setattr(executors, "select_usage_counter_totals", totals_mock)
    monkeypatch.setattr(executors, "select_usage_actor_days", actor_days_mock)
    assert await get_usage_counter_totals(
        start_day=day,
        end_day=day,
        exclude_user_type=MetricUserType.SYSTEM,
        metric_prefix="CMD.",
    ) == {"cmd.slash.time.ok": 3}
    assert await_kwargs(totals_mock)["exclude_user_type"] is MetricUserType.SYSTEM
    assert await_kwargs(totals_mock)["metric_prefix"] == "cmd."
    assert len(await get_usage_actor_days(start_day=day, end_day=day, server_id=111)) == 1
    assert await_kwargs(actor_days_mock)["server_id"] == 111
