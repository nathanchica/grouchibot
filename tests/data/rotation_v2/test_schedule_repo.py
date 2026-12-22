"""SQL compilation and behavior tests for `SqlAlchemyRotationScheduleRepository`."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from data.common.errors import PG_FOREIGN_KEY_VIOLATION_SQLSTATE, PG_UNIQUE_VIOLATION_SQLSTATE
from data.rotation_v2.constants import (
    RotationBlockSource,
    RotationBlockState,
    RotationOptOutReason,
)
from data.rotation_v2.errors import (
    RotationBlockConflictError,
    RotationExclusivityConflictKind,
    RotationNotFoundError,
    RotationSlotNotFoundError,
)
from data.rotation_v2.repositories.schedule import SqlAlchemyRotationScheduleRepository
from data.rotation_v2.validators import (
    DeleteBlocksFromInput,
    DeleteBlocksInput,
    DeleteOptOutsInput,
    DeleteUserBlocksFromInput,
    GetBlocksInput,
    GetSchedulingSnapshotInput,
    RecordOptOutsInput,
    RotationBlockWrite,
    RotationOptOutWrite,
    UpdateBlocksStateInput,
    UpsertBlocksInput,
)
from tests.data.helpers import compile_pg
from tests.data.rotation_v2.repo_helpers import (
    make_block,
    make_integrity_error,
    make_member,
    make_mock_session,
    make_opt_out,
    make_result,
    make_rotation,
    make_slot,
    make_team,
    utc,
)


def _scalars_result(items) -> MagicMock:
    res = MagicMock()
    res.all.return_value = list(items)
    return res


async def test_schedule_repo_reads_and_snapshot():
    session = make_mock_session()
    repo = SqlAlchemyRotationScheduleRepository(session)
    rot_id = uuid4()
    team_id = uuid4()
    slot_id = uuid4()

    block = make_block(rotation_id=rot_id, slot_id=slot_id, block_start_utc=utc(7, 0))
    session.scalars.return_value = _scalars_result([block])
    got = await repo.get_blocks(
        GetBlocksInput(
            rotation_id=rot_id,
            server_id=100,
            start_utc=utc(6, 0),
            end_utc=utc(10, 0),
            team_id=team_id,
            slot_id=slot_id,
            user_id=20,
        )
    )
    assert len(got) == 1
    assert got[0].block_start_utc == utc(7, 0)
    gb_sql, _ = compile_pg(session.scalars.await_args.args[0])
    assert "JOIN rotation_slots" in gb_sql
    assert "rotation_slots.team_id =" in gb_sql

    # Empty range guard returns () without querying; inverted or unaligned ranges are rejected
    session.scalars.reset_mock()
    assert await repo.get_user_server_blocks(server_id=100, user_id=20, start_utc=utc(8, 0), end_utc=utc(8, 0)) == ()
    assert session.scalars.await_count == 0
    with pytest.raises(ValueError, match="end_utc must be on or after start_utc"):
        await repo.get_user_server_blocks(server_id=100, user_id=20, start_utc=utc(9, 0), end_utc=utc(8, 0))
    with pytest.raises(ValueError, match="start_utc"):
        await repo.get_user_server_blocks(server_id=100, user_id=20, start_utc=utc(8, 12), end_utc=utc(9, 0))
    with pytest.raises(ValueError, match="end_utc"):
        await repo.get_user_server_blocks(server_id=100, user_id=20, start_utc=utc(8, 0), end_utc=utc(9, 15))

    session.scalars.return_value = _scalars_result([block])
    server_blocks = await repo.get_user_server_blocks(
        server_id=100, user_id=20, start_utc=utc(6, 0), end_utc=utc(10, 0)
    )
    assert len(server_blocks) == 1
    usb_sql, _ = compile_pg(session.scalars.await_args.args[0])
    assert "rotation_blocks.server_id =" in usb_sql and "rotation_blocks.user_id =" in usb_sql

    # Snapshot raises when rotation is missing
    session.scalar.return_value = None
    with pytest.raises(RotationNotFoundError):
        await repo.get_scheduling_snapshot(
            GetSchedulingSnapshotInput(
                rotation_id=rot_id,
                server_id=100,
                window_start_utc=utc(6, 0),
                window_end_utc=utc(18, 0),
                history_start_utc=utc(0, 0, day=13),
                as_of_utc=utc(6, 0),
            )
        )

    # Full snapshot loads teams, slots, members, blocks, other blocks, opt-outs, and rolling playtime
    rotation = make_rotation(rotation_id=rot_id)
    team = make_team(rotation_id=rot_id, team_id=team_id)
    slot = make_slot(rotation_id=rot_id, team_id=team_id, slot_id=slot_id, priority_user_ids=(20,))
    member = make_member(rotation_id=rot_id, user_id=20)
    opt_out = make_opt_out(rotation_id=rot_id, user_id=20, block_start_utc=utc(9, 0))

    session.scalar.return_value = rotation
    session.scalars.side_effect = [
        _scalars_result([team]),
        _scalars_result([slot]),
        _scalars_result([member]),
        _scalars_result([block]),
        _scalars_result([]),
        _scalars_result([opt_out]),
    ]
    session.execute.return_value = make_result(all_rows=[SimpleNamespace(user_id=20, total_seconds=3600)])

    snapshot = await repo.get_scheduling_snapshot(
        GetSchedulingSnapshotInput(
            rotation_id=rot_id,
            server_id=100,
            window_start_utc=utc(6, 0),
            window_end_utc=utc(18, 0),
            history_start_utc=utc(0, 0, day=13),
            as_of_utc=utc(6, 0),
        )
    )
    assert snapshot.rotation.id == rot_id
    assert len(snapshot.teams) == 1
    assert len(snapshot.slots) == 1
    assert snapshot.rolling_7d_playtime_seconds == ((20, 3600),)
    other_blocks_sql, _ = compile_pg(session.scalars.await_args_list[-2].args[0])
    assert "rotations.server_id =" in other_blocks_sql
    assert "rotations.status =" in other_blocks_sql


async def test_schedule_repo_upsert_blocks_and_error_translation():
    session = make_mock_session()
    repo = SqlAlchemyRotationScheduleRepository(session)
    rot_id = uuid4()
    other_rot_id = uuid4()
    slot_id = uuid4()
    other_slot_id = uuid4()

    block_write = RotationBlockWrite(
        slot_id=slot_id,
        block_start_utc=utc(7, 0),
        user_id=20,
        source=RotationBlockSource.AUTO,
        state=RotationBlockState.UNCONFIRMED,
    )
    payload = UpsertBlocksInput(rotation_id=rot_id, server_id=100, blocks=(block_write,), curr_time=utc(6, 0))
    persisted = make_block(rotation_id=rot_id, slot_id=slot_id, block_start_utc=utc(7, 0))
    session.scalars.return_value = _scalars_result([persisted])

    upserted = await repo.upsert_blocks(payload)
    assert len(upserted) == 1
    sql, _ = compile_pg(session.scalars.await_args.args[0])
    assert "ON CONFLICT (slot_id, block_start_utc) DO UPDATE SET" in sql
    assert "rotation_id = excluded.rotation_id" in sql
    assert "server_id = excluded.server_id" in sql

    # Server-user double-booking conflict identifies the conflicting existing block
    conflict_row = make_block(rotation_id=other_rot_id, slot_id=other_slot_id, block_start_utc=utc(7, 0), user_id=20)
    session.scalars.side_effect = [
        make_integrity_error(
            sqlstate=PG_UNIQUE_VIOLATION_SQLSTATE,
            constraint_name="uq_rotation_blocks_server_user_block",
        ),
        _scalars_result([conflict_row]),
    ]
    with pytest.raises(RotationBlockConflictError) as conflict_exc:
        await repo.upsert_blocks(payload)
    assert conflict_exc.value.conflict_kind is RotationExclusivityConflictKind.SERVER_USER
    assert conflict_exc.value.conflict_rotation_id == other_rot_id
    assert conflict_exc.value.slot_id == other_slot_id
    assert session.scalars.await_args.args[0].get_execution_options().get("populate_existing") is True

    # Slot PK conflict maps to SLOT conflict kind
    session.scalars.side_effect = [
        make_integrity_error(
            sqlstate=PG_UNIQUE_VIOLATION_SQLSTATE,
            constraint_name="pk_rotation_blocks",
        ),
    ]
    with pytest.raises(RotationBlockConflictError) as slot_pk_exc:
        await repo.upsert_blocks(payload)
    assert slot_pk_exc.value.conflict_kind is RotationExclusivityConflictKind.SLOT

    # Missing rotation FK error maps to RotationNotFoundError
    session.scalars.side_effect = [
        make_integrity_error(
            sqlstate=PG_FOREIGN_KEY_VIOLATION_SQLSTATE,
            constraint_name="fk_rotation_blocks_rotation_server",
        ),
    ]
    with pytest.raises(RotationNotFoundError):
        await repo.upsert_blocks(payload)

    # Missing slot FK error checks rotation existence first
    session.scalar.return_value = None
    session.scalars.side_effect = [
        make_integrity_error(
            sqlstate=PG_FOREIGN_KEY_VIOLATION_SQLSTATE,
            constraint_name="fk_rotation_blocks_rotation_slot",
        ),
    ]
    with pytest.raises(RotationNotFoundError):
        await repo.upsert_blocks(payload)

    session.scalar.return_value = 1
    session.scalars.side_effect = [
        make_integrity_error(
            sqlstate=PG_FOREIGN_KEY_VIOLATION_SQLSTATE,
            constraint_name="fk_rotation_blocks_rotation_slot",
        ),
        _scalars_result([]),
    ]
    with pytest.raises(RotationSlotNotFoundError) as slot_exc:
        await repo.upsert_blocks(payload)
    assert slot_exc.value.slot_id == slot_id


async def test_schedule_repo_deletes_state_updates_and_opt_outs():
    session = make_mock_session()
    repo = SqlAlchemyRotationScheduleRepository(session)
    rot_id = uuid4()
    slot_id = uuid4()
    b1 = make_block(rotation_id=rot_id, slot_id=slot_id, block_start_utc=utc(7, 0))
    b2 = make_block(rotation_id=rot_id, slot_id=slot_id, block_start_utc=utc(7, 30))

    session.scalars.return_value = _scalars_result([b2, b1])
    deleted = await repo.delete_blocks(
        DeleteBlocksInput(
            rotation_id=rot_id,
            server_id=100,
            slot_id=slot_id,
            block_starts_utc=(utc(7, 0), utc(7, 30)),
        )
    )
    assert [r.block_start_utc for r in deleted] == [utc(7, 0), utc(7, 30)]

    session.execute.return_value = make_result(rowcount=5)
    assert (
        await repo.delete_blocks_from(DeleteBlocksFromInput(rotation_id=rot_id, server_id=100, from_utc=utc(7, 0))) == 5
    )

    session.scalars.return_value = _scalars_result([b1])
    user_deleted = await repo.delete_user_blocks_from(
        DeleteUserBlocksFromInput(rotation_id=rot_id, server_id=100, user_id=20, from_utc=utc(7, 0))
    )
    assert len(user_deleted) == 1

    session.scalars.return_value = _scalars_result([b1])
    updated = await repo.update_blocks_state(
        UpdateBlocksStateInput(
            rotation_id=rot_id,
            server_id=100,
            slot_id=slot_id,
            block_starts_utc=(utc(7, 0),),
            new_state=RotationBlockState.CONFIRMED,
            curr_time=utc(6, 50),
        )
    )
    assert len(updated) == 1

    # Opt-outs: grid alignment, empty range, non-empty SQL, record idempotent, delete with reason filter
    with pytest.raises(ValueError, match="start_utc"):
        await repo.list_opt_outs(rotation_id=rot_id, start_utc=utc(8, 12), end_utc=utc(9, 0))
    with pytest.raises(ValueError, match="end_utc"):
        await repo.list_opt_outs(rotation_id=rot_id, start_utc=utc(8, 0), end_utc=utc(9, 5))
    with pytest.raises(ValueError, match="end_utc must be on or after start_utc"):
        await repo.list_opt_outs(rotation_id=rot_id, start_utc=utc(9, 0), end_utc=utc(8, 0))
    assert await repo.list_opt_outs(rotation_id=rot_id, start_utc=utc(8, 0), end_utc=utc(8, 0)) == ()
    session.scalars.return_value = _scalars_result([make_opt_out(rotation_id=rot_id, user_id=20)])
    listed_opt_outs = await repo.list_opt_outs(rotation_id=rot_id, start_utc=utc(6, 0), end_utc=utc(9, 0), user_id=20)
    assert len(listed_opt_outs) == 1
    opt_list_sql, _ = compile_pg(session.scalars.await_args.args[0])
    assert "rotation_opt_outs.user_id =" in opt_list_sql

    session.execute.return_value = make_result(rowcount=1)
    inserted_count = await repo.record_opt_outs(
        RecordOptOutsInput(
            opt_outs=(
                RotationOptOutWrite(
                    rotation_id=rot_id,
                    user_id=20,
                    block_start_utc=utc(7, 0),
                    reason=RotationOptOutReason.COVER_REQUESTED,
                ),
            ),
            curr_time=utc(6, 0),
        )
    )
    assert inserted_count == 1
    opt_sql, _ = compile_pg(session.execute.await_args.args[0])
    assert "ON CONFLICT (rotation_id, user_id, block_start_utc) DO NOTHING" in opt_sql

    session.execute.return_value = make_result(rowcount=1)
    cleared = await repo.delete_opt_outs(
        DeleteOptOutsInput(
            rotation_id=rot_id,
            user_id=20,
            block_starts_utc=(utc(7, 0),),
            reasons=(RotationOptOutReason.COVER_REQUESTED,),
        )
    )
    assert cleared == 1
    del_sql, _ = compile_pg(session.execute.await_args.args[0])
    assert "rotation_opt_outs.reason IN" in del_sql

    session.execute = AsyncMock(side_effect=make_integrity_error(sqlstate=PG_FOREIGN_KEY_VIOLATION_SQLSTATE))
    with pytest.raises(RotationNotFoundError):
        await repo.record_opt_outs(
            RecordOptOutsInput(
                opt_outs=(
                    RotationOptOutWrite(
                        rotation_id=rot_id,
                        user_id=20,
                        block_start_utc=utc(7, 0),
                        reason=RotationOptOutReason.CHECKIN_DECLINED,
                    ),
                ),
                curr_time=utc(6, 0),
            )
        )
