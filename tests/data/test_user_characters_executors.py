from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from sqlalchemy.ext.asyncio import AsyncSession

from data.user_characters.executors import (
    delete_user_character_row,
    insert_user_character_row,
    lock_user_characters_for_update,
    select_all_registered_character_user_ids,
    select_all_user_characters,
    select_first_user_characters,
    select_user_character_by_normalized_name,
    select_user_characters,
)
from data.user_characters.models import UserCharacter
from tests.data.helpers import compile_pg


def _mock_session() -> MagicMock:
    session = MagicMock(spec=AsyncSession)
    session.scalar = AsyncMock()
    session.scalars = AsyncMock()
    session.execute = AsyncMock()
    session.flush = AsyncMock()
    session.expunge = MagicMock()
    return session


async def test_select_user_characters_compiles_pg_sql_order_and_options():
    session = _mock_session()
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    expected = [
        UserCharacter(id=1, user_id=222, name="Hero", normalized_name="hero", created_at=t0),
        UserCharacter(id=2, user_id=222, name="Mage", normalized_name="mage", created_at=t0),
    ]
    scalars_result = MagicMock()
    scalars_result.all.return_value = expected
    session.scalars.return_value = scalars_result

    result = await select_user_characters(session=session, user_id=222)
    assert result == expected

    statement = session.scalars.await_args.args[0]
    sql, params = compile_pg(statement)
    assert "FROM user_characters WHERE user_characters.user_id =" in sql
    assert "ORDER BY user_characters.created_at ASC, user_characters.id ASC" in sql
    assert list(params.values()) == [222]
    assert statement._execution_options.get("populate_existing") is True


async def test_select_user_character_by_normalized_name_compiles_pg_sql_and_options():
    session = _mock_session()
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    expected = UserCharacter(id=1, user_id=222, name="Hero", normalized_name="hero", created_at=t0)

    session.scalar.return_value = None
    assert await select_user_character_by_normalized_name(session=session, normalized_name="hero") is None

    session.scalar.return_value = expected
    result = await select_user_character_by_normalized_name(session=session, normalized_name="hero")
    assert result is expected

    statement = session.scalar.await_args.args[0]
    sql, params = compile_pg(statement)
    assert "FROM user_characters WHERE user_characters.normalized_name =" in sql
    assert list(params.values()) == ["hero"]
    assert statement._execution_options.get("populate_existing") is True


async def test_lock_user_characters_for_update_compiles_advisory_lock():
    session = _mock_session()

    await lock_user_characters_for_update(session=session, user_id=222)

    statement = session.execute.await_args.args[0]
    sql, params = compile_pg(statement)
    assert "pg_advisory_xact_lock(hashtextextended(" in sql
    assert "user_characters:222" in params.values()
    assert 0 in params.values()


async def test_insert_user_character_row_compiles_pg_insert_returning():
    curr_time = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    session = _mock_session()
    saved = UserCharacter(id=5, user_id=222, name="Dark Knight", normalized_name="dark knight", created_at=curr_time)
    execute_result = MagicMock()
    execute_result.scalar_one.return_value = saved
    session.execute.return_value = execute_result

    result = await insert_user_character_row(
        session=session,
        user_id=222,
        name="Dark Knight",
        normalized_name="dark knight",
        curr_time=curr_time,
    )
    assert result is saved

    statement = session.execute.await_args.args[0]
    sql, params = compile_pg(statement)
    assert "INSERT INTO user_characters (user_id, name, normalized_name, created_at)" in sql
    assert "RETURNING user_characters.id, user_characters.user_id" in sql
    assert params["user_id"] == 222
    assert params["name"] == "Dark Knight"
    assert params["normalized_name"] == "dark knight"
    assert params["created_at"] == curr_time
    assert statement._execution_options.get("populate_existing") is True


async def test_delete_user_character_row_returns_deleted_or_none():
    curr_time = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    session = _mock_session()

    absent_result = MagicMock()
    absent_result.one_or_none.return_value = None
    session.execute.return_value = absent_result

    assert await delete_user_character_row(session=session, user_id=222, normalized_name="hero") is None

    present_result = MagicMock()
    present_result.one_or_none.return_value = SimpleNamespace(
        id=9,
        user_id=222,
        name="Hero",
        normalized_name="hero",
        created_at=curr_time,
    )
    session.execute.return_value = present_result

    deleted = await delete_user_character_row(session=session, user_id=222, normalized_name="hero")
    assert isinstance(deleted, UserCharacter)
    assert deleted.id == 9
    assert deleted.user_id == 222
    assert deleted.name == "Hero"
    assert deleted.normalized_name == "hero"
    assert deleted.created_at == curr_time

    delete_statement = session.execute.await_args.args[0]
    del_sql, del_params = compile_pg(delete_statement)
    assert "DELETE FROM user_characters WHERE user_characters.user_id =" in del_sql
    assert "AND user_characters.normalized_name =" in del_sql
    assert (
        "RETURNING user_characters.id, user_characters.user_id, user_characters.name, "
        "user_characters.normalized_name, user_characters.created_at" in del_sql
    )
    assert delete_statement._execution_options.get("synchronize_session") is False
    assert del_params == {"user_id_1": 222, "normalized_name_1": "hero"}


async def test_select_first_user_characters_compiles_distinct_on_and_short_circuits_empty():
    session = _mock_session()
    assert await select_first_user_characters(session=session, user_ids=[]) == {}
    session.scalars.assert_not_awaited()
    session.execute.assert_not_awaited()

    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    char_222 = UserCharacter(id=1, user_id=222, name="Hero", normalized_name="hero", created_at=t0)
    char_333 = UserCharacter(id=5, user_id=333, name="Bandit", normalized_name="bandit", created_at=t0)
    scalars_result = MagicMock()
    scalars_result.all.return_value = [char_222, char_333]
    session.scalars.return_value = scalars_result

    result = await select_first_user_characters(session=session, user_ids=[444, 222, 333, 222])
    assert result == {222: char_222, 333: char_333}

    statement = session.scalars.await_args.args[0]
    sql, params = compile_pg(statement)
    assert "SELECT DISTINCT ON (user_characters.user_id)" in sql
    assert "FROM user_characters WHERE user_characters.user_id IN" in sql
    assert "ORDER BY user_characters.user_id ASC, user_characters.created_at ASC, user_characters.id ASC" in sql
    assert list(params.values()) == [[444, 222, 333]]
    assert statement._execution_options.get("populate_existing") is True


async def test_select_all_user_characters_compiles_pg_sql_order_and_options():
    session = _mock_session()
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    expected = [
        UserCharacter(id=1, user_id=222, name="Hero", normalized_name="hero", created_at=t0),
        UserCharacter(id=2, user_id=333, name="Mage", normalized_name="mage", created_at=t0),
    ]
    scalars_result = MagicMock()
    scalars_result.all.return_value = expected
    session.scalars.return_value = scalars_result

    result = await select_all_user_characters(session=session)
    assert result == expected

    statement = session.scalars.await_args.args[0]
    sql, params = compile_pg(statement)
    assert "FROM user_characters ORDER BY user_characters.user_id ASC" in sql
    assert "user_characters.created_at ASC, user_characters.id ASC" in sql
    assert params == {}
    assert statement._execution_options.get("populate_existing") is True


async def test_select_all_registered_character_user_ids_compiles_distinct_query():
    session = _mock_session()
    empty_result = MagicMock()
    empty_result.all.return_value = []
    session.scalars.return_value = empty_result

    assert await select_all_registered_character_user_ids(session=session) == set()

    populated_result = MagicMock()
    populated_result.all.return_value = [222, 333, 222]
    session.scalars.return_value = populated_result

    result = await select_all_registered_character_user_ids(session=session)
    assert result == {222, 333}

    statement = session.scalars.await_args.args[0]
    sql, params = compile_pg(statement)
    assert "SELECT DISTINCT user_characters.user_id" in sql
    assert "FROM user_characters" in sql
    assert params == {}
