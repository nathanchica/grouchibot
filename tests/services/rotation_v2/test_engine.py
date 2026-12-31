"""Unit tests for `services.rotation_v2.engine`."""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest

from data.rotation_v2.constants import RotationBlockSource, RotationBlockState
from data.rotation_v2.types import RotationBlockRecord, RotationSlotRecord, RotationTeamRecord
from services.rotation_v2.engine import (
    EngineCandidateSpec,
    EngineSlotSpec,
    ExternalBusyBlock,
    FillRankingRequest,
    SchedulingRequest,
    compute_rotation_schedule,
    engine_slots_from_snapshot,
    external_busy_blocks_from_records,
    rank_fill_candidates,
    select_next_fill_ping_batch,
)
from services.rotation_v2.grid import iter_30m_blocks

BASE_DAY = datetime(2026, 12, 22, 0, 0, 0, tzinfo=UTC)


def _utc(hour: int, minute: int = 0, day_offset: int = 0) -> datetime:
    return BASE_DAY + timedelta(days=day_offset, hours=hour, minutes=minute)


def _blocks_range(start_utc: datetime, end_utc: datetime) -> frozenset[datetime]:
    return frozenset(iter_30m_blocks(start_utc=start_utc, end_utc=end_utc))


def _block(
    *,
    rotation_id: UUID,
    slot_id: UUID,
    start_utc: datetime,
    user_id: int,
    source: RotationBlockSource = RotationBlockSource.AUTO,
    state: RotationBlockState = RotationBlockState.UNCONFIRMED,
    starts_new_stint: bool = False,
) -> RotationBlockRecord:
    return RotationBlockRecord(
        slot_id=slot_id,
        block_start_utc=start_utc,
        rotation_id=rotation_id,
        server_id=100,
        user_id=user_id,
        source=source,
        state=state,
        starts_new_stint=starts_new_stint,
        created_at=_utc(0, 0),
        updated_at=_utc(0, 0),
    )


def _slot(
    *,
    team_id: UUID | None = None,
    team_sort_order: int = 1,
    slot_sort_order: int = 1,
    priority_user_ids: frozenset[int] = frozenset(),
    slot_id: UUID | None = None,
) -> EngineSlotSpec:
    return EngineSlotSpec(
        slot_id=slot_id or uuid4(),
        team_id=team_id or uuid4(),
        team_sort_order=team_sort_order,
        slot_sort_order=slot_sort_order,
        priority_user_ids=priority_user_ids,
    )


def _candidate(
    *,
    user_id: int,
    available_blocks: frozenset[datetime],
    opt_out_blocks: frozenset[datetime] = frozenset(),
    character_level: int | None = 100,
    joined_at: datetime | None = None,
    sort_order: int | None = None,
) -> EngineCandidateSpec:
    return EngineCandidateSpec(
        user_id=user_id,
        joined_at=joined_at or _utc(0, 0),
        sort_order=sort_order if sort_order is not None else user_id,
        character_level=character_level,
        available_blocks=available_blocks,
        opt_out_blocks=opt_out_blocks,
    )


def test_scheduling_request_enforces_imminent_cutoff_and_strict_validation():
    slot = _slot()
    with pytest.raises(ValueError, match="15-minute cutoff"):
        SchedulingRequest(
            now_utc=_utc(6, 16),
            schedule_start_utc=_utc(6, 30),
            horizon_end_utc=_utc(8, 0),
            slots=(slot,),
        )

    with pytest.raises(ValueError, match="horizon_end_utc"):
        SchedulingRequest(
            now_utc=_utc(6, 16),
            schedule_start_utc=_utc(7, 0),
            horizon_end_utc=_utc(6, 30),
            slots=(slot,),
        )

    with pytest.raises(ValueError, match="rolling_7d_playtime_seconds value must be a non-negative integer"):
        SchedulingRequest(
            now_utc=_utc(6, 16),
            schedule_start_utc=_utc(7, 0),
            horizon_end_utc=_utc(8, 0),
            slots=(slot,),
            rolling_7d_playtime_seconds={1: True},
        )


def test_no_bumping_and_single_block_gaps_filled():
    rot_id = uuid4()
    slot = _slot(priority_user_ids=frozenset({2}))
    existing = (
        _block(rotation_id=rot_id, slot_id=slot.slot_id, start_utc=_utc(7, 0), user_id=1),
        _block(
            rotation_id=rot_id,
            slot_id=slot.slot_id,
            start_utc=_utc(8, 0),
            user_id=1,
            state=RotationBlockState.CONFIRMED,
        ),
    )
    cand_1 = _candidate(user_id=1, available_blocks=_blocks_range(_utc(7, 0), _utc(8, 30)))
    cand_2 = _candidate(user_id=2, available_blocks=frozenset({_utc(7, 0), _utc(7, 30)}))

    plan = compute_rotation_schedule(
        request=SchedulingRequest(
            now_utc=_utc(6, 16),
            schedule_start_utc=_utc(7, 0),
            horizon_end_utc=_utc(8, 30),
            slots=(slot,),
            candidates=(cand_1, cand_2),
            rotation_blocks=existing,
        )
    )
    # Only the open 07:30 single block is written; existing 07:00 and 08:00 blocks are never touched.
    assert [(a.block_start_utc, a.user_id) for a in plan.assignments] == [(_utc(7, 30), 2)]
    assert plan.open_blocks == ()


def test_priority_and_continuity_order_and_no_general_stealing():
    rot_id = uuid4()
    team_id = uuid4()
    # General slot has lower sort_order than priority slot.
    general_slot = _slot(team_id=team_id, team_sort_order=1, slot_sort_order=1)
    priority_slot = _slot(team_id=team_id, team_sort_order=1, slot_sort_order=2, priority_user_ids=frozenset({10, 11}))

    # User 10 continues on priority_slot (1A) ahead of lower-playtime priority user 11.
    # User 20 is a continuing general holder on general_slot.
    # User 11 is priority for priority_slot, so general_slot must NOT steal user 11.
    existing = (
        _block(
            rotation_id=rot_id,
            slot_id=priority_slot.slot_id,
            start_utc=_utc(6, 30),
            user_id=10,
            state=RotationBlockState.CONFIRMED,
        ),
    )
    plan_1a = compute_rotation_schedule(
        request=SchedulingRequest(
            now_utc=_utc(6, 16),
            schedule_start_utc=_utc(7, 0),
            horizon_end_utc=_utc(7, 30),
            slots=(general_slot, priority_slot),
            candidates=(
                _candidate(user_id=10, available_blocks=frozenset({_utc(7, 0)})),
                _candidate(user_id=11, available_blocks=frozenset({_utc(7, 0)})),
            ),
            rotation_blocks=existing,
            rolling_7d_playtime_seconds={10: 3600, 11: 0},
        )
    )
    assigned_by_slot = {a.slot_id: a.user_id for a in plan_1a.assignments}
    assert assigned_by_slot[priority_slot.slot_id] == 10
    assert assigned_by_slot[general_slot.slot_id] == 11

    # Priority member becoming available (1B) takes the slot ahead of continuing general holder (2A).
    existing_general_holder = (
        _block(
            rotation_id=rot_id,
            slot_id=priority_slot.slot_id,
            start_utc=_utc(6, 30),
            user_id=20,
            state=RotationBlockState.CONFIRMED,
        ),
    )
    plan_1b_vs_2a = compute_rotation_schedule(
        request=SchedulingRequest(
            now_utc=_utc(6, 16),
            schedule_start_utc=_utc(7, 0),
            horizon_end_utc=_utc(7, 30),
            slots=(general_slot, priority_slot),
            candidates=(
                _candidate(user_id=11, available_blocks=frozenset({_utc(7, 0)})),
                _candidate(user_id=20, available_blocks=frozenset({_utc(7, 0)})),
            ),
            rotation_blocks=existing_general_holder,
            rolling_7d_playtime_seconds={11: 7200, 20: 0},
        )
    )
    assigned_1b = {a.slot_id: a.user_id for a in plan_1b_vs_2a.assignments}
    assert assigned_1b[priority_slot.slot_id] == 11
    assert assigned_1b[general_slot.slot_id] == 20


def test_needs_cover_and_claim_blocks_do_not_continue():
    rot_id = uuid4()
    slot = _slot(priority_user_ids=frozenset({1}))
    claim_block = (
        _block(
            rotation_id=rot_id,
            slot_id=slot.slot_id,
            start_utc=_utc(6, 30),
            user_id=1,
            source=RotationBlockSource.CLAIM,
            state=RotationBlockState.CONFIRMED,
        ),
    )
    # User 1 is the only candidate, but auto-scheduling must NOT tack onto the end of a CLAIM.
    plan_after_claim = compute_rotation_schedule(
        request=SchedulingRequest(
            now_utc=_utc(6, 16),
            schedule_start_utc=_utc(7, 0),
            horizon_end_utc=_utc(8, 0),
            slots=(slot,),
            candidates=(_candidate(user_id=1, available_blocks=_blocks_range(_utc(7, 0), _utc(8, 0))),),
            rotation_blocks=claim_block,
        )
    )
    assert [(a.block_start_utc, a.user_id) for a in plan_after_claim.assignments] == [(_utc(7, 30), 1)]
    assert plan_after_claim.open_blocks == ((slot.slot_id, _utc(7, 0)),)

    # NEEDS_COVER at 06:30 must not trigger continuity carry-forward for user 1 over lower-playtime user 2.
    cover_block = (
        _block(
            rotation_id=rot_id,
            slot_id=slot.slot_id,
            start_utc=_utc(6, 30),
            user_id=1,
            source=RotationBlockSource.AUTO,
            state=RotationBlockState.NEEDS_COVER,
        ),
    )
    plan_after_cover = compute_rotation_schedule(
        request=SchedulingRequest(
            now_utc=_utc(6, 16),
            schedule_start_utc=_utc(7, 0),
            horizon_end_utc=_utc(7, 30),
            slots=(_slot(slot_id=slot.slot_id),),
            candidates=(
                _candidate(user_id=1, available_blocks=frozenset({_utc(7, 0)})),
                _candidate(user_id=2, available_blocks=frozenset({_utc(7, 0)})),
            ),
            rotation_blocks=cover_block,
            rolling_7d_playtime_seconds={1: 3600, 2: 0},
        )
    )
    assert [(a.block_start_utc, a.user_id) for a in plan_after_cover.assignments] == [(_utc(7, 0), 2)]


def test_18_hour_cap_handoff_open_block_new_stint_reset_and_bridging():
    rot_id = uuid4()
    slot = _slot()
    # 36 consecutive blocks ending at 07:00 (starts at day -1, 13:00).
    start_36 = _utc(7, 0) - timedelta(hours=18)
    existing_36 = tuple(
        _block(rotation_id=rot_id, slot_id=slot.slot_id, start_utc=ts, user_id=1, state=RotationBlockState.CONFIRMED)
        for ts in iter_30m_blocks(start_utc=start_36, end_utc=_utc(7, 0))
    )

    # With only user 1 available, block 37 (07:00) stays OPEN (no Pass 3 solo fallback).
    plan_solo = compute_rotation_schedule(
        request=SchedulingRequest(
            now_utc=_utc(6, 16),
            schedule_start_utc=_utc(7, 0),
            horizon_end_utc=_utc(7, 30),
            slots=(slot,),
            candidates=(_candidate(user_id=1, available_blocks=frozenset({_utc(7, 0)})),),
            rotation_blocks=existing_36,
        )
    )
    assert plan_solo.assignments == ()
    assert plan_solo.open_blocks == ((slot.slot_id, _utc(7, 0)),)

    # With user 2 available, block 37 hands off cleanly to user 2.
    plan_handoff = compute_rotation_schedule(
        request=SchedulingRequest(
            now_utc=_utc(6, 16),
            schedule_start_utc=_utc(7, 0),
            horizon_end_utc=_utc(7, 30),
            slots=(slot,),
            candidates=(
                _candidate(user_id=1, available_blocks=frozenset({_utc(7, 0)})),
                _candidate(user_id=2, available_blocks=frozenset({_utc(7, 0)})),
            ),
            rotation_blocks=existing_36,
        )
    )
    assert [(a.block_start_utc, a.user_id) for a in plan_handoff.assignments] == [(_utc(7, 0), 2)]

    # A 1-block CLAIM marked starts_new_stint=True still enforces the no-tack-on-claim guard.
    reset_claim_blocks = (
        *existing_36[:-1],
        _block(
            rotation_id=rot_id,
            slot_id=slot.slot_id,
            start_utc=_utc(6, 30),
            user_id=1,
            source=RotationBlockSource.CLAIM,
            state=RotationBlockState.CONFIRMED,
            starts_new_stint=True,
        ),
    )
    plan_claim_no_extend = compute_rotation_schedule(
        request=SchedulingRequest(
            now_utc=_utc(6, 16),
            schedule_start_utc=_utc(7, 0),
            horizon_end_utc=_utc(7, 30),
            slots=(slot,),
            candidates=(_candidate(user_id=1, available_blocks=frozenset({_utc(7, 0)})),),
            rotation_blocks=reset_claim_blocks,
        )
    )
    assert plan_claim_no_extend.assignments == ()
    assert plan_claim_no_extend.open_blocks == ((slot.slot_id, _utc(7, 0)),)

    # A 2-block CLAIM (block 37 starts_new_stint=True, block 38 starts_new_stint=False) also blocks tack-on at 39.
    two_block_claim = (
        *reset_claim_blocks,
        _block(
            rotation_id=rot_id,
            slot_id=slot.slot_id,
            start_utc=_utc(7, 0),
            user_id=1,
            source=RotationBlockSource.CLAIM,
            state=RotationBlockState.CONFIRMED,
            starts_new_stint=False,
        ),
    )
    plan_two_claim = compute_rotation_schedule(
        request=SchedulingRequest(
            now_utc=_utc(6, 16),
            schedule_start_utc=_utc(7, 30),
            horizon_end_utc=_utc(8, 0),
            slots=(slot,),
            candidates=(_candidate(user_id=1, available_blocks=frozenset({_utc(7, 30)})),),
            rotation_blocks=two_block_claim,
        )
    )
    assert plan_two_claim.assignments == ()
    assert plan_two_claim.open_blocks == ((slot.slot_id, _utc(7, 30)),)

    # When block 37 is a starts_new_stint=True CLAIM and block 38 is already AUTO, filling block 39 resets cleanly.
    claim_then_auto = (
        *reset_claim_blocks,
        _block(
            rotation_id=rot_id,
            slot_id=slot.slot_id,
            start_utc=_utc(7, 0),
            user_id=1,
            source=RotationBlockSource.AUTO,
            state=RotationBlockState.UNCONFIRMED,
        ),
    )
    plan_after_auto = compute_rotation_schedule(
        request=SchedulingRequest(
            now_utc=_utc(6, 16),
            schedule_start_utc=_utc(7, 30),
            horizon_end_utc=_utc(8, 0),
            slots=(slot,),
            candidates=(_candidate(user_id=1, available_blocks=frozenset({_utc(7, 30)})),),
            rotation_blocks=claim_then_auto,
        )
    )
    assert [(a.block_start_utc, a.user_id) for a in plan_after_auto.assignments] == [(_utc(7, 30), 1)]

    # A non-CLAIM starts_new_stint=True block (e.g. MANUAL) resets the 18h counter and allows continuing.
    reset_manual_blocks = (
        *existing_36[:-1],
        _block(
            rotation_id=rot_id,
            slot_id=slot.slot_id,
            start_utc=_utc(6, 30),
            user_id=1,
            source=RotationBlockSource.MANUAL,
            state=RotationBlockState.CONFIRMED,
            starts_new_stint=True,
        ),
    )
    plan_reset_manual = compute_rotation_schedule(
        request=SchedulingRequest(
            now_utc=_utc(6, 16),
            schedule_start_utc=_utc(7, 0),
            horizon_end_utc=_utc(7, 30),
            slots=(slot,),
            candidates=(_candidate(user_id=1, available_blocks=frozenset({_utc(7, 0)})),),
            rotation_blocks=reset_manual_blocks,
        )
    )
    assert [(a.block_start_utc, a.user_id) for a in plan_reset_manual.assignments] == [(_utc(7, 0), 1)]

    # With another eligible candidate available, a starts_new_stint CLAIM does not get continuity priority.
    plan_reset_fair = compute_rotation_schedule(
        request=SchedulingRequest(
            now_utc=_utc(6, 16),
            schedule_start_utc=_utc(7, 0),
            horizon_end_utc=_utc(7, 30),
            slots=(slot,),
            candidates=(
                _candidate(user_id=1, available_blocks=frozenset({_utc(7, 0)})),
                _candidate(user_id=2, available_blocks=frozenset({_utc(7, 0)})),
            ),
            rotation_blocks=reset_claim_blocks,
            rolling_7d_playtime_seconds={1: 3600, 2: 0},
        )
    )
    assert [(a.block_start_utc, a.user_id) for a in plan_reset_fair.assignments] == [(_utc(7, 0), 2)]

    # Bidirectional bridging: 35 preceding + 1 open + 1 future = 37 > 36 -> blocked unless future starts_new_stint.
    existing_35 = existing_36[1:]
    future_block = _block(rotation_id=rot_id, slot_id=slot.slot_id, start_utc=_utc(7, 30), user_id=1)
    plan_bridge_blocked = compute_rotation_schedule(
        request=SchedulingRequest(
            now_utc=_utc(6, 16),
            schedule_start_utc=_utc(7, 0),
            horizon_end_utc=_utc(8, 0),
            slots=(slot,),
            candidates=(_candidate(user_id=1, available_blocks=frozenset({_utc(7, 0)})),),
            rotation_blocks=(*existing_35, future_block),
        )
    )
    assert plan_bridge_blocked.assignments == ()
    assert plan_bridge_blocked.open_blocks == ((slot.slot_id, _utc(7, 0)),)

    future_reset = _block(
        rotation_id=rot_id, slot_id=slot.slot_id, start_utc=_utc(7, 30), user_id=1, starts_new_stint=True
    )
    plan_bridge_ok = compute_rotation_schedule(
        request=SchedulingRequest(
            now_utc=_utc(6, 16),
            schedule_start_utc=_utc(7, 0),
            horizon_end_utc=_utc(8, 0),
            slots=(slot,),
            candidates=(_candidate(user_id=1, available_blocks=frozenset({_utc(7, 0)})),),
            rotation_blocks=(*existing_35, future_reset),
        )
    )
    assert [(a.block_start_utc, a.user_id) for a in plan_bridge_ok.assignments] == [(_utc(7, 0), 1)]


def test_fairness_tie_breakers_and_current_block_remainder():
    rot_id = uuid4()
    slot = _slot()
    # User 1 has an active confirmed current block (06:00-06:30) at now=06:16 -> 840s remaining.
    # User 2 has an unconfirmed current block on another slot (counts 0s). Both have 0 tracked seconds.
    # User 1 loses on fairness (840 > 0) despite higher level.
    other_slot = _slot()
    existing = (
        _block(
            rotation_id=rot_id,
            slot_id=slot.slot_id,
            start_utc=_utc(6, 0),
            user_id=1,
            state=RotationBlockState.CONFIRMED,
        ),
        _block(
            rotation_id=rot_id,
            slot_id=other_slot.slot_id,
            start_utc=_utc(6, 0),
            user_id=2,
            state=RotationBlockState.UNCONFIRMED,
        ),
    )
    plan_rem = compute_rotation_schedule(
        request=SchedulingRequest(
            now_utc=_utc(6, 16),
            schedule_start_utc=_utc(7, 0),
            horizon_end_utc=_utc(7, 30),
            slots=(slot,),
            candidates=(
                _candidate(user_id=1, available_blocks=frozenset({_utc(7, 0)}), character_level=200),
                _candidate(user_id=2, available_blocks=frozenset({_utc(7, 0)}), character_level=10),
            ),
            rotation_blocks=existing,
        )
    )
    assert [(a.block_start_utc, a.user_id) for a in plan_rem.assignments] == [(_utc(7, 0), 2)]

    # Equal fairness: known level (even 0) beats None; higher level wins; then consecutive avail; then join order.
    ranked = rank_fill_candidates(
        request=FillRankingRequest(
            now_utc=_utc(6, 16),
            target_block_utc=_utc(7, 0),
            slot=slot,
            candidates=(
                _candidate(user_id=1, available_blocks=_blocks_range(_utc(7, 0), _utc(8, 0)), character_level=None),
                _candidate(user_id=2, available_blocks=frozenset({_utc(7, 0)}), character_level=0),
                _candidate(
                    user_id=3,
                    available_blocks=frozenset({_utc(7, 0)}),
                    character_level=150,
                    joined_at=_utc(1, 0),
                    sort_order=2,
                ),
                _candidate(
                    user_id=4,
                    available_blocks=_blocks_range(_utc(7, 0), _utc(8, 0)),
                    character_level=150,
                    joined_at=_utc(1, 0),
                    sort_order=3,
                ),
                _candidate(
                    user_id=5,
                    available_blocks=_blocks_range(_utc(7, 0), _utc(8, 0)),
                    character_level=150,
                    joined_at=_utc(0, 30),
                    sort_order=1,
                ),
            ),
        )
    )
    assert [c.user_id for c in ranked] == [5, 4, 3, 2, 1]


def test_fill_candidate_ranking_exclusions_and_batch_slicing():
    rot_id = uuid4()
    slot = _slot(priority_user_ids=frozenset({20}))
    candidates = tuple(_candidate(user_id=uid, available_blocks=frozenset({_utc(7, 0)})) for uid in range(1, 22))
    ranked = rank_fill_candidates(
        request=FillRankingRequest(
            now_utc=_utc(6, 16),
            target_block_utc=_utc(7, 0),
            slot=slot,
            candidates=candidates,
            other_running_server_blocks=(ExternalBusyBlock(user_id=19, block_start_utc=_utc(7, 0)),),
            holder_user_id=21,
            excluded_user_ids=frozenset({18}),
            rotation_blocks=(_block(rotation_id=rot_id, slot_id=uuid4(), start_utc=_utc(7, 0), user_id=17),),
        )
    )
    assert ranked[0].user_id == 20
    assert ranked[0].is_priority is True
    ranked_ids = {c.user_id for c in ranked}
    assert {17, 18, 19, 21}.isdisjoint(ranked_ids)
    assert len(ranked) == 17

    batch_1 = select_next_fill_ping_batch(ranked=ranked, batch_size=10)
    assert len(batch_1.user_ids) == 10
    assert batch_1.user_ids[0] == 20
    assert batch_1.remaining_unpinged_count == 7
    assert batch_1.has_more is True

    batch_2 = select_next_fill_ping_batch(
        ranked=ranked,
        already_pinged_user_ids=batch_1.user_ids,
        batch_size=10,
    )
    assert len(batch_2.user_ids) == 7
    assert batch_2.remaining_unpinged_count == 0
    assert batch_2.has_more is False

    # Ended target block is rejected directly by FillRankingRequest.
    with pytest.raises(ValueError, match="already ended"):
        FillRankingRequest(
            now_utc=_utc(7, 30),
            target_block_utc=_utc(7, 0),
            slot=slot,
        )


def test_multi_tick_fairness_general_yield_exclusions_and_snapshot_helpers():
    rot_id = uuid4()
    team_a = RotationTeamRecord(
        id=uuid4(), rotation_id=rot_id, name="Team A", sort_order=2, created_at=_utc(0, 0), updated_at=_utc(0, 0)
    )
    team_b = RotationTeamRecord(
        id=uuid4(), rotation_id=rot_id, name="Team B", sort_order=1, created_at=_utc(0, 0), updated_at=_utc(0, 0)
    )
    slot_a = RotationSlotRecord(
        id=uuid4(),
        rotation_id=rot_id,
        team_id=team_a.id,
        name="Top",
        sort_order=1,
        seeded_user_id=None,
        seeded_block_count=None,
        priority_user_ids=(1,),
        created_at=_utc(0, 0),
        updated_at=_utc(0, 0),
    )
    slot_b = RotationSlotRecord(
        id=uuid4(),
        rotation_id=rot_id,
        team_id=team_b.id,
        name="Bottom",
        sort_order=1,
        seeded_user_id=None,
        seeded_block_count=None,
        priority_user_ids=(),
        created_at=_utc(0, 0),
        updated_at=_utc(0, 0),
    )
    engine_slots = engine_slots_from_snapshot(teams=(team_a, team_b), slots=(slot_a, slot_b))
    assert [s.slot_id for s in engine_slots] == [slot_b.id, slot_a.id]
    with pytest.raises(ValueError, match="Duplicate team id"):
        engine_slots_from_snapshot(teams=(team_a, team_a), slots=(slot_a,))
    with pytest.raises(ValueError, match="Duplicate slot id"):
        engine_slots_from_snapshot(teams=(team_a,), slots=(slot_a, slot_a))

    ext_block_rec = _block(rotation_id=uuid4(), slot_id=uuid4(), start_utc=_utc(7, 30), user_id=2)
    ext_busy = external_busy_blocks_from_records(blocks=(ext_block_rec,))
    assert ext_busy == (ExternalBusyBlock(user_id=2, block_start_utc=_utc(7, 30)),)

    # Multi-tick fairness: user 1 starts at 0s, user 2 starts at 900s.
    # slot_a is open only at 07:00 (user 99 holds 07:30); slot_b is open only at 07:30 (user 98 holds 07:00).
    # Tick 07:00 picks user 1 (0 < 900) and charges +1800s -> 1800s.
    # Tick 07:30 has no eligible continuing holder on slot_b, so user 2 (900 < 1800) beats user 1.
    slot_first = _slot(slot_sort_order=1)
    slot_second = _slot(slot_sort_order=2)
    plan_fairness = compute_rotation_schedule(
        request=SchedulingRequest(
            now_utc=_utc(6, 16),
            schedule_start_utc=_utc(7, 0),
            horizon_end_utc=_utc(8, 0),
            slots=(slot_first, slot_second),
            candidates=(
                _candidate(user_id=1, available_blocks=_blocks_range(_utc(7, 0), _utc(8, 0))),
                _candidate(user_id=2, available_blocks=_blocks_range(_utc(7, 0), _utc(8, 0))),
            ),
            rotation_blocks=(
                _block(rotation_id=rot_id, slot_id=slot_first.slot_id, start_utc=_utc(7, 30), user_id=99),
                _block(rotation_id=rot_id, slot_id=slot_second.slot_id, start_utc=_utc(7, 0), user_id=98),
            ),
            rolling_7d_playtime_seconds={1: 0, 2: 900},
        )
    )
    assert [(a.slot_id, a.block_start_utc, a.user_id) for a in plan_fairness.assignments] == [
        (slot_first.slot_id, _utc(7, 0), 1),
        (slot_second.slot_id, _utc(7, 30), 2),
    ]

    solo_slot = slot_first

    # Opt-out and ExternalBusyBlock affect consecutive-availability tie-breaker directly in FillRankingRequest.
    ranked_consec = rank_fill_candidates(
        request=FillRankingRequest(
            now_utc=_utc(6, 16),
            target_block_utc=_utc(7, 0),
            slot=solo_slot,
            candidates=(
                _candidate(
                    user_id=1,
                    available_blocks=_blocks_range(_utc(7, 0), _utc(8, 30)),
                    opt_out_blocks=frozenset({_utc(7, 30)}),
                ),
                _candidate(
                    user_id=2,
                    available_blocks=_blocks_range(_utc(7, 0), _utc(8, 30)),
                ),
                _candidate(
                    user_id=3,
                    available_blocks=_blocks_range(_utc(7, 0), _utc(8, 30)),
                ),
            ),
            other_running_server_blocks=(ExternalBusyBlock(user_id=2, block_start_utc=_utc(7, 30)),),
        )
    )
    assert [(c.user_id, c.consecutive_available_blocks) for c in ranked_consec] == [(3, 3), (1, 1), (2, 1)]

    # General-slot continuity (2A) yields to another slot's priority pool (1B).
    gen_slot = _slot(team_sort_order=1, slot_sort_order=1)
    prio_slot = _slot(team_sort_order=1, slot_sort_order=2, priority_user_ids=frozenset({1}))
    plan_yield = compute_rotation_schedule(
        request=SchedulingRequest(
            now_utc=_utc(6, 16),
            schedule_start_utc=_utc(7, 0),
            horizon_end_utc=_utc(7, 30),
            slots=(gen_slot, prio_slot),
            candidates=(
                _candidate(user_id=1, available_blocks=frozenset({_utc(7, 0)})),
                _candidate(user_id=2, available_blocks=frozenset({_utc(7, 0)})),
            ),
            rotation_blocks=(
                _block(
                    rotation_id=rot_id,
                    slot_id=gen_slot.slot_id,
                    start_utc=_utc(6, 30),
                    user_id=1,
                    state=RotationBlockState.CONFIRMED,
                ),
            ),
        )
    )
    assert {a.slot_id: a.user_id for a in plan_yield.assignments} == {
        prio_slot.slot_id: 1,
        gen_slot.slot_id: 2,
    }

    # Intra-rotation double booking raises ValueError.
    with pytest.raises(ValueError, match="Intra-rotation double booking"):
        compute_rotation_schedule(
            request=SchedulingRequest(
                now_utc=_utc(6, 16),
                schedule_start_utc=_utc(7, 0),
                horizon_end_utc=_utc(7, 30),
                slots=(gen_slot, prio_slot),
                rotation_blocks=(
                    _block(rotation_id=rot_id, slot_id=gen_slot.slot_id, start_utc=_utc(7, 0), user_id=1),
                    _block(rotation_id=rot_id, slot_id=prio_slot.slot_id, start_utc=_utc(7, 0), user_id=1),
                ),
            )
        )


def test_engine_external_busy_empty_windows_and_validation_errors():
    slot_a = _slot(slot_sort_order=1)
    # External busy block in another running rotation blocks user 1 at 07:00 but not 07:30.
    plan_ext = compute_rotation_schedule(
        request=SchedulingRequest(
            now_utc=_utc(6, 16),
            schedule_start_utc=_utc(7, 0),
            horizon_end_utc=_utc(8, 0),
            slots=(slot_a,),
            candidates=(
                _candidate(user_id=1, available_blocks=_blocks_range(_utc(7, 0), _utc(8, 0))),
                _candidate(user_id=2, available_blocks=_blocks_range(_utc(7, 0), _utc(8, 0))),
            ),
            other_running_server_blocks=(ExternalBusyBlock(user_id=1, block_start_utc=_utc(7, 0)),),
            rolling_7d_playtime_seconds={1: 0, 2: 3600},
        )
    )
    assert [(a.block_start_utc, a.user_id) for a in plan_ext.assignments] == [
        (_utc(7, 0), 2),
        (_utc(7, 30), 2),
    ]

    # Empty slots, empty candidates, and zero-length window return cleanly.
    assert (
        compute_rotation_schedule(
            request=SchedulingRequest(
                now_utc=_utc(6, 16),
                schedule_start_utc=_utc(7, 0),
                horizon_end_utc=_utc(8, 0),
                slots=(),
                candidates=(_candidate(user_id=1, available_blocks=frozenset({_utc(7, 0)})),),
            )
        ).open_blocks
        == ()
    )
    assert compute_rotation_schedule(
        request=SchedulingRequest(
            now_utc=_utc(6, 16),
            schedule_start_utc=_utc(7, 0),
            horizon_end_utc=_utc(7, 30),
            slots=(slot_a,),
            candidates=(),
        )
    ).open_blocks == ((slot_a.slot_id, _utc(7, 0)),)
    zero_plan = compute_rotation_schedule(
        request=SchedulingRequest(
            now_utc=_utc(6, 16),
            schedule_start_utc=_utc(7, 0),
            horizon_end_utc=_utc(7, 0),
            slots=(slot_a,),
            candidates=(_candidate(user_id=1, available_blocks=frozenset({_utc(7, 0)})),),
        )
    )
    assert zero_plan.assignments == ()
    assert zero_plan.open_blocks == ()

    # Duplicate slot/candidate IDs and invalid spec values are rejected.
    with pytest.raises(ValueError, match="unique slot_id"):
        SchedulingRequest(
            now_utc=_utc(6, 16),
            schedule_start_utc=_utc(7, 0),
            horizon_end_utc=_utc(8, 0),
            slots=(slot_a, slot_a),
        )
    cand_1 = _candidate(user_id=1, available_blocks=frozenset())
    with pytest.raises(ValueError, match="unique user_id"):
        SchedulingRequest(
            now_utc=_utc(6, 16),
            schedule_start_utc=_utc(7, 0),
            horizon_end_utc=_utc(8, 0),
            slots=(slot_a,),
            candidates=(cand_1, cand_1),
        )
    with pytest.raises(ValueError, match="already_pinged_user_id"):
        select_next_fill_ping_batch(ranked=(), already_pinged_user_ids=(True,))
    with pytest.raises(ValueError, match="team_sort_order must be an integer"):
        EngineSlotSpec(slot_id=uuid4(), team_id=uuid4(), team_sort_order=True, slot_sort_order=1)
    with pytest.raises(ValueError, match="character_level"):
        EngineCandidateSpec(user_id=1, joined_at=_utc(0, 0), sort_order=1, character_level=-1)


def test_global_priority_pool_sorts_by_rank_key_then_slot_rank():
    # Two competing priority slots share priority user 10 (lowest fairness) and have separate backups.
    # Slot 1 has lower slot_rank than Slot 2, so global (rank_key, slot_rank) pairs user 10 with Slot 1
    # first, then user 20 (next best) with Slot 2 even if user 10 is also priority for Slot 2.
    team_id = uuid4()
    slot_1 = _slot(team_id=team_id, team_sort_order=1, slot_sort_order=1, priority_user_ids=frozenset({10, 30}))
    slot_2 = _slot(team_id=team_id, team_sort_order=1, slot_sort_order=2, priority_user_ids=frozenset({10, 20}))
    plan = compute_rotation_schedule(
        request=SchedulingRequest(
            now_utc=_utc(6, 16),
            schedule_start_utc=_utc(7, 0),
            horizon_end_utc=_utc(7, 30),
            slots=(slot_2, slot_1),
            candidates=(
                _candidate(user_id=10, available_blocks=frozenset({_utc(7, 0)})),
                _candidate(user_id=20, available_blocks=frozenset({_utc(7, 0)})),
                _candidate(user_id=30, available_blocks=frozenset({_utc(7, 0)})),
            ),
            rolling_7d_playtime_seconds={10: 0, 20: 1800, 30: 3600},
        )
    )
    assert {a.slot_id: a.user_id for a in plan.assignments} == {
        slot_1.slot_id: 10,
        slot_2.slot_id: 20,
    }

    # Conversely, when user 10 has strictly lower fairness and is ONLY priority on Slot 2 (higher slot_rank),
    # Slot 2 still wins user 10 ahead of Slot 1's priority user 30 (higher fairness).
    slot_a = _slot(team_id=team_id, team_sort_order=1, slot_sort_order=1, priority_user_ids=frozenset({30}))
    slot_b = _slot(team_id=team_id, team_sort_order=1, slot_sort_order=2, priority_user_ids=frozenset({10, 30}))
    plan_global = compute_rotation_schedule(
        request=SchedulingRequest(
            now_utc=_utc(6, 16),
            schedule_start_utc=_utc(7, 0),
            horizon_end_utc=_utc(7, 30),
            slots=(slot_a, slot_b),
            candidates=(
                _candidate(user_id=10, available_blocks=frozenset({_utc(7, 0)})),
                _candidate(user_id=30, available_blocks=frozenset({_utc(7, 0)})),
            ),
            rolling_7d_playtime_seconds={10: 0, 30: 1800},
        )
    )
    assert {a.slot_id: a.user_id for a in plan_global.assignments} == {
        slot_b.slot_id: 10,
        slot_a.slot_id: 30,
    }


def test_general_pool_queue_deferral_single_candidate_and_streak_precompute():
    rot_id = uuid4()
    team_id = uuid4()
    slot_1 = _slot(team_id=team_id, team_sort_order=1, slot_sort_order=1)
    slot_2 = _slot(team_id=team_id, team_sort_order=1, slot_sort_order=2)
    slot_3 = _slot(team_id=team_id, team_sort_order=1, slot_sort_order=3)

    # Slot 1 blocks rank #1 (user 1) via a preceding CLAIM block and blocks rank #2 (user 2)
    # via 36 contiguous following blocks [07:30, 25:30). Rank #3 (user 3) is free.
    # Slots 2 and 3 must still receive deferred users in strict rank order: #1 then #2.
    following_blocks = tuple(
        _block(
            rotation_id=rot_id,
            slot_id=slot_1.slot_id,
            start_utc=_utc(7, 30) + timedelta(minutes=30 * idx),
            user_id=2,
            state=RotationBlockState.CONFIRMED,
        )
        for idx in range(36)
    )
    claim_block = _block(
        rotation_id=rot_id,
        slot_id=slot_1.slot_id,
        start_utc=_utc(6, 30),
        user_id=1,
        source=RotationBlockSource.CLAIM,
        state=RotationBlockState.CONFIRMED,
    )
    plan_defer = compute_rotation_schedule(
        request=SchedulingRequest(
            now_utc=_utc(6, 16),
            schedule_start_utc=_utc(7, 0),
            horizon_end_utc=_utc(7, 30),
            slots=(slot_1, slot_2, slot_3),
            candidates=(
                _candidate(user_id=1, available_blocks=frozenset({_utc(7, 0)})),
                _candidate(user_id=2, available_blocks=frozenset({_utc(7, 0)})),
                _candidate(user_id=3, available_blocks=frozenset({_utc(7, 0)})),
            ),
            rotation_blocks=(claim_block, *following_blocks),
            rolling_7d_playtime_seconds={1: 0, 2: 1800, 3: 3600},
        )
    )
    assert {a.slot_id: a.user_id for a in plan_defer.assignments} == {
        slot_1.slot_id: 3,
        slot_2.slot_id: 1,
        slot_3.slot_id: 2,
    }

    # Single candidate blocked on slot 1 (CLAIM predecessor) leaves slot 1 open and fills slot 2.
    plan_single = compute_rotation_schedule(
        request=SchedulingRequest(
            now_utc=_utc(6, 16),
            schedule_start_utc=_utc(7, 0),
            horizon_end_utc=_utc(7, 30),
            slots=(slot_1, slot_2),
            candidates=(_candidate(user_id=1, available_blocks=frozenset({_utc(7, 0)})),),
            rotation_blocks=(claim_block,),
        )
    )
    assert {a.slot_id: a.user_id for a in plan_single.assignments} == {slot_2.slot_id: 1}
    assert plan_single.open_blocks == ((slot_1.slot_id, _utc(7, 0)),)

    # Precomputed consecutive availability respects pre-existing future external busy blocks:
    # user 1 has availability for [07:00, 08:00) but is externally busy at 07:30 (streak=1 at 07:00),
    # so user 2 (streak=2 at 07:00) wins the consecutive-availability tie-break.
    plan_streak = compute_rotation_schedule(
        request=SchedulingRequest(
            now_utc=_utc(6, 16),
            schedule_start_utc=_utc(7, 0),
            horizon_end_utc=_utc(7, 30),
            slots=(slot_1,),
            candidates=(
                _candidate(user_id=1, available_blocks=_blocks_range(_utc(7, 0), _utc(8, 0))),
                _candidate(user_id=2, available_blocks=_blocks_range(_utc(7, 0), _utc(8, 0))),
            ),
            other_running_server_blocks=(ExternalBusyBlock(user_id=1, block_start_utc=_utc(7, 30)),),
            rolling_7d_playtime_seconds={1: 0, 2: 0},
        )
    )
    assert [a.user_id for a in plan_streak.assignments] == [2]


def test_general_pool_scale_no_double_booking():
    team_id = uuid4()
    slots = tuple(_slot(team_id=team_id, team_sort_order=1, slot_sort_order=idx) for idx in range(1, 51))
    horizon_blocks = _blocks_range(_utc(7, 0), _utc(31, 0))
    candidates = tuple(
        _candidate(user_id=idx, sort_order=idx, available_blocks=horizon_blocks) for idx in range(1, 101)
    )
    plan = compute_rotation_schedule(
        request=SchedulingRequest(
            now_utc=_utc(6, 16),
            schedule_start_utc=_utc(7, 0),
            horizon_end_utc=_utc(31, 0),
            slots=slots,
            candidates=candidates,
        )
    )
    assert len(plan.assignments) == 50 * 48
    assert plan.open_blocks == ()
    # Verify no user is double-booked within the same 30-minute tick.
    seen_user_ticks = {(a.user_id, a.block_start_utc) for a in plan.assignments}
    assert len(seen_user_ticks) == len(plan.assignments)


def test_full_24h_solo_run_splits_at_36_blocks_and_resumes_at_block_38():
    slot = _slot()
    horizon_blocks = iter_30m_blocks(start_utc=_utc(7, 0), end_utc=_utc(31, 0))
    assert len(horizon_blocks) == 48
    plan = compute_rotation_schedule(
        request=SchedulingRequest(
            now_utc=_utc(6, 16),
            schedule_start_utc=_utc(7, 0),
            horizon_end_utc=_utc(31, 0),
            slots=(slot,),
            candidates=(_candidate(user_id=1, available_blocks=frozenset(horizon_blocks)),),
        )
    )
    assigned_ticks = [a.block_start_utc for a in plan.assignments]
    assert assigned_ticks == [*horizon_blocks[:36], *horizon_blocks[37:]]
    assert plan.open_blocks == ((slot.slot_id, horizon_blocks[36]),)
