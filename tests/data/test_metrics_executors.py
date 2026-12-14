from datetime import UTC, date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from data.metrics.constants import (
    METRIC_KEY_MAX_LENGTH,
    METRIC_KEY_PATTERN,
    PASSIVE_METRIC_KEYS,
    MetricActorType,
    MetricName,
    MetricUserType,
)
from data.metrics.executors import (
    select_domain_usage_totals,
    select_usage_actor_days,
    select_usage_actors,
    select_usage_counter_totals,
    select_usage_counters,
    select_usage_snapshots,
    upsert_daily_actor_rows,
    upsert_daily_counter_rows,
    upsert_daily_snapshot_rows,
)
from data.metrics.models import UsageDailyActor, UsageDailyCounter, UsageDailySnapshot
from data.metrics.types import ActorActivityInput, ActorDayRecord, CounterIncrementInput, GuildSnapshotInput
from data.party.constants import PartyKind


def _compile_pg(statement: object) -> tuple[str, dict[str, object]]:
    compiled = statement.compile(dialect=postgresql.dialect())  # type: ignore[attr-defined]
    return " ".join(str(compiled).split()), dict(compiled.params)


def _mock_session() -> MagicMock:
    session = MagicMock(spec=AsyncSession)
    session.scalar = AsyncMock()
    session.scalars = AsyncMock()
    session.execute = AsyncMock()
    return session


async def test_upsert_daily_counter_rows_compiles_additive_on_conflict_and_handles_empty():
    curr_time = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    session = _mock_session()

    assert await upsert_daily_counter_rows(session=session, rows=[], curr_time=curr_time) == 0
    session.execute.assert_not_awaited()

    rows = [
        CounterIncrementInput(
            day=date(2026, 12, 9),
            server_id=222,
            metric_key="cmd.slash.time.ok",
            user_type=MetricUserType.REGULAR,
            delta=3,
        ),
        CounterIncrementInput(
            day=date(2026, 12, 9),
            server_id=111,
            metric_key="cmd.mention.help.ok",
            user_type=MetricUserType.ADMIN,
            delta=1,
        ),
    ]
    count = await upsert_daily_counter_rows(session=session, rows=rows, curr_time=curr_time)
    assert count == 2
    sql, _ = _compile_pg(session.execute.await_args.args[0])
    assert "INSERT INTO usage_daily_counters" in sql
    assert "ON CONFLICT (day, server_id, metric_key, user_type) DO UPDATE" in sql
    assert "usage_daily_counters.count + excluded.count" in sql


async def test_upsert_daily_actor_rows_compiles_admin_precedence_merge():
    curr_time = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    session = _mock_session()

    assert await upsert_daily_actor_rows(session=session, rows=[]) == 0
    session.execute.assert_not_awaited()

    rows = [
        ActorActivityInput(
            day=date(2026, 12, 9),
            server_id=111,
            user_id=222,
            user_type=MetricActorType.REGULAR,
            seen_at=curr_time,
        )
    ]
    assert await upsert_daily_actor_rows(session=session, rows=rows) == 1
    sql, _ = _compile_pg(session.execute.await_args.args[0])
    assert "INSERT INTO usage_daily_actors" in sql
    assert "ON CONFLICT (day, server_id, user_id) DO UPDATE" in sql
    assert "CASE WHEN" in sql
    assert "least(usage_daily_actors.first_seen_at, excluded.first_seen_at)" in sql
    assert "greatest(usage_daily_actors.last_seen_at, excluded.last_seen_at)" in sql


async def test_upsert_daily_snapshot_rows_aggregates_party_and_config_state():
    curr_time = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    day = date(2026, 12, 9)
    session = _mock_session()

    assert await upsert_daily_snapshot_rows(session=session, day=day, guilds=[], curr_time=curr_time) == 0

    party_result = MagicMock()
    party_result.all.return_value = [(111, 3)]
    member_result = MagicMock()
    member_result.all.return_value = [(111, 14)]
    config_result = MagicMock()
    config_result.all.return_value = [111]
    upsert_result = MagicMock()

    session.execute.side_effect = [party_result, member_result, upsert_result]
    session.scalars.return_value = config_result

    inserted = await upsert_daily_snapshot_rows(
        session=session,
        day=day,
        guilds=[
            GuildSnapshotInput(server_id=222, member_count=20),
            GuildSnapshotInput(server_id=111, member_count=100),
        ],
        curr_time=curr_time,
    )
    assert inserted == 2
    party_count_sql, party_count_params = _compile_pg(session.execute.await_args_list[0].args[0])
    assert "parties.party_kind =" in party_count_sql
    assert PartyKind.STANDARD in party_count_params.values()
    member_count_sql, member_count_params = _compile_pg(session.execute.await_args_list[1].args[0])
    assert "parties.party_kind =" in member_count_sql
    assert PartyKind.STANDARD in member_count_params.values()
    upsert_sql, upsert_params = _compile_pg(session.execute.await_args_list[2].args[0])
    assert "INSERT INTO usage_daily_snapshots" in upsert_sql
    assert "ON CONFLICT (day, server_id) DO UPDATE" in upsert_sql
    assert 100 in upsert_params.values()
    assert 14 in upsert_params.values()


async def test_select_usage_counters_actors_snapshots_and_domain_totals():
    start_day = date(2026, 12, 1)
    end_day = date(2026, 12, 9)
    curr_time = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    session = _mock_session()

    counter = UsageDailyCounter(
        day=end_day,
        server_id=111,
        metric_key="cmd.slash.time.ok",
        user_type=MetricUserType.REGULAR,
        count=4,
        updated_at=curr_time,
    )
    actor = UsageDailyActor(
        day=end_day,
        server_id=111,
        user_id=222,
        user_type=MetricActorType.REGULAR,
        first_seen_at=curr_time,
        last_seen_at=curr_time,
    )
    snapshot = UsageDailySnapshot(
        day=end_day,
        server_id=111,
        member_count=50,
        active_parties=2,
        active_party_members=7,
        has_custom_config=True,
        captured_at=curr_time,
    )

    counter_res = MagicMock()
    counter_res.all.return_value = [counter]
    actor_res = MagicMock()
    actor_res.all.return_value = [actor]
    snap_res = MagicMock()
    snap_res.all.return_value = [snapshot]
    session.scalars.side_effect = [counter_res, actor_res, snap_res]

    assert await select_usage_counters(
        session=session,
        start_day=start_day,
        end_day=end_day,
        server_id=111,
        user_type=MetricUserType.REGULAR,
        metric_prefix="cmd.slash.",
    ) == [counter]
    c_sql, _ = _compile_pg(session.scalars.await_args_list[0].args[0])
    assert "usage_daily_counters.server_id =" in c_sql
    assert "usage_daily_counters.user_type =" in c_sql
    assert "LIKE" in c_sql

    assert await select_usage_actors(
        session=session,
        start_day=start_day,
        end_day=end_day,
        server_id=111,
        user_type=MetricActorType.REGULAR,
    ) == [actor]
    a_sql, _ = _compile_pg(session.scalars.await_args_list[1].args[0])
    assert "usage_daily_actors.server_id =" in a_sql
    assert "usage_daily_actors.user_type =" in a_sql

    assert await select_usage_snapshots(
        session=session,
        start_day=start_day,
        end_day=end_day,
        server_id=111,
    ) == [snapshot]
    s_sql, _ = _compile_pg(session.scalars.await_args_list[2].args[0])
    assert "usage_daily_snapshots.server_id =" in s_sql

    tx_res = [(SimpleNamespace(value="fame_raise_command"), 5)]
    unique_res = MagicMock()
    unique_res.one.return_value = (3, 4)
    msg_res = MagicMock()
    msg_res.one.return_value = (2, 1.5)
    party_res = [(SimpleNamespace(value="boss"), 2)]
    session.execute.side_effect = [tx_res, unique_res, msg_res, party_res]
    session.scalar.return_value = 9

    domain_totals = await select_domain_usage_totals(
        session=session,
        start_time=datetime(2026, 12, 1, 0, 0, tzinfo=UTC),
        end_time=datetime(2026, 12, 10, 0, 0, tzinfo=UTC),
        curr_time=curr_time,
        server_id=111,
    )
    assert domain_totals.fame_transactions_by_source == (("fame_raise_command", 5),)
    assert domain_totals.unique_fame_givers == 3
    assert domain_totals.unique_fame_receivers == 4
    assert domain_totals.fame_messages_created == 2
    assert domain_totals.avg_fame_message_joins == 1.5
    assert domain_totals.active_parties_by_category == (("boss", 2),)
    assert domain_totals.active_party_members == 9
    party_cat_sql, party_cat_params = _compile_pg(session.execute.await_args_list[3].args[0])
    assert "parties.party_kind =" in party_cat_sql
    assert PartyKind.STANDARD in party_cat_params.values()
    member_totals_sql, member_totals_params = _compile_pg(session.scalar.await_args.args[0])
    assert "parties.party_kind =" in member_totals_sql
    assert PartyKind.STANDARD in member_totals_params.values()


async def test_upsert_daily_actor_rows_preserves_first_seen_at_and_chunks_large_batches():
    t_first = datetime(2026, 12, 9, 1, 0, 0, tzinfo=UTC)
    t_last = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    session = _mock_session()

    actor_rows = [
        ActorActivityInput(
            day=date(2026, 12, 9),
            server_id=111,
            user_id=222,
            user_type=MetricActorType.REGULAR,
            seen_at=t_last,
            first_seen_at=t_first,
        )
    ]
    assert await upsert_daily_actor_rows(session=session, rows=actor_rows) == 1
    _, actor_params = _compile_pg(session.execute.await_args.args[0])
    assert t_first in actor_params.values()
    assert t_last in actor_params.values()

    # Large counter and actor batches are chunked by UPSERT_BATCH_SIZE (1000)
    session.execute.reset_mock()
    large_counters = [
        CounterIncrementInput(
            day=date(2026, 12, 9),
            server_id=111,
            metric_key=f"cmd.slash.k{idx}.ok",
            user_type=MetricUserType.REGULAR,
            delta=1,
        )
        for idx in range(1005)
    ]
    assert await upsert_daily_counter_rows(session=session, rows=large_counters, curr_time=t_last) == 1005
    assert session.execute.await_count == 2

    session.execute.reset_mock()
    large_actors = [
        ActorActivityInput(
            day=date(2026, 12, 9),
            server_id=111,
            user_id=idx + 1,
            user_type=MetricActorType.REGULAR,
            seen_at=t_last,
            first_seen_at=t_first,
        )
        for idx in range(1005)
    ]
    assert await upsert_daily_actor_rows(session=session, rows=large_actors) == 1005
    assert session.execute.await_count == 2


async def test_select_usage_counter_totals_and_actor_days_compile_sql_aggregations():
    start_day = date(2026, 12, 1)
    end_day = date(2026, 12, 9)
    session = _mock_session()

    counter_agg_res = MagicMock()
    counter_agg_res.all.return_value = [("cmd.slash.time.ok", 7)]
    actor_agg_res = MagicMock()
    actor_agg_res.all.return_value = [(end_day, 222, 2), (end_day, 333, 1), (end_day, 444, 0)]
    session.execute.side_effect = [counter_agg_res, actor_agg_res]

    totals = await select_usage_counter_totals(
        session=session,
        start_day=start_day,
        end_day=end_day,
        server_id=111,
        exclude_user_type=MetricUserType.SYSTEM,
        metric_prefix="cmd.",
    )
    assert totals == {"cmd.slash.time.ok": 7}
    c_sql, _ = _compile_pg(session.execute.await_args_list[0].args[0])
    assert "sum(usage_daily_counters.count)" in c_sql
    assert "usage_daily_counters.user_type !=" in c_sql
    assert "GROUP BY usage_daily_counters.metric_key" in c_sql

    actor_days = await select_usage_actor_days(
        session=session,
        start_day=start_day,
        end_day=end_day,
        server_id=111,
    )
    assert actor_days == [
        ActorDayRecord(day=end_day, user_id=222, user_type=MetricActorType.ADMIN),
        ActorDayRecord(day=end_day, user_id=333, user_type=MetricActorType.REGULAR),
        ActorDayRecord(day=end_day, user_id=444, user_type=MetricActorType.UNKNOWN),
    ]
    a_sql, _ = _compile_pg(session.execute.await_args_list[1].args[0])
    assert "GROUP BY usage_daily_actors.day, usage_daily_actors.user_id" in a_sql


def test_rotation_metric_names_follow_key_contract_and_are_active():
    import re

    pattern = re.compile(METRIC_KEY_PATTERN)
    for key in MetricName:
        assert len(key.value) <= METRIC_KEY_MAX_LENGTH
        assert pattern.fullmatch(key.value) is not None

    expected_rotation_keys = {
        MetricName.ROTATION_CREATED,
        MetricName.ROTATION_DELETED,
        MetricName.ROTATION_STARTED,
        MetricName.ROTATION_STOPPED,
        MetricName.ROTATION_AUTO_STOPPED,
        MetricName.ROTATION_MEMBER_JOINED,
        MetricName.ROTATION_MEMBER_LEFT,
        MetricName.ROTATION_MEMBER_ADDED,
        MetricName.ROTATION_MEMBER_REMOVED,
        MetricName.ROTATION_SHIFT_CLAIMED,
        MetricName.ROTATION_SHIFT_CONFIRMED,
        MetricName.ROTATION_SHIFT_DECLINED,
        MetricName.ROTATION_SHIFT_COVER_REQUESTED,
        MetricName.ROTATION_SHIFT_AUTO_VACATED,
        MetricName.ROTATION_FILL_ESCALATED,
        MetricName.ROTATION_STICKY_REPOSTED,
    }
    assert expected_rotation_keys <= set(MetricName)
    assert expected_rotation_keys.isdisjoint(PASSIVE_METRIC_KEYS)
