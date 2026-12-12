from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from data.common.types import UNSET
from data.config.constants import DEFAULT_EMBED_COLOR, EmbedColor, ServerConfigRoleType
from data.config.executors import (
    delete_server_config_row,
    select_server_config,
    select_server_configs,
    sync_server_config_roles,
    upsert_server_config_row,
)
from data.config.models import ServerConfig, ServerConfigRole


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


async def test_select_server_config_compiles_pg_sql_and_options():
    session = _mock_session()
    expected = ServerConfig(server_id=111, embed_color=EmbedColor.BLURPLE, roles=[])
    session.scalar.return_value = expected

    result = await select_server_config(session=session, server_id=111)
    assert result is expected

    statement = session.scalar.await_args.args[0]
    sql, params = _compile_pg(statement)
    assert "FROM server_configs WHERE server_configs.server_id =" in sql
    assert list(params.values()) == [111]
    assert statement._execution_options.get("populate_existing") is True
    assert len(statement._with_options) == 1

    session.scalar.return_value = None
    assert await select_server_config(session=session, server_id=999) is None


async def test_select_server_configs_short_circuits_empty_and_deduplicates():
    session = _mock_session()
    assert await select_server_configs(session=session, server_ids=[]) == []
    session.scalars.assert_not_awaited()

    cfg = ServerConfig(server_id=111, embed_color=EmbedColor.BLURPLE, roles=[])
    scalars_result = MagicMock()
    scalars_result.all.return_value = [cfg]
    session.scalars.return_value = scalars_result

    loaded = await select_server_configs(session=session, server_ids=[111, 222, 111])
    assert loaded == [cfg]
    statement = session.scalars.await_args.args[0]
    sql, params = _compile_pg(statement)
    assert "FROM server_configs WHERE server_configs.server_id IN" in sql
    assert list(params.values()) == [[111, 222]]
    assert statement._execution_options.get("populate_existing") is True
    assert len(statement._with_options) == 1


async def test_upsert_server_config_row_handles_unset_and_explicit_none_fields():
    now = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    session = _mock_session()
    saved_default = ServerConfig(server_id=111, embed_color=DEFAULT_EMBED_COLOR, roles=[])
    default_result = MagicMock()
    default_result.scalar_one.return_value = saved_default
    session.execute.return_value = default_result

    result = await upsert_server_config_row(session=session, server_id=111, curr_time=now)
    assert result is saved_default

    statement = session.execute.await_args.args[0]
    sql, params = _compile_pg(statement)
    assert "INSERT INTO server_configs (server_id, embed_color, updated_at, created_at)" in sql
    assert "ON CONFLICT (server_id) DO UPDATE SET updated_at = excluded.updated_at" in sql
    assert "created_at = excluded.created_at" not in sql
    assert "party_divider_role_id" not in sql.split("RETURNING")[0]
    assert "fame_emoji_id" not in sql.split("RETURNING")[0]
    assert "defame_emoji_id" not in sql.split("RETURNING")[0]
    assert params["embed_color"] == DEFAULT_EMBED_COLOR
    assert params["created_at"] == now
    assert params["updated_at"] == now
    assert statement._execution_options.get("populate_existing") is True
    assert len(statement._with_options) == 1

    session.execute.reset_mock()
    updated = ServerConfig(
        server_id=111,
        embed_color=EmbedColor.GOLD,
        party_divider_role_id=None,
        fame_emoji_id="12345",
        defame_emoji_id=None,
        roles=[],
    )
    updated_result = MagicMock()
    updated_result.scalar_one.return_value = updated
    session.execute.return_value = updated_result

    result_partial = await upsert_server_config_row(
        session=session,
        server_id=111,
        curr_time=now,
        embed_color=EmbedColor.GOLD,
        party_divider_role_id=None,
        fame_emoji_id="12345",
        defame_emoji_id=None,
    )
    assert result_partial is updated

    partial_statement = session.execute.await_args.args[0]
    sql_partial, params_partial = _compile_pg(partial_statement)
    assert "ON CONFLICT (server_id) DO UPDATE SET" in sql_partial
    for col in ("updated_at", "embed_color", "party_divider_role_id", "fame_emoji_id", "defame_emoji_id"):
        assert f"{col} = excluded.{col}" in sql_partial
    assert params_partial["embed_color"] == EmbedColor.GOLD
    assert params_partial["party_divider_role_id"] is None
    assert params_partial["fame_emoji_id"] == "12345"
    assert params_partial["defame_emoji_id"] is None


async def test_sync_server_config_roles_replaces_in_order_and_short_circuits_when_unset():
    now = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    session = _mock_session()

    await sync_server_config_roles(session=session, server_id=111, curr_time=now)
    session.execute.assert_not_awaited()

    # Only admin_role_ids provided
    await sync_server_config_roles(
        session=session,
        server_id=111,
        curr_time=now,
        admin_role_ids=[30, 10],
        blocked_role_ids=UNSET,
    )
    assert session.execute.await_count == 2
    delete_statement = session.execute.await_args_list[0].args[0]
    insert_statement = session.execute.await_args_list[1].args[0]
    del_sql, del_params = _compile_pg(delete_statement)
    ins_sql, ins_params = _compile_pg(insert_statement)
    assert "DELETE FROM server_config_roles WHERE server_config_roles.server_id =" in del_sql
    assert "server_config_roles.role_type IN" in del_sql
    assert delete_statement._execution_options.get("synchronize_session") is False
    assert list(del_params.values()) == [111, [ServerConfigRoleType.ADMIN]]
    assert "INSERT INTO server_config_roles (server_id, role_id, role_type, created_at)" in ins_sql
    assert ins_params["role_id_m0"] == 30
    assert ins_params["role_id_m1"] == 10

    # Clearing blocked_role_ids deletes without inserting
    session.execute.reset_mock()
    await sync_server_config_roles(
        session=session,
        server_id=111,
        curr_time=now,
        admin_role_ids=UNSET,
        blocked_role_ids=[],
    )
    assert session.execute.await_count == 1
    clear_statement = session.execute.await_args_list[0].args[0]
    _, clear_params = _compile_pg(clear_statement)
    assert list(clear_params.values()) == [111, [ServerConfigRoleType.BLOCKED]]

    # Updating both deletes both role types before inserting so swapping role types cannot collide
    session.execute.reset_mock()
    await sync_server_config_roles(
        session=session,
        server_id=111,
        curr_time=now,
        admin_role_ids=[20],
        blocked_role_ids=[10],
    )
    assert session.execute.await_count == 2
    both_delete_statement = session.execute.await_args_list[0].args[0]
    both_insert_statement = session.execute.await_args_list[1].args[0]
    _, both_del_params = _compile_pg(both_delete_statement)
    _, both_ins_params = _compile_pg(both_insert_statement)
    assert list(both_del_params.values()) == [111, [ServerConfigRoleType.ADMIN, ServerConfigRoleType.BLOCKED]]
    assert both_ins_params["role_id_m0"] == 20
    assert both_ins_params["role_type_m0"] == ServerConfigRoleType.ADMIN
    assert both_ins_params["role_id_m1"] == 10
    assert both_ins_params["role_type_m1"] == ServerConfigRoleType.BLOCKED


async def test_delete_server_config_row_locks_expunges_and_deletes():
    session = _mock_session()
    session.scalar.return_value = None

    assert await delete_server_config_row(session=session, server_id=111) is None
    session.expunge.assert_not_called()
    session.execute.assert_not_awaited()

    events: list[str] = []
    existing = ServerConfig(
        server_id=111,
        embed_color=EmbedColor.RED,
        roles=[ServerConfigRole(server_id=111, role_id=10, role_type=ServerConfigRoleType.ADMIN)],
    )
    session.scalar.return_value = existing
    session.expunge.side_effect = lambda obj: events.append(f"expunge:{obj.server_id}")

    async def _record_execute(statement: object) -> MagicMock:
        events.append("execute")
        return MagicMock()

    session.execute.side_effect = _record_execute

    deleted = await delete_server_config_row(session=session, server_id=111)
    assert deleted is existing
    assert deleted.admin_role_ids == [10]
    assert events == ["expunge:111", "execute"]

    select_statement = session.scalar.await_args.args[0]
    select_sql, select_params = _compile_pg(select_statement)
    assert "FROM server_configs WHERE server_configs.server_id =" in select_sql
    assert select_sql.endswith("FOR UPDATE")
    assert select_statement._execution_options.get("populate_existing") is True
    assert len(select_statement._with_options) == 1
    assert list(select_params.values()) == [111]

    delete_statement = session.execute.await_args.args[0]
    del_sql, del_params = _compile_pg(delete_statement)
    assert "DELETE FROM server_configs WHERE server_configs.server_id =" in del_sql
    assert delete_statement._execution_options.get("synchronize_session") is False
    assert list(del_params.values()) == [111]
