"""Running-state slot unassign preview and execution services for rotation v2."""

from dataclasses import dataclass, replace
from datetime import datetime

from data.common.validators import ensure_utc_datetime
from data.rotation_v2.constants import (
    RotationFillReason,
    RotationOptOutReason,
    RotationPlaytimeEndReason,
    RotationStatus,
)
from data.rotation_v2.grid import BLOCK_STEP, floor_30m, require_30m_grid
from data.rotation_v2.protocols import RotationUnitOfWork, RotationUnitOfWorkFactory
from data.rotation_v2.types import (
    RotationBlockRecord,
    RotationRecord,
    RotationSlotRecord,
    RotationTeamRecord,
)
from data.rotation_v2.uow import run_uow_with_retry
from data.rotation_v2.validators import GetBlocksInput
from services.rotation_v2.common import (
    RotationActor,
    RotationRef,
    SlotRef,
    TeamRef,
    build_get_rotation_input,
    ensure_leader_or_admin_in_uow,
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
    merge_post_commit_effects,
)
from services.rotation_v2.eligibility import (
    SchedulingCandidateLoaderProtocol,
    ServerMembershipSnapshot,
    validate_membership_server,
)
from services.rotation_v2.errors import RotationV2ServiceError
from services.rotation_v2.grid import compute_auto_schedule_start_utc, iter_30m_blocks, resolve_utc_now
from services.rotation_v2.overrides.common import (
    DisplacedShiftSpan,
    group_block_spans,
    load_actor_timezone_if_needed,
)
from services.rotation_v2.scheduling import (
    RotationPreloadInputs,
    load_preloaded_candidates,
    read_preload_inputs_in_uow,
)
from services.rotation_v2.shift_helpers import (
    needs_timezone_for_cover_inputs,
    parse_rotation_when,
    parse_shift_duration_blocks,
    revert_returning_tail_to_unconfirmed_in_uow,
    scoped_preload_candidates,
    walk_contiguous_user_shift_blocks,
)
from services.rotation_v2.vacate import (
    VacateBlocksResult,
    VacateBlocksSpec,
    vacate_blocks_in_uow,
)
from utils.validation import is_strict_int


@dataclass(frozen=True, slots=True)
class SlotUnassignContext:
    """Confirmation preview describing which blocks and players an unassign would remove."""

    rotation: RotationRecord
    team: RotationTeamRecord
    slot: RotationSlotRecord
    start_utc: datetime
    end_utc: datetime
    explicit_block_count: int | None
    affected_spans: tuple[DisplacedShiftSpan, ...]
    affected_block_count: int
    has_active_or_imminent_blocks: bool
    has_future_blocks: bool


@dataclass(frozen=True, slots=True)
class UnassignSlotResult:
    """Outcome of vacating blocks on a running rotation slot via leader override."""

    rotation: RotationRecord
    team: RotationTeamRecord
    slot: RotationSlotRecord
    start_utc: datetime
    end_utc: datetime
    affected_spans: tuple[DisplacedShiftSpan, ...]
    vacate_result: VacateBlocksResult
    reverted_tail_blocks: tuple[RotationBlockRecord, ...] = ()
    effect_result: EffectDispatchResult | None = None


@dataclass(frozen=True, slots=True)
class _ResolvedUnassignWindow:
    start_utc: datetime
    end_utc: datetime
    blocks: tuple[RotationBlockRecord, ...]


def _validate_unassign_explicit_args(
    *,
    raw_when: str | None,
    raw_duration: str | None,
    start_utc: datetime | None,
    block_count: int | None,
) -> tuple[datetime | None, int | None]:
    """Enforces mutual exclusion and validates pre-resolved unassign bounds."""
    if raw_when is not None and start_utc is not None:
        raise ValueError("Provide only one of raw_when or start_utc")
    if raw_duration is not None and block_count is not None:
        raise ValueError("Provide only one of raw_duration or block_count")

    validated_start = require_30m_grid(value=start_utc, field_name="start_utc") if start_utc is not None else None
    validated_count: int | None = None
    if block_count is not None:
        if not is_strict_int(block_count) or block_count < 1:
            raise ValueError("block_count must be a positive integer")
        if block_count > MAX_SHIFT_BLOCKS:
            raise RotationV2ServiceError.shift_duration_exceeded(max_hours=MAX_SHIFT_DURATION_HOURS)
        validated_count = block_count
    return validated_start, validated_count


async def _resolve_unassign_window_in_uow(
    *,
    uow: RotationUnitOfWork,
    server_id: int,
    locked_rotation: RotationRecord,
    target_team: RotationTeamRecord,
    target_slot: RotationSlotRecord,
    start_utc: datetime,
    explicit_block_count: int | None,
    current_block: datetime,
    horizon_end: datetime,
) -> _ResolvedUnassignWindow:
    """Resolves the blocks targeted by an unassign (single remaining shift or explicit span)."""
    if start_utc < current_block or start_utc >= horizon_end:
        raise RotationV2ServiceError.when_outside_horizon(
            alias=locked_rotation.alias,
            start_utc=start_utc,
            end_utc=horizon_end,
        )

    slot_blocks = await uow.schedule.get_blocks(
        GetBlocksInput(
            rotation_id=locked_rotation.id,
            server_id=server_id,
            start_utc=start_utc,
            end_utc=horizon_end,
            slot_id=target_slot.id,
        )
    )
    blocks_by_start = {ensure_utc_datetime(block.block_start_utc): block for block in slot_blocks}

    if explicit_block_count is None:
        head_block = blocks_by_start.get(start_utc)
        if head_block is None:
            raise RotationV2ServiceError.slot_already_open(
                alias=locked_rotation.alias,
                team_name=target_team.name,
                slot_id=target_slot.id,
                slot_name=target_slot.name,
                start_utc=start_utc,
                end_utc=start_utc + BLOCK_STEP,
            )
        max_blocks = max(1, (horizon_end - start_utc) // BLOCK_STEP)
        shift_blocks = walk_contiguous_user_shift_blocks(
            blocks_by_start=blocks_by_start,
            user_id=head_block.user_id,
            start_utc=start_utc,
            allowed_states=None,
            max_blocks=max_blocks,
            stop_on_new_stint=True,
        )
        end_utc = ensure_utc_datetime(shift_blocks[-1].block_start_utc) + BLOCK_STEP
        return _ResolvedUnassignWindow(start_utc=start_utc, end_utc=end_utc, blocks=shift_blocks)

    effective_end_utc = min(start_utc + explicit_block_count * BLOCK_STEP, horizon_end)
    affected = tuple(
        block
        for tick in iter_30m_blocks(start_utc=start_utc, end_utc=effective_end_utc)
        if (block := blocks_by_start.get(tick)) is not None
    )
    if not affected:
        raise RotationV2ServiceError.slot_already_open(
            alias=locked_rotation.alias,
            team_name=target_team.name,
            slot_id=target_slot.id,
            slot_name=target_slot.name,
            start_utc=start_utc,
            end_utc=effective_end_utc,
        )
    return _ResolvedUnassignWindow(start_utc=start_utc, end_utc=effective_end_utc, blocks=affected)


async def _run_unassign_auth_check(
    *,
    server_id: int,
    actor: RotationActor,
    rotation: RotationRef,
    uow_factory: RotationUnitOfWorkFactory | None,
    operation_name: str,
) -> None:
    """Authorizes and confirms the rotation is running before probing actor timezone settings."""

    async def _auth_check(uow: RotationUnitOfWork) -> None:
        loaded = await resolve_rotation_in_uow(
            uow=uow,
            server_id=server_id,
            ref=rotation,
            lock=False,
            action="slot_unassign",
        )
        await ensure_leader_or_admin_in_uow(
            uow=uow,
            rotation=loaded,
            actor=actor,
            action="slot_unassign",
        )
        if loaded.status is not RotationStatus.RUNNING or loaded.horizon_end_utc is None:
            raise RotationV2ServiceError.rotation_not_running(alias=loaded.alias, action="slot_unassign")

    await run_uow_with_retry(
        _auth_check,
        uow_factory=uow_factory,
        idempotent=True,
        operation_name=operation_name,
    )


async def prepare_slot_unassign(
    *,
    server_id: int,
    actor: RotationActor,
    rotation: RotationRef,
    slot: SlotRef | str,
    raw_when: str | None = None,
    raw_duration: str | None = None,
    team: TeamRef | str | None = None,
    now_utc: datetime | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
    use_cache: bool = True,
) -> SlotUnassignContext:
    """Authorizes and previews affected players/blocks before confirming `/rotation slot unassign`."""
    build_get_rotation_input(server_id=server_id, ref=rotation)
    read_now = resolve_utc_now(curr_time=now_utc)

    # Phase 1: Authorize and confirm running state before probing actor timezone settings.
    needs_tz = needs_timezone_for_cover_inputs(raw_when=raw_when, raw_duration=raw_duration)
    if needs_tz:
        await _run_unassign_auth_check(
            server_id=server_id,
            actor=actor,
            rotation=rotation,
            uow_factory=uow_factory,
            operation_name="rotation_v2.prepare_slot_unassign.auth",
        )

    actor_tz = await load_actor_timezone_if_needed(
        actor_user_id=actor.user_id,
        raw_when=raw_when,
        raw_duration=raw_duration,
        action="slot_unassign",
        use_cache=use_cache,
    )
    parsed_when = parse_rotation_when(
        raw_when=raw_when,
        now_utc=read_now,
        timezone=actor_tz,
    )
    explicit_block_count = (
        parse_shift_duration_blocks(
            raw_duration=raw_duration,
            start_block_utc=parsed_when.block_start_utc,
            timezone=actor_tz,
        )
        if raw_duration is not None and raw_duration.strip()
        else None
    )

    # Phase 2: Load the read-only preview window and summarize affected players.
    async def _load_preview(uow: RotationUnitOfWork) -> SlotUnassignContext:
        current_block = floor_30m(ts=read_now)
        auto_start = compute_auto_schedule_start_utc(now_utc=read_now)
        loaded = await resolve_rotation_in_uow(
            uow=uow,
            server_id=server_id,
            ref=rotation,
            lock=False,
            action="slot_unassign",
        )
        await ensure_leader_or_admin_in_uow(
            uow=uow,
            rotation=loaded,
            actor=actor,
            action="slot_unassign",
        )
        if loaded.status is not RotationStatus.RUNNING or loaded.horizon_end_utc is None:
            raise RotationV2ServiceError.rotation_not_running(alias=loaded.alias, action="slot_unassign")
        horizon_end = ensure_utc_datetime(loaded.horizon_end_utc)
        teams = await uow.structure.list_teams(server_id=server_id, rotation_id=loaded.id)
        slots = await uow.structure.list_slots(server_id=server_id, rotation_id=loaded.id)
        target_team, target_slot = resolve_slot_from_lists(
            teams=teams,
            slots=slots,
            slot=slot,
            team=team,
            alias=loaded.alias,
        )
        window = await _resolve_unassign_window_in_uow(
            uow=uow,
            server_id=server_id,
            locked_rotation=loaded,
            target_team=target_team,
            target_slot=target_slot,
            start_utc=parsed_when.block_start_utc,
            explicit_block_count=explicit_block_count,
            current_block=current_block,
            horizon_end=horizon_end,
        )
        affected_spans = group_block_spans(
            blocks=window.blocks,
            slot_meta={target_slot.id: (target_team.name, target_slot)},
        )
        has_imminent = any(ensure_utc_datetime(block.block_start_utc) < auto_start for block in window.blocks)
        has_future = any(ensure_utc_datetime(block.block_start_utc) >= auto_start for block in window.blocks)
        return SlotUnassignContext(
            rotation=loaded,
            team=target_team,
            slot=target_slot,
            start_utc=window.start_utc,
            end_utc=window.end_utc,
            explicit_block_count=explicit_block_count,
            affected_spans=affected_spans,
            affected_block_count=len(window.blocks),
            has_active_or_imminent_blocks=has_imminent,
            has_future_blocks=has_future,
        )

    return await run_uow_with_retry(
        _load_preview,
        uow_factory=uow_factory,
        idempotent=True,
        operation_name="rotation_v2.prepare_slot_unassign",
    )


async def unassign_slot(
    *,
    server_id: int,
    actor: RotationActor,
    rotation: RotationRef,
    slot: SlotRef | str,
    raw_when: str | None = None,
    raw_duration: str | None = None,
    start_utc: datetime | None = None,
    block_count: int | None = None,
    team: TeamRef | str | None = None,
    now_utc: datetime | None = None,
    membership: ServerMembershipSnapshot | None = None,
    dispatcher: RotationEffectDispatcher | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
    candidate_loader: SchedulingCandidateLoaderProtocol | None = None,
    use_cache: bool = True,
) -> UnassignSlotResult:
    """Vacates a shift remainder or explicit block span on a running slot and re-covers gaps."""
    build_get_rotation_input(server_id=server_id, ref=rotation)
    validate_membership_server(server_id=server_id, membership=membership)
    resolved_start_arg, resolved_count_arg = _validate_unassign_explicit_args(
        raw_when=raw_when,
        raw_duration=raw_duration,
        start_utc=start_utc,
        block_count=block_count,
    )
    read_now = resolve_utc_now(curr_time=now_utc)

    # Phase 1: Authorize before reading timezone settings when wall-clock inputs require a lookup.
    raw_when_for_tz = None if resolved_start_arg is not None else raw_when
    raw_duration_for_tz = None if resolved_count_arg is not None else raw_duration
    needs_tz = needs_timezone_for_cover_inputs(raw_when=raw_when_for_tz, raw_duration=raw_duration_for_tz)
    if needs_tz:
        await _run_unassign_auth_check(
            server_id=server_id,
            actor=actor,
            rotation=rotation,
            uow_factory=uow_factory,
            operation_name="rotation_v2.unassign_slot.auth",
        )

    actor_tz: str | None = None
    if needs_tz:
        actor_tz = await load_actor_timezone_if_needed(
            actor_user_id=actor.user_id,
            raw_when=raw_when_for_tz,
            raw_duration=raw_duration_for_tz,
            action="slot_unassign",
            use_cache=use_cache,
        )

    if resolved_start_arg is not None:
        target_start_utc = resolved_start_arg
        is_now_when = False
    else:
        parsed_when = parse_rotation_when(raw_when=raw_when, now_utc=read_now, timezone=actor_tz)
        target_start_utc = parsed_when.block_start_utc
        is_now_when = parsed_when.is_now
    explicit_block_count = (
        resolved_count_arg
        if resolved_count_arg is not None
        else (
            parse_shift_duration_blocks(
                raw_duration=raw_duration,
                start_block_utc=target_start_utc,
                timezone=actor_tz,
            )
            if raw_duration is not None and raw_duration.strip()
            else None
        )
    )

    # Phase 2: Authorize and verify target blocks exist before running full-roster candidate preload outside locks.
    async def _preload_read(uow: RotationUnitOfWork) -> RotationPreloadInputs | None:
        current_block = floor_30m(ts=read_now)
        loaded = await resolve_rotation_in_uow(
            uow=uow,
            server_id=server_id,
            ref=rotation,
            lock=False,
            action="slot_unassign",
        )
        await ensure_leader_or_admin_in_uow(
            uow=uow,
            rotation=loaded,
            actor=actor,
            action="slot_unassign",
        )
        if loaded.status is not RotationStatus.RUNNING or loaded.horizon_end_utc is None:
            raise RotationV2ServiceError.rotation_not_running(alias=loaded.alias, action="slot_unassign")
        horizon_end = ensure_utc_datetime(loaded.horizon_end_utc)
        teams = await uow.structure.list_teams(server_id=server_id, rotation_id=loaded.id)
        slots = await uow.structure.list_slots(server_id=server_id, rotation_id=loaded.id)
        target_team, target_slot = resolve_slot_from_lists(
            teams=teams,
            slots=slots,
            slot=slot,
            team=team,
            alias=loaded.alias,
        )
        await _resolve_unassign_window_in_uow(
            uow=uow,
            server_id=server_id,
            locked_rotation=loaded,
            target_team=target_team,
            target_slot=target_slot,
            start_utc=target_start_utc,
            explicit_block_count=explicit_block_count,
            current_block=current_block,
            horizon_end=horizon_end,
        )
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
        operation_name="rotation_v2.unassign_slot.preload",
    )
    preloaded = await load_preloaded_candidates(
        server_id=server_id,
        preload_inputs=preload_inputs,
        membership=membership,
        candidate_loader=candidate_loader,
        use_cache=use_cache,
    )

    # Phase 3: Lock rotation, vacate blocks via unified helper, revert returning tail, and commit.
    async def _operation(
        uow: RotationUnitOfWork,
    ) -> tuple[UnassignSlotResult, tuple[NonChannelPostCommitEffect, ...]]:
        now = resolve_utc_now(curr_time=now_utc)
        current_block = floor_30m(ts=now)
        locked = await resolve_rotation_in_uow(
            uow=uow,
            server_id=server_id,
            ref=rotation,
            lock=True,
            action="slot_unassign",
        )
        await ensure_leader_or_admin_in_uow(
            uow=uow,
            rotation=locked,
            actor=actor,
            action="slot_unassign",
        )
        if locked.status is not RotationStatus.RUNNING or locked.horizon_end_utc is None:
            raise RotationV2ServiceError.rotation_not_running(alias=locked.alias, action="slot_unassign")
        horizon_end = ensure_utc_datetime(locked.horizon_end_utc)
        teams = await uow.structure.list_teams(server_id=server_id, rotation_id=locked.id)
        slots = await uow.structure.list_slots(server_id=server_id, rotation_id=locked.id)
        target_team, target_slot = resolve_slot_from_lists(
            teams=teams,
            slots=slots,
            slot=slot,
            team=team,
            alias=locked.alias,
        )
        # Re-anchor default "now" unassigns if a 30-minute boundary rolled while waiting for the lock.
        if is_now_when:
            locked_start_utc = current_block
            effective_block_count = (
                parse_shift_duration_blocks(
                    raw_duration=raw_duration,
                    start_block_utc=locked_start_utc,
                    timezone=actor_tz,
                )
                if locked_start_utc != target_start_utc and raw_duration is not None and raw_duration.strip()
                else explicit_block_count
            )
        else:
            locked_start_utc = target_start_utc
            effective_block_count = explicit_block_count
        window = await _resolve_unassign_window_in_uow(
            uow=uow,
            server_id=server_id,
            locked_rotation=locked,
            target_team=target_team,
            target_slot=target_slot,
            start_utc=locked_start_utc,
            explicit_block_count=effective_block_count,
            current_block=current_block,
            horizon_end=horizon_end,
        )
        affected_spans = group_block_spans(
            blocks=window.blocks,
            slot_meta={target_slot.id: (target_team.name, target_slot)},
        )
        last_block_start = window.end_utc - BLOCK_STEP
        tail_uid = next(
            (
                block.user_id
                for block in window.blocks
                if ensure_utc_datetime(block.block_start_utc) == last_block_start
            ),
            None,
        )

        scoped_preload = scoped_preload_candidates(preloaded=preloaded, rotation_id=locked.id)
        vacate_result = await vacate_blocks_in_uow(
            uow=uow,
            server_id=server_id,
            locked_rotation=locked,
            spec=VacateBlocksSpec(
                reason=RotationBlockVacateReason.SLOT_UNASSIGNED,
                blocks_to_vacate=window.blocks,
                now_utc=now,
                opt_out_reason=RotationOptOutReason.SLOT_UNASSIGNED,
                playtime_end_reason=RotationPlaytimeEndReason.UNASSIGNED,
                fill_reason=RotationFillReason.SLOT_UNASSIGNED,
                requested_by_user_id=actor.user_id,
                reschedule_future=True,
                open_imminent_fills=True,
            ),
            membership=membership,
            candidate_loader=candidate_loader,
            preloaded_candidates=scoped_preload,
            use_cache=use_cache,
        )

        reverted_tail_blocks: tuple[RotationBlockRecord, ...] = ()
        effect_groups: list[NonChannelPostCommitEffect] = list(vacate_result.effects)
        if tail_uid is not None:
            reverted_tail_blocks, tail_wakes = await revert_returning_tail_to_unconfirmed_in_uow(
                uow=uow,
                server_id=server_id,
                locked_rotation=vacate_result.rotation,
                slot_id=target_slot.id,
                user_id=tail_uid,
                tail_start_utc=window.end_utc,
                now_utc=now,
            )
            effect_groups.extend(tail_wakes)

        effects = merge_post_commit_effects(effect_groups)
        await uow.commit()
        return (
            UnassignSlotResult(
                rotation=vacate_result.rotation,
                team=target_team,
                slot=target_slot,
                start_utc=window.start_utc,
                end_utc=window.end_utc,
                affected_spans=affected_spans,
                vacate_result=vacate_result,
                reverted_tail_blocks=reverted_tail_blocks,
            ),
            effects,
        )

    result, effect_result = await run_uow_with_post_commit_effects(
        operation=_operation,
        dispatcher=dispatcher,
        uow_factory=uow_factory,
        operation_name="rotation_v2.unassign_slot",
    )
    return replace(result, effect_result=effect_result)
