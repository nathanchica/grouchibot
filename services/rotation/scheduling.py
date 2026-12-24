"""Async scheduling boundary: eligibility loading, engine adapters, and live unlocked recomputation."""

import asyncio
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID

import discord

from data.classicrank.validators import normalize_classicrank_character_name_key
from data.common.errors import RotationStatusConflictError
from data.common.validators import ensure_utc_datetime
from data.party.constants import PartyMembershipType
from data.party.models import PartyMember
from data.rotation.constants import RotationStatus
from data.rotation.grid import SHIFT_STEP
from data.rotation.models import Rotation, RotationOptOut, RotationShift
from data.rotation.mutations import sync_rotation_shifts
from data.rotation.queries import get_rotation_scheduling_snapshot
from data.rotation.types import RotationShiftEndUpdate, RotationShiftWrite
from data.server_config.cache import get_cached_server_config
from data.timeout.cache import get_cached_server_timeouts
from data.user_characters.models import UserCharacter
from data.user_characters.queries import get_first_user_characters
from services.availability.projection import resolve_users_availability_in_utc
from services.availability.types import ProjectedUsersAvailability
from services.classicrank.snapshots import load_cached_classicrank_characters
from services.common import resolve_now
from services.context import GuildContext
from services.rotation.engine import (
    FAIRNESS_WINDOW,
    EngineCandidateSpec,
    EngineShift,
    EngineSlotSpec,
    ExternalBusySpan,
    PlannedNewShift,
    SchedulingRequest,
    compute_rotation_schedule,
)
from services.rotation.grid import (
    compute_default_recompute_start_utc,
    compute_horizon_end_utc,
    intervals_to_portion,
)
from services.rotation.rotations import to_rotation_ctx
from services.rotation.types import RecomputeRotationScheduleResult, RotationActionContext
from utils.perms import is_role_blocked
from utils.user import is_guild_chunked

logger = logging.getLogger(__name__)

type MemberRestrictionReason = Literal["departed", "restricted"]


@dataclass(frozen=True, slots=True)
class ServerEligibilityState:
    """In-memory snapshot of guild membership, active timeouts, and blocked roles."""

    guild: discord.Guild | None
    is_guild_chunked: bool
    active_timeouts: Mapping[int, object]
    blocked_role_ids: frozenset[int]

    def check_restriction(
        self,
        *,
        user_id: int,
        member: discord.Member | None = None,
    ) -> MemberRestrictionReason | None:
        """Returns `'departed'` or `'restricted'` if `user_id` is ineligible in this guild, else `None`."""
        discord_member = self.guild.get_member(user_id) if self.guild is not None else None
        # Only treat missing cached members as departed when the guild member cache is fully chunked.
        if self.is_guild_chunked and discord_member is None:
            return "departed"
        if user_id in self.active_timeouts:
            return "restricted"
        if self.blocked_role_ids:
            # Check both the guild cache member and any direct Member object passed by the caller.
            for candidate in (discord_member, member):
                if candidate is not None and is_role_blocked(
                    user=candidate,
                    blocked_role_ids=self.blocked_role_ids,
                ):
                    return "restricted"
        return None


def _resolve_recompute_horizon(
    *,
    current_horizon: datetime | None,
    default_horizon: datetime,
    extend_horizon_end_utc: datetime | None,
    recompute_start_utc: datetime,
) -> tuple[datetime, bool]:
    """Resolves the target horizon end UTC and whether the stored horizon must advance."""
    # Routine live edits keep the current horizon untouched unless it fell behind the recompute cutoff.
    if extend_horizon_end_utc is None and current_horizon is not None and current_horizon > recompute_start_utc:
        return current_horizon, False

    requested = extend_horizon_end_utc if extend_horizon_end_utc is not None else default_horizon
    target = max(current_horizon, requested) if current_horizon is not None else requested
    return target, (current_horizon is None or target > current_horizon)


def resolve_rotation_effective_horizon_end(
    *,
    current_horizon: datetime | None,
    now_utc: datetime,
) -> datetime:
    """Returns the effective horizon end UTC, advancing stale or unset horizons to the 24h default."""
    resolved_now = ensure_utc_datetime(now_utc)
    normalized_current = ensure_utc_datetime(current_horizon) if current_horizon is not None else None
    target_horizon, _ = _resolve_recompute_horizon(
        current_horizon=normalized_current,
        default_horizon=compute_horizon_end_utc(now_utc=resolved_now),
        extend_horizon_end_utc=None,
        recompute_start_utc=compute_default_recompute_start_utc(now_utc=resolved_now),
    )
    return target_horizon


async def load_server_eligibility_state(
    *,
    ctx: RotationActionContext,
    now_utc: datetime,
) -> ServerEligibilityState:
    """Loads guild cache, active timeouts, and blocked roles concurrently with zero REST calls."""
    guild = ctx.resolve_guild()
    active_timeouts, server_config = await asyncio.gather(
        get_cached_server_timeouts(server_id=ctx.guild_id, curr_time=now_utc),
        get_cached_server_config(server_id=ctx.guild_id),
    )
    return ServerEligibilityState(
        guild=guild,
        is_guild_chunked=is_guild_chunked(guild=guild),
        active_timeouts=active_timeouts,
        blocked_role_ids=frozenset(server_config.blocked_role_ids),
    )


async def filter_eligible_roster_members(
    *,
    ctx: RotationActionContext,
    members: Sequence[PartyMember],
    now_utc: datetime,
    eligibility: ServerEligibilityState | None = None,
) -> tuple[PartyMember, ...]:
    """Filters permanent roster members in memory for guild membership, timeouts, and blocked roles."""
    if not members:
        return ()

    state = eligibility if eligibility is not None else await load_server_eligibility_state(ctx=ctx, now_utc=now_utc)
    return tuple(
        member
        for member in members
        if member.membership_type == PartyMembershipType.PERMANENT
        and state.check_restriction(user_id=member.user_id) is None
    )


async def load_engine_candidates(
    *,
    ctx: RotationActionContext,
    members: Sequence[PartyMember],
    window_start_utc: datetime,
    probe_end_utc: datetime,
    opt_outs: Sequence[RotationOptOut],
    now_utc: datetime,
    eligibility: ServerEligibilityState | None = None,
    preloaded_availability: ProjectedUsersAvailability | None = None,
    preloaded_first_chars: Mapping[int, UserCharacter] | None = None,
) -> tuple[EngineCandidateSpec, ...]:
    """Loads eligible engine candidates with projected UTC availability, opt-outs, and cached ClassicRank levels."""
    eligible_members = await filter_eligible_roster_members(
        ctx=ctx,
        members=members,
        now_utc=now_utc,
        eligibility=eligibility,
    )
    if not eligible_members:
        return ()

    # Deduplicate while preserving input order so batch queries stay clean.
    members_by_id: dict[int, PartyMember] = {}
    for member in eligible_members:
        members_by_id.setdefault(member.user_id, member)
    eligible_user_ids = tuple(members_by_id.keys())

    # Batch-load projected availability (including the +30m horizon probe) and first characters concurrently,
    # reusing preloaded snapshots when the caller already fetched them.
    if preloaded_availability is not None and preloaded_first_chars is not None:
        projected_avail = preloaded_availability
        first_chars = preloaded_first_chars
    elif preloaded_availability is not None:
        projected_avail = preloaded_availability
        first_chars = await get_first_user_characters(user_ids=eligible_user_ids)
    elif preloaded_first_chars is not None:
        projected_avail = await resolve_users_availability_in_utc(
            user_ids=eligible_user_ids,
            window_start_utc=window_start_utc,
            window_end_utc=probe_end_utc,
        )
        first_chars = preloaded_first_chars
    else:
        projected_avail, first_chars = await asyncio.gather(
            resolve_users_availability_in_utc(
                user_ids=eligible_user_ids,
                window_start_utc=window_start_utc,
                window_end_utc=probe_end_utc,
            ),
            get_first_user_characters(user_ids=eligible_user_ids),
        )

    excluded_user_ids = (
        projected_avail.missing_timezone_user_ids
        | projected_avail.paused_user_ids
        | projected_avail.no_availability_user_ids
    )
    qualified_members: list[tuple[PartyMember, str]] = []
    for uid, member in members_by_id.items():
        if uid in excluded_user_ids:
            continue
        # Skip members whose weekly windows fall entirely outside [window_start_utc, probe_end_utc).
        if not projected_avail.intervals_by_user.get(uid):
            continue
        first_char = first_chars.get(uid)
        if first_char is None:
            continue
        qualified_members.append((member, first_char.name))

    if not qualified_members:
        return ()

    # Read cached ClassicRank character levels only; never perform upstream HTTP requests during scheduling.
    cached_cr_by_key = await load_cached_classicrank_characters(
        character_names=[char_name for _, char_name in qualified_members],
        log_context=f"rotation scheduling in server {ctx.guild_id}",
    )

    opt_out_spans_by_user: dict[int, list[tuple[datetime, datetime]]] = {}
    for opt_out in opt_outs:
        opt_out_spans_by_user.setdefault(opt_out.user_id, []).append((opt_out.start_utc, opt_out.end_utc))

    candidates: list[EngineCandidateSpec] = []
    for member, char_name in qualified_members:
        raw_intervals = projected_avail.intervals_by_user.get(member.user_id, ())
        avail_interval = intervals_to_portion(
            intervals=[(interval.start_utc, interval.end_utc) for interval in raw_intervals],
        )
        opt_out_interval = intervals_to_portion(
            intervals=opt_out_spans_by_user.get(member.user_id, ()),
        )
        cr_record = cached_cr_by_key.get(normalize_classicrank_character_name_key(name=char_name))
        candidates.append(
            EngineCandidateSpec(
                user_id=member.user_id,
                joined_at=member.joined_at,
                character_level=cr_record.level if cr_record is not None else None,
                availability=avail_interval,
                opt_outs=opt_out_interval,
            )
        )
    return tuple(candidates)


def build_engine_slots(*, rotation: Rotation) -> tuple[EngineSlotSpec, ...]:
    """Converts ORM teams and slots into immutable `EngineSlotSpec` inputs."""
    return tuple(
        EngineSlotSpec(
            slot_id=slot.id,
            team_id=team.id,
            team_sort_order=team.sort_order,
            slot_sort_order=slot.sort_order,
            priority_user_ids=frozenset(slot.priority_user_ids),
        )
        for team in rotation.teams
        for slot in team.slots
    )


def build_engine_shifts(*, shifts: Sequence[RotationShift]) -> tuple[EngineShift, ...]:
    """Converts ORM `RotationShift` rows into immutable `EngineShift` inputs."""
    return tuple(
        EngineShift(
            shift_id=shift.id,
            slot_id=shift.slot_id,
            user_id=shift.user_id,
            start_utc=shift.start_utc,
            end_utc=shift.end_utc,
            source=shift.source,
            checkin_status=shift.checkin_status,
        )
        for shift in shifts
    )


def build_external_busy_spans(*, shifts: Sequence[RotationShift]) -> tuple[ExternalBusySpan, ...]:
    """Converts cross-rotation ORM shift rows into server-wide `ExternalBusySpan` exclusions."""
    return tuple(
        ExternalBusySpan(
            user_id=shift.user_id,
            start_utc=shift.start_utc,
            end_utc=shift.end_utc,
        )
        for shift in shifts
    )


def to_shift_writes(*, shifts: Sequence[EngineShift | PlannedNewShift]) -> tuple[RotationShiftWrite, ...]:
    """Converts immutable engine shift plans into database `RotationShiftWrite` records."""
    return tuple(
        RotationShiftWrite(
            slot_id=shift.slot_id,
            user_id=shift.user_id,
            start_utc=shift.start_utc,
            end_utc=shift.end_utc,
            source=shift.source,
            checkin_status=shift.checkin_status,
        )
        for shift in shifts
    )


async def recompute_running_rotation_locked(
    *,
    ctx: RotationActionContext,
    rotation_id: UUID,
    now_utc: datetime,
    recompute_start_utc: datetime | None = None,
    extend_horizon_end_utc: datetime | None = None,
    eligibility: ServerEligibilityState | None = None,
) -> RecomputeRotationScheduleResult | None:
    """Recomputes unlocked future blocks for a running rotation while `ctx.locks` is already held."""
    resolved_now = ensure_utc_datetime(now_utc)
    target_recompute_start = (
        ensure_utc_datetime(recompute_start_utc)
        if recompute_start_utc is not None
        else compute_default_recompute_start_utc(now_utc=resolved_now)
    )
    default_horizon = compute_horizon_end_utc(now_utc=resolved_now)
    explicit_horizon = ensure_utc_datetime(extend_horizon_end_utc) if extend_horizon_end_utc is not None else None
    query_horizon = max(default_horizon, explicit_horizon) if explicit_horizon is not None else default_horizon
    history_start_utc = resolved_now - FAIRNESS_WINDOW

    # Phase 1: Batch-load the rotation, 7-day shift history, cross-rotation shifts, and opt-outs.
    snapshot = await get_rotation_scheduling_snapshot(
        rotation_id=rotation_id,
        server_id=ctx.guild_id,
        window_start_utc=resolved_now,
        window_end_utc=query_horizon,
        history_start_utc=history_start_utc,
        probe_end_utc=query_horizon + SHIFT_STEP,
    )
    if snapshot is None or snapshot.rotation.status is not RotationStatus.RUNNING:
        return None

    target_horizon, horizon_extended = _resolve_recompute_horizon(
        current_horizon=snapshot.rotation.horizon_end_utc,
        default_horizon=default_horizon,
        extend_horizon_end_utc=explicit_horizon,
        recompute_start_utc=target_recompute_start,
    )

    # Reload only when the stored horizon unexpectedly extends beyond our initial query bound.
    if target_horizon > query_horizon:
        snapshot = await get_rotation_scheduling_snapshot(
            rotation_id=rotation_id,
            server_id=ctx.guild_id,
            window_start_utc=resolved_now,
            window_end_utc=target_horizon,
            history_start_utc=history_start_utc,
            probe_end_utc=target_horizon + SHIFT_STEP,
        )
        if snapshot is None or snapshot.rotation.status is not RotationStatus.RUNNING:
            return None

    # Short-circuit when the recompute cutoff already reached or passed the target horizon.
    if target_recompute_start >= target_horizon:
        if not horizon_extended:
            return RecomputeRotationScheduleResult(
                rotation=snapshot.rotation,
                horizon_end_utc=target_horizon,
                deleted_count=0,
                updated_count=0,
                inserted_count=0,
            )
        try:
            sync_result = await sync_rotation_shifts(
                rotation_id=snapshot.rotation.id,
                server_id=ctx.guild_id,
                curr_time=resolved_now,
                horizon_end_utc=target_horizon,
            )
        except RotationStatusConflictError:
            return None
        if sync_result is None:
            return None
        return RecomputeRotationScheduleResult(
            rotation=sync_result.rotation,
            horizon_end_utc=target_horizon,
            deleted_count=0,
            updated_count=0,
            inserted_count=0,
            horizon_extended=True,
        )

    # Phase 2: Filter eligible roster members in memory and batch-load availability/character/rank snapshots.
    candidates = await load_engine_candidates(
        ctx=ctx,
        members=snapshot.rotation.party.members,
        window_start_utc=resolved_now,
        probe_end_utc=target_horizon + SHIFT_STEP,
        opt_outs=snapshot.opt_outs,
        now_utc=resolved_now,
        eligibility=eligibility,
    )

    # Phase 3: Run the pure deterministic solver over [target_recompute_start, target_horizon).
    # Exclude shifts starting at or after target_horizon when target_horizon < query_horizon.
    scoped_rotation_shifts = tuple(shift for shift in snapshot.rotation_shifts if shift.start_utc < target_horizon)
    plan = compute_rotation_schedule(
        request=SchedulingRequest(
            now_utc=resolved_now,
            window_start_utc=resolved_now,
            recompute_start_utc=target_recompute_start,
            horizon_end_utc=target_horizon,
            is_initial_start=False,
            slots=build_engine_slots(rotation=snapshot.rotation),
            candidates=candidates,
            rotation_shifts=build_engine_shifts(shifts=scoped_rotation_shifts),
            other_server_shifts=build_external_busy_spans(shifts=snapshot.other_running_server_shifts),
        )
    )

    # Skip DB writes when neither shift assignments nor the schedule horizon changed.
    if not plan.has_shift_changes and not horizon_extended:
        return RecomputeRotationScheduleResult(
            rotation=snapshot.rotation,
            horizon_end_utc=target_horizon,
            deleted_count=0,
            updated_count=0,
            inserted_count=0,
        )

    # Phase 4: Commit deletes, trims/extensions, inserts, and optional horizon advance atomically.
    try:
        sync_result = await sync_rotation_shifts(
            rotation_id=snapshot.rotation.id,
            server_id=ctx.guild_id,
            curr_time=resolved_now,
            horizon_end_utc=target_horizon if horizon_extended else None,
            delete_shift_ids=plan.delete_shift_ids,
            end_updates=tuple(
                RotationShiftEndUpdate(shift_id=update.shift_id, new_end_utc=update.new_end_utc)
                for update in plan.end_updates
            ),
            new_shifts=to_shift_writes(shifts=plan.new_shifts),
        )
    except RotationStatusConflictError:
        return None
    if sync_result is None:
        return None

    return RecomputeRotationScheduleResult(
        rotation=sync_result.rotation,
        horizon_end_utc=target_horizon,
        deleted_count=sync_result.deleted_count,
        updated_count=sync_result.updated_count,
        inserted_count=len(sync_result.inserted_shifts),
        horizon_extended=horizon_extended,
    )


async def recompute_rotation_if_running_locked(
    *,
    ctx: RotationActionContext,
    rotation: Rotation,
    now_utc: datetime,
) -> Rotation:
    """Recomputes unlocked future blocks when `rotation` is running, returning the refreshed graph or fallback."""
    if rotation.status is not RotationStatus.RUNNING:
        return rotation
    try:
        recomputed = await recompute_running_rotation_locked(
            ctx=ctx,
            rotation_id=rotation.id,
            now_utc=now_utc,
        )
    except Exception:
        # Keep already-committed DB mutations consistent with Discord role sync and caller responses.
        logger.exception(
            "Live schedule recompute failed after committed mutation for rotation %s (alias=%r, server_id=%s)",
            rotation.id,
            rotation.party.alias,
            ctx.guild_id,
        )
        return rotation
    return recomputed.rotation if recomputed is not None else rotation


async def recompute_running_rotation(
    *,
    ctx: GuildContext,
    rotation_id: UUID,
    now_utc: datetime | None = None,
    recompute_start_utc: datetime | None = None,
    extend_horizon_end_utc: datetime | None = None,
) -> RecomputeRotationScheduleResult | None:
    """Acquires the per-server rotation lock and recomputes unlocked future blocks for `rotation_id`."""
    rotation_ctx = to_rotation_ctx(ctx=ctx)
    async with rotation_ctx.locks.acquire(rotation_ctx.guild_id):
        resolved_now = resolve_now(curr_time=now_utc if now_utc is not None else rotation_ctx.curr_time)
        return await recompute_running_rotation_locked(
            ctx=rotation_ctx,
            rotation_id=rotation_id,
            now_utc=resolved_now,
            recompute_start_utc=recompute_start_utc,
            extend_horizon_end_utc=extend_horizon_end_utc,
        )
