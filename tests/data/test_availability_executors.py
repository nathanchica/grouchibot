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
    select_expired_availability_override_user_ids,
    select_user_availability_profile,
    select_users_availability,
    update_user_availability_profile_row,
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
    curr_time = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    expected = UserAvailabilityProfile(user_id=222, created_at=curr_time, updated_at=curr_time)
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

    curr_time = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    start_date = date(2026, 12, 10)
    end_date = date(2026, 12, 20)

    # User 222: has tz + profile + windows + overrides
    # User 333: has tz but no profile (updated_at is None)
    # User 444: missing from user_settings
    meta_result = MagicMock()
    meta_result.all.return_value = [
        SimpleNamespace(
            user_id=222, timezone="America/Los_Angeles", created_at=curr_time, updated_at=curr_time, is_paused=False
        ),
        SimpleNamespace(user_id=333, timezone="UTC", created_at=None, updated_at=None, is_paused=None),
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
    assert entries[1].availability.created_at == curr_time
    assert entries[1].availability.updated_at == curr_time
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
        SimpleNamespace(user_id=333, timezone="UTC", created_at=None, updated_at=None, is_paused=None),
    ]
    session.execute.return_value = meta_result

    entries = await select_users_availability(session=session, user_ids=[333])
    assert len(entries) == 1
    assert entries[0].timezone == "UTC"
    assert entries[0].availability.is_empty is True
    assert entries[0].availability.is_paused is False
    assert session.execute.await_count == 1
    session.scalars.assert_not_awaited()


async def test_select_users_availability_respects_include_paused_flag():
    curr_time = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    session = _mock_session()

    # Mixed active + paused: include_paused=False excludes paused user 555 from child queries
    meta_result = MagicMock()
    meta_result.all.return_value = [
        SimpleNamespace(
            user_id=222, timezone="America/Los_Angeles", created_at=curr_time, updated_at=curr_time, is_paused=False
        ),
        SimpleNamespace(user_id=555, timezone="UTC", created_at=curr_time, updated_at=curr_time, is_paused=True),
    ]
    win_result = MagicMock()
    win_result.all.return_value = [
        SimpleNamespace(user_id=222, day_of_week=0, start_minute=1080, end_minute=1380),
    ]
    overrides_scalars = MagicMock()
    overrides_scalars.all.return_value = []
    session.execute.side_effect = [meta_result, win_result]
    session.scalars.return_value = overrides_scalars

    default_entries = await select_users_availability(session=session, user_ids=[222, 555])
    assert [e.user_id for e in default_entries] == [222, 555]
    assert default_entries[0].availability.is_paused is False
    assert len(default_entries[0].availability.weekly_windows) == 1
    assert default_entries[1].availability.is_paused is True
    assert default_entries[1].availability.weekly_windows == ()
    assert default_entries[1].availability.overrides == ()
    assert default_entries[1].availability.created_at == curr_time
    assert default_entries[1].availability.updated_at == curr_time
    _, win_params = _compile_pg(session.execute.await_args_list[1].args[0])
    assert list(win_params.values()) == [[222]]

    # include_paused=True loads child windows and overrides for paused users too
    session.execute.reset_mock()
    session.scalars.reset_mock()
    win_result_all = MagicMock()
    win_result_all.all.return_value = [
        SimpleNamespace(user_id=222, day_of_week=0, start_minute=1080, end_minute=1380),
        SimpleNamespace(user_id=555, day_of_week=1, start_minute=600, end_minute=720),
    ]
    override_row = UserAvailabilityOverride(
        id=11,
        user_id=555,
        override_date=date(2026, 12, 18),
        override_mode=AvailabilityOverrideMode.REPLACE,
        windows=[],
    )
    overrides_scalars_all = MagicMock()
    overrides_scalars_all.all.return_value = [override_row]
    session.execute.side_effect = [meta_result, win_result_all]
    session.scalars.return_value = overrides_scalars_all

    included_entries = await select_users_availability(session=session, user_ids=[222, 555], include_paused=True)
    assert included_entries[1].availability.is_paused is True
    assert included_entries[1].availability.weekly_windows == (
        WeeklyAvailabilityWindow(day_of_week=1, start_minute=600, end_minute=720),
    )
    assert included_entries[1].availability.overrides == (
        AvailabilityOverride(
            override_date=date(2026, 12, 18),
            override_mode=AvailabilityOverrideMode.REPLACE,
            windows=(),
        ),
    )
    _, win_all_params = _compile_pg(session.execute.await_args_list[1].args[0])
    assert list(win_all_params.values()) == [[222, 555]]

    # All profiles paused with include_paused=False skips child queries entirely
    session.execute.reset_mock()
    session.scalars.reset_mock()
    paused_only_meta = MagicMock()
    paused_only_meta.all.return_value = [
        SimpleNamespace(user_id=555, timezone="UTC", created_at=curr_time, updated_at=curr_time, is_paused=True),
    ]
    session.execute.side_effect = None
    session.execute.return_value = paused_only_meta

    paused_only_entries = await select_users_availability(session=session, user_ids=[555])
    assert len(paused_only_entries) == 1
    assert paused_only_entries[0].availability.is_paused is True
    assert paused_only_entries[0].availability.is_empty is True
    assert session.execute.await_count == 1
    session.scalars.assert_not_awaited()


async def test_upsert_and_delete_user_availability_profile_row():
    curr_time = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    session = _mock_session()
    saved = UserAvailabilityProfile(user_id=222, created_at=curr_time, updated_at=curr_time)
    execute_result = MagicMock()
    execute_result.scalar_one.return_value = saved
    session.execute.return_value = execute_result

    result = await upsert_user_availability_profile_row(session=session, user_id=222, curr_time=curr_time)
    assert result is saved

    upsert_stmt = session.execute.await_args.args[0]
    sql, params = _compile_pg(upsert_stmt)
    assert "INSERT INTO user_availability_profiles (user_id, is_paused, updated_at, created_at)" in sql
    assert "ON CONFLICT (user_id) DO UPDATE SET updated_at = excluded.updated_at" in sql
    assert "created_at = excluded.created_at" not in sql
    assert "is_paused = excluded.is_paused" not in sql
    assert params == {"user_id": 222, "is_paused": False, "created_at": curr_time, "updated_at": curr_time}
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


async def test_update_user_availability_profile_row():
    curr_time = datetime(2026, 12, 11, 12, 0, 0, tzinfo=UTC)
    session = _mock_session()
    updated = UserAvailabilityProfile(user_id=222, is_paused=True, created_at=curr_time, updated_at=curr_time)
    session.scalar.return_value = updated

    result = await update_user_availability_profile_row(
        session=session,
        user_id=222,
        is_paused=True,
        curr_time=curr_time,
    )
    assert result is updated

    stmt = session.scalar.await_args.args[0]
    sql, params = _compile_pg(stmt)
    assert "UPDATE user_availability_profiles SET is_paused=" in sql
    assert "updated_at=" in sql
    assert "WHERE user_availability_profiles.user_id =" in sql
    assert "RETURNING user_availability_profiles.user_id" in sql
    assert stmt._execution_options.get("populate_existing") is True
    assert list(params.values()) == [True, curr_time, 222]

    session.scalar.return_value = None
    assert (
        await update_user_availability_profile_row(
            session=session,
            user_id=999,
            is_paused=False,
            curr_time=curr_time,
        )
        is None
    )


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


async def test_delete_and_upsert_override_rows():
    session = _mock_session()
    # Empty override_dates short-circuits
    assert await delete_user_availability_override_rows(session=session, user_id=222, override_dates=[]) == 0
    session.execute.assert_not_awaited()

    del_result = MagicMock()
    del_result.rowcount = 2
    session.execute.return_value = del_result
    target_date = date(2026, 12, 18)

    deleted = await delete_user_availability_override_rows(
        session=session,
        user_id=222,
        override_dates=[target_date, target_date],
    )
    assert deleted == 2

    del_stmt = session.execute.await_args.args[0]
    del_sql, del_params = _compile_pg(del_stmt)
    assert "DELETE FROM user_availability_overrides" in del_sql
    assert "user_availability_overrides.override_date IN" in del_sql
    assert "RETURNING" not in del_sql
    assert list(del_params.values()) == [222, [target_date]]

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
