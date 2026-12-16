"""Async scheduling boundary: eligibility loading, live unlocked recomputation, and channel error detection."""

import asyncio
import logging
from collections.abc import Sequence
from datetime import datetime, timedelta
from uuid import UUID

import discord
import portion

from data.classicrank.validators import normalize_classicrank_character_name_key
from data.common.errors import RotationNoSlotsError, RotationStatusConflictError
from data.common.validators import ensure_utc_datetime
from data.metrics.constants import MetricName, MetricUserType
from data.party.constants import PartyMembershipType
from data.party.models import PartyMember
from data.rotation.constants import RotationCheckinStatus, RotationShiftSource, RotationStatus
from data.rotation.models import Rotation, RotationOptOut, RotationShift, RotationSlot, RotationTeam
from data.rotation.mutations import start_rotation_schedule, stop_rotation_schedule, sync_rotation_shifts
from data.rotation.queries import get_rotation_scheduling_snapshot
from data.rotation.types import RotationShiftEndUpdate, RotationShiftWrite
from data.server_config.cache import get_cached_server_config
from data.timeout.cache import get_cached_server_timeouts
from data.user_characters.queries import get_first_user_characters
from services.availability.projection import resolve_users_availability_in_utc
from services.classicrank.snapshots import load_cached_classicrank_characters
from services.common import resolve_now
from services.context import GuildContext
from services.metrics import resolve_metric_user_type
from services.rotation.engine import (
    FAIRNESS_WINDOW,
    MAX_SHIFT_DURATION,
    MIN_AUTO_SHIFT_DURATION,
    START_IMMINENT_WINDOW,
    EngineCandidateSpec,
    EngineShift,
    EngineSlotSpec,
    ExternalBusySpan,
    PlannedNewShift,
    SchedulingRequest,
    compute_rotation_schedule,
)
from services.rotation.errors import RotationError
from services.rotation.grid import (
    SHIFT_STEP,
    compute_default_recompute_start_utc,
    compute_horizon_end_utc,
    floor_30m,
    intervals_to_portion,
    round_nearest_30m,
)
from services.rotation.prerequisites import evaluate_rotation_prerequisites
from services.rotation.rotations import (
    ensure_rotation_leader_or_admin,
    load_rotation,
    raise_rotation_not_found,
    to_rotation_ctx,
)
from services.rotation.types import (
    AutoStopRotationOutcome,
    InitialSlotAssignment,
    RecomputeRotationScheduleResult,
    RotationActionContext,
    RotationRef,
    SkippedSeedWarning,
    StartRotationOutcome,
    StopRotationOutcome,
)
from services.rotation.validation import UNREACHABLE_CHANNEL_ERROR_CODES, resolve_rotation_channel
from utils.metrics import increment_metric
from utils.perms import is_role_blocked
from utils.user import resolve_display_names

logger = logging.getLogger(__name__)


async def _filter_eligible_roster_members(
    *,
    ctx: RotationActionContext,
    members: Sequence[PartyMember],
    now_utc: datetime,
) -> tuple[PartyMember, ...]:
    """Filters permanent roster members in memory for guild membership, timeouts, and blocked roles."""
    if not members:
        return ()

    guild = ctx.resolve_guild()
    # Load server timeouts and blocked roles concurrently from cache with zero Discord REST calls.
    active_timeouts, server_config = await asyncio.gather(
        get_cached_server_timeouts(server_id=ctx.guild_id, curr_time=now_utc),
        get_cached_server_config(server_id=ctx.guild_id),
    )
    blocked_role_ids = server_config.blocked_role_ids
    is_guild_chunked = guild is not None and guild.chunked is True

    eligible: list[PartyMember] = []
    for member in members:
        if member.membership_type != PartyMembershipType.PERMANENT:
            continue
        uid = member.user_id
        if uid in active_timeouts:
            continue

        discord_member = guild.get_member(uid) if guild is not None else None
        # Only treat missing cached members as departed when the guild member cache is fully chunked.
        if is_guild_chunked and discord_member is None:
            continue
        if (
            blocked_role_ids
            and discord_member is not None
            and is_role_blocked(
                user=discord_member,
                blocked_role_ids=blocked_role_ids,
            )
        ):
            continue
        eligible.append(member)

    return tuple(eligible)


async def _load_engine_candidates(
    *,
    ctx: RotationActionContext,
    members: Sequence[PartyMember],
    window_start_utc: datetime,
    probe_end_utc: datetime,
    opt_outs: Sequence[RotationOptOut],
    now_utc: datetime,
) -> tuple[EngineCandidateSpec, ...]:
    """Loads eligible engine candidates with projected UTC availability, opt-outs, and cached ClassicRank levels."""
    eligible_members = await _filter_eligible_roster_members(
        ctx=ctx,
        members=members,
        now_utc=now_utc,
    )
    if not eligible_members:
        return ()

    # Deduplicate while preserving input order so batch queries stay clean.
    members_by_id: dict[int, PartyMember] = {}
    for member in eligible_members:
        members_by_id.setdefault(member.user_id, member)
    eligible_user_ids = tuple(members_by_id.keys())

    # Batch-load projected availability (including the +30m horizon probe) and first characters concurrently.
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


def _build_engine_slots(*, rotation: Rotation) -> tuple[EngineSlotSpec, ...]:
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


def _build_engine_shifts(*, shifts: Sequence[RotationShift]) -> tuple[EngineShift, ...]:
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


def _build_external_busy_spans(*, shifts: Sequence[RotationShift]) -> tuple[ExternalBusySpan, ...]:
    """Converts cross-rotation ORM shift rows into server-wide `ExternalBusySpan` exclusions."""
    return tuple(
        ExternalBusySpan(
            user_id=shift.user_id,
            start_utc=shift.start_utc,
            end_utc=shift.end_utc,
        )
        for shift in shifts
    )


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


def _to_shift_writes(*, shifts: Sequence[EngineShift | PlannedNewShift]) -> tuple[RotationShiftWrite, ...]:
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


def _compute_seed_desired_end(
    *,
    started_at: datetime,
    max_end: datetime,
    seeded_duration_seconds: int | None,
    availability: portion.Interval,
) -> datetime:
    """Computes the target end time for a valid pre-start slot seed bounded by `max_end`."""
    if seeded_duration_seconds is not None:
        snapped = round_nearest_30m(ts=started_at + timedelta(seconds=seeded_duration_seconds))
        # Ensure sub-15m seeded durations still advance at least to the next 30-minute boundary.
        if snapped <= started_at:
            snapped = floor_30m(ts=started_at) + SHIFT_STEP
        return min(max_end, snapped)

    fallback_end = min(max_end, round_nearest_30m(ts=started_at + MIN_AUTO_SHIFT_DURATION))
    if started_at not in availability:
        return fallback_end

    for atomic in availability:
        if atomic.lower <= started_at < atomic.upper:
            avail_end = min(max_end, floor_30m(ts=atomic.upper))
            if avail_end > started_at:
                return avail_end
            break
    return fallback_end


async def _resolve_accepted_seed_shifts(
    *,
    ctx: RotationActionContext,
    rotation: Rotation,
    other_running_server_shifts: Sequence[RotationShift],
    started_at: datetime,
    horizon_end_utc: datetime,
) -> tuple[tuple[EngineShift, ...], tuple[SkippedSeedWarning, ...], set[UUID]]:
    """Validates pre-start slot seeds at `started_at` and materializes accepted `MANUAL` shifts."""
    seeded_slots: list[tuple[RotationTeam, RotationSlot]] = sorted(
        ((team, slot) for team in rotation.teams for slot in team.slots if slot.seeded_user_id is not None),
        key=lambda pair: (pair[0].sort_order, pair[1].sort_order, pair[1].id),
    )
    if not seeded_slots:
        return (), (), set()

    seeded_user_ids = tuple(
        dict.fromkeys(slot.seeded_user_id for _, slot in seeded_slots if slot.seeded_user_id is not None)
    )
    probe_end_utc = horizon_end_utc + SHIFT_STEP

    # Phase 1: Batch-load timeouts, blocked roles, prerequisites, and availability for seeded users.
    active_timeouts, server_config, prereqs, projected_avail = await asyncio.gather(
        get_cached_server_timeouts(server_id=ctx.guild_id, curr_time=started_at),
        get_cached_server_config(server_id=ctx.guild_id),
        evaluate_rotation_prerequisites(user_ids=seeded_user_ids, curr_time=started_at),
        resolve_users_availability_in_utc(
            user_ids=seeded_user_ids,
            window_start_utc=started_at,
            window_end_utc=probe_end_utc,
        ),
    )

    permanent_member_ids = {
        member.user_id for member in rotation.party.members if member.membership_type == PartyMembershipType.PERMANENT
    }
    guild = ctx.resolve_guild()
    is_guild_chunked = guild is not None and guild.chunked is True
    blocked_role_ids = server_config.blocked_role_ids

    # Track both cross-rotation shifts and earlier accepted seeds in this start call to prevent overlaps.
    busy_by_user: dict[int, list[tuple[datetime, datetime]]] = {}
    for shift in other_running_server_shifts:
        busy_by_user.setdefault(shift.user_id, []).append((shift.start_utc, shift.end_utc))

    # Floor (started_at + 18h) onto the 30-minute grid so mid-block starts never exceed the 18h DB constraint.
    max_seed_end = floor_30m(ts=started_at + MAX_SHIFT_DURATION)
    max_end = min(horizon_end_utc, max_seed_end)
    immediate_end = started_at + SHIFT_STEP

    accepted_shifts: list[EngineShift] = []
    warnings: list[SkippedSeedWarning] = []
    accepted_slot_ids: set[UUID] = set()

    # Phase 2: Validate each seeded slot in deterministic order, skipping or trimming on conflicts.
    for team, slot in seeded_slots:
        uid = slot.seeded_user_id
        if uid is None:
            continue

        if uid not in permanent_member_ids:
            warnings.append(
                SkippedSeedWarning(
                    team_name=team.name,
                    slot_name=slot.name,
                    user_id=uid,
                    reason="not_member",
                )
            )
            continue

        discord_member = guild.get_member(uid) if guild is not None else None
        if is_guild_chunked and discord_member is None:
            warnings.append(
                SkippedSeedWarning(
                    team_name=team.name,
                    slot_name=slot.name,
                    user_id=uid,
                    reason="departed",
                )
            )
            continue

        if uid in active_timeouts or (
            blocked_role_ids
            and discord_member is not None
            and is_role_blocked(user=discord_member, blocked_role_ids=blocked_role_ids)
        ):
            warnings.append(
                SkippedSeedWarning(
                    team_name=team.name,
                    slot_name=slot.name,
                    user_id=uid,
                    reason="restricted",
                )
            )
            continue

        prereq_check = prereqs.get(uid)
        if prereq_check is None or not prereq_check.is_eligible:
            warnings.append(
                SkippedSeedWarning(
                    team_name=team.name,
                    slot_name=slot.name,
                    user_id=uid,
                    reason="prerequisites_not_met",
                    missing_prerequisites=prereq_check.missing if prereq_check is not None else (),
                )
            )
            continue

        user_busy = busy_by_user.get(uid, ())
        if any(b_start < immediate_end and b_end > started_at for b_start, b_end in user_busy):
            warnings.append(
                SkippedSeedWarning(
                    team_name=team.name,
                    slot_name=slot.name,
                    user_id=uid,
                    reason="already_booked",
                )
            )
            continue

        avail_interval = portion.empty()
        if slot.seeded_duration_seconds is None:
            raw_intervals = projected_avail.intervals_by_user.get(uid, ())
            avail_interval = intervals_to_portion(
                intervals=[(interval.start_utc, interval.end_utc) for interval in raw_intervals],
            )
        desired_end = _compute_seed_desired_end(
            started_at=started_at,
            max_end=max_end,
            seeded_duration_seconds=slot.seeded_duration_seconds,
            availability=avail_interval,
        )

        # Trim desired_end down to any future server-wide booking starting >= started_at + 30m.
        conflict_starts = [b_start for b_start, _ in user_busy if immediate_end <= b_start < desired_end]
        seed_end = min(conflict_starts) if conflict_starts else desired_end

        accepted_shifts.append(
            EngineShift(
                shift_id=None,
                slot_id=slot.id,
                user_id=uid,
                start_utc=started_at,
                end_utc=seed_end,
                source=RotationShiftSource.MANUAL,
                checkin_status=RotationCheckinStatus.NOT_REQUIRED,
            )
        )
        busy_by_user.setdefault(uid, []).append((started_at, seed_end))
        accepted_slot_ids.add(slot.id)

    return tuple(accepted_shifts), tuple(warnings), accepted_slot_ids


def _build_initial_slot_assignments(
    *,
    rotation: Rotation,
    started_at: datetime,
    inserted_shifts: Sequence[RotationShift],
    accepted_seed_slot_ids: set[UUID],
) -> tuple[InitialSlotAssignment, ...]:
    """Builds ordered per-slot start summaries (active T-0, imminent `< 10m`, or `OPEN`)."""
    shifts_by_slot: dict[UUID, list[RotationShift]] = {}
    for shift in inserted_shifts:
        shifts_by_slot.setdefault(shift.slot_id, []).append(shift)
    for slot_shifts in shifts_by_slot.values():
        slot_shifts.sort(key=lambda shift: shift.start_utc)

    imminent_cutoff = started_at + START_IMMINENT_WINDOW
    assignments: list[InitialSlotAssignment] = []

    for team in sorted(rotation.teams, key=lambda item: item.sort_order):
        for slot in sorted(team.slots, key=lambda item: item.sort_order):
            slot_shifts = shifts_by_slot.get(slot.id, ())
            active_shift = next(
                (shift for shift in slot_shifts if shift.start_utc <= started_at < shift.end_utc),
                None,
            )
            if active_shift is not None:
                assignments.append(
                    InitialSlotAssignment(
                        team_id=team.id,
                        team_name=team.name,
                        team_sort_order=team.sort_order,
                        slot_id=slot.id,
                        slot_name=slot.name,
                        slot_sort_order=slot.sort_order,
                        user_id=active_shift.user_id,
                        start_utc=active_shift.start_utc,
                        end_utc=active_shift.end_utc,
                        is_imminent=False,
                        was_seeded=slot.id in accepted_seed_slot_ids,
                    )
                )
                continue

            imminent_shift = next(
                (shift for shift in slot_shifts if started_at < shift.start_utc < imminent_cutoff),
                None,
            )
            if imminent_shift is not None:
                assignments.append(
                    InitialSlotAssignment(
                        team_id=team.id,
                        team_name=team.name,
                        team_sort_order=team.sort_order,
                        slot_id=slot.id,
                        slot_name=slot.name,
                        slot_sort_order=slot.sort_order,
                        user_id=imminent_shift.user_id,
                        start_utc=imminent_shift.start_utc,
                        end_utc=imminent_shift.end_utc,
                        is_imminent=True,
                        was_seeded=False,
                    )
                )
                continue

            assignments.append(
                InitialSlotAssignment(
                    team_id=team.id,
                    team_name=team.name,
                    team_sort_order=team.sort_order,
                    slot_id=slot.id,
                    slot_name=slot.name,
                    slot_sort_order=slot.sort_order,
                )
            )

    return tuple(assignments)


def is_unreachable_channel_error(*, exc: BaseException) -> bool:
    """Returns True when `exc` indicates a Discord channel or thread is deleted, inaccessible, or locked."""
    if not isinstance(exc, discord.HTTPException):
        return False
    return exc.code in UNREACHABLE_CHANNEL_ERROR_CODES


async def recompute_running_rotation_locked(
    *,
    ctx: RotationActionContext,
    rotation_id: UUID,
    now_utc: datetime,
    recompute_start_utc: datetime | None = None,
    extend_horizon_end_utc: datetime | None = None,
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
        )

    # Phase 2: Filter eligible roster members in memory and batch-load availability/character/rank snapshots.
    candidates = await _load_engine_candidates(
        ctx=ctx,
        members=snapshot.rotation.party.members,
        window_start_utc=resolved_now,
        probe_end_utc=target_horizon + SHIFT_STEP,
        opt_outs=snapshot.opt_outs,
        now_utc=resolved_now,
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
            slots=_build_engine_slots(rotation=snapshot.rotation),
            candidates=candidates,
            rotation_shifts=_build_engine_shifts(shifts=scoped_rotation_shifts),
            other_server_shifts=_build_external_busy_spans(shifts=snapshot.other_running_server_shifts),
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
            new_shifts=_to_shift_writes(shifts=plan.new_shifts),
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
    )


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


async def start_server_rotation(
    *,
    ctx: GuildContext,
    actor: discord.User | discord.Member,
    rotation: RotationRef,
) -> StartRotationOutcome:
    """Starts a stopped rotation, consumes pre-start seeds, and materializes the 24-hour schedule."""
    rotation_ctx = to_rotation_ctx(ctx=ctx)

    async with rotation_ctx.locks.acquire(rotation_ctx.guild_id):
        # Phase 1: Validate authorization, stopped lifecycle state, slot count, and bound channel.
        loaded = await load_rotation(ctx=rotation_ctx, rotation=rotation, action="start")
        await ensure_rotation_leader_or_admin(ctx=rotation_ctx, rotation=loaded, actor=actor, action="start")
        if loaded.status is not RotationStatus.STOPPED:
            raise RotationError.already_running(alias=loaded.party.alias)
        if not loaded.teams:
            raise RotationError.no_teams_configured(alias=loaded.party.alias)
        if not any(team.slots for team in loaded.teams):
            raise RotationError.no_slots_configured(alias=loaded.party.alias)

        await resolve_rotation_channel(ctx=rotation_ctx, channel_id=loaded.party.channel_id)

        started_at = resolve_now(curr_time=rotation_ctx.curr_time)
        horizon_end_utc = compute_horizon_end_utc(now_utc=started_at)
        probe_end_utc = horizon_end_utc + SHIFT_STEP

        # Phase 2: Load 7-day history, cross-rotation shifts, opt-outs, and candidate availability.
        snapshot = await get_rotation_scheduling_snapshot(
            rotation_id=loaded.id,
            server_id=rotation_ctx.guild_id,
            window_start_utc=started_at,
            window_end_utc=horizon_end_utc,
            history_start_utc=started_at - FAIRNESS_WINDOW,
            probe_end_utc=probe_end_utc,
        )
        if snapshot is None:
            raise_rotation_not_found(rotation=rotation, alias=loaded.party.alias)
        if snapshot.rotation.status is not RotationStatus.STOPPED:
            raise RotationError.already_running(alias=snapshot.rotation.party.alias)

        # Phase 3: Consume/validate slot seeds, load candidates, and solve the initial 24-hour schedule.
        accepted_seed_shifts, skipped_seeds, accepted_seed_slot_ids = await _resolve_accepted_seed_shifts(
            ctx=rotation_ctx,
            rotation=snapshot.rotation,
            other_running_server_shifts=snapshot.other_running_server_shifts,
            started_at=started_at,
            horizon_end_utc=horizon_end_utc,
        )
        candidates = await _load_engine_candidates(
            ctx=rotation_ctx,
            members=snapshot.rotation.party.members,
            window_start_utc=started_at,
            probe_end_utc=probe_end_utc,
            opt_outs=snapshot.opt_outs,
            now_utc=started_at,
        )
        historical_shifts = tuple(shift for shift in snapshot.rotation_shifts if shift.start_utc < started_at)
        plan = compute_rotation_schedule(
            request=SchedulingRequest(
                now_utc=started_at,
                window_start_utc=started_at,
                recompute_start_utc=started_at,
                horizon_end_utc=horizon_end_utc,
                is_initial_start=True,
                slots=_build_engine_slots(rotation=snapshot.rotation),
                candidates=candidates,
                rotation_shifts=(*_build_engine_shifts(shifts=historical_shifts), *accepted_seed_shifts),
                other_server_shifts=_build_external_busy_spans(shifts=snapshot.other_running_server_shifts),
            )
        )

        # Phase 4: Atomically transition status to RUNNING, clear seeds, and insert seed + auto shifts.
        all_shift_writes = (*_to_shift_writes(shifts=accepted_seed_shifts), *_to_shift_writes(shifts=plan.new_shifts))
        try:
            start_result = await start_rotation_schedule(
                rotation_id=snapshot.rotation.id,
                server_id=rotation_ctx.guild_id,
                started_at=started_at,
                horizon_end_utc=horizon_end_utc,
                new_shifts=all_shift_writes,
            )
        except RotationStatusConflictError as exc:
            raise RotationError.already_running(alias=snapshot.rotation.party.alias) from exc
        except RotationNoSlotsError as exc:
            raise RotationError.no_slots_configured(alias=snapshot.rotation.party.alias) from exc
        if start_result is None:
            raise_rotation_not_found(rotation=rotation, alias=snapshot.rotation.party.alias)

        initial_assignments = _build_initial_slot_assignments(
            rotation=start_result.rotation,
            started_at=started_at,
            inserted_shifts=start_result.inserted_shifts,
            accepted_seed_slot_ids=accepted_seed_slot_ids,
        )
        mention_user_ids = tuple(
            dict.fromkeys(assignment.user_id for assignment in initial_assignments if assignment.user_id is not None)
        )

    # Phase 5: Resolve Discord display names outside the server lock and record start telemetry.
    user_ids_for_names = tuple(
        dict.fromkeys(
            [
                *mention_user_ids,
                *(warning.user_id for warning in skipped_seeds),
            ]
        )
    )
    display_names = (
        await resolve_display_names(
            guild=rotation_ctx.resolve_guild(),
            bot=rotation_ctx.bot,
            user_ids=user_ids_for_names,
        )
        if user_ids_for_names
        else {}
    )

    increment_metric(
        server_id=rotation_ctx.guild_id,
        metric_key=MetricName.ROTATION_STARTED,
        user_type=resolve_metric_user_type(guild_id=rotation_ctx.guild_id, user=actor),
    )
    return StartRotationOutcome(
        rotation=start_result.rotation,
        started_at=started_at,
        horizon_end_utc=horizon_end_utc,
        initial_assignments=initial_assignments,
        mention_user_ids=mention_user_ids,
        skipped_seeds=skipped_seeds,
        display_names=display_names,
    )


async def stop_server_rotation(
    *,
    ctx: GuildContext,
    actor: discord.User | discord.Member,
    rotation: RotationRef,
) -> StopRotationOutcome:
    """Stops a running rotation, truncating active shifts and deleting future schedule state."""
    rotation_ctx = to_rotation_ctx(ctx=ctx)

    async with rotation_ctx.locks.acquire(rotation_ctx.guild_id):
        loaded = await load_rotation(ctx=rotation_ctx, rotation=rotation, action="stop")
        await ensure_rotation_leader_or_admin(ctx=rotation_ctx, rotation=loaded, actor=actor, action="stop")
        if loaded.status is not RotationStatus.RUNNING:
            raise RotationError.already_stopped(alias=loaded.party.alias)

        stopped_at = resolve_now(curr_time=rotation_ctx.curr_time)
        try:
            stop_result = await stop_rotation_schedule(
                rotation_id=loaded.id,
                server_id=rotation_ctx.guild_id,
                curr_time=stopped_at,
                allow_already_stopped=False,
            )
        except RotationStatusConflictError as exc:
            raise RotationError.already_stopped(alias=loaded.party.alias) from exc
        if stop_result is None:
            raise_rotation_not_found(rotation=rotation, alias=loaded.party.alias)

    increment_metric(
        server_id=rotation_ctx.guild_id,
        metric_key=MetricName.ROTATION_STOPPED,
        user_type=resolve_metric_user_type(guild_id=rotation_ctx.guild_id, user=actor),
    )
    return StopRotationOutcome(
        rotation=stop_result.rotation,
        stopped_at=stopped_at,
        truncated_shift_count=stop_result.truncated_shift_count,
        deleted_future_shift_count=stop_result.deleted_future_shift_count,
        cancelled_fill_request_count=len(stop_result.cancelled_fill_request_ids),
        deleted_opt_out_count=stop_result.deleted_opt_out_count,
        previous_sticky_message_id=stop_result.previous_sticky_message_id,
    )


async def auto_stop_unreachable_rotation(
    *,
    ctx: GuildContext,
    rotation_id: UUID,
    reason: str,
) -> AutoStopRotationOutcome:
    """Idempotently stops a running rotation when its bound Discord channel is deleted or unreachable."""
    rotation_ctx = to_rotation_ctx(ctx=ctx)

    async with rotation_ctx.locks.acquire(rotation_ctx.guild_id):
        stopped_at = resolve_now(curr_time=rotation_ctx.curr_time)
        stop_result = await stop_rotation_schedule(
            rotation_id=rotation_id,
            server_id=rotation_ctx.guild_id,
            curr_time=stopped_at,
            allow_already_stopped=True,
        )

    if stop_result is None or not stop_result.was_running:
        return AutoStopRotationOutcome(
            stopped=False,
            rotation_id=stop_result.rotation.id if stop_result is not None else rotation_id,
            alias=stop_result.rotation.party.alias if stop_result is not None else None,
            channel_id=stop_result.rotation.party.channel_id if stop_result is not None else None,
        )

    logger.warning(
        "Auto-stopped running rotation %s (alias=%r, server_id=%s, channel_id=%s) "
        "because channel became unreachable: %s "
        "(truncated_shifts=%d, deleted_future_shifts=%d, cancelled_fills=%d, deleted_opt_outs=%d)",
        stop_result.rotation.id,
        stop_result.rotation.party.alias,
        rotation_ctx.guild_id,
        stop_result.rotation.party.channel_id,
        reason,
        stop_result.truncated_shift_count,
        stop_result.deleted_future_shift_count,
        len(stop_result.cancelled_fill_request_ids),
        stop_result.deleted_opt_out_count,
    )
    increment_metric(
        server_id=rotation_ctx.guild_id,
        metric_key=MetricName.ROTATION_AUTO_STOPPED,
        user_type=MetricUserType.SYSTEM,
    )
    return AutoStopRotationOutcome(
        stopped=True,
        rotation_id=stop_result.rotation.id,
        alias=stop_result.rotation.party.alias,
        channel_id=stop_result.rotation.party.channel_id,
    )
