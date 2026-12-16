from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from data.rotation.constants import (
    RotationCheckinStatus,
    RotationFillStatus,
    RotationShiftSource,
    RotationStatus,
)
from data.rotation.executors.scheduling import (
    apply_rotation_shift_diff,
    cancel_active_fill_requests_for_rotation,
    clear_all_rotation_slot_seeds,
    delete_opt_outs_for_rotation,
    delete_rotation_shifts_from,
    select_other_running_server_shifts_in_window,
    select_rotation_opt_outs_in_window,
    select_rotation_shifts_in_window,
    select_running_rotations_for_server,
    truncate_and_delete_shifts_on_stop,
    update_rotation_lifecycle_state,
)
from data.rotation.models import RotationShift
from data.rotation.types import RotationShiftEndUpdate, RotationShiftWrite, RunningRotationRef


def _compile_pg(statement: object) -> tuple[str, dict[str, object]]:
    compiled = statement.compile(dialect=postgresql.dialect())  # type: ignore[attr-defined]
    return " ".join(str(compiled).split()), dict(compiled.params)


def _mock_session() -> MagicMock:
    session = MagicMock(spec=AsyncSession)
    session.scalar = AsyncMock()
    session.scalars = AsyncMock()
    session.execute = AsyncMock()
    session.flush = AsyncMock()
    session.add = MagicMock()
    session.expunge = MagicMock()
    return session


async def test_select_rotation_shifts_in_window_sql_and_empty_guard() -> None:
    rid = uuid4()
    t0 = datetime(2026, 12, 16, 10, 0, tzinfo=UTC)
    t1 = datetime(2026, 12, 16, 18, 0, tzinfo=UTC)
    session = _mock_session()

    assert await select_rotation_shifts_in_window(session=session, rotation_id=rid, start_utc=t0, end_utc=t0) == []
    assert session.scalars.await_count == 0

    shift = MagicMock(spec=RotationShift)
    scalars_res = MagicMock()
    scalars_res.all.return_value = [shift]
    session.scalars.return_value = scalars_res

    rows = await select_rotation_shifts_in_window(session=session, rotation_id=rid, start_utc=t0, end_utc=t1)
    assert rows == [shift]

    sql, params = _compile_pg(session.scalars.await_args.args[0])
    assert "FROM rotation_shifts" in sql
    assert "rotation_shifts.rotation_id =" in sql
    assert "rotation_shifts.end_utc >" in sql
    assert "rotation_shifts.start_utc <" in sql
    assert "ORDER BY rotation_shifts.start_utc ASC, rotation_shifts.slot_id ASC, rotation_shifts.id ASC" in sql
    assert list(params.values()) == [rid, t0, t1]


async def test_select_other_running_server_shifts_in_window_filters_running_and_self() -> None:
    rid = uuid4()
    t0 = datetime(2026, 12, 16, 10, 0, tzinfo=UTC)
    t1 = datetime(2026, 12, 16, 18, 0, tzinfo=UTC)
    session = _mock_session()

    assert (
        await select_other_running_server_shifts_in_window(
            session=session,
            server_id=111,
            exclude_rotation_id=rid,
            start_utc=t1,
            end_utc=t0,
        )
        == []
    )

    scalars_res = MagicMock()
    scalars_res.all.return_value = []
    session.scalars.return_value = scalars_res

    await select_other_running_server_shifts_in_window(
        session=session,
        server_id=111,
        exclude_rotation_id=rid,
        start_utc=t0,
        end_utc=t1,
    )

    sql, params = _compile_pg(session.scalars.await_args.args[0])
    assert "JOIN rotations ON rotations.id = rotation_shifts.rotation_id" in sql
    assert "rotations.server_id =" in sql
    assert "rotations.status =" in sql
    assert "rotations.id !=" in sql
    assert "rotation_shifts.end_utc >" in sql
    assert "rotation_shifts.start_utc <" in sql
    assert list(params.values()) == [111, RotationStatus.RUNNING, rid, t0, t1]


async def test_select_rotation_opt_outs_and_running_rotations() -> None:
    rid1 = uuid4()
    rid2 = uuid4()
    t0 = datetime(2026, 12, 16, 10, 0, tzinfo=UTC)
    t1 = datetime(2026, 12, 16, 18, 0, tzinfo=UTC)
    session = _mock_session()

    assert await select_rotation_opt_outs_in_window(session=session, rotation_id=rid1, start_utc=t0, end_utc=t0) == []

    scalars_res = MagicMock()
    scalars_res.all.return_value = []
    session.scalars.return_value = scalars_res
    await select_rotation_opt_outs_in_window(session=session, rotation_id=rid1, start_utc=t0, end_utc=t1)
    opt_sql, opt_params = _compile_pg(session.scalars.await_args.args[0])
    assert "FROM rotation_opt_outs" in opt_sql
    assert "rotation_opt_outs.end_utc >" in opt_sql
    assert "rotation_opt_outs.start_utc <" in opt_sql
    assert list(opt_params.values()) == [rid1, t0, t1]

    exec_res = MagicMock()
    exec_res.all.return_value = [
        SimpleNamespace(id=rid1, started_at=t0),
        SimpleNamespace(id=rid2, started_at=None),
    ]
    session.execute.return_value = exec_res
    refs = await select_running_rotations_for_server(session=session, server_id=222)
    assert refs == [
        RunningRotationRef(rotation_id=rid1, started_at=t0),
        RunningRotationRef(rotation_id=rid2, started_at=None),
    ]
    run_sql, run_params = _compile_pg(session.execute.await_args.args[0])
    assert "FROM rotations" in run_sql
    assert "rotations.server_id =" in run_sql
    assert "rotations.status =" in run_sql
    assert "ORDER BY rotations.started_at ASC NULLS LAST, rotations.id ASC" in run_sql
    assert list(run_params.values()) == [222, RotationStatus.RUNNING]


async def test_clear_all_rotation_slot_seeds_updates_and_returns_slot_ids() -> None:
    rid = uuid4()
    slot_a = uuid4()
    slot_b = uuid4()
    now = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
    session = _mock_session()

    exec_res = MagicMock()
    exec_res.scalars.return_value.all.return_value = [slot_a, slot_b]
    session.execute.return_value = exec_res

    cleared = await clear_all_rotation_slot_seeds(session=session, rotation_id=rid, curr_time=now)
    assert cleared == [slot_a, slot_b]

    sql, params = _compile_pg(session.execute.await_args.args[0])
    assert "UPDATE rotation_slots" in sql
    assert params["seeded_user_id"] is None
    assert params["seeded_duration_seconds"] is None
    assert "rotation_slots.seeded_user_id IS NOT NULL" in sql
    assert "RETURNING rotation_slots.id" in sql


async def test_apply_rotation_shift_diff_executes_in_gist_safe_order() -> None:
    rid = uuid4()
    slot_id = uuid4()
    del_id = uuid4()
    shrink_id = uuid4()
    extend_id = uuid4()
    noop_id = uuid4()
    now = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
    session = _mock_session()

    # Empty diff exits early without touching session.
    assert await apply_rotation_shift_diff(session=session, rotation_id=rid, server_id=111, curr_time=now) == (
        0,
        0,
        [],
    )
    assert session.execute.await_count == 0

    # Track exact statement/flush execution order across phases.
    events: list[str] = []

    async def _execute_side_effect(stmt: object) -> MagicMock:
        sql, _ = _compile_pg(stmt)
        res = MagicMock()
        if sql.startswith("SELECT rotation_shifts.id"):
            events.append("select_bounds")
            res.all.return_value = [
                SimpleNamespace(
                    id=shrink_id,
                    start_utc=now - timedelta(hours=2),
                    end_utc=now + timedelta(hours=4),
                ),
                SimpleNamespace(
                    id=extend_id,
                    start_utc=now - timedelta(hours=1),
                    end_utc=now + timedelta(hours=1),
                ),
                SimpleNamespace(
                    id=noop_id,
                    start_utc=now - timedelta(hours=1),
                    end_utc=now + timedelta(hours=2),
                ),
            ]
        elif sql.startswith("DELETE FROM rotation_shifts"):
            events.append("delete")
            res.rowcount = 1
        elif sql.startswith("UPDATE rotation_shifts"):
            events.append("update")
            res.rowcount = 1
        elif sql.startswith("INSERT INTO rotation_shifts"):
            events.append("insert")
            res.rowcount = 1
        return res

    async def _flush_side_effect() -> None:
        events.append("flush")

    session.execute.side_effect = _execute_side_effect
    session.flush.side_effect = _flush_side_effect

    new_shift = RotationShiftWrite(
        slot_id=slot_id,
        user_id=999,
        start_utc=now + timedelta(hours=3),
        end_utc=now + timedelta(hours=5),
        source=RotationShiftSource.AUTO,
        checkin_status=RotationCheckinStatus.PENDING,
    )

    deleted_count, updated_count, inserted = await apply_rotation_shift_diff(
        session=session,
        rotation_id=rid,
        server_id=111,
        curr_time=now,
        delete_shift_ids=[del_id, del_id],
        end_updates=[
            RotationShiftEndUpdate(shift_id=shrink_id, new_end_utc=now + timedelta(hours=2)),
            RotationShiftEndUpdate(shift_id=extend_id, new_end_utc=now + timedelta(hours=3)),
            RotationShiftEndUpdate(shift_id=noop_id, new_end_utc=now + timedelta(hours=2)),
        ],
        new_shifts=[new_shift],
    )

    assert deleted_count == 1
    assert updated_count == 2  # noop_id is skipped cleanly
    assert len(inserted) == 1
    assert inserted[0].rotation_id == rid
    assert inserted[0].server_id == 111
    assert inserted[0].slot_id == slot_id
    assert inserted[0].user_id == 999
    assert inserted[0].created_at == now
    assert inserted[0].updated_at == now

    # Verify strict GiST-safe ordering: select -> delete -> shrink update -> flush -> extend update -> insert -> flush.
    assert events == ["select_bounds", "delete", "update", "flush", "update", "insert", "flush"]

    # Verify shrink update happened before first flush and extend update happened after first flush.
    update_calls = [
        _compile_pg(call.args[0])
        for call in session.execute.await_args_list
        if _compile_pg(call.args[0])[0].startswith("UPDATE rotation_shifts")
    ]
    assert len(update_calls) == 2
    assert shrink_id in update_calls[0][1].values()
    assert extend_id in update_calls[1][1].values()

    insert_calls = [
        _compile_pg(call.args[0])
        for call in session.execute.await_args_list
        if _compile_pg(call.args[0])[0].startswith("INSERT INTO rotation_shifts")
    ]
    assert len(insert_calls) == 1
    _, insert_params = insert_calls[0]
    assert inserted[0].id in insert_params.values()
    assert rid in insert_params.values()
    assert slot_id in insert_params.values()
    assert 111 in insert_params.values()
    assert 999 in insert_params.values()
    assert RotationShiftSource.AUTO in insert_params.values()
    assert RotationCheckinStatus.PENDING in insert_params.values()


async def test_apply_rotation_shift_diff_validates_ownership_and_duration() -> None:
    rid = uuid4()
    missing_id = uuid4()
    shift_id = uuid4()
    now = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
    session = _mock_session()

    missing_res = MagicMock()
    missing_res.all.return_value = []
    session.execute.return_value = missing_res

    with pytest.raises(ValueError, match="does not belong to rotation"):
        await apply_rotation_shift_diff(
            session=session,
            rotation_id=rid,
            server_id=111,
            curr_time=now,
            end_updates=[RotationShiftEndUpdate(shift_id=missing_id, new_end_utc=now + timedelta(hours=1))],
        )

    bounds_res = MagicMock()
    bounds_res.all.return_value = [
        SimpleNamespace(
            id=shift_id,
            start_utc=now,
            end_utc=now + timedelta(hours=4),
        )
    ]
    session.execute.return_value = bounds_res

    with pytest.raises(ValueError, match="after start_utc"):
        await apply_rotation_shift_diff(
            session=session,
            rotation_id=rid,
            server_id=111,
            curr_time=now,
            end_updates=[RotationShiftEndUpdate(shift_id=shift_id, new_end_utc=now)],
        )

    with pytest.raises(ValueError, match="18 hours"):
        await apply_rotation_shift_diff(
            session=session,
            rotation_id=rid,
            server_id=111,
            curr_time=now,
            end_updates=[RotationShiftEndUpdate(shift_id=shift_id, new_end_utc=now + timedelta(hours=19))],
        )

    with pytest.raises(ValueError, match="duplicate shift_id"):
        await apply_rotation_shift_diff(
            session=session,
            rotation_id=rid,
            server_id=111,
            curr_time=now,
            end_updates=[
                RotationShiftEndUpdate(shift_id=shift_id, new_end_utc=now + timedelta(hours=2)),
                RotationShiftEndUpdate(shift_id=shift_id, new_end_utc=now + timedelta(hours=3)),
            ],
        )

    with pytest.raises(ValueError, match="both delete_shift_ids and end_updates"):
        await apply_rotation_shift_diff(
            session=session,
            rotation_id=rid,
            server_id=111,
            curr_time=now,
            delete_shift_ids=[shift_id],
            end_updates=[RotationShiftEndUpdate(shift_id=shift_id, new_end_utc=now + timedelta(hours=2))],
        )


async def test_stop_cleanup_executors() -> None:
    rid = uuid4()
    fill_id = uuid4()
    now = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
    session = _mock_session()

    trunc_res = MagicMock(rowcount=2)
    del_res = MagicMock(rowcount=5)
    session.execute.side_effect = [trunc_res, del_res]

    truncated, deleted = await truncate_and_delete_shifts_on_stop(session=session, rotation_id=rid, curr_time=now)
    assert (truncated, deleted) == (2, 5)

    trunc_sql, trunc_params = _compile_pg(session.execute.await_args_list[0].args[0])
    assert "UPDATE rotation_shifts" in trunc_sql
    assert "rotation_shifts.start_utc <" in trunc_sql
    assert "rotation_shifts.end_utc >" in trunc_sql
    assert RotationCheckinStatus.NOT_REQUIRED in trunc_params.values()

    del_sql, del_params = _compile_pg(session.execute.await_args_list[1].args[0])
    assert "DELETE FROM rotation_shifts" in del_sql
    assert "rotation_shifts.start_utc >=" in del_sql
    assert list(del_params.values()) == [rid, now]

    # Standalone delete_rotation_shifts_from
    session.execute.side_effect = [MagicMock(rowcount=3)]
    assert await delete_rotation_shifts_from(session=session, rotation_id=rid, from_utc=now) == 3

    # Cancel active fill requests
    fill_res = MagicMock()
    fill_res.scalars.return_value.all.return_value = [fill_id]
    session.execute.side_effect = [fill_res]
    cancelled = await cancel_active_fill_requests_for_rotation(session=session, rotation_id=rid, curr_time=now)
    assert cancelled == [fill_id]
    fill_sql, fill_params = _compile_pg(session.execute.await_args_list[-1].args[0])
    assert "UPDATE rotation_fill_requests" in fill_sql
    assert RotationFillStatus.CANCELLED in fill_params.values()
    assert RotationFillStatus.ACTIVE in fill_params.values()
    assert fill_params["shift_id"] is None
    assert fill_params["next_escalation_at"] is None
    assert "RETURNING rotation_fill_requests.id" in fill_sql

    # Delete opt-outs
    session.execute.side_effect = [MagicMock(rowcount=4)]
    assert await delete_opt_outs_for_rotation(session=session, rotation_id=rid) == 4
    opt_del_sql, opt_del_params = _compile_pg(session.execute.await_args_list[-1].args[0])
    assert "DELETE FROM rotation_opt_outs" in opt_del_sql
    assert list(opt_del_params.values()) == [rid]


async def test_update_rotation_lifecycle_state_compiles_expected_updates() -> None:
    rid = uuid4()
    now = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
    horizon = now + timedelta(hours=24)
    session = _mock_session()

    await update_rotation_lifecycle_state(
        session=session,
        rotation_id=rid,
        curr_time=now,
        status=RotationStatus.RUNNING,
        started_at=now,
        horizon_end_utc=horizon,
        sticky_message_id=None,
        touch_party=True,
    )

    assert session.execute.await_count == 2
    rot_sql, rot_params = _compile_pg(session.execute.await_args_list[0].args[0])
    assert "UPDATE rotations" in rot_sql
    assert rot_params["status"] == RotationStatus.RUNNING
    assert rot_params["started_at"] == now
    assert rot_params["horizon_end_utc"] == horizon
    assert rot_params["sticky_message_id"] is None
    assert rot_params["updated_at"] == now

    party_sql, party_params = _compile_pg(session.execute.await_args_list[1].args[0])
    assert "UPDATE parties" in party_sql
    assert list(party_params.values()) == [now, rid]
