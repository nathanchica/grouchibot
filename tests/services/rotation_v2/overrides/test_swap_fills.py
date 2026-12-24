"""Unit tests for `services.rotation_v2.overrides.swap_fills`."""

from data.rotation_v2.constants import (
    RotationBlockState,
    RotationFillReason,
    RotationFillStatus,
    RotationWakeKind,
)
from services.rotation_v2.common import RotationActor, RotationRef
from services.rotation_v2.effects import SchedulerWakeEffect
from services.rotation_v2.overrides.swap_fills import (
    close_fills_for_swap_in_uow,
    migrate_cover_fills_in_uow,
    open_imminent_fills_after_swap_in_uow,
)
from services.rotation_v2.overrides.swap_helpers import (
    apply_swap_block_writes_in_uow,
    load_swap_state_in_uow,
    plan_swap_displacements,
)
from tests.services.rotation_v2.overrides.helpers import make_leader, make_member
from tests.services.rotation_v2.shift_fakes import (
    build_shift_uow_factory,
    make_block,
    make_candidate_loader,
    make_fill,
    make_rotation,
    make_slot,
    make_team,
    utc_at,
)


async def test_close_fills_and_migrate_cover_clears_orphaned_needs_cover():
    rot = make_rotation(horizon_end_utc=utc_at(16, 0))
    team = make_team(rot.id, "ch19")
    slot_a = make_slot(rot.id, team.id, "Top")
    slot_b = make_slot(rot.id, team.id, "Bottom")
    # Use 8:20 so auto_start is 9:00: 8:30 is imminent (< 9:00) and 9:00 is future (>= 9:00).
    now = utc_at(8, 20)
    # 8:00 moved to slot_b; 8:30 (imminent) and 9:00 (future) stay stranded on slot_a because starts_new_stint=True.
    blocks = [
        make_block(rot.id, slot_a.id, 10, utc_at(8, 0), state=RotationBlockState.NEEDS_COVER),
        make_block(
            rot.id,
            slot_a.id,
            10,
            utc_at(8, 30),
            state=RotationBlockState.NEEDS_COVER,
            starts_new_stint=True,
        ),
        make_block(rot.id, slot_a.id, 10, utc_at(9, 0), state=RotationBlockState.NEEDS_COVER),
    ]
    cover_fill = make_fill(
        rot.id,
        slot_a.id,
        gap_start_utc=utc_at(8, 0),
        gap_end_utc=utc_at(9, 30),
        holder_user_id=10,
        requested_by_user_id=10,
        prompt_message_id=701,
    )
    open_fill_b = make_fill(
        rot.id,
        slot_b.id,
        gap_start_utc=utc_at(8, 0),
        gap_end_utc=utc_at(9, 0),
        holder_user_id=None,
        reason=RotationFillReason.SLOT_UNASSIGNED,
        prompt_message_id=702,
    )
    open_fill_a = make_fill(
        rot.id,
        slot_a.id,
        gap_start_utc=utc_at(8, 0),
        gap_end_utc=utc_at(9, 0),
        holder_user_id=None,
        reason=RotationFillReason.SLOT_UNASSIGNED,
        prompt_message_id=703,
    )
    uow_factory, state_store = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot_a, slot_b),
        members=(make_member(rot.id, 10), make_member(rot.id, 20)),
        leaders=(make_leader(rot.id, 1),),
        blocks=blocks,
        fills=[cover_fill, open_fill_b, open_fill_a],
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
        closed_fills = await close_fills_for_swap_in_uow(uow=uow, state=state)
        await apply_swap_block_writes_in_uow(uow=uow, server_id=100, state=state, displacement_plan=plan)
        migrated, orphan_reverted, effects = await migrate_cover_fills_in_uow(
            uow=uow,
            server_id=100,
            state=state,
            captured_cover_fills=closed_fills.captured_cover_fills,
            membership=None,
            candidate_loader=make_candidate_loader(user_ids=(10, 20)),
            scoped_preload=None,
            use_cache=True,
        )

    assert state_store["fills"][cover_fill.id].status is RotationFillStatus.CANCELLED
    # Open fill on slot_b became FILLED (holder 10 arrived); open fill on slot_a became CANCELLED (nobody arrived).
    assert state_store["fills"][open_fill_b.id].status is RotationFillStatus.FILLED
    assert state_store["fills"][open_fill_a.id].status is RotationFillStatus.CANCELLED
    assert (slot_a.id, 10) in closed_fills.captured_cover_fills
    assert slot_b.id in closed_fills.matched_open_fills_by_slot

    # Stranded 8:30 (imminent) cleared to CONFIRMED; stranded 9:00 (future) cleared to UNCONFIRMED.
    assert state_store["blocks"][(slot_a.id, utc_at(8, 30))].state is RotationBlockState.CONFIRMED
    assert state_store["blocks"][(slot_a.id, utc_at(9, 0))].state is RotationBlockState.UNCONFIRMED
    assert orphan_reverted == ()
    assert len(migrated) == 1
    assert migrated[0].fill_request.slot_id == slot_b.id
    assert migrated[0].fill_request.gap_end_utc == utc_at(8, 30)
    wake_kinds = {e.wake_kind for e in effects if isinstance(e, SchedulerWakeEffect)}
    assert RotationWakeKind.PLAYTIME_BOUNDARY in wake_kinds
    assert RotationWakeKind.CHECKIN_DUE in wake_kinds


async def test_open_imminent_fills_inherits_prior_open_metadata_and_excludes_vacated_holder():
    rot = make_rotation(horizon_end_utc=utc_at(16, 0))
    team = make_team(rot.id, "ch19")
    slot_a = make_slot(rot.id, team.id, "Top")
    slot_b = make_slot(rot.id, team.id, "Bottom")
    now = utc_at(8, 10)
    blocks = [make_block(rot.id, slot_a.id, 10, utc_at(8, 0), state=RotationBlockState.CONFIRMED)]
    # Earlier open fill on slot_a should drive reason, requester, and carried pinged users.
    prior_later = make_fill(
        rot.id,
        slot_a.id,
        gap_start_utc=utc_at(8, 30),
        gap_end_utc=utc_at(9, 0),
        holder_user_id=None,
        requested_by_user_id=99,
        reason=RotationFillReason.SLOT_UNASSIGNED,
        pinged_user_ids=(30,),
    )
    prior_earlier = make_fill(
        rot.id,
        slot_a.id,
        gap_start_utc=utc_at(8, 0),
        gap_end_utc=utc_at(8, 30),
        current_target_block_utc=utc_at(8, 0),
        holder_user_id=None,
        requested_by_user_id=77,
        reason=RotationFillReason.SHIFT_DROPPED,
        pinged_user_ids=(20,),
    )
    uow_factory, _ = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot_a, slot_b),
        members=(make_member(rot.id, 10), make_member(rot.id, 20), make_member(rot.id, 30)),
        leaders=(make_leader(rot.id, 1),),
        blocks=blocks,
        fills=[prior_later, prior_earlier],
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
        closed_fills = await close_fills_for_swap_in_uow(uow=uow, state=state)
        await apply_swap_block_writes_in_uow(uow=uow, server_id=100, state=state, displacement_plan=plan)
        opened_res = await open_imminent_fills_after_swap_in_uow(
            uow=uow,
            server_id=100,
            updated_rotation=state.rotation,
            actor_user_id=1,
            state=state,
            matched_open_fills_by_slot=closed_fills.matched_open_fills_by_slot,
            membership=None,
            candidate_loader=make_candidate_loader(user_ids=(10, 20, 30)),
            scoped_preload=None,
            use_cache=True,
        )

    assert len(opened_res.opened_fills) == 1
    fill_req = opened_res.opened_fills[0].fill_request
    assert fill_req.slot_id == slot_a.id
    assert fill_req.reason is RotationFillReason.SHIFT_DROPPED
    assert fill_req.requested_by_user_id == 77
    # User 10 is excluded as the vacated holder, and user 20 was already pinged on the matching target block.
    assert 10 not in opened_res.opened_fills[0].initial_ping_user_ids
    assert 10 not in fill_req.pinged_user_ids
    assert 20 in fill_req.pinged_user_ids


async def test_close_fills_clears_expired_and_foreign_holder_fills_for_cover_migration():
    rot = make_rotation(horizon_end_utc=utc_at(16, 0))
    team = make_team(rot.id, "ch19")
    slot_a = make_slot(rot.id, team.id, "Top")
    slot_b = make_slot(rot.id, team.id, "Bottom")
    now = utc_at(8, 5)
    blocks = [make_block(rot.id, slot_a.id, 10, utc_at(8, 0), state=RotationBlockState.NEEDS_COVER)]
    cover_fill_a = make_fill(
        rot.id,
        slot_a.id,
        gap_start_utc=utc_at(8, 0),
        gap_end_utc=utc_at(8, 30),
        holder_user_id=10,
        requested_by_user_id=10,
        prompt_message_id=801,
    )
    expired_foreign_holder_b = make_fill(
        rot.id,
        slot_b.id,
        gap_start_utc=utc_at(7, 0),
        gap_end_utc=utc_at(8, 0),
        holder_user_id=99,
        requested_by_user_id=99,
        prompt_message_id=802,
    )
    expired_open_a = make_fill(
        rot.id,
        slot_a.id,
        gap_start_utc=utc_at(7, 0),
        gap_end_utc=utc_at(8, 0),
        holder_user_id=None,
        reason=RotationFillReason.SLOT_UNASSIGNED,
        prompt_message_id=803,
    )
    uow_factory, state_store = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot_a, slot_b),
        members=(make_member(rot.id, 10), make_member(rot.id, 20)),
        leaders=(make_leader(rot.id, 1),),
        blocks=blocks,
        fills=[cover_fill_a, expired_foreign_holder_b, expired_open_a],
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
        closed_fills = await close_fills_for_swap_in_uow(uow=uow, state=state)
        await apply_swap_block_writes_in_uow(uow=uow, server_id=100, state=state, displacement_plan=plan)
        migrated, _, _ = await migrate_cover_fills_in_uow(
            uow=uow,
            server_id=100,
            state=state,
            captured_cover_fills=closed_fills.captured_cover_fills,
            membership=None,
            candidate_loader=make_candidate_loader(user_ids=(10, 20)),
            scoped_preload=None,
            use_cache=True,
        )

    assert state_store["fills"][cover_fill_a.id].status is RotationFillStatus.CANCELLED
    assert state_store["fills"][expired_foreign_holder_b.id].status is RotationFillStatus.EXPIRED
    assert state_store["fills"][expired_open_a.id].status is RotationFillStatus.EXPIRED
    assert (slot_b.id, 99) not in closed_fills.captured_cover_fills
    assert slot_a.id not in closed_fills.matched_open_fills_by_slot
    assert len(migrated) == 1
    assert migrated[0].fill_request.slot_id == slot_b.id
    assert migrated[0].fill_request.holder_user_id == 10


async def test_migrate_cover_reverts_confirmed_returning_tail_behind_stranded_future_needs_cover():
    rot = make_rotation(horizon_end_utc=utc_at(16, 0))
    team = make_team(rot.id, "ch19")
    slot_a = make_slot(rot.id, team.id, "Top")
    slot_b = make_slot(rot.id, team.id, "Bottom")
    # At 8:10, auto_start is 8:30: 8:00 moves to slot_b; 8:30 is stranded future NEEDS_COVER;
    # 9:00-10:00 is a contiguous CONFIRMED returning tail that must revert to UNCONFIRMED with it.
    now = utc_at(8, 10)
    blocks = [
        make_block(rot.id, slot_a.id, 10, utc_at(8, 0), state=RotationBlockState.NEEDS_COVER),
        make_block(
            rot.id,
            slot_a.id,
            10,
            utc_at(8, 30),
            state=RotationBlockState.NEEDS_COVER,
            starts_new_stint=True,
        ),
        make_block(rot.id, slot_a.id, 10, utc_at(9, 0), state=RotationBlockState.CONFIRMED),
        make_block(rot.id, slot_a.id, 10, utc_at(9, 30), state=RotationBlockState.CONFIRMED),
    ]
    cover_fill = make_fill(
        rot.id,
        slot_a.id,
        gap_start_utc=utc_at(8, 0),
        gap_end_utc=utc_at(9, 0),
        holder_user_id=10,
        requested_by_user_id=10,
        prompt_message_id=901,
    )
    uow_factory, state_store = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot_a, slot_b),
        members=(make_member(rot.id, 10), make_member(rot.id, 20)),
        leaders=(make_leader(rot.id, 1),),
        blocks=blocks,
        fills=[cover_fill],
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
        closed_fills = await close_fills_for_swap_in_uow(uow=uow, state=state)
        await apply_swap_block_writes_in_uow(uow=uow, server_id=100, state=state, displacement_plan=plan)
        _, orphan_reverted, _ = await migrate_cover_fills_in_uow(
            uow=uow,
            server_id=100,
            state=state,
            captured_cover_fills=closed_fills.captured_cover_fills,
            membership=None,
            candidate_loader=make_candidate_loader(user_ids=(10, 20)),
            scoped_preload=None,
            use_cache=True,
        )

    assert [b.block_start_utc for b in orphan_reverted] == [utc_at(9, 0), utc_at(9, 30)]
    assert state_store["blocks"][(slot_a.id, utc_at(8, 30))].state is RotationBlockState.UNCONFIRMED
    assert state_store["blocks"][(slot_a.id, utc_at(9, 0))].state is RotationBlockState.UNCONFIRMED
    assert state_store["blocks"][(slot_a.id, utc_at(9, 30))].state is RotationBlockState.UNCONFIRMED


async def test_migrate_cover_reverts_confirmed_tail_when_imminent_and_future_orphans_coexist():
    rot = make_rotation(horizon_end_utc=utc_at(16, 0))
    team = make_team(rot.id, "ch19")
    slot_a = make_slot(rot.id, team.id, "Top")
    slot_b = make_slot(rot.id, team.id, "Bottom")
    # At 8:20, auto_start is 9:00: 8:00 moves to slot_b; 8:30 (imminent) and 9:00 (future)
    # are both stranded NEEDS_COVER blocks; 9:30 and 10:00 are a contiguous CONFIRMED tail.
    now = utc_at(8, 20)
    blocks = [
        make_block(rot.id, slot_a.id, 10, utc_at(8, 0), state=RotationBlockState.NEEDS_COVER),
        make_block(
            rot.id,
            slot_a.id,
            10,
            utc_at(8, 30),
            state=RotationBlockState.NEEDS_COVER,
            starts_new_stint=True,
        ),
        make_block(rot.id, slot_a.id, 10, utc_at(9, 0), state=RotationBlockState.NEEDS_COVER),
        make_block(rot.id, slot_a.id, 10, utc_at(9, 30), state=RotationBlockState.CONFIRMED),
        make_block(rot.id, slot_a.id, 10, utc_at(10, 0), state=RotationBlockState.CONFIRMED),
    ]
    cover_fill = make_fill(
        rot.id,
        slot_a.id,
        gap_start_utc=utc_at(8, 0),
        gap_end_utc=utc_at(9, 30),
        holder_user_id=10,
        requested_by_user_id=10,
        prompt_message_id=902,
    )
    uow_factory, state_store = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot_a, slot_b),
        members=(make_member(rot.id, 10), make_member(rot.id, 20)),
        leaders=(make_leader(rot.id, 1),),
        blocks=blocks,
        fills=[cover_fill],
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
        closed_fills = await close_fills_for_swap_in_uow(uow=uow, state=state)
        await apply_swap_block_writes_in_uow(uow=uow, server_id=100, state=state, displacement_plan=plan)
        _, orphan_reverted, _ = await migrate_cover_fills_in_uow(
            uow=uow,
            server_id=100,
            state=state,
            captured_cover_fills=closed_fills.captured_cover_fills,
            membership=None,
            candidate_loader=make_candidate_loader(user_ids=(10, 20)),
            scoped_preload=None,
            use_cache=True,
        )

    assert [b.block_start_utc for b in orphan_reverted] == [utc_at(9, 30), utc_at(10, 0)]
    assert state_store["blocks"][(slot_a.id, utc_at(8, 30))].state is RotationBlockState.CONFIRMED
    assert state_store["blocks"][(slot_a.id, utc_at(9, 0))].state is RotationBlockState.UNCONFIRMED
    assert state_store["blocks"][(slot_a.id, utc_at(9, 30))].state is RotationBlockState.UNCONFIRMED
    assert state_store["blocks"][(slot_a.id, utc_at(10, 0))].state is RotationBlockState.UNCONFIRMED
    assert state.side_a.blocks_by_start[utc_at(8, 30)].state is RotationBlockState.CONFIRMED
    assert state.side_a.blocks_by_start[utc_at(9, 0)].state is RotationBlockState.UNCONFIRMED
    assert state.side_a.blocks_by_start[utc_at(9, 30)].state is RotationBlockState.UNCONFIRMED
    assert state.side_a.blocks_by_start[utc_at(10, 0)].state is RotationBlockState.UNCONFIRMED


async def test_open_imminent_fills_two_holder_swap_keeps_holders_eligible_for_later_gap():
    rot = make_rotation(horizon_end_utc=utc_at(16, 0))
    team = make_team(rot.id, "ch19")
    slot_a = make_slot(rot.id, team.id, "Top")
    slot_b = make_slot(rot.id, team.id, "Bottom")
    # At 8:20, auto_start is 9:00: both 10 and 20 hold 8:00-8:30; 8:30-9:00 is open on both slots.
    now = utc_at(8, 20)
    blocks = [
        make_block(rot.id, slot_a.id, 10, utc_at(8, 0), state=RotationBlockState.CONFIRMED),
        make_block(rot.id, slot_b.id, 20, utc_at(8, 0), state=RotationBlockState.CONFIRMED),
    ]
    uow_factory, _ = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot_a, slot_b),
        members=(make_member(rot.id, 10), make_member(rot.id, 20)),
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
        closed_fills = await close_fills_for_swap_in_uow(uow=uow, state=state)
        await apply_swap_block_writes_in_uow(uow=uow, server_id=100, state=state, displacement_plan=plan)
        opened_res = await open_imminent_fills_after_swap_in_uow(
            uow=uow,
            server_id=100,
            updated_rotation=state.rotation,
            actor_user_id=1,
            state=state,
            matched_open_fills_by_slot=closed_fills.matched_open_fills_by_slot,
            membership=None,
            candidate_loader=make_candidate_loader(user_ids=(10, 20)),
            scoped_preload=None,
            use_cache=True,
        )

    opened_by_slot = {item.fill_request.slot_id: item for item in opened_res.opened_fills}
    assert set(opened_by_slot) == {slot_a.id, slot_b.id}
    assert 10 in opened_by_slot[slot_a.id].initial_ping_user_ids
    assert 20 in opened_by_slot[slot_b.id].initial_ping_user_ids
