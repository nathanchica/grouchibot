"""Running-state slot swap leader override service for rotation v2."""

from dataclasses import dataclass, replace
from datetime import datetime
from uuid import UUID

from data.rotation_v2.protocols import RotationUnitOfWork, RotationUnitOfWorkFactory
from data.rotation_v2.types import (
    RotationBlockRecord,
    RotationPlaytimeSessionRecord,
    RotationRecord,
    RotationSlotRecord,
    RotationTeamRecord,
)
from data.rotation_v2.uow import run_uow_with_retry
from services.rotation_v2.common import (
    RotationActor,
    RotationRef,
    SlotRef,
    TeamRef,
    build_get_rotation_input,
    run_uow_with_post_commit_effects,
)
from services.rotation_v2.effects import (
    EffectDispatchResult,
    NonChannelPostCommitEffect,
    RotationEffectDispatcher,
    merge_post_commit_effects,
)
from services.rotation_v2.eligibility import (
    SchedulingCandidateLoaderProtocol,
    ServerMembershipSnapshot,
    validate_membership_server,
)
from services.rotation_v2.fills import OpenedFillRequest
from services.rotation_v2.grid import resolve_utc_now
from services.rotation_v2.overrides.common import DisplacedShiftSpan, has_open_imminent_block
from services.rotation_v2.overrides.swap_fills import (
    close_fills_for_swap_in_uow,
    migrate_cover_fills_in_uow,
    open_imminent_fills_after_swap_in_uow,
)
from services.rotation_v2.overrides.swap_helpers import (
    apply_swap_block_writes_in_uow,
    build_swap_boundary_and_sticky_effects,
    cancel_checkins_for_swap_in_uow,
    close_sessions_for_swap_in_uow,
    load_swap_state_in_uow,
    plan_swap_displacements,
    revert_displaced_tails_for_swap_in_uow,
    start_sessions_for_swap_in_uow,
    validate_swap_duration_limits,
)
from services.rotation_v2.scheduling import (
    RotationPreloadInputs,
    ScheduleFillResult,
    fill_open_blocks_in_uow,
    load_preloaded_candidates,
    read_preload_inputs_in_uow,
)
from services.rotation_v2.shift_helpers import scoped_preload_candidates


@dataclass(frozen=True, slots=True)
class SwapSlotsResult:
    """Outcome of swapping active holders across two running rotation slots."""

    rotation: RotationRecord
    team_a: RotationTeamRecord
    slot_a: RotationSlotRecord
    team_b: RotationTeamRecord
    slot_b: RotationSlotRecord
    moved_from_a_user_id: int | None
    moved_from_a_end_utc: datetime | None
    moved_from_b_user_id: int | None
    moved_from_b_end_utc: datetime | None
    written_blocks: tuple[RotationBlockRecord, ...]
    displaced_blocks: tuple[RotationBlockRecord, ...] = ()
    displaced_spans: tuple[DisplacedShiftSpan, ...] = ()
    closed_sessions: tuple[RotationPlaytimeSessionRecord, ...] = ()
    started_sessions: tuple[RotationPlaytimeSessionRecord, ...] = ()
    deferred_playtime_conflict_slot_ids: tuple[UUID, ...] = ()
    cancelled_checkin_ids: tuple[UUID, ...] = ()
    cancelled_checkin_message_ids: tuple[int, ...] = ()
    closed_fill_ids: tuple[UUID, ...] = ()
    closed_fill_message_ids: tuple[int, ...] = ()
    migrated_fills: tuple[OpenedFillRequest, ...] = ()
    opened_fills: tuple[OpenedFillRequest, ...] = ()
    fill_result: ScheduleFillResult | None = None
    reverted_tail_blocks: tuple[RotationBlockRecord, ...] = ()
    effect_result: EffectDispatchResult | None = None


async def swap_slots(
    *,
    server_id: int,
    actor: RotationActor,
    rotation: RotationRef,
    slot_a: SlotRef | str,
    slot_b: SlotRef | str,
    team_a: TeamRef | str | None = None,
    team_b: TeamRef | str | None = None,
    now_utc: datetime | None = None,
    membership: ServerMembershipSnapshot | None = None,
    dispatcher: RotationEffectDispatcher | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
    candidate_loader: SchedulingCandidateLoaderProtocol | None = None,
    use_cache: bool = True,
) -> SwapSlotsResult:
    """Swaps active holders between two running slots (or moves one active holder into an open slot)."""
    build_get_rotation_input(server_id=server_id, ref=rotation)
    validate_membership_server(server_id=server_id, membership=membership)
    read_now = resolve_utc_now(curr_time=now_utc)

    # Phase 1: Authorize, validate distinct slots and active holder presence, and preload when needed.
    async def _precheck(uow: RotationUnitOfWork) -> RotationPreloadInputs | None:
        state = await load_swap_state_in_uow(
            uow=uow,
            server_id=server_id,
            actor=actor,
            rotation=rotation,
            slot_a=slot_a,
            slot_b=slot_b,
            team_a=team_a,
            team_b=team_b,
            now_utc=read_now,
            lock=False,
            include_lookback=False,
        )
        active_fills = await uow.fills.list_active_for_rotation(rotation_id=state.rotation.id)
        needs_preload = (
            state.side_a.end_utc != state.side_b.end_utc
            or any(fill.slot_id in (state.side_a.slot.id, state.side_b.slot.id) for fill in active_fills)
            or has_open_imminent_block(
                slot_map=state.side_a.blocks_by_start,
                current_block=state.current_block_utc,
                imminent_end=state.imminent_end_utc,
            )
            or has_open_imminent_block(
                slot_map=state.side_b.blocks_by_start,
                current_block=state.current_block_utc,
                imminent_end=state.imminent_end_utc,
            )
        )
        if needs_preload:
            return await read_preload_inputs_in_uow(
                uow=uow,
                server_id=server_id,
                rotation=state.rotation,
                read_now=read_now,
                include_current_block=True,
            )
        return None

    preload_inputs = await run_uow_with_retry(
        _precheck,
        uow_factory=uow_factory,
        idempotent=True,
        operation_name="rotation_v2.swap_slots.precheck",
    )
    preloaded = await load_preloaded_candidates(
        server_id=server_id,
        preload_inputs=preload_inputs,
        membership=membership,
        candidate_loader=candidate_loader,
        use_cache=use_cache,
    )

    # Phase 2: Lock rotation and swap blocks/playtime/fills in strict constraint-safe order.
    async def _operation(
        uow: RotationUnitOfWork,
    ) -> tuple[SwapSlotsResult, tuple[NonChannelPostCommitEffect, ...]]:
        now = resolve_utc_now(curr_time=now_utc)
        state = await load_swap_state_in_uow(
            uow=uow,
            server_id=server_id,
            actor=actor,
            rotation=rotation,
            slot_a=slot_a,
            slot_b=slot_b,
            team_a=team_a,
            team_b=team_b,
            now_utc=now,
            lock=True,
            include_lookback=True,
        )
        stint_reset_dest_slot_ids = validate_swap_duration_limits(state=state)
        displacement_plan = plan_swap_displacements(state=state)
        effect_groups: list[NonChannelPostCommitEffect] = []

        # Step 1: Close active playtime sessions on both slots (and stale sessions for swapped users) first.
        closed_sessions = await close_sessions_for_swap_in_uow(
            uow=uow,
            server_id=server_id,
            state=state,
        )

        # Step 2: Cancel affected active check-ins on both slots and redundant continuation check-ins.
        cancelled_checkin_ids, cancelled_checkin_msg_ids = await cancel_checkins_for_swap_in_uow(
            uow=uow,
            state=state,
        )

        # Step 3: Close active fills on both slots, capturing holder-backed NEEDS_COVER searches to migrate.
        closed_fills = await close_fills_for_swap_in_uow(
            uow=uow,
            state=state,
        )

        # Step 4-5: Delete affected rows on both slots first, then upsert swapped rows in one batch.
        written_blocks = await apply_swap_block_writes_in_uow(
            uow=uow,
            server_id=server_id,
            state=state,
            displacement_plan=displacement_plan,
            stint_reset_dest_slot_ids=stint_reset_dest_slot_ids,
        )

        # Step 6: Start new playtime sessions immediately on destination slots with no lost seconds.
        started_sessions = await start_sessions_for_swap_in_uow(
            uow=uow,
            server_id=server_id,
            state=state,
        )
        effect_groups.extend(started_sessions.effects)

        # Step 7: Migrate captured active NEEDS_COVER searches onto each holder's destination slot
        # and clear any orphaned NEEDS_COVER blocks left behind across a stint-reset boundary.
        scoped_preload = scoped_preload_candidates(preloaded=preloaded, rotation_id=state.rotation.id)
        migrated_fills, orphan_reverted_tails, migration_effects = await migrate_cover_fills_in_uow(
            uow=uow,
            server_id=server_id,
            state=state,
            captured_cover_fills=closed_fills.captured_cover_fills,
            membership=membership,
            candidate_loader=candidate_loader,
            scoped_preload=scoped_preload,
            use_cache=use_cache,
        )
        effect_groups.extend(migration_effects)

        # Step 8: Revert detached returning CONFIRMED tails for displaced players.
        reverted_tails, tail_effects = await revert_displaced_tails_for_swap_in_uow(
            uow=uow,
            server_id=server_id,
            state=state,
            displacement_plan=displacement_plan,
        )
        all_reverted_tails = (*orphan_reverted_tails, *reverted_tails)
        effect_groups.extend(tail_effects)

        # Step 9: Auto-schedule leftover uncovered future blocks (> 15m from now).
        updated_rotation = state.rotation
        fill_result: ScheduleFillResult | None = None
        end_a = state.side_a.end_utc
        end_b = state.side_b.end_utc
        has_future_leftover = (end_a > end_b and end_a > state.auto_start_utc) or (
            end_b > end_a and end_b > state.auto_start_utc
        )
        if has_future_leftover:
            fill_result = await fill_open_blocks_in_uow(
                uow=uow,
                server_id=server_id,
                rotation_id=state.rotation.id,
                now_utc=now,
                locked_rotation=state.rotation,
                membership=membership,
                candidate_loader=candidate_loader,
                preloaded_candidates=scoped_preload,
                use_cache=use_cache,
            )
            if fill_result is not None:
                updated_rotation = fill_result.rotation
                effect_groups.extend(fill_result.effects)

        # Step 10: Open imminent OPEN fills for any leftover uncovered blocks within the 15m window.
        opened_imminent = await open_imminent_fills_after_swap_in_uow(
            uow=uow,
            server_id=server_id,
            updated_rotation=updated_rotation,
            actor_user_id=actor.user_id,
            state=state,
            matched_open_fills_by_slot=closed_fills.matched_open_fills_by_slot,
            membership=membership,
            candidate_loader=candidate_loader,
            scoped_preload=scoped_preload,
            use_cache=use_cache,
        )
        effect_groups.extend(opened_imminent.effects)
        all_closed_fill_ids = tuple(dict.fromkeys((*closed_fills.closed_fill_ids, *opened_imminent.cancelled_fill_ids)))
        all_closed_fill_msg_ids = tuple(
            dict.fromkeys((*closed_fills.closed_fill_message_ids, *opened_imminent.cancelled_fill_message_ids))
        )

        # Step 11: Emit transition-only PLAYTIME_BOUNDARY wakes for destination stints and refresh sticky board.
        effect_groups.extend(
            build_swap_boundary_and_sticky_effects(
                server_id=server_id,
                updated_rotation=updated_rotation,
                state=state,
            )
        )

        effects = merge_post_commit_effects(effect_groups)
        await uow.commit()
        return (
            SwapSlotsResult(
                rotation=updated_rotation,
                team_a=state.side_a.team,
                slot_a=state.side_a.slot,
                team_b=state.side_b.team,
                slot_b=state.side_b.slot,
                moved_from_a_user_id=state.side_a.holder_user_id,
                moved_from_a_end_utc=end_a if state.side_a.holder_user_id is not None else None,
                moved_from_b_user_id=state.side_b.holder_user_id,
                moved_from_b_end_utc=end_b if state.side_b.holder_user_id is not None else None,
                written_blocks=written_blocks,
                displaced_blocks=displacement_plan.displaced_blocks,
                displaced_spans=displacement_plan.displaced_spans,
                closed_sessions=closed_sessions,
                started_sessions=started_sessions.started_sessions,
                deferred_playtime_conflict_slot_ids=started_sessions.deferred_conflict_slot_ids,
                cancelled_checkin_ids=cancelled_checkin_ids,
                cancelled_checkin_message_ids=cancelled_checkin_msg_ids,
                closed_fill_ids=all_closed_fill_ids,
                closed_fill_message_ids=all_closed_fill_msg_ids,
                migrated_fills=migrated_fills,
                opened_fills=opened_imminent.opened_fills,
                fill_result=fill_result,
                reverted_tail_blocks=all_reverted_tails,
            ),
            effects,
        )

    result, effect_result = await run_uow_with_post_commit_effects(
        operation=_operation,
        dispatcher=dispatcher,
        uow_factory=uow_factory,
        operation_name="rotation_v2.swap_slots",
    )
    return replace(result, effect_result=effect_result)
