"""SQL compilation and behavior tests for check-in, fill, playtime, and wake repositories."""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from data.common.errors import (
    PG_EXCLUSION_VIOLATION_SQLSTATE,
    PG_FOREIGN_KEY_VIOLATION_SQLSTATE,
    PG_UNIQUE_VIOLATION_SQLSTATE,
)
from data.rotation_v2.constants import (
    RotationCheckinStatus,
    RotationFillReason,
    RotationFillStatus,
    RotationPlaytimeEndReason,
    RotationWakeKind,
)
from data.rotation_v2.errors import (
    RotationCheckinConflictError,
    RotationCheckinNotFoundError,
    RotationExclusivityConflictKind,
    RotationFillConflictKind,
    RotationFillRequestConflictError,
    RotationFillRequestNotFoundError,
    RotationNotFoundError,
    RotationPlaytimeSessionConflictError,
    RotationPlaytimeSessionNotFoundError,
    RotationSlotNotFoundError,
)
from data.rotation_v2.repositories.checkins import SqlAlchemyRotationCheckinRepository
from data.rotation_v2.repositories.fills import SqlAlchemyRotationFillRequestRepository
from data.rotation_v2.repositories.playtime import SqlAlchemyRotationPlaytimeRepository
from data.rotation_v2.repositories.wakes import SqlAlchemyRotationSchedulerWakeRepository
from data.rotation_v2.validators import (
    CloseFillRequestInput,
    ClosePlaytimeSessionInput,
    CreateCheckinInput,
    CreateFillRequestInput,
    GetRollingPlaytimeInput,
    PruneHistoryInput,
    ResolveCheckinInput,
    StartPlaytimeSessionInput,
    UpdateFillRequestProgressInput,
)
from tests.data.helpers import compile_pg
from tests.data.rotation_v2.repo_helpers import (
    make_checkin,
    make_fill_request,
    make_integrity_error,
    make_mock_session,
    make_playtime_session,
    make_playtime_total,
    make_result,
    utc,
)


def _scalars_result(items) -> MagicMock:
    res = MagicMock()
    res.all.return_value = list(items)
    return res


async def test_checkin_repo_lifecycle_and_atomic_resolve():
    session = make_mock_session()
    repo = SqlAlchemyRotationCheckinRepository(session)
    rot_id = uuid4()
    slot_id = uuid4()
    checkin = make_checkin(rotation_id=rot_id, slot_id=slot_id)

    session.scalar.return_value = checkin
    assert (await repo.get(checkin_id=checkin.id)) is not None

    session.scalars.return_value = _scalars_result([checkin])
    assert len(await repo.list_due_deadlines(as_of_utc=utc(7, 0))) == 1
    assert len(await repo.list_active_for_rotation(rotation_id=rot_id)) == 1

    created = await repo.create(
        CreateCheckinInput(
            rotation_id=rot_id,
            slot_id=slot_id,
            user_id=20,
            shift_start_utc=utc(7, 0),
            shift_end_utc=utc(9, 0),
            pinged_at=utc(6, 45),
            deadline_at=utc(6, 55),
        )
    )
    assert created.status is RotationCheckinStatus.PINGED

    session.flush = AsyncMock(
        side_effect=make_integrity_error(
            sqlstate=PG_UNIQUE_VIOLATION_SQLSTATE,
            constraint_name="uq_rotation_checkins_active_slot_start",
        )
    )
    with pytest.raises(RotationCheckinConflictError):
        await repo.create(
            CreateCheckinInput(
                rotation_id=rot_id,
                slot_id=slot_id,
                user_id=20,
                shift_start_utc=utc(7, 0),
                shift_end_utc=utc(9, 0),
                pinged_at=utc(6, 45),
                deadline_at=utc(6, 55),
            )
        )

    session.flush = AsyncMock(
        side_effect=make_integrity_error(
            sqlstate=PG_FOREIGN_KEY_VIOLATION_SQLSTATE,
            constraint_name="fk_rotation_checkins_rotation_slot",
        )
    )
    session.scalar.return_value = None
    with pytest.raises(RotationNotFoundError):
        await repo.create(
            CreateCheckinInput(
                rotation_id=rot_id,
                slot_id=slot_id,
                user_id=20,
                shift_start_utc=utc(7, 0),
                shift_end_utc=utc(9, 0),
                pinged_at=utc(6, 45),
                deadline_at=utc(6, 55),
            )
        )

    session.scalar.return_value = 1
    with pytest.raises(RotationSlotNotFoundError):
        await repo.create(
            CreateCheckinInput(
                rotation_id=rot_id,
                slot_id=slot_id,
                user_id=20,
                shift_start_utc=utc(7, 0),
                shift_end_utc=utc(9, 0),
                pinged_at=utc(6, 45),
                deadline_at=utc(6, 55),
            )
        )

    # Already-terminal resolve returns existing record without overwriting
    already_confirmed = make_checkin(
        rotation_id=rot_id,
        slot_id=slot_id,
        checkin_id=checkin.id,
        status=RotationCheckinStatus.CONFIRMED,
        resolved_at=utc(6, 48),
    )
    session.scalar.side_effect = [None, already_confirmed]
    resolved = await repo.resolve(
        ResolveCheckinInput(
            checkin_id=checkin.id,
            status=RotationCheckinStatus.DECLINED,
            resolved_at=utc(6, 52),
        )
    )
    assert resolved.status is RotationCheckinStatus.CONFIRMED

    session.scalar.side_effect = [None, None]
    with pytest.raises(RotationCheckinNotFoundError):
        await repo.resolve(
            ResolveCheckinInput(
                checkin_id=checkin.id,
                status=RotationCheckinStatus.EXPIRED,
                resolved_at=utc(6, 55),
            )
        )

    session.scalars.return_value = _scalars_result([checkin.id])
    assert await repo.cancel_all_for_rotation(rotation_id=rot_id, resolved_at=utc(6, 50)) == (checkin.id,)

    # set_message_id happy path (set + clear), active-status guard, invalid snowflake, and missing record
    session.scalar.side_effect = None
    session.scalar.return_value = checkin
    assert (await repo.set_message_id(checkin_id=checkin.id, message_id=999, curr_time=utc(6, 46))).id == checkin.id
    msg_sql, _ = compile_pg(session.scalar.await_args.args[0])
    assert "rotation_checkins.status =" in msg_sql
    assert (await repo.set_message_id(checkin_id=checkin.id, message_id=None, curr_time=utc(6, 46))).id == checkin.id
    with pytest.raises(ValueError, match="message_id"):
        await repo.set_message_id(checkin_id=checkin.id, message_id=0, curr_time=utc(6, 46))

    already_terminal = make_checkin(
        rotation_id=rot_id,
        slot_id=slot_id,
        checkin_id=checkin.id,
        status=RotationCheckinStatus.CONFIRMED,
        resolved_at=utc(6, 48),
    )
    already_terminal.message_id = 555
    session.scalar.side_effect = [None, already_terminal]
    untouched = await repo.set_message_id(checkin_id=checkin.id, message_id=None, curr_time=utc(6, 50))
    assert untouched.status is RotationCheckinStatus.CONFIRMED
    assert untouched.message_id == 555

    session.scalar.side_effect = [None, None]
    with pytest.raises(RotationCheckinNotFoundError):
        await repo.set_message_id(checkin_id=checkin.id, message_id=999, curr_time=utc(6, 46))


async def test_fill_repo_conflicts_progress_and_atomic_close():
    session = make_mock_session()
    repo = SqlAlchemyRotationFillRequestRepository(session)
    rot_id = uuid4()
    slot_id = uuid4()
    fill = make_fill_request(rotation_id=rot_id, slot_id=slot_id, next_ping_at=utc(6, 5))

    session.scalar.return_value = fill
    assert (await repo.get(fill_request_id=fill.id)) is not None

    session.scalars.return_value = _scalars_result([fill])
    assert len(await repo.list_active_for_rotation(rotation_id=rot_id)) == 1
    assert len(await repo.list_due_pings(as_of_utc=utc(6, 10))) == 1
    assert len(await repo.list_due_rollovers(as_of_utc=utc(6, 35))) == 1
    roll_sql, roll_params = compile_pg(session.scalars.await_args.args[0])
    assert "current_target_block_utc <" in roll_sql
    assert utc(6, 30) in roll_params.values()
    assert len(await repo.list_expired_active(as_of_utc=utc(8, 0))) == 1
    expired_sql, _ = compile_pg(session.scalars.await_args.args[0])
    assert "JOIN rotations ON rotations.id = rotation_fill_requests.rotation_id" in expired_sql
    assert "rotations.status =" in expired_sql

    payload = CreateFillRequestInput(
        rotation_id=rot_id,
        slot_id=slot_id,
        holder_user_id=20,
        reason=RotationFillReason.COVER_REQUESTED,
        gap_start_utc=utc(6, 0),
        gap_end_utc=utc(8, 0),
        current_target_block_utc=utc(6, 0),
        curr_time=utc(6, 0),
    )

    created_fill = await repo.create(payload)
    assert created_fill.status is RotationFillStatus.ACTIVE

    session.flush = AsyncMock(
        side_effect=make_integrity_error(
            sqlstate=PG_FOREIGN_KEY_VIOLATION_SQLSTATE,
            constraint_name="fk_rotation_fill_requests_rotation_slot",
        )
    )
    session.scalar.return_value = None
    with pytest.raises(RotationNotFoundError):
        await repo.create(payload)

    session.scalar.return_value = 1
    with pytest.raises(RotationSlotNotFoundError):
        await repo.create(payload)

    session.flush = AsyncMock(
        side_effect=make_integrity_error(
            sqlstate=PG_EXCLUSION_VIOLATION_SQLSTATE,
            constraint_name="excl_rotation_fill_requests_active_slot_gap",
        )
    )
    with pytest.raises(RotationFillRequestConflictError) as gap_exc:
        await repo.create(payload)
    assert gap_exc.value.conflict_kind is RotationFillConflictKind.SLOT_GAP

    session.flush = AsyncMock(
        side_effect=make_integrity_error(
            sqlstate=PG_UNIQUE_VIOLATION_SQLSTATE,
            constraint_name="uq_rotation_fill_requests_active_slot_holder",
        )
    )
    with pytest.raises(RotationFillRequestConflictError) as holder_exc:
        await repo.create(payload)
    assert holder_exc.value.conflict_kind is RotationFillConflictKind.ACTIVE_HOLDER

    # Update progress (no-op, active partial, closed guard, and missing)
    session.scalar.return_value = fill
    assert (
        await repo.update_progress(UpdateFillRequestProgressInput(fill_request_id=fill.id, curr_time=utc(6, 5)))
    ).id == fill.id
    updated = await repo.update_progress(
        UpdateFillRequestProgressInput(
            fill_request_id=fill.id,
            pinged_user_ids=(30, 31, 32),
            next_ping_at=None,
            curr_time=utc(6, 5),
        )
    )
    assert updated.id == fill.id
    prog_sql, _ = compile_pg(session.scalar.await_args.args[0])
    assert "rotation_fill_requests.status =" in prog_sql

    already_closed = make_fill_request(
        rotation_id=rot_id, slot_id=slot_id, fill_request_id=fill.id, status=RotationFillStatus.CANCELLED
    )
    session.scalar.side_effect = [None, already_closed]
    untouched = await repo.update_progress(
        UpdateFillRequestProgressInput(
            fill_request_id=fill.id,
            next_ping_at=utc(6, 10),
            curr_time=utc(6, 5),
        )
    )
    assert untouched.status is RotationFillStatus.CANCELLED

    session.scalar.side_effect = [None, None]
    with pytest.raises(RotationFillRequestNotFoundError):
        await repo.update_progress(
            UpdateFillRequestProgressInput(
                fill_request_id=fill.id,
                next_ping_at=utc(6, 10),
                curr_time=utc(6, 5),
            )
        )

    # Already-terminal close returns existing record without overwriting
    already_filled = make_fill_request(
        rotation_id=rot_id, slot_id=slot_id, fill_request_id=fill.id, status=RotationFillStatus.FILLED
    )
    session.scalar.side_effect = [None, already_filled]
    closed = await repo.close(
        CloseFillRequestInput(fill_request_id=fill.id, status=RotationFillStatus.CANCELLED, curr_time=utc(6, 20))
    )
    assert closed.status is RotationFillStatus.FILLED

    session.scalar.side_effect = [None, None]
    with pytest.raises(RotationFillRequestNotFoundError):
        await repo.close(
            CloseFillRequestInput(fill_request_id=fill.id, status=RotationFillStatus.EXPIRED, curr_time=utc(8, 0))
        )

    session.scalars.return_value = _scalars_result([fill.id])
    assert await repo.cancel_all_for_rotation(rotation_id=rot_id, curr_time=utc(6, 30)) == (fill.id,)


async def test_playtime_repo_no_double_counting_and_rolling_sql():
    session = make_mock_session()
    repo = SqlAlchemyRotationPlaytimeRepository(session)
    rot_id = uuid4()
    slot_id = uuid4()

    active = make_playtime_session(rotation_id=rot_id, slot_id=slot_id, started_at=utc(6, 0))
    session.scalar.return_value = active
    assert (await repo.get_active_for_slot(slot_id=slot_id)) is not None
    assert (await repo.get_active_for_user(server_id=100, user_id=20)) is not None
    session.scalars.return_value = _scalars_result([active])
    assert len(await repo.list_active_for_rotation(rotation_id=rot_id)) == 1

    # start_session happy path and FK error translation (missing rotation vs. missing slot)
    started = await repo.start_session(
        StartPlaytimeSessionInput(
            rotation_id=rot_id,
            server_id=100,
            slot_id=slot_id,
            user_id=20,
            started_at=utc(6, 0),
        )
    )
    assert started.is_active is True

    session.flush = AsyncMock(
        side_effect=make_integrity_error(
            sqlstate=PG_FOREIGN_KEY_VIOLATION_SQLSTATE,
            constraint_name="fk_rotation_playtime_sessions_rotation_server",
        )
    )
    with pytest.raises(RotationNotFoundError):
        await repo.start_session(
            StartPlaytimeSessionInput(
                rotation_id=rot_id,
                server_id=100,
                slot_id=slot_id,
                user_id=20,
                started_at=utc(6, 0),
            )
        )

    session.flush = AsyncMock(
        side_effect=make_integrity_error(
            sqlstate=PG_FOREIGN_KEY_VIOLATION_SQLSTATE,
            constraint_name="fk_rotation_playtime_sessions_rotation_slot",
        )
    )
    session.scalar.return_value = None
    with pytest.raises(RotationNotFoundError):
        await repo.start_session(
            StartPlaytimeSessionInput(
                rotation_id=rot_id,
                server_id=100,
                slot_id=slot_id,
                user_id=20,
                started_at=utc(6, 0),
            )
        )

    session.scalar.return_value = 1
    with pytest.raises(RotationSlotNotFoundError):
        await repo.start_session(
            StartPlaytimeSessionInput(
                rotation_id=rot_id,
                server_id=100,
                slot_id=slot_id,
                user_id=20,
                started_at=utc(6, 0),
            )
        )

    # Unique conflicts map cleanly to SLOT vs SERVER_USER
    session.flush = AsyncMock(
        side_effect=make_integrity_error(
            sqlstate=PG_UNIQUE_VIOLATION_SQLSTATE,
            constraint_name="uq_rotation_playtime_sessions_active_slot",
        )
    )
    with pytest.raises(RotationPlaytimeSessionConflictError) as slot_exc:
        await repo.start_session(
            StartPlaytimeSessionInput(
                rotation_id=rot_id,
                server_id=100,
                slot_id=slot_id,
                user_id=20,
                started_at=utc(6, 0),
            )
        )
    assert slot_exc.value.conflict_kind is RotationExclusivityConflictKind.SLOT

    session.flush = AsyncMock(
        side_effect=make_integrity_error(
            sqlstate=PG_UNIQUE_VIOLATION_SQLSTATE,
            constraint_name="uq_rotation_playtime_sessions_active_server_user",
        )
    )
    with pytest.raises(RotationPlaytimeSessionConflictError) as user_exc:
        await repo.start_session(
            StartPlaytimeSessionInput(
                rotation_id=rot_id,
                server_id=100,
                slot_id=slot_id,
                user_id=20,
                started_at=utc(6, 0),
            )
        )
    assert user_exc.value.conflict_kind is RotationExclusivityConflictKind.SERVER_USER

    # Closing an active session increments totals once
    closed_row = make_playtime_session(
        rotation_id=rot_id,
        slot_id=slot_id,
        session_id=active.id,
        started_at=utc(6, 0),
        ended_at=utc(6, 15),
        end_reason=RotationPlaytimeEndReason.DROPPED,
    )
    session.scalar.return_value = closed_row
    res = await repo.close_session(
        ClosePlaytimeSessionInput(
            session_id=active.id,
            ended_at=utc(6, 15),
            end_reason=RotationPlaytimeEndReason.DROPPED,
        )
    )
    assert res.elapsed_seconds(as_of_utc=utc(7, 0)) == 900
    assert session.execute.await_count == 1
    upsert_sql, _ = compile_pg(session.execute.await_args.args[0])
    assert "ON CONFLICT (rotation_id, user_id) DO UPDATE SET" in upsert_sql

    # Closing a 0-second session skips upserting permanent totals
    session.execute.reset_mock()
    zero_row = make_playtime_session(
        rotation_id=rot_id,
        slot_id=slot_id,
        session_id=uuid4(),
        started_at=utc(6, 0),
        ended_at=utc(6, 0),
        end_reason=RotationPlaytimeEndReason.DROPPED,
    )
    session.scalar.side_effect = None
    session.scalar.return_value = zero_row
    zero_res = await repo.close_session(
        ClosePlaytimeSessionInput(
            session_id=zero_row.id,
            ended_at=utc(6, 0),
            end_reason=RotationPlaytimeEndReason.DROPPED,
        )
    )
    assert zero_res.elapsed_seconds(as_of_utc=utc(7, 0)) == 0
    assert session.execute.await_count == 0

    # Closing an already-closed session does NOT increment totals again
    session.execute.reset_mock()
    session.scalar.side_effect = [None, closed_row]
    res_again = await repo.close_session(
        ClosePlaytimeSessionInput(
            session_id=active.id,
            ended_at=utc(6, 20),
            end_reason=RotationPlaytimeEndReason.SHIFT_ENDED,
        )
    )
    assert res_again.end_reason is RotationPlaytimeEndReason.DROPPED
    assert session.execute.await_count == 0

    session.scalar.side_effect = [None, None]
    with pytest.raises(RotationPlaytimeSessionNotFoundError):
        await repo.close_session(
            ClosePlaytimeSessionInput(
                session_id=uuid4(),
                ended_at=utc(6, 20),
                end_reason=RotationPlaytimeEndReason.SHIFT_ENDED,
            )
        )

    # Bulk close aggregates per user in one upsert
    session.scalar.side_effect = None
    session.execute.reset_mock()
    s1 = make_playtime_session(
        rotation_id=rot_id,
        slot_id=slot_id,
        user_id=20,
        started_at=utc(6, 0),
        ended_at=utc(6, 10),
        end_reason=RotationPlaytimeEndReason.ROTATION_STOPPED,
    )
    s2 = make_playtime_session(
        rotation_id=rot_id,
        slot_id=uuid4(),
        user_id=20,
        started_at=utc(6, 5),
        ended_at=utc(6, 10),
        end_reason=RotationPlaytimeEndReason.ROTATION_STOPPED,
    )
    session.scalars.return_value = _scalars_result([s2, s1])
    bulk_closed = await repo.close_all_for_rotation(
        rotation_id=rot_id,
        ended_at=utc(6, 10),
        end_reason=RotationPlaytimeEndReason.ROTATION_STOPPED,
    )
    assert len(bulk_closed) == 2
    assert session.execute.await_count == 1
    close_all_sql, _ = compile_pg(session.scalars.await_args.args[0])
    assert "greatest(rotation_playtime_sessions.started_at," in close_all_sql

    # Rolling playtime short-circuits empty window/users and compiles overlap SQL
    session.execute.reset_mock()
    assert (
        await repo.get_rolling_seconds(
            GetRollingPlaytimeInput(
                rotation_id=rot_id,
                window_start_utc=utc(6, 0),
                as_of_utc=utc(6, 0),
            )
        )
        == {}
    )
    assert (
        await repo.get_rolling_seconds(
            GetRollingPlaytimeInput(
                rotation_id=rot_id,
                window_start_utc=utc(6, 0),
                as_of_utc=utc(7, 0),
                user_ids=(),
            )
        )
        == {}
    )
    assert session.execute.await_count == 0

    session.execute.return_value = make_result(all_rows=[SimpleNamespace(user_id=20, total_seconds=1800)])
    rolling = await repo.get_rolling_seconds(
        GetRollingPlaytimeInput(
            rotation_id=rot_id,
            window_start_utc=utc(6, 0),
            as_of_utc=utc(7, 0),
            user_ids=(20,),
        )
    )
    assert rolling == {20: 1800}
    rolling_sql, _ = compile_pg(session.execute.await_args.args[0])
    assert "EXTRACT(epoch FROM" in rolling_sql

    # Totals short-circuits empty user_ids
    session.scalars.reset_mock()
    assert await repo.get_totals(rotation_id=rot_id, user_ids=()) == ()
    assert session.scalars.await_count == 0

    session.scalars.return_value = _scalars_result([make_playtime_total(rotation_id=rot_id, user_id=20)])
    totals = await repo.get_totals(rotation_id=rot_id)
    assert totals[0].total_seconds == 3600


async def test_wake_repo_union_all_offsets_tiebreak_and_prune():
    session = make_mock_session()
    with pytest.raises(ValueError, match="checkin_lead"):
        SqlAlchemyRotationSchedulerWakeRepository(session, checkin_lead=timedelta(0))
    with pytest.raises(ValueError, match="horizon_replenish_threshold"):
        SqlAlchemyRotationSchedulerWakeRepository(session, horizon_replenish_threshold=timedelta(seconds=-1))

    repo = SqlAlchemyRotationSchedulerWakeRepository(session)
    rot_id = uuid4()
    target_a = uuid4()
    target_b = uuid4()

    session.execute.return_value = make_result(all_rows=[])
    assert await repo.get_next_wake(as_of_utc=utc(6, 12)) is None
    union_sql, union_params = compile_pg(session.execute.await_args.args[0])
    branches = union_sql.split("UNION ALL")
    assert len(branches) == 10
    checkin_sql = branches[0]
    assert "rotation_blocks.block_start_utc >=" in checkin_sql
    assert "rotation_blocks_1.state !=" not in checkin_sql
    assert "rotation_blocks_1.block_start_utc >=" in checkin_sql
    assert "rotation_checkins.user_id = rotation_blocks.user_id" in checkin_sql
    playtime_end_sql = branches[8]
    assert "JOIN rotation_blocks ON" in playtime_end_sql
    assert "NOT (EXISTS (" in playtime_end_sql
    assert "starts_new_stint IS false" in playtime_end_sql
    playtime_next_start_sql = branches[9]
    assert "rotation_blocks.starts_new_stint IS true" in playtime_next_start_sql
    assert "NOT (EXISTS (" in playtime_next_start_sql
    assert utc(6, 0) in union_params.values()

    # checkin_due subtracts 15m; horizon_replenish subtracts 18h; fill_block_rollover adds 30m
    session.execute.return_value = make_result(
        all_rows=[
            SimpleNamespace(
                wake_kind=RotationWakeKind.CHECKIN_DUE.value,
                raw_ts=utc(6, 30),
                rotation_id=rot_id,
                target_id=target_a,
            ),
            SimpleNamespace(
                wake_kind=RotationWakeKind.FILL_EXPIRE.value,
                raw_ts=utc(6, 15),
                rotation_id=rot_id,
                target_id=target_b,
            ),
            SimpleNamespace(
                wake_kind=RotationWakeKind.FILL_BLOCK_ROLLOVER.value,
                raw_ts=utc(6, 0),
                rotation_id=rot_id,
                target_id=target_a,
            ),
            SimpleNamespace(
                wake_kind=RotationWakeKind.HORIZON_REPLENISH.value,
                raw_ts=utc(0, 15, day=21),
                rotation_id=rot_id,
                target_id=None,
            ),
        ]
    )
    earliest = await repo.get_next_wake(as_of_utc=utc(6, 0))
    assert earliest is not None
    # Both CHECKIN_DUE (06:30 - 15m) and FILL_EXPIRE (06:15) and HORIZON_REPLENISH (00:15 next day - 18h)
    # resolve to 06:15; FILL_EXPIRE has the highest priority among them.
    assert earliest.wake_kind is RotationWakeKind.FILL_EXPIRE
    assert earliest.wake_at_utc == utc(6, 15)

    # Prune runs 5 deletes preserving active check-ins, fills, and sessions
    session.execute.reset_mock()
    session.execute.side_effect = [
        make_result(rowcount=1),
        make_result(rowcount=2),
        make_result(rowcount=3),
        make_result(rowcount=4),
        make_result(rowcount=5),
    ]
    pruned = await repo.prune_history(
        PruneHistoryInput(
            curr_time=utc(6, 0),
            blocks_before_utc=utc(6, 0, day=19),
            checkins_before_utc=utc(6, 0, day=19),
            fills_before_utc=utc(6, 0, day=19),
            opt_outs_before_utc=utc(6, 0, day=19),
            playtime_sessions_before_utc=utc(6, 0, day=6),
        )
    )
    assert (
        pruned.deleted_blocks_count,
        pruned.deleted_checkins_count,
        pruned.deleted_fill_requests_count,
        pruned.deleted_opt_outs_count,
        pruned.deleted_playtime_sessions_count,
    ) == (1, 2, 3, 4, 5)
    blocks_sql, _ = compile_pg(session.execute.await_args_list[0].args[0])
    checkins_sql, _ = compile_pg(session.execute.await_args_list[1].args[0])
    fills_sql, _ = compile_pg(session.execute.await_args_list[2].args[0])
    sessions_sql, _ = compile_pg(session.execute.await_args_list[4].args[0])
    assert "NOT (EXISTS (" in blocks_sql
    assert "rotation_playtime_sessions.ended_at IS NULL" in blocks_sql
    assert "rotation_playtime_sessions.slot_id = rotation_blocks.slot_id" in blocks_sql
    assert "rotation_playtime_sessions.user_id = rotation_blocks.user_id" in blocks_sql
    assert "rotation_blocks.block_start_utc + " in blocks_sql
    assert " > rotation_playtime_sessions.started_at" in blocks_sql
    assert "rotation_checkins.status !=" in checkins_sql
    assert "rotation_fill_requests.status !=" in fills_sql
    assert "rotation_playtime_sessions.ended_at IS NOT NULL" in sessions_sql
