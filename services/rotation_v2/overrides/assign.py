"""Running-state slot assignment leader override service for rotation v2."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Final
from uuid import UUID

from data.common.validators import ensure_utc_datetime, validate_positive_snowflake
from data.rotation_v2.constants import (
    RotationBlockSource,
    RotationBlockState,
    RotationCheckinStatus,
    RotationFillStatus,
    RotationPlaytimeEndReason,
    RotationStatus,
    RotationWakeKind,
)
from data.rotation_v2.errors import (
    RotationBlockConflictError,
    RotationExclusivityConflictKind,
    RotationPlaytimeSessionConflictError,
)
from data.rotation_v2.grid import BLOCK_STEP, floor_30m
from data.rotation_v2.protocols import RotationUnitOfWork, RotationUnitOfWorkFactory
from data.rotation_v2.types import (
    RotationBlockRecord,
    RotationFillRequestRecord,
    RotationPlaytimeSessionRecord,
    RotationRecord,
    RotationSlotRecord,
    RotationTeamRecord,
)
from data.rotation_v2.uow import run_uow_with_retry
from data.rotation_v2.validators import (
    CloseFillRequestInput,
    DeleteOptOutsInput,
    GetBlocksInput,
    ResolveCheckinInput,
    RotationBlockWrite,
    UpsertBlocksInput,
)
from services.rotation_v2.common import (
    RotationActor,
    RotationRef,
    SlotRef,
    TeamRef,
    build_get_rotation_input,
    ensure_leader_or_admin_in_uow,
    ensure_user_in_roster_in_uow,
    resolve_rotation_in_uow,
    resolve_slot_from_lists,
    run_uow_with_post_commit_effects,
)
from services.rotation_v2.constants import (
    CHECKIN_LEAD_MINUTES,
    MAX_SHIFT_BLOCKS,
    MAX_SHIFT_DURATION_HOURS,
)
from services.rotation_v2.effects import (
    EffectDispatchResult,
    NonChannelPostCommitEffect,
    RotationEffectDispatcher,
    SchedulerWakeEffect,
    StickyBoardEffect,
    merge_post_commit_effects,
)
from services.rotation_v2.eligibility import (
    LoadedSchedulingCandidates,
    SchedulingCandidateLoaderProtocol,
    ServerMembershipSnapshot,
    load_member_eligibility,
    validate_membership_server,
)
from services.rotation_v2.errors import RotationV2ServiceError
from services.rotation_v2.fills import OpenedFillRequest, open_imminent_open_fills_in_uow
from services.rotation_v2.grid import (
    compute_auto_schedule_start_utc,
    compute_lookback_start_utc,
    count_following_stint_blocks,
    count_preceding_stint_blocks,
    iter_30m_blocks,
    resolve_utc_now,
)
from services.rotation_v2.overrides.common import (
    DisplacedShiftSpan,
    group_block_spans,
    has_open_imminent_block,
    load_actor_timezone_if_needed,
)
from services.rotation_v2.playtime import (
    close_playtime_session_in_uow,
    start_playtime_session_in_uow,
)
from services.rotation_v2.scheduling import (
    RotationPreloadInputs,
    load_preloaded_candidates,
    read_preload_inputs_in_uow,
)
from services.rotation_v2.shift_helpers import (
    close_stale_session_at_continuity_end_in_uow,
    find_earliest_stint_end,
    parse_rotation_when,
    parse_shift_duration_blocks,
    resolve_conflict_alias_in_uow,
    revert_returning_tail_to_unconfirmed_in_uow,
    scoped_preload_candidates,
)
from services.rotation_v2.vacate import reconcile_partial_holder_fills_in_uow

_CHECKIN_LEAD_DELTA: Final[timedelta] = timedelta(minutes=CHECKIN_LEAD_MINUTES)


@dataclass(frozen=True, slots=True)
class AssignSlotResult:
    """Outcome of manually assigning a roster member to a running rotation slot."""

    rotation: RotationRecord
    team: RotationTeamRecord
    slot: RotationSlotRecord
    assigned_user_id: int
    start_utc: datetime
    end_utc: datetime
    block_count: int
    is_immediate: bool
    is_imminent: bool
    starts_new_stint: bool
    written_blocks: tuple[RotationBlockRecord, ...]
    displaced_blocks: tuple[RotationBlockRecord, ...] = ()
    displaced_spans: tuple[DisplacedShiftSpan, ...] = ()
    closed_sessions: tuple[RotationPlaytimeSessionRecord, ...] = ()
    started_session: RotationPlaytimeSessionRecord | None = None
    deferred_playtime_conflict: bool = False
    cancelled_checkin_ids: tuple[UUID, ...] = ()
    cancelled_checkin_message_ids: tuple[int, ...] = ()
    closed_fill_ids: tuple[UUID, ...] = ()
    closed_fill_message_ids: tuple[int, ...] = ()
    opened_fills: tuple[OpenedFillRequest, ...] = ()
    reverted_tail_blocks: tuple[RotationBlockRecord, ...] = ()
    effect_result: EffectDispatchResult | None = None


def _has_imminent_open_or_cover_block(
    *,
    slot_map: Mapping[datetime, RotationBlockRecord],
    current_block: datetime,
    imminent_end: datetime,
) -> bool:
    """Returns True when any block inside `[current_block, imminent_end)` is OPEN or NEEDS_COVER."""
    if imminent_end <= current_block:
        return False
    for tick in iter_30m_blocks(start_utc=current_block, end_utc=imminent_end):
        block = slot_map.get(tick)
        if block is None or block.state is RotationBlockState.NEEDS_COVER:
            return True
    return False


async def _resolve_assign_conflict_error_in_uow(
    *,
    uow: RotationUnitOfWork,
    server_id: int,
    locked_rotation: RotationRecord,
    teams_by_id: Mapping[UUID, RotationTeamRecord],
    slots_by_id: Mapping[UUID, RotationSlotRecord],
    user_id: int,
    conflict_rotation_id: UUID | None,
    conflict_slot_id: UUID | None,
    block_start_utc: datetime,
) -> RotationV2ServiceError:
    """Builds `ASSIGN_USER_CONFLICT` with rotation/team/slot context for precheck or race conflicts."""
    conflict_alias: str | None = None
    conflict_slot_name: str | None = None
    conflict_team_name: str | None = None

    if conflict_rotation_id == locked_rotation.id:
        conflict_alias = locked_rotation.alias
        conflict_slot = slots_by_id.get(conflict_slot_id) if conflict_slot_id is not None else None
        if conflict_slot is not None:
            conflict_slot_name = conflict_slot.name
            conflict_team = teams_by_id.get(conflict_slot.team_id)
            conflict_team_name = conflict_team.name if conflict_team is not None else None
    elif conflict_rotation_id is not None:
        conflict_alias = await resolve_conflict_alias_in_uow(
            uow=uow,
            server_id=server_id,
            locked_rotation=locked_rotation,
            conflict_rotation_id=conflict_rotation_id,
        )
        if conflict_slot_id is not None:
            other_slot = await uow.structure.get_slot(
                server_id=server_id,
                rotation_id=conflict_rotation_id,
                slot_id=conflict_slot_id,
            )
            if other_slot is not None:
                conflict_slot_name = other_slot.name
                other_teams = await uow.structure.list_teams(
                    server_id=server_id,
                    rotation_id=conflict_rotation_id,
                )
                matched_team = next((team for team in other_teams if team.id == other_slot.team_id), None)
                conflict_team_name = matched_team.name if matched_team is not None else None

    return RotationV2ServiceError.assign_user_conflict(
        user_id=user_id,
        start_utc=ensure_utc_datetime(block_start_utc),
        conflict_rotation_id=conflict_rotation_id,
        conflict_alias=conflict_alias,
        conflict_slot_id=conflict_slot_id,
        conflict_slot_name=conflict_slot_name,
        conflict_team_name=conflict_team_name,
        alias=locked_rotation.alias,
    )


async def _close_sessions_for_immediate_assign_in_uow(
    *,
    uow: RotationUnitOfWork,
    server_id: int,
    rotation_id: UUID,
    target_slot_id: UUID,
    user_id: int,
    starts_new_stint: bool,
    slot_map: Mapping[datetime, RotationBlockRecord],
    lookback_start: datetime,
    current_block: datetime,
    now_utc: datetime,
) -> tuple[list[RotationPlaytimeSessionRecord], bool]:
    """Closes conflicting or overwritten playtime sessions before upserting immediate blocks."""
    closed_sessions: list[RotationPlaytimeSessionRecord] = []
    retained_session = False
    existing_curr = slot_map.get(current_block)
    active_sessions = await uow.playtime.list_active_for_rotation(rotation_id=rotation_id)
    for session in active_sessions:
        if session.slot_id == target_slot_id:
            if (
                session.user_id == user_id
                and existing_curr is not None
                and existing_curr.user_id == user_id
                and existing_curr.state is not RotationBlockState.UNCONFIRMED
                and not starts_new_stint
            ):
                # Same active holder keeps their running session without splitting it.
                retained_session = True
            elif (
                existing_curr is not None
                and existing_curr.user_id == session.user_id
                and existing_curr.state is not RotationBlockState.UNCONFIRMED
            ):
                closed_sessions.append(
                    await close_playtime_session_in_uow(
                        uow=uow,
                        session=session,
                        ended_at=now_utc,
                        end_reason=RotationPlaytimeEndReason.OVERWRITTEN,
                    )
                )
            else:
                closed_sessions.append(
                    await close_stale_session_at_continuity_end_in_uow(
                        uow=uow,
                        server_id=server_id,
                        rotation_id=rotation_id,
                        session=session,
                        slot_map=slot_map,
                        lookback_start=lookback_start,
                        current_block=current_block,
                        now_utc=now_utc,
                    )
                )
        elif session.user_id == user_id:
            closed_sessions.append(
                await close_stale_session_at_continuity_end_in_uow(
                    uow=uow,
                    server_id=server_id,
                    rotation_id=rotation_id,
                    session=session,
                    slot_map={},
                    lookback_start=lookback_start,
                    current_block=current_block,
                    now_utc=now_utc,
                )
            )
    return closed_sessions, retained_session


async def _cancel_checkins_for_assign_in_uow(
    *,
    uow: RotationUnitOfWork,
    rotation_id: UUID,
    target_slot_id: UUID,
    user_id: int,
    assign_start_utc: datetime,
    assign_end_utc: datetime,
    current_block: datetime,
    is_imminent: bool,
    slot_map: Mapping[datetime, RotationBlockRecord],
    now_utc: datetime,
) -> tuple[list[UUID], list[int], list[SchedulerWakeEffect]]:
    """Cancels overlapping/continuation check-ins and re-wakes any trimmed unconfirmed shift head."""
    cancelled_checkin_ids: list[UUID] = []
    cancelled_checkin_msg_ids: list[int] = []
    checkin_wakes: list[SchedulerWakeEffect] = []
    next_after_assign = slot_map.get(assign_end_utc)
    cancel_continuation_checkin = (
        is_imminent
        and next_after_assign is not None
        and next_after_assign.user_id == user_id
        and next_after_assign.state is RotationBlockState.UNCONFIRMED
        and not next_after_assign.starts_new_stint
    )
    active_checkins = await uow.checkins.list_active_for_rotation(rotation_id=rotation_id)
    for checkin in active_checkins:
        if checkin.status is not RotationCheckinStatus.PINGED or checkin.slot_id != target_slot_id:
            continue
        ci_start = ensure_utc_datetime(checkin.shift_start_utc)
        ci_end = ensure_utc_datetime(checkin.shift_end_utc)
        overlaps = ci_start < assign_end_utc and ci_end > assign_start_utc
        is_redundant_cont = cancel_continuation_checkin and checkin.user_id == user_id and ci_start == assign_end_utc
        if overlaps or is_redundant_cont:
            resolved_ci = await uow.checkins.resolve(
                ResolveCheckinInput(
                    checkin_id=checkin.id,
                    status=RotationCheckinStatus.CANCELLED,
                    resolved_at=now_utc,
                )
            )
            cancelled_checkin_ids.append(resolved_ci.id)
            if checkin.message_id is not None:
                cancelled_checkin_msg_ids.append(checkin.message_id)
            # If the assign trimmed only the tail of a PINGED check-in, wake immediately so
            # the remaining unconfirmed shift head receives a fresh prompt instead of stranding.
            if not is_redundant_cont and current_block <= ci_start < assign_start_utc:
                trimmed_head = slot_map.get(ci_start)
                if (
                    trimmed_head is not None
                    and trimmed_head.user_id == checkin.user_id
                    and trimmed_head.state is RotationBlockState.UNCONFIRMED
                ):
                    checkin_wakes.append(
                        SchedulerWakeEffect(
                            wake_kind=RotationWakeKind.CHECKIN_DUE,
                            wake_at_utc=ci_start - _CHECKIN_LEAD_DELTA,
                            rotation_id=rotation_id,
                        )
                    )
    return cancelled_checkin_ids, cancelled_checkin_msg_ids, checkin_wakes


async def _reconcile_fills_for_assign_in_uow(
    *,
    uow: RotationUnitOfWork,
    server_id: int,
    locked_rotation: RotationRecord,
    target_slot_id: UUID,
    assign_start_utc: datetime,
    assign_end_utc: datetime,
    existing_in_span: Sequence[RotationBlockRecord],
    slot_map: dict[datetime, RotationBlockRecord],
    current_block: datetime,
    imminent_end: datetime,
    now_utc: datetime,
    membership: ServerMembershipSnapshot | None,
    candidate_loader: SchedulingCandidateLoaderProtocol | None,
    scoped_preload: LoadedSchedulingCandidates | None,
    use_cache: bool,
) -> tuple[list[UUID], list[int], list[OpenedFillRequest], list[NonChannelPostCommitEffect]]:
    """Closes overlapping active fills and re-opens any partially uncovered remainders."""
    active_fills = await uow.fills.list_active_for_rotation(rotation_id=locked_rotation.id)
    closed_fill_ids: list[UUID] = []
    closed_fill_msg_ids: list[int] = []
    cancelled_holder_fills: list[RotationFillRequestRecord] = []
    matched_open_fills: list[RotationFillRequestRecord] = []
    for fill in active_fills:
        if fill.status is not RotationFillStatus.ACTIVE or fill.slot_id != target_slot_id:
            continue
        fill_start = ensure_utc_datetime(fill.gap_start_utc)
        fill_end = ensure_utc_datetime(fill.gap_end_utc)
        if not (fill_start < assign_end_utc and fill_end > assign_start_utc):
            continue
        target_fill_status = (
            RotationFillStatus.CANCELLED if fill.holder_user_id is not None else RotationFillStatus.FILLED
        )
        closed_fill = await uow.fills.close(
            CloseFillRequestInput(
                fill_request_id=fill.id,
                status=target_fill_status,
                curr_time=now_utc,
            )
        )
        closed_fill_ids.append(closed_fill.id)
        if fill.prompt_message_id is not None:
            closed_fill_msg_ids.append(fill.prompt_message_id)
        if fill.holder_user_id is not None:
            cancelled_holder_fills.append(fill)
        else:
            matched_open_fills.append(fill)

    opened_fills_list: list[OpenedFillRequest] = []
    effect_groups: list[NonChannelPostCommitEffect] = []
    if cancelled_holder_fills:
        shrunken_fills, shrunken_wakes = await reconcile_partial_holder_fills_in_uow(
            uow=uow,
            server_id=server_id,
            locked_rotation=locked_rotation,
            cancelled_holder_fills=cancelled_holder_fills,
            vacated_blocks=existing_in_span,
            current_block=current_block,
            now_utc=now_utc,
            open_imminent_fills=True,
            excluded_user_ids=frozenset(),
            membership=membership,
            candidate_loader=candidate_loader,
            preloaded_candidates=scoped_preload,
            use_cache=use_cache,
        )
        opened_fills_list.extend(shrunken_fills)
        effect_groups.extend(shrunken_wakes)
        # Refresh affected states in slot_map because partial holder reconciliation may revert
        # detached NEEDS_COVER blocks to CONFIRMED or UNCONFIRMED in the database.
        refresh_end = max(ensure_utc_datetime(fill.gap_end_utc) for fill in cancelled_holder_fills)
        if refresh_end > current_block:
            refreshed_blocks = await uow.schedule.get_blocks(
                GetBlocksInput(
                    rotation_id=locked_rotation.id,
                    server_id=server_id,
                    start_utc=current_block,
                    end_utc=refresh_end,
                    slot_id=target_slot_id,
                )
            )
            for row in refreshed_blocks:
                slot_map[ensure_utc_datetime(row.block_start_utc)] = row

    if matched_open_fills and has_open_imminent_block(
        slot_map=slot_map,
        current_block=current_block,
        imminent_end=imminent_end,
    ):
        matched_open_fills.sort(key=lambda item: ensure_utc_datetime(item.gap_start_utc))
        open_result = await open_imminent_open_fills_in_uow(
            uow=uow,
            server_id=server_id,
            locked_rotation=locked_rotation,
            slot_ids=(target_slot_id,),
            reason=matched_open_fills[0].reason,
            now_utc=now_utc,
            requested_by_user_id=matched_open_fills[0].requested_by_user_id,
            carry_pinged_fills=matched_open_fills,
            membership=membership,
            candidate_loader=candidate_loader,
            preloaded_candidates=scoped_preload,
            use_cache=use_cache,
        )
        opened_fills_list.extend(open_result.opened_fills)
        closed_fill_ids.extend(open_result.cancelled_fill_ids)
        closed_fill_msg_ids.extend(open_result.cancelled_fill_message_ids)
        effect_groups.extend(open_result.effects)

    return closed_fill_ids, closed_fill_msg_ids, opened_fills_list, effect_groups


async def assign_slot(
    *,
    server_id: int,
    actor: RotationActor,
    rotation: RotationRef,
    slot: SlotRef | str,
    user_id: int,
    raw_duration: str | None = None,
    raw_when: str | None = None,
    team: TeamRef | str | None = None,
    now_utc: datetime | None = None,
    membership: ServerMembershipSnapshot | None = None,
    dispatcher: RotationEffectDispatcher | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
    candidate_loader: SchedulingCandidateLoaderProtocol | None = None,
    use_cache: bool = True,
) -> AssignSlotResult:
    """Locks a roster member onto a running slot starting immediately or at a future block."""
    build_get_rotation_input(server_id=server_id, ref=rotation)
    validate_positive_snowflake(value=user_id, field_name="user_id")
    validate_membership_server(server_id=server_id, membership=membership)
    read_now = resolve_utc_now(curr_time=now_utc)

    # Phase 1: Authorize, verify running state/roster/slot, and check if active fills need preloading.
    async def _precheck(uow: RotationUnitOfWork) -> RotationPreloadInputs | None:
        loaded = await resolve_rotation_in_uow(
            uow=uow,
            server_id=server_id,
            ref=rotation,
            lock=False,
            action="slot_assign",
        )
        await ensure_leader_or_admin_in_uow(
            uow=uow,
            rotation=loaded,
            actor=actor,
            action="slot_assign",
        )
        if loaded.status is not RotationStatus.RUNNING or loaded.horizon_end_utc is None:
            raise RotationV2ServiceError.rotation_not_running(alias=loaded.alias, action="slot_assign")
        await ensure_user_in_roster_in_uow(
            uow=uow,
            server_id=server_id,
            rotation=loaded,
            user_id=user_id,
            curr_time=read_now,
            action="slot_assign",
        )
        teams = await uow.structure.list_teams(server_id=server_id, rotation_id=loaded.id)
        slots = await uow.structure.list_slots(server_id=server_id, rotation_id=loaded.id)
        _, target_slot = resolve_slot_from_lists(
            teams=teams,
            slots=slots,
            slot=slot,
            team=team,
            alias=loaded.alias,
        )
        active_fills = await uow.fills.list_active_for_rotation(rotation_id=loaded.id)
        if any(fill.slot_id == target_slot.id for fill in active_fills):
            return await read_preload_inputs_in_uow(
                uow=uow,
                server_id=server_id,
                rotation=loaded,
                read_now=read_now,
                include_current_block=True,
            )
        return None

    preload_inputs = await run_uow_with_retry(
        _precheck,
        uow_factory=uow_factory,
        idempotent=True,
        operation_name="rotation_v2.assign_slot.precheck",
    )

    # Phase 2: Parse optional time/duration and check member eligibility outside DB locks.
    actor_tz = await load_actor_timezone_if_needed(
        actor_user_id=actor.user_id,
        raw_when=raw_when,
        raw_duration=raw_duration,
        action="slot_assign",
        use_cache=use_cache,
    )
    parsed_when = parse_rotation_when(
        raw_when=raw_when,
        now_utc=read_now,
        timezone=actor_tz,
    )
    block_count = parse_shift_duration_blocks(
        raw_duration=raw_duration,
        start_block_utc=parsed_when.block_start_utc,
        timezone=actor_tz,
        default_blocks=1,
    )
    eligibility_map = await load_member_eligibility(
        server_id=server_id,
        user_ids=(user_id,),
        now_utc=read_now,
        membership=membership,
        use_cache=use_cache,
    )
    user_eligibility = eligibility_map.get(user_id)
    if user_eligibility is None or not user_eligibility.is_eligible:
        raise RotationV2ServiceError.member_ineligible(
            user_id=user_id,
            eligibility_failures=user_eligibility.failures if user_eligibility is not None else (),
        )
    preloaded = await load_preloaded_candidates(
        server_id=server_id,
        preload_inputs=preload_inputs,
        membership=membership,
        candidate_loader=candidate_loader,
        use_cache=use_cache,
    )

    # Phase 3: Lock rotation, enforce 18h/conflict checks, write blocks, reconcile fills/playtime/check-ins.
    async def _operation(
        uow: RotationUnitOfWork,
    ) -> tuple[AssignSlotResult, tuple[NonChannelPostCommitEffect, ...]]:
        now = resolve_utc_now(curr_time=now_utc)
        current_block = floor_30m(ts=now)
        auto_start = compute_auto_schedule_start_utc(now_utc=now)
        locked = await resolve_rotation_in_uow(
            uow=uow,
            server_id=server_id,
            ref=rotation,
            lock=True,
            action="slot_assign",
        )
        await ensure_leader_or_admin_in_uow(
            uow=uow,
            rotation=locked,
            actor=actor,
            action="slot_assign",
        )
        if locked.status is not RotationStatus.RUNNING or locked.horizon_end_utc is None:
            raise RotationV2ServiceError.rotation_not_running(alias=locked.alias, action="slot_assign")
        horizon_end = ensure_utc_datetime(locked.horizon_end_utc)
        await ensure_user_in_roster_in_uow(
            uow=uow,
            server_id=server_id,
            rotation=locked,
            user_id=user_id,
            curr_time=now,
            action="slot_assign",
        )
        teams = await uow.structure.list_teams(server_id=server_id, rotation_id=locked.id)
        slots = await uow.structure.list_slots(server_id=server_id, rotation_id=locked.id)
        teams_by_id = {item.id: item for item in teams}
        slots_by_id = {item.id: item for item in slots}
        slot_meta = {item.id: (teams_by_id[item.team_id].name, item) for item in slots if item.team_id in teams_by_id}
        target_team, target_slot = resolve_slot_from_lists(
            teams=teams,
            slots=slots,
            slot=slot,
            team=team,
            alias=locked.alias,
        )

        # Re-anchor default "now" assignments if a 30-minute boundary rolled while waiting for the lock.
        if parsed_when.is_now:
            assign_start_utc = current_block
            effective_block_count = (
                parse_shift_duration_blocks(
                    raw_duration=raw_duration,
                    start_block_utc=assign_start_utc,
                    timezone=actor_tz,
                    default_blocks=1,
                )
                if assign_start_utc != parsed_when.block_start_utc
                else block_count
            )
        else:
            assign_start_utc = parsed_when.block_start_utc
            effective_block_count = block_count
        assign_end_utc = assign_start_utc + effective_block_count * BLOCK_STEP
        if assign_start_utc < current_block or assign_start_utc >= horizon_end or assign_end_utc > horizon_end:
            raise RotationV2ServiceError.when_outside_horizon(
                alias=locked.alias,
                start_utc=assign_start_utc,
                end_utc=horizon_end,
            )

        lookback_start = compute_lookback_start_utc(now_utc=now)
        slot_blocks = await uow.schedule.get_blocks(
            GetBlocksInput(
                rotation_id=locked.id,
                server_id=server_id,
                start_utc=lookback_start,
                end_utc=horizon_end,
                slot_id=target_slot.id,
            )
        )
        slot_map = {ensure_utc_datetime(block.block_start_utc): block for block in slot_blocks}
        is_immediate = assign_start_utc == current_block
        is_imminent = assign_start_utc < auto_start

        # Enforce the 18-hour continuous cap; imminent assignments on block 37 start a fresh stint.
        preceding = count_preceding_stint_blocks(
            slot_blocks_by_start=slot_map,
            user_id=user_id,
            before_block_utc=assign_start_utc,
        )
        starts_new_stint = is_imminent and preceding >= MAX_SHIFT_BLOCKS
        effective_preceding = 0 if starts_new_stint else preceding
        following = count_following_stint_blocks(
            slot_blocks_by_start=slot_map,
            user_id=user_id,
            after_block_utc=assign_end_utc - BLOCK_STEP,
        )
        if effective_preceding + effective_block_count + following > MAX_SHIFT_BLOCKS:
            raise RotationV2ServiceError.shift_duration_exceeded(max_hours=MAX_SHIFT_DURATION_HOURS)

        # Enforce server-wide non-overlap (ignoring blocks on the target slot itself).
        user_blocks = await uow.schedule.get_user_server_blocks(
            server_id=server_id,
            user_id=user_id,
            start_utc=assign_start_utc,
            end_utc=assign_end_utc,
        )
        first_conflict = next(
            (
                block
                for block in user_blocks
                if not (block.rotation_id == locked.id and block.slot_id == target_slot.id)
            ),
            None,
        )
        if first_conflict is not None:
            raise await _resolve_assign_conflict_error_in_uow(
                uow=uow,
                server_id=server_id,
                locked_rotation=locked,
                teams_by_id=teams_by_id,
                slots_by_id=slots_by_id,
                user_id=user_id,
                conflict_rotation_id=first_conflict.rotation_id,
                conflict_slot_id=first_conflict.slot_id,
                block_start_utc=first_conflict.block_start_utc,
            )

        assign_ticks = iter_30m_blocks(start_utc=assign_start_utc, end_utc=assign_end_utc)
        existing_in_span = tuple(block for tick in assign_ticks if (block := slot_map.get(tick)) is not None)
        displaced_blocks = tuple(block for block in existing_in_span if block.user_id != user_id)
        displaced_spans = group_block_spans(blocks=displaced_blocks, slot_meta=slot_meta)
        last_overwritten = slot_map.get(assign_end_utc - BLOCK_STEP)
        first_overwritten = slot_map.get(assign_start_utc)
        prev_tail_uid = (
            last_overwritten.user_id if last_overwritten is not None and last_overwritten.user_id != user_id else None
        )
        had_prev_contiguous = (
            (prev_block := slot_map.get(assign_start_utc - BLOCK_STEP)) is not None
            and prev_block.user_id == user_id
            and ensure_utc_datetime(prev_block.block_start_utc) >= current_block
        )
        had_prev_active = (
            prev_block is not None
            and prev_block.user_id == user_id
            and prev_block.state is not RotationBlockState.UNCONFIRMED
        )
        broke_prev_active_stint = (
            prev_block is not None
            and prev_block.state is not RotationBlockState.UNCONFIRMED
            and first_overwritten is not None
            and first_overwritten.user_id == prev_block.user_id
            and first_overwritten.state is not RotationBlockState.UNCONFIRMED
            and not first_overwritten.starts_new_stint
        )

        # Step 1: Close conflicting/overwritten playtime sessions before upserting immediate blocks.
        closed_sessions: list[RotationPlaytimeSessionRecord] = []
        retained_session = False
        if is_immediate:
            closed_sessions, retained_session = await _close_sessions_for_immediate_assign_in_uow(
                uow=uow,
                server_id=server_id,
                rotation_id=locked.id,
                target_slot_id=target_slot.id,
                user_id=user_id,
                starts_new_stint=starts_new_stint,
                slot_map=slot_map,
                lookback_start=lookback_start,
                current_block=current_block,
                now_utc=now,
            )

        # Step 2: Upsert MANUAL blocks (CONFIRMED when imminent/active, UNCONFIRMED when future).
        target_state = RotationBlockState.CONFIRMED if is_imminent else RotationBlockState.UNCONFIRMED
        block_writes = tuple(
            RotationBlockWrite(
                slot_id=target_slot.id,
                block_start_utc=tick,
                user_id=user_id,
                source=RotationBlockSource.MANUAL,
                state=target_state,
                starts_new_stint=(idx == 0 and starts_new_stint),
            )
            for idx, tick in enumerate(assign_ticks)
        )
        try:
            written_blocks = await uow.schedule.upsert_blocks(
                UpsertBlocksInput(
                    rotation_id=locked.id,
                    server_id=server_id,
                    blocks=block_writes,
                    curr_time=now,
                )
            )
        except RotationBlockConflictError as err:
            if err.conflict_kind is RotationExclusivityConflictKind.SERVER_USER:
                raise await _resolve_assign_conflict_error_in_uow(
                    uow=uow,
                    server_id=server_id,
                    locked_rotation=locked,
                    teams_by_id=teams_by_id,
                    slots_by_id=slots_by_id,
                    user_id=user_id,
                    conflict_rotation_id=err.conflict_rotation_id,
                    conflict_slot_id=err.slot_id,
                    block_start_utc=err.block_start_utc,
                ) from err
            raise
        # Update slot_map before check-in, fill, and wake checks so they see the written blocks.
        for row in written_blocks:
            slot_map[ensure_utc_datetime(row.block_start_utc)] = row

        # Step 3: Clear assignee's opt-outs on assigned blocks (never opt out displaced players).
        await uow.schedule.delete_opt_outs(
            DeleteOptOutsInput(
                rotation_id=locked.id,
                user_id=user_id,
                block_starts_utc=assign_ticks,
            )
        )

        # Step 4: Cancel overlapping check-ins and redundant continuation check-ins after imminent assigns.
        (
            cancelled_checkin_ids,
            cancelled_checkin_msg_ids,
            checkin_wakes,
        ) = await _cancel_checkins_for_assign_in_uow(
            uow=uow,
            rotation_id=locked.id,
            target_slot_id=target_slot.id,
            user_id=user_id,
            assign_start_utc=assign_start_utc,
            assign_end_utc=assign_end_utc,
            current_block=current_block,
            is_imminent=is_imminent,
            slot_map=slot_map,
            now_utc=now,
        )

        # Step 5: Close overlapping active fills and reconcile any partially uncovered remainders.
        scoped_preload = scoped_preload_candidates(preloaded=preloaded, rotation_id=locked.id)
        imminent_end = min(auto_start, horizon_end)
        (
            closed_fill_ids,
            closed_fill_msg_ids,
            opened_fills_list,
            effect_groups,
        ) = await _reconcile_fills_for_assign_in_uow(
            uow=uow,
            server_id=server_id,
            locked_rotation=locked,
            target_slot_id=target_slot.id,
            assign_start_utc=assign_start_utc,
            assign_end_utc=assign_end_utc,
            existing_in_span=existing_in_span,
            slot_map=slot_map,
            current_block=current_block,
            imminent_end=imminent_end,
            now_utc=now,
            membership=membership,
            candidate_loader=candidate_loader,
            scoped_preload=scoped_preload,
            use_cache=use_cache,
        )

        effect_groups.extend(checkin_wakes)

        # Step 6: Start new active playtime session when immediate and not retaining the existing stint.
        started_session: RotationPlaytimeSessionRecord | None = None
        deferred_playtime_conflict = False
        if is_immediate and not retained_session:
            try:
                started_session = await start_playtime_session_in_uow(
                    uow=uow,
                    server_id=server_id,
                    rotation_id=locked.id,
                    slot_id=target_slot.id,
                    user_id=user_id,
                    started_at=now,
                    now_utc=now,
                )
            except RotationPlaytimeSessionConflictError as err:
                if err.conflict_kind is not RotationExclusivityConflictKind.SERVER_USER:
                    raise
                deferred_playtime_conflict = True
                effect_groups.append(
                    SchedulerWakeEffect(
                        wake_kind=RotationWakeKind.PLAYTIME_BOUNDARY,
                        wake_at_utc=now,
                        rotation_id=locked.id,
                    )
                )

        # Step 7: Revert any displaced player's detached returning CONFIRMED tail to UNCONFIRMED.
        reverted_tail_blocks: tuple[RotationBlockRecord, ...] = ()
        if prev_tail_uid is not None:
            reverted_tail_blocks, tail_wakes = await revert_returning_tail_to_unconfirmed_in_uow(
                uow=uow,
                server_id=server_id,
                locked_rotation=locked,
                slot_id=target_slot.id,
                user_id=prev_tail_uid,
                tail_start_utc=assign_end_utc,
                now_utc=now,
            )
            effect_groups.extend(tail_wakes)

        # Step 8: Emit playtime/check-in wakes and refresh sticky board if imminent state changed.
        if is_immediate:
            stint_end = find_earliest_stint_end(
                slot_map=slot_map,
                user_id=user_id,
                stint_start_utc=assign_start_utc,
                stint_end_utc=assign_end_utc,
                horizon_end_utc=horizon_end,
            )
            effect_groups.append(
                SchedulerWakeEffect(
                    wake_kind=RotationWakeKind.PLAYTIME_BOUNDARY,
                    wake_at_utc=stint_end,
                    rotation_id=locked.id,
                )
            )
        elif is_imminent:
            if not had_prev_active or starts_new_stint:
                effect_groups.append(
                    SchedulerWakeEffect(
                        wake_kind=RotationWakeKind.PLAYTIME_BOUNDARY,
                        wake_at_utc=assign_start_utc,
                        rotation_id=locked.id,
                    )
                )
        else:
            if not had_prev_contiguous or starts_new_stint:
                effect_groups.append(
                    SchedulerWakeEffect(
                        wake_kind=RotationWakeKind.CHECKIN_DUE,
                        wake_at_utc=assign_start_utc - _CHECKIN_LEAD_DELTA,
                        rotation_id=locked.id,
                    )
                )
            if broke_prev_active_stint:
                effect_groups.append(
                    SchedulerWakeEffect(
                        wake_kind=RotationWakeKind.PLAYTIME_BOUNDARY,
                        wake_at_utc=assign_start_utc,
                        rotation_id=locked.id,
                    )
                )

        if (
            is_imminent
            or closed_fill_ids
            or _has_imminent_open_or_cover_block(
                slot_map=slot_map,
                current_block=current_block,
                imminent_end=imminent_end,
            )
        ):
            effect_groups.append(
                StickyBoardEffect(
                    server_id=server_id,
                    channel_id=locked.channel_id,
                    rotation_id=locked.id,
                )
            )

        effects = merge_post_commit_effects(effect_groups)
        await uow.commit()
        return (
            AssignSlotResult(
                rotation=locked,
                team=target_team,
                slot=target_slot,
                assigned_user_id=user_id,
                start_utc=assign_start_utc,
                end_utc=assign_end_utc,
                block_count=effective_block_count,
                is_immediate=is_immediate,
                is_imminent=is_imminent,
                starts_new_stint=starts_new_stint,
                written_blocks=written_blocks,
                displaced_blocks=displaced_blocks,
                displaced_spans=displaced_spans,
                closed_sessions=tuple(closed_sessions),
                started_session=started_session,
                deferred_playtime_conflict=deferred_playtime_conflict,
                cancelled_checkin_ids=tuple(dict.fromkeys(cancelled_checkin_ids)),
                cancelled_checkin_message_ids=tuple(dict.fromkeys(cancelled_checkin_msg_ids)),
                closed_fill_ids=tuple(dict.fromkeys(closed_fill_ids)),
                closed_fill_message_ids=tuple(dict.fromkeys(closed_fill_msg_ids)),
                opened_fills=tuple(opened_fills_list),
                reverted_tail_blocks=reverted_tail_blocks,
            ),
            effects,
        )

    result, effect_result = await run_uow_with_post_commit_effects(
        operation=_operation,
        dispatcher=dispatcher,
        uow_factory=uow_factory,
        operation_name="rotation_v2.assign_slot",
    )
    return replace(result, effect_result=effect_result)
