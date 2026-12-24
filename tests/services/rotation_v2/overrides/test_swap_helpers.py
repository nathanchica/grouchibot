"""Unit tests for `services.rotation_v2.overrides.swap_helpers`."""

from unittest.mock import AsyncMock

import pytest

from data.rotation_v2.constants import (
    RotationBlockSource,
    RotationBlockState,
    RotationPlaytimeEndReason,
    RotationStatus,
    RotationWakeKind,
)
from data.rotation_v2.errors import (
    RotationExclusivityConflictKind,
    RotationPlaytimeSessionConflictError,
)
from services.rotation_v2.common import RotationActor, RotationRef
from services.rotation_v2.effects import SchedulerWakeEffect, StickyBoardEffect
from services.rotation_v2.errors import RotationV2ErrorCode, RotationV2ServiceError
from services.rotation_v2.grid import iter_30m_blocks
from services.rotation_v2.overrides import swap_helpers
from services.rotation_v2.overrides.swap_helpers import (
    apply_swap_block_writes_in_uow,
    build_swap_boundary_and_sticky_effects,
    cancel_checkins_for_swap_in_uow,
    close_sessions_for_swap_in_uow,
    load_swap_state_in_uow,
    plan_swap_displacements,
    start_sessions_for_swap_in_uow,
    validate_swap_duration_limits,
)
from tests.services.rotation_v2.overrides.helpers import make_leader
from tests.services.rotation_v2.shift_fakes import (
    build_shift_uow_factory,
    make_block,
    make_checkin,
    make_rotation,
    make_session,
    make_slot,
    make_team,
    utc_at,
)


async def test_load_swap_state_validation_and_lookback():
    rot = make_rotation(horizon_end_utc=utc_at(16, 0))
    team = make_team(rot.id, "ch19")
    slot_a = make_slot(rot.id, team.id, "Top")
    slot_b = make_slot(rot.id, team.id, "Bottom")
    now = utc_at(8, 10)
    blocks = [
        make_block(rot.id, slot_a.id, 10, utc_at(7, 30), state=RotationBlockState.CONFIRMED),
        make_block(rot.id, slot_a.id, 10, utc_at(8, 0), state=RotationBlockState.CONFIRMED),
    ]
    uow_factory, _ = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot_a, slot_b),
        leaders=(make_leader(rot.id, 1),),
        blocks=blocks,
    )

    # include_lookback=False omits blocks before current_block_utc.
    async with uow_factory() as uow:
        precheck_state = await load_swap_state_in_uow(
            uow=uow,
            server_id=100,
            actor=RotationActor(user_id=1),
            rotation=RotationRef.by_id(rot.id),
            slot_a="Top",
            slot_b="Bottom",
            team_a=None,
            team_b=None,
            now_utc=now,
            lock=False,
            include_lookback=False,
        )
    assert utc_at(7, 30) not in precheck_state.side_a.blocks_by_start
    assert precheck_state.side_a.holder_user_id == 10
    assert precheck_state.side_b.holder_user_id is None

    # include_lookback=True includes prior blocks for session continuity checks.
    async with uow_factory() as uow:
        locked_state = await load_swap_state_in_uow(
            uow=uow,
            server_id=100,
            actor=RotationActor(user_id=1),
            rotation=RotationRef.by_id(rot.id),
            slot_a="Top",
            slot_b="Bottom",
            team_a=None,
            team_b=None,
            now_utc=now,
            lock=True,
            include_lookback=True,
        )
    assert utc_at(7, 30) in locked_state.side_a.blocks_by_start

    # Reject same slot.
    async with uow_factory() as uow:
        with pytest.raises(RotationV2ServiceError) as exc_same:
            await load_swap_state_in_uow(
                uow=uow,
                server_id=100,
                actor=RotationActor(user_id=1),
                rotation=RotationRef.by_id(rot.id),
                slot_a="Top",
                slot_b="Top",
                team_a=None,
                team_b=None,
                now_utc=now,
                lock=False,
                include_lookback=False,
            )
    assert exc_same.value.code is RotationV2ErrorCode.SWAP_SAME_SLOT

    # Reject when neither slot has an active (non-UNCONFIRMED) holder.
    empty_factory, _ = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot_a, slot_b),
        leaders=(make_leader(rot.id, 1),),
        blocks=[make_block(rot.id, slot_a.id, 10, utc_at(8, 0), state=RotationBlockState.UNCONFIRMED)],
    )
    async with empty_factory() as uow:
        with pytest.raises(RotationV2ServiceError) as exc_none:
            await load_swap_state_in_uow(
                uow=uow,
                server_id=100,
                actor=RotationActor(user_id=1),
                rotation=RotationRef.by_id(rot.id),
                slot_a="Top",
                slot_b="Bottom",
                team_a=None,
                team_b=None,
                now_utc=now,
                lock=False,
                include_lookback=False,
            )
    assert exc_none.value.code is RotationV2ErrorCode.SWAP_NO_ACTIVE_HOLDER

    # Reject non-running rotation.
    stopped_rot = make_rotation(status=RotationStatus.STOPPED)
    stopped_factory, _ = build_shift_uow_factory(
        rotation=stopped_rot,
        leaders=(make_leader(stopped_rot.id, 1),),
    )
    async with stopped_factory() as uow:
        with pytest.raises(RotationV2ServiceError) as exc_stopped:
            await load_swap_state_in_uow(
                uow=uow,
                server_id=100,
                actor=RotationActor(user_id=1),
                rotation=RotationRef.by_id(stopped_rot.id),
                slot_a="Top",
                slot_b="Bottom",
                team_a=None,
                team_b=None,
                now_utc=now,
                lock=False,
                include_lookback=False,
            )
    assert exc_stopped.value.code is RotationV2ErrorCode.ROTATION_NOT_RUNNING


async def test_validate_swap_duration_limits_and_plan_displacements():
    rot = make_rotation(horizon_end_utc=utc_at(30, 0))
    team = make_team(rot.id, "ch19")
    slot_a = make_slot(rot.id, team.id, "Top")
    slot_b = make_slot(rot.id, team.id, "Bottom")
    now = utc_at(8, 10)

    # 2h moved + 17h existing following on slot_b exceeds 18h cap.
    overflow_blocks = [
        *[
            make_block(rot.id, slot_a.id, 10, tick, state=RotationBlockState.CONFIRMED)
            for tick in iter_30m_blocks(start_utc=utc_at(8, 0), end_utc=utc_at(10, 0))
        ],
        *[
            make_block(rot.id, slot_b.id, 10, tick, state=RotationBlockState.CONFIRMED)
            for tick in iter_30m_blocks(start_utc=utc_at(10, 0), end_utc=utc_at(27, 0))
        ],
    ]
    overflow_factory, _ = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot_a, slot_b),
        leaders=(make_leader(rot.id, 1),),
        blocks=overflow_blocks,
    )
    async with overflow_factory() as uow:
        overflow_state = await load_swap_state_in_uow(
            uow=uow,
            server_id=100,
            actor=RotationActor(user_id=1),
            rotation=RotationRef.by_id(rot.id),
            slot_a="Top",
            slot_b="Bottom",
            team_a=None,
            team_b=None,
            now_utc=now,
            lock=True,
            include_lookback=True,
        )
    with pytest.raises(RotationV2ServiceError) as exc_18h:
        validate_swap_duration_limits(state=overflow_state)
    assert exc_18h.value.code is RotationV2ErrorCode.SHIFT_DURATION_EXCEEDED

    # Destination preceding + moved > 18h cap is rejected cleanly.
    preceding_overflow_blocks = [
        *[
            make_block(rot.id, slot_b.id, 10, tick, state=RotationBlockState.CONFIRMED)
            for tick in iter_30m_blocks(start_utc=utc_at(0, 0), end_utc=utc_at(17, 0))
        ],
        *[
            make_block(rot.id, slot_a.id, 10, tick, state=RotationBlockState.CONFIRMED)
            for tick in iter_30m_blocks(start_utc=utc_at(17, 0), end_utc=utc_at(18, 30))
        ],
    ]
    prec_overflow_factory, _ = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot_a, slot_b),
        leaders=(make_leader(rot.id, 1),),
        blocks=preceding_overflow_blocks,
    )
    async with prec_overflow_factory() as uow:
        prec_overflow_state = await load_swap_state_in_uow(
            uow=uow,
            server_id=100,
            actor=RotationActor(user_id=1),
            rotation=RotationRef.by_id(rot.id),
            slot_a="Top",
            slot_b="Bottom",
            team_a=None,
            team_b=None,
            now_utc=utc_at(17, 10),
            lock=True,
            include_lookback=True,
        )
    with pytest.raises(RotationV2ServiceError) as exc_prec_18h:
        validate_swap_duration_limits(state=prec_overflow_state)
    assert exc_prec_18h.value.code is RotationV2ErrorCode.SHIFT_DURATION_EXCEEDED

    # Swapping onto block 37 (36 preceding blocks on dest) returns dest slot ID for starts_new_stint reset.
    reset_blocks = [
        *[
            make_block(rot.id, slot_b.id, 10, tick, state=RotationBlockState.CONFIRMED)
            for tick in iter_30m_blocks(start_utc=utc_at(0, 0), end_utc=utc_at(18, 0))
        ],
        make_block(rot.id, slot_a.id, 10, utc_at(18, 0), state=RotationBlockState.CONFIRMED),
    ]
    reset_factory, _ = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot_a, slot_b),
        leaders=(make_leader(rot.id, 1),),
        blocks=reset_blocks,
    )
    async with reset_factory() as uow:
        reset_state = await load_swap_state_in_uow(
            uow=uow,
            server_id=100,
            actor=RotationActor(user_id=1),
            rotation=RotationRef.by_id(rot.id),
            slot_a="Top",
            slot_b="Bottom",
            team_a=None,
            team_b=None,
            now_utc=utc_at(18, 10),
            lock=True,
            include_lookback=True,
        )
    reset_slots = validate_swap_duration_limits(state=reset_state)
    assert reset_slots == frozenset({slot_b.id})

    # Third-party displacements and tail user IDs detected on both sides.
    blocks = [
        make_block(rot.id, slot_a.id, 10, utc_at(8, 0), state=RotationBlockState.CONFIRMED),
        make_block(rot.id, slot_a.id, 30, utc_at(8, 30), state=RotationBlockState.CONFIRMED),
        make_block(rot.id, slot_a.id, 30, utc_at(9, 0), state=RotationBlockState.CONFIRMED),
        make_block(rot.id, slot_b.id, 20, utc_at(8, 0), state=RotationBlockState.CONFIRMED),
        make_block(rot.id, slot_b.id, 20, utc_at(8, 30), state=RotationBlockState.CONFIRMED),
    ]
    disp_factory, _ = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot_a, slot_b),
        leaders=(make_leader(rot.id, 1),),
        blocks=blocks,
    )
    async with disp_factory() as uow:
        disp_state = await load_swap_state_in_uow(
            uow=uow,
            server_id=100,
            actor=RotationActor(user_id=1),
            rotation=RotationRef.by_id(rot.id),
            slot_a="Top",
            slot_b="Bottom",
            team_a=None,
            team_b=None,
            now_utc=now,
            lock=True,
            include_lookback=True,
        )
    plan = plan_swap_displacements(state=disp_state)
    assert [b.user_id for b in plan.displaced_a] == [30]
    assert plan.tail_user_id_a == 30
    assert plan.displaced_b == ()
    assert plan.tail_user_id_b is None
    assert len(plan.displaced_spans) == 1
    assert plan.displaced_spans[0].user_id == 30
    assert plan.displaced_spans[0].start_utc == utc_at(8, 30)
    assert plan.displaced_spans[0].end_utc == utc_at(9, 0)


async def test_close_sessions_and_cancel_checkins_for_swap():
    rot = make_rotation(horizon_end_utc=utc_at(16, 0))
    team = make_team(rot.id, "ch19")
    slot_a = make_slot(rot.id, team.id, "Top")
    slot_b = make_slot(rot.id, team.id, "Bottom")
    slot_c = make_slot(rot.id, team.id, "Mid")
    now = utc_at(8, 10)
    blocks = [
        # Holder 10 active confirmed on slot_a 8:00-9:00.
        make_block(rot.id, slot_a.id, 10, utc_at(8, 0), state=RotationBlockState.CONFIRMED),
        make_block(rot.id, slot_a.id, 10, utc_at(8, 30), state=RotationBlockState.CONFIRMED),
        # Holder 20 active on slot_b 8:00-9:00, ending UNCONFIRMED at 8:30.
        make_block(rot.id, slot_b.id, 20, utc_at(8, 0), state=RotationBlockState.CONFIRMED),
        make_block(rot.id, slot_b.id, 20, utc_at(8, 30), state=RotationBlockState.UNCONFIRMED),
        # Holder 10 continuation UNCONFIRMED block on slot_b at 9:00 matching ci_cont_b.
        make_block(rot.id, slot_b.id, 10, utc_at(9, 0), state=RotationBlockState.UNCONFIRMED),
    ]
    sess_a = make_session(rot.id, slot_a.id, 10, started_at=utc_at(8, 0))
    sess_stale_on_b = make_session(rot.id, slot_b.id, 99, started_at=utc_at(7, 0))
    sess_stale_holder_c = make_session(rot.id, slot_c.id, 10, started_at=utc_at(7, 0))

    ci_overlap = make_checkin(
        rot.id,
        slot_a.id,
        10,
        shift_start_utc=utc_at(8, 0),
        shift_end_utc=utc_at(9, 0),
        pinged_at=utc_at(7, 45),
        deadline_at=utc_at(8, 0),
        message_id=501,
    )
    # Continuation check-in for holder 10 on slot_b starting at end_a (9:00) should be cancelled.
    ci_cont_b = make_checkin(
        rot.id,
        slot_b.id,
        10,
        shift_start_utc=utc_at(9, 0),
        shift_end_utc=utc_at(10, 0),
        pinged_at=utc_at(8, 45),
        deadline_at=utc_at(9, 0),
        message_id=502,
    )
    # Continuation check-in for holder 20 on slot_a at end_b (9:00) stays active because moved_b ends UNCONFIRMED.
    ci_cont_a = make_checkin(
        rot.id,
        slot_a.id,
        20,
        shift_start_utc=utc_at(9, 0),
        shift_end_utc=utc_at(10, 0),
        pinged_at=utc_at(8, 45),
        deadline_at=utc_at(9, 0),
        message_id=503,
    )

    uow_factory, _ = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot_a, slot_b, slot_c),
        leaders=(make_leader(rot.id, 1),),
        blocks=blocks,
        sessions=[sess_a, sess_stale_on_b, sess_stale_holder_c],
        checkins=[ci_overlap, ci_cont_b, ci_cont_a],
    )
    async with uow_factory() as uow:
        state = await load_swap_state_in_uow(
            uow=uow,
            server_id=100,
            actor=RotationActor(user_id=1),
            rotation=RotationRef.by_id(rot.id),
            slot_a="Top",
            slot_b="Bottom",
            team_a=None,
            team_b=None,
            now_utc=now,
            lock=True,
            include_lookback=True,
        )
        closed = await close_sessions_for_swap_in_uow(uow=uow, server_id=100, state=state)
        ci_ids, ci_msg_ids = await cancel_checkins_for_swap_in_uow(uow=uow, state=state)

    closed_by_id = {s.id: s for s in closed}
    assert closed_by_id[sess_a.id].end_reason is RotationPlaytimeEndReason.SWAPPED
    assert sess_stale_on_b.id in closed_by_id
    assert sess_stale_holder_c.id in closed_by_id
    assert closed_by_id[sess_stale_on_b.id].end_reason is not RotationPlaytimeEndReason.SWAPPED
    assert closed_by_id[sess_stale_holder_c.id].end_reason is not RotationPlaytimeEndReason.SWAPPED

    assert set(ci_ids) == {ci_overlap.id, ci_cont_b.id}
    assert set(ci_msg_ids) == {501, 502}


async def test_cancel_checkins_for_swap_keeps_starts_new_stint_continuation():
    rot = make_rotation(horizon_end_utc=utc_at(16, 0))
    team = make_team(rot.id, "ch19")
    slot_a = make_slot(rot.id, team.id, "Top")
    slot_b = make_slot(rot.id, team.id, "Bottom")
    now = utc_at(8, 16)
    blocks = [
        make_block(rot.id, slot_a.id, 10, utc_at(8, 0), state=RotationBlockState.CONFIRMED),
        make_block(
            rot.id,
            slot_b.id,
            10,
            utc_at(8, 30),
            state=RotationBlockState.UNCONFIRMED,
            starts_new_stint=True,
        ),
    ]
    ci_new_stint = make_checkin(
        rot.id,
        slot_b.id,
        10,
        shift_start_utc=utc_at(8, 30),
        shift_end_utc=utc_at(9, 0),
        pinged_at=utc_at(8, 15),
        deadline_at=utc_at(8, 25),
        message_id=504,
    )
    uow_factory, _ = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot_a, slot_b),
        leaders=(make_leader(rot.id, 1),),
        blocks=blocks,
        checkins=[ci_new_stint],
    )
    async with uow_factory() as uow:
        state = await load_swap_state_in_uow(
            uow=uow,
            server_id=100,
            actor=RotationActor(user_id=1),
            rotation=RotationRef.by_id(rot.id),
            slot_a="Top",
            slot_b="Bottom",
            team_a=None,
            team_b=None,
            now_utc=now,
            lock=True,
            include_lookback=True,
        )
        ci_ids, ci_msg_ids = await cancel_checkins_for_swap_in_uow(uow=uow, state=state)

    assert ci_ids == ()
    assert ci_msg_ids == ()


async def test_apply_writes_normalization_and_live_maps():
    rot = make_rotation(horizon_end_utc=utc_at(16, 0))
    team = make_team(rot.id, "ch19")
    slot_a = make_slot(rot.id, team.id, "Top")
    slot_b = make_slot(rot.id, team.id, "Bottom")
    now = utc_at(8, 10)
    blocks = [
        make_block(rot.id, slot_a.id, 10, utc_at(8, 0), state=RotationBlockState.CONFIRMED),
        make_block(
            rot.id,
            slot_a.id,
            10,
            utc_at(8, 30),
            source=RotationBlockSource.SEED,
            state=RotationBlockState.UNCONFIRMED,
        ),
        make_block(rot.id, slot_b.id, 20, utc_at(8, 0), state=RotationBlockState.CONFIRMED),
    ]
    uow_factory, state_store = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot_a, slot_b),
        leaders=(make_leader(rot.id, 1),),
        blocks=blocks,
    )
    async with uow_factory() as uow:
        state = await load_swap_state_in_uow(
            uow=uow,
            server_id=100,
            actor=RotationActor(user_id=1),
            rotation=RotationRef.by_id(rot.id),
            slot_a="Top",
            slot_b="Bottom",
            team_a=None,
            team_b=None,
            now_utc=now,
            lock=True,
            include_lookback=True,
        )
        plan = plan_swap_displacements(state=state)
        written = await apply_swap_block_writes_in_uow(uow=uow, server_id=100, state=state, displacement_plan=plan)
        effects = build_swap_boundary_and_sticky_effects(server_id=100, updated_rotation=rot, state=state)

    assert len(written) == 3
    # Live maps reflect swapped blocks immediately.
    assert state.side_a.blocks_by_start[utc_at(8, 0)].user_id == 20
    assert utc_at(8, 30) not in state.side_a.blocks_by_start
    assert state.side_b.blocks_by_start[utc_at(8, 0)].user_id == 10
    assert state.side_b.blocks_by_start[utc_at(8, 30)].user_id == 10
    # SEED + UNCONFIRMED normalized to MANUAL.
    assert state_store["blocks"][(slot_b.id, utc_at(8, 30))].source is RotationBlockSource.MANUAL
    assert any(isinstance(e, StickyBoardEffect) for e in effects)
    assert (
        sum(
            1
            for e in effects
            if isinstance(e, SchedulerWakeEffect) and e.wake_kind is RotationWakeKind.PLAYTIME_BOUNDARY
        )
        == 2
    )
    # Holder 10 moved CONFIRMED 8:00 + UNCONFIRMED 8:30, so PLAYTIME_BOUNDARY wakes at 8:30 (not 9:00).
    assert any(
        isinstance(e, SchedulerWakeEffect)
        and e.wake_kind is RotationWakeKind.PLAYTIME_BOUNDARY
        and e.wake_at_utc == utc_at(8, 30)
        for e in effects
    )


async def test_apply_writes_marks_starts_new_stint_on_first_block_for_reset_dest_slot():
    rot = make_rotation(horizon_end_utc=utc_at(30, 0))
    team = make_team(rot.id, "ch19")
    slot_a = make_slot(rot.id, team.id, "Top")
    slot_b = make_slot(rot.id, team.id, "Bottom")
    blocks = [
        *[
            make_block(rot.id, slot_b.id, 10, tick, state=RotationBlockState.CONFIRMED)
            for tick in iter_30m_blocks(start_utc=utc_at(0, 0), end_utc=utc_at(18, 0))
        ],
        make_block(rot.id, slot_a.id, 10, utc_at(18, 0), state=RotationBlockState.CONFIRMED),
        make_block(rot.id, slot_a.id, 10, utc_at(18, 30), state=RotationBlockState.CONFIRMED),
    ]
    uow_factory, state_store = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot_a, slot_b),
        leaders=(make_leader(rot.id, 1),),
        blocks=blocks,
    )
    async with uow_factory() as uow:
        state = await load_swap_state_in_uow(
            uow=uow,
            server_id=100,
            actor=RotationActor(user_id=1),
            rotation=RotationRef.by_id(rot.id),
            slot_a="Top",
            slot_b="Bottom",
            team_a=None,
            team_b=None,
            now_utc=utc_at(18, 10),
            lock=True,
            include_lookback=True,
        )
        reset_slots = validate_swap_duration_limits(state=state)
        plan = plan_swap_displacements(state=state)
        await apply_swap_block_writes_in_uow(
            uow=uow,
            server_id=100,
            state=state,
            displacement_plan=plan,
            stint_reset_dest_slot_ids=reset_slots,
        )

    assert state_store["blocks"][(slot_b.id, utc_at(18, 0))].starts_new_stint is True
    assert state_store["blocks"][(slot_b.id, utc_at(18, 30))].starts_new_stint is False


async def test_validate_duration_honors_moved_head_starts_new_stint():
    rot = make_rotation(horizon_end_utc=utc_at(40, 0))
    team = make_team(rot.id, "ch19")
    slot_a = make_slot(rot.id, team.id, "Top")
    slot_b = make_slot(rot.id, team.id, "Bottom")
    # 34 preceding blocks (17h) on dest slot_b + 4 moved blocks (2h) from slot_a whose head
    # already starts a fresh stint must pass and mark slot_b for starts_new_stint.
    valid_blocks = [
        *[
            make_block(rot.id, slot_b.id, 10, tick, state=RotationBlockState.CONFIRMED)
            for tick in iter_30m_blocks(start_utc=utc_at(0, 0), end_utc=utc_at(17, 0))
        ],
        make_block(rot.id, slot_a.id, 10, utc_at(17, 0), state=RotationBlockState.CONFIRMED, starts_new_stint=True),
        *[
            make_block(rot.id, slot_a.id, 10, tick, state=RotationBlockState.CONFIRMED)
            for tick in iter_30m_blocks(start_utc=utc_at(17, 30), end_utc=utc_at(19, 0))
        ],
    ]
    valid_factory, _ = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot_a, slot_b),
        leaders=(make_leader(rot.id, 1),),
        blocks=valid_blocks,
    )
    async with valid_factory() as uow:
        valid_state = await load_swap_state_in_uow(
            uow=uow,
            server_id=100,
            actor=RotationActor(user_id=1),
            rotation=RotationRef.by_id(rot.id),
            slot_a="Top",
            slot_b="Bottom",
            team_a=None,
            team_b=None,
            now_utc=utc_at(17, 10),
            lock=True,
            include_lookback=True,
        )
    assert validate_swap_duration_limits(state=valid_state) == frozenset({slot_b.id})

    # Even with starts_new_stint=True on the moved head, moved + following > 18h on dest still fails.
    following_overflow_blocks = [
        make_block(rot.id, slot_a.id, 10, utc_at(17, 0), state=RotationBlockState.CONFIRMED, starts_new_stint=True),
        *[
            make_block(rot.id, slot_a.id, 10, tick, state=RotationBlockState.CONFIRMED)
            for tick in iter_30m_blocks(start_utc=utc_at(17, 30), end_utc=utc_at(19, 0))
        ],
        *[
            make_block(rot.id, slot_b.id, 10, tick, state=RotationBlockState.CONFIRMED)
            for tick in iter_30m_blocks(start_utc=utc_at(19, 0), end_utc=utc_at(36, 0))
        ],
    ]
    overflow_factory, _ = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot_a, slot_b),
        leaders=(make_leader(rot.id, 1),),
        blocks=following_overflow_blocks,
    )
    async with overflow_factory() as uow:
        overflow_state = await load_swap_state_in_uow(
            uow=uow,
            server_id=100,
            actor=RotationActor(user_id=1),
            rotation=RotationRef.by_id(rot.id),
            slot_a="Top",
            slot_b="Bottom",
            team_a=None,
            team_b=None,
            now_utc=utc_at(17, 10),
            lock=True,
            include_lookback=True,
        )
    with pytest.raises(RotationV2ServiceError) as exc_18h:
        validate_swap_duration_limits(state=overflow_state)
    assert exc_18h.value.code is RotationV2ErrorCode.SHIFT_DURATION_EXCEEDED


async def test_apply_writes_preserves_moved_head_starts_new_stint_without_reset_set():
    rot = make_rotation(horizon_end_utc=utc_at(16, 0))
    team = make_team(rot.id, "ch19")
    slot_a = make_slot(rot.id, team.id, "Top")
    slot_b = make_slot(rot.id, team.id, "Bottom")
    blocks = [
        make_block(rot.id, slot_a.id, 10, utc_at(8, 0), state=RotationBlockState.CONFIRMED, starts_new_stint=True),
        make_block(rot.id, slot_a.id, 10, utc_at(8, 30), state=RotationBlockState.CONFIRMED),
    ]
    uow_factory, state_store = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot_a, slot_b),
        leaders=(make_leader(rot.id, 1),),
        blocks=blocks,
    )
    async with uow_factory() as uow:
        state = await load_swap_state_in_uow(
            uow=uow,
            server_id=100,
            actor=RotationActor(user_id=1),
            rotation=RotationRef.by_id(rot.id),
            slot_a="Top",
            slot_b="Bottom",
            team_a=None,
            team_b=None,
            now_utc=utc_at(8, 10),
            lock=True,
            include_lookback=True,
        )
        plan = plan_swap_displacements(state=state)
        await apply_swap_block_writes_in_uow(
            uow=uow,
            server_id=100,
            state=state,
            displacement_plan=plan,
            stint_reset_dest_slot_ids=frozenset(),
        )

    assert state_store["blocks"][(slot_b.id, utc_at(8, 0))].starts_new_stint is True
    assert state_store["blocks"][(slot_b.id, utc_at(8, 30))].starts_new_stint is False


async def test_start_sessions_defers_server_user_and_reraises_other_conflicts(monkeypatch: pytest.MonkeyPatch):
    rot = make_rotation(horizon_end_utc=utc_at(16, 0))
    team = make_team(rot.id, "ch19")
    slot_a = make_slot(rot.id, team.id, "Top")
    slot_b = make_slot(rot.id, team.id, "Bottom")
    now = utc_at(8, 10)
    blocks = [make_block(rot.id, slot_a.id, 10, utc_at(8, 0), state=RotationBlockState.CONFIRMED)]
    uow_factory, _ = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot_a, slot_b),
        leaders=(make_leader(rot.id, 1),),
        blocks=blocks,
    )
    async with uow_factory() as uow:
        state = await load_swap_state_in_uow(
            uow=uow,
            server_id=100,
            actor=RotationActor(user_id=1),
            rotation=RotationRef.by_id(rot.id),
            slot_a="Top",
            slot_b="Bottom",
            team_a=None,
            team_b=None,
            now_utc=now,
            lock=True,
            include_lookback=True,
        )

        # SERVER_USER conflict is deferred with a PLAYTIME_BOUNDARY wake effect.
        monkeypatch.setattr(
            swap_helpers,
            "start_playtime_session_in_uow",
            AsyncMock(
                side_effect=RotationPlaytimeSessionConflictError(
                    conflict_kind=RotationExclusivityConflictKind.SERVER_USER,
                    slot_id=slot_b.id,
                    user_id=10,
                )
            ),
        )
        deferred = await start_sessions_for_swap_in_uow(uow=uow, server_id=100, state=state)
        assert deferred.started_sessions == ()
        assert deferred.deferred_conflict_slot_ids == (slot_b.id,)
        assert len(deferred.effects) == 1
        assert isinstance(deferred.effects[0], SchedulerWakeEffect)
        assert deferred.effects[0].wake_kind is RotationWakeKind.PLAYTIME_BOUNDARY

        # Non-SERVER_USER conflict is re-raised.
        monkeypatch.setattr(
            swap_helpers,
            "start_playtime_session_in_uow",
            AsyncMock(
                side_effect=RotationPlaytimeSessionConflictError(
                    conflict_kind=RotationExclusivityConflictKind.SLOT,
                    slot_id=slot_b.id,
                    user_id=10,
                )
            ),
        )
        with pytest.raises(RotationPlaytimeSessionConflictError) as exc_slot:
            await start_sessions_for_swap_in_uow(uow=uow, server_id=100, state=state)
        assert exc_slot.value.conflict_kind is RotationExclusivityConflictKind.SLOT
