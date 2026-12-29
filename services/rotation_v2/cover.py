"""Cover request, Keep, and Drop interactive shift services for rotation v2."""

from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum
from uuid import UUID

from data.common.validators import ensure_utc_datetime, validate_positive_snowflake
from data.rotation_v2.constants import (
    RotationBlockState,
    RotationCheckinStatus,
    RotationFillReason,
    RotationFillStatus,
    RotationOptOutReason,
    RotationPlaytimeEndReason,
    RotationStatus,
)
from data.rotation_v2.grid import BLOCK_STEP, floor_30m
from data.rotation_v2.protocols import RotationUnitOfWork, RotationUnitOfWorkFactory
from data.rotation_v2.types import (
    RotationBlockRecord,
    RotationFillRequestRecord,
    RotationRecord,
    RotationSlotRecord,
)
from data.rotation_v2.uow import run_uow_with_retry
from data.rotation_v2.validators import (
    CloseFillRequestInput,
    GetBlocksInput,
    GetRotationInput,
    ResolveCheckinInput,
    UpdateBlocksStateInput,
)
from data.user_settings.queries import get_user_settings
from services.availability.errors import AvailabilityError
from services.rotation_v2.common import (
    RotationActor,
    RotationRef,
    build_get_rotation_input,
    ensure_leader_or_admin_in_uow,
    resolve_rotation_in_uow,
    run_uow_with_post_commit_effects,
)
from services.rotation_v2.constants import RotationBlockVacateReason
from services.rotation_v2.effects import (
    EffectDispatchResult,
    NonChannelPostCommitEffect,
    RotationEffectDispatcher,
    StickyBoardEffect,
    merge_post_commit_effects,
)
from services.rotation_v2.eligibility import (
    SchedulingCandidateLoaderProtocol,
    ServerMembershipSnapshot,
    validate_membership_server,
)
from services.rotation_v2.errors import RotationV2ServiceError
from services.rotation_v2.fills import (
    OpenedFillRequest,
    create_and_ping_fill_request_in_uow,
    rank_fill_candidates_in_uow,
)
from services.rotation_v2.grid import (
    compute_auto_schedule_start_utc,
    iter_30m_blocks,
    resolve_fill_ping_target_block,
    resolve_utc_now,
)
from services.rotation_v2.scheduling import (
    RotationPreloadInputs,
    load_preloaded_candidates,
    read_preload_inputs_in_uow,
)
from services.rotation_v2.shift_helpers import (
    needs_timezone_for_cover_inputs,
    parse_cover_duration,
    parse_rotation_when,
    require_slot_meta_in_uow,
    revert_returning_tail_to_unconfirmed_in_uow,
    scoped_preload_candidates,
    walk_contiguous_user_shift_blocks,
)
from services.rotation_v2.vacate import VacateBlocksResult, VacateBlocksSpec, vacate_blocks_in_uow


class CoverRequestMode(StrEnum):
    """Behavior selected for a `/rotation cover` request based on start time and active state."""

    ACTIVE_NEEDS_COVER = "active_needs_cover"
    IMMINENT_OPEN = "imminent_open"
    FUTURE_RELEASE = "future_release"


@dataclass(frozen=True, slots=True)
class RequestCoverResult:
    """Outcome of requesting immediate cover or releasing an imminent/future shift window."""

    rotation: RotationRecord
    slot: RotationSlotRecord
    team_name: str
    mode: CoverRequestMode
    start_utc: datetime
    end_utc: datetime
    block_count: int
    opened_fill: OpenedFillRequest | None = None
    vacate_result: VacateBlocksResult | None = None
    reverted_tail_blocks: tuple[RotationBlockRecord, ...] = ()
    cancelled_fill_ids: tuple[UUID, ...] = ()
    cancelled_fill_message_ids: tuple[int, ...] = ()
    cancelled_checkin_ids: tuple[UUID, ...] = ()
    cancelled_checkin_message_ids: tuple[int, ...] = ()
    effect_result: EffectDispatchResult | None = None


@dataclass(frozen=True, slots=True)
class KeepCoverResult:
    """Outcome of the active holder cancelling a `Needs Cover` search and keeping their shift."""

    rotation: RotationRecord
    fill_request: RotationFillRequestRecord
    slot: RotationSlotRecord
    team_name: str
    restored_blocks: tuple[RotationBlockRecord, ...]
    cancelled_fill_message_id: int | None = None
    effect_result: EffectDispatchResult | None = None


@dataclass(frozen=True, slots=True)
class DropCoverContext:
    """Authorized active `Needs Cover` snapshot used to render the Drop confirmation prompt."""

    rotation: RotationRecord
    fill_request: RotationFillRequestRecord
    slot: RotationSlotRecord
    team_name: str
    has_multiple_teams: bool


@dataclass(frozen=True, slots=True)
class DropCoverResult:
    """Outcome of dropping an active `Needs Cover` shift and opening/rescheduling its blocks."""

    rotation: RotationRecord
    fill_request: RotationFillRequestRecord
    slot: RotationSlotRecord
    team_name: str
    vacate_result: VacateBlocksResult
    reverted_tail_blocks: tuple[RotationBlockRecord, ...] = ()
    cancelled_fill_message_id: int | None = None
    effect_result: EffectDispatchResult | None = None


def _has_active_block_at(
    *,
    blocks: tuple[RotationBlockRecord, ...],
    block_start_utc: datetime,
) -> bool:
    return any(
        ensure_utc_datetime(block.block_start_utc) == block_start_utc
        and block.state is not RotationBlockState.UNCONFIRMED
        for block in blocks
    )


async def _validate_active_holder_fill_for_actor_in_uow(
    *,
    uow: RotationUnitOfWork,
    rotation: RotationRecord,
    fill: RotationFillRequestRecord,
    actor: RotationActor,
    now_utc: datetime,
    action: str,
    holder_only: bool,
) -> int:
    """Validates running state, active non-expired holder-backed fill, and caller authorization."""
    if rotation.status is not RotationStatus.RUNNING:
        raise RotationV2ServiceError.rotation_not_running(alias=rotation.alias, action=action)
    if fill.status is not RotationFillStatus.ACTIVE:
        raise RotationV2ServiceError.fill_request_already_closed(
            fill_request_id=fill.id,
            fill_status=fill.status,
        )
    if ensure_utc_datetime(fill.gap_end_utc) <= now_utc:
        raise RotationV2ServiceError.fill_request_already_closed(
            fill_request_id=fill.id,
            fill_status=RotationFillStatus.EXPIRED,
        )
    if fill.holder_user_id is None:
        raise RotationV2ServiceError.fill_request_not_holder_backed(fill_request_id=fill.id)
    if actor.user_id != fill.holder_user_id:
        if holder_only:
            raise RotationV2ServiceError.fill_not_holder(
                fill_request_id=fill.id,
                user_id=actor.user_id,
            )
        await ensure_leader_or_admin_in_uow(
            uow=uow,
            rotation=rotation,
            actor=actor,
            action=action,
        )
    return fill.holder_user_id


async def request_cover(
    *,
    server_id: int,
    actor: RotationActor,
    rotation: RotationRef,
    raw_when: str | None = None,
    raw_duration: str | None = None,
    now_utc: datetime | None = None,
    membership: ServerMembershipSnapshot | None = None,
    dispatcher: RotationEffectDispatcher | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
    candidate_loader: SchedulingCandidateLoaderProtocol | None = None,
    use_cache: bool = True,
) -> RequestCoverResult:
    """Requests immediate `Needs Cover` or releases an imminent/future portion of the caller's shift."""
    build_get_rotation_input(server_id=server_id, ref=rotation)
    validate_membership_server(server_id=server_id, membership=membership)
    read_now = resolve_utc_now(curr_time=now_utc)
    requires_timezone = needs_timezone_for_cover_inputs(raw_when=raw_when, raw_duration=raw_duration)
    raw_when_is_now = not needs_timezone_for_cover_inputs(raw_when=raw_when, raw_duration=None)

    # Phase 1: Validate running state, caller has scheduled blocks, and gather preload inputs outside locks.
    async def _preload_read(uow: RotationUnitOfWork) -> RotationPreloadInputs | None:
        loaded = await resolve_rotation_in_uow(
            uow=uow,
            server_id=server_id,
            ref=rotation,
            lock=False,
            action="cover",
        )
        if loaded.status is not RotationStatus.RUNNING or loaded.horizon_end_utc is None:
            raise RotationV2ServiceError.rotation_not_running(alias=loaded.alias, action="cover")
        current_block = floor_30m(ts=read_now)
        horizon_end = ensure_utc_datetime(loaded.horizon_end_utc)
        caller_blocks = (
            await uow.schedule.get_blocks(
                GetBlocksInput(
                    rotation_id=loaded.id,
                    server_id=server_id,
                    start_utc=current_block,
                    end_utc=horizon_end,
                    user_id=actor.user_id,
                )
            )
            if horizon_end > current_block
            else ()
        )
        if not caller_blocks:
            raise RotationV2ServiceError.no_scheduled_blocks(alias=loaded.alias, user_id=actor.user_id)
        if raw_when_is_now and not _has_active_block_at(blocks=caller_blocks, block_start_utc=current_block):
            raise RotationV2ServiceError.not_in_active_shift(alias=loaded.alias, user_id=actor.user_id)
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
        operation_name="rotation_v2.request_cover.preload",
    )

    # Phase 2: Load timezone only when wall-clock inputs require it, parse inputs, and preload candidates.
    caller_tz: str | None = None
    if requires_timezone:
        settings = await get_user_settings(user_id=actor.user_id, use_cache=use_cache)
        if settings.timezone is None:
            raise AvailabilityError.timezone_required(user_id=actor.user_id, action="cover")
        caller_tz = settings.timezone

    parsed_when = parse_rotation_when(
        raw_when=raw_when,
        now_utc=read_now,
        timezone=caller_tz,
    )
    parsed_duration = parse_cover_duration(
        raw_duration=raw_duration,
        start_block_utc=parsed_when.block_start_utc,
        timezone=caller_tz,
    )
    preloaded = await load_preloaded_candidates(
        server_id=server_id,
        preload_inputs=preload_inputs,
        membership=membership,
        candidate_loader=candidate_loader,
        use_cache=use_cache,
    )

    # Phase 3: Lock rotation, verify assigned blocks authoritatively, and execute the matching cover mode.
    async def _operation(
        uow: RotationUnitOfWork,
    ) -> tuple[RequestCoverResult, tuple[NonChannelPostCommitEffect, ...]]:
        now = resolve_utc_now(curr_time=now_utc)
        current_block = floor_30m(ts=now)
        auto_start = compute_auto_schedule_start_utc(now_utc=now)
        locked = await resolve_rotation_in_uow(
            uow=uow,
            server_id=server_id,
            ref=rotation,
            lock=True,
            action="cover",
        )
        if locked.status is not RotationStatus.RUNNING or locked.horizon_end_utc is None:
            raise RotationV2ServiceError.rotation_not_running(alias=locked.alias, action="cover")

        horizon_end = ensure_utc_datetime(locked.horizon_end_utc)
        caller_blocks = (
            await uow.schedule.get_blocks(
                GetBlocksInput(
                    rotation_id=locked.id,
                    server_id=server_id,
                    start_utc=current_block,
                    end_utc=horizon_end,
                    user_id=actor.user_id,
                )
            )
            if horizon_end > current_block
            else ()
        )
        if not caller_blocks:
            raise RotationV2ServiceError.no_scheduled_blocks(alias=locked.alias, user_id=actor.user_id)
        if parsed_when.is_now and not _has_active_block_at(blocks=caller_blocks, block_start_utc=current_block):
            raise RotationV2ServiceError.not_in_active_shift(alias=locked.alias, user_id=actor.user_id)

        start_block = current_block if parsed_when.is_now else parsed_when.block_start_utc
        effective_duration = parsed_duration
        if parsed_when.is_now and start_block != parsed_when.block_start_utc:
            # Re-resolve duration (e.g. "until 7:30") against the locked start block so a
            # 30-minute boundary crossing between Phase 2 and Phase 3 cannot shift end_block.
            effective_duration = parse_cover_duration(
                raw_duration=raw_duration,
                start_block_utc=start_block,
                timezone=caller_tz,
            )
        requested_end = (
            start_block + effective_duration.block_count * BLOCK_STEP
            if not effective_duration.cover_all and effective_duration.block_count is not None
            else start_block + BLOCK_STEP
        )
        start_block_record = next(
            (block for block in caller_blocks if ensure_utc_datetime(block.block_start_utc) == start_block),
            None,
        )
        if start_block_record is None:
            raise RotationV2ServiceError.cover_blocks_not_assigned(
                alias=locked.alias,
                user_id=actor.user_id,
                start_utc=start_block,
                end_utc=requested_end,
            )

        target_slot_id = start_block_record.slot_id
        team_name, target_slot = await require_slot_meta_in_uow(
            uow=uow,
            server_id=server_id,
            rotation_id=locked.id,
            slot_id=target_slot_id,
            alias=locked.alias,
        )

        slot_blocks_by_start = {
            ensure_utc_datetime(block.block_start_utc): block
            for block in caller_blocks
            if block.slot_id == target_slot_id
        }
        if effective_duration.cover_all:
            target_blocks = walk_contiguous_user_shift_blocks(
                blocks_by_start=slot_blocks_by_start,
                user_id=actor.user_id,
                start_utc=start_block,
            )
            end_block = ensure_utc_datetime(target_blocks[-1].block_start_utc) + BLOCK_STEP
        else:
            end_block = requested_end
            requested_ticks = iter_30m_blocks(start_utc=start_block, end_utc=end_block)
            missing_tick = any(tick not in slot_blocks_by_start for tick in requested_ticks)
            if missing_tick:
                raise RotationV2ServiceError.cover_blocks_not_assigned(
                    alias=locked.alias,
                    user_id=actor.user_id,
                    start_utc=start_block,
                    end_utc=end_block,
                )
            target_blocks = tuple(slot_blocks_by_start[tick] for tick in requested_ticks)

        scoped_preload = scoped_preload_candidates(preloaded=preloaded, rotation_id=locked.id)
        is_active_cover = (
            start_block == current_block and start_block_record.state is not RotationBlockState.UNCONFIRMED
        )

        # Mode 1: Active cover keeps the holder assigned (and earning playtime) while searching for cover.
        if is_active_cover:
            active_fills = await uow.fills.list_active_for_rotation(rotation_id=locked.id)
            slot_active_fills = [
                fill
                for fill in active_fills
                if fill.status is RotationFillStatus.ACTIVE and fill.slot_id == target_slot_id
            ]
            existing_holder_fills = [fill for fill in slot_active_fills if fill.holder_user_id == actor.user_id]
            all_already_needs_cover = all(block.state is RotationBlockState.NEEDS_COVER for block in target_blocks)
            for existing in existing_holder_fills:
                if (
                    all_already_needs_cover
                    and ensure_utc_datetime(existing.gap_end_utc) > now
                    and ensure_utc_datetime(existing.gap_start_utc) <= start_block
                    and ensure_utc_datetime(existing.gap_end_utc) >= end_block
                ):
                    raise RotationV2ServiceError.cover_already_active(
                        alias=locked.alias,
                        slot_id=target_slot_id,
                        slot_name=target_slot.name,
                        team_name=team_name,
                        fill_request_id=existing.id,
                    )

            target_block = resolve_fill_ping_target_block(
                gap_start_utc=start_block,
                gap_end_utc=end_block,
                now_utc=now,
            )
            # Close any expired active fill on this slot, any stale foreign holder fill blocking
            # uq_rotation_fill_requests_active_slot_holder, the caller's own prior fill, and any
            # overlapping active OPEN fill blocking excl_rotation_fill_requests_active_slot_gap.
            carry_pinged: list[int] = []
            cancelled_fill_ids: list[UUID] = []
            cancelled_fill_msg_ids: list[int] = []
            for existing in slot_active_fills:
                is_expired = ensure_utc_datetime(existing.gap_end_utc) <= now
                is_holder_fill = existing.holder_user_id is not None
                overlaps_window = (
                    ensure_utc_datetime(existing.gap_start_utc) < end_block
                    and ensure_utc_datetime(existing.gap_end_utc) > start_block
                )
                if not is_expired and not is_holder_fill and not overlaps_window:
                    continue
                if (
                    not is_expired
                    and existing.holder_user_id == actor.user_id
                    and target_block is not None
                    and ensure_utc_datetime(existing.current_target_block_utc) == target_block
                ):
                    carry_pinged.extend(existing.pinged_user_ids)
                close_status = RotationFillStatus.EXPIRED if is_expired else RotationFillStatus.CANCELLED
                closed = await uow.fills.close(
                    CloseFillRequestInput(
                        fill_request_id=existing.id,
                        status=close_status,
                        curr_time=now,
                    )
                )
                cancelled_fill_ids.append(closed.id)
                if existing.prompt_message_id is not None:
                    cancelled_fill_msg_ids.append(existing.prompt_message_id)
            carry_pinged_ordered = tuple(dict.fromkeys(carry_pinged))

            # Cancel any active check-in overlapping this active cover request.
            cancelled_checkin_ids: list[UUID] = []
            cancelled_checkin_msg_ids: list[int] = []
            active_checkins = await uow.checkins.list_active_for_rotation(rotation_id=locked.id)
            for checkin in active_checkins:
                if (
                    checkin.status is RotationCheckinStatus.PINGED
                    and checkin.slot_id == target_slot_id
                    and checkin.user_id == actor.user_id
                    and ensure_utc_datetime(checkin.shift_start_utc) < end_block
                    and ensure_utc_datetime(checkin.shift_end_utc) > start_block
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

            await uow.schedule.update_blocks_state(
                UpdateBlocksStateInput(
                    rotation_id=locked.id,
                    server_id=server_id,
                    slot_id=target_slot_id,
                    block_starts_utc=tuple(ensure_utc_datetime(block.block_start_utc) for block in target_blocks),
                    new_state=RotationBlockState.NEEDS_COVER,
                    curr_time=now,
                )
            )

            ranking = None
            if target_block is not None:
                ranking = await rank_fill_candidates_in_uow(
                    uow=uow,
                    server_id=server_id,
                    rotation_id=locked.id,
                    slot_id=target_slot_id,
                    target_block_utc=target_block,
                    now_utc=now,
                    holder_user_id=actor.user_id,
                    excluded_user_ids=(actor.user_id,),
                    already_pinged_user_ids=carry_pinged_ordered,
                    membership=membership,
                    candidate_loader=candidate_loader,
                    preloaded_candidates=scoped_preload,
                    use_cache=use_cache,
                )
            opened_fill, wakes = await create_and_ping_fill_request_in_uow(
                uow=uow,
                rotation_id=locked.id,
                slot=target_slot,
                team_name=team_name,
                reason=RotationFillReason.COVER_REQUESTED,
                gap_start_utc=start_block,
                gap_end_utc=end_block,
                current_target_block_utc=target_block or start_block,
                ranking=ranking,
                now_utc=now,
                holder_user_id=actor.user_id,
                requested_by_user_id=actor.user_id,
                carry_pinged_user_ids=carry_pinged_ordered,
            )
            effects = merge_post_commit_effects(
                wakes,
                (
                    StickyBoardEffect(
                        server_id=server_id,
                        channel_id=locked.channel_id,
                        rotation_id=locked.id,
                    ),
                ),
            )
            await uow.commit()
            return (
                RequestCoverResult(
                    rotation=locked,
                    slot=target_slot,
                    team_name=team_name,
                    mode=CoverRequestMode.ACTIVE_NEEDS_COVER,
                    start_utc=start_block,
                    end_utc=end_block,
                    block_count=len(target_blocks),
                    opened_fill=opened_fill,
                    cancelled_fill_ids=tuple(dict.fromkeys(cancelled_fill_ids)),
                    cancelled_fill_message_ids=tuple(dict.fromkeys(cancelled_fill_msg_ids)),
                    cancelled_checkin_ids=tuple(dict.fromkeys(cancelled_checkin_ids)),
                    cancelled_checkin_message_ids=tuple(dict.fromkeys(cancelled_checkin_msg_ids)),
                ),
                effects,
            )

        # Mode 2 (imminent pre-start) opens an OPEN gap directly; Mode 3 (future) quietly reschedules.
        # Always pass fill_reason + open_imminent_fills=True so releasing the future tail of an
        # active Needs Cover window still preserves and shrinks its active holder-backed fill
        # (Phase 8 skips OPEN fill creation automatically when no imminent block was vacated).
        is_imminent = start_block < auto_start
        mode = CoverRequestMode.IMMINENT_OPEN if is_imminent else CoverRequestMode.FUTURE_RELEASE
        vacate_result = await vacate_blocks_in_uow(
            uow=uow,
            server_id=server_id,
            locked_rotation=locked,
            spec=VacateBlocksSpec(
                reason=RotationBlockVacateReason.COVER_REQUESTED,
                blocks_to_vacate=target_blocks,
                now_utc=now,
                opt_out_reason=RotationOptOutReason.COVER_REQUESTED,
                playtime_end_reason=None,
                fill_reason=RotationFillReason.COVER_REQUESTED,
                requested_by_user_id=actor.user_id,
                excluded_user_ids=frozenset({actor.user_id}),
                reschedule_future=True,
                open_imminent_fills=True,
            ),
            membership=membership,
            candidate_loader=candidate_loader,
            preloaded_candidates=scoped_preload,
            use_cache=use_cache,
        )
        reverted_tail, tail_wakes = await revert_returning_tail_to_unconfirmed_in_uow(
            uow=uow,
            server_id=server_id,
            locked_rotation=vacate_result.rotation,
            slot_id=target_slot_id,
            user_id=actor.user_id,
            tail_start_utc=end_block,
            now_utc=now,
        )
        # Pick the OPEN fill covering the requested imminent span (skipping any shrunken holder-backed
        # fill that vacate_blocks_in_uow may have placed earlier in opened_fills).
        opened_open_fill = next(
            (
                opened
                for opened in vacate_result.opened_fills
                if opened.fill_request.holder_user_id is None
                and opened.fill_request.slot_id == target_slot_id
                and ensure_utc_datetime(opened.fill_request.gap_start_utc) < end_block
                and ensure_utc_datetime(opened.fill_request.gap_end_utc) > start_block
            ),
            None,
        )
        effects = merge_post_commit_effects(vacate_result.effects, tail_wakes)
        await uow.commit()
        return (
            RequestCoverResult(
                rotation=vacate_result.rotation,
                slot=target_slot,
                team_name=team_name,
                mode=mode,
                start_utc=start_block,
                end_utc=end_block,
                block_count=len(target_blocks),
                opened_fill=opened_open_fill,
                vacate_result=vacate_result,
                reverted_tail_blocks=reverted_tail,
                cancelled_fill_ids=vacate_result.cancelled_fill_ids,
                cancelled_fill_message_ids=vacate_result.cancelled_fill_message_ids,
                cancelled_checkin_ids=vacate_result.cancelled_checkin_ids,
                cancelled_checkin_message_ids=vacate_result.cancelled_checkin_message_ids,
            ),
            effects,
        )

    result, effect_result = await run_uow_with_post_commit_effects(
        operation=_operation,
        dispatcher=dispatcher,
        uow_factory=uow_factory,
        operation_name="rotation_v2.request_cover",
    )
    return replace(result, effect_result=effect_result)


async def keep_cover(
    *,
    server_id: int,
    actor: RotationActor,
    fill_request_id: UUID,
    now_utc: datetime | None = None,
    dispatcher: RotationEffectDispatcher | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> KeepCoverResult:
    """Cancels an active holder-backed cover request and restores its blocks to `CONFIRMED` (holder only)."""
    validate_positive_snowflake(value=server_id, field_name="server_id")

    async def _operation(
        uow: RotationUnitOfWork,
    ) -> tuple[KeepCoverResult, tuple[NonChannelPostCommitEffect, ...]]:
        now = resolve_utc_now(curr_time=now_utc)
        current_block = floor_30m(ts=now)
        initial = await uow.fills.get(fill_request_id=fill_request_id)
        if initial is None:
            raise RotationV2ServiceError.fill_request_not_found(fill_request_id=fill_request_id)

        locked = await uow.rotations.lock_for_update(server_id=server_id, rotation_id=initial.rotation_id)
        if locked is None:
            raise RotationV2ServiceError.fill_request_not_found(fill_request_id=fill_request_id)

        fill = await uow.fills.get(fill_request_id=fill_request_id)
        if fill is None:
            raise RotationV2ServiceError.fill_request_not_found(fill_request_id=fill_request_id)
        await _validate_active_holder_fill_for_actor_in_uow(
            uow=uow,
            rotation=locked,
            fill=fill,
            actor=actor,
            now_utc=now,
            action="cover_keep",
            holder_only=True,
        )

        team_name, slot = await require_slot_meta_in_uow(
            uow=uow,
            server_id=server_id,
            rotation_id=locked.id,
            slot_id=fill.slot_id,
            alias=locked.alias,
        )

        closed_fill = await uow.fills.close(
            CloseFillRequestInput(
                fill_request_id=fill.id,
                status=RotationFillStatus.CANCELLED,
                curr_time=now,
            )
        )

        restore_start = max(current_block, ensure_utc_datetime(fill.gap_start_utc))
        gap_end = ensure_utc_datetime(fill.gap_end_utc)
        restored_blocks: tuple[RotationBlockRecord, ...] = ()
        if restore_start < gap_end:
            slot_blocks = await uow.schedule.get_blocks(
                GetBlocksInput(
                    rotation_id=locked.id,
                    server_id=server_id,
                    start_utc=restore_start,
                    end_utc=gap_end,
                    slot_id=fill.slot_id,
                    user_id=fill.holder_user_id,
                )
            )
            cover_starts = tuple(
                ensure_utc_datetime(block.block_start_utc)
                for block in slot_blocks
                if block.state is RotationBlockState.NEEDS_COVER
            )
            if cover_starts:
                restored_blocks = await uow.schedule.update_blocks_state(
                    UpdateBlocksStateInput(
                        rotation_id=locked.id,
                        server_id=server_id,
                        slot_id=fill.slot_id,
                        block_starts_utc=cover_starts,
                        new_state=RotationBlockState.CONFIRMED,
                        curr_time=now,
                    )
                )

        effects: tuple[NonChannelPostCommitEffect, ...] = (
            StickyBoardEffect(
                server_id=server_id,
                channel_id=locked.channel_id,
                rotation_id=locked.id,
            ),
        )
        await uow.commit()
        return (
            KeepCoverResult(
                rotation=locked,
                fill_request=closed_fill,
                slot=slot,
                team_name=team_name,
                restored_blocks=restored_blocks,
                cancelled_fill_message_id=fill.prompt_message_id,
            ),
            effects,
        )

    result, effect_result = await run_uow_with_post_commit_effects(
        operation=_operation,
        dispatcher=dispatcher,
        uow_factory=uow_factory,
        operation_name="rotation_v2.keep_cover",
    )
    return replace(result, effect_result=effect_result)


async def prepare_drop_cover(
    *,
    server_id: int,
    actor: RotationActor,
    fill_request_id: UUID,
    now_utc: datetime | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> DropCoverContext:
    """Authorizes a Drop request and loads display context before showing confirmation."""
    validate_positive_snowflake(value=server_id, field_name="server_id")

    async def _operation(uow: RotationUnitOfWork) -> DropCoverContext:
        now = resolve_utc_now(curr_time=now_utc)
        fill = await uow.fills.get(fill_request_id=fill_request_id)
        if fill is None:
            raise RotationV2ServiceError.fill_request_not_found(fill_request_id=fill_request_id)
        rotation = await uow.rotations.get(GetRotationInput(server_id=server_id, rotation_id=fill.rotation_id))
        if rotation is None:
            raise RotationV2ServiceError.fill_request_not_found(fill_request_id=fill_request_id)
        await _validate_active_holder_fill_for_actor_in_uow(
            uow=uow,
            rotation=rotation,
            fill=fill,
            actor=actor,
            now_utc=now,
            action="cover_drop",
            holder_only=False,
        )
        team_name, slot = await require_slot_meta_in_uow(
            uow=uow,
            server_id=server_id,
            rotation_id=rotation.id,
            slot_id=fill.slot_id,
            alias=rotation.alias,
        )
        team_count = await uow.structure.count_teams(rotation_id=rotation.id)
        return DropCoverContext(
            rotation=rotation,
            fill_request=fill,
            slot=slot,
            team_name=team_name,
            has_multiple_teams=(team_count > 1),
        )

    return await run_uow_with_retry(
        _operation,
        uow_factory=uow_factory,
        idempotent=True,
        operation_name="rotation_v2.prepare_drop_cover",
    )


async def drop_cover(
    *,
    server_id: int,
    actor: RotationActor,
    fill_request_id: UUID,
    now_utc: datetime | None = None,
    membership: ServerMembershipSnapshot | None = None,
    dispatcher: RotationEffectDispatcher | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
    candidate_loader: SchedulingCandidateLoaderProtocol | None = None,
    use_cache: bool = True,
) -> DropCoverResult:
    """Drops an active `Needs Cover` window, ends playtime, opts out, and opens/reschedules its blocks."""
    validate_positive_snowflake(value=server_id, field_name="server_id")
    validate_membership_server(server_id=server_id, membership=membership)
    read_now = resolve_utc_now(curr_time=now_utc)

    # Phase 1: Authorize (holder, leader, or admin) and read preload inputs outside locks.
    async def _preload_read(uow: RotationUnitOfWork) -> RotationPreloadInputs | None:
        fill = await uow.fills.get(fill_request_id=fill_request_id)
        if fill is None:
            raise RotationV2ServiceError.fill_request_not_found(fill_request_id=fill_request_id)
        rotation = await uow.rotations.get(GetRotationInput(server_id=server_id, rotation_id=fill.rotation_id))
        if rotation is None:
            raise RotationV2ServiceError.fill_request_not_found(fill_request_id=fill_request_id)
        await _validate_active_holder_fill_for_actor_in_uow(
            uow=uow,
            rotation=rotation,
            fill=fill,
            actor=actor,
            now_utc=read_now,
            action="cover_drop",
            holder_only=False,
        )
        return await read_preload_inputs_in_uow(
            uow=uow,
            server_id=server_id,
            rotation=rotation,
            read_now=read_now,
            include_current_block=True,
        )

    preload_inputs = await run_uow_with_retry(
        _preload_read,
        uow_factory=uow_factory,
        idempotent=True,
        operation_name="rotation_v2.drop_cover.preload",
    )
    preloaded = await load_preloaded_candidates(
        server_id=server_id,
        preload_inputs=preload_inputs,
        membership=membership,
        candidate_loader=candidate_loader,
        use_cache=use_cache,
    )

    # Phase 3: Close the holder-backed fill FIRST, then vacate its blocks and revert any returning tail.
    async def _operation(
        uow: RotationUnitOfWork,
    ) -> tuple[DropCoverResult, tuple[NonChannelPostCommitEffect, ...]]:
        now = resolve_utc_now(curr_time=now_utc)
        current_block = floor_30m(ts=now)
        initial = await uow.fills.get(fill_request_id=fill_request_id)
        if initial is None:
            raise RotationV2ServiceError.fill_request_not_found(fill_request_id=fill_request_id)

        locked = await uow.rotations.lock_for_update(server_id=server_id, rotation_id=initial.rotation_id)
        if locked is None:
            raise RotationV2ServiceError.fill_request_not_found(fill_request_id=fill_request_id)

        fill = await uow.fills.get(fill_request_id=fill_request_id)
        if fill is None:
            raise RotationV2ServiceError.fill_request_not_found(fill_request_id=fill_request_id)
        holder_user_id = await _validate_active_holder_fill_for_actor_in_uow(
            uow=uow,
            rotation=locked,
            fill=fill,
            actor=actor,
            now_utc=now,
            action="cover_drop",
            holder_only=False,
        )

        team_name, slot = await require_slot_meta_in_uow(
            uow=uow,
            server_id=server_id,
            rotation_id=locked.id,
            slot_id=fill.slot_id,
            alias=locked.alias,
        )

        closed_fill = await uow.fills.close(
            CloseFillRequestInput(
                fill_request_id=fill.id,
                status=RotationFillStatus.CANCELLED,
                curr_time=now,
            )
        )

        vacate_start = max(current_block, ensure_utc_datetime(fill.gap_start_utc))
        gap_end = ensure_utc_datetime(fill.gap_end_utc)
        blocks_to_vacate: tuple[RotationBlockRecord, ...] = ()
        if vacate_start < gap_end:
            blocks_to_vacate = await uow.schedule.get_blocks(
                GetBlocksInput(
                    rotation_id=locked.id,
                    server_id=server_id,
                    start_utc=vacate_start,
                    end_utc=gap_end,
                    slot_id=fill.slot_id,
                    user_id=holder_user_id,
                )
            )

        vacate_result = await vacate_blocks_in_uow(
            uow=uow,
            server_id=server_id,
            locked_rotation=locked,
            spec=VacateBlocksSpec(
                reason=RotationBlockVacateReason.SHIFT_DROPPED,
                blocks_to_vacate=blocks_to_vacate,
                now_utc=now,
                opt_out_reason=RotationOptOutReason.SHIFT_DROPPED,
                playtime_end_reason=RotationPlaytimeEndReason.DROPPED,
                fill_reason=RotationFillReason.SHIFT_DROPPED,
                requested_by_user_id=actor.user_id,
                excluded_user_ids=frozenset({holder_user_id}),
                reschedule_future=True,
                open_imminent_fills=True,
            ),
            membership=membership,
            candidate_loader=candidate_loader,
            preloaded_candidates=scoped_preload_candidates(preloaded=preloaded, rotation_id=locked.id),
            use_cache=use_cache,
        )
        reverted_tail, tail_wakes = await revert_returning_tail_to_unconfirmed_in_uow(
            uow=uow,
            server_id=server_id,
            locked_rotation=vacate_result.rotation,
            slot_id=fill.slot_id,
            user_id=holder_user_id,
            tail_start_utc=gap_end,
            now_utc=now,
        )
        effects = merge_post_commit_effects(
            vacate_result.effects,
            tail_wakes,
            (
                StickyBoardEffect(
                    server_id=server_id,
                    channel_id=locked.channel_id,
                    rotation_id=locked.id,
                ),
            ),
        )
        await uow.commit()
        return (
            DropCoverResult(
                rotation=vacate_result.rotation,
                fill_request=closed_fill,
                slot=slot,
                team_name=team_name,
                vacate_result=vacate_result,
                reverted_tail_blocks=reverted_tail,
                cancelled_fill_message_id=fill.prompt_message_id,
            ),
            effects,
        )

    result, effect_result = await run_uow_with_post_commit_effects(
        operation=_operation,
        dispatcher=dispatcher,
        uow_factory=uow_factory,
        operation_name="rotation_v2.drop_cover",
    )
    return replace(result, effect_result=effect_result)
