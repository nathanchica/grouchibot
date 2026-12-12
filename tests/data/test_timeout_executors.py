from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from data.timeout.executors import (
    delete_expired_user_timeout_rows,
    delete_user_timeout_row,
    select_all_active_user_timeouts,
    select_server_timeouts,
    select_user_timeout,
    upsert_user_timeout_row,
)
from data.timeout.models import UserTimeout


def _compile_pg(statement: object) -> tuple[str, dict[str, object]]:
    compiled = statement.compile(dialect=postgresql.dialect())  # type: ignore[attr-defined]
    return " ".join(str(compiled).split()), dict(compiled.params)


def _mock_session() -> MagicMock:
    session = MagicMock(spec=AsyncSession)
    session.scalar = AsyncMock()
    session.scalars = AsyncMock()
    session.execute = AsyncMock()
    return session


async def test_select_user_timeout_and_select_server_timeouts():
    curr_time = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    timeout = UserTimeout(
        server_id=111,
        user_id=222,
        moderator_id=333,
        created_at=curr_time,
        expires_at=curr_time + timedelta(minutes=10),
    )
    session = _mock_session()
    session.scalar.return_value = timeout

    assert (
        await select_user_timeout(
            session=session,
            server_id=111,
            user_id=222,
            curr_time=curr_time,
            include_expired=False,
        )
        is timeout
    )
    one_statement = session.scalar.await_args.args[0]
    one_sql, one_params = _compile_pg(one_statement)
    assert "user_timeouts.server_id =" in one_sql
    assert "user_timeouts.user_id =" in one_sql
    assert "user_timeouts.expires_at >" in one_sql
    assert one_statement._execution_options.get("populate_existing") is True
    assert list(one_params.values()) == [111, 222, curr_time]

    session.scalar.reset_mock()
    session.scalar.return_value = timeout
    await select_user_timeout(
        session=session,
        server_id=111,
        user_id=222,
        curr_time=curr_time,
        include_expired=True,
    )
    one_all_sql, _ = _compile_pg(session.scalar.await_args.args[0])
    assert "user_timeouts.expires_at >" not in one_all_sql

    scalars_result = MagicMock()
    scalars_result.all.return_value = [timeout]
    session.scalars.return_value = scalars_result

    rows = await select_server_timeouts(
        session=session,
        server_id=111,
        curr_time=curr_time,
        include_expired=False,
    )
    assert rows == [timeout]
    list_statement = session.scalars.await_args.args[0]
    list_sql, list_params = _compile_pg(list_statement)
    assert "user_timeouts.server_id =" in list_sql
    assert "user_timeouts.expires_at >" in list_sql
    assert "ORDER BY user_timeouts.expires_at ASC, user_timeouts.user_id ASC" in list_sql
    assert list_statement._execution_options.get("populate_existing") is True
    assert list(list_params.values()) == [111, curr_time]

    session.scalars.reset_mock()
    await select_server_timeouts(
        session=session,
        server_id=111,
        curr_time=curr_time,
        include_expired=True,
    )
    list_all_sql, _ = _compile_pg(session.scalars.await_args.args[0])
    assert "user_timeouts.expires_at >" not in list_all_sql


async def test_select_all_active_user_timeouts_compiles_pg_sql_and_options():
    curr_time = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    session = _mock_session()
    timeout = UserTimeout(
        server_id=111,
        user_id=222,
        moderator_id=333,
        created_at=curr_time,
        expires_at=curr_time + timedelta(minutes=10),
    )
    scalars_result = MagicMock()
    scalars_result.all.return_value = [timeout]
    session.scalars.return_value = scalars_result

    rows = await select_all_active_user_timeouts(session=session, curr_time=curr_time)
    assert rows == [timeout]
    statement = session.scalars.await_args.args[0]
    sql, params = _compile_pg(statement)
    assert "FROM user_timeouts WHERE user_timeouts.expires_at >" in sql
    assert "ORDER BY user_timeouts.server_id ASC, user_timeouts.expires_at ASC, user_timeouts.user_id ASC" in sql
    assert statement._execution_options.get("populate_existing") is True
    assert list(params.values()) == [curr_time]


async def test_upsert_user_timeout_row_updates_created_at_and_fields():
    curr_time = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    expires_at = curr_time + timedelta(minutes=15)
    saved = UserTimeout(
        server_id=111,
        user_id=222,
        moderator_id=333,
        created_at=curr_time,
        expires_at=expires_at,
    )
    session = _mock_session()
    upsert_result = MagicMock()
    upsert_result.scalar_one.return_value = saved
    session.execute.return_value = upsert_result

    result = await upsert_user_timeout_row(
        session=session,
        server_id=111,
        user_id=222,
        moderator_id=333,
        expires_at=expires_at,
        curr_time=curr_time,
    )
    assert result is saved

    statement = session.execute.await_args.args[0]
    sql, params = _compile_pg(statement)
    assert "INSERT INTO user_timeouts (server_id, user_id, moderator_id, expires_at, created_at)" in sql
    assert "ON CONFLICT (server_id, user_id) DO UPDATE SET" in sql
    assert "moderator_id = excluded.moderator_id" in sql
    assert "expires_at = excluded.expires_at" in sql
    assert "created_at = excluded.created_at" in sql
    assert "RETURNING user_timeouts.server_id" in sql
    assert params["created_at"] == curr_time
    assert params["expires_at"] == expires_at
    assert statement._execution_options.get("populate_existing") is True


async def test_delete_user_timeout_row_and_delete_expired_user_timeout_rows():
    curr_time = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    expires_at = curr_time + timedelta(minutes=15)
    session = _mock_session()

    missing_res = MagicMock()
    missing_res.one_or_none.return_value = None
    session.execute.return_value = missing_res

    assert (
        await delete_user_timeout_row(
            session=session,
            server_id=111,
            user_id=222,
            curr_time=curr_time,
            include_expired=False,
        )
        is None
    )
    delete_statement = session.execute.await_args.args[0]
    del_sql, del_params = _compile_pg(delete_statement)
    assert "DELETE FROM user_timeouts WHERE user_timeouts.server_id =" in del_sql
    assert "user_timeouts.user_id =" in del_sql
    assert "user_timeouts.expires_at >" in del_sql
    assert "RETURNING user_timeouts.server_id, user_timeouts.user_id, user_timeouts.moderator_id" in del_sql
    assert delete_statement._execution_options.get("synchronize_session") is False
    assert list(del_params.values()) == [111, 222, curr_time]

    matched_res = MagicMock()
    matched_res.one_or_none.return_value = SimpleNamespace(
        server_id=111,
        user_id=222,
        moderator_id=333,
        created_at=curr_time,
        expires_at=expires_at,
    )
    session.execute.return_value = matched_res
    deleted = await delete_user_timeout_row(
        session=session,
        server_id=111,
        user_id=222,
        curr_time=curr_time,
        include_expired=True,
    )
    assert isinstance(deleted, UserTimeout)
    assert (deleted.server_id, deleted.user_id, deleted.moderator_id, deleted.created_at, deleted.expires_at) == (
        111,
        222,
        333,
        curr_time,
        expires_at,
    )
    del_all_sql, _ = _compile_pg(session.execute.await_args.args[0])
    assert "user_timeouts.expires_at >" not in del_all_sql

    prune_res = MagicMock()
    prune_res.rowcount = 4
    session.execute.return_value = prune_res
    assert await delete_expired_user_timeout_rows(session=session, curr_time=curr_time) == 4
    prune_statement = session.execute.await_args.args[0]
    prune_sql, prune_params = _compile_pg(prune_statement)
    assert "DELETE FROM user_timeouts WHERE user_timeouts.expires_at <=" in prune_sql
    assert prune_statement._execution_options.get("synchronize_session") is False
    assert list(prune_params.values()) == [curr_time]

    prune_res.rowcount = None
    assert await delete_expired_user_timeout_rows(session=session, curr_time=curr_time) == 0
