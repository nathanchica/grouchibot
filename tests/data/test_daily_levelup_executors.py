from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from data.common.types import UNSET
from data.daily_levelup.executors import (
    delete_daily_levelup_config_row,
    select_active_daily_levelup_configs,
    select_daily_levelup_config,
    sync_daily_levelup_roles,
    upsert_daily_levelup_config_row,
)
from data.daily_levelup.models import ServerDailyLevelupConfig, ServerDailyLevelupRole


def _compile_pg(statement: object) -> tuple[str, dict[str, object]]:
    compiled = statement.compile(dialect=postgresql.dialect())  # type: ignore[attr-defined]
    return " ".join(str(compiled).split()), dict(compiled.params)


def _mock_session() -> MagicMock:
    session = MagicMock(spec=AsyncSession)
    session.scalar = AsyncMock()
    session.scalars = AsyncMock()
    session.execute = AsyncMock()
    session.flush = AsyncMock()
    session.expunge = MagicMock()
    return session


async def test_select_daily_levelup_config_compiles_pg_sql_and_options():
    session = _mock_session()
    expected = ServerDailyLevelupConfig(server_id=111, channel_id=555, message="Gz!", roles=[])
    session.scalar.return_value = expected

    result = await select_daily_levelup_config(session=session, server_id=111)
    assert result is expected

    statement = session.scalar.await_args.args[0]
    sql, params = _compile_pg(statement)
    assert "FROM server_daily_levelup_configs WHERE server_daily_levelup_configs.server_id =" in sql
    assert list(params.values()) == [111]
    assert statement._execution_options.get("populate_existing") is True
    assert len(statement._with_options) == 1

    session.scalar.return_value = None
    assert await select_daily_levelup_config(session=session, server_id=999) is None


async def test_select_active_daily_levelup_configs_requires_channel_and_roles():
    session = _mock_session()
    cfg = ServerDailyLevelupConfig(
        server_id=111,
        channel_id=555,
        roles=[ServerDailyLevelupRole(server_id=111, role_id=10)],
    )
    scalars_result = MagicMock()
    scalars_result.all.return_value = [cfg]
    session.scalars.return_value = scalars_result

    loaded = await select_active_daily_levelup_configs(session=session)
    assert loaded == [cfg]

    statement = session.scalars.await_args.args[0]
    sql, params = _compile_pg(statement)
    assert "FROM server_daily_levelup_configs WHERE server_daily_levelup_configs.channel_id IS NOT NULL" in sql
    assert "EXISTS (SELECT 1 FROM server_daily_levelup_roles" in sql
    assert "server_daily_levelup_configs.server_id = server_daily_levelup_roles.server_id" in sql
    assert sql.endswith("ORDER BY server_daily_levelup_configs.server_id ASC")
    assert params == {}
    assert statement._execution_options.get("populate_existing") is True
    assert len(statement._with_options) == 1


async def test_upsert_daily_levelup_config_row_handles_unset_and_explicit_none_fields():
    curr_time = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)
    session = _mock_session()
    saved_empty = ServerDailyLevelupConfig(server_id=111, roles=[])
    empty_result = MagicMock()
    empty_result.scalar_one.return_value = saved_empty
    session.execute.return_value = empty_result

    result = await upsert_daily_levelup_config_row(session=session, server_id=111, curr_time=curr_time)
    assert result is saved_empty

    statement = session.execute.await_args.args[0]
    sql, params = _compile_pg(statement)
    assert "INSERT INTO server_daily_levelup_configs (server_id, updated_at, created_at)" in sql
    assert "ON CONFLICT (server_id) DO UPDATE SET updated_at = excluded.updated_at" in sql
    assert "created_at = excluded.created_at" not in sql
    assert "channel_id" not in sql.split("RETURNING")[0]
    assert "message" not in sql.split("RETURNING")[0]
    assert params["server_id"] == 111
    assert params["created_at"] == curr_time
    assert params["updated_at"] == curr_time
    assert statement._execution_options.get("populate_existing") is True
    assert len(statement._with_options) == 1

    session.execute.reset_mock()
    updated = ServerDailyLevelupConfig(server_id=111, channel_id=555, message=None, roles=[])
    updated_result = MagicMock()
    updated_result.scalar_one.return_value = updated
    session.execute.return_value = updated_result

    result_partial = await upsert_daily_levelup_config_row(
        session=session,
        server_id=111,
        curr_time=curr_time,
        channel_id=555,
        message=None,
    )
    assert result_partial is updated

    partial_statement = session.execute.await_args.args[0]
    sql_partial, params_partial = _compile_pg(partial_statement)
    assert "ON CONFLICT (server_id) DO UPDATE SET" in sql_partial
    for col in ("updated_at", "channel_id", "message"):
        assert f"{col} = excluded.{col}" in sql_partial
    assert params_partial["channel_id"] == 555
    assert params_partial["message"] is None


async def test_sync_daily_levelup_roles_replaces_in_order_and_short_circuits_when_unset():
    curr_time = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)
    session = _mock_session()

    await sync_daily_levelup_roles(session=session, server_id=111, curr_time=curr_time)
    session.execute.assert_not_awaited()

    # Replace with ordered roles
    await sync_daily_levelup_roles(
        session=session,
        server_id=111,
        curr_time=curr_time,
        allowed_role_ids=[30, 10],
    )
    assert session.execute.await_count == 2
    delete_statement = session.execute.await_args_list[0].args[0]
    insert_statement = session.execute.await_args_list[1].args[0]
    del_sql, del_params = _compile_pg(delete_statement)
    ins_sql, ins_params = _compile_pg(insert_statement)
    assert "DELETE FROM server_daily_levelup_roles WHERE server_daily_levelup_roles.server_id =" in del_sql
    assert delete_statement._execution_options.get("synchronize_session") is False
    assert list(del_params.values()) == [111]
    assert "INSERT INTO server_daily_levelup_roles (server_id, role_id, created_at)" in ins_sql
    assert ins_params["role_id_m0"] == 30
    assert ins_params["role_id_m1"] == 10

    # Clearing allowed_role_ids deletes without inserting
    session.execute.reset_mock()
    await sync_daily_levelup_roles(
        session=session,
        server_id=111,
        curr_time=curr_time,
        allowed_role_ids=[],
    )
    assert session.execute.await_count == 1
    clear_statement = session.execute.await_args_list[0].args[0]
    clear_sql, clear_params = _compile_pg(clear_statement)
    assert "DELETE FROM server_daily_levelup_roles WHERE server_daily_levelup_roles.server_id =" in clear_sql
    assert list(clear_params.values()) == [111]

    # Passing UNSET does nothing
    session.execute.reset_mock()
    await sync_daily_levelup_roles(
        session=session,
        server_id=111,
        curr_time=curr_time,
        allowed_role_ids=UNSET,
    )
    session.execute.assert_not_awaited()


async def test_delete_daily_levelup_config_row_locks_expunges_and_deletes():
    session = _mock_session()
    session.scalar.return_value = None

    assert await delete_daily_levelup_config_row(session=session, server_id=111) is None
    session.expunge.assert_not_called()
    session.execute.assert_not_awaited()

    events: list[str] = []
    existing = ServerDailyLevelupConfig(
        server_id=111,
        channel_id=555,
        message="Gz!",
        roles=[ServerDailyLevelupRole(server_id=111, role_id=10)],
    )
    session.scalar.return_value = existing
    session.expunge.side_effect = lambda obj: events.append(f"expunge:{obj.server_id}")

    async def _record_execute(statement: object) -> MagicMock:
        events.append("execute")
        return MagicMock()

    session.execute.side_effect = _record_execute

    deleted = await delete_daily_levelup_config_row(session=session, server_id=111)
    assert deleted is existing
    assert deleted.allowed_role_ids == [10]
    assert events == ["expunge:111", "execute"]

    select_statement = session.scalar.await_args.args[0]
    select_sql, select_params = _compile_pg(select_statement)
    assert "FROM server_daily_levelup_configs WHERE server_daily_levelup_configs.server_id =" in select_sql
    assert select_sql.endswith("FOR UPDATE")
    assert select_statement._execution_options.get("populate_existing") is True
    assert len(select_statement._with_options) == 1
    assert list(select_params.values()) == [111]

    delete_statement = session.execute.await_args.args[0]
    del_sql, del_params = _compile_pg(delete_statement)
    assert "DELETE FROM server_daily_levelup_configs WHERE server_daily_levelup_configs.server_id =" in del_sql
    assert delete_statement._execution_options.get("synchronize_session") is False
    assert list(del_params.values()) == [111]
