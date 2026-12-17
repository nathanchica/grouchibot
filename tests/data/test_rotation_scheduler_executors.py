from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy.dialects.postgresql import INTERVAL as PG_INTERVAL
from sqlalchemy.dialects.postgresql import asyncpg as pg_asyncpg
from sqlalchemy.ext.asyncio import AsyncSession

from data.common.models import UTCDateTime
from data.party.constants import PartyMembershipType
from data.rotation.constants import (
    RotationCheckinStatus,
    RotationFillReason,
    RotationFillStatus,
    RotationStatus,
)
from data.rotation.executors.scheduler import (
    delete_expired_rotation_history,
    expire_past_active_fill_requests,
    mark_missed_pending_checkins_not_required,
    select_active_rotation_roster_first_characters,
    select_due_checkin_shifts,
    select_due_fill_escalation_requests,
    select_due_noshow_seeking_fill_shifts,
    select_due_unconfirmed_checkin_shifts,
    select_next_rotation_wake_utc,
    select_rotation_sticky_snapshot,
    select_running_rotations_for_sticky_sync,
    select_running_rotations_needing_horizon_replenishment,
    update_rotation_sticky_message_id,
)
from data.rotation.models import Rotation, RotationFillRequest, RotationShift, RotationTeam


def _compile_and_validate_pg_binds(statement: object) -> tuple[str, dict[str, object]]:
    """Compiles a SQLAlchemy statement for asyncpg and runs every bind processor."""
    dialect = pg_asyncpg.dialect()
    compiled = statement.compile(dialect=dialect)  # type: ignore[attr-defined]
    bound_values: dict[str, object] = {}
    for key, bind_param in compiled.binds.items():
        processor = bind_param.type.bind_processor(dialect)
        bound_val = processor(bind_param.value) if processor is not None else bind_param.value
        if isinstance(bind_param.type, PG_INTERVAL):
            assert isinstance(bound_val, timedelta)
        elif isinstance(bind_param.type, UTCDateTime) and bound_val is not None:
            assert isinstance(bound_val, datetime)
            assert bound_val.tzinfo is UTC
        bound_values[key] = bound_val
    return " ".join(str(compiled).split()), bound_values


def _mock_session() -> MagicMock:
    session = MagicMock(spec=AsyncSession)
    session.scalar = AsyncMock()
    session.scalars = AsyncMock()
    session.execute = AsyncMock()
    session.flush = AsyncMock()
    return session


async def test_select_next_rotation_wake_utc_all_categories_and_sql() -> None:
    now = datetime(2026, 12, 17, 10, 0, tzinfo=UTC)
    session = _mock_session()
    exec_res = MagicMock()
    session.execute.return_value = exec_res

    # Verify each of the 9 wake slots independently (including Python offset arithmetic).
    base_ts = now + timedelta(hours=20)
    expected_offsets = [
        timedelta(minutes=-15),  # 0: checkin_wake (start_utc - 15m)
        timedelta(0),  # 1: escalation_wake (grace_due_expr)
        timedelta(minutes=15),  # 2: noshow_wake (start_utc + 15m)
        timedelta(0),  # 3: fill_batch_wake (next_escalation_at)
        timedelta(0),  # 4: shift_start_wake (start_utc)
        timedelta(0),  # 5: shift_end_wake (end_utc)
        timedelta(0),  # 6: fill_end_wake (gap_end_utc)
        timedelta(hours=-18),  # 7: horizon_wake (horizon_end_utc - 18h)
        timedelta(minutes=-15),  # 8: open_gap_wake (end_utc - 15m)
    ]
    for index, offset in enumerate(expected_offsets):
        row = [None] * 9
        row[index] = base_ts
        exec_res.one.return_value = tuple(row)
        wake = await select_next_rotation_wake_utc(session=session, curr_time=now)
        assert wake == base_ts + offset

    # Verify combined minimum selection picks the earliest resolved timestamp.
    exec_res.one.return_value = (
        now + timedelta(minutes=30),  # -> +15m
        now + timedelta(minutes=20),  # -> +20m
        None,
        now + timedelta(minutes=3),  # -> +3m (earliest)
        None,
        None,
        None,
        now + timedelta(hours=19),  # -> +1h
        None,
    )
    assert await select_next_rotation_wake_utc(session=session, curr_time=now) == now + timedelta(minutes=3)

    sql, _params = _compile_and_validate_pg_binds(session.execute.await_args.args[0])
    assert "rotations.status =" in sql
    assert "greatest(" in sql.lower()
    assert "least(" in sql.lower()
    assert "rotation_shifts.end_utc >" in sql
    assert "rotation_fill_requests.reason =" in sql
    assert "rotation_fill_requests.next_escalation_at" in sql
    assert "NOT (EXISTS" in sql
    # Category 5 fill_end_wake must NOT filter `gap_end_utc > now` so past-due fills wake immediately.
    fill_end_subquery = sql.split("AS anon_7")[0].split("AS anon_6")[-1]
    assert "rotation_fill_requests.gap_end_utc >" not in fill_end_subquery

    # All None returns None.
    exec_res.one.return_value = (None,) * 9
    assert await select_next_rotation_wake_utc(session=session, curr_time=now) is None


async def test_select_due_checkin_and_unconfirmed_shifts() -> None:
    now = datetime(2026, 12, 17, 10, 0, tzinfo=UTC)
    rid = uuid4()
    tid = uuid4()
    sid = uuid4()
    shift = MagicMock(spec=RotationShift)
    shift.id = uuid4()
    shift.rotation_id = rid
    shift.server_id = 111
    shift.slot_id = sid
    shift.user_id = 222
    shift.start_utc = now + timedelta(minutes=10)
    shift.end_utc = now + timedelta(hours=2)
    shift.checkin_status = RotationCheckinStatus.PENDING
    shift.checkin_pinged_at = None
    shift.checkin_message_id = None

    row = SimpleNamespace(
        RotationShift=shift,
        channel_id=333,
        alias="alpha",
        team_id=tid,
        team_name="Team 1",
        slot_name="Tank",
    )
    session = _mock_session()
    exec_res = MagicMock()
    exec_res.all.return_value = [row]
    session.execute.return_value = exec_res

    due_checkins = await select_due_checkin_shifts(session=session, curr_time=now)
    assert len(due_checkins) == 1
    assert due_checkins[0].alias == "alpha"
    assert due_checkins[0].fill_request_id is None

    sql_checkin, params_checkin = _compile_and_validate_pg_binds(session.execute.await_args.args[0])
    assert "rotation_shifts.checkin_status =" in sql_checkin
    assert "rotation_shifts.start_utc <=" in sql_checkin
    assert "rotation_shifts.start_utc >" in sql_checkin
    assert now + timedelta(minutes=15) in params_checkin.values()

    shift.checkin_status = RotationCheckinStatus.PINGED
    shift.checkin_pinged_at = now - timedelta(minutes=6)
    unconfirmed = await select_due_unconfirmed_checkin_shifts(session=session, curr_time=now)
    assert len(unconfirmed) == 1
    sql_unconfirmed, _ = _compile_and_validate_pg_binds(session.execute.await_args.args[0])
    assert "greatest(" in sql_unconfirmed.lower()
    assert "least(" in sql_unconfirmed.lower()
    assert "rotation_shifts.end_utc >" in sql_unconfirmed


async def test_select_due_noshow_and_fill_escalations() -> None:
    now = datetime(2026, 12, 17, 10, 0, tzinfo=UTC)
    rid = uuid4()
    tid = uuid4()
    sid = uuid4()
    fid = uuid4()
    shift = MagicMock(spec=RotationShift)
    shift.id = uuid4()
    shift.rotation_id = rid
    shift.server_id = 111
    shift.slot_id = sid
    shift.user_id = 222
    shift.start_utc = now - timedelta(minutes=20)
    shift.end_utc = now + timedelta(hours=1)
    shift.checkin_status = RotationCheckinStatus.SEEKING_FILL
    shift.checkin_pinged_at = now - timedelta(minutes=35)
    shift.checkin_message_id = 444

    noshow_row = SimpleNamespace(
        RotationShift=shift,
        channel_id=333,
        alias="alpha",
        team_id=tid,
        team_name="Team 1",
        slot_name="Healer",
        fill_request_id=fid,
        fill_reason=RotationFillReason.CHECKIN_UNCONFIRMED,
    )
    session = _mock_session()
    exec_res = MagicMock()
    exec_res.all.return_value = [noshow_row]
    session.execute.return_value = exec_res

    noshow_list = await select_due_noshow_seeking_fill_shifts(session=session, curr_time=now)
    assert len(noshow_list) == 1
    assert noshow_list[0].fill_request_id == fid
    assert noshow_list[0].fill_reason is RotationFillReason.CHECKIN_UNCONFIRMED
    sql_noshow, params_noshow = _compile_and_validate_pg_binds(session.execute.await_args.args[0])
    assert RotationFillReason.CHECKIN_UNCONFIRMED in params_noshow.values()
    assert "rotation_fill_requests.shift_id = rotation_shifts.id" in sql_noshow
    assert "rotation_shifts.start_utc <=" in sql_noshow
    assert now - timedelta(minutes=15) in params_noshow.values()

    fill_req = MagicMock(spec=RotationFillRequest)
    fill_req.id = fid
    fill_req.rotation_id = rid
    fill_req.slot_id = sid
    fill_req.shift_id = shift.id
    fill_req.requested_by_user_id = 222
    fill_req.reason = RotationFillReason.COVER_REQUESTED
    fill_req.gap_start_utc = now
    fill_req.gap_end_utc = now + timedelta(hours=2)
    fill_req.pinged_user_ids = [555, 666]
    fill_req.next_escalation_at = now - timedelta(minutes=1)
    fill_req.prompt_message_id = 777

    fill_row = SimpleNamespace(
        RotationFillRequest=fill_req,
        server_id=111,
        channel_id=333,
        alias="alpha",
        team_id=tid,
        team_name="Team 1",
        slot_name="Healer",
    )
    exec_res.all.return_value = [fill_row]
    due_fills = await select_due_fill_escalation_requests(session=session, curr_time=now)
    assert len(due_fills) == 1
    assert due_fills[0].pinged_user_ids == (555, 666)
    _compile_and_validate_pg_binds(session.execute.await_args.args[0])


async def test_horizon_sticky_and_roster_character_selectors() -> None:
    now = datetime(2026, 12, 17, 10, 0, tzinfo=UTC)
    rid = uuid4()
    session = _mock_session()

    exec_res = MagicMock()
    exec_res.all.return_value = [
        SimpleNamespace(
            id=rid,
            server_id=111,
            channel_id=333,
            alias="alpha",
            horizon_end_utc=now + timedelta(hours=17),
            sticky_message_id=999,
        )
    ]
    session.execute.return_value = exec_res

    replenish = await select_running_rotations_needing_horizon_replenishment(session=session, curr_time=now)
    assert len(replenish) == 1
    assert replenish[0].sticky_message_id == 999
    sql_replenish, params_replenish = _compile_and_validate_pg_binds(session.execute.await_args.args[0])
    assert "rotations.horizon_end_utc <=" in sql_replenish
    assert now + timedelta(hours=18) in params_replenish.values()

    sticky_sync = await select_running_rotations_for_sticky_sync(session=session)
    assert len(sticky_sync) == 1
    _compile_and_validate_pg_binds(session.execute.await_args.args[0])

    exec_res.all.return_value = [SimpleNamespace(user_id=222, name="HeroOne")]
    chars = await select_active_rotation_roster_first_characters(session=session)
    assert len(chars) == 1
    assert chars[0].character_name == "HeroOne"
    sql_chars, params_chars = _compile_and_validate_pg_binds(session.execute.await_args.args[0])
    assert "DISTINCT ON (user_characters.user_id)" in sql_chars
    assert PartyMembershipType.PERMANENT in params_chars.values()

    # Missing rotation returns None.
    session.scalar.return_value = None
    assert await select_rotation_sticky_snapshot(session=session, rotation_id=rid, server_id=111, curr_time=now) is None
    _compile_and_validate_pg_binds(session.scalar.await_args.args[0])

    # Missing channel_id raises ValueError.
    rot_missing_channel = MagicMock(spec=Rotation)
    rot_missing_channel.party = SimpleNamespace(channel_id=None, alias="alpha", name="Alpha Rotation")
    session.scalar.return_value = rot_missing_channel
    with pytest.raises(ValueError, match="missing a bound channel_id"):
        await select_rotation_sticky_snapshot(session=session, rotation_id=rid, server_id=111, curr_time=now)

    # Valid snapshot loads teams from rotation.teams plus 2 scalar queries (shifts, active fills).
    party = SimpleNamespace(channel_id=333, alias="alpha", name="Alpha Rotation")
    rot = MagicMock(spec=Rotation)
    rot.id = rid
    rot.server_id = 111
    rot.status = RotationStatus.RUNNING
    rot.horizon_end_utc = now + timedelta(hours=24)
    rot.sticky_message_id = 999
    rot.party = party
    rot.teams = [MagicMock(spec=RotationTeam)]
    session.scalar.return_value = rot

    scalars_res = MagicMock()
    scalars_res.all.side_effect = [[MagicMock(spec=RotationShift)], []]
    session.scalars.return_value = scalars_res

    snapshot = await select_rotation_sticky_snapshot(session=session, rotation_id=rid, server_id=111, curr_time=now)
    assert snapshot is not None
    assert snapshot.alias == "alpha"
    assert len(snapshot.teams) == 1
    assert len(snapshot.shifts) == 1
    assert session.scalars.await_count == 2
    for call in session.scalars.await_args_list:
        _compile_and_validate_pg_binds(call.args[0])


async def test_startup_catchup_pruning_and_sticky_update_mutations() -> None:
    now = datetime(2026, 12, 17, 10, 0, tzinfo=UTC)
    fid_early = uuid4()
    fid_late = uuid4()
    rid = uuid4()
    session = _mock_session()

    # Empty atomic expire returns [] in 1 query.
    exec_res = MagicMock()
    exec_res.all.return_value = []
    session.execute.return_value = exec_res
    assert await expire_past_active_fill_requests(session=session, curr_time=now) == []
    assert session.execute.await_count == 1

    # Non-empty atomic expire runs 1 UPDATE ... FROM ... RETURNING and sorts deterministically.
    session.execute.reset_mock()
    exec_res.all.return_value = [
        SimpleNamespace(
            id=fid_late,
            rotation_id=rid,
            server_id=111,
            channel_id=333,
            prompt_message_id=999,
            gap_end_utc=now - timedelta(minutes=5),
        ),
        SimpleNamespace(
            id=fid_early,
            rotation_id=rid,
            server_id=111,
            channel_id=333,
            prompt_message_id=888,
            gap_end_utc=now - timedelta(minutes=30),
        ),
    ]
    expired = await expire_past_active_fill_requests(session=session, curr_time=now)
    assert [item.fill_request_id for item in expired] == [fid_early, fid_late]
    assert expired[0].prompt_message_id == 888
    assert session.execute.await_count == 1
    expire_stmt = session.execute.await_args.args[0]
    assert expire_stmt._execution_options.get("synchronize_session") is False
    sql_expire, params_expire = _compile_and_validate_pg_binds(expire_stmt)
    assert "UPDATE rotation_fill_requests" in sql_expire
    assert "FROM rotations, parties" in sql_expire
    assert "RETURNING rotation_fill_requests.id" in sql_expire
    assert RotationFillStatus.EXPIRED in params_expire.values()

    session.execute.reset_mock()
    exec_res_missed = MagicMock()
    exec_res_missed.rowcount = 4
    session.execute.return_value = exec_res_missed
    assert await mark_missed_pending_checkins_not_required(session=session, curr_time=now) == 4
    missed_stmt = session.execute.await_args.args[0]
    assert missed_stmt._execution_options.get("synchronize_session") is False
    _compile_and_validate_pg_binds(missed_stmt)

    session.execute.reset_mock()
    r1 = MagicMock(rowcount=5)
    r2 = MagicMock(rowcount=2)
    r3 = MagicMock(rowcount=3)
    session.execute.side_effect = [r1, r2, r3]
    pruned = await delete_expired_rotation_history(session=session, curr_time=now)
    assert pruned.deleted_shifts_count == 5
    assert pruned.deleted_fill_requests_count == 2
    assert pruned.deleted_opt_outs_count == 3

    for call in session.execute.await_args_list:
        assert call.args[0]._execution_options.get("synchronize_session") is False

    sql_shift_del, params_shift_del = _compile_and_validate_pg_binds(session.execute.await_args_list[0].args[0])
    assert "DELETE FROM rotation_shifts" in sql_shift_del
    assert now - timedelta(days=7) in params_shift_del.values()

    sql_fill_del, params_fill_del = _compile_and_validate_pg_binds(session.execute.await_args_list[1].args[0])
    assert "DELETE FROM rotation_fill_requests" in sql_fill_del
    assert RotationFillStatus.ACTIVE in params_fill_del.values()
    assert now - timedelta(hours=24) in params_fill_del.values()

    sql_optout_del, params_optout_del = _compile_and_validate_pg_binds(session.execute.await_args_list[2].args[0])
    assert "DELETE FROM rotation_opt_outs" in sql_optout_del
    assert now in params_optout_del.values()

    session.execute.reset_mock()
    session.execute.side_effect = None
    session.execute.return_value = MagicMock(rowcount=1)
    assert (
        await update_rotation_sticky_message_id(
            session=session,
            rotation_id=rid,
            server_id=111,
            sticky_message_id=777,
            curr_time=now,
        )
        is True
    )
    sticky_stmt = session.execute.await_args.args[0]
    assert sticky_stmt._execution_options.get("synchronize_session") is False
    _compile_and_validate_pg_binds(sticky_stmt)

    session.execute.return_value = MagicMock(rowcount=0)
    assert (
        await update_rotation_sticky_message_id(
            session=session,
            rotation_id=rid,
            server_id=111,
            sticky_message_id=None,
            curr_time=now,
        )
        is False
    )
