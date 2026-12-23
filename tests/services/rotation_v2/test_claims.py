"""Unit tests for `services.rotation_v2.claims`."""

from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from data.rotation_v2.constants import (
    RotationBlockSource,
    RotationBlockState,
    RotationCheckinStatus,
    RotationFillReason,
    RotationOptOutReason,
    RotationPlaytimeEndReason,
    RotationWakeKind,
)
from data.rotation_v2.types import RotationMemberRecord, RotationOptOutRecord
from services.rotation_v2.claims import claim_slot_gap, get_claimable_gap_options_for_user
from services.rotation_v2.common import RotationActor, RotationRef, SlotRef
from services.rotation_v2.effects import RotationEffectDispatcher
from services.rotation_v2.eligibility import MemberEligibilityResult, RotationEligibilityFailure
from services.rotation_v2.errors import RotationV2ErrorCode, RotationV2ServiceError
from tests.services.rotation_v2.shift_fakes import (
    build_shift_uow_factory,
    make_block,
    make_candidate_loader,
    make_checkin,
    make_fill,
    make_rotation,
    make_session,
    make_slot,
    make_team,
    utc_at,
)


def _eligible_patch(user_id: int):
    return patch(
        "services.rotation_v2.claims.load_member_eligibility",
        return_value={user_id: MemberEligibilityResult(user_id=user_id, timezone="UTC")},
    )


async def test_claim_needs_cover_partial_handoff_and_reverts_holder_tail():
    rot = make_rotation()
    team = make_team(rot.id)
    slot = make_slot(rot.id, team.id)
    members = (
        RotationMemberRecord(rotation_id=rot.id, user_id=10, joined_at=utc_at(0, 0), sort_order=1),
        RotationMemberRecord(rotation_id=rot.id, user_id=11, joined_at=utc_at(0, 0), sort_order=2),
        RotationMemberRecord(rotation_id=rot.id, user_id=12, joined_at=utc_at(0, 0), sort_order=3),
    )
    blocks = [
        make_block(rot.id, slot.id, 10, utc_at(6, 0), state=RotationBlockState.NEEDS_COVER),
        make_block(rot.id, slot.id, 10, utc_at(6, 30), state=RotationBlockState.NEEDS_COVER),
        make_block(rot.id, slot.id, 10, utc_at(7, 0), state=RotationBlockState.CONFIRMED),
    ]
    fill = make_fill(
        rot.id,
        slot.id,
        gap_start_utc=utc_at(6, 0),
        gap_end_utc=utc_at(7, 0),
        holder_user_id=10,
        requested_by_user_id=10,
        prompt_message_id=111,
    )
    sess = make_session(rot.id, slot.id, 10, started_at=utc_at(6, 0))
    opt_out = RotationOptOutRecord(
        rotation_id=rot.id,
        user_id=11,
        block_start_utc=utc_at(6, 0),
        reason=RotationOptOutReason.COVER_REQUESTED,
        created_at=utc_at(5, 0),
    )
    factory, state = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=members,
        blocks=blocks,
        fills=[fill],
        sessions=[sess],
        opt_outs=[opt_out],
    )

    with _eligible_patch(11):
        res = await claim_slot_gap(
            server_id=100,
            actor=RotationActor(user_id=11),
            rotation=RotationRef.by_id(rot.id),
            fill_request_id=fill.id,
            block_count=1,
            now_utc=utc_at(6, 10),
            uow_factory=factory,
            candidate_loader=make_candidate_loader(user_ids=(10, 11, 12)),
        )

    assert res.was_needs_cover is True
    assert res.outgoing_holder_user_id == 10
    assert res.claim_start_utc == utc_at(6, 0)
    assert res.claim_end_utc == utc_at(6, 30)
    assert res.closed_fill_ids == (fill.id,)
    assert res.closed_fill_message_ids == (111,)
    # Outgoing session ends at 6:10 with CLAIMED_HANDOFF; claimer session opens at 6:10.
    assert state["sessions"][sess.id].ended_at == utc_at(6, 10)
    assert state["sessions"][sess.id].end_reason is RotationPlaytimeEndReason.CLAIMED_HANDOFF
    assert res.started_claimer_session is not None
    assert res.started_claimer_session.started_at == utc_at(6, 10)
    # Claimer opt-out cleared; outgoing holder opted out of claimed block.
    assert (rot.id, 11, utc_at(6, 0)) not in state["opt_outs"]
    assert (rot.id, 10, utc_at(6, 0)) in state["opt_outs"]
    # Partial remainder 6:30 rescheduled to user 12; holder's returning tail 7:00 reverted to UNCONFIRMED.
    assert state["blocks"][(slot.id, utc_at(6, 0))].user_id == 11
    assert state["blocks"][(slot.id, utc_at(6, 0))].source is RotationBlockSource.CLAIM
    assert state["blocks"][(slot.id, utc_at(6, 30))].user_id == 12
    assert state["blocks"][(slot.id, utc_at(7, 0))].state is RotationBlockState.UNCONFIRMED
    assert len(res.reverted_holder_tail_blocks) == 1


async def test_claim_open_cancels_redundant_continuation_checkin_and_reopens_imminent_remainder():
    rot = make_rotation()
    team = make_team(rot.id)
    slot = make_slot(rot.id, team.id)
    members = (
        RotationMemberRecord(rotation_id=rot.id, user_id=11, joined_at=utc_at(0, 0), sort_order=1),
        RotationMemberRecord(rotation_id=rot.id, user_id=12, joined_at=utc_at(0, 0), sort_order=2),
    )
    # OPEN 6:00-7:00 (imminent at 6:20: auto_start is 7:00), followed by user 11's UNCONFIRMED 7:00-8:00.
    blocks = [make_block(rot.id, slot.id, 11, utc_at(7, 0), state=RotationBlockState.UNCONFIRMED)]
    fill = make_fill(
        rot.id,
        slot.id,
        gap_start_utc=utc_at(6, 0),
        gap_end_utc=utc_at(7, 0),
        holder_user_id=None,
        reason=RotationFillReason.CHECKIN_DECLINED,
        prompt_message_id=222,
    )
    ci = make_checkin(
        rot.id,
        slot.id,
        11,
        shift_start_utc=utc_at(7, 0),
        shift_end_utc=utc_at(8, 0),
        pinged_at=utc_at(6, 45),
        deadline_at=utc_at(6, 55),
        message_id=333,
    )
    factory, state = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=members,
        blocks=blocks,
        fills=[fill],
        checkins=[ci],
    )

    # Partial claim 6:00-6:30 leaves 6:30-7:00 OPEN and reopens a remainder OPEN fill.
    with _eligible_patch(11):
        partial = await claim_slot_gap(
            server_id=100,
            actor=RotationActor(user_id=11),
            rotation=RotationRef.by_id(rot.id),
            slot=SlotRef.by_id(slot.id),
            block_count=1,
            now_utc=utc_at(6, 20),
            uow_factory=factory,
            candidate_loader=make_candidate_loader(user_ids=(11, 12)),
        )
    assert partial.claim_start_utc == utc_at(6, 0)
    assert partial.claim_end_utc == utc_at(6, 30)
    assert len(partial.opened_remainder_fills) == 1
    assert partial.opened_remainder_fills[0].fill_request.reason is RotationFillReason.CHECKIN_DECLINED
    assert partial.cancelled_checkin_ids == ()

    # Claiming 6:30-7:00 seamlessly connects into 7:00 UNCONFIRMED and cancels the redundant check-in.
    with _eligible_patch(11):
        bridged = await claim_slot_gap(
            server_id=100,
            actor=RotationActor(user_id=11),
            rotation=RotationRef.by_id(rot.id),
            slot=SlotRef.by_id(slot.id),
            gap_start_utc=utc_at(6, 30),
            block_count=1,
            now_utc=utc_at(6, 20),
            uow_factory=factory,
            candidate_loader=make_candidate_loader(user_ids=(11, 12)),
        )
    assert bridged.cancelled_checkin_ids == (ci.id,)
    assert bridged.cancelled_checkin_message_ids == (333,)
    assert state["checkins"][ci.id].status is RotationCheckinStatus.CANCELLED
    assert bridged.started_claimer_session is None  # Starts at 6:30 via PLAYTIME_BOUNDARY wake.


async def test_claim_block_37_resets_18h_counter_and_preview_respects_conflicts():
    rot = make_rotation(horizon_end_utc=utc_at(36, 0))
    team = make_team(rot.id)
    slot = make_slot(rot.id, team.id)
    # Player 11 already holds 36 consecutive blocks ending at 18:00 (00:00..17:30).
    blocks = [
        make_block(
            rot.id,
            slot.id,
            11,
            utc_at(0, 0) + timedelta(minutes=30 * i),
            state=RotationBlockState.CONFIRMED,
        )
        for i in range(36)
    ]
    members = (RotationMemberRecord(rotation_id=rot.id, user_id=11, joined_at=utc_at(0, 0), sort_order=1),)
    # Player 11 is booked in another rotation at 19:00 so preview caps claimable blocks to 2 (18:00, 18:30).
    other_block = make_block(rot.id, slot.id, 11, utc_at(19, 0), state=RotationBlockState.CONFIRMED)
    other_block = other_block.__class__(
        slot_id=other_block.slot_id,
        block_start_utc=other_block.block_start_utc,
        rotation_id=make_rotation().id,
        server_id=100,
        user_id=11,
        source=RotationBlockSource.AUTO,
        state=RotationBlockState.CONFIRMED,
        starts_new_stint=False,
        created_at=utc_at(0, 0),
        updated_at=utc_at(0, 0),
    )
    factory, state = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=members,
        blocks=blocks,
        other_blocks=[other_block],
    )

    options = await get_claimable_gap_options_for_user(
        server_id=100,
        rotation=RotationRef.by_id(rot.id),
        user_id=11,
        now_utc=utc_at(17, 50),
        uow_factory=factory,
    )
    assert len(options) == 1
    assert options[0].gap.gap_start_utc == utc_at(18, 0)
    assert options[0].starts_new_stint is True
    assert options[0].max_claimable_blocks == 2

    wakes: list[Any] = []
    dispatcher = RotationEffectDispatcher(
        channel_cache=SimpleNamespace(),  # type: ignore[arg-type]
        wake_handler=lambda eff: wakes.append(eff),
    )
    with _eligible_patch(11):
        res = await claim_slot_gap(
            server_id=100,
            actor=RotationActor(user_id=11),
            rotation=RotationRef.by_id(rot.id),
            slot=SlotRef.by_id(slot.id),
            gap_start_utc=utc_at(18, 0),
            block_count=1,
            now_utc=utc_at(17, 50),
            dispatcher=dispatcher,
            uow_factory=factory,
            candidate_loader=make_candidate_loader(user_ids=(11,)),
        )
    assert res.starts_new_stint is True
    assert state["blocks"][(slot.id, utc_at(18, 0))].starts_new_stint is True
    assert any(w.wake_kind is RotationWakeKind.PLAYTIME_BOUNDARY and w.wake_at_utc == utc_at(18, 0) for w in wakes)


async def test_claim_rejections_not_imminent_own_cover_conflict_and_ineligible():
    rot = make_rotation()
    team = make_team(rot.id)
    slot = make_slot(rot.id, team.id)
    members = (
        RotationMemberRecord(rotation_id=rot.id, user_id=10, joined_at=utc_at(0, 0), sort_order=1),
        RotationMemberRecord(rotation_id=rot.id, user_id=11, joined_at=utc_at(0, 0), sort_order=2),
    )
    blocks = [make_block(rot.id, slot.id, 10, utc_at(6, 0), state=RotationBlockState.NEEDS_COVER)]
    factory, _ = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=members,
        blocks=blocks,
    )

    # Holder cannot claim their own Needs Cover block.
    loader = make_candidate_loader(user_ids=(10, 11))
    with _eligible_patch(10), pytest.raises(RotationV2ServiceError) as exc_own:
        await claim_slot_gap(
            server_id=100,
            actor=RotationActor(user_id=10),
            rotation=RotationRef.by_id(rot.id),
            slot=SlotRef.by_id(slot.id),
            gap_start_utc=utc_at(6, 0),
            block_count=1,
            now_utc=utc_at(6, 5),
            uow_factory=factory,
            candidate_loader=loader,
        )
    assert exc_own.value.code is RotationV2ErrorCode.CLAIM_ALREADY_HOLDER

    # Future gap beyond 15m imminent cutoff rejected.
    with _eligible_patch(11), pytest.raises(RotationV2ServiceError) as exc_future:
        await claim_slot_gap(
            server_id=100,
            actor=RotationActor(user_id=11),
            rotation=RotationRef.by_id(rot.id),
            slot=SlotRef.by_id(slot.id),
            gap_start_utc=utc_at(8, 0),
            block_count=1,
            now_utc=utc_at(6, 5),
            uow_factory=factory,
            candidate_loader=loader,
        )
    assert exc_future.value.code is RotationV2ErrorCode.CLAIM_WINDOW_NOT_IMMINENT

    # Claim exceeding contiguous gap rejected.
    with _eligible_patch(11), pytest.raises(RotationV2ServiceError) as exc_exceeds:
        await claim_slot_gap(
            server_id=100,
            actor=RotationActor(user_id=11),
            rotation=RotationRef.by_id(rot.id),
            slot=SlotRef.by_id(slot.id),
            gap_start_utc=utc_at(6, 0),
            block_count=2,
            now_utc=utc_at(6, 5),
            uow_factory=factory,
            candidate_loader=loader,
        )
    assert exc_exceeds.value.code is RotationV2ErrorCode.CLAIM_EXCEEDS_GAP

    # Ineligible caller rejected before locking.
    with (
        patch(
            "services.rotation_v2.claims.load_member_eligibility",
            return_value={
                11: MemberEligibilityResult(
                    user_id=11,
                    failures=(RotationEligibilityFailure.MISSING_CHARACTER,),
                )
            },
        ),
        pytest.raises(RotationV2ServiceError) as exc_inelig,
    ):
        await claim_slot_gap(
            server_id=100,
            actor=RotationActor(user_id=11),
            rotation=RotationRef.by_id(rot.id),
            slot=SlotRef.by_id(slot.id),
            block_count=1,
            now_utc=utc_at(6, 5),
            uow_factory=factory,
            candidate_loader=loader,
        )
    assert exc_inelig.value.code is RotationV2ErrorCode.MEMBER_INELIGIBLE


async def test_claim_rejects_mid_window_needs_cover_and_reopens_open_head():
    rot = make_rotation()
    team = make_team(rot.id)
    slot = make_slot(rot.id, team.id)
    members = (
        RotationMemberRecord(rotation_id=rot.id, user_id=10, joined_at=utc_at(0, 0), sort_order=1),
        RotationMemberRecord(rotation_id=rot.id, user_id=11, joined_at=utc_at(0, 0), sort_order=2),
    )
    cover_blocks = [
        make_block(rot.id, slot.id, 10, utc_at(6, 0), state=RotationBlockState.NEEDS_COVER),
        make_block(rot.id, slot.id, 10, utc_at(6, 30), state=RotationBlockState.NEEDS_COVER),
    ]
    cover_fill = make_fill(
        rot.id,
        slot.id,
        gap_start_utc=utc_at(6, 0),
        gap_end_utc=utc_at(7, 0),
        holder_user_id=10,
        requested_by_user_id=10,
    )
    factory, _ = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=members,
        blocks=cover_blocks,
        fills=[cover_fill],
    )
    loader = make_candidate_loader(user_ids=(10, 11))

    # At 6:16 (auto_start is 7:00), claiming 6:30 mid-window on 6:00-7:00 NEEDS_COVER is rejected.
    with _eligible_patch(11), pytest.raises(RotationV2ServiceError) as exc_mid:
        await claim_slot_gap(
            server_id=100,
            actor=RotationActor(user_id=11),
            rotation=RotationRef.by_id(rot.id),
            fill_request_id=cover_fill.id,
            gap_start_utc=utc_at(6, 30),
            block_count=1,
            now_utc=utc_at(6, 16),
            uow_factory=factory,
            candidate_loader=loader,
        )
    assert exc_mid.value.code is RotationV2ErrorCode.CLAIM_GAP_UNAVAILABLE

    # Claiming the tail (6:30-7:00) of an imminent OPEN fill [6:00, 7:00) at 6:15
    # (15m remaining in 6:00-6:30, auto_start is 7:00) re-opens the 6:00-6:30 head.
    open_fill = make_fill(
        rot.id,
        slot.id,
        gap_start_utc=utc_at(6, 0),
        gap_end_utc=utc_at(7, 0),
        holder_user_id=None,
        reason=RotationFillReason.CHECKIN_DECLINED,
    )
    open_factory, open_state = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=members,
        blocks=[],
        fills=[open_fill],
    )
    with _eligible_patch(11):
        res = await claim_slot_gap(
            server_id=100,
            actor=RotationActor(user_id=11),
            rotation=RotationRef.by_id(rot.id),
            fill_request_id=open_fill.id,
            gap_start_utc=utc_at(6, 30),
            block_count=1,
            now_utc=utc_at(6, 15),
            uow_factory=open_factory,
            candidate_loader=loader,
        )
    assert res.closed_fill_ids == (open_fill.id,)
    assert len(res.opened_remainder_fills) == 1
    head_fill = res.opened_remainder_fills[0].fill_request
    assert head_fill.gap_start_utc == utc_at(6, 0)
    assert head_fill.gap_end_utc == utc_at(6, 30)
    assert head_fill.reason is RotationFillReason.CHECKIN_DECLINED
    assert open_state["blocks"][(slot.id, utc_at(6, 30))].user_id == 11


async def test_claim_open_current_block_closes_stale_prior_session():
    rot = make_rotation()
    team = make_team(rot.id)
    slot = make_slot(rot.id, team.id)
    members = (RotationMemberRecord(rotation_id=rot.id, user_id=11, joined_at=utc_at(0, 0), sort_order=1),)
    blocks = [
        make_block(rot.id, slot.id, 99, utc_at(5, 0), state=RotationBlockState.CONFIRMED),
        make_block(rot.id, slot.id, 99, utc_at(5, 30), state=RotationBlockState.CONFIRMED),
    ]
    stale_session = make_session(rot.id, slot.id, 99, started_at=utc_at(5, 0))
    factory, state = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=members,
        blocks=blocks,
        sessions=[stale_session],
    )

    with _eligible_patch(11):
        res = await claim_slot_gap(
            server_id=100,
            actor=RotationActor(user_id=11),
            rotation=RotationRef.by_id(rot.id),
            slot=SlotRef.by_id(slot.id),
            block_count=1,
            now_utc=utc_at(6, 10),
            uow_factory=factory,
            candidate_loader=make_candidate_loader(user_ids=(11,)),
        )
    assert state["sessions"][stale_session.id].ended_at == utc_at(6, 0)
    assert state["sessions"][stale_session.id].end_reason is RotationPlaytimeEndReason.SHIFT_ENDED
    assert res.started_claimer_session is not None
    assert res.started_claimer_session.user_id == 11
    assert res.started_claimer_session.started_at == utc_at(6, 10)


async def test_claim_open_closes_prior_claimer_session_at_continuity_end():
    rot = make_rotation()
    team = make_team(rot.id)
    slot = make_slot(rot.id, team.id)
    members = (RotationMemberRecord(rotation_id=rot.id, user_id=11, joined_at=utc_at(0, 0), sort_order=1),)

    # Case 1: Claimer held 6:00-6:30, 6:30-7:00 was OPEN, claims 7:00-7:30 at 7:10.
    # Prior session closes at 6:30 (NOT 7:00 or kept open), and claim session opens at 7:10.
    blocks_gap = [make_block(rot.id, slot.id, 11, utc_at(6, 0), state=RotationBlockState.CONFIRMED)]
    sess_gap = make_session(rot.id, slot.id, 11, started_at=utc_at(6, 0))
    factory_gap, state_gap = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=members,
        blocks=blocks_gap,
        sessions=[sess_gap],
    )
    with _eligible_patch(11):
        res_gap = await claim_slot_gap(
            server_id=100,
            actor=RotationActor(user_id=11),
            rotation=RotationRef.by_id(rot.id),
            slot=SlotRef.by_id(slot.id),
            block_count=1,
            now_utc=utc_at(7, 10),
            uow_factory=factory_gap,
            candidate_loader=make_candidate_loader(user_ids=(11,)),
        )
    assert state_gap["sessions"][sess_gap.id].ended_at == utc_at(6, 30)
    assert state_gap["sessions"][sess_gap.id].end_reason is RotationPlaytimeEndReason.SHIFT_ENDED
    assert res_gap.started_claimer_session is not None
    assert res_gap.started_claimer_session.started_at == utc_at(7, 10)

    # Case 2: Claimer held 6:00-6:30 right up to current_block 6:30 (OPEN), claims at 6:45.
    # Prior session closes at 6:30 (no unheld 6:30-6:45 credit), and claim session opens at 6:45.
    blocks_contig = [make_block(rot.id, slot.id, 11, utc_at(6, 0), state=RotationBlockState.CONFIRMED)]
    sess_contig = make_session(rot.id, slot.id, 11, started_at=utc_at(6, 0))
    factory_contig, state_contig = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=members,
        blocks=blocks_contig,
        sessions=[sess_contig],
    )
    with _eligible_patch(11):
        res_contig = await claim_slot_gap(
            server_id=100,
            actor=RotationActor(user_id=11),
            rotation=RotationRef.by_id(rot.id),
            slot=SlotRef.by_id(slot.id),
            block_count=1,
            now_utc=utc_at(6, 45),
            uow_factory=factory_contig,
            candidate_loader=make_candidate_loader(user_ids=(11,)),
        )
    assert state_contig["sessions"][sess_contig.id].ended_at == utc_at(6, 30)
    assert res_contig.started_claimer_session is not None
    assert res_contig.started_claimer_session.started_at == utc_at(6, 45)


async def test_claim_needs_cover_spans_new_stint_and_closes_stale_other_session():
    rot = make_rotation()
    team = make_team(rot.id)
    slot = make_slot(rot.id, team.id)
    members = (
        RotationMemberRecord(rotation_id=rot.id, user_id=10, joined_at=utc_at(0, 0), sort_order=1),
        RotationMemberRecord(rotation_id=rot.id, user_id=11, joined_at=utc_at(0, 0), sort_order=2),
    )
    # Needs Cover spans across a starts_new_stint=True boundary at 6:30.
    blocks = [
        make_block(rot.id, slot.id, 10, utc_at(6, 0), state=RotationBlockState.NEEDS_COVER),
        make_block(
            rot.id,
            slot.id,
            10,
            utc_at(6, 30),
            state=RotationBlockState.NEEDS_COVER,
            starts_new_stint=True,
        ),
    ]
    fill = make_fill(
        rot.id,
        slot.id,
        gap_start_utc=utc_at(6, 0),
        gap_end_utc=utc_at(7, 0),
        holder_user_id=10,
        requested_by_user_id=10,
    )
    # Stale un-reconciled session belonging to prior user 99 on the same slot.
    stale_other = make_session(rot.id, slot.id, 99, started_at=utc_at(5, 0))
    factory, state = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=members,
        blocks=blocks,
        fills=[fill],
        sessions=[stale_other],
    )
    with _eligible_patch(11):
        res = await claim_slot_gap(
            server_id=100,
            actor=RotationActor(user_id=11),
            rotation=RotationRef.by_id(rot.id),
            fill_request_id=fill.id,
            block_count=2,
            now_utc=utc_at(6, 10),
            uow_factory=factory,
            candidate_loader=make_candidate_loader(user_ids=(10, 11)),
        )
    assert res.block_count == 2
    assert res.claim_end_utc == utc_at(7, 0)
    assert state["blocks"][(slot.id, utc_at(6, 0))].user_id == 11
    assert state["blocks"][(slot.id, utc_at(6, 30))].user_id == 11
    assert state["sessions"][stale_other.id].ended_at == utc_at(5, 0)
    assert state["sessions"][stale_other.id].end_reason is RotationPlaytimeEndReason.SHIFT_ENDED
    assert res.started_claimer_session is not None


async def test_claim_partial_open_carries_pinged_users_and_requester():
    rot = make_rotation()
    team = make_team(rot.id)
    slot = make_slot(rot.id, team.id)
    members = (
        RotationMemberRecord(rotation_id=rot.id, user_id=11, joined_at=utc_at(0, 0), sort_order=1),
        RotationMemberRecord(rotation_id=rot.id, user_id=12, joined_at=utc_at(0, 0), sort_order=2),
        RotationMemberRecord(rotation_id=rot.id, user_id=13, joined_at=utc_at(0, 0), sort_order=3),
    )
    # Active OPEN fill [6:00, 7:00) already pinged user 12 for target block 6:30.
    open_fill = make_fill(
        rot.id,
        slot.id,
        gap_start_utc=utc_at(6, 0),
        gap_end_utc=utc_at(7, 0),
        current_target_block_utc=utc_at(6, 30),
        holder_user_id=None,
        requested_by_user_id=10,
        reason=RotationFillReason.CHECKIN_DECLINED,
        pinged_user_ids=(12,),
    )
    factory, _ = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=members,
        blocks=[],
        fills=[open_fill],
    )
    # At 6:20 (auto_start is 7:00), claiming 6:00-6:30 reopens 6:30-7:00 (target 6:30).
    # User 12 must be carried over and NOT re-pinged immediately; user 13 gets pinged instead.
    with _eligible_patch(11):
        res = await claim_slot_gap(
            server_id=100,
            actor=RotationActor(user_id=11),
            rotation=RotationRef.by_id(rot.id),
            fill_request_id=open_fill.id,
            block_count=1,
            now_utc=utc_at(6, 20),
            uow_factory=factory,
            candidate_loader=make_candidate_loader(user_ids=(11, 12, 13)),
        )
    assert len(res.opened_remainder_fills) == 1
    rem = res.opened_remainder_fills[0]
    assert rem.fill_request.requested_by_user_id == 10
    # User 12 is carried over and skipped; claimer 11 is excluded from the immediate remainder ping.
    assert rem.initial_ping_user_ids == (13,)
    assert rem.fill_request.pinged_user_ids == (12, 13)


async def test_claim_user_conflict_populates_alias_and_defers_playtime_conflict():
    rot = make_rotation(alias="main")
    sibling = make_rotation(alias="alt", channel_id=201)
    team = make_team(rot.id)
    slot = make_slot(rot.id, team.id)
    sib_team = make_team(sibling.id)
    sib_slot = make_slot(sibling.id, sib_team.id)
    members = (RotationMemberRecord(rotation_id=rot.id, user_id=11, joined_at=utc_at(0, 0), sort_order=1),)

    # Cross-rotation block conflict surfaces sibling alias in error context.
    other_block = make_block(sibling.id, sib_slot.id, 11, utc_at(6, 0), state=RotationBlockState.CONFIRMED)
    conflict_factory, _ = build_shift_uow_factory(
        rotation=rot,
        other_rotations=(sibling,),
        teams=(team,),
        slots=(slot,),
        members=members,
        other_blocks=[other_block],
    )
    with _eligible_patch(11), pytest.raises(RotationV2ServiceError) as exc_conflict:
        await claim_slot_gap(
            server_id=100,
            actor=RotationActor(user_id=11),
            rotation=RotationRef.by_id(rot.id),
            slot=SlotRef.by_id(slot.id),
            block_count=1,
            now_utc=utc_at(6, 10),
            uow_factory=conflict_factory,
            candidate_loader=make_candidate_loader(user_ids=(11,)),
        )
    assert exc_conflict.value.code is RotationV2ErrorCode.CLAIM_USER_CONFLICT
    assert exc_conflict.value.context.conflict_rotation_id == sibling.id
    assert exc_conflict.value.context.conflict_alias == "alt"

    # Cross-rotation SERVER_USER playtime session conflict defers session start and emits retry wake.
    sibling_session = make_session(sibling.id, sib_slot.id, 11, started_at=utc_at(5, 30))
    defer_factory, _ = build_shift_uow_factory(
        rotation=rot,
        other_rotations=(sibling,),
        teams=(team,),
        slots=(slot,),
        members=members,
        sessions=[sibling_session],
    )
    wakes: list[Any] = []
    dispatcher = RotationEffectDispatcher(
        channel_cache=SimpleNamespace(),  # type: ignore[arg-type]
        wake_handler=lambda eff: wakes.append(eff),
    )
    with _eligible_patch(11):
        deferred = await claim_slot_gap(
            server_id=100,
            actor=RotationActor(user_id=11),
            rotation=RotationRef.by_id(rot.id),
            slot=SlotRef.by_id(slot.id),
            block_count=1,
            now_utc=utc_at(6, 10),
            dispatcher=dispatcher,
            uow_factory=defer_factory,
            candidate_loader=make_candidate_loader(user_ids=(11,)),
        )
    assert deferred.deferred_playtime_conflict is True
    assert deferred.started_claimer_session is None
    assert any(w.wake_kind is RotationWakeKind.PLAYTIME_BOUNDARY and w.wake_at_utc == utc_at(6, 10) for w in wakes)


async def test_claim_rejects_foreign_and_expired_fill_request_before_eligibility():
    rot = make_rotation()
    sibling = make_rotation(alias="alt", channel_id=201)
    team = make_team(rot.id)
    slot = make_slot(rot.id, team.id)
    members = (RotationMemberRecord(rotation_id=rot.id, user_id=11, joined_at=utc_at(0, 0), sort_order=1),)
    foreign_fill = make_fill(
        sibling.id,
        slot.id,
        gap_start_utc=utc_at(6, 0),
        gap_end_utc=utc_at(7, 0),
    )
    expired_fill = make_fill(
        rot.id,
        slot.id,
        gap_start_utc=utc_at(5, 0),
        gap_end_utc=utc_at(6, 0),
    )
    factory, _ = build_shift_uow_factory(
        rotation=rot,
        other_rotations=(sibling,),
        teams=(team,),
        slots=(slot,),
        members=members,
        fills=[foreign_fill, expired_fill],
    )

    with patch("services.rotation_v2.claims.load_member_eligibility") as mock_elig:
        with pytest.raises(RotationV2ServiceError) as exc_foreign:
            await claim_slot_gap(
                server_id=100,
                actor=RotationActor(user_id=11),
                rotation=RotationRef.by_id(rot.id),
                fill_request_id=foreign_fill.id,
                block_count=1,
                now_utc=utc_at(6, 10),
                uow_factory=factory,
            )
        assert exc_foreign.value.code is RotationV2ErrorCode.FILL_REQUEST_NOT_FOUND
        mock_elig.assert_not_called()

        with pytest.raises(RotationV2ServiceError) as exc_expired:
            await claim_slot_gap(
                server_id=100,
                actor=RotationActor(user_id=11),
                rotation=RotationRef.by_id(rot.id),
                fill_request_id=expired_fill.id,
                block_count=1,
                now_utc=utc_at(6, 10),
                uow_factory=factory,
            )
        assert exc_expired.value.code is RotationV2ErrorCode.CLAIM_GAP_UNAVAILABLE
        mock_elig.assert_not_called()


async def test_claim_full_needs_cover_exposing_unconfirmed_tail_emits_checkin_due_and_skips_preload():
    rot = make_rotation()
    team = make_team(rot.id)
    slot = make_slot(rot.id, team.id)
    members = (
        RotationMemberRecord(rotation_id=rot.id, user_id=10, joined_at=utc_at(0, 0), sort_order=1),
        RotationMemberRecord(rotation_id=rot.id, user_id=11, joined_at=utc_at(0, 0), sort_order=2),
    )
    blocks = [
        make_block(rot.id, slot.id, 10, utc_at(6, 30), state=RotationBlockState.NEEDS_COVER),
        make_block(rot.id, slot.id, 10, utc_at(7, 0), state=RotationBlockState.UNCONFIRMED),
    ]
    fill = make_fill(
        rot.id,
        slot.id,
        gap_start_utc=utc_at(6, 30),
        gap_end_utc=utc_at(7, 0),
        holder_user_id=10,
        requested_by_user_id=10,
    )
    factory, _ = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=members,
        blocks=blocks,
        fills=[fill],
    )
    loader = AsyncMock(side_effect=make_candidate_loader(user_ids=(10, 11)))
    wakes: list[Any] = []
    dispatcher = RotationEffectDispatcher(
        channel_cache=SimpleNamespace(),  # type: ignore[arg-type]
        wake_handler=lambda eff: wakes.append(eff),
    )
    with _eligible_patch(11):
        res = await claim_slot_gap(
            server_id=100,
            actor=RotationActor(user_id=11),
            rotation=RotationRef.by_id(rot.id),
            fill_request_id=fill.id,
            block_count=1,
            now_utc=utc_at(6, 48),
            dispatcher=dispatcher,
            uow_factory=factory,
            candidate_loader=loader,
        )
    assert res.claim_end_utc == utc_at(7, 0)
    loader.assert_not_awaited()
    assert any(w.wake_kind is RotationWakeKind.CHECKIN_DUE and w.wake_at_utc == utc_at(6, 45) for w in wakes)


async def test_claim_closes_stale_claimer_session_on_other_slot_and_rejects_mismatched_fill():
    rot = make_rotation()
    team = make_team(rot.id)
    slot_a = make_slot(rot.id, team.id, name="Top", sort_order=1)
    slot_b = make_slot(rot.id, team.id, name="Bottom", sort_order=2)
    members = (
        RotationMemberRecord(rotation_id=rot.id, user_id=10, joined_at=utc_at(0, 0), sort_order=1),
        RotationMemberRecord(rotation_id=rot.id, user_id=11, joined_at=utc_at(0, 0), sort_order=2),
    )
    # Claimer 11 held Slot B for 5:30-6:00 and that session is still un-reconciled at 6:15.
    blocks = [make_block(rot.id, slot_b.id, 11, utc_at(5, 30), state=RotationBlockState.CONFIRMED)]
    stale_other_slot_sess = make_session(rot.id, slot_b.id, 11, started_at=utc_at(5, 30))
    factory, state = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot_a, slot_b),
        members=members,
        blocks=blocks,
        sessions=[stale_other_slot_sess],
    )
    with _eligible_patch(11):
        res = await claim_slot_gap(
            server_id=100,
            actor=RotationActor(user_id=11),
            rotation=RotationRef.by_id(rot.id),
            slot=SlotRef.by_id(slot_a.id),
            block_count=1,
            now_utc=utc_at(6, 15),
            uow_factory=factory,
            candidate_loader=make_candidate_loader(user_ids=(10, 11)),
        )
    assert res.deferred_playtime_conflict is False
    assert state["sessions"][stale_other_slot_sess.id].ended_at == utc_at(6, 0)
    assert state["sessions"][stale_other_slot_sess.id].end_reason is RotationPlaytimeEndReason.SHIFT_ENDED
    assert res.started_claimer_session is not None
    assert res.started_claimer_session.started_at == utc_at(6, 15)

    # Stale OPEN fill passed for a slot whose head block is now NEEDS_COVER must be rejected.
    stale_open_fill = make_fill(
        rot.id,
        slot_a.id,
        gap_start_utc=utc_at(6, 0),
        gap_end_utc=utc_at(6, 30),
        holder_user_id=None,
        reason=RotationFillReason.CHECKIN_DECLINED,
    )
    mismatch_factory, _ = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot_a,),
        members=members,
        blocks=[make_block(rot.id, slot_a.id, 10, utc_at(6, 0), state=RotationBlockState.NEEDS_COVER)],
        fills=[stale_open_fill],
    )
    with _eligible_patch(11), pytest.raises(RotationV2ServiceError) as exc_mismatch:
        await claim_slot_gap(
            server_id=100,
            actor=RotationActor(user_id=11),
            rotation=RotationRef.by_id(rot.id),
            fill_request_id=stale_open_fill.id,
            block_count=1,
            now_utc=utc_at(6, 10),
            uow_factory=mismatch_factory,
        )
    assert exc_mismatch.value.code is RotationV2ErrorCode.CLAIM_GAP_UNAVAILABLE


async def test_claim_invalid_or_mismatched_slot_fails_fast_before_eligibility():
    rot = make_rotation()
    team = make_team(rot.id)
    slot_a = make_slot(rot.id, team.id, name="Top", sort_order=1)
    slot_b = make_slot(rot.id, team.id, name="Bottom", sort_order=2)
    members = (RotationMemberRecord(rotation_id=rot.id, user_id=11, joined_at=utc_at(0, 0), sort_order=1),)
    fill_a = make_fill(
        rot.id,
        slot_a.id,
        gap_start_utc=utc_at(6, 0),
        gap_end_utc=utc_at(6, 30),
        holder_user_id=None,
        reason=RotationFillReason.CHECKIN_DECLINED,
    )
    factory, _ = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot_a, slot_b),
        members=members,
        fills=[fill_a],
    )

    with patch("services.rotation_v2.claims.load_member_eligibility") as mock_elig:
        with pytest.raises(RotationV2ServiceError) as exc_missing:
            await claim_slot_gap(
                server_id=100,
                actor=RotationActor(user_id=11),
                rotation=RotationRef.by_id(rot.id),
                slot="DoesNotExist",
                block_count=1,
                now_utc=utc_at(6, 10),
                uow_factory=factory,
            )
        assert exc_missing.value.code is RotationV2ErrorCode.SLOT_NOT_FOUND
        mock_elig.assert_not_called()

        with pytest.raises(ValueError, match="does not match fill_request_id"):
            await claim_slot_gap(
                server_id=100,
                actor=RotationActor(user_id=11),
                rotation=RotationRef.by_id(rot.id),
                fill_request_id=fill_a.id,
                slot=SlotRef.by_id(slot_b.id),
                block_count=1,
                now_utc=utc_at(6, 10),
                uow_factory=factory,
            )
        mock_elig.assert_not_called()
