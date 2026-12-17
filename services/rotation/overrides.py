"""Lead slot override services: pre-start seeding, live/future assign, unassign, and two-slot swap."""

import logging
from datetime import datetime, timedelta
from typing import Literal
from uuid import UUID

import discord

from data.common.errors import (
    RotationPriorityNonMemberError,
    RotationShiftConflictError,
    RotationShiftOverlapError,
    RotationSlotAlreadyOpenError,
    RotationSlotSeedConflictError,
    RotationStatusConflictError,
    RotationSwapNoActiveHolderError,
)
from data.party.constants import PartyMembershipType
from data.rotation.constants import ROTATION_CHECKIN_LEAD_MINUTES, RotationStatus
from data.rotation.grid import ceil_30m, floor_30m, round_nearest_30m
from data.rotation.models import Rotation
from data.rotation.mutations.overrides import (
    apply_rotation_slot_assign,
    apply_rotation_slot_swap,
    apply_rotation_slot_unassign,
    clear_rotation_slot_seed,
    set_rotation_slot_seed,
)
from data.rotation.queries import find_user_shift_overlap_conflict
from data.rotation.types import DisplacedRotationShift
from data.user_settings.queries import get_user_settings
from services.availability.errors import AvailabilityError
from services.availability.find_parser import parse_availability_find_time
from services.availability.projection import resolve_users_availability_in_utc
from services.common import resolve_now
from services.context import GuildContext
from services.rotation.engine import MAX_SHIFT_DURATION
from services.rotation.errors import RotationError
from services.rotation.grid import intervals_to_portion
from services.rotation.prerequisites import evaluate_rotation_prerequisites
from services.rotation.rotations import ensure_rotation_leader_or_admin, load_rotation, to_rotation_ctx
from services.rotation.scheduling import (
    load_server_eligibility_state,
    recompute_rotation_if_running_locked,
    resolve_rotation_effective_horizon_end,
)
from services.rotation.types import (
    AssignRotationSlotOutcome,
    DisplacedShiftSummary,
    OverlapConflictContext,
    RotationActionContext,
    RotationRef,
    SlotRef,
    SwapRotationSlotsOutcome,
    TeamRef,
    UnassignRotationSlotOutcome,
)
from services.rotation.validation import (
    find_rotation_team_and_slot,
    parse_rotation_shift_duration,
    resolve_rotation_slot,
    validate_member_belongs_to_guild,
)
from utils.user import is_bot_or_system_user

logger = logging.getLogger(__name__)


def _to_displaced_summaries(
    *,
    displaced: tuple[DisplacedRotationShift, ...],
) -> tuple[DisplacedShiftSummary, ...]:
    """Converts data-layer displaced shift records into service-layer display summaries."""
    return tuple(
        DisplacedShiftSummary(
            team_name=item.team_name,
            slot_name=item.slot_name,
            user_id=item.user_id,
            start_utc=item.displaced_start_utc,
            end_utc=item.displaced_end_utc,
        )
        for item in displaced
    )


async def _parse_optional_override_when(
    *,
    raw_when: str | None,
    actor_id: int,
    now_utc: datetime,
    horizon_end_utc: datetime | None,
    status: RotationStatus,
    action: Literal["slot_assign", "slot_unassign"],
    alias: str | None = None,
) -> tuple[datetime, bool]:
    """Parses optional `[when]` text, allowing omitted/`now` without timezone and enforcing horizon bounds."""
    if raw_when is None:
        return now_utc, True
    if not isinstance(raw_when, str):
        raise ValueError("raw_when must be a string or None")

    # Treat blank or literal "now" as immediate without requiring the caller to configure a timezone.
    normalized = " ".join(raw_when.strip().split())
    if not normalized or normalized.lower() == "now":
        return now_utc, True

    if status is RotationStatus.STOPPED:
        raise RotationError.stopped_when_not_allowed(action=action, alias=alias)

    settings = await get_user_settings(user_id=actor_id, use_cache=True)
    if settings.timezone is None:
        raise AvailabilityError.timezone_required(user_id=actor_id, action=action)

    parsed = parse_availability_find_time(
        raw_when=raw_when,
        now_utc=now_utc,
        timezone=settings.timezone,
    )
    if parsed.is_now:
        return now_utc, True

    if horizon_end_utc is None or parsed.target_utc < now_utc or parsed.target_utc >= horizon_end_utc:
        raise RotationError.when_outside_horizon(
            target_utc=parsed.target_utc,
            horizon_end_utc=horizon_end_utc,
        )
    return parsed.target_utc, False


async def _validate_assign_target_eligibility(
    *,
    ctx: RotationActionContext,
    rotation: Rotation,
    target: discord.Member | discord.User,
    now_utc: datetime,
) -> int:
    """Verifies non-bot, guild/roster membership, zero restrictions, and all 3 rotation prerequisites."""
    # Phase 1: Reject bots/system accounts and verify target belongs to the guild and permanent roster.
    if is_bot_or_system_user(target):
        raise RotationError.bot_target(action="slot_assign", user=target)

    if isinstance(target, discord.Member):
        validate_member_belongs_to_guild(member=target, guild_id=ctx.guild_id)

    is_permanent_member = any(
        member.user_id == target.id and member.membership_type == PartyMembershipType.PERMANENT
        for member in rotation.party.members
    )
    if not is_permanent_member:
        raise RotationError.target_not_member(
            alias=rotation.party.alias,
            action="slot_assign",
            user_ids=(target.id,),
        )

    # Phase 2: Check departure, timeout, and blocked-role restrictions (including direct Member.roles fallback).
    eligibility = await load_server_eligibility_state(ctx=ctx, now_utc=now_utc)
    restriction = eligibility.check_restriction(
        user_id=target.id,
        member=target if isinstance(target, discord.Member) else None,
    )
    if restriction == "departed":
        raise RotationError.member_not_found(user_id=target.id)
    if restriction == "restricted":
        raise RotationError.target_restricted(user_id=target.id, alias=rotation.party.alias)

    # Phase 3: Require timezone, >= 1 registered character, and unpaused active availability.
    prereqs = await evaluate_rotation_prerequisites(user_ids=(target.id,), curr_time=now_utc)
    check = prereqs[target.id]
    if not check.is_eligible:
        raise RotationError.target_prerequisites_not_met(
            alias=rotation.party.alias,
            user_id=target.id,
            missing_prerequisites=check.missing,
        )
    return target.id


async def _compute_assign_end_utc(
    *,
    target_id: int,
    slot_name: str,
    assign_start_utc: datetime,
    effective_horizon_end: datetime,
    duration_delta: timedelta | None,
) -> datetime:
    """Computes the grid-aligned assignment end time, clamped to `horizon_end` and `floor_30m(start + 18h)`."""
    # Floor (assign_start_utc + 18h) onto the 30-minute grid so mid-block starts never exceed the 18h DB constraint.
    max_assign_end = min(effective_horizon_end, floor_30m(ts=assign_start_utc + MAX_SHIFT_DURATION))
    if duration_delta is not None:
        return min(max_assign_end, round_nearest_30m(ts=assign_start_utc + duration_delta))

    # When duration is omitted, derive the end time from the player's continuous availability at assign_start_utc.
    projected = await resolve_users_availability_in_utc(
        user_ids=(target_id,),
        window_start_utc=assign_start_utc,
        window_end_utc=max_assign_end,
    )
    avail_interval = intervals_to_portion(
        intervals=[(item.start_utc, item.end_utc) for item in projected.intervals_by_user.get(target_id, ())],
    )
    for atomic in avail_interval:
        if atomic.lower <= assign_start_utc < atomic.upper:
            avail_end = min(max_assign_end, floor_30m(ts=atomic.upper))
            if avail_end > assign_start_utc:
                return avail_end
            break

    raise RotationError.assign_off_schedule_duration_required(
        user_id=target_id,
        slot_name=slot_name,
        target_utc=assign_start_utc,
    )


async def _lookup_overlap_conflict_after_race(
    *,
    server_id: int,
    rotation_id: UUID,
    slot_id: UUID,
    user_id: int,
    start_utc: datetime,
    end_utc: datetime,
) -> OverlapConflictContext | None:
    """Best-effort re-queries the blocking shift after a concurrent 23P01 user-overlap race."""
    try:
        conflict = await find_user_shift_overlap_conflict(
            server_id=server_id,
            user_id=user_id,
            start_utc=start_utc,
            end_utc=end_utc,
            exclude_rotation_id=rotation_id,
            exclude_slot_ids=(slot_id,),
        )
    except Exception:
        logger.warning(
            "Failed to look up overlap conflict details after exclusion race "
            "(server_id=%s, rotation_id=%s, slot_id=%s, user_id=%s)",
            server_id,
            rotation_id,
            slot_id,
            user_id,
            exc_info=True,
        )
        return None
    if conflict is None:
        return None
    return OverlapConflictContext(
        conflict_alias=conflict.alias,
        conflict_team_name=conflict.team_name,
        conflict_slot_name=conflict.slot_name,
        conflict_start_utc=conflict.start_utc,
        conflict_end_utc=conflict.end_utc,
        is_same_rotation=conflict.rotation_id == rotation_id,
    )


async def assign_rotation_slot(
    *,
    ctx: GuildContext,
    actor: discord.User | discord.Member,
    rotation: RotationRef,
    slot: SlotRef | str,
    target: discord.Member | discord.User,
    raw_duration: str | None = None,
    raw_when: str | None = None,
    team: TeamRef | str | None = None,
) -> AssignRotationSlotOutcome:
    """Pre-seeds a stopped slot ephemerally or assigns a running slot manually from `[when]`."""
    duration_delta = parse_rotation_shift_duration(raw_duration=raw_duration) if raw_duration is not None else None
    rotation_ctx = to_rotation_ctx(ctx=ctx)

    async with rotation_ctx.locks.acquire(rotation_ctx.guild_id):
        # Phase 1: Authorize leader/admin, resolve target slot, and verify target player eligibility.
        loaded = await load_rotation(ctx=rotation_ctx, rotation=rotation, action="slot_assign")
        await ensure_rotation_leader_or_admin(ctx=rotation_ctx, rotation=loaded, actor=actor, action="slot_assign")
        resolved_team, resolved_slot = resolve_rotation_slot(
            teams=loaded.teams,
            raw_slot=slot,
            raw_team=team,
        )
        locked_now = resolve_now(curr_time=rotation_ctx.curr_time)
        target_id = await _validate_assign_target_eligibility(
            ctx=rotation_ctx,
            rotation=loaded,
            target=target,
            now_utc=locked_now,
        )

        # Phase 2A: Stopped rotation -> validate no future [when] and persist pre-start slot seed.
        if loaded.status is RotationStatus.STOPPED:
            await _parse_optional_override_when(
                raw_when=raw_when,
                actor_id=actor.id,
                now_utc=locked_now,
                horizon_end_utc=None,
                status=RotationStatus.STOPPED,
                action="slot_assign",
                alias=loaded.party.alias,
            )
            duration_seconds = int(duration_delta.total_seconds()) if duration_delta is not None else None
            try:
                seed_res = await set_rotation_slot_seed(
                    rotation_id=loaded.id,
                    server_id=rotation_ctx.guild_id,
                    slot_id=resolved_slot.id,
                    user_id=target_id,
                    duration_seconds=duration_seconds,
                    curr_time=locked_now,
                )
            except RotationSlotSeedConflictError as err:
                raise RotationError.slot_seed_duplicate_user(
                    user_id=err.user_id,
                    slot_name=err.existing_slot_name,
                    team_name=err.existing_team_name,
                    alias=loaded.party.alias,
                ) from err
            except RotationPriorityNonMemberError as err:
                raise RotationError.target_not_member(
                    alias=loaded.party.alias,
                    action="slot_assign",
                    user_ids=err.non_member_user_ids,
                ) from err
            except RotationStatusConflictError as err:
                raise RotationError.already_running(alias=loaded.party.alias) from err

            if seed_res is None:
                raise RotationError.slot_not_found(
                    slot_name=resolved_slot.name,
                    team_name=resolved_team.name,
                    alias=loaded.party.alias,
                )

            return AssignRotationSlotOutcome(
                mode="seeded",
                rotation=seed_res.rotation,
                team=seed_res.team,
                slot=seed_res.slot,
                target_user_id=seed_res.seeded_user_id,
                seeded_duration_seconds=seed_res.seeded_duration_seconds,
                previous_seeded_user_id=seed_res.previous_seeded_user_id,
            )

        # Phase 2B: Running rotation -> resolve [when] & end time, apply GiST-safe override, and recompute.
        effective_horizon = resolve_rotation_effective_horizon_end(
            current_horizon=loaded.horizon_end_utc,
            now_utc=locked_now,
        )
        target_utc, is_now = await _parse_optional_override_when(
            raw_when=raw_when,
            actor_id=actor.id,
            now_utc=locked_now,
            horizon_end_utc=effective_horizon,
            status=RotationStatus.RUNNING,
            action="slot_assign",
            alias=loaded.party.alias,
        )
        assign_start_utc = locked_now if is_now else max(ceil_30m(ts=locked_now), round_nearest_30m(ts=target_utc))
        if assign_start_utc >= effective_horizon:
            raise RotationError.when_outside_horizon(
                target_utc=target_utc,
                horizon_end_utc=effective_horizon,
            )

        assign_end_utc = await _compute_assign_end_utc(
            target_id=target_id,
            slot_name=resolved_slot.name,
            assign_start_utc=assign_start_utc,
            effective_horizon_end=effective_horizon,
            duration_delta=duration_delta,
        )

        try:
            assign_res = await apply_rotation_slot_assign(
                rotation_id=loaded.id,
                server_id=rotation_ctx.guild_id,
                slot_id=resolved_slot.id,
                user_id=target_id,
                start_utc=assign_start_utc,
                end_utc=assign_end_utc,
                curr_time=locked_now,
            )
        except RotationShiftOverlapError as err:
            raise RotationError.shift_overlap_conflict(
                user_id=err.user_id,
                conflict=OverlapConflictContext(
                    conflict_alias=err.conflict_alias,
                    conflict_team_name=err.conflict_team_name,
                    conflict_slot_name=err.conflict_slot_name,
                    conflict_start_utc=err.conflict_start_utc,
                    conflict_end_utc=err.conflict_end_utc,
                    is_same_rotation=err.is_same_rotation,
                ),
            ) from err
        except RotationShiftConflictError as err:
            if err.constraint_name == "excl_rotation_shifts_slot_time":
                raise
            # A concurrent cross-rotation write rolled back this transaction; best-effort query the blocking shift.
            conflict_ctx = await _lookup_overlap_conflict_after_race(
                server_id=rotation_ctx.guild_id,
                rotation_id=loaded.id,
                slot_id=resolved_slot.id,
                user_id=target_id,
                start_utc=assign_start_utc,
                end_utc=assign_end_utc,
            )
            raise RotationError.shift_overlap_conflict(user_id=target_id, conflict=conflict_ctx) from err
        except RotationStatusConflictError as err:
            raise RotationError.already_stopped(alias=loaded.party.alias) from err

        if assign_res is None:
            raise RotationError.slot_not_found(
                slot_name=resolved_slot.name,
                team_name=resolved_team.name,
                alias=loaded.party.alias,
            )

        updated_rotation = await recompute_rotation_if_running_locked(
            ctx=rotation_ctx,
            rotation=assign_res.rotation,
            now_utc=locked_now,
        )
        updated_team, updated_slot = find_rotation_team_and_slot(
            rotation=updated_rotation,
            fallback_team=assign_res.team,
            fallback_slot=assign_res.slot,
        )
        should_ping_target = assign_res.inserted_shift.start_utc <= (
            locked_now + timedelta(minutes=ROTATION_CHECKIN_LEAD_MINUTES)
        )
        return AssignRotationSlotOutcome(
            mode="assigned",
            rotation=updated_rotation,
            team=updated_team,
            slot=updated_slot,
            target_user_id=target_id,
            start_utc=assign_res.inserted_shift.start_utc,
            end_utc=assign_res.inserted_shift.end_utc,
            should_ping_target=should_ping_target,
            displaced_shifts=_to_displaced_summaries(displaced=assign_res.displaced_shifts),
            superseded_checkin_message_ids=assign_res.superseded_checkin_message_ids,
            cancelled_fill_prompt_message_ids=assign_res.cancelled_fill_prompt_message_ids,
        )


async def unassign_rotation_slot(
    *,
    ctx: GuildContext,
    actor: discord.User | discord.Member,
    rotation: RotationRef,
    slot: SlotRef | str,
    raw_when: str | None = None,
    team: TeamRef | str | None = None,
) -> UnassignRotationSlotOutcome:
    """Clears a stopped slot seed ephemerally or vacates a running slot's contiguous chain from `[when]`."""
    rotation_ctx = to_rotation_ctx(ctx=ctx)

    async with rotation_ctx.locks.acquire(rotation_ctx.guild_id):
        # Phase 1: Authorize leader/admin and resolve the target slot.
        loaded = await load_rotation(ctx=rotation_ctx, rotation=rotation, action="slot_unassign")
        await ensure_rotation_leader_or_admin(ctx=rotation_ctx, rotation=loaded, actor=actor, action="slot_unassign")
        resolved_team, resolved_slot = resolve_rotation_slot(
            teams=loaded.teams,
            raw_slot=slot,
            raw_team=team,
        )
        locked_now = resolve_now(curr_time=rotation_ctx.curr_time)

        # Phase 2A: Stopped rotation -> reject non-now [when] and clear any pre-start seed.
        if loaded.status is RotationStatus.STOPPED:
            await _parse_optional_override_when(
                raw_when=raw_when,
                actor_id=actor.id,
                now_utc=locked_now,
                horizon_end_utc=None,
                status=RotationStatus.STOPPED,
                action="slot_unassign",
                alias=loaded.party.alias,
            )
            try:
                clear_res = await clear_rotation_slot_seed(
                    rotation_id=loaded.id,
                    server_id=rotation_ctx.guild_id,
                    slot_id=resolved_slot.id,
                    curr_time=locked_now,
                )
            except RotationStatusConflictError as err:
                raise RotationError.already_running(alias=loaded.party.alias) from err

            if clear_res is None:
                raise RotationError.slot_not_found(
                    slot_name=resolved_slot.name,
                    team_name=resolved_team.name,
                    alias=loaded.party.alias,
                )

            return UnassignRotationSlotOutcome(
                mode="seed_cleared",
                rotation=clear_res.rotation,
                team=clear_res.team,
                slot=clear_res.slot,
                cleared_seed=clear_res.cleared,
                previous_seeded_user_id=clear_res.previous_seeded_user_id,
            )

        # Phase 2B: Running rotation -> resolve [when], vacate contiguous chain + opt-out, and recompute.
        effective_horizon = resolve_rotation_effective_horizon_end(
            current_horizon=loaded.horizon_end_utc,
            now_utc=locked_now,
        )
        target_utc, is_now = await _parse_optional_override_when(
            raw_when=raw_when,
            actor_id=actor.id,
            now_utc=locked_now,
            horizon_end_utc=effective_horizon,
            status=RotationStatus.RUNNING,
            action="slot_unassign",
            alias=loaded.party.alias,
        )

        try:
            unassign_res = await apply_rotation_slot_unassign(
                rotation_id=loaded.id,
                server_id=rotation_ctx.guild_id,
                slot_id=resolved_slot.id,
                target_utc=target_utc,
                is_now=is_now,
                curr_time=locked_now,
            )
        except RotationSlotAlreadyOpenError as err:
            raise RotationError.slot_already_open(
                slot_name=resolved_slot.name,
                team_name=resolved_team.name,
                target_utc=err.target_utc,
            ) from err
        except RotationStatusConflictError as err:
            raise RotationError.already_stopped(alias=loaded.party.alias) from err

        if unassign_res is None:
            raise RotationError.slot_not_found(
                slot_name=resolved_slot.name,
                team_name=resolved_team.name,
                alias=loaded.party.alias,
            )

        updated_rotation = await recompute_rotation_if_running_locked(
            ctx=rotation_ctx,
            rotation=unassign_res.rotation,
            now_utc=locked_now,
        )
        updated_team, updated_slot = find_rotation_team_and_slot(
            rotation=updated_rotation,
            fallback_team=unassign_res.team,
            fallback_slot=unassign_res.slot,
        )
        return UnassignRotationSlotOutcome(
            mode="unassigned",
            rotation=updated_rotation,
            team=updated_team,
            slot=updated_slot,
            removed_user_id=unassign_res.removed_user_id,
            vacated_start_utc=unassign_res.vacated_start_utc,
            vacated_end_utc=unassign_res.vacated_end_utc,
            superseded_checkin_message_ids=unassign_res.superseded_checkin_message_ids,
            cancelled_fill_prompt_message_ids=unassign_res.cancelled_fill_prompt_message_ids,
        )


async def swap_rotation_slots(
    *,
    ctx: GuildContext,
    actor: discord.User | discord.Member,
    rotation: RotationRef,
    slot_a: SlotRef | str,
    slot_b: SlotRef | str,
) -> SwapRotationSlotsOutcome:
    """Immediately swaps active contiguous shift chains between two distinct slots in a running rotation."""
    rotation_ctx = to_rotation_ctx(ctx=ctx)

    async with rotation_ctx.locks.acquire(rotation_ctx.guild_id):
        # Phase 1: Authorize leader/admin, require running status, and resolve two distinct slots.
        loaded = await load_rotation(ctx=rotation_ctx, rotation=rotation, action="slot_swap")
        await ensure_rotation_leader_or_admin(ctx=rotation_ctx, rotation=loaded, actor=actor, action="slot_swap")
        if loaded.status is not RotationStatus.RUNNING:
            raise RotationError.swap_requires_running(alias=loaded.party.alias)

        team_a, resolved_slot_a = resolve_rotation_slot(teams=loaded.teams, raw_slot=slot_a)
        team_b, resolved_slot_b = resolve_rotation_slot(teams=loaded.teams, raw_slot=slot_b)
        is_multi_team = len(loaded.teams) > 1
        if resolved_slot_a.id == resolved_slot_b.id:
            raise RotationError.swap_same_slot(
                slot_name=resolved_slot_a.name,
                team_name=team_a.name if is_multi_team else None,
            )

        # Phase 2: Execute the GiST-safe two-slot swap and recompute unlocked upcoming blocks.
        locked_now = resolve_now(curr_time=rotation_ctx.curr_time)
        try:
            swap_res = await apply_rotation_slot_swap(
                rotation_id=loaded.id,
                server_id=rotation_ctx.guild_id,
                slot_a_id=resolved_slot_a.id,
                slot_b_id=resolved_slot_b.id,
                curr_time=locked_now,
            )
        except RotationSwapNoActiveHolderError as err:
            raise RotationError.swap_no_active_holder(
                slot_a_name=resolved_slot_a.name,
                slot_b_name=resolved_slot_b.name,
                team_a_name=team_a.name if is_multi_team else None,
                team_b_name=team_b.name if is_multi_team else None,
            ) from err
        except RotationStatusConflictError as err:
            raise RotationError.swap_requires_running(alias=loaded.party.alias) from err

        if swap_res is None:
            raise RotationError.slot_not_found(alias=loaded.party.alias)

        updated_rotation = await recompute_rotation_if_running_locked(
            ctx=rotation_ctx,
            rotation=swap_res.rotation,
            now_utc=locked_now,
        )
        updated_team_a, updated_slot_a = find_rotation_team_and_slot(
            rotation=updated_rotation,
            fallback_team=swap_res.team_a,
            fallback_slot=swap_res.slot_a,
        )
        updated_team_b, updated_slot_b = find_rotation_team_and_slot(
            rotation=updated_rotation,
            fallback_team=swap_res.team_b,
            fallback_slot=swap_res.slot_b,
        )
        mention_user_ids = tuple(
            dict.fromkeys(
                uid for uid in (swap_res.moved_from_a_user_id, swap_res.moved_from_b_user_id) if uid is not None
            )
        )
        return SwapRotationSlotsOutcome(
            rotation=updated_rotation,
            team_a=updated_team_a,
            slot_a=updated_slot_a,
            team_b=updated_team_b,
            slot_b=updated_slot_b,
            swapped_at=locked_now,
            moved_from_a_user_id=swap_res.moved_from_a_user_id,
            moved_from_a_end_utc=swap_res.moved_from_a_end_utc,
            moved_from_b_user_id=swap_res.moved_from_b_user_id,
            moved_from_b_end_utc=swap_res.moved_from_b_end_utc,
            mention_user_ids=mention_user_ids,
            displaced_shifts=_to_displaced_summaries(displaced=swap_res.displaced_shifts),
            superseded_checkin_message_ids=swap_res.superseded_checkin_message_ids,
            cancelled_fill_prompt_message_ids=swap_res.cancelled_fill_prompt_message_ids,
        )
