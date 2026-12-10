from datetime import UTC, date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from data.availability.constants import AvailabilityOverrideMode
from data.availability.executors import (
    delete_empty_availability_profile_rows,
    delete_expired_availability_override_rows,
    delete_user_availability_override_rows,
    delete_user_availability_profile_row,
    delete_user_availability_window_rows,
    insert_user_availability_window_rows,
    select_all_users_availability,
    select_expired_availability_override_user_ids,
    select_user_availability_profile,
    select_users_availability,
    update_user_availability_override_mode_rows,
    upsert_user_availability_override_rows,
    upsert_user_availability_profile_row,
)
from data.availability.models import (
    UserAvailabilityOverride,
    UserAvailabilityOverrideWindow,
    UserAvailabilityProfile,
)
from data.availability.types import (
    AvailabilityOverride,
    OverrideAvailabilityWindow,
    WeeklyAvailabilityWindow,
)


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


async def test_select_user_availability_profile_compiles_pg_sql_and_options():
    session = _mock_session()
    now = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    expected = UserAvailabilityProfile(user_id=222, created_at=now, updated_at=now)
    session.scalar.return_value = expected

    result = await select_user_availability_profile(session=session, user_id=222)
    assert result is expected

    statement = session.scalar.await_args.args[0]
    sql, params = _compile_pg(statement)
    assert "FROM user_availability_profiles WHERE user_availability_profiles.user_id =" in sql
    assert list(params.values()) == [222]
    assert statement._execution_options.get("populate_existing") is True
    assert len(statement._with_options) == 2

    session.scalar.return_value = None
    assert await select_user_availability_profile(session=session, user_id=999) is None


async def test_select_users_availability_short_circuits_empty_and_fetches_bounded():
    session = _mock_session()
    assert await select_users_availability(session=session, user_ids=[]) == []
    session.execute.assert_not_awaited()
    session.scalars.assert_not_awaited()

    now = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    start_date = date(2026, 12, 10)
    end_date = date(2026, 12, 20)

    # User 222: has tz + profile + windows + overrides
    # User 333: has tz but no profile (updated_at is None)
    # User 444: missing from user_settings
    meta_result = MagicMock()
    meta_result.all.return_value = [
        SimpleNamespace(user_id=222, timezone="America/Los_Angeles", created_at=now, updated_at=now),
        SimpleNamespace(user_id=333, timezone="UTC", created_at=None, updated_at=None),
    ]
    win_result = MagicMock()
    win_result.all.return_value = [
        SimpleNamespace(user_id=222, day_of_week=0, start_minute=1080, end_minute=1380),
    ]
    session.execute.side_effect = [meta_result, win_result]

    override_row = UserAvailabilityOverride(
        id=10,
        user_id=222,
        override_date=date(2026, 12, 18),
        override_mode=AvailabilityOverrideMode.ADD,
        windows=[UserAvailabilityOverrideWindow(id=1, override_id=10, start_minute=780, end_minute=900)],
    )
    overrides_scalars = MagicMock()
    overrides_scalars.all.return_value = [override_row]
    session.scalars.return_value = overrides_scalars

    entries = await select_users_availability(
        session=session,
        user_ids=[444, 222, 333, 222],
        override_start_date=start_date,
        override_end_date=end_date,
    )
    assert [e.user_id for e in entries] == [444, 222, 333]
    assert entries[0].timezone is None
    assert entries[0].availability.is_empty is True

    assert entries[1].timezone == "America/Los_Angeles"
    assert entries[1].availability.created_at == now
    assert entries[1].availability.updated_at == now
    assert entries[1].availability.weekly_windows == (
        WeeklyAvailabilityWindow(day_of_week=0, start_minute=1080, end_minute=1380),
    )
    assert entries[1].availability.overrides == (
        AvailabilityOverride(
            override_date=date(2026, 12, 18),
            override_mode=AvailabilityOverrideMode.ADD,
            windows=(OverrideAvailabilityWindow(start_minute=780, end_minute=900),),
        ),
    )

    assert entries[2].timezone == "UTC"
    assert entries[2].availability.is_empty is True

    meta_sql, meta_params = _compile_pg(session.execute.await_args_list[0].args[0])
    assert "LEFT OUTER JOIN user_availability_profiles" in meta_sql
    assert "user_settings.user_id IN" in meta_sql
    assert list(meta_params.values()) == [[444, 222, 333]]

    win_sql, win_params = _compile_pg(session.execute.await_args_list[1].args[0])
    assert "FROM user_availability_windows" in win_sql
    assert (
        "ORDER BY user_availability_windows.user_id ASC, "
        "user_availability_windows.day_of_week ASC, "
        "user_availability_windows.start_minute ASC" in win_sql
    )
    assert list(win_params.values()) == [[222]]

    ovr_stmt = session.scalars.await_args.args[0]
    ovr_sql, ovr_params = _compile_pg(ovr_stmt)
    assert "FROM user_availability_overrides" in ovr_sql
    assert "user_availability_overrides.override_date >=" in ovr_sql
    assert "user_availability_overrides.override_date <=" in ovr_sql
    assert (
        "ORDER BY user_availability_overrides.user_id ASC, "
        "user_availability_overrides.override_date ASC, "
        "user_availability_overrides.id ASC" in ovr_sql
    )
    assert ovr_stmt._execution_options.get("populate_existing") is True
    assert list(ovr_params.values()) == [[222], start_date, end_date]


async def test_select_users_availability_skips_child_queries_when_no_profiles():
    session = _mock_session()
    meta_result = MagicMock()
    meta_result.all.return_value = [
        SimpleNamespace(user_id=333, timezone="UTC", created_at=None, updated_at=None),
    ]
    session.execute.return_value = meta_result

    entries = await select_users_availability(session=session, user_ids=[333])
    assert len(entries) == 1
    assert entries[0].timezone == "UTC"
    assert entries[0].availability.is_empty is True
    assert session.execute.await_count == 1
    session.scalars.assert_not_awaited()


async def test_select_all_users_availability_empty_returns_empty_and_skips_child_queries():
    session = _mock_session()
    meta_result = MagicMock()
    meta_result.all.return_value = []
    session.execute.return_value = meta_result

    entries = await select_all_users_availability(session=session)
    assert entries == []
    assert session.execute.await_count == 1
    session.scalars.assert_not_awaited()

    meta_sql, meta_params = _compile_pg(session.execute.await_args.args[0])
    assert "JOIN user_settings ON user_settings.user_id = user_availability_profiles.user_id" in meta_sql
    assert "user_settings.timezone IS NOT NULL" in meta_sql
    assert "ORDER BY user_availability_profiles.user_id ASC" in meta_sql
    assert meta_params == {}


async def test_select_all_users_availability_hydrates_bounded_and_unbounded():
    session = _mock_session()
    now = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    start_date = date(2026, 12, 10)
    end_date = date(2026, 12, 20)

    meta_result = MagicMock()
    meta_result.all.return_value = [
        SimpleNamespace(user_id=111, timezone="UTC", created_at=now, updated_at=now),
        SimpleNamespace(user_id=222, timezone="America/Los_Angeles", created_at=now, updated_at=now),
    ]
    win_result = MagicMock()
    win_result.all.return_value = [
        SimpleNamespace(user_id=222, day_of_week=0, start_minute=1080, end_minute=1380),
    ]
    session.execute.side_effect = [meta_result, win_result]

    override_row = UserAvailabilityOverride(
        id=10,
        user_id=222,
        override_date=date(2026, 12, 18),
        override_mode=AvailabilityOverrideMode.ADD,
        windows=[UserAvailabilityOverrideWindow(id=1, override_id=10, start_minute=780, end_minute=900)],
    )
    overrides_scalars = MagicMock()
    overrides_scalars.all.return_value = [override_row]
    session.scalars.return_value = overrides_scalars

    bounded = await select_all_users_availability(
        session=session,
        override_start_date=start_date,
        override_end_date=end_date,
    )
    assert [e.user_id for e in bounded] == [111, 222]
    assert bounded[0].timezone == "UTC"
    assert bounded[0].availability.is_empty is True
    assert bounded[1].timezone == "America/Los_Angeles"
    assert bounded[1].availability.weekly_windows == (
        WeeklyAvailabilityWindow(day_of_week=0, start_minute=1080, end_minute=1380),
    )
    assert bounded[1].availability.overrides == (
        AvailabilityOverride(
            override_date=date(2026, 12, 18),
            override_mode=AvailabilityOverrideMode.ADD,
            windows=(OverrideAvailabilityWindow(start_minute=780, end_minute=900),),
        ),
    )

    win_sql, win_params = _compile_pg(session.execute.await_args_list[1].args[0])
    assert "FROM user_availability_windows" in win_sql
    assert (
        "ORDER BY user_availability_windows.user_id ASC, "
        "user_availability_windows.day_of_week ASC, "
        "user_availability_windows.start_minute ASC" in win_sql
    )
    assert list(win_params.values()) == [[111, 222]]

    ovr_stmt = session.scalars.await_args.args[0]
    ovr_sql, ovr_params = _compile_pg(ovr_stmt)
    assert "FROM user_availability_overrides" in ovr_sql
    assert "user_availability_overrides.override_date >=" in ovr_sql
    assert "user_availability_overrides.override_date <=" in ovr_sql
    assert (
        "ORDER BY user_availability_overrides.user_id ASC, "
        "user_availability_overrides.override_date ASC, "
        "user_availability_overrides.id ASC" in ovr_sql
    )
    assert ovr_stmt._execution_options.get("populate_existing") is True
    assert list(ovr_params.values()) == [[111, 222], start_date, end_date]

    # Unbounded call omits override date predicates
    session.execute.reset_mock()
    session.scalars.reset_mock()
    session.execute.side_effect = [meta_result, win_result]
    session.scalars.return_value = overrides_scalars

    unbounded = await select_all_users_availability(session=session)
    assert [e.user_id for e in unbounded] == [111, 222]
    unbounded_ovr_stmt = session.scalars.await_args.args[0]
    unbounded_ovr_sql, unbounded_ovr_params = _compile_pg(unbounded_ovr_stmt)
    assert "override_date >=" not in unbounded_ovr_sql
    assert "override_date <=" not in unbounded_ovr_sql
    assert list(unbounded_ovr_params.values()) == [[111, 222]]


async def test_upsert_and_delete_user_availability_profile_row():
    now = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    session = _mock_session()
    saved = UserAvailabilityProfile(user_id=222, created_at=now, updated_at=now)
    execute_result = MagicMock()
    execute_result.scalar_one.return_value = saved
    session.execute.return_value = execute_result

    result = await upsert_user_availability_profile_row(session=session, user_id=222, curr_time=now)
    assert result is saved

    upsert_stmt = session.execute.await_args.args[0]
    sql, params = _compile_pg(upsert_stmt)
    assert "INSERT INTO user_availability_profiles (user_id, updated_at, created_at)" in sql
    assert "ON CONFLICT (user_id) DO UPDATE SET updated_at = excluded.updated_at" in sql
    assert "created_at = excluded.created_at" not in sql
    assert params == {"user_id": 222, "created_at": now, "updated_at": now}
    assert upsert_stmt._execution_options.get("populate_existing") is True

    absent = MagicMock()
    absent.rowcount = 0
    session.execute.return_value = absent
    assert await delete_user_availability_profile_row(session=session, user_id=222) is False

    present = MagicMock()
    present.rowcount = 1
    session.execute.return_value = present
    assert await delete_user_availability_profile_row(session=session, user_id=222) is True

    del_stmt = session.execute.await_args.args[0]
    del_sql, del_params = _compile_pg(del_stmt)
    assert "DELETE FROM user_availability_profiles WHERE user_availability_profiles.user_id =" in del_sql
    assert "RETURNING" not in del_sql
    assert del_stmt._execution_options.get("synchronize_session") is False
    assert list(del_params.values()) == [222]


async def test_delete_and_insert_weekly_window_rows():
    session = _mock_session()
    del_result = MagicMock()
    del_result.rowcount = 3
    session.execute.return_value = del_result

    deleted_count = await delete_user_availability_window_rows(session=session, user_id=222)
    assert deleted_count == 3

    del_stmt = session.execute.await_args.args[0]
    del_sql, del_params = _compile_pg(del_stmt)
    assert "DELETE FROM user_availability_windows WHERE user_availability_windows.user_id =" in del_sql
    assert "RETURNING" not in del_sql
    assert del_stmt._execution_options.get("synchronize_session") is False
    assert list(del_params.values()) == [222]

    session.execute.reset_mock()
    await insert_user_availability_window_rows(session=session, user_id=222, windows=[])
    session.execute.assert_not_awaited()

    await insert_user_availability_window_rows(
        session=session,
        user_id=222,
        windows=[
            WeeklyAvailabilityWindow(day_of_week=0, start_minute=1080, end_minute=1380),
            WeeklyAvailabilityWindow(day_of_week=5, start_minute=60, end_minute=180),
        ],
    )
    ins_stmt = session.execute.await_args.args[0]
    ins_sql, ins_params = _compile_pg(ins_stmt)
    assert "INSERT INTO user_availability_windows (user_id, day_of_week, start_minute, end_minute)" in ins_sql
    assert ins_params == {
        "user_id_m0": 222,
        "day_of_week_m0": 0,
        "start_minute_m0": 1080,
        "end_minute_m0": 1380,
        "user_id_m1": 222,
        "day_of_week_m1": 5,
        "start_minute_m1": 60,
        "end_minute_m1": 180,
    }


async def test_delete_and_upsert_override_rows_and_mode_updates():
    session = _mock_session()
    # Empty override_dates short-circuits
    assert await delete_user_availability_override_rows(session=session, user_id=222, override_dates=[]) == 0
    session.execute.assert_not_awaited()

    del_result = MagicMock()
    del_result.rowcount = 2
    session.execute.return_value = del_result
    target_date = date(2026, 12, 18)
    cutoff = date(2026, 12, 10)

    deleted = await delete_user_availability_override_rows(
        session=session,
        user_id=222,
        override_dates=[target_date, target_date],
        before_date=cutoff,
    )
    assert deleted == 2

    del_stmt = session.execute.await_args.args[0]
    del_sql, del_params = _compile_pg(del_stmt)
    assert "DELETE FROM user_availability_overrides" in del_sql
    assert "user_availability_overrides.override_date IN" in del_sql
    assert "user_availability_overrides.override_date <" in del_sql
    assert "RETURNING" not in del_sql
    assert list(del_params.values()) == [222, [target_date], cutoff]

    # Empty upsert short-circuits
    session.execute.reset_mock()
    await upsert_user_availability_override_rows(session=session, user_id=222, overrides=[])
    session.execute.assert_not_awaited()

    d1 = date(2026, 12, 18)
    d2 = date(2026, 12, 24)
    upsert_result = MagicMock()
    upsert_result.all.return_value = [
        SimpleNamespace(id=101, override_date=d1),
        SimpleNamespace(id=102, override_date=d2),
    ]
    session.execute.side_effect = [upsert_result, MagicMock(), MagicMock()]

    await upsert_user_availability_override_rows(
        session=session,
        user_id=222,
        overrides=[
            AvailabilityOverride(
                override_date=d1,
                override_mode=AvailabilityOverrideMode.ADD,
                windows=(OverrideAvailabilityWindow(start_minute=780, end_minute=900),),
            ),
            AvailabilityOverride(
                override_date=d2,
                override_mode=AvailabilityOverrideMode.REPLACE,
                windows=(),
            ),
        ],
    )
    assert session.execute.await_count == 3

    ovr_sql, _ = _compile_pg(session.execute.await_args_list[0].args[0])
    assert "INSERT INTO user_availability_overrides (user_id, override_date, override_mode)" in ovr_sql
    assert "ON CONFLICT (user_id, override_date) DO UPDATE SET override_mode = excluded.override_mode" in ovr_sql
    assert "RETURNING user_availability_overrides.id, user_availability_overrides.override_date" in ovr_sql

    del_win_sql, del_win_params = _compile_pg(session.execute.await_args_list[1].args[0])
    assert (
        "DELETE FROM user_availability_override_windows "
        "WHERE user_availability_override_windows.override_id IN" in del_win_sql
    )
    assert list(del_win_params.values()) == [[101, 102]]

    ins_win_sql, ins_win_params = _compile_pg(session.execute.await_args_list[2].args[0])
    assert "INSERT INTO user_availability_override_windows (override_id, start_minute, end_minute)" in ins_win_sql
    assert ins_win_params == {"override_id_m0": 101, "start_minute_m0": 780, "end_minute_m0": 900}

    # Mode update
    session.scalars.reset_mock()
    assert (
        await update_user_availability_override_mode_rows(
            session=session,
            user_id=222,
            override_dates=[],
            override_mode=AvailabilityOverrideMode.REPLACE,
        )
        == []
    )
    session.scalars.assert_not_awaited()

    updated_scalars = MagicMock()
    updated_scalars.all.return_value = [d1]
    session.scalars.return_value = updated_scalars
    updated_dates = await update_user_availability_override_mode_rows(
        session=session,
        user_id=222,
        override_dates=[d1, d1],
        override_mode=AvailabilityOverrideMode.REPLACE,
    )
    assert updated_dates == [d1]
    upd_stmt = session.scalars.await_args.args[0]
    upd_sql, upd_params = _compile_pg(upd_stmt)
    assert "UPDATE user_availability_overrides SET override_mode=" in upd_sql
    assert "RETURNING user_availability_overrides.override_date" in upd_sql
    assert list(upd_params.values()) == ["replace", 222, [d1]]


async def test_expiry_sweep_executors_compile_pg_sql_and_short_circuit_empty():
    session = _mock_session()
    cutoff = date(2026, 12, 7)

    candidate_scalars = MagicMock()
    candidate_scalars.all.return_value = [111, 222]
    session.scalars.return_value = candidate_scalars

    users = await select_expired_availability_override_user_ids(session=session, cutoff_date=cutoff)
    assert users == [111, 222]
    sel_sql, sel_params = _compile_pg(session.scalars.await_args.args[0])
    assert "SELECT DISTINCT user_availability_overrides.user_id FROM user_availability_overrides" in sel_sql
    assert "WHERE user_availability_overrides.override_date <" in sel_sql
    assert "ORDER BY user_availability_overrides.user_id ASC" in sel_sql
    assert list(sel_params.values()) == [cutoff]

    session.scalars.reset_mock()
    session.execute.reset_mock()
    assert await delete_expired_availability_override_rows(session=session, user_ids=[], cutoff_date=cutoff) == []
    assert await delete_empty_availability_profile_rows(session=session, user_ids=[]) == 0
    session.scalars.assert_not_awaited()
    session.execute.assert_not_awaited()

    del_ovr_scalars = MagicMock()
    del_ovr_scalars.all.return_value = [111, 111, 222]
    session.scalars.return_value = del_ovr_scalars
    deleted_ovr_users = await delete_expired_availability_override_rows(
        session=session,
        user_ids=[111, 222, 111],
        cutoff_date=cutoff,
    )
    assert deleted_ovr_users == [111, 111, 222]
    del_ovr_sql, del_ovr_params = _compile_pg(session.scalars.await_args.args[0])
    assert "DELETE FROM user_availability_overrides" in del_ovr_sql
    assert "user_availability_overrides.user_id IN" in del_ovr_sql
    assert "user_availability_overrides.override_date <" in del_ovr_sql
    assert "RETURNING user_availability_overrides.user_id" in del_ovr_sql
    assert list(del_ovr_params.values()) == [[111, 222], cutoff]

    del_prof_result = MagicMock()
    del_prof_result.rowcount = 1
    session.execute.return_value = del_prof_result
    deleted_profiles = await delete_empty_availability_profile_rows(session=session, user_ids=[111, 222, 111])
    assert deleted_profiles == 1
    del_prof_sql, del_prof_params = _compile_pg(session.execute.await_args.args[0])
    assert "DELETE FROM user_availability_profiles" in del_prof_sql
    assert "NOT (EXISTS (SELECT * FROM user_availability_windows" in del_prof_sql
    assert "NOT (EXISTS (SELECT * FROM user_availability_overrides" in del_prof_sql
    assert "RETURNING" not in del_prof_sql
    assert list(del_prof_params.values()) == [[111, 222]]
