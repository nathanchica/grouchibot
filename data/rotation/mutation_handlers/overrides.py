from datetime import datetime
from uuid import UUID

from sqlalchemy.exc import NoResultFound
from sqlalchemy.ext.asyncio import AsyncSession

from data.common.errors import (
    RotationPriorityNonMemberError,
    RotationShiftOverlapError,
    RotationSlotSeedConflictError,
)
from data.common.types import SnowflakeInput, UUIDInput
from data.rotation.constants import RotationStatus
from data.rotation.executors import common as common_executors
from data.rotation.executors import overrides as override_executors
from data.rotation.executors import teams_slots as team_slot_executors
from data.rotation.models import Rotation, RotationSlot, RotationTeam
from data.rotation.mutation_handlers.common import (
    LockedRotationContext,
    find_slot_by_id,
    guard_shift_exclusion_errors,
    reload_rotation_after_write,
    require_rotation_status,
    run_locked_rotation_tx,
)
from data.rotation.types import (
    ApplyRotationSlotAssignResult,
    ApplyRotationSlotSwapResult,
    ApplyRotationSlotUnassignResult,
    ClearRotationSlotSeedResult,
    SetRotationSlotSeedResult,
)
from data.rotation.validators import (
    ApplyRotationSlotAssignInput,
    ApplyRotationSlotSwapInput,
    ApplyRotationSlotUnassignInput,
    ClearRotationSlotSeedInput,
    SetRotationSlotSeedInput,
)


def _require_slot(*, rotation: Rotation, slot_id: UUID, context_label: str) -> tuple[RotationTeam, RotationSlot]:
    """Resolves `(team, slot)` on a freshly reloaded rotation or raises `NoResultFound`."""
    found = find_slot_by_id(rotation=rotation, slot_id=slot_id)
    if found is None:
        raise NoResultFound(f"Slot missing after {context_label} for slot_id={slot_id}")
    return found


async def _touch_and_reload_rotation(
    *,
    session: AsyncSession,
    server_id: int,
    rotation_id: UUID,
    curr_time: datetime,
) -> Rotation:
    """Updates rotation and party `updated_at` timestamps and reloads the full rotation graph."""
    await common_executors.touch_rotation_updated_at(
        session=session,
        rotation_id=rotation_id,
        curr_time=curr_time,
        touch_party=True,
    )
    return await reload_rotation_after_write(
        session=session,
        server_id=server_id,
        rotation_id=rotation_id,
    )


async def handle_set_rotation_slot_seed(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    slot_id: UUIDInput,
    user_id: SnowflakeInput,
    duration_seconds: int | None = None,
    curr_time: datetime,
) -> SetRotationSlotSeedResult | None:
    """Pre-seeds a stopped rotation slot after verifying permanent roster membership and uniqueness."""
    params = SetRotationSlotSeedInput(
        rotation_id=rotation_id,
        server_id=server_id,
        slot_id=slot_id,
        user_id=user_id,
        duration_seconds=duration_seconds,
        curr_time=curr_time,
    )

    async def _operation(ctx: LockedRotationContext) -> SetRotationSlotSeedResult | None:
        # Phase 1: Guard stopped status and locate the target slot within the locked rotation.
        require_rotation_status(rotation=ctx.rotation, expected_status=RotationStatus.STOPPED)
        found = find_slot_by_id(rotation=ctx.rotation, slot_id=params.slot_id)
        if found is None:
            return None
        target_team, target_slot = found

        # Phase 2: Verify permanent roster membership and ensure user is not already seeded elsewhere.
        permanent_member_ids = await team_slot_executors.select_permanent_member_ids_in_set(
            session=ctx.session,
            rotation_id=params.rotation_id,
            user_ids=(params.user_id,),
        )
        if params.user_id not in permanent_member_ids:
            raise RotationPriorityNonMemberError(non_member_user_ids=(params.user_id,))

        for team in ctx.rotation.teams:
            for slot in team.slots:
                if slot.id != target_slot.id and slot.seeded_user_id == params.user_id:
                    raise RotationSlotSeedConflictError(
                        user_id=params.user_id,
                        existing_slot_id=slot.id,
                        existing_slot_name=slot.name,
                        existing_team_name=team.name,
                    )

        previous_seeded_user_id = target_slot.seeded_user_id
        # Short-circuit idempotent re-seeds so we skip redundant DB writes and reloads.
        if (
            target_slot.seeded_user_id == params.user_id
            and target_slot.seeded_duration_seconds == params.duration_seconds
        ):
            return SetRotationSlotSeedResult(
                rotation=ctx.rotation,
                team=target_team,
                slot=target_slot,
                seeded_user_id=params.user_id,
                seeded_duration_seconds=params.duration_seconds,
                previous_seeded_user_id=previous_seeded_user_id,
            )

        # Phase 3: Persist the pre-start seed, touch timestamps, and reload the updated rotation.
        updated = await override_executors.update_rotation_slot_seed(
            session=ctx.session,
            rotation_id=params.rotation_id,
            slot_id=params.slot_id,
            seeded_user_id=params.user_id,
            seeded_duration_seconds=params.duration_seconds,
            curr_time=params.curr_time,
        )
        if not updated:
            return None

        refreshed = await _touch_and_reload_rotation(
            session=ctx.session,
            server_id=params.server_id,
            rotation_id=params.rotation_id,
            curr_time=params.curr_time,
        )
        reloaded_team, reloaded_slot = _require_slot(
            rotation=refreshed,
            slot_id=params.slot_id,
            context_label="seed write",
        )
        return SetRotationSlotSeedResult(
            rotation=refreshed,
            team=reloaded_team,
            slot=reloaded_slot,
            seeded_user_id=params.user_id,
            seeded_duration_seconds=params.duration_seconds,
            previous_seeded_user_id=previous_seeded_user_id,
        )

    return await run_locked_rotation_tx(
        rotation_id=params.rotation_id,
        server_id=params.server_id,
        curr_time=params.curr_time,
        operation=_operation,
    )


async def handle_clear_rotation_slot_seed(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    slot_id: UUIDInput,
    curr_time: datetime,
) -> ClearRotationSlotSeedResult | None:
    """Clears a pre-start seed from a stopped rotation slot."""
    params = ClearRotationSlotSeedInput(
        rotation_id=rotation_id,
        server_id=server_id,
        slot_id=slot_id,
        curr_time=curr_time,
    )

    async def _operation(ctx: LockedRotationContext) -> ClearRotationSlotSeedResult | None:
        # Phase 1: Guard stopped status and locate the target slot.
        require_rotation_status(rotation=ctx.rotation, expected_status=RotationStatus.STOPPED)
        found = find_slot_by_id(rotation=ctx.rotation, slot_id=params.slot_id)
        if found is None:
            return None
        target_team, target_slot = found

        # Phase 2: Short-circuit when the slot has no seed, otherwise clear it in place.
        previous_seeded_user_id = target_slot.seeded_user_id
        if previous_seeded_user_id is None and target_slot.seeded_duration_seconds is None:
            return ClearRotationSlotSeedResult(
                rotation=ctx.rotation,
                team=target_team,
                slot=target_slot,
                cleared=False,
                previous_seeded_user_id=None,
            )

        updated = await override_executors.update_rotation_slot_seed(
            session=ctx.session,
            rotation_id=params.rotation_id,
            slot_id=params.slot_id,
            seeded_user_id=None,
            seeded_duration_seconds=None,
            curr_time=params.curr_time,
        )
        if not updated:
            return None

        # Phase 3: Touch timestamps and reload the updated rotation.
        refreshed = await _touch_and_reload_rotation(
            session=ctx.session,
            server_id=params.server_id,
            rotation_id=params.rotation_id,
            curr_time=params.curr_time,
        )
        reloaded_team, reloaded_slot = _require_slot(
            rotation=refreshed,
            slot_id=params.slot_id,
            context_label="seed clear",
        )
        return ClearRotationSlotSeedResult(
            rotation=refreshed,
            team=reloaded_team,
            slot=reloaded_slot,
            cleared=True,
            previous_seeded_user_id=previous_seeded_user_id,
        )

    return await run_locked_rotation_tx(
        rotation_id=params.rotation_id,
        server_id=params.server_id,
        curr_time=params.curr_time,
        operation=_operation,
    )


async def handle_apply_rotation_slot_assign(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    slot_id: UUIDInput,
    user_id: SnowflakeInput,
    start_utc: datetime,
    end_utc: datetime,
    curr_time: datetime,
) -> ApplyRotationSlotAssignResult | None:
    """Applies a manual slot assignment on a running rotation after checking server-wide overlaps."""
    params = ApplyRotationSlotAssignInput(
        rotation_id=rotation_id,
        server_id=server_id,
        slot_id=slot_id,
        user_id=user_id,
        start_utc=start_utc,
        end_utc=end_utc,
        curr_time=curr_time,
    )

    async def _operation(ctx: LockedRotationContext) -> ApplyRotationSlotAssignResult | None:
        # Phase 1: Guard running status and locate the target slot.
        require_rotation_status(rotation=ctx.rotation, expected_status=RotationStatus.RUNNING)
        found = find_slot_by_id(rotation=ctx.rotation, slot_id=params.slot_id)
        if found is None:
            return None
        target_team, target_slot = found

        # Phase 2: Reject server-wide double-booking on any other slot before modifying rows.
        conflict = await override_executors.select_user_shift_overlap_conflict(
            session=ctx.session,
            server_id=params.server_id,
            user_id=params.user_id,
            start_utc=params.start_utc,
            end_utc=params.end_utc,
            exclude_rotation_id=params.rotation_id,
            exclude_slot_ids=(params.slot_id,),
        )
        if conflict is not None:
            raise RotationShiftOverlapError(
                user_id=params.user_id,
                conflict_rotation_id=conflict.rotation_id,
                conflict_alias=conflict.alias,
                conflict_team_name=conflict.team_name,
                conflict_slot_name=conflict.slot_name,
                conflict_start_utc=conflict.start_utc,
                conflict_end_utc=conflict.end_utc,
                is_same_rotation=conflict.rotation_id == params.rotation_id,
            )

        # Phase 3: Apply the GiST-safe interval override, translate any 23P01 race, and reload.
        with guard_shift_exclusion_errors():
            override_res = await override_executors.apply_slot_interval_override(
                session=ctx.session,
                rotation_id=params.rotation_id,
                server_id=params.server_id,
                slot_id=params.slot_id,
                user_id=params.user_id,
                start_utc=params.start_utc,
                end_utc=params.end_utc,
                curr_time=params.curr_time,
                team_id=target_team.id,
                team_name=target_team.name,
                slot_name=target_slot.name,
            )

        refreshed = await _touch_and_reload_rotation(
            session=ctx.session,
            server_id=params.server_id,
            rotation_id=params.rotation_id,
            curr_time=params.curr_time,
        )
        reloaded_team, reloaded_slot = _require_slot(
            rotation=refreshed,
            slot_id=params.slot_id,
            context_label="assign write",
        )
        return ApplyRotationSlotAssignResult(
            rotation=refreshed,
            team=reloaded_team,
            slot=reloaded_slot,
            inserted_shift=override_res.inserted_shift,
            displaced_shifts=override_res.displaced_shifts,
            cancelled_fill_request_ids=override_res.cancelled_fill_request_ids,
            cancelled_fill_prompt_message_ids=override_res.cancelled_fill_prompt_message_ids,
            superseded_checkin_message_ids=override_res.superseded_checkin_message_ids,
        )

    return await run_locked_rotation_tx(
        rotation_id=params.rotation_id,
        server_id=params.server_id,
        curr_time=params.curr_time,
        operation=_operation,
    )


async def handle_apply_rotation_slot_unassign(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    slot_id: UUIDInput,
    target_utc: datetime,
    is_now: bool,
    curr_time: datetime,
) -> ApplyRotationSlotUnassignResult | None:
    """Vacates a contiguous shift chain on a running rotation slot and records a `slot_unassigned` opt-out."""
    params = ApplyRotationSlotUnassignInput(
        rotation_id=rotation_id,
        server_id=server_id,
        slot_id=slot_id,
        target_utc=target_utc,
        is_now=is_now,
        curr_time=curr_time,
    )

    async def _operation(ctx: LockedRotationContext) -> ApplyRotationSlotUnassignResult | None:
        # Phase 1: Guard running status and locate the target slot.
        require_rotation_status(rotation=ctx.rotation, expected_status=RotationStatus.RUNNING)
        found = find_slot_by_id(rotation=ctx.rotation, slot_id=params.slot_id)
        if found is None:
            return None

        # Phase 2: Vacate the contiguous chain and insert the slot_unassigned opt-out.
        vacate_res = await override_executors.vacate_contiguous_slot_chain(
            session=ctx.session,
            rotation_id=params.rotation_id,
            slot_id=params.slot_id,
            target_utc=params.target_utc,
            is_now=params.is_now,
            curr_time=params.curr_time,
        )

        # Phase 3: Touch timestamps and reload the updated rotation.
        refreshed = await _touch_and_reload_rotation(
            session=ctx.session,
            server_id=params.server_id,
            rotation_id=params.rotation_id,
            curr_time=params.curr_time,
        )
        reloaded_team, reloaded_slot = _require_slot(
            rotation=refreshed,
            slot_id=params.slot_id,
            context_label="unassign write",
        )
        return ApplyRotationSlotUnassignResult(
            rotation=refreshed,
            team=reloaded_team,
            slot=reloaded_slot,
            removed_user_id=vacate_res.removed_user_id,
            vacated_start_utc=vacate_res.vacated_start_utc,
            vacated_end_utc=vacate_res.vacated_end_utc,
            opt_out_id=vacate_res.opt_out_id,
            cancelled_fill_request_ids=vacate_res.cancelled_fill_request_ids,
            cancelled_fill_prompt_message_ids=vacate_res.cancelled_fill_prompt_message_ids,
            superseded_checkin_message_ids=vacate_res.superseded_checkin_message_ids,
        )

    return await run_locked_rotation_tx(
        rotation_id=params.rotation_id,
        server_id=params.server_id,
        curr_time=params.curr_time,
        operation=_operation,
    )


async def handle_apply_rotation_slot_swap(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    slot_a_id: UUIDInput,
    slot_b_id: UUIDInput,
    curr_time: datetime,
) -> ApplyRotationSlotSwapResult | None:
    """Immediately swaps active shift chains between two slots in a running rotation."""
    params = ApplyRotationSlotSwapInput(
        rotation_id=rotation_id,
        server_id=server_id,
        slot_a_id=slot_a_id,
        slot_b_id=slot_b_id,
        curr_time=curr_time,
    )

    async def _operation(ctx: LockedRotationContext) -> ApplyRotationSlotSwapResult | None:
        # Phase 1: Guard running status and locate both slots within the locked rotation.
        require_rotation_status(rotation=ctx.rotation, expected_status=RotationStatus.RUNNING)
        found_a = find_slot_by_id(rotation=ctx.rotation, slot_id=params.slot_a_id)
        found_b = find_slot_by_id(rotation=ctx.rotation, slot_id=params.slot_b_id)
        if found_a is None or found_b is None:
            return None
        team_a, slot_a = found_a
        team_b, slot_b = found_b

        team_slot_names = {
            slot_a.id: (team_a.id, team_a.name, slot_a.name),
            slot_b.id: (team_b.id, team_b.name, slot_b.name),
        }

        # Phase 2: Execute the GiST-safe two-slot swap and translate any 23P01 race.
        with guard_shift_exclusion_errors():
            swap_res = await override_executors.apply_two_slot_immediate_swap(
                session=ctx.session,
                rotation_id=params.rotation_id,
                server_id=params.server_id,
                slot_a_id=params.slot_a_id,
                slot_b_id=params.slot_b_id,
                team_slot_names=team_slot_names,
                curr_time=params.curr_time,
            )

        # Phase 3: Touch timestamps and reload both swapped slots.
        refreshed = await _touch_and_reload_rotation(
            session=ctx.session,
            server_id=params.server_id,
            rotation_id=params.rotation_id,
            curr_time=params.curr_time,
        )
        reloaded_team_a, reloaded_slot_a = _require_slot(
            rotation=refreshed,
            slot_id=params.slot_a_id,
            context_label="swap write (slot_a)",
        )
        reloaded_team_b, reloaded_slot_b = _require_slot(
            rotation=refreshed,
            slot_id=params.slot_b_id,
            context_label="swap write (slot_b)",
        )
        return ApplyRotationSlotSwapResult(
            rotation=refreshed,
            team_a=reloaded_team_a,
            slot_a=reloaded_slot_a,
            team_b=reloaded_team_b,
            slot_b=reloaded_slot_b,
            moved_from_a_user_id=swap_res.moved_from_a_user_id,
            moved_from_a_end_utc=swap_res.moved_from_a_end_utc,
            moved_from_b_user_id=swap_res.moved_from_b_user_id,
            moved_from_b_end_utc=swap_res.moved_from_b_end_utc,
            inserted_shifts=swap_res.inserted_shifts,
            displaced_shifts=swap_res.displaced_shifts,
            cancelled_fill_request_ids=swap_res.cancelled_fill_request_ids,
            cancelled_fill_prompt_message_ids=swap_res.cancelled_fill_prompt_message_ids,
            superseded_checkin_message_ids=swap_res.superseded_checkin_message_ids,
        )

    return await run_locked_rotation_tx(
        rotation_id=params.rotation_id,
        server_id=params.server_id,
        curr_time=params.curr_time,
        operation=_operation,
    )
