"""Interactive slot claiming and claimable-gap preview services for rotation v2."""

from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from uuid import UUID

from data.common.validators import ensure_utc_datetime, validate_positive_snowflake
from data.rotation_v2.constants import (
    RotationBlockSource,
    RotationBlockState,
    RotationCheckinStatus,
    RotationFillReason,
    RotationFillStatus,
    RotationOptOutReason,
    RotationPlaytimeEndReason,
    RotationStatus,
    RotationWakeKind,
)
from data.rotation_v2.errors import (
    RotationBlockConflictError,
    RotationExclusivityConflictKind,
    RotationPlaytimeSessionConflictError,
)
from data.rotation_v2.grid import BLOCK_STEP, floor_30m, require_30m_grid
from data.rotation_v2.protocols import RotationUnitOfWork, RotationUnitOfWorkFactory
from data.rotation_v2.types import (
    RotationBlockRecord,
    RotationFillRequestRecord,
    RotationPlaytimeSessionRecord,
    RotationRecord,
    RotationSlotRecord,
)
from data.rotation_v2.uow import run_uow_with_retry
from data.rotation_v2.validators import (
    CloseFillRequestInput,
    DeleteOptOutsInput,
    GetBlocksInput,
    GetRotationInput,
    RecordOptOutsInput,
    ResolveCheckinInput,
    RotationBlockWrite,
    RotationOptOutWrite,
    UpsertBlocksInput,
)
from services.rotation_v2.common import (
    RotationActor,
    RotationRef,
    SlotRef,
    TeamRef,
    build_get_rotation_input,
    ensure_user_in_roster_in_uow,
    resolve_rotation_in_uow,
    resolve_slot_from_lists,
    run_uow_with_post_commit_effects,
)
from services.rotation_v2.constants import (
    MAX_SHIFT_BLOCKS,
    MAX_SHIFT_DURATION_HOURS,
    RotationBlockVacateReason,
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
    SchedulingCandidateLoaderProtocol,
    ServerMembershipSnapshot,
    load_member_eligibility,
    validate_membership_server,
)
from services.rotation_v2.errors import RotationV2ServiceError
from services.rotation_v2.fills import OpenedFillRequest, open_imminent_open_fills_in_uow
from services.rotation_v2.grid import (
    build_claimable_gaps,
    compute_auto_schedule_start_utc,
    compute_lookback_start_utc,
    count_following_stint_blocks,
    count_preceding_stint_blocks,
    iter_30m_blocks,
    resolve_utc_now,
)
from services.rotation_v2.playtime import (
    close_playtime_session_in_uow,
    start_playtime_session_in_uow,
    trace_session_continuity,
)
from services.rotation_v2.scheduling import (
    PreloadedRotationCandidates,
    RotationPreloadInputs,
    load_preloaded_candidates,
    read_preload_inputs_in_uow,
)
from services.rotation_v2.shift_helpers import (
    revert_returning_tail_to_unconfirmed_in_uow,
    scoped_preload_candidates,
    walk_contiguous_user_shift_blocks,
)
from services.rotation_v2.sticky import ClaimableGapDescriptor
from services.rotation_v2.vacate import VacateBlocksResult, VacateBlocksSpec, vacate_blocks_in_uow
from utils.validation import is_strict_int


@dataclass(frozen=True, slots=True)
class ClaimableGapOption:
    """One active/imminent gap a player can claim with its max allowed contiguous blocks."""

    gap: ClaimableGapDescriptor
    max_claimable_blocks: int
    starts_new_stint: bool


@dataclass(frozen=True, slots=True)
class ClaimSlotResult:
    """Outcome of claiming an active/imminent `OPEN` or `Needs Cover` slot window."""

    rotation: RotationRecord
    slot: RotationSlotRecord
    team_name: str
    claimer_user_id: int
    claim_start_utc: datetime
    claim_end_utc: datetime
    block_count: int
    was_needs_cover: bool
    outgoing_holder_user_id: int | None
    starts_new_stint: bool
    written_blocks: tuple[RotationBlockRecord, ...]
    closed_outgoing_session: RotationPlaytimeSessionRecord | None = None
    started_claimer_session: RotationPlaytimeSessionRecord | None = None
    deferred_playtime_conflict: bool = False
    closed_fill_ids: tuple[UUID, ...] = ()
    closed_fill_message_ids: tuple[int, ...] = ()
    cancelled_checkin_ids: tuple[UUID, ...] = ()
    cancelled_checkin_message_ids: tuple[int, ...] = ()
    remainder_vacate_result: VacateBlocksResult | None = None
    opened_remainder_fills: tuple[OpenedFillRequest, ...] = ()
    reverted_holder_tail_blocks: tuple[RotationBlockRecord, ...] = ()
    effect_result: EffectDispatchResult | None = None


def _validate_claim_block_count(*, block_count: int) -> int:
    if not is_strict_int(block_count) or block_count < 1:
        raise ValueError("block_count must be a positive integer")
    if block_count > MAX_SHIFT_BLOCKS:
        raise RotationV2ServiceError.shift_duration_exceeded(max_hours=MAX_SHIFT_DURATION_HOURS)
    return block_count


def _compute_max_claimable_blocks(
    *,
    slot_map: Mapping[datetime, RotationBlockRecord],
    user_id: int,
    gap_start_utc: datetime,
    gap_end_utc: datetime,
    user_busy_starts: frozenset[datetime],
) -> tuple[int, bool]:
    """Returns `(max_claimable_blocks, starts_new_stint)` respecting busy blocks and the 18h cap."""
    preceding = count_preceding_stint_blocks(
        slot_blocks_by_start=slot_map,
        user_id=user_id,
        before_block_utc=gap_start_utc,
    )
    # Block 37 starts a brand-new 18-hour stint counter on an explicit player claim.
    starts_new_stint = preceding >= MAX_SHIFT_BLOCKS
    effective_preceding = 0 if starts_new_stint else preceding
    gap_block_count = min(MAX_SHIFT_BLOCKS, (gap_end_utc - gap_start_utc) // BLOCK_STEP)

    max_claimable = 0
    for count in range(1, gap_block_count + 1):
        tick = gap_start_utc + (count - 1) * BLOCK_STEP
        if tick in user_busy_starts:
            break
        if effective_preceding + count > MAX_SHIFT_BLOCKS:
            break
        following = count_following_stint_blocks(
            slot_blocks_by_start=slot_map,
            user_id=user_id,
            after_block_utc=tick,
        )
        if effective_preceding + count + following <= MAX_SHIFT_BLOCKS:
            max_claimable = count
    return max_claimable, starts_new_stint


def _find_earliest_stint_end(
    *,
    slot_map: Mapping[datetime, RotationBlockRecord],
    user_id: int,
    claim_start_utc: datetime,
    claim_end_utc: datetime,
    horizon_end_utc: datetime,
) -> datetime:
    """Finds the next `PLAYTIME_BOUNDARY` timestamp after a newly started claim."""
    cursor = claim_end_utc
    while cursor < horizon_end_utc:
        next_block = slot_map.get(cursor)
        if (
            next_block is None
            or next_block.user_id != user_id
            or next_block.state is RotationBlockState.UNCONFIRMED
            or next_block.starts_new_stint
        ):
            break
        cursor += BLOCK_STEP
    return max(claim_start_utc + BLOCK_STEP, cursor)


async def _resolve_conflict_alias_in_uow(
    *,
    uow: RotationUnitOfWork,
    server_id: int,
    locked_rotation: RotationRecord,
    conflict_rotation_id: UUID | None,
) -> str | None:
    """Looks up the conflicting rotation's alias for user-facing error context."""
    if conflict_rotation_id is None:
        return None
    if conflict_rotation_id == locked_rotation.id:
        return locked_rotation.alias
    other = await uow.rotations.get(GetRotationInput(server_id=server_id, rotation_id=conflict_rotation_id))
    return other.alias if other is not None else None


async def _close_stale_session_at_continuity_end_in_uow(
    *,
    uow: RotationUnitOfWork,
    server_id: int,
    rotation_id: UUID,
    session: RotationPlaytimeSessionRecord,
    slot_map: Mapping[datetime, RotationBlockRecord],
    lookback_start: datetime,
    current_block: datetime,
    now_utc: datetime,
) -> RotationPlaytimeSessionRecord:
    """Closes a stale un-reconciled session at its true continuity end so handoffs never over-credit."""
    if session.slot_id is None:
        return await close_playtime_session_in_uow(
            uow=uow,
            session=session,
            ended_at=min(now_utc, current_block),
            end_reason=RotationPlaytimeEndReason.SHIFT_ENDED,
        )
    session_floor = floor_30m(ts=ensure_utc_datetime(session.started_at))
    trace_map = slot_map
    if session_floor < lookback_start or not slot_map:
        fetch_start = min(session_floor, current_block)
        if fetch_start < current_block:
            session_blocks = await uow.schedule.get_blocks(
                GetBlocksInput(
                    rotation_id=rotation_id,
                    server_id=server_id,
                    start_utc=fetch_start,
                    end_utc=current_block,
                    slot_id=session.slot_id,
                )
            )
            trace_map = {
                **{ensure_utc_datetime(block.block_start_utc): block for block in session_blocks},
                **slot_map,
            }
    trace_keys = {(session.slot_id, tick): block for tick, block in trace_map.items()}
    natural_end, _ = trace_session_continuity(
        blocks_by_key=trace_keys,
        session=session,
        current_block=current_block,
        now_utc=now_utc,
    )
    return await close_playtime_session_in_uow(
        uow=uow,
        session=session,
        ended_at=natural_end,
        end_reason=RotationPlaytimeEndReason.SHIFT_ENDED,
    )


async def _claim_needs_remainder_preload_in_uow(
    *,
    uow: RotationUnitOfWork,
    server_id: int,
    rotation: RotationRecord,
    target_slot_id: UUID,
    requested_gap_start: datetime | None,
    fill: RotationFillRequestRecord | None,
    block_count: int,
    read_now: datetime,
) -> bool:
    """Returns False when a claim clearly covers the full gap so full-roster preload can be skipped."""
    if rotation.horizon_end_utc is None:
        return False
    current_block = floor_30m(ts=read_now)
    horizon_end = ensure_utc_datetime(rotation.horizon_end_utc)
    auto_start = compute_auto_schedule_start_utc(now_utc=read_now)
    imminent_end = min(auto_start, horizon_end)
    if imminent_end <= current_block:
        return False

    slot_blocks = await uow.schedule.get_blocks(
        GetBlocksInput(
            rotation_id=rotation.id,
            server_id=server_id,
            start_utc=current_block,
            end_utc=horizon_end,
            slot_id=target_slot_id,
        )
    )
    slot_map = {ensure_utc_datetime(block.block_start_utc): block for block in slot_blocks}

    if fill is not None:
        fill_start = max(current_block, ensure_utc_datetime(fill.gap_start_utc))
        claim_start = requested_gap_start if requested_gap_start is not None else fill_start
    elif requested_gap_start is not None:
        claim_start = requested_gap_start
    else:
        claim_start = None
        for tick in iter_30m_blocks(start_utc=current_block, end_utc=imminent_end):
            existing = slot_map.get(tick)
            if existing is None or existing.state is RotationBlockState.NEEDS_COVER:
                claim_start = tick
                break
        if claim_start is None:
            return False

    if claim_start < current_block or claim_start >= imminent_end:
        return False

    claim_end = claim_start + block_count * BLOCK_STEP
    head_block = slot_map.get(claim_start)
    if head_block is not None:
        if head_block.state is not RotationBlockState.NEEDS_COVER:
            return False
        cover_blocks = walk_contiguous_user_shift_blocks(
            blocks_by_start=slot_map,
            user_id=head_block.user_id,
            start_utc=claim_start,
            allowed_states=(RotationBlockState.NEEDS_COVER,),
            max_blocks=max(1, (horizon_end - claim_start) // BLOCK_STEP),
            stop_on_new_stint=False,
        )
        gap_end = ensure_utc_datetime(cover_blocks[-1].block_start_utc) + BLOCK_STEP
        return claim_end < gap_end

    cursor = claim_start + BLOCK_STEP
    while cursor < horizon_end and cursor not in slot_map:
        cursor += BLOCK_STEP
    return claim_end < min(auto_start, cursor) or claim_start > current_block


async def get_claimable_gap_options_for_user(
    *,
    server_id: int,
    rotation: RotationRef,
    user_id: int,
    now_utc: datetime | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> tuple[ClaimableGapOption, ...]:
    """Returns active/imminent gaps claimable by `user_id` with max allowed duration per gap."""
    build_get_rotation_input(server_id=server_id, ref=rotation)
    validate_positive_snowflake(value=user_id, field_name="user_id")

    async def _operation(uow: RotationUnitOfWork) -> tuple[ClaimableGapOption, ...]:
        now = resolve_utc_now(curr_time=now_utc)
        loaded = await resolve_rotation_in_uow(
            uow=uow,
            server_id=server_id,
            ref=rotation,
            lock=False,
            action="claim",
        )
        if loaded.status is not RotationStatus.RUNNING or loaded.horizon_end_utc is None:
            return ()

        current_block = floor_30m(ts=now)
        horizon_end = ensure_utc_datetime(loaded.horizon_end_utc)
        if horizon_end <= current_block:
            return ()

        teams = await uow.structure.list_teams(server_id=server_id, rotation_id=loaded.id)
        if not teams:
            return ()
        slots = await uow.structure.list_slots(server_id=server_id, rotation_id=loaded.id)
        if not slots:
            return ()

        lookback_start = compute_lookback_start_utc(now_utc=now)
        blocks = await uow.schedule.get_blocks(
            GetBlocksInput(
                rotation_id=loaded.id,
                server_id=server_id,
                start_utc=lookback_start,
                end_utc=horizon_end,
            )
        )
        active_fills = await uow.fills.list_active_for_rotation(rotation_id=loaded.id)
        gaps = build_claimable_gaps(
            teams=teams,
            slots=slots,
            blocks=blocks,
            active_fill_requests=active_fills,
            horizon_end_utc=horizon_end,
            now_utc=now,
        )
        if not gaps:
            return ()

        user_server_blocks = await uow.schedule.get_user_server_blocks(
            server_id=server_id,
            user_id=user_id,
            start_utc=current_block,
            end_utc=horizon_end,
        )
        busy_starts = frozenset(ensure_utc_datetime(block.block_start_utc) for block in user_server_blocks)

        blocks_by_slot: dict[UUID, dict[datetime, RotationBlockRecord]] = {}
        for block in blocks:
            blocks_by_slot.setdefault(block.slot_id, {})[ensure_utc_datetime(block.block_start_utc)] = block

        options: list[ClaimableGapOption] = []
        for gap in gaps:
            slot_map = blocks_by_slot.get(gap.slot_id, {})
            if gap.is_needs_cover:
                head_block = slot_map.get(gap.gap_start_utc)
                if head_block is not None and head_block.user_id == user_id:
                    continue
            max_blocks, starts_new_stint = _compute_max_claimable_blocks(
                slot_map=slot_map,
                user_id=user_id,
                gap_start_utc=gap.gap_start_utc,
                gap_end_utc=gap.gap_end_utc,
                user_busy_starts=busy_starts,
            )
            if max_blocks >= 1:
                options.append(
                    ClaimableGapOption(
                        gap=gap,
                        max_claimable_blocks=max_blocks,
                        starts_new_stint=starts_new_stint,
                    )
                )
        return tuple(options)

    return await run_uow_with_retry(
        _operation,
        uow_factory=uow_factory,
        idempotent=True,
        operation_name="rotation_v2.get_claimable_gap_options",
    )


async def claim_slot_gap(
    *,
    server_id: int,
    actor: RotationActor,
    rotation: RotationRef,
    block_count: int,
    slot: SlotRef | str | None = None,
    team: TeamRef | str | None = None,
    fill_request_id: UUID | None = None,
    gap_start_utc: datetime | None = None,
    now_utc: datetime | None = None,
    membership: ServerMembershipSnapshot | None = None,
    dispatcher: RotationEffectDispatcher | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
    candidate_loader: SchedulingCandidateLoaderProtocol | None = None,
    use_cache: bool = True,
) -> ClaimSlotResult:
    """Claims an active or imminent `OPEN` or `Needs Cover` window for an eligible roster member."""
    build_get_rotation_input(server_id=server_id, ref=rotation)
    validate_membership_server(server_id=server_id, membership=membership)
    validated_blocks = _validate_claim_block_count(block_count=block_count)
    if fill_request_id is None and slot is None:
        raise ValueError("claim_slot_gap requires either fill_request_id or slot")
    requested_gap_start = (
        require_30m_grid(value=gap_start_utc, field_name="gap_start_utc") if gap_start_utc is not None else None
    )
    read_now = resolve_utc_now(curr_time=now_utc)

    # Phase 1: Validate running state, roster membership, and optional fill request before checking eligibility.
    async def _preload_read(uow: RotationUnitOfWork) -> RotationPreloadInputs | None:
        loaded = await resolve_rotation_in_uow(
            uow=uow,
            server_id=server_id,
            ref=rotation,
            lock=False,
            action="claim",
        )
        if loaded.status is not RotationStatus.RUNNING or loaded.horizon_end_utc is None:
            raise RotationV2ServiceError.rotation_not_running(alias=loaded.alias, action="claim")
        await ensure_user_in_roster_in_uow(
            uow=uow,
            server_id=server_id,
            rotation=loaded,
            user_id=actor.user_id,
            curr_time=read_now,
            action="claim",
        )
        target_fill: RotationFillRequestRecord | None = None
        target_slot_id: UUID
        if fill_request_id is not None:
            target_fill = await uow.fills.get(fill_request_id=fill_request_id)
            if target_fill is None or target_fill.rotation_id != loaded.id:
                raise RotationV2ServiceError.fill_request_not_found(fill_request_id=fill_request_id)
            if (
                target_fill.status is not RotationFillStatus.ACTIVE
                or ensure_utc_datetime(target_fill.gap_end_utc) <= read_now
            ):
                raise RotationV2ServiceError.claim_gap_unavailable(
                    alias=loaded.alias,
                    fill_request_id=fill_request_id,
                )
            target_slot_id = target_fill.slot_id
            if slot is not None:
                teams = await uow.structure.list_teams(server_id=server_id, rotation_id=loaded.id)
                slots = await uow.structure.list_slots(server_id=server_id, rotation_id=loaded.id)
                _, explicit_slot = resolve_slot_from_lists(
                    teams=teams,
                    slots=slots,
                    slot=slot,
                    team=team,
                    alias=loaded.alias,
                )
                if explicit_slot.id != target_slot_id:
                    raise ValueError("slot does not match fill_request_id target slot")
        else:
            assert slot is not None
            teams = await uow.structure.list_teams(server_id=server_id, rotation_id=loaded.id)
            slots = await uow.structure.list_slots(server_id=server_id, rotation_id=loaded.id)
            _, resolved_slot = resolve_slot_from_lists(
                teams=teams,
                slots=slots,
                slot=slot,
                team=team,
                alias=loaded.alias,
            )
            target_slot_id = resolved_slot.id

        needs_preload = await _claim_needs_remainder_preload_in_uow(
            uow=uow,
            server_id=server_id,
            rotation=loaded,
            target_slot_id=target_slot_id,
            requested_gap_start=requested_gap_start,
            fill=target_fill,
            block_count=validated_blocks,
            read_now=read_now,
        )
        if not needs_preload:
            return None

        return await read_preload_inputs_in_uow(
            uow=uow,
            server_id=server_id,
            rotation=loaded,
            read_now=read_now,
            include_current_block=True,
        )

    preload_inputs = await run_uow_with_retry(
        _preload_read,
        uow_factory=uow_factory,
        idempotent=True,
        operation_name="rotation_v2.claim_slot_gap.preload",
    )

    # Phase 2: Evaluate caller eligibility and preload scheduling candidates outside DB locks.
    eligibility_map = await load_member_eligibility(
        server_id=server_id,
        user_ids=(actor.user_id,),
        now_utc=read_now,
        membership=membership,
        use_cache=use_cache,
    )
    caller_eligibility = eligibility_map.get(actor.user_id)
    if caller_eligibility is None or not caller_eligibility.is_eligible:
        raise RotationV2ServiceError.member_ineligible(
            user_id=actor.user_id,
            eligibility_failures=caller_eligibility.failures if caller_eligibility is not None else (),
        )
    preloaded: PreloadedRotationCandidates | None = None
    if preload_inputs is not None:
        preloaded = await load_preloaded_candidates(
            server_id=server_id,
            preload_inputs=preload_inputs,
            membership=membership,
            candidate_loader=candidate_loader,
            use_cache=use_cache,
        )

    # Phase 3: Lock rotation, verify gap/exclusivity/stint rules, execute handoff, and handle partial remainder.
    async def _operation(
        uow: RotationUnitOfWork,
    ) -> tuple[ClaimSlotResult, tuple[NonChannelPostCommitEffect, ...]]:
        now = resolve_utc_now(curr_time=now_utc)
        current_block = floor_30m(ts=now)
        auto_start = compute_auto_schedule_start_utc(now_utc=now)
        locked = await resolve_rotation_in_uow(
            uow=uow,
            server_id=server_id,
            ref=rotation,
            lock=True,
            action="claim",
        )
        if locked.status is not RotationStatus.RUNNING or locked.horizon_end_utc is None:
            raise RotationV2ServiceError.rotation_not_running(alias=locked.alias, action="claim")
        await ensure_user_in_roster_in_uow(
            uow=uow,
            server_id=server_id,
            rotation=locked,
            user_id=actor.user_id,
            curr_time=now,
            action="claim",
        )

        horizon_end = ensure_utc_datetime(locked.horizon_end_utc)
        imminent_end = min(auto_start, horizon_end)
        teams = await uow.structure.list_teams(server_id=server_id, rotation_id=locked.id)
        slots = await uow.structure.list_slots(server_id=server_id, rotation_id=locked.id)

        target_fill: RotationFillRequestRecord | None = None
        if fill_request_id is not None:
            target_fill = await uow.fills.get(fill_request_id=fill_request_id)
            if target_fill is None or target_fill.rotation_id != locked.id:
                raise RotationV2ServiceError.fill_request_not_found(fill_request_id=fill_request_id)
            if (
                target_fill.status is not RotationFillStatus.ACTIVE
                or ensure_utc_datetime(target_fill.gap_end_utc) <= now
            ):
                raise RotationV2ServiceError.claim_gap_unavailable(
                    alias=locked.alias,
                    fill_request_id=fill_request_id,
                )
            target_team, target_slot = resolve_slot_from_lists(
                teams=teams,
                slots=slots,
                slot=SlotRef.by_id(target_fill.slot_id),
                alias=locked.alias,
            )
            if slot is not None:
                _, explicit_slot = resolve_slot_from_lists(
                    teams=teams,
                    slots=slots,
                    slot=slot,
                    team=team,
                    alias=locked.alias,
                )
                if explicit_slot.id != target_slot.id:
                    raise ValueError("slot does not match fill_request_id target slot")
            effective_fill_start = max(current_block, ensure_utc_datetime(target_fill.gap_start_utc))
            effective_fill_end = ensure_utc_datetime(target_fill.gap_end_utc)
            if requested_gap_start is not None:
                if not (effective_fill_start <= requested_gap_start < effective_fill_end):
                    raise RotationV2ServiceError.claim_gap_unavailable(
                        alias=locked.alias,
                        slot_id=target_slot.id,
                        slot_name=target_slot.name,
                        team_name=target_team.name,
                        fill_request_id=target_fill.id,
                        start_utc=requested_gap_start,
                    )
                claim_start_utc = requested_gap_start
            else:
                claim_start_utc = effective_fill_start
        else:
            assert slot is not None
            target_team, target_slot = resolve_slot_from_lists(
                teams=teams,
                slots=slots,
                slot=slot,
                team=team,
                alias=locked.alias,
            )
            if requested_gap_start is not None:
                claim_start_utc = requested_gap_start
            else:
                # Pick the earliest active/imminent OPEN or NEEDS_COVER tick on the requested slot.
                if imminent_end <= current_block:
                    raise RotationV2ServiceError.claim_gap_unavailable(
                        alias=locked.alias,
                        slot_id=target_slot.id,
                        slot_name=target_slot.name,
                        team_name=target_team.name,
                    )
                imminent_blocks = await uow.schedule.get_blocks(
                    GetBlocksInput(
                        rotation_id=locked.id,
                        server_id=server_id,
                        start_utc=current_block,
                        end_utc=imminent_end,
                        slot_id=target_slot.id,
                    )
                )
                imminent_by_start = {ensure_utc_datetime(b.block_start_utc): b for b in imminent_blocks}
                chosen_start: datetime | None = None
                for tick in iter_30m_blocks(start_utc=current_block, end_utc=imminent_end):
                    existing = imminent_by_start.get(tick)
                    if existing is None or existing.state is RotationBlockState.NEEDS_COVER:
                        chosen_start = tick
                        break
                if chosen_start is None:
                    raise RotationV2ServiceError.claim_gap_unavailable(
                        alias=locked.alias,
                        slot_id=target_slot.id,
                        slot_name=target_slot.name,
                        team_name=target_team.name,
                    )
                claim_start_utc = chosen_start

        if claim_start_utc < current_block:
            raise RotationV2ServiceError.claim_gap_unavailable(
                alias=locked.alias,
                slot_id=target_slot.id,
                slot_name=target_slot.name,
                team_name=target_team.name,
                fill_request_id=fill_request_id,
                start_utc=claim_start_utc,
            )
        if claim_start_utc >= imminent_end:
            raise RotationV2ServiceError.claim_window_not_imminent(
                alias=locked.alias,
                slot_id=target_slot.id,
                slot_name=target_slot.name,
                team_name=target_team.name,
                start_utc=claim_start_utc,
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
        head_block = slot_map.get(claim_start_utc)
        if head_block is not None and head_block.state is not RotationBlockState.NEEDS_COVER:
            raise RotationV2ServiceError.claim_gap_unavailable(
                alias=locked.alias,
                slot_id=target_slot.id,
                slot_name=target_slot.name,
                team_name=target_team.name,
                fill_request_id=fill_request_id,
                start_utc=claim_start_utc,
            )

        was_needs_cover = head_block is not None
        outgoing_holder_id: int | None = head_block.user_id if head_block is not None else None
        # Ensure a supplied fill request still matches the live block mode and holder so claiming
        # a Needs Cover block cannot leave a stale OPEN fill open (or vice versa).
        if target_fill is not None and target_fill.holder_user_id != outgoing_holder_id:
            raise RotationV2ServiceError.claim_gap_unavailable(
                alias=locked.alias,
                slot_id=target_slot.id,
                slot_name=target_slot.name,
                team_name=target_team.name,
                fill_request_id=target_fill.id,
                start_utc=claim_start_utc,
            )
        if head_block is not None:
            assert outgoing_holder_id is not None
            if outgoing_holder_id == actor.user_id:
                raise RotationV2ServiceError.claim_already_holder(
                    alias=locked.alias,
                    slot_id=target_slot.id,
                    slot_name=target_slot.name,
                    team_name=target_team.name,
                    user_id=actor.user_id,
                )
            # Reject mid-window Needs Cover claims so claiming the tail cannot close the active
            # cover request while stranding an earlier NEEDS_COVER block still held by the player.
            if claim_start_utc > current_block:
                prev_block = slot_map.get(claim_start_utc - BLOCK_STEP)
                if (
                    prev_block is not None
                    and prev_block.user_id == outgoing_holder_id
                    and prev_block.state is RotationBlockState.NEEDS_COVER
                ):
                    raise RotationV2ServiceError.claim_gap_unavailable(
                        alias=locked.alias,
                        slot_id=target_slot.id,
                        slot_name=target_slot.name,
                        team_name=target_team.name,
                        fill_request_id=fill_request_id,
                        start_utc=claim_start_utc,
                    )
            # Walk past starts_new_stint so claiming a Needs Cover window matches build_claimable_gaps
            # and never closes the active holder fill while stranding later NEEDS_COVER blocks.
            cover_blocks = walk_contiguous_user_shift_blocks(
                blocks_by_start=slot_map,
                user_id=outgoing_holder_id,
                start_utc=claim_start_utc,
                allowed_states=(RotationBlockState.NEEDS_COVER,),
                max_blocks=max(1, (horizon_end - claim_start_utc) // BLOCK_STEP),
                stop_on_new_stint=False,
            )
            gap_end_utc = ensure_utc_datetime(cover_blocks[-1].block_start_utc) + BLOCK_STEP
        else:
            cursor = claim_start_utc + BLOCK_STEP
            while cursor < horizon_end and cursor not in slot_map:
                cursor += BLOCK_STEP
            gap_end_utc = cursor
            cover_blocks = ()

        max_gap_blocks = (gap_end_utc - claim_start_utc) // BLOCK_STEP
        claim_end_utc = claim_start_utc + validated_blocks * BLOCK_STEP
        if validated_blocks > max_gap_blocks:
            raise RotationV2ServiceError.claim_exceeds_gap(
                alias=locked.alias,
                slot_id=target_slot.id,
                slot_name=target_slot.name,
                team_name=target_team.name,
                block_count=validated_blocks,
                max_blocks=max_gap_blocks,
                start_utc=claim_start_utc,
                end_utc=gap_end_utc,
            )

        preceding = count_preceding_stint_blocks(
            slot_blocks_by_start=slot_map,
            user_id=actor.user_id,
            before_block_utc=claim_start_utc,
        )
        starts_new_stint = preceding >= MAX_SHIFT_BLOCKS
        effective_preceding = 0 if starts_new_stint else preceding
        following = count_following_stint_blocks(
            slot_blocks_by_start=slot_map,
            user_id=actor.user_id,
            after_block_utc=claim_end_utc - BLOCK_STEP,
        )
        if effective_preceding + validated_blocks + following > MAX_SHIFT_BLOCKS:
            raise RotationV2ServiceError.shift_duration_exceeded(max_hours=MAX_SHIFT_DURATION_HOURS)

        # Enforce server-wide non-overlap across all rotations before mutating state.
        user_conflicts = await uow.schedule.get_user_server_blocks(
            server_id=server_id,
            user_id=actor.user_id,
            start_utc=claim_start_utc,
            end_utc=claim_end_utc,
        )
        if user_conflicts:
            first_conflict = user_conflicts[0]
            conflict_alias = await _resolve_conflict_alias_in_uow(
                uow=uow,
                server_id=server_id,
                locked_rotation=locked,
                conflict_rotation_id=first_conflict.rotation_id,
            )
            raise RotationV2ServiceError.claim_user_conflict(
                user_id=actor.user_id,
                start_utc=ensure_utc_datetime(first_conflict.block_start_utc),
                conflict_rotation_id=first_conflict.rotation_id,
                conflict_alias=conflict_alias,
                alias=locked.alias,
            )

        claim_ticks = iter_30m_blocks(start_utc=claim_start_utc, end_utc=claim_end_utc)

        # Step 1: Close matching active fill requests as FILLED.
        active_fills = await uow.fills.list_active_for_rotation(rotation_id=locked.id)
        closed_fill_ids: list[UUID] = []
        closed_fill_msg_ids: list[int] = []
        remainder_fill_reason = RotationFillReason.ROTATION_STARTED
        remainder_requested_by_user_id: int | None = None
        matched_open_fills: list[RotationFillRequestRecord] = []
        for fill in active_fills:
            if fill.status is not RotationFillStatus.ACTIVE or fill.slot_id != target_slot.id:
                continue
            if was_needs_cover:
                if fill.holder_user_id != outgoing_holder_id:
                    continue
            else:
                if fill.holder_user_id is not None:
                    continue
                fill_start = ensure_utc_datetime(fill.gap_start_utc)
                fill_end = ensure_utc_datetime(fill.gap_end_utc)
                if not (fill_start < claim_end_utc and fill_end > claim_start_utc):
                    continue
                matched_open_fills.append(fill)
            closed = await uow.fills.close(
                CloseFillRequestInput(
                    fill_request_id=fill.id,
                    status=RotationFillStatus.FILLED,
                    curr_time=now,
                )
            )
            closed_fill_ids.append(closed.id)
            if fill.prompt_message_id is not None:
                closed_fill_msg_ids.append(fill.prompt_message_id)
        if matched_open_fills:
            matched_open_fills.sort(key=lambda item: ensure_utc_datetime(item.gap_start_utc))
            remainder_fill_reason = matched_open_fills[0].reason
            remainder_requested_by_user_id = matched_open_fills[0].requested_by_user_id

        # Step 2: Close outgoing holder's active playtime session on this slot, plus any stale
        # un-reconciled session on this slot or held by the claimer on another slot in this
        # locked rotation, so claims never over-credit gaps or defer into backdated starts.
        closed_outgoing_session: RotationPlaytimeSessionRecord | None = None
        if claim_start_utc == current_block:
            active_sessions = await uow.playtime.list_active_for_rotation(rotation_id=locked.id)
            for active_session in active_sessions:
                if active_session.slot_id == target_slot.id:
                    if was_needs_cover and active_session.user_id == outgoing_holder_id:
                        closed_outgoing_session = await close_playtime_session_in_uow(
                            uow=uow,
                            session=active_session,
                            ended_at=now,
                            end_reason=RotationPlaytimeEndReason.CLAIMED_HANDOFF,
                        )
                    else:
                        await _close_stale_session_at_continuity_end_in_uow(
                            uow=uow,
                            server_id=server_id,
                            rotation_id=locked.id,
                            session=active_session,
                            slot_map=slot_map,
                            lookback_start=lookback_start,
                            current_block=current_block,
                            now_utc=now,
                        )
                elif active_session.user_id == actor.user_id:
                    await _close_stale_session_at_continuity_end_in_uow(
                        uow=uow,
                        server_id=server_id,
                        rotation_id=locked.id,
                        session=active_session,
                        slot_map={},
                        lookback_start=lookback_start,
                        current_block=current_block,
                        now_utc=now,
                    )

        # Step 3: Upsert claimed blocks locked as CONFIRMED with source=CLAIM.
        block_writes = tuple(
            RotationBlockWrite(
                slot_id=target_slot.id,
                block_start_utc=tick,
                user_id=actor.user_id,
                source=RotationBlockSource.CLAIM,
                state=RotationBlockState.CONFIRMED,
                starts_new_stint=(idx == 0 and starts_new_stint),
            )
            for idx, tick in enumerate(claim_ticks)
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
                conflict_alias = await _resolve_conflict_alias_in_uow(
                    uow=uow,
                    server_id=server_id,
                    locked_rotation=locked,
                    conflict_rotation_id=err.conflict_rotation_id,
                )
                raise RotationV2ServiceError.claim_user_conflict(
                    user_id=actor.user_id,
                    start_utc=err.block_start_utc,
                    conflict_rotation_id=err.conflict_rotation_id,
                    conflict_alias=conflict_alias,
                    alias=locked.alias,
                ) from err
            raise
        for row in written_blocks:
            slot_map[ensure_utc_datetime(row.block_start_utc)] = row

        # Step 4: Clear claimer's opt-outs on the claimed blocks (claims bypass opt-outs).
        await uow.schedule.delete_opt_outs(
            DeleteOptOutsInput(
                rotation_id=locked.id,
                user_id=actor.user_id,
                block_starts_utc=claim_ticks,
            )
        )

        # Step 5: Cancel redundant check-in if the claimer already holds a seamless UNCONFIRMED shift after claim.
        cancelled_checkin_ids: list[UUID] = []
        cancelled_checkin_msg_ids: list[int] = []
        next_after_claim = slot_map.get(claim_end_utc)
        if (
            next_after_claim is not None
            and next_after_claim.user_id == actor.user_id
            and next_after_claim.state is RotationBlockState.UNCONFIRMED
            and not next_after_claim.starts_new_stint
        ):
            active_checkins = await uow.checkins.list_active_for_rotation(rotation_id=locked.id)
            for checkin in active_checkins:
                if (
                    checkin.status is RotationCheckinStatus.PINGED
                    and checkin.slot_id == target_slot.id
                    and checkin.user_id == actor.user_id
                    and ensure_utc_datetime(checkin.shift_start_utc) == claim_end_utc
                ):
                    resolved_ci = await uow.checkins.resolve(
                        ResolveCheckinInput(
                            checkin_id=checkin.id,
                            status=RotationCheckinStatus.CANCELLED,
                            resolved_at=now,
                        )
                    )
                    cancelled_checkin_ids.append(resolved_ci.id)
                    if checkin.message_id is not None:
                        cancelled_checkin_msg_ids.append(checkin.message_id)

        # Step 6: Start claimer's playtime session immediately if active now, or emit future boundary wake.
        started_claimer_session: RotationPlaytimeSessionRecord | None = None
        deferred_playtime_conflict = False
        wake_effects: list[NonChannelPostCommitEffect] = []
        if claim_start_utc == current_block:
            try:
                started_claimer_session = await start_playtime_session_in_uow(
                    uow=uow,
                    server_id=server_id,
                    rotation_id=locked.id,
                    slot_id=target_slot.id,
                    user_id=actor.user_id,
                    started_at=now,
                    now_utc=now,
                )
            except RotationPlaytimeSessionConflictError as err:
                if err.conflict_kind is not RotationExclusivityConflictKind.SERVER_USER:
                    raise
                deferred_playtime_conflict = True
                wake_effects.append(
                    SchedulerWakeEffect(
                        wake_kind=RotationWakeKind.PLAYTIME_BOUNDARY,
                        wake_at_utc=now,
                        rotation_id=locked.id,
                    )
                )
            stint_end = _find_earliest_stint_end(
                slot_map=slot_map,
                user_id=actor.user_id,
                claim_start_utc=claim_start_utc,
                claim_end_utc=claim_end_utc,
                horizon_end_utc=horizon_end,
            )
            wake_effects.append(
                SchedulerWakeEffect(
                    wake_kind=RotationWakeKind.PLAYTIME_BOUNDARY,
                    wake_at_utc=stint_end,
                    rotation_id=locked.id,
                )
            )
        else:
            wake_effects.append(
                SchedulerWakeEffect(
                    wake_kind=RotationWakeKind.PLAYTIME_BOUNDARY,
                    wake_at_utc=claim_start_utc,
                    rotation_id=locked.id,
                )
            )

        # Step 7: Release outgoing holder / re-cover any uncovered partial remainder.
        scoped_preload = scoped_preload_candidates(preloaded=preloaded, rotation_id=locked.id)
        updated_rotation = locked
        remainder_vacate_result: VacateBlocksResult | None = None
        opened_remainder_fills: tuple[OpenedFillRequest, ...] = ()
        reverted_holder_tail: tuple[RotationBlockRecord, ...] = ()

        if was_needs_cover and outgoing_holder_id is not None:
            await uow.schedule.record_opt_outs(
                RecordOptOutsInput(
                    opt_outs=tuple(
                        RotationOptOutWrite(
                            rotation_id=locked.id,
                            user_id=outgoing_holder_id,
                            block_start_utc=tick,
                            reason=RotationOptOutReason.COVER_REQUESTED,
                        )
                        for tick in claim_ticks
                    ),
                    curr_time=now,
                )
            )
            if claim_end_utc < gap_end_utc:
                remaining_cover = tuple(
                    block for block in cover_blocks if ensure_utc_datetime(block.block_start_utc) >= claim_end_utc
                )
                remainder_vacate_result = await vacate_blocks_in_uow(
                    uow=uow,
                    server_id=server_id,
                    locked_rotation=updated_rotation,
                    spec=VacateBlocksSpec(
                        reason=RotationBlockVacateReason.COVER_REQUESTED,
                        blocks_to_vacate=remaining_cover,
                        now_utc=now,
                        opt_out_reason=RotationOptOutReason.COVER_REQUESTED,
                        playtime_end_reason=None,
                        fill_reason=RotationFillReason.COVER_REQUESTED,
                        requested_by_user_id=outgoing_holder_id,
                        excluded_user_ids=frozenset({outgoing_holder_id}),
                        fill_excluded_user_ids=frozenset({actor.user_id}),
                        reschedule_future=True,
                        open_imminent_fills=True,
                    ),
                    membership=membership,
                    candidate_loader=candidate_loader,
                    preloaded_candidates=scoped_preload,
                    use_cache=use_cache,
                )
                updated_rotation = remainder_vacate_result.rotation
                opened_remainder_fills = remainder_vacate_result.opened_fills
                wake_effects.extend(remainder_vacate_result.effects)

            reverted_holder_tail, tail_wakes = await revert_returning_tail_to_unconfirmed_in_uow(
                uow=uow,
                server_id=server_id,
                locked_rotation=updated_rotation,
                slot_id=target_slot.id,
                user_id=outgoing_holder_id,
                tail_start_utc=gap_end_utc,
                now_utc=now,
            )
            wake_effects.extend(tail_wakes)
        elif not was_needs_cover and (
            claim_end_utc < min(auto_start, gap_end_utc) or (closed_fill_ids and claim_start_utc > current_block)
        ):
            open_result = await open_imminent_open_fills_in_uow(
                uow=uow,
                server_id=server_id,
                locked_rotation=updated_rotation,
                slot_ids=(target_slot.id,),
                reason=remainder_fill_reason,
                now_utc=now,
                requested_by_user_id=remainder_requested_by_user_id,
                excluded_user_ids_by_slot={target_slot.id: frozenset({actor.user_id})},
                carry_pinged_fills=matched_open_fills,
                membership=membership,
                candidate_loader=candidate_loader,
                preloaded_candidates=scoped_preload,
                use_cache=use_cache,
            )
            opened_remainder_fills = open_result.opened_fills
            wake_effects.extend(open_result.effects)

        wake_effects.append(
            StickyBoardEffect(
                server_id=server_id,
                channel_id=updated_rotation.channel_id,
                rotation_id=updated_rotation.id,
            )
        )
        effects = merge_post_commit_effects(wake_effects)
        await uow.commit()
        return (
            ClaimSlotResult(
                rotation=updated_rotation,
                slot=target_slot,
                team_name=target_team.name,
                claimer_user_id=actor.user_id,
                claim_start_utc=claim_start_utc,
                claim_end_utc=claim_end_utc,
                block_count=validated_blocks,
                was_needs_cover=was_needs_cover,
                outgoing_holder_user_id=outgoing_holder_id,
                starts_new_stint=starts_new_stint,
                written_blocks=written_blocks,
                closed_outgoing_session=closed_outgoing_session,
                started_claimer_session=started_claimer_session,
                deferred_playtime_conflict=deferred_playtime_conflict,
                closed_fill_ids=tuple(dict.fromkeys(closed_fill_ids)),
                closed_fill_message_ids=tuple(dict.fromkeys(closed_fill_msg_ids)),
                cancelled_checkin_ids=tuple(dict.fromkeys(cancelled_checkin_ids)),
                cancelled_checkin_message_ids=tuple(dict.fromkeys(cancelled_checkin_msg_ids)),
                remainder_vacate_result=remainder_vacate_result,
                opened_remainder_fills=opened_remainder_fills,
                reverted_holder_tail_blocks=reverted_holder_tail,
            ),
            effects,
        )

    result, effect_result = await run_uow_with_post_commit_effects(
        operation=_operation,
        dispatcher=dispatcher,
        uow_factory=uow_factory,
        operation_name="rotation_v2.claim_slot_gap",
    )
    return replace(result, effect_result=effect_result)
