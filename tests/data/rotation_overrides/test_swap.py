from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

from data.common.errors import RotationSwapNoActiveHolderError
from data.rotation.constants import RotationCheckinStatus, RotationShiftSource
from data.rotation.executors.overrides import apply_two_slot_immediate_swap
from data.rotation.types import DisplacedRotationShift
from tests.data.rotation_overrides.helpers import compile_pg, make_fill_request, make_shift, mock_session


async def test_apply_two_slot_immediate_swap_two_holders_move_into_open_cap_and_displaced() -> None:
    rid = uuid4()
    team_a_id = uuid4()
    team_b_id = uuid4()
    slot_a_id = uuid4()
    slot_b_id = uuid4()
    now = datetime(2026, 12, 16, 12, 20, tzinfo=UTC)
    # floor_30m(12:20 + 18h) = 2026-12-17 06:00 UTC

    # Neither slot active raises RotationSwapNoActiveHolderError.
    session_empty = mock_session()
    empty_scalars = MagicMock()
    empty_scalars.all.return_value = []
    session_empty.scalars.return_value = empty_scalars
    with pytest.raises(RotationSwapNoActiveHolderError):
        await apply_two_slot_immediate_swap(
            session=session_empty,
            rotation_id=rid,
            server_id=111,
            slot_a_id=slot_a_id,
            slot_b_id=slot_b_id,
            team_slot_names={
                slot_a_id: (team_a_id, "Team A", "Top"),
                slot_b_id: (team_b_id, "Team B", "Bottom"),
            },
            curr_time=now,
        )

    # 2-holder swap:
    # - slot_a: Alice (222) active chain [11:00, 03:00+1d) + [03:00+1d, 09:00+1d) (22h -> capped at 06:00+1d)
    # - slot_b: Bob (333) active [12:00, 15:00), plus upcoming Charlie (444) [16:00, 20:00)
    #   (displaced by Alice [12:20, 06:00+1d)).
    a1 = make_shift(
        rotation_id=rid,
        slot_id=slot_a_id,
        user_id=222,
        start_utc=datetime(2026, 12, 16, 11, 0, tzinfo=UTC),
        end_utc=datetime(2026, 12, 17, 3, 0, tzinfo=UTC),
        checkin_status=RotationCheckinStatus.NOT_REQUIRED,
    )
    a2 = make_shift(
        rotation_id=rid,
        slot_id=slot_a_id,
        user_id=222,
        start_utc=datetime(2026, 12, 17, 3, 0, tzinfo=UTC),
        end_utc=datetime(2026, 12, 17, 9, 0, tzinfo=UTC),
        checkin_status=RotationCheckinStatus.PINGED,
        checkin_message_id=9301,
    )
    b1 = make_shift(
        rotation_id=rid,
        slot_id=slot_b_id,
        user_id=333,
        start_utc=datetime(2026, 12, 16, 12, 0, tzinfo=UTC),
        end_utc=datetime(2026, 12, 16, 15, 0, tzinfo=UTC),
        checkin_status=RotationCheckinStatus.NOT_REQUIRED,
    )
    b_charlie = make_shift(
        rotation_id=rid,
        slot_id=slot_b_id,
        user_id=444,
        start_utc=datetime(2026, 12, 16, 16, 0, tzinfo=UTC),
        end_utc=datetime(2026, 12, 16, 20, 0, tzinfo=UTC),
        checkin_status=RotationCheckinStatus.PINGED,
        checkin_message_id=9302,
    )

    events: list[str] = []
    session = mock_session()
    shifts_scalars = MagicMock()
    shifts_scalars.all.return_value = [a1, a2, b1, b_charlie]
    fill_a_scalars = MagicMock()
    fill_a_scalars.all.return_value = []
    fill_b_req = make_fill_request(
        rotation_id=rid,
        slot_id=slot_b_id,
        gap_start_utc=datetime(2026, 12, 16, 15, 0, tzinfo=UTC),
        gap_end_utc=datetime(2026, 12, 16, 16, 0, tzinfo=UTC),
        prompt_message_id=9401,
    )
    fill_b_scalars = MagicMock()
    fill_b_scalars.all.return_value = [fill_b_req]
    session.scalars.side_effect = [shifts_scalars, fill_a_scalars, fill_b_scalars]

    async def _exec_swap(stmt: object) -> MagicMock:
        sql, _ = compile_pg(stmt)
        res = MagicMock()
        if "UPDATE rotation_fill_requests" in sql:
            events.append("cancel_fill")
            res.all.return_value = [SimpleNamespace(id=fill_b_req.id, prompt_message_id=9401)]
        elif "DELETE FROM rotation_shifts" in sql:
            events.append("delete_shifts")
        elif "UPDATE rotation_shifts" in sql:
            events.append("update_shifts")
        elif "INSERT INTO rotation_shifts" in sql:
            events.append("insert_shifts")
        return res

    async def _flush_swap() -> None:
        events.append("flush")

    session.execute.side_effect = _exec_swap
    session.flush.side_effect = _flush_swap

    swap_res = await apply_two_slot_immediate_swap(
        session=session,
        rotation_id=rid,
        server_id=111,
        slot_a_id=slot_a_id,
        slot_b_id=slot_b_id,
        team_slot_names={
            slot_a_id: (team_a_id, "Team A", "Top"),
            slot_b_id: (team_b_id, "Team B", "Bottom"),
        },
        curr_time=now,
    )

    # a2 ([03:00+1d, 09:00+1d)) crosses max_swap_end (06:00+1d), so it is start-trimmed to [06:00+1d, 09:00+1d)
    # with checkin_status reset to PENDING and 9301 superseded, rather than being deleted.
    assert events == [
        "cancel_fill",
        "delete_shifts",
        "update_shifts",
        "update_shifts",
        "update_shifts",
        "flush",
        "insert_shifts",
        "flush",
    ]
    del_sql, del_params = compile_pg(session.execute.await_args_list[1].args[0])
    assert del_sql.startswith("DELETE FROM rotation_shifts")
    assert list(del_params["id_1"]) == [b_charlie.id]
    a2_upd_sql, a2_upd_params = compile_pg(session.execute.await_args_list[3].args[0])
    assert a2_upd_sql.startswith("UPDATE rotation_shifts")
    assert a2_upd_params["id_1"] == a2.id
    assert a2_upd_params["start_utc"] == datetime(2026, 12, 17, 6, 0, tzinfo=UTC)
    assert a2_upd_params["checkin_status"] is RotationCheckinStatus.PENDING
    assert swap_res.moved_from_a_user_id == 222
    assert swap_res.moved_from_a_end_utc == datetime(2026, 12, 17, 6, 0, tzinfo=UTC)
    assert swap_res.moved_from_b_user_id == 333
    assert swap_res.moved_from_b_end_utc == datetime(2026, 12, 16, 15, 0, tzinfo=UTC)
    assert len(swap_res.inserted_shifts) == 2
    assert swap_res.cancelled_fill_request_ids == (fill_b_req.id,)
    assert swap_res.cancelled_fill_prompt_message_ids == (9401,)
    assert swap_res.superseded_checkin_message_ids == (9301, 9302)
    assert swap_res.displaced_shifts == (
        DisplacedRotationShift(
            shift_id=b_charlie.id,
            team_id=team_b_id,
            team_name="Team B",
            slot_id=slot_b_id,
            slot_name="Bottom",
            user_id=444,
            displaced_start_utc=datetime(2026, 12, 16, 16, 0, tzinfo=UTC),
            displaced_end_utc=datetime(2026, 12, 16, 20, 0, tzinfo=UTC),
            original_start_utc=datetime(2026, 12, 16, 16, 0, tzinfo=UTC),
            original_end_utc=datetime(2026, 12, 16, 20, 0, tzinfo=UTC),
            checkin_message_id=9302,
        ),
    )

    # Move 1 active holder into OPEN slot + seamless following check-in suppression within 18h.
    # slot_a: Alice [12:00, 16:00), slot_b: OPEN at now, Alice has future [16:00, 18:00) PENDING on slot_b.
    a_single = make_shift(
        rotation_id=rid,
        slot_id=slot_a_id,
        user_id=222,
        start_utc=datetime(2026, 12, 16, 12, 0, tzinfo=UTC),
        end_utc=datetime(2026, 12, 16, 16, 0, tzinfo=UTC),
        checkin_status=RotationCheckinStatus.NOT_REQUIRED,
    )
    b_alice_next = make_shift(
        rotation_id=rid,
        slot_id=slot_b_id,
        user_id=222,
        start_utc=datetime(2026, 12, 16, 16, 0, tzinfo=UTC),
        end_utc=datetime(2026, 12, 16, 18, 0, tzinfo=UTC),
        checkin_status=RotationCheckinStatus.PENDING,
        checkin_message_id=9501,
    )
    session_open_move = mock_session()
    m_scalars = MagicMock()
    m_scalars.all.return_value = [a_single, b_alice_next]
    f_empty = MagicMock()
    f_empty.all.return_value = []
    f_empty_2 = MagicMock()
    f_empty_2.all.return_value = []
    session_open_move.scalars.side_effect = [m_scalars, f_empty, f_empty_2]
    session_open_move.execute.return_value = MagicMock()

    move_res = await apply_two_slot_immediate_swap(
        session=session_open_move,
        rotation_id=rid,
        server_id=111,
        slot_a_id=slot_a_id,
        slot_b_id=slot_b_id,
        team_slot_names={
            slot_a_id: (team_a_id, "Team A", "Top"),
            slot_b_id: (team_b_id, "Team B", "Bottom"),
        },
        curr_time=now,
    )
    assert move_res.moved_from_a_user_id == 222
    assert move_res.moved_from_b_user_id is None
    assert move_res.moved_from_b_end_utc is None
    assert len(move_res.inserted_shifts) == 1
    assert move_res.inserted_shifts[0].slot_id == slot_b_id
    assert move_res.superseded_checkin_message_ids == (9501,)


async def test_apply_two_slot_immediate_swap_edge_cases() -> None:
    rid = uuid4()
    team_a_id = uuid4()
    team_b_id = uuid4()
    slot_a_id = uuid4()
    slot_b_id = uuid4()
    now = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)

    with pytest.raises(ValueError, match="distinct"):
        await apply_two_slot_immediate_swap(
            session=mock_session(),
            rotation_id=rid,
            server_id=111,
            slot_a_id=slot_a_id,
            slot_b_id=slot_a_id,
            team_slot_names={},
            curr_time=now,
        )

    with pytest.raises(ValueError, match="team_slot_names"):
        await apply_two_slot_immediate_swap(
            session=mock_session(),
            rotation_id=rid,
            server_id=111,
            slot_a_id=slot_a_id,
            slot_b_id=slot_b_id,
            team_slot_names={slot_a_id: (team_a_id, "Team A", "Top")},
            curr_time=now,
        )

    # Active shift starting exactly at curr_time (12:00) is deleted (not truncated to zero-length),
    # and an overlapped destination shift extending past dest_end is start-trimmed with PENDING.
    a_exact = make_shift(
        rotation_id=rid,
        slot_id=slot_a_id,
        user_id=222,
        start_utc=now,
        end_utc=datetime(2026, 12, 16, 15, 0, tzinfo=UTC),
        checkin_status=RotationCheckinStatus.NOT_REQUIRED,
    )
    b_long = make_shift(
        rotation_id=rid,
        slot_id=slot_b_id,
        user_id=333,
        start_utc=datetime(2026, 12, 16, 13, 0, tzinfo=UTC),
        end_utc=datetime(2026, 12, 16, 18, 0, tzinfo=UTC),
        checkin_status=RotationCheckinStatus.NOT_REQUIRED,
    )
    session = mock_session()
    shifts_scalars = MagicMock()
    shifts_scalars.all.return_value = [a_exact, b_long]
    f1 = MagicMock()
    f1.all.return_value = []
    f2 = MagicMock()
    f2.all.return_value = []
    session.scalars.side_effect = [shifts_scalars, f1, f2]
    session.execute.return_value = MagicMock()

    res = await apply_two_slot_immediate_swap(
        session=session,
        rotation_id=rid,
        server_id=111,
        slot_a_id=slot_a_id,
        slot_b_id=slot_b_id,
        team_slot_names={
            slot_a_id: (team_a_id, "Team A", "Top"),
            slot_b_id: (team_b_id, "Team B", "Bottom"),
        },
        curr_time=now,
    )
    assert res.displaced_shifts == (
        DisplacedRotationShift(
            shift_id=b_long.id,
            team_id=team_b_id,
            team_name="Team B",
            slot_id=slot_b_id,
            slot_name="Bottom",
            user_id=333,
            displaced_start_utc=datetime(2026, 12, 16, 13, 0, tzinfo=UTC),
            displaced_end_utc=datetime(2026, 12, 16, 15, 0, tzinfo=UTC),
            original_start_utc=datetime(2026, 12, 16, 13, 0, tzinfo=UTC),
            original_end_utc=datetime(2026, 12, 16, 18, 0, tzinfo=UTC),
            checkin_message_id=None,
        ),
    )
    # First execute is DELETE a_exact, second is UPDATE b_long start_utc=15:00 checkin_status=PENDING.
    del_sql, _ = compile_pg(session.execute.await_args_list[0].args[0])
    assert del_sql.startswith("DELETE FROM rotation_shifts")
    upd_sql, upd_params = compile_pg(session.execute.await_args_list[1].args[0])
    assert upd_sql.startswith("UPDATE rotation_shifts")
    assert upd_params["start_utc"] == datetime(2026, 12, 16, 15, 0, tzinfo=UTC)
    assert upd_params["checkin_status"] is RotationCheckinStatus.PENDING


async def test_reconcile_following_checkin_restores_pending_on_swap() -> None:
    rid = uuid4()
    team_id = uuid4()
    slot_a_id = uuid4()
    slot_b_id = uuid4()
    now_a = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)

    # Swap moves User A onto slot_b [12:00, 14:00) before User C's untouched [14:00, 16:00) NOT_REQUIRED shift.
    s_swap_a = make_shift(
        rotation_id=rid,
        slot_id=slot_a_id,
        user_id=222,
        start_utc=datetime(2026, 12, 16, 12, 0, tzinfo=UTC),
        end_utc=datetime(2026, 12, 16, 14, 0, tzinfo=UTC),
        checkin_status=RotationCheckinStatus.NOT_REQUIRED,
    )
    s_swap_b_follow = make_shift(
        rotation_id=rid,
        slot_id=slot_b_id,
        user_id=444,
        start_utc=datetime(2026, 12, 16, 14, 0, tzinfo=UTC),
        end_utc=datetime(2026, 12, 16, 16, 0, tzinfo=UTC),
        checkin_status=RotationCheckinStatus.NOT_REQUIRED,
    )
    sess_d = mock_session()
    shifts_d = MagicMock()
    shifts_d.all.return_value = [s_swap_a, s_swap_b_follow]
    fill_d1 = MagicMock()
    fill_d1.all.return_value = []
    fill_d2 = MagicMock()
    fill_d2.all.return_value = []
    sess_d.scalars.side_effect = [shifts_d, fill_d1, fill_d2]
    sess_d.execute.return_value = MagicMock()

    await apply_two_slot_immediate_swap(
        session=sess_d,
        rotation_id=rid,
        server_id=111,
        slot_a_id=slot_a_id,
        slot_b_id=slot_b_id,
        team_slot_names={
            slot_a_id: (team_id, "Team 1", "Top"),
            slot_b_id: (team_id, "Team 1", "Bottom"),
        },
        curr_time=now_a,
    )
    upd_sql_d, upd_params_d = compile_pg(sess_d.execute.await_args_list[-1].args[0])
    assert upd_sql_d.startswith("UPDATE rotation_shifts")
    assert upd_params_d["checkin_status"] is RotationCheckinStatus.PENDING
    assert upd_params_d["id_1"] == s_swap_b_follow.id


async def test_apply_two_slot_immediate_swap_preserves_post_cap_chain_tails() -> None:
    rid = uuid4()
    team_a_id = uuid4()
    team_b_id = uuid4()
    slot_a_id = uuid4()
    slot_b_id = uuid4()
    now = datetime(2026, 12, 16, 12, 20, tzinfo=UTC)
    # floor_30m(12:20 + 18h) = 2026-12-17 06:00 UTC
    max_swap_end = datetime(2026, 12, 17, 6, 0, tzinfo=UTC)

    # 1) Multi-row >18h chain: a1 before cap, a2 crossing cap, a3 completely after cap.
    #    a3 must not be deleted, updated, or passed to fill-request cancellation.
    a1 = make_shift(
        rotation_id=rid,
        slot_id=slot_a_id,
        user_id=222,
        start_utc=datetime(2026, 12, 16, 11, 0, tzinfo=UTC),
        end_utc=datetime(2026, 12, 17, 2, 0, tzinfo=UTC),
        checkin_status=RotationCheckinStatus.NOT_REQUIRED,
    )
    a2 = make_shift(
        rotation_id=rid,
        slot_id=slot_a_id,
        user_id=222,
        start_utc=datetime(2026, 12, 17, 2, 0, tzinfo=UTC),
        end_utc=datetime(2026, 12, 17, 8, 0, tzinfo=UTC),
        checkin_status=RotationCheckinStatus.NOT_REQUIRED,
    )
    a3 = make_shift(
        rotation_id=rid,
        slot_id=slot_a_id,
        user_id=222,
        start_utc=datetime(2026, 12, 17, 8, 0, tzinfo=UTC),
        end_utc=datetime(2026, 12, 17, 12, 0, tzinfo=UTC),
        checkin_status=RotationCheckinStatus.NOT_REQUIRED,
    )
    b1 = make_shift(
        rotation_id=rid,
        slot_id=slot_b_id,
        user_id=333,
        start_utc=datetime(2026, 12, 16, 12, 0, tzinfo=UTC),
        end_utc=datetime(2026, 12, 16, 15, 0, tzinfo=UTC),
        checkin_status=RotationCheckinStatus.NOT_REQUIRED,
    )

    sess_multi = mock_session()
    shifts_multi = MagicMock()
    shifts_multi.all.return_value = [a1, a2, a3, b1]
    f_multi_a = MagicMock()
    f_multi_a.all.return_value = []
    f_multi_b = MagicMock()
    f_multi_b.all.return_value = []
    sess_multi.scalars.side_effect = [shifts_multi, f_multi_a, f_multi_b]
    sess_multi.execute.return_value = MagicMock()

    await apply_two_slot_immediate_swap(
        session=sess_multi,
        rotation_id=rid,
        server_id=111,
        slot_a_id=slot_a_id,
        slot_b_id=slot_b_id,
        team_slot_names={
            slot_a_id: (team_a_id, "Team A", "Top"),
            slot_b_id: (team_b_id, "Team B", "Bottom"),
        },
        curr_time=now,
    )

    # Verify Step 3 fill-request queries used capped max_swap_end and excluded post-cap a3.id.
    fill_select_sql, fill_select_params = compile_pg(sess_multi.scalars.await_args_list[1].args[0])
    assert "rotation_fill_requests" in fill_select_sql
    assert max_swap_end in fill_select_params.values()
    assert datetime(2026, 12, 17, 12, 0, tzinfo=UTC) not in fill_select_params.values()
    assert a3.id not in fill_select_params.values()

    # Verify a3 was neither deleted nor updated, while a2 was start-trimmed to max_swap_end as PENDING.
    exec_calls = [compile_pg(call.args[0]) for call in sess_multi.execute.await_args_list]
    assert not any(sql.startswith("DELETE FROM rotation_shifts") for sql, _ in exec_calls)
    updated_ids = {params["id_1"]: params for sql, params in exec_calls if sql.startswith("UPDATE rotation_shifts")}
    assert set(updated_ids) == {a1.id, a2.id, b1.id}
    assert updated_ids[a2.id]["start_utc"] == max_swap_end
    assert updated_ids[a2.id]["checkin_status"] is RotationCheckinStatus.PENDING

    # 2) Exact-boundary post-cap row: a1 ends at max_swap_end, a2 starts at max_swap_end with NOT_REQUIRED,
    #    and slot_b is OPEN. a2 stays intact and transitions to PENDING.
    a_cap = make_shift(
        rotation_id=rid,
        slot_id=slot_a_id,
        user_id=222,
        start_utc=datetime(2026, 12, 16, 12, 0, tzinfo=UTC),
        end_utc=max_swap_end,
        checkin_status=RotationCheckinStatus.NOT_REQUIRED,
    )
    a_after = make_shift(
        rotation_id=rid,
        slot_id=slot_a_id,
        user_id=222,
        start_utc=max_swap_end,
        end_utc=datetime(2026, 12, 17, 10, 0, tzinfo=UTC),
        checkin_status=RotationCheckinStatus.NOT_REQUIRED,
    )
    sess_boundary = mock_session()
    shifts_boundary = MagicMock()
    shifts_boundary.all.return_value = [a_cap, a_after]
    f_b1 = MagicMock()
    f_b1.all.return_value = []
    f_b2 = MagicMock()
    f_b2.all.return_value = []
    sess_boundary.scalars.side_effect = [shifts_boundary, f_b1, f_b2]
    sess_boundary.execute.return_value = MagicMock()

    await apply_two_slot_immediate_swap(
        session=sess_boundary,
        rotation_id=rid,
        server_id=111,
        slot_a_id=slot_a_id,
        slot_b_id=slot_b_id,
        team_slot_names={
            slot_a_id: (team_a_id, "Team A", "Top"),
            slot_b_id: (team_b_id, "Team B", "Bottom"),
        },
        curr_time=now,
    )

    b_execs = [compile_pg(call.args[0]) for call in sess_boundary.execute.await_args_list]
    assert not any(sql.startswith("DELETE FROM rotation_shifts") for sql, _ in b_execs)
    b_updates = {params["id_1"]: params for sql, params in b_execs if sql.startswith("UPDATE rotation_shifts")}
    assert set(b_updates) == {a_cap.id, a_after.id}
    assert "start_utc" not in b_updates[a_after.id]
    assert "end_utc" not in b_updates[a_after.id]
    assert b_updates[a_after.id]["checkin_status"] is RotationCheckinStatus.PENDING

    # 3) Anchor row strictly enclosing [norm_now, max_swap_end): end-trimmed to norm_now and split suffix
    #    [max_swap_end, 06:10+1d) inserted on slot_a preserving MANUAL + CONFIRMED, while inserted_shifts
    #    contains only the swapped destination shift on slot_b.
    a_enclosing = make_shift(
        rotation_id=rid,
        slot_id=slot_a_id,
        user_id=222,
        start_utc=datetime(2026, 12, 16, 12, 10, tzinfo=UTC),
        end_utc=datetime(2026, 12, 17, 6, 10, tzinfo=UTC),
        source=RotationShiftSource.MANUAL,
        checkin_status=RotationCheckinStatus.CONFIRMED,
    )
    sess_split = mock_session()
    shifts_split = MagicMock()
    shifts_split.all.return_value = [a_enclosing]
    f_s1 = MagicMock()
    f_s1.all.return_value = []
    f_s2 = MagicMock()
    f_s2.all.return_value = []
    sess_split.scalars.side_effect = [shifts_split, f_s1, f_s2]
    sess_split.execute.return_value = MagicMock()

    split_res = await apply_two_slot_immediate_swap(
        session=sess_split,
        rotation_id=rid,
        server_id=111,
        slot_a_id=slot_a_id,
        slot_b_id=slot_b_id,
        team_slot_names={
            slot_a_id: (team_a_id, "Team A", "Top"),
            slot_b_id: (team_b_id, "Team B", "Bottom"),
        },
        curr_time=now,
    )

    assert len(split_res.inserted_shifts) == 1
    assert split_res.inserted_shifts[0].slot_id == slot_b_id
    assert split_res.inserted_shifts[0].start_utc == now
    assert split_res.inserted_shifts[0].end_utc == max_swap_end

    s_execs = [compile_pg(call.args[0]) for call in sess_split.execute.await_args_list]
    s_updates = {params["id_1"]: params for sql, params in s_execs if sql.startswith("UPDATE rotation_shifts")}
    assert s_updates[a_enclosing.id]["end_utc"] == now

    insert_stmt = next(
        call.args[0]
        for call in sess_split.execute.await_args_list
        if compile_pg(call.args[0])[0].startswith("INSERT INTO rotation_shifts")
    )
    insert_sql, insert_params = compile_pg(insert_stmt)
    assert "INSERT INTO rotation_shifts" in insert_sql
    assert slot_b_id in insert_params.values()
    assert slot_a_id in insert_params.values()
    assert datetime(2026, 12, 17, 6, 10, tzinfo=UTC) in insert_params.values()
    assert RotationShiftSource.MANUAL in insert_params.values()
    assert RotationCheckinStatus.CONFIRMED in insert_params.values()
