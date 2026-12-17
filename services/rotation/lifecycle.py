"""Rotation start, stop, and unreachable-channel auto-stop lifecycle services."""

import asyncio
import logging
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from uuid import UUID

import discord
import portion

from data.common.errors import RotationNoSlotsError, RotationStatusConflictError
from data.metrics.constants import MetricName, MetricUserType
from data.party.constants import PartyMembershipType
from data.rotation.constants import RotationCheckinStatus, RotationShiftSource, RotationStatus
from data.rotation.grid import (
    SHIFT_STEP,
    floor_30m,
    round_nearest_30m,
)
from data.rotation.models import Rotation, RotationShift, RotationSlot, RotationTeam
from data.rotation.mutations.scheduling import start_rotation_schedule, stop_rotation_schedule
from data.rotation.queries import get_rotation_scheduling_snapshot
from data.user_characters.models import UserCharacter
from data.user_characters.queries import get_first_user_characters
from services.availability.projection import resolve_users_availability_in_utc
from services.availability.types import ProjectedUsersAvailability
from services.common import resolve_now
from services.context import GuildContext
from services.metrics import resolve_metric_user_type
from services.rotation.engine import (
    FAIRNESS_WINDOW,
    MAX_SHIFT_DURATION,
    MIN_AUTO_SHIFT_DURATION,
    START_IMMINENT_WINDOW,
    EngineShift,
    SchedulingRequest,
    compute_rotation_schedule,
)
from services.rotation.errors import RotationError
from services.rotation.grid import (
    compute_horizon_end_utc,
    intervals_to_portion,
)
from services.rotation.prerequisites import (
    evaluate_rotation_prerequisites,
    evaluate_rotation_prerequisites_from_snapshots,
)
from services.rotation.rotations import (
    ensure_rotation_leader_or_admin,
    load_rotation,
    raise_rotation_not_found,
    to_rotation_ctx,
)
from services.rotation.scheduling import (
    ServerEligibilityState,
    build_engine_shifts,
    build_engine_slots,
    build_external_busy_spans,
    filter_eligible_roster_members,
    load_engine_candidates,
    load_server_eligibility_state,
    to_shift_writes,
)
from services.rotation.types import (
    AutoStopRotationOutcome,
    InitialSlotAssignment,
    RotationActionContext,
    RotationRef,
    SkippedSeedWarning,
    StartRotationOutcome,
    StopRotationOutcome,
)
from services.rotation.validation import UNREACHABLE_CHANNEL_ERROR_CODES, resolve_rotation_channel
from utils.metrics import increment_metric
from utils.user import resolve_display_names

logger = logging.getLogger(__name__)


def _validate_startable_rotation(*, rotation: Rotation) -> int:
    """Validates stopped status, configured teams/slots, and bound channel ID, returning `channel_id`."""
    if rotation.status is not RotationStatus.STOPPED:
        raise RotationError.already_running(alias=rotation.party.alias)
    if not rotation.teams:
        raise RotationError.no_teams_configured(alias=rotation.party.alias)
    if not any(team.slots for team in rotation.teams):
        raise RotationError.no_slots_configured(alias=rotation.party.alias)
    if rotation.party.channel_id is None:
        raise RotationError.channel_not_bound(channel_id=None, action="start")
    return rotation.party.channel_id


def _merge_projected_availability(
    *,
    first: ProjectedUsersAvailability,
    second: ProjectedUsersAvailability,
) -> ProjectedUsersAvailability:
    """Merges two disjoint `ProjectedUsersAvailability` results over the same UTC window."""
    return ProjectedUsersAvailability(
        window_start_utc=first.window_start_utc,
        window_end_utc=first.window_end_utc,
        intervals_by_user={**first.intervals_by_user, **second.intervals_by_user},
        updated_at_by_user={**first.updated_at_by_user, **second.updated_at_by_user},
        missing_timezone_user_ids=first.missing_timezone_user_ids | second.missing_timezone_user_ids,
        no_availability_user_ids=first.no_availability_user_ids | second.no_availability_user_ids,
        paused_user_ids=first.paused_user_ids | second.paused_user_ids,
        entries_by_user={**first.entries_by_user, **second.entries_by_user},
    )


async def _preload_start_availability_and_chars(
    *,
    eligible_user_ids: Sequence[int],
    seeded_user_ids: frozenset[int],
    window_start_utc: datetime,
    window_end_utc: datetime,
) -> tuple[ProjectedUsersAvailability | None, dict[int, UserCharacter] | None]:
    """Batch-loads start availability and first characters, scoping unbounded override reads to seeded users."""
    if not eligible_user_ids:
        return None, None

    # Partition eligible users so only seeded users load paused profiles and unbounded future overrides.
    seeded_eligible_ids = tuple(uid for uid in eligible_user_ids if uid in seeded_user_ids)
    non_seeded_eligible_ids = tuple(uid for uid in eligible_user_ids if uid not in seeded_user_ids)

    if non_seeded_eligible_ids and seeded_eligible_ids:
        non_seeded_avail, seeded_avail, first_chars = await asyncio.gather(
            resolve_users_availability_in_utc(
                user_ids=non_seeded_eligible_ids,
                window_start_utc=window_start_utc,
                window_end_utc=window_end_utc,
            ),
            resolve_users_availability_in_utc(
                user_ids=seeded_eligible_ids,
                window_start_utc=window_start_utc,
                window_end_utc=window_end_utc,
                include_paused=True,
                include_future_overrides=True,
            ),
            get_first_user_characters(user_ids=eligible_user_ids),
        )
        return _merge_projected_availability(first=non_seeded_avail, second=seeded_avail), first_chars

    if seeded_eligible_ids:
        preloaded_avail, first_chars = await asyncio.gather(
            resolve_users_availability_in_utc(
                user_ids=seeded_eligible_ids,
                window_start_utc=window_start_utc,
                window_end_utc=window_end_utc,
                include_paused=True,
                include_future_overrides=True,
            ),
            get_first_user_characters(user_ids=eligible_user_ids),
        )
        return preloaded_avail, first_chars

    preloaded_avail, first_chars = await asyncio.gather(
        resolve_users_availability_in_utc(
            user_ids=non_seeded_eligible_ids,
            window_start_utc=window_start_utc,
            window_end_utc=window_end_utc,
        ),
        get_first_user_characters(user_ids=eligible_user_ids),
    )
    return preloaded_avail, first_chars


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
    eligibility: ServerEligibilityState | None = None,
    preloaded_availability: ProjectedUsersAvailability | None = None,
    preloaded_first_chars: Mapping[int, UserCharacter] | None = None,
) -> tuple[tuple[EngineShift, ...], tuple[SkippedSeedWarning, ...], set[UUID]]:
    """Validates pre-start slot seeds at `started_at` and materializes accepted `MANUAL` shifts."""
    seeded_slots: list[tuple[RotationTeam, RotationSlot]] = sorted(
        ((team, slot) for team in rotation.teams for slot in team.slots if slot.seeded_user_id is not None),
        key=lambda pair: (pair[0].sort_order, pair[1].sort_order, pair[1].id),
    )
    if not seeded_slots:
        return (), (), set()

    permanent_member_ids = {
        member.user_id for member in rotation.party.members if member.membership_type == PartyMembershipType.PERMANENT
    }
    state = eligibility if eligibility is not None else await load_server_eligibility_state(ctx=ctx, now_utc=started_at)

    # Phase 1: Pre-filter roster/guild/restriction eligibility before querying prerequisites or availability.
    prereq_user_ids: list[int] = []
    unbounded_avail_user_ids: list[int] = []
    preloaded_avail_map = preloaded_availability.intervals_by_user if preloaded_availability is not None else {}
    for _, slot in seeded_slots:
        uid = slot.seeded_user_id
        if uid is None or uid not in permanent_member_ids:
            continue
        if state.check_restriction(user_id=uid) is not None:
            continue
        prereq_user_ids.append(uid)
        # Only query availability for unbounded seeds whose intervals are not already preloaded.
        if slot.seeded_duration_seconds is None and uid not in preloaded_avail_map:
            unbounded_avail_user_ids.append(uid)

    deduped_prereq_ids = tuple(dict.fromkeys(prereq_user_ids))
    deduped_unbounded_ids = tuple(dict.fromkeys(unbounded_avail_user_ids))
    probe_end_utc = horizon_end_utc + SHIFT_STEP

    # Evaluate prerequisites directly from preloaded snapshots when available to avoid duplicate DB reads.
    can_reuse_prereq_snapshots = (
        preloaded_availability is not None
        and preloaded_first_chars is not None
        and bool(preloaded_availability.entries_by_user)
    )
    if can_reuse_prereq_snapshots:
        assert preloaded_availability is not None
        assert preloaded_first_chars is not None
        covered_prereq_ids = tuple(uid for uid in deduped_prereq_ids if uid in preloaded_availability.entries_by_user)
        missing_prereq_ids = tuple(
            uid for uid in deduped_prereq_ids if uid not in preloaded_availability.entries_by_user
        )
        prereqs = (
            evaluate_rotation_prerequisites_from_snapshots(
                user_ids=covered_prereq_ids,
                entries_by_user=preloaded_availability.entries_by_user,
                first_chars=preloaded_first_chars,
                curr_time=started_at,
            )
            if covered_prereq_ids
            else {}
        )
    else:
        missing_prereq_ids = deduped_prereq_ids
        prereqs = {}

    if missing_prereq_ids and deduped_unbounded_ids:
        fetched_prereqs, fetched_avail = await asyncio.gather(
            evaluate_rotation_prerequisites(user_ids=missing_prereq_ids, curr_time=started_at),
            resolve_users_availability_in_utc(
                user_ids=deduped_unbounded_ids,
                window_start_utc=started_at,
                window_end_utc=probe_end_utc,
            ),
        )
        prereqs.update(fetched_prereqs)
        extra_avail_map = fetched_avail.intervals_by_user
    elif missing_prereq_ids:
        prereqs.update(await evaluate_rotation_prerequisites(user_ids=missing_prereq_ids, curr_time=started_at))
        extra_avail_map = {}
    elif deduped_unbounded_ids:
        fetched_avail = await resolve_users_availability_in_utc(
            user_ids=deduped_unbounded_ids,
            window_start_utc=started_at,
            window_end_utc=probe_end_utc,
        )
        extra_avail_map = fetched_avail.intervals_by_user
    else:
        extra_avail_map = {}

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

        restriction_reason = state.check_restriction(user_id=uid)
        if restriction_reason is not None:
            warnings.append(
                SkippedSeedWarning(
                    team_name=team.name,
                    slot_name=slot.name,
                    user_id=uid,
                    reason=restriction_reason,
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
            raw_intervals = preloaded_avail_map.get(uid) or extra_avail_map.get(uid, ())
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

    for team in sorted(rotation.teams, key=lambda item: (item.sort_order, item.id)):
        for slot in sorted(team.slots, key=lambda item: (item.sort_order, item.id)):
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


async def start_server_rotation(
    *,
    ctx: GuildContext,
    actor: discord.User | discord.Member,
    rotation: RotationRef,
) -> StartRotationOutcome:
    """Starts a stopped rotation, consumes pre-start seeds, and materializes the 24-hour schedule."""
    rotation_ctx = to_rotation_ctx(ctx=ctx)

    # Phase 1: Validate authorization, start preconditions, and channel reachability before locking
    # so any Discord REST fallback for uncached/archived threads never blocks other guild operations.
    loaded = await load_rotation(ctx=rotation_ctx, rotation=rotation, action="start")
    await ensure_rotation_leader_or_admin(ctx=rotation_ctx, rotation=loaded, actor=actor, action="start")
    validated_channel_id = _validate_startable_rotation(rotation=loaded)
    await resolve_rotation_channel(ctx=rotation_ctx, channel_id=validated_channel_id)

    # Phase 2-4: Serialize DB snapshot, schedule solving, and RUNNING transition under the per-server lock.
    while True:
        next_channel_id: int | None = None
        async with rotation_ctx.locks.acquire(rotation_ctx.guild_id):
            started_at = resolve_now(curr_time=rotation_ctx.curr_time)
            horizon_end_utc = compute_horizon_end_utc(now_utc=started_at)
            probe_end_utc = horizon_end_utc + SHIFT_STEP

            # Phase 2: Load 7-day history, cross-rotation shifts, opt-outs, and re-verify preconditions.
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

            # Re-check permissions, lifecycle state, and bound channel inside the lock against concurrent edits.
            await ensure_rotation_leader_or_admin(
                ctx=rotation_ctx,
                rotation=snapshot.rotation,
                actor=actor,
                action="start",
            )
            current_channel_id = _validate_startable_rotation(rotation=snapshot.rotation)
            if current_channel_id != validated_channel_id:
                next_channel_id = current_channel_id
            else:
                # Phase 3: Load eligibility and availability once, consume seeds, and solve the 24h schedule.
                eligibility = await load_server_eligibility_state(ctx=rotation_ctx, now_utc=started_at)
                eligible_members = await filter_eligible_roster_members(
                    ctx=rotation_ctx,
                    members=snapshot.rotation.party.members,
                    now_utc=started_at,
                    eligibility=eligibility,
                )
                eligible_user_ids = tuple(dict.fromkeys(member.user_id for member in eligible_members))
                seeded_user_ids = frozenset(
                    slot.seeded_user_id
                    for team in snapshot.rotation.teams
                    for slot in team.slots
                    if slot.seeded_user_id is not None
                )
                preloaded_avail, preloaded_first_chars = await _preload_start_availability_and_chars(
                    eligible_user_ids=eligible_user_ids,
                    seeded_user_ids=seeded_user_ids,
                    window_start_utc=started_at,
                    window_end_utc=probe_end_utc,
                )

                accepted_seed_shifts, skipped_seeds, accepted_seed_slot_ids = await _resolve_accepted_seed_shifts(
                    ctx=rotation_ctx,
                    rotation=snapshot.rotation,
                    other_running_server_shifts=snapshot.other_running_server_shifts,
                    started_at=started_at,
                    horizon_end_utc=horizon_end_utc,
                    eligibility=eligibility,
                    preloaded_availability=preloaded_avail,
                    preloaded_first_chars=preloaded_first_chars,
                )
                candidates = await load_engine_candidates(
                    ctx=rotation_ctx,
                    members=eligible_members,
                    window_start_utc=started_at,
                    probe_end_utc=probe_end_utc,
                    opt_outs=snapshot.opt_outs,
                    now_utc=started_at,
                    eligibility=eligibility,
                    preloaded_availability=preloaded_avail,
                    preloaded_first_chars=preloaded_first_chars,
                )
                historical_shifts = tuple(shift for shift in snapshot.rotation_shifts if shift.start_utc < started_at)
                plan = compute_rotation_schedule(
                    request=SchedulingRequest(
                        now_utc=started_at,
                        window_start_utc=started_at,
                        recompute_start_utc=started_at,
                        horizon_end_utc=horizon_end_utc,
                        is_initial_start=True,
                        slots=build_engine_slots(rotation=snapshot.rotation),
                        candidates=candidates,
                        rotation_shifts=(*build_engine_shifts(shifts=historical_shifts), *accepted_seed_shifts),
                        other_server_shifts=build_external_busy_spans(shifts=snapshot.other_running_server_shifts),
                    )
                )

                # Phase 4: Atomically transition status to RUNNING, clear seeds, and insert seed + auto shifts.
                all_shift_writes = (
                    *to_shift_writes(shifts=accepted_seed_shifts),
                    *to_shift_writes(shifts=plan.new_shifts),
                )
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
                    dict.fromkeys(
                        assignment.user_id for assignment in initial_assignments if assignment.user_id is not None
                    )
                )

        # Exit once the start committed; otherwise resolve the moved channel unlocked and retry.
        if next_channel_id is None:
            break
        await resolve_rotation_channel(ctx=rotation_ctx, channel_id=next_channel_id)
        validated_channel_id = next_channel_id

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
