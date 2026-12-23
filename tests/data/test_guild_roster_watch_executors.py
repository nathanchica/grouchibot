from datetime import UTC, date, datetime
from unittest.mock import AsyncMock, MagicMock

from sqlalchemy.ext.asyncio import AsyncSession

from data.guild_roster_watch.executors import (
    delete_guild_roster_watch_config_row,
    delete_watched_guild_row,
    insert_guild_roster_watch_post_row,
    insert_watched_guild_row,
    lock_guild_roster_watch_for_update,
    select_active_guild_roster_watch_configs,
    select_guild_roster_watch_config,
    select_guild_roster_watch_post_server_ids,
    upsert_guild_roster_watch_config_row,
)
from data.guild_roster_watch.models import (
    GuildRosterWatchPostRecord,
    ServerGuildRosterWatchConfig,
    ServerGuildRosterWatchGuild,
)
from tests.data.helpers import compile_pg
from utils.types import UNSET


def _mock_session() -> MagicMock:
    session = MagicMock(spec=AsyncSession)
    session.scalar = AsyncMock()
    session.scalars = AsyncMock()
    session.execute = AsyncMock()
    session.expunge = MagicMock()
    return session


async def test_select_guild_roster_watch_config_and_active_configs():
    session = _mock_session()
    expected = ServerGuildRosterWatchConfig(server_id=111, channel_id=555, guilds=[])
    session.scalar.return_value = expected

    assert await select_guild_roster_watch_config(session=session, server_id=111) is expected
    stmt = session.scalar.await_args.args[0]
    sql, params = compile_pg(stmt)
    assert "FROM server_guild_roster_watch_configs WHERE server_guild_roster_watch_configs.server_id =" in sql
    assert list(params.values()) == [111]
    assert stmt._execution_options.get("populate_existing") is True

    scalars_result = MagicMock()
    scalars_result.all.return_value = [expected]
    session.scalars.return_value = scalars_result

    assert await select_active_guild_roster_watch_configs(session=session) == [expected]
    active_stmt = session.scalars.await_args.args[0]
    active_sql, active_params = compile_pg(active_stmt)
    assert "server_guild_roster_watch_configs.channel_id IS NOT NULL" in active_sql
    assert "EXISTS (SELECT 1 FROM server_guild_roster_watch_guilds" in active_sql
    assert active_sql.endswith("ORDER BY server_guild_roster_watch_configs.server_id ASC")
    assert active_params == {}


async def test_lock_and_upsert_guild_roster_watch_config_row():
    curr_time = datetime(2026, 12, 22, 12, 0, 0, tzinfo=UTC)
    session = _mock_session()

    await lock_guild_roster_watch_for_update(session=session, server_id=111)
    lock_sql, _ = compile_pg(session.execute.await_args.args[0])
    assert "pg_advisory_xact_lock" in lock_sql

    session.execute.reset_mock()
    saved = ServerGuildRosterWatchConfig(server_id=111, guilds=[])
    result_mock = MagicMock()
    result_mock.scalar_one.return_value = saved
    session.execute.return_value = result_mock

    assert await upsert_guild_roster_watch_config_row(session=session, server_id=111, curr_time=curr_time) is saved
    stmt_default = session.execute.await_args.args[0]
    sql_unset, _ = compile_pg(stmt_default)
    assert "channel_id" not in sql_unset.split("RETURNING")[0]
    assert "ON CONFLICT (server_id) DO UPDATE SET updated_at = excluded.updated_at" in sql_unset
    assert len(stmt_default._with_options) == 1

    session.execute.reset_mock()
    await upsert_guild_roster_watch_config_row(
        session=session,
        server_id=111,
        curr_time=curr_time,
        load_guilds=False,
    )
    assert len(session.execute.await_args.args[0]._with_options) == 0

    session.execute.reset_mock()
    await upsert_guild_roster_watch_config_row(
        session=session,
        server_id=111,
        curr_time=curr_time,
        channel_id=555,
    )
    sql_set, params_set = compile_pg(session.execute.await_args.args[0])
    assert "channel_id = excluded.channel_id" in sql_set
    assert params_set["channel_id"] == 555

    session.execute.reset_mock()
    await upsert_guild_roster_watch_config_row(
        session=session,
        server_id=111,
        curr_time=curr_time,
        channel_id=None,
    )
    sql_clear, params_clear = compile_pg(session.execute.await_args.args[0])
    assert "channel_id = excluded.channel_id" in sql_clear
    assert params_clear["channel_id"] is None

    session.execute.reset_mock()
    await upsert_guild_roster_watch_config_row(
        session=session,
        server_id=111,
        curr_time=curr_time,
        channel_id=UNSET,
    )
    sql_explicit_unset, _ = compile_pg(session.execute.await_args.args[0])
    assert "channel_id" not in sql_explicit_unset.split("RETURNING")[0]


async def test_insert_and_delete_watched_guild_row():
    curr_time = datetime(2026, 12, 22, 12, 0, 0, tzinfo=UTC)
    session = _mock_session()
    row = ServerGuildRosterWatchGuild(
        server_id=111,
        world="windia",
        normalized_guild_name="chanei",
        guild_name="ChaneI",
        baseline_snapshot_id=7,
        created_at=curr_time,
    )
    insert_result = MagicMock()
    insert_result.scalar_one.return_value = row
    session.execute.return_value = insert_result

    inserted = await insert_watched_guild_row(
        session=session,
        server_id=111,
        world="windia",
        normalized_guild_name="chanei",
        guild_name="ChaneI",
        baseline_snapshot_id=7,
        curr_time=curr_time,
    )
    assert inserted is row
    ins_sql, ins_params = compile_pg(session.execute.await_args.args[0])
    assert "INSERT INTO server_guild_roster_watch_guilds" in ins_sql
    assert ins_params["baseline_snapshot_id"] == 7

    session.execute.reset_mock()
    missing_res = MagicMock()
    missing_res.one_or_none.return_value = None
    session.execute.return_value = missing_res
    assert (
        await delete_watched_guild_row(
            session=session,
            server_id=111,
            world="windia",
            normalized_guild_name="missing",
        )
        is None
    )

    session.execute.reset_mock()
    found_mapping = MagicMock()
    found_mapping._mapping = {
        "server_id": 111,
        "world": "windia",
        "normalized_guild_name": "chanei",
        "guild_name": "ChaneI",
        "sort_order": 1,
        "baseline_snapshot_id": 7,
        "created_at": curr_time,
    }
    found_res = MagicMock()
    found_res.one_or_none.return_value = found_mapping
    session.execute.return_value = found_res
    deleted = await delete_watched_guild_row(
        session=session,
        server_id=111,
        world="windia",
        normalized_guild_name="chanei",
    )
    assert deleted is not None
    assert deleted.guild_name == "ChaneI"


async def test_delete_guild_roster_watch_config_row_and_posts():
    session = _mock_session()
    session.scalar.return_value = None
    assert await delete_guild_roster_watch_config_row(session=session, server_id=111) is None

    events: list[str] = []
    existing = ServerGuildRosterWatchConfig(
        server_id=111,
        channel_id=555,
        guilds=[
            ServerGuildRosterWatchGuild(
                server_id=111,
                world="windia",
                normalized_guild_name="chanei",
                guild_name="ChaneI",
                baseline_snapshot_id=7,
            )
        ],
    )
    session.scalar.return_value = existing
    session.expunge.side_effect = lambda obj: events.append(f"expunge:{obj.server_id}")

    async def _record_exec(_stmt: object) -> MagicMock:
        events.append("delete")
        return MagicMock()

    session.execute.side_effect = _record_exec
    deleted = await delete_guild_roster_watch_config_row(session=session, server_id=111)
    assert deleted is existing
    assert events == ["expunge:111", "delete"]

    scalars_res = MagicMock()
    scalars_res.all.return_value = [111, 222]
    session.scalars.return_value = scalars_res
    utc_day = date(2026, 12, 22)
    assert await select_guild_roster_watch_post_server_ids(session=session, utc_day=utc_day) == {111, 222}

    posted_at = datetime(2026, 12, 22, 0, 5, 0, tzinfo=UTC)
    post = GuildRosterWatchPostRecord(
        server_id=111,
        utc_day=utc_day,
        departed_count=2,
        missing_guild_count=1,
        posted_at=posted_at,
    )
    session.scalar.return_value = post
    assert (
        await insert_guild_roster_watch_post_row(
            session=session,
            server_id=111,
            utc_day=utc_day,
            departed_count=2,
            missing_guild_count=1,
            posted_at=posted_at,
        )
        is post
    )
    post_sql, post_params = compile_pg(session.scalar.await_args.args[0])
    assert "ON CONFLICT (server_id, utc_day) DO NOTHING" in post_sql
    assert post_params["departed_count"] == 2
    assert post_params["missing_guild_count"] == 1
