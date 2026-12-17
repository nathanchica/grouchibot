from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pytest

from data.rotation.constants import (
    RotationFillStatus,
    RotationOptOutReason,
    RotationStatus,
)
from data.rotation.executors.overrides import (
    cancel_or_trim_overlapped_fill_requests,
    insert_rotation_opt_out,
    select_slot_shifts_in_window,
    select_user_shift_overlap_conflict,
    update_rotation_slot_seed,
)
from data.rotation.types import UserShiftOverlapConflict
from tests.data.rotation_overrides.helpers import compile_pg, make_fill_request, make_shift, mock_session


async def test_select_user_shift_overlap_conflict_sql_and_exclusions() -> None:
    rid = uuid4()
    other_rid = uuid4()
    tid = uuid4()
    slot_self = uuid4()
    slot_other = uuid4()
    t0 = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
    t1 = datetime(2026, 12, 16, 16, 0, tzinfo=UTC)
    session = mock_session()

    assert (
        await select_user_shift_overlap_conflict(
            session=session,
            server_id=111,
            user_id=222,
            start_utc=t0,
            end_utc=t0,
        )
        is None
    )
    assert session.execute.await_count == 0

    row = SimpleNamespace(
        rotation_id=other_rid,
        alias="zak1",
        team_id=tid,
        team_name="Team 1",
        slot_id=slot_other,
        slot_name="Top",
        start_utc=t0,
        end_utc=t1,
    )
    exec_res = MagicMock()
    exec_res.one_or_none.return_value = row
    session.execute.return_value = exec_res

    conflict = await select_user_shift_overlap_conflict(
        session=session,
        server_id=111,
        user_id=222,
        start_utc=t0,
        end_utc=t1,
        exclude_rotation_id=rid,
        exclude_slot_ids=(slot_self, slot_self),
    )
    assert conflict == UserShiftOverlapConflict(
        rotation_id=other_rid,
        alias="zak1",
        team_id=tid,
        team_name="Team 1",
        slot_id=slot_other,
        slot_name="Top",
        start_utc=t0,
        end_utc=t1,
    )

    sql, params = compile_pg(session.execute.await_args.args[0])
    assert "JOIN rotations ON rotations.id = rotation_shifts.rotation_id" in sql
    assert "JOIN parties ON parties.id = rotations.id" in sql
    assert "JOIN rotation_slots ON rotation_slots.id = rotation_shifts.slot_id" in sql
    assert "JOIN rotation_teams ON rotation_teams.id = rotation_slots.team_id" in sql
    assert "rotations.status =" in sql
    assert "rotation_shifts.server_id =" in sql
    assert "rotation_shifts.rotation_id !=" in sql
    assert "rotation_shifts.slot_id NOT IN" in sql
    assert "ORDER BY rotation_shifts.start_utc ASC, rotation_shifts.id ASC LIMIT" in sql
    assert RotationStatus.RUNNING in params.values()
    assert rid in params.values()
    assert [slot_self] in params.values()

    # Without exclude_rotation_id, exclude_slot_ids filters directly by slot_id NOT IN.
    exec_res.one_or_none.return_value = None
    assert (
        await select_user_shift_overlap_conflict(
            session=session,
            server_id=111,
            user_id=222,
            start_utc=t0,
            end_utc=t1,
            exclude_slot_ids=(slot_self,),
        )
        is None
    )
    sql_no_rot, _ = compile_pg(session.execute.await_args.args[0])
    assert "rotation_shifts.slot_id NOT IN" in sql_no_rot
    assert "rotation_shifts.rotation_id !=" not in sql_no_rot


async def test_select_slot_shifts_in_window_seed_and_opt_out_executors() -> None:
    rid = uuid4()
    slot_id = uuid4()
    now = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
    session = mock_session()

    assert (
        await select_slot_shifts_in_window(
            session=session,
            rotation_id=rid,
            slot_ids=(),
            start_utc=now,
            end_utc=now + timedelta(hours=2),
        )
        == []
    )
    assert session.scalars.await_count == 0

    shift = make_shift(
        rotation_id=rid,
        slot_id=slot_id,
        user_id=222,
        start_utc=now,
        end_utc=now + timedelta(hours=2),
    )
    scalars_res = MagicMock()
    scalars_res.all.return_value = [shift]
    session.scalars.return_value = scalars_res
    loaded = await select_slot_shifts_in_window(
        session=session,
        rotation_id=rid,
        slot_ids=(slot_id,),
        start_utc=now,
        end_utc=now + timedelta(hours=2),
    )
    assert loaded == [shift]
    sql, _ = compile_pg(session.scalars.await_args.args[0])
    assert "ORDER BY rotation_shifts.slot_id ASC, rotation_shifts.start_utc ASC, rotation_shifts.id ASC" in sql

    with pytest.raises(ValueError, match="seeded_duration_seconds must be None"):
        await update_rotation_slot_seed(
            session=session,
            rotation_id=rid,
            slot_id=slot_id,
            seeded_user_id=None,
            seeded_duration_seconds=3600,
            curr_time=now,
        )

    upd_res = MagicMock()
    upd_res.rowcount = 1
    session.execute.return_value = upd_res
    assert (
        await update_rotation_slot_seed(
            session=session,
            rotation_id=rid,
            slot_id=slot_id,
            seeded_user_id=222,
            seeded_duration_seconds=7200,
            curr_time=now,
        )
        is True
    )
    seed_sql, seed_params = compile_pg(session.execute.await_args.args[0])
    assert "UPDATE rotation_slots" in seed_sql
    assert seed_params["seeded_user_id"] == 222
    assert seed_params["seeded_duration_seconds"] == 7200

    with pytest.raises(ValueError, match="end_utc must be after start_utc"):
        await insert_rotation_opt_out(
            session=session,
            rotation_id=rid,
            user_id=222,
            start_utc=now,
            end_utc=now,
            reason=RotationOptOutReason.SLOT_UNASSIGNED,
            curr_time=now,
        )

    opt_id = await insert_rotation_opt_out(
        session=session,
        rotation_id=rid,
        user_id=222,
        start_utc=now,
        end_utc=now + timedelta(hours=3),
        reason=RotationOptOutReason.SLOT_UNASSIGNED,
        curr_time=now,
    )
    assert isinstance(opt_id, UUID)
    opt_sql, opt_params = compile_pg(session.execute.await_args.args[0])
    assert "INSERT INTO rotation_opt_outs" in opt_sql
    assert RotationOptOutReason.SLOT_UNASSIGNED in opt_params.values()


async def test_cancel_or_trim_overlapped_fill_requests_handles_cancel_and_partial_trims() -> None:
    rid = uuid4()
    slot_id = uuid4()
    now = datetime(2026, 12, 16, 12, 20, tzinfo=UTC)
    # ceil_30m(12:20 + 15m) = 13:00
    shift_id = uuid4()

    req_linked = make_fill_request(
        rotation_id=rid,
        slot_id=slot_id,
        shift_id=shift_id,
        gap_start_utc=now + timedelta(hours=1),
        gap_end_utc=now + timedelta(hours=2),
        prompt_message_id=9001,
    )
    req_covered = make_fill_request(
        rotation_id=rid,
        slot_id=slot_id,
        gap_start_utc=datetime(2026, 12, 16, 12, 30, tzinfo=UTC),
        gap_end_utc=datetime(2026, 12, 16, 13, 30, tzinfo=UTC),
        prompt_message_id=9002,
    )
    req_post_cutoff = make_fill_request(
        rotation_id=rid,
        slot_id=slot_id,
        gap_start_utc=datetime(2026, 12, 16, 13, 0, tzinfo=UTC),
        gap_end_utc=datetime(2026, 12, 16, 15, 0, tzinfo=UTC),
        prompt_message_id=None,
    )
    req_prefix_trim = make_fill_request(
        rotation_id=rid,
        slot_id=slot_id,
        gap_start_utc=datetime(2026, 12, 16, 12, 20, tzinfo=UTC),
        gap_end_utc=datetime(2026, 12, 16, 13, 30, tzinfo=UTC),
        prompt_message_id=9003,
    )

    session = mock_session()
    scalars_res = MagicMock()
    scalars_res.all.return_value = [req_linked, req_covered, req_post_cutoff, req_prefix_trim]
    session.scalars.return_value = scalars_res

    cancel_res = MagicMock()
    cancel_res.all.return_value = [
        SimpleNamespace(id=req_linked.id, prompt_message_id=9001),
        SimpleNamespace(id=req_covered.id, prompt_message_id=9002),
        SimpleNamespace(id=req_post_cutoff.id, prompt_message_id=None),
    ]
    trim_res = MagicMock()
    session.execute.side_effect = [cancel_res, trim_res]

    cancelled_ids, prompt_ids = await cancel_or_trim_overlapped_fill_requests(
        session=session,
        rotation_id=rid,
        slot_id=slot_id,
        start_utc=datetime(2026, 12, 16, 12, 30, tzinfo=UTC),
        end_utc=datetime(2026, 12, 16, 14, 0, tzinfo=UTC),
        overlapped_shift_ids=[shift_id],
        curr_time=now,
        cancel_all_overlapped=False,
    )
    assert cancelled_ids == (req_linked.id, req_covered.id, req_post_cutoff.id)
    assert prompt_ids == (9001, 9002)

    cancel_sql, cancel_params = compile_pg(session.execute.await_args_list[0].args[0])
    assert "UPDATE rotation_fill_requests" in cancel_sql
    assert cancel_params["status"] is RotationFillStatus.CANCELLED

    trim_sql, trim_params = compile_pg(session.execute.await_args_list[1].args[0])
    assert "UPDATE rotation_fill_requests" in trim_sql
    assert trim_params["gap_start_utc"] == datetime(2026, 12, 16, 12, 20, tzinfo=UTC)
    assert trim_params["gap_end_utc"] == datetime(2026, 12, 16, 12, 30, tzinfo=UTC)

    # Pre-cutoff suffix trim when end_utc < ceil_30m(curr_time + 15m) = 13:00.
    req_suffix = make_fill_request(
        rotation_id=rid,
        slot_id=slot_id,
        gap_start_utc=datetime(2026, 12, 16, 12, 20, tzinfo=UTC),
        gap_end_utc=datetime(2026, 12, 16, 13, 0, tzinfo=UTC),
    )
    session_suffix = mock_session()
    scalars_suffix = MagicMock()
    scalars_suffix.all.return_value = [req_suffix]
    session_suffix.scalars.return_value = scalars_suffix
    session_suffix.execute.return_value = MagicMock()

    c_ids_2, p_ids_2 = await cancel_or_trim_overlapped_fill_requests(
        session=session_suffix,
        rotation_id=rid,
        slot_id=slot_id,
        start_utc=datetime(2026, 12, 16, 12, 20, tzinfo=UTC),
        end_utc=datetime(2026, 12, 16, 12, 30, tzinfo=UTC),
        overlapped_shift_ids=[],
        curr_time=now,
        cancel_all_overlapped=False,
    )
    assert c_ids_2 == ()
    assert p_ids_2 == ()
    _, suffix_params = compile_pg(session_suffix.execute.await_args_list[0].args[0])
    assert suffix_params["gap_start_utc"] == datetime(2026, 12, 16, 12, 30, tzinfo=UTC)
    assert suffix_params["gap_end_utc"] == datetime(2026, 12, 16, 13, 0, tzinfo=UTC)

    # cancel_all_overlapped=True cancels even partial pre-cutoff overlaps.
    session_all = mock_session()
    scalars_all = MagicMock()
    scalars_all.all.return_value = [req_suffix]
    session_all.scalars.return_value = scalars_all
    all_cancel_res = MagicMock()
    all_cancel_res.all.return_value = [SimpleNamespace(id=req_suffix.id, prompt_message_id=None)]
    session_all.execute.return_value = all_cancel_res
    c_ids_3, _ = await cancel_or_trim_overlapped_fill_requests(
        session=session_all,
        rotation_id=rid,
        slot_id=slot_id,
        start_utc=datetime(2026, 12, 16, 12, 20, tzinfo=UTC),
        end_utc=datetime(2026, 12, 16, 12, 30, tzinfo=UTC),
        overlapped_shift_ids=[],
        curr_time=now,
        cancel_all_overlapped=True,
    )
    assert c_ids_3 == (req_suffix.id,)


async def test_cancel_or_trim_fill_requests_inverted_window_and_suffix_cutoff_clamp() -> None:
    rid = uuid4()
    slot_id = uuid4()
    now = datetime(2026, 12, 16, 12, 20, tzinfo=UTC)
    # ceil_30m(12:20 + 15m) = 13:00
    session = mock_session()

    with pytest.raises(ValueError, match="end_utc must be after start_utc"):
        await cancel_or_trim_overlapped_fill_requests(
            session=session,
            rotation_id=rid,
            slot_id=slot_id,
            start_utc=now + timedelta(hours=1),
            end_utc=now,
            overlapped_shift_ids=[],
            curr_time=now,
        )

    # Unlinked request [12:20, 15:00) overridden by [12:20, 12:30) trims suffix to [12:30, 13:00).
    req_span_past_cutoff = make_fill_request(
        rotation_id=rid,
        slot_id=slot_id,
        gap_start_utc=datetime(2026, 12, 16, 12, 20, tzinfo=UTC),
        gap_end_utc=datetime(2026, 12, 16, 15, 0, tzinfo=UTC),
    )
    scalars_res = MagicMock()
    scalars_res.all.return_value = [req_span_past_cutoff]
    session.scalars.return_value = scalars_res
    session.execute.return_value = MagicMock()

    c_ids, p_ids = await cancel_or_trim_overlapped_fill_requests(
        session=session,
        rotation_id=rid,
        slot_id=slot_id,
        start_utc=datetime(2026, 12, 16, 12, 20, tzinfo=UTC),
        end_utc=datetime(2026, 12, 16, 12, 30, tzinfo=UTC),
        overlapped_shift_ids=[],
        curr_time=now,
        cancel_all_overlapped=False,
    )
    assert c_ids == ()
    assert p_ids == ()
    trim_sql, trim_params = compile_pg(session.execute.await_args.args[0])
    assert "rotation_fill_requests.status =" in trim_sql
    assert trim_params["gap_start_utc"] == datetime(2026, 12, 16, 12, 30, tzinfo=UTC)
    assert trim_params["gap_end_utc"] == datetime(2026, 12, 16, 13, 0, tzinfo=UTC)


async def test_cancel_or_trim_fill_requests_cancels_any_shift_linked_overlap_and_clamps_past_norm_end() -> None:
    rid = uuid4()
    slot_id = uuid4()
    now = datetime(2026, 12, 16, 12, 20, tzinfo=UTC)
    # ceil_30m(12:20 + 15m) = 13:00

    # 1) Shift-linked active fill request overlapping [start_utc, end_utc) is cancelled even when
    #    overlapped_shift_ids=() so it is never partially trimmed out of sync with its shift.
    req_other_shift_linked = make_fill_request(
        rotation_id=rid,
        slot_id=slot_id,
        shift_id=uuid4(),
        gap_start_utc=datetime(2026, 12, 16, 12, 20, tzinfo=UTC),
        gap_end_utc=datetime(2026, 12, 16, 12, 50, tzinfo=UTC),
        prompt_message_id=9701,
    )
    session_linked = mock_session()
    scalars_linked = MagicMock()
    scalars_linked.all.return_value = [req_other_shift_linked]
    session_linked.scalars.return_value = scalars_linked
    cancel_res = MagicMock()
    cancel_res.all.return_value = [SimpleNamespace(id=req_other_shift_linked.id, prompt_message_id=9701)]
    session_linked.execute.return_value = cancel_res

    c_ids, p_ids = await cancel_or_trim_overlapped_fill_requests(
        session=session_linked,
        rotation_id=rid,
        slot_id=slot_id,
        start_utc=datetime(2026, 12, 16, 12, 30, tzinfo=UTC),
        end_utc=datetime(2026, 12, 16, 14, 0, tzinfo=UTC),
        overlapped_shift_ids=(),
        curr_time=now,
        cancel_all_overlapped=False,
    )
    assert c_ids == (req_other_shift_linked.id,)
    assert p_ids == (9701,)

    # 2) When norm_end < norm_now < recompute_cutoff, suffix trimming clamps gap_start_utc to norm_now.
    req_past_override = make_fill_request(
        rotation_id=rid,
        slot_id=slot_id,
        gap_start_utc=datetime(2026, 12, 16, 12, 0, tzinfo=UTC),
        gap_end_utc=datetime(2026, 12, 16, 14, 0, tzinfo=UTC),
    )
    session_past = mock_session()
    scalars_past = MagicMock()
    scalars_past.all.return_value = [req_past_override]
    session_past.scalars.return_value = scalars_past
    session_past.execute.return_value = MagicMock()

    c_ids_past, p_ids_past = await cancel_or_trim_overlapped_fill_requests(
        session=session_past,
        rotation_id=rid,
        slot_id=slot_id,
        start_utc=datetime(2026, 12, 16, 12, 0, tzinfo=UTC),
        end_utc=datetime(2026, 12, 16, 12, 10, tzinfo=UTC),
        overlapped_shift_ids=(),
        curr_time=now,
        cancel_all_overlapped=False,
    )
    assert c_ids_past == ()
    assert p_ids_past == ()
    _, past_trim_params = compile_pg(session_past.execute.await_args_list[0].args[0])
    assert past_trim_params["gap_start_utc"] == now
    assert past_trim_params["gap_end_utc"] == datetime(2026, 12, 16, 13, 0, tzinfo=UTC)
