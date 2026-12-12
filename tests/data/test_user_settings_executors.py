from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from data.common.types import UNSET
from data.user_settings.executors import (
    delete_user_settings_row,
    lock_user_settings_for_update,
    lock_user_settings_rows_for_update,
    select_user_settings,
    upsert_user_settings_row,
)
from data.user_settings.models import UserSettings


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


async def test_select_user_settings_compiles_pg_sql_and_options():
    session = _mock_session()
    expected = UserSettings(user_id=222, timezone="America/Los_Angeles")
    session.scalar.return_value = expected

    result = await select_user_settings(session=session, user_id=222)
    assert result is expected

    statement = session.scalar.await_args.args[0]
    sql, params = _compile_pg(statement)
    assert "FROM user_settings WHERE user_settings.user_id =" in sql
    assert list(params.values()) == [222]
    assert statement._execution_options.get("populate_existing") is True

    session.scalar.return_value = None
    assert await select_user_settings(session=session, user_id=999) is None


async def test_upsert_user_settings_row_handles_unset_explicit_timezone_and_clear():
    curr_time = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    session = _mock_session()
    saved_default = UserSettings(user_id=222, timezone=None, created_at=curr_time, updated_at=curr_time)
    default_result = MagicMock()
    default_result.scalar_one.return_value = saved_default
    session.execute.return_value = default_result

    result = await upsert_user_settings_row(session=session, user_id=222, curr_time=curr_time, timezone=UNSET)
    assert result is saved_default

    statement = session.execute.await_args.args[0]
    sql, params = _compile_pg(statement)
    assert "INSERT INTO user_settings (user_id, updated_at, created_at)" in sql
    assert "ON CONFLICT (user_id) DO UPDATE SET updated_at = excluded.updated_at" in sql
    assert "created_at = excluded.created_at" not in sql
    assert "timezone" not in sql.split("RETURNING")[0]
    assert params["user_id"] == 222
    assert params["created_at"] == curr_time
    assert params["updated_at"] == curr_time
    assert statement._execution_options.get("populate_existing") is True

    # Explicit timezone value
    session.execute.reset_mock()
    saved_tz = UserSettings(user_id=222, timezone="America/Los_Angeles", created_at=curr_time, updated_at=curr_time)
    tz_result = MagicMock()
    tz_result.scalar_one.return_value = saved_tz
    session.execute.return_value = tz_result

    result_tz = await upsert_user_settings_row(
        session=session,
        user_id=222,
        curr_time=curr_time,
        timezone="America/Los_Angeles",
    )
    assert result_tz is saved_tz

    tz_statement = session.execute.await_args.args[0]
    sql_tz, params_tz = _compile_pg(tz_statement)
    assert "INSERT INTO user_settings (user_id, timezone, updated_at, created_at)" in sql_tz
    assert "ON CONFLICT (user_id) DO UPDATE SET" in sql_tz
    assert "updated_at = excluded.updated_at" in sql_tz
    assert "timezone = excluded.timezone" in sql_tz
    assert "created_at = excluded.created_at" not in sql_tz
    assert params_tz["timezone"] == "America/Los_Angeles"

    # Explicit None clears timezone
    session.execute.reset_mock()
    cleared_tz = UserSettings(user_id=222, timezone=None, created_at=curr_time, updated_at=curr_time)
    cleared_result = MagicMock()
    cleared_result.scalar_one.return_value = cleared_tz
    session.execute.return_value = cleared_result

    result_cleared = await upsert_user_settings_row(
        session=session,
        user_id=222,
        curr_time=curr_time,
        timezone=None,
    )
    assert result_cleared is cleared_tz

    cleared_statement = session.execute.await_args.args[0]
    sql_cleared, params_cleared = _compile_pg(cleared_statement)
    assert "timezone = excluded.timezone" in sql_cleared
    assert params_cleared["timezone"] is None


async def test_delete_user_settings_row_returns_deleted_or_none():
    curr_time = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    session = _mock_session()

    absent_result = MagicMock()
    absent_result.one_or_none.return_value = None
    session.execute.return_value = absent_result

    assert await delete_user_settings_row(session=session, user_id=222) is None

    present_result = MagicMock()
    present_result.one_or_none.return_value = SimpleNamespace(
        user_id=222,
        timezone="America/Los_Angeles",
        created_at=curr_time,
        updated_at=curr_time,
    )
    session.execute.return_value = present_result

    deleted = await delete_user_settings_row(session=session, user_id=222)
    assert isinstance(deleted, UserSettings)
    assert deleted.user_id == 222
    assert deleted.timezone == "America/Los_Angeles"
    assert deleted.created_at == curr_time
    assert deleted.updated_at == curr_time

    delete_statement = session.execute.await_args.args[0]
    del_sql, del_params = _compile_pg(delete_statement)
    assert "DELETE FROM user_settings WHERE user_settings.user_id =" in del_sql
    assert (
        "RETURNING user_settings.user_id, user_settings.timezone, user_settings.created_at, user_settings.updated_at"
        in del_sql
    )
    assert delete_statement._execution_options.get("synchronize_session") is False
    assert list(del_params.values()) == [222]


async def test_lock_user_settings_for_update_compiles_pg_sql_and_options():
    session = _mock_session()
    expected = UserSettings(user_id=222, timezone="America/Los_Angeles")
    session.scalar.return_value = expected

    result = await lock_user_settings_for_update(session=session, user_id=222)
    assert result is expected

    statement = session.scalar.await_args.args[0]
    sql, params = _compile_pg(statement)
    assert "FROM user_settings WHERE user_settings.user_id =" in sql
    assert sql.endswith("FOR UPDATE")
    assert list(params.values()) == [222]
    assert statement._execution_options.get("populate_existing") is True


async def test_lock_user_settings_rows_for_update_dedupes_sorts_and_short_circuits_empty():
    session = _mock_session()
    assert await lock_user_settings_rows_for_update(session=session, user_ids=[]) == []
    session.scalars.assert_not_awaited()

    scalars_result = MagicMock()
    scalars_result.all.return_value = [111, 222]
    session.scalars.return_value = scalars_result

    locked = await lock_user_settings_rows_for_update(session=session, user_ids=[222, 111, 222])
    assert locked == [111, 222]

    statement = session.scalars.await_args.args[0]
    sql, params = _compile_pg(statement)
    assert "FROM user_settings WHERE user_settings.user_id IN" in sql
    assert "ORDER BY user_settings.user_id ASC FOR UPDATE" in sql
    assert list(params.values()) == [[111, 222]]
