from datetime import UTC, datetime
from unittest.mock import MagicMock
from uuid import uuid4

from data.rotation.constants import RotationCheckinStatus, RotationShiftSource
from data.rotation.executors.overrides import apply_slot_interval_override
from data.rotation.types import DisplacedRotationShift
from tests.data.rotation_overrides.helpers import compile_pg, make_shift, mock_session


async def test_apply_slot_interval_override_split_trim_delete_and_gist_flush_order() -> None:
    rid = uuid4()
    tid = uuid4()
    slot_id = uuid4()
    now = datetime(2026, 12, 16, 10, 0, tzinfo=UTC)

    # Existing shift s_split: Bob [12:00, 18:00) CONFIRMED (strictly encloses [14:00, 16:00)).
    s_split = make_shift(
        rotation_id=rid,
        slot_id=slot_id,
        user_id=333,
        start_utc=datetime(2026, 12, 16, 12, 0, tzinfo=UTC),
        end_utc=datetime(2026, 12, 16, 18, 0, tzinfo=UTC),
        checkin_status=RotationCheckinStatus.CONFIRMED,
        checkin_message_id=8001,
    )

    events: list[str] = []
    session = mock_session()
    context_scalars = MagicMock()
    context_scalars.all.return_value = [s_split]
    fill_scalars = MagicMock()
    fill_scalars.all.return_value = []
    session.scalars.side_effect = [context_scalars, fill_scalars]

    async def _exec_side_effect(stmt: object) -> MagicMock:
        sql, _ = compile_pg(stmt)
        if sql.startswith("UPDATE rotation_shifts"):
            events.append("update")
        elif sql.startswith("INSERT INTO rotation_shifts"):
            events.append("insert")
        return MagicMock()

    async def _flush_side_effect() -> None:
        events.append("flush")

    session.execute.side_effect = _exec_side_effect
    session.flush.side_effect = _flush_side_effect

    res = await apply_slot_interval_override(
        session=session,
        rotation_id=rid,
        server_id=111,
        slot_id=slot_id,
        user_id=222,
        start_utc=datetime(2026, 12, 16, 14, 0, tzinfo=UTC),
        end_utc=datetime(2026, 12, 16, 16, 0, tzinfo=UTC),
        curr_time=now,
        team_id=tid,
        team_name="Team 1",
        slot_name="Top",
    )

    assert events == ["update", "flush", "insert", "flush"]
    assert res.inserted_shift.user_id == 222
    assert res.inserted_shift.source is RotationShiftSource.MANUAL
    assert res.inserted_shift.checkin_status is RotationCheckinStatus.PENDING
    assert res.displaced_shifts == (
        DisplacedRotationShift(
            shift_id=s_split.id,
            team_id=tid,
            team_name="Team 1",
            slot_id=slot_id,
            slot_name="Top",
            user_id=333,
            displaced_start_utc=datetime(2026, 12, 16, 14, 0, tzinfo=UTC),
            displaced_end_utc=datetime(2026, 12, 16, 16, 0, tzinfo=UTC),
            original_start_utc=datetime(2026, 12, 16, 12, 0, tzinfo=UTC),
            original_end_utc=datetime(2026, 12, 16, 18, 0, tzinfo=UTC),
            checkin_message_id=8001,
        ),
    )

    update_sql, update_params = compile_pg(session.execute.await_args_list[0].args[0])
    assert "UPDATE rotation_shifts" in update_sql
    assert update_params["end_utc"] == datetime(2026, 12, 16, 14, 0, tzinfo=UTC)

    insert_sql, insert_params = compile_pg(session.execute.await_args_list[1].args[0])
    assert "INSERT INTO rotation_shifts" in insert_sql
    # Both the new MANUAL row and Bob's split right suffix [16:00, 18:00) CONFIRMED are inserted.
    assert RotationShiftSource.MANUAL in insert_params.values()
    assert RotationCheckinStatus.CONFIRMED in insert_params.values()
    assert datetime(2026, 12, 16, 16, 0, tzinfo=UTC) in insert_params.values()
    assert datetime(2026, 12, 16, 18, 0, tzinfo=UTC) in insert_params.values()


async def test_apply_slot_interval_override_seamless_checkin_suppression_and_18h_boundary() -> None:
    rid = uuid4()
    slot_id = uuid4()
    now = datetime(2026, 12, 16, 10, 0, tzinfo=UTC)

    # Case A: Same user has prior [12:00, 14:00) + new [14:00, 16:00) + following PINGED [16:00, 20:00) (8h <= 18h).
    s_prior = make_shift(
        rotation_id=rid,
        slot_id=slot_id,
        user_id=222,
        start_utc=datetime(2026, 12, 16, 12, 0, tzinfo=UTC),
        end_utc=datetime(2026, 12, 16, 14, 0, tzinfo=UTC),
        checkin_status=RotationCheckinStatus.PENDING,
    )
    s_covered_other = make_shift(
        rotation_id=rid,
        slot_id=slot_id,
        user_id=444,
        start_utc=datetime(2026, 12, 16, 14, 0, tzinfo=UTC),
        end_utc=datetime(2026, 12, 16, 16, 0, tzinfo=UTC),
        checkin_status=RotationCheckinStatus.PINGED,
        checkin_message_id=7001,
    )
    s_following = make_shift(
        rotation_id=rid,
        slot_id=slot_id,
        user_id=222,
        start_utc=datetime(2026, 12, 16, 16, 0, tzinfo=UTC),
        end_utc=datetime(2026, 12, 16, 20, 0, tzinfo=UTC),
        checkin_status=RotationCheckinStatus.PINGED,
        checkin_message_id=7002,
    )

    session = mock_session()
    context_scalars = MagicMock()
    context_scalars.all.return_value = [s_prior, s_covered_other, s_following]
    fill_scalars = MagicMock()
    fill_scalars.all.return_value = []
    session.scalars.side_effect = [context_scalars, fill_scalars]
    session.execute.return_value = MagicMock()

    res = await apply_slot_interval_override(
        session=session,
        rotation_id=rid,
        server_id=111,
        slot_id=slot_id,
        user_id=222,
        start_utc=datetime(2026, 12, 16, 14, 0, tzinfo=UTC),
        end_utc=datetime(2026, 12, 16, 16, 0, tzinfo=UTC),
        curr_time=now,
        team_id=uuid4(),
        team_name="Team 1",
        slot_name="Top",
    )
    assert res.inserted_shift.checkin_status is RotationCheckinStatus.NOT_REQUIRED
    assert res.superseded_checkin_message_ids == (7001, 7002)

    # Verify s_following was flipped to NOT_REQUIRED and checkin_pinged_at cleared.
    last_update_sql, last_update_params = compile_pg(session.execute.await_args_list[-1].args[0])
    assert "UPDATE rotation_shifts" in last_update_sql
    assert last_update_params["checkin_status"] is RotationCheckinStatus.NOT_REQUIRED
    assert last_update_params["checkin_pinged_at"] is None
    assert last_update_params["id_1"] == s_following.id

    # Case B: Same user has prior [12:00, 14:00), new [14:00, 18:00), following [18:00, 08:00+1d) -> 20h > 18h!
    # Following shift must remain PENDING (not suppressed).
    s_following_over_18h = make_shift(
        rotation_id=rid,
        slot_id=slot_id,
        user_id=222,
        start_utc=datetime(2026, 12, 16, 18, 0, tzinfo=UTC),
        end_utc=datetime(2026, 12, 17, 8, 0, tzinfo=UTC),
        checkin_status=RotationCheckinStatus.PENDING,
        checkin_message_id=7003,
    )
    session_b = mock_session()
    ctx_b = MagicMock()
    ctx_b.all.return_value = [s_prior, s_following_over_18h]
    fill_b = MagicMock()
    fill_b.all.return_value = []
    session_b.scalars.side_effect = [ctx_b, fill_b]
    session_b.execute.return_value = MagicMock()

    res_b = await apply_slot_interval_override(
        session=session_b,
        rotation_id=rid,
        server_id=111,
        slot_id=slot_id,
        user_id=222,
        start_utc=datetime(2026, 12, 16, 14, 0, tzinfo=UTC),
        end_utc=datetime(2026, 12, 16, 18, 0, tzinfo=UTC),
        curr_time=now,
        team_id=uuid4(),
        team_name="Team 1",
        slot_name="Top",
    )
    assert res_b.inserted_shift.checkin_status is RotationCheckinStatus.NOT_REQUIRED
    assert res_b.superseded_checkin_message_ids == ()
    # Only the INSERT execute call ran; no UPDATE suppressed s_following_over_18h.
    assert session_b.execute.await_count == 1


async def test_apply_slot_interval_override_left_and_right_trims_and_same_user_no_displacement() -> None:
    rid = uuid4()
    slot_id = uuid4()
    now = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)

    # s_left: same user 222 [10:00, 14:00) overlapped at start -> trimmed to [10:00, 12:00) NOT_REQUIRED.
    # s_right: other user 333 [14:00, 18:00) SEEKING_FILL overlapped at end -> trimmed to [16:00, 18:00) PENDING.
    s_left = make_shift(
        rotation_id=rid,
        slot_id=slot_id,
        user_id=222,
        start_utc=datetime(2026, 12, 16, 10, 0, tzinfo=UTC),
        end_utc=datetime(2026, 12, 16, 14, 0, tzinfo=UTC),
        checkin_status=RotationCheckinStatus.NOT_REQUIRED,
    )
    s_right = make_shift(
        rotation_id=rid,
        slot_id=slot_id,
        user_id=333,
        start_utc=datetime(2026, 12, 16, 14, 0, tzinfo=UTC),
        end_utc=datetime(2026, 12, 16, 18, 0, tzinfo=UTC),
        checkin_status=RotationCheckinStatus.SEEKING_FILL,
        checkin_message_id=8100,
    )

    session = mock_session()
    ctx_scalars = MagicMock()
    ctx_scalars.all.return_value = [s_left, s_right]
    fill_scalars = MagicMock()
    fill_scalars.all.return_value = []
    session.scalars.side_effect = [ctx_scalars, fill_scalars]
    session.execute.return_value = MagicMock()

    res = await apply_slot_interval_override(
        session=session,
        rotation_id=rid,
        server_id=111,
        slot_id=slot_id,
        user_id=222,
        start_utc=datetime(2026, 12, 16, 12, 0, tzinfo=UTC),
        end_utc=datetime(2026, 12, 16, 16, 0, tzinfo=UTC),
        curr_time=now,
        team_id=uuid4(),
        team_name="Team 1",
        slot_name="Top",
    )
    # Same-user left shift is not reported as displaced; only user 333 is displaced.
    assert len(res.displaced_shifts) == 1
    assert res.displaced_shifts[0].user_id == 333
    assert res.displaced_shifts[0].displaced_start_utc == datetime(2026, 12, 16, 14, 0, tzinfo=UTC)
    assert res.displaced_shifts[0].displaced_end_utc == datetime(2026, 12, 16, 16, 0, tzinfo=UTC)
    assert res.superseded_checkin_message_ids == (8100,)

    # s_left trimmed end_utc=12:00 <= curr_time -> NOT_REQUIRED; s_right start_utc=16:00 > 12:15 -> PENDING.
    _, left_params = compile_pg(session.execute.await_args_list[0].args[0])
    assert left_params["end_utc"] == datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
    assert left_params["checkin_status"] is RotationCheckinStatus.NOT_REQUIRED

    _, right_params = compile_pg(session.execute.await_args_list[1].args[0])
    assert right_params["start_utc"] == datetime(2026, 12, 16, 16, 0, tzinfo=UTC)
    assert right_params["checkin_status"] is RotationCheckinStatus.PENDING
    assert right_params["checkin_message_id"] is None
    assert right_params["checkin_pinged_at"] is None


async def test_apply_slot_interval_override_start_trim_not_required_and_confirmed_boundary() -> None:
    rid = uuid4()
    slot_id = uuid4()
    now = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)

    # 1) Start-trimming another user's NOT_REQUIRED shift past now + 15m transitions it to PENDING.
    s_bob = make_shift(
        rotation_id=rid,
        slot_id=slot_id,
        user_id=333,
        start_utc=datetime(2026, 12, 16, 12, 0, tzinfo=UTC),
        end_utc=datetime(2026, 12, 16, 18, 0, tzinfo=UTC),
        checkin_status=RotationCheckinStatus.NOT_REQUIRED,
    )
    session = mock_session()
    ctx = MagicMock()
    ctx.all.return_value = [s_bob]
    fill = MagicMock()
    fill.all.return_value = []
    session.scalars.side_effect = [ctx, fill]
    session.execute.return_value = MagicMock()

    await apply_slot_interval_override(
        session=session,
        rotation_id=rid,
        server_id=111,
        slot_id=slot_id,
        user_id=222,
        start_utc=datetime(2026, 12, 16, 12, 0, tzinfo=UTC),
        end_utc=datetime(2026, 12, 16, 16, 0, tzinfo=UTC),
        curr_time=now,
        team_id=uuid4(),
        team_name="Team 1",
        slot_name="Top",
    )
    _, bob_trim_params = compile_pg(session.execute.await_args_list[0].args[0])
    assert bob_trim_params["start_utc"] == datetime(2026, 12, 16, 16, 0, tzinfo=UTC)
    assert bob_trim_params["checkin_status"] is RotationCheckinStatus.PENDING

    # 2) Start-trimming the SAME user's NOT_REQUIRED shift within 18h suppresses it back to NOT_REQUIRED.
    s_alice = make_shift(
        rotation_id=rid,
        slot_id=slot_id,
        user_id=222,
        start_utc=datetime(2026, 12, 16, 12, 0, tzinfo=UTC),
        end_utc=datetime(2026, 12, 16, 18, 0, tzinfo=UTC),
        checkin_status=RotationCheckinStatus.NOT_REQUIRED,
    )
    session_same = mock_session()
    ctx_same = MagicMock()
    ctx_same.all.return_value = [s_alice]
    fill_same = MagicMock()
    fill_same.all.return_value = []
    session_same.scalars.side_effect = [ctx_same, fill_same]
    session_same.execute.return_value = MagicMock()

    await apply_slot_interval_override(
        session=session_same,
        rotation_id=rid,
        server_id=111,
        slot_id=slot_id,
        user_id=222,
        start_utc=datetime(2026, 12, 16, 12, 0, tzinfo=UTC),
        end_utc=datetime(2026, 12, 16, 16, 0, tzinfo=UTC),
        curr_time=now,
        team_id=uuid4(),
        team_name="Team 1",
        slot_name="Top",
    )
    _, suppress_params = compile_pg(session_same.execute.await_args_list[-1].args[0])
    assert suppress_params["checkin_status"] is RotationCheckinStatus.NOT_REQUIRED
    assert suppress_params["id_1"] == s_alice.id

    # 3) walk_prior_chain_start stops at CONFIRMED boundary:
    #    [00:00, 12:00) NOT_REQUIRED + [12:00, 20:00) CONFIRMED + new [20:00, 22:00) -> 10h <= 18h -> NOT_REQUIRED.
    s_old = make_shift(
        rotation_id=rid,
        slot_id=slot_id,
        user_id=222,
        start_utc=datetime(2026, 12, 16, 0, 0, tzinfo=UTC),
        end_utc=datetime(2026, 12, 16, 12, 0, tzinfo=UTC),
        checkin_status=RotationCheckinStatus.NOT_REQUIRED,
    )
    s_confirmed = make_shift(
        rotation_id=rid,
        slot_id=slot_id,
        user_id=222,
        start_utc=datetime(2026, 12, 16, 12, 0, tzinfo=UTC),
        end_utc=datetime(2026, 12, 16, 20, 0, tzinfo=UTC),
        checkin_status=RotationCheckinStatus.CONFIRMED,
    )
    session_boundary = mock_session()
    ctx_b = MagicMock()
    ctx_b.all.return_value = [s_old, s_confirmed]
    fill_b = MagicMock()
    fill_b.all.return_value = []
    session_boundary.scalars.side_effect = [ctx_b, fill_b]
    session_boundary.execute.return_value = MagicMock()

    res_b = await apply_slot_interval_override(
        session=session_boundary,
        rotation_id=rid,
        server_id=111,
        slot_id=slot_id,
        user_id=222,
        start_utc=datetime(2026, 12, 16, 20, 0, tzinfo=UTC),
        end_utc=datetime(2026, 12, 16, 22, 0, tzinfo=UTC),
        curr_time=now,
        team_id=uuid4(),
        team_name="Team 1",
        slot_name="Top",
    )
    assert res_b.inserted_shift.checkin_status is RotationCheckinStatus.NOT_REQUIRED


async def test_reconcile_following_checkin_restores_pending_on_assign() -> None:
    rid = uuid4()
    team_id = uuid4()
    slot_a_id = uuid4()

    # a) Assign places User B [12:00, 14:00) right before User A's untouched [14:00, 16:00) NOT_REQUIRED shift
    #    with now=12:00 (14:00 > 12:15), so User A's following shift must be restored to PENDING.
    now_a = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
    s_a_follow = make_shift(
        rotation_id=rid,
        slot_id=slot_a_id,
        user_id=222,
        start_utc=datetime(2026, 12, 16, 14, 0, tzinfo=UTC),
        end_utc=datetime(2026, 12, 16, 16, 0, tzinfo=UTC),
        source=RotationShiftSource.MANUAL,
        checkin_status=RotationCheckinStatus.NOT_REQUIRED,
    )
    sess_a = mock_session()
    ctx_a = MagicMock()
    ctx_a.all.return_value = [s_a_follow]
    fill_a = MagicMock()
    fill_a.all.return_value = []
    sess_a.scalars.side_effect = [ctx_a, fill_a]
    sess_a.execute.return_value = MagicMock()

    await apply_slot_interval_override(
        session=sess_a,
        rotation_id=rid,
        server_id=111,
        slot_id=slot_a_id,
        user_id=333,
        start_utc=datetime(2026, 12, 16, 12, 0, tzinfo=UTC),
        end_utc=datetime(2026, 12, 16, 14, 0, tzinfo=UTC),
        curr_time=now_a,
        team_id=team_id,
        team_name="Team 1",
        slot_name="Top",
    )
    upd_sql_a, upd_params_a = compile_pg(sess_a.execute.await_args_list[-1].args[0])
    assert upd_sql_a.startswith("UPDATE rotation_shifts")
    assert upd_params_a["checkin_status"] is RotationCheckinStatus.PENDING
    assert upd_params_a["id_1"] == s_a_follow.id

    # b) Assign places User A [02:00, 16:00) right before User A's untouched [16:00, 21:00) NOT_REQUIRED shift
    #    (total 19h > 18h, now=01:00), so [16:00, 21:00) must be restored to PENDING.
    now_b = datetime(2026, 12, 16, 1, 0, tzinfo=UTC)
    s_b_follow = make_shift(
        rotation_id=rid,
        slot_id=slot_a_id,
        user_id=222,
        start_utc=datetime(2026, 12, 16, 16, 0, tzinfo=UTC),
        end_utc=datetime(2026, 12, 16, 21, 0, tzinfo=UTC),
        checkin_status=RotationCheckinStatus.NOT_REQUIRED,
    )
    sess_b = mock_session()
    ctx_b = MagicMock()
    ctx_b.all.return_value = [s_b_follow]
    fill_b = MagicMock()
    fill_b.all.return_value = []
    sess_b.scalars.side_effect = [ctx_b, fill_b]
    sess_b.execute.return_value = MagicMock()

    await apply_slot_interval_override(
        session=sess_b,
        rotation_id=rid,
        server_id=111,
        slot_id=slot_a_id,
        user_id=222,
        start_utc=datetime(2026, 12, 16, 2, 0, tzinfo=UTC),
        end_utc=datetime(2026, 12, 16, 16, 0, tzinfo=UTC),
        curr_time=now_b,
        team_id=team_id,
        team_name="Team 1",
        slot_name="Top",
    )
    upd_sql_b, upd_params_b = compile_pg(sess_b.execute.await_args_list[-1].args[0])
    assert upd_sql_b.startswith("UPDATE rotation_shifts")
    assert upd_params_b["checkin_status"] is RotationCheckinStatus.PENDING
    assert upd_params_b["id_1"] == s_b_follow.id

    # c) Assign places User B [12:00, 12:10) right before User A's untouched [12:10, 14:00) NOT_REQUIRED shift
    #    with now=12:00 (12:10 <= 12:15), so NO PENDING update should be issued.
    s_c_follow = make_shift(
        rotation_id=rid,
        slot_id=slot_a_id,
        user_id=222,
        start_utc=datetime(2026, 12, 16, 12, 10, tzinfo=UTC),
        end_utc=datetime(2026, 12, 16, 14, 0, tzinfo=UTC),
        checkin_status=RotationCheckinStatus.NOT_REQUIRED,
    )
    sess_c = mock_session()
    ctx_c = MagicMock()
    ctx_c.all.return_value = [s_c_follow]
    fill_c = MagicMock()
    fill_c.all.return_value = []
    sess_c.scalars.side_effect = [ctx_c, fill_c]
    sess_c.execute.return_value = MagicMock()

    await apply_slot_interval_override(
        session=sess_c,
        rotation_id=rid,
        server_id=111,
        slot_id=slot_a_id,
        user_id=333,
        start_utc=datetime(2026, 12, 16, 12, 0, tzinfo=UTC),
        end_utc=datetime(2026, 12, 16, 12, 10, tzinfo=UTC),
        curr_time=now_a,
        team_id=team_id,
        team_name="Team 1",
        slot_name="Top",
    )
    # Only the INSERT call should have executed; no UPDATE to PENDING.
    assert sess_c.execute.await_count == 1
