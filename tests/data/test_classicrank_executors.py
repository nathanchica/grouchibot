from datetime import UTC, date, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from data.classicrank import executors as cr_executors
from data.classicrank.executors import (
    delete_classicrank_character_row,
    delete_classicrank_character_rows,
    insert_classicrank_daily_history_row,
    insert_classicrank_daily_history_rows,
    insert_daily_levelup_post_row,
    select_classicrank_character,
    select_classicrank_characters,
    select_classicrank_daily_history_for_day,
    select_daily_levelup_post_server_ids,
    select_latest_prior_classicrank_history,
    upsert_classicrank_character_row,
    upsert_classicrank_character_rows,
    upsert_classicrank_daily_history_rows,
)
from data.classicrank.models import (
    ClassicRankCharacterRecord,
    ClassicRankDailyHistoryRecord,
    DailyLevelupPostRecord,
)
from data.classicrank.types import ClassicRankCharacter
from data.classicrank.validators import ValidatedClassicRankCharacterUpsert
from tests.data.helpers import compile_pg


def _mock_session() -> MagicMock:
    session = MagicMock(spec=AsyncSession)
    session.scalar = AsyncMock()
    session.scalars = AsyncMock()
    session.execute = AsyncMock()
    return session


def _make_validated_upsert(
    *,
    name: str = "Asianeu",
    world: str = "windia",
    level: int = 94,
    fame: int = 220,
    guild_name: str | None = "Hive",
):
    return ValidatedClassicRankCharacterUpsert.from_character(
        item=ClassicRankCharacter(
            world=world,
            name=name,
            display_name=name,
            level=level,
            fame=fame,
            job="Hunter",
            job_tier=2,
            job_tier_label="2nd Job",
            family="Bowman",
            overall_rank=1,
            job_rank=1,
            fame_rank=295,
            photo_url=f"https://classicrank.com/api/avatar/{world}/{name}",
            verified=True,
            profile_url=f"https://classicrank.com/user/{world}/{name}",
            guild_name=guild_name,
        )
    )


async def test_select_classicrank_character_compiles_pg_sql():
    session = _mock_session()
    curr_time = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    expected = ClassicRankCharacterRecord(
        world="windia",
        normalized_name="asianeu",
        name="Asianeu",
        display_name="Asianeu",
        level=94,
        fame=220,
        fetched_at=curr_time,
        created_at=curr_time,
        updated_at=curr_time,
    )
    session.scalar.return_value = expected

    result = await select_classicrank_character(session=session, world="windia", normalized_name="asianeu")
    assert result is expected

    statement = session.scalar.await_args.args[0]
    sql, params = compile_pg(statement)
    assert "FROM classicrank_characters WHERE classicrank_characters.world =" in sql
    assert "AND classicrank_characters.normalized_name =" in sql
    assert params == {"world_1": "windia", "normalized_name_1": "asianeu"}
    assert statement._execution_options.get("populate_existing") is True


async def test_select_classicrank_characters_handles_empty_and_deduplicates():
    session = _mock_session()
    assert await select_classicrank_characters(session=session, world="windia", normalized_names=[]) == []
    session.scalars.assert_not_awaited()

    scalars_result = MagicMock()
    scalars_result.all.return_value = []
    session.scalars.return_value = scalars_result

    await select_classicrank_characters(session=session, world="windia", normalized_names=["beta", "alpha", "beta"])
    statement = session.scalars.await_args.args[0]
    sql, params = compile_pg(statement)
    assert "WHERE classicrank_characters.world =" in sql
    assert "classicrank_characters.normalized_name IN" in sql
    assert "ORDER BY classicrank_characters.normalized_name ASC" in sql
    assert params == {"world_1": "windia", "normalized_name_1": ["beta", "alpha"]}
    assert statement._execution_options.get("populate_existing") is True


async def test_upsert_classicrank_character_row_compiles_pg_upsert_preserving_created_at():
    curr_time = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    session = _mock_session()
    saved = ClassicRankCharacterRecord(
        world="windia",
        normalized_name="asianeu",
        name="Asianeu",
        display_name="Asianeu",
        level=94,
        fame=220,
        fetched_at=curr_time,
        created_at=curr_time,
        updated_at=curr_time,
    )
    execute_result = MagicMock()
    execute_result.scalar_one.return_value = saved
    session.execute.return_value = execute_result

    result = await upsert_classicrank_character_row(
        session=session,
        character=_make_validated_upsert(),
        curr_time=curr_time,
        source_as_of=curr_time,
    )
    assert result is saved

    statement = session.execute.await_args.args[0]
    sql, params = compile_pg(statement)
    assert "INSERT INTO classicrank_characters (" in sql
    assert "ON CONFLICT (world, normalized_name) DO UPDATE SET" in sql
    assert "guild_name = excluded.guild_name" in sql
    assert "fetched_at = excluded.fetched_at" in sql
    assert "updated_at = excluded.updated_at" in sql
    assert "created_at = excluded.created_at" not in sql
    assert "RETURNING classicrank_characters.world, classicrank_characters.normalized_name" in sql
    assert params["world"] == "windia"
    assert params["normalized_name"] == "asianeu"
    assert params["guild_name"] == "Hive"
    assert params["source_as_of"] == curr_time
    assert params["fetched_at"] == curr_time
    assert params["created_at"] == curr_time
    assert params["updated_at"] == curr_time
    assert statement._execution_options.get("populate_existing") is True


async def test_upsert_classicrank_character_rows_sorts_and_chunks(monkeypatch):
    curr_time = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    session = _mock_session()
    assert await upsert_classicrank_character_rows(session=session, characters=[], curr_time=curr_time) == []
    session.scalars.assert_not_awaited()

    monkeypatch.setattr(cr_executors, "CLASSICRANK_UPSERT_BATCH_SIZE", 2)

    rec_c = _make_validated_upsert(name="Charlie", fame=-5)
    rec_a = _make_validated_upsert(name="Alpha", fame=10)
    rec_b = _make_validated_upsert(name="Beta", fame=0)

    r1 = MagicMock()
    r1.all.return_value = [
        ClassicRankCharacterRecord(
            world="windia",
            normalized_name="alpha",
            name="Alpha",
            display_name="Alpha",
            level=94,
            fame=10,
            fetched_at=curr_time,
            created_at=curr_time,
            updated_at=curr_time,
        ),
        ClassicRankCharacterRecord(
            world="windia",
            normalized_name="beta",
            name="Beta",
            display_name="Beta",
            level=94,
            fame=0,
            fetched_at=curr_time,
            created_at=curr_time,
            updated_at=curr_time,
        ),
    ]
    r2 = MagicMock()
    r2.all.return_value = [
        ClassicRankCharacterRecord(
            world="windia",
            normalized_name="charlie",
            name="Charlie",
            display_name="Charlie",
            level=94,
            fame=-5,
            fetched_at=curr_time,
            created_at=curr_time,
            updated_at=curr_time,
        ),
    ]
    session.scalars.side_effect = [r1, r2]

    rows = await upsert_classicrank_character_rows(
        session=session,
        characters=[rec_c, rec_a, rec_b],
        curr_time=curr_time,
        source_as_of=curr_time,
    )
    assert [row.normalized_name for row in rows] == ["alpha", "beta", "charlie"]
    assert session.scalars.await_count == 2

    stmt_0 = session.scalars.await_args_list[0].args[0]
    sql_0, params_0 = compile_pg(stmt_0)
    assert "ON CONFLICT (world, normalized_name) DO UPDATE SET" in sql_0
    assert params_0["normalized_name_m0"] == "alpha"
    assert params_0["normalized_name_m1"] == "beta"

    stmt_1 = session.scalars.await_args_list[1].args[0]
    _, params_1 = compile_pg(stmt_1)
    assert params_1["normalized_name_m0"] == "charlie"


async def test_delete_classicrank_character_row_compiles_pg_delete_returning():
    curr_time = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    session = _mock_session()

    miss_result = MagicMock()
    miss_result.one_or_none.return_value = None
    session.execute.return_value = miss_result

    assert await delete_classicrank_character_row(session=session, world="windia", normalized_name="missing") is None
    miss_stmt = session.execute.await_args.args[0]
    sql, params = compile_pg(miss_stmt)
    assert "DELETE FROM classicrank_characters WHERE classicrank_characters.world =" in sql
    assert "AND classicrank_characters.normalized_name =" in sql
    assert "RETURNING classicrank_characters.world, classicrank_characters.normalized_name" in sql
    assert params == {"world_1": "windia", "normalized_name_1": "missing"}
    assert miss_stmt._execution_options.get("synchronize_session") is False

    row_obj = MagicMock()
    row_obj._mapping = {
        "world": "windia",
        "normalized_name": "asianeu",
        "name": "Asianeu",
        "display_name": "Asianeu",
        "level": 94,
        "job": "Hunter",
        "job_tier": 2,
        "job_tier_label": "2nd Job",
        "family": "Bowman",
        "fame": 220,
        "overall_rank": 1,
        "job_rank": 1,
        "fame_rank": 295,
        "photo_url": "https://classicrank.com/api/avatar/windia/Asianeu",
        "verified": True,
        "last_checked": curr_time,
        "level_updated": curr_time,
        "profile_url": "https://classicrank.com/user/windia/Asianeu",
        "guild_name": "Hive",
        "source_as_of": curr_time,
        "fetched_at": curr_time,
        "created_at": curr_time,
        "updated_at": curr_time,
    }
    hit_result = MagicMock()
    hit_result.one_or_none.return_value = row_obj
    session.execute.return_value = hit_result

    deleted = await delete_classicrank_character_row(session=session, world="windia", normalized_name="asianeu")
    assert isinstance(deleted, ClassicRankCharacterRecord)
    assert deleted.world == "windia"
    assert deleted.normalized_name == "asianeu"
    assert deleted.level == 94
    assert deleted.fame == 220
    assert deleted.guild_name == "Hive"
    assert deleted.fetched_at == curr_time


async def test_delete_classicrank_character_rows_deduplicates_and_compiles_pg_delete():
    session = _mock_session()
    assert await delete_classicrank_character_rows(session=session, world="windia", normalized_names=[]) == 0
    session.scalars.assert_not_awaited()

    scalars_res = MagicMock()
    scalars_res.all.return_value = ["alpha", "beta"]
    session.scalars.return_value = scalars_res

    deleted_count = await delete_classicrank_character_rows(
        session=session,
        world="windia",
        normalized_names=["alpha", "beta", "alpha"],
    )
    assert deleted_count == 2

    stmt = session.scalars.await_args.args[0]
    sql, params = compile_pg(stmt)
    assert "DELETE FROM classicrank_characters WHERE classicrank_characters.world =" in sql
    assert "classicrank_characters.normalized_name IN" in sql
    assert "RETURNING classicrank_characters.normalized_name" in sql
    assert params == {"world_1": "windia", "normalized_name_1": ["alpha", "beta"]}
    assert stmt._execution_options.get("synchronize_session") is False


async def test_select_classicrank_daily_history_for_day_compiles_pg_sql():
    session = _mock_session()
    assert (
        await select_classicrank_daily_history_for_day(
            session=session,
            world="windia",
            normalized_names=[],
            utc_day=date(2026, 12, 15),
        )
        == {}
    )
    session.scalars.assert_not_awaited()

    t0 = datetime(2026, 12, 15, 0, 0, 5, tzinfo=UTC)
    row = ClassicRankDailyHistoryRecord(
        world="windia",
        normalized_name="asianeu",
        utc_day=date(2026, 12, 15),
        level=95,
        fame=220,
        overall_rank=1,
        recorded_at=t0,
    )
    scalars_res = MagicMock()
    scalars_res.all.return_value = [row]
    session.scalars.return_value = scalars_res

    result = await select_classicrank_daily_history_for_day(
        session=session,
        world="windia",
        normalized_names=["asianeu", "other", "asianeu"],
        utc_day=date(2026, 12, 15),
    )
    assert result == {"asianeu": row}

    stmt = session.scalars.await_args.args[0]
    sql, params = compile_pg(stmt)
    assert "FROM classicrank_character_daily_history" in sql
    assert "classicrank_character_daily_history.world =" in sql
    assert "classicrank_character_daily_history.normalized_name IN" in sql
    assert "classicrank_character_daily_history.utc_day =" in sql
    assert params["world_1"] == "windia"
    assert params["normalized_name_1"] == ["asianeu", "other"]
    assert params["utc_day_1"] == date(2026, 12, 15)
    assert stmt._execution_options.get("populate_existing") is True


async def test_select_latest_prior_classicrank_history_compiles_distinct_on():
    session = _mock_session()
    assert (
        await select_latest_prior_classicrank_history(
            session=session,
            world="windia",
            normalized_names=[],
            before_day=date(2026, 12, 15),
        )
        == {}
    )
    session.scalars.assert_not_awaited()

    t0 = datetime(2026, 12, 13, 0, 0, 5, tzinfo=UTC)
    prior = ClassicRankDailyHistoryRecord(
        world="windia",
        normalized_name="asianeu",
        utc_day=date(2026, 12, 13),
        level=94,
        fame=219,
        overall_rank=2,
        recorded_at=t0,
    )
    scalars_res = MagicMock()
    scalars_res.all.return_value = [prior]
    session.scalars.return_value = scalars_res

    result = await select_latest_prior_classicrank_history(
        session=session,
        world="windia",
        normalized_names=["asianeu", "asianeu"],
        before_day=date(2026, 12, 15),
    )
    assert result == {"asianeu": prior}

    stmt = session.scalars.await_args.args[0]
    sql, params = compile_pg(stmt)
    assert "SELECT DISTINCT ON (classicrank_character_daily_history.normalized_name)" in sql
    assert "classicrank_character_daily_history.utc_day <" in sql
    assert (
        "ORDER BY classicrank_character_daily_history.normalized_name ASC, "
        "classicrank_character_daily_history.utc_day DESC" in sql
    )
    assert params["world_1"] == "windia"
    assert params["normalized_name_1"] == ["asianeu"]
    assert params["utc_day_1"] == date(2026, 12, 15)
    assert stmt._execution_options.get("populate_existing") is True


async def test_select_daily_levelup_post_server_ids_compiles_pg_sql():
    session = _mock_session()
    scalars_res = MagicMock()
    scalars_res.all.return_value = [111, 222]
    session.scalars.return_value = scalars_res

    result = await select_daily_levelup_post_server_ids(session=session, utc_day=date(2026, 12, 15))
    assert result == {111, 222}

    stmt = session.scalars.await_args.args[0]
    sql, params = compile_pg(stmt)
    assert "SELECT daily_levelup_posts.server_id FROM daily_levelup_posts WHERE daily_levelup_posts.utc_day =" in sql
    assert params == {"utc_day_1": date(2026, 12, 15)}


@pytest.mark.parametrize(
    ("executor_fn", "expected_conflict_clause"),
    [
        (
            upsert_classicrank_daily_history_rows,
            "ON CONFLICT (world, normalized_name, utc_day) DO UPDATE SET",
        ),
        (
            insert_classicrank_daily_history_rows,
            "ON CONFLICT (world, normalized_name, utc_day) DO NOTHING",
        ),
    ],
)
async def test_write_classicrank_daily_history_rows_sorts_chunks_and_compiles_on_conflict(
    monkeypatch: pytest.MonkeyPatch,
    executor_fn,
    expected_conflict_clause: str,
):
    session = _mock_session()
    recorded_at = datetime(2026, 12, 15, 0, 0, 5, tzinfo=UTC)
    utc_day = date(2026, 12, 15)

    assert (
        await executor_fn(
            session=session,
            snapshots=[],
            utc_day=utc_day,
            recorded_at=recorded_at,
        )
        == []
    )
    session.scalars.assert_not_awaited()

    monkeypatch.setattr(cr_executors, "CLASSICRANK_UPSERT_BATCH_SIZE", 2)
    items = [
        _make_validated_upsert(name="Zed", level=50),
        _make_validated_upsert(name="Alpha", level=60),
        _make_validated_upsert(name="Mid", level=55),
    ]
    row_a = ClassicRankDailyHistoryRecord(
        world="windia",
        normalized_name="alpha",
        utc_day=utc_day,
        level=60,
        fame=220,
        overall_rank=1,
        recorded_at=recorded_at,
    )
    row_m = ClassicRankDailyHistoryRecord(
        world="windia",
        normalized_name="mid",
        utc_day=utc_day,
        level=55,
        fame=220,
        overall_rank=1,
        recorded_at=recorded_at,
    )
    row_z = ClassicRankDailyHistoryRecord(
        world="windia",
        normalized_name="zed",
        utc_day=utc_day,
        level=50,
        fame=220,
        overall_rank=1,
        recorded_at=recorded_at,
    )
    res1 = MagicMock()
    res1.all.return_value = [row_a, row_m]
    res2 = MagicMock()
    res2.all.return_value = [row_z]
    session.scalars.side_effect = [res1, res2]

    persisted = await executor_fn(
        session=session,
        snapshots=items,
        utc_day=utc_day,
        recorded_at=recorded_at,
    )
    assert persisted == [row_a, row_m, row_z]
    assert session.scalars.await_count == 2

    first_stmt = session.scalars.await_args_list[0].args[0]
    sql1, params1 = compile_pg(first_stmt)
    assert "INSERT INTO classicrank_character_daily_history" in sql1
    assert expected_conflict_clause in sql1
    assert "RETURNING classicrank_character_daily_history.world" in sql1
    assert params1["normalized_name_m0"] == "alpha"
    assert params1["normalized_name_m1"] == "mid"


async def test_insert_classicrank_daily_history_row_compiles_on_conflict_do_nothing():
    session = _mock_session()
    recorded_at = datetime(2026, 12, 15, 14, 0, 0, tzinfo=UTC)
    utc_day = date(2026, 12, 15)
    snapshot = _make_validated_upsert(name="Asianeu", level=94)

    session.scalar.return_value = None
    assert (
        await insert_classicrank_daily_history_row(
            session=session,
            snapshot=snapshot,
            utc_day=utc_day,
            recorded_at=recorded_at,
        )
        is None
    )

    stmt = session.scalar.await_args.args[0]
    sql, params = compile_pg(stmt)
    assert "INSERT INTO classicrank_character_daily_history" in sql
    assert "ON CONFLICT (world, normalized_name, utc_day) DO NOTHING" in sql
    assert "RETURNING classicrank_character_daily_history.world" in sql
    assert params["normalized_name"] == "asianeu"
    assert params["utc_day"] == utc_day
    assert params["level"] == 94
    assert stmt._execution_options.get("populate_existing") is True


async def test_insert_daily_levelup_post_row_compiles_on_conflict_do_nothing():
    session = _mock_session()
    posted_at = datetime(2026, 12, 15, 0, 0, 30, tzinfo=UTC)
    utc_day = date(2026, 12, 15)
    record = DailyLevelupPostRecord(server_id=111, utc_day=utc_day, levelup_count=4, posted_at=posted_at)
    session.scalar.return_value = record

    result = await insert_daily_levelup_post_row(
        session=session,
        server_id=111,
        utc_day=utc_day,
        levelup_count=4,
        posted_at=posted_at,
    )
    assert result is record

    stmt = session.scalar.await_args.args[0]
    sql, params = compile_pg(stmt)
    assert "INSERT INTO daily_levelup_posts" in sql
    assert "ON CONFLICT (server_id, utc_day) DO NOTHING" in sql
    assert "RETURNING daily_levelup_posts.server_id" in sql
    assert params == {
        "server_id": 111,
        "utc_day": utc_day,
        "levelup_count": 4,
        "posted_at": posted_at,
    }
    assert stmt._execution_options.get("populate_existing") is True
