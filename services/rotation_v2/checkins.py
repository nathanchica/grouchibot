"""2-stage shift check-in lifecycle services for rotation v2."""

from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Final, Literal
from uuid import UUID

from data.common.validators import ensure_utc_datetime, validate_positive_snowflake
from data.rotation_v2.constants import (
    RotationBlockState,
    RotationCheckinStatus,
    RotationFillReason,
    RotationOptOutReason,
    RotationStatus,
    RotationWakeKind,
)
from data.rotation_v2.grid import BLOCK_STEP, floor_30m
from data.rotation_v2.protocols import RotationUnitOfWork, RotationUnitOfWorkFactory
from data.rotation_v2.types import (
    RotationBlockRecord,
    RotationCheckinRecord,
    RotationRecord,
    RotationSlotRecord,
)
from data.rotation_v2.uow import run_uow_with_retry
from data.rotation_v2.validators import (
    CreateCheckinInput,
    GetBlocksInput,
    GetRotationInput,
    ResolveCheckinInput,
    UpdateBlocksStateInput,
)
from services.rotation_v2.common import RotationActor, run_uow_with_post_commit_effects
from services.rotation_v2.constants import (
    CHECKIN_EXPIRY_BEFORE_START_MINUTES,
    CHECKIN_LEAD_MINUTES,
    RotationBlockVacateReason,
)
from services.rotation_v2.effects import (
    EffectDispatchResult,
    NonChannelPostCommitEffect,
    RotationEffectDispatcher,
    SchedulerWakeEffect,
    merge_post_commit_effects,
)
from services.rotation_v2.eligibility import (
    LoadedSchedulingCandidates,
    SchedulingCandidateLoaderProtocol,
    ServerMembershipSnapshot,
    validate_membership_server,
)
from services.rotation_v2.errors import RotationV2ServiceError
from services.rotation_v2.grid import resolve_utc_now
from services.rotation_v2.scheduling import (
    PreloadedRotationCandidates,
    RotationPreloadInputs,
    load_preloaded_candidates,
    read_preload_inputs_in_uow,
)
from services.rotation_v2.shift_helpers import (
    load_slot_meta_map_in_uow,
    require_slot_meta_in_uow,
    scoped_preload_candidates,
    validate_locked_rotation_server,
    walk_contiguous_user_shift_blocks,
)
from services.rotation_v2.vacate import VacateBlocksResult, VacateBlocksSpec, vacate_blocks_in_uow

_CHECKIN_LEAD_DELTA: Final[timedelta] = timedelta(minutes=CHECKIN_LEAD_MINUTES)
_CHECKIN_EXPIRY_DELTA: Final[timedelta] = timedelta(minutes=CHECKIN_EXPIRY_BEFORE_START_MINUTES)


@dataclass(frozen=True, slots=True)
class OpenedCheckin:
    """Newly created `pinged` shift check-in paired with its slot and team metadata."""

    checkin: RotationCheckinRecord
    slot: RotationSlotRecord
    team_name: str


@dataclass(frozen=True, slots=True)
class ProcessDueCheckinsResult:
    """Outcome of opening due shift check-ins and vacating outage-orphaned unconfirmed shifts."""

    rotation: RotationRecord
    opened_checkins: tuple[OpenedCheckin, ...] = ()
    cancelled_stale_checkin_ids: tuple[UUID, ...] = ()
    cancelled_stale_checkin_message_ids: tuple[int, ...] = ()
    orphan_vacate_result: VacateBlocksResult | None = None
    effects: tuple[NonChannelPostCommitEffect, ...] = ()
    effect_result: EffectDispatchResult | None = None

    @property
    def has_changes(self) -> bool:
        """Returns True when any check-in was opened, cancelled, or an orphan shift was vacated."""
        return bool(
            self.opened_checkins
            or self.cancelled_stale_checkin_ids
            or (self.orphan_vacate_result is not None and bool(self.orphan_vacate_result.vacated_blocks))
        )


@dataclass(frozen=True, slots=True)
class ConfirmCheckinResult:
    """Outcome of a player confirming their upcoming shift check-in."""

    rotation: RotationRecord
    checkin: RotationCheckinRecord
    slot: RotationSlotRecord
    team_name: str
    confirmed_blocks: tuple[RotationBlockRecord, ...]
    effect_result: EffectDispatchResult | None = None


@dataclass(frozen=True, slots=True)
class DeclineCheckinResult:
    """Outcome of a player declining their upcoming shift check-in."""

    rotation: RotationRecord
    checkin: RotationCheckinRecord
    slot: RotationSlotRecord
    team_name: str
    vacate_result: VacateBlocksResult
    effect_result: EffectDispatchResult | None = None


@dataclass(frozen=True, slots=True)
class ExpireDueCheckinsResult:
    """Outcome of expiring overdue shift check-ins and vacating their unconfirmed blocks."""

    rotation: RotationRecord
    expired_checkins: tuple[RotationCheckinRecord, ...] = ()
    expired_checkin_message_ids: tuple[int, ...] = ()
    vacate_result: VacateBlocksResult | None = None
    effects: tuple[NonChannelPostCommitEffect, ...] = ()
    effect_result: EffectDispatchResult | None = None

    @property
    def has_changes(self) -> bool:
        """Returns True when at least one check-in transitioned to expired."""
        return bool(self.expired_checkins)


def _collect_unconfirmed_blocks_for_checkin(
    *,
    blocks: Sequence[RotationBlockRecord],
    checkin: RotationCheckinRecord,
    current_block: datetime,
) -> tuple[RotationBlockRecord, ...]:
    shift_start = max(current_block, ensure_utc_datetime(checkin.shift_start_utc))
    shift_end = ensure_utc_datetime(checkin.shift_end_utc)
    if shift_start >= shift_end:
        return ()
    blocks_by_start = {
        ensure_utc_datetime(block.block_start_utc): block for block in blocks if block.slot_id == checkin.slot_id
    }
    return walk_contiguous_user_shift_blocks(
        blocks_by_start=blocks_by_start,
        user_id=checkin.user_id,
        start_utc=shift_start,
        allowed_states=(RotationBlockState.UNCONFIRMED,),
        max_blocks=max(1, (shift_end - shift_start) // BLOCK_STEP),
    )


def _validate_active_checkin_for_actor(
    *,
    rotation: RotationRecord,
    checkin: RotationCheckinRecord,
    actor: RotationActor,
    now_utc: datetime,
    action: str,
) -> tuple[datetime, datetime]:
    """Validates running state, active status, ownership, and pre-start window for a check-in action."""
    if rotation.status is not RotationStatus.RUNNING:
        raise RotationV2ServiceError.rotation_not_running(alias=rotation.alias, action=action)
    if checkin.status is not RotationCheckinStatus.PINGED:
        raise RotationV2ServiceError.checkin_already_resolved(
            checkin_id=checkin.id,
            checkin_status=checkin.status,
        )
    if actor.user_id != checkin.user_id:
        raise RotationV2ServiceError.checkin_not_assigned_user(
            checkin_id=checkin.id,
            user_id=actor.user_id,
        )
    shift_start = ensure_utc_datetime(checkin.shift_start_utc)
    shift_end = ensure_utc_datetime(checkin.shift_end_utc)
    deadline_at = ensure_utc_datetime(checkin.deadline_at)
    # Reject once the check-in deadline has arrived (matching expire_due_checkins_in_uow)
    # so late clicks before the background sweep runs cannot lock or decline an expired prompt.
    if now_utc >= deadline_at or now_utc >= shift_start:
        raise RotationV2ServiceError.checkin_already_resolved(
            checkin_id=checkin.id,
            checkin_status=RotationCheckinStatus.EXPIRED,
        )
    return shift_start, shift_end


async def set_checkin_message_id(
    *,
    server_id: int,
    checkin_id: UUID,
    message_id: int | None,
    now_utc: datetime | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> RotationCheckinRecord:
    """Attaches or clears the Discord prompt message ID on an active `pinged` check-in."""
    validate_positive_snowflake(value=server_id, field_name="server_id")
    if message_id is not None:
        validate_positive_snowflake(value=message_id, field_name="message_id")

    async def _operation(uow: RotationUnitOfWork) -> RotationCheckinRecord:
        now = resolve_utc_now(curr_time=now_utc)
        existing = await uow.checkins.get(checkin_id=checkin_id)
        if existing is None:
            raise RotationV2ServiceError.checkin_not_found(checkin_id=checkin_id)
        rotation = await uow.rotations.get(GetRotationInput(server_id=server_id, rotation_id=existing.rotation_id))
        if rotation is None:
            raise RotationV2ServiceError.checkin_not_found(checkin_id=checkin_id)
        if existing.status is not RotationCheckinStatus.PINGED or existing.message_id == message_id:
            return existing
        updated = await uow.checkins.set_message_id(
            checkin_id=checkin_id,
            message_id=message_id,
            curr_time=now,
        )
        if updated.status is RotationCheckinStatus.PINGED:
            await uow.commit()
        return updated

    return await run_uow_with_retry(
        _operation,
        uow_factory=uow_factory,
        operation_name="rotation_v2.set_checkin_message_id",
    )


async def process_due_checkins_in_uow(
    *,
    uow: RotationUnitOfWork,
    server_id: int,
    locked_rotation: RotationRecord,
    now_utc: datetime,
    membership: ServerMembershipSnapshot | None = None,
    candidate_loader: SchedulingCandidateLoaderProtocol | None = None,
    preloaded_candidates: LoadedSchedulingCandidates | None = None,
    use_cache: bool = True,
) -> ProcessDueCheckinsResult:
    """Opens due 2-stage check-in prompts and vacates outage-orphaned unconfirmed shifts at `current_block`."""
    validate_positive_snowflake(value=server_id, field_name="server_id")
    validate_membership_server(server_id=server_id, membership=membership)
    validate_locked_rotation_server(locked_rotation=locked_rotation, server_id=server_id)
    now = ensure_utc_datetime(now_utc)
    if locked_rotation.status is not RotationStatus.RUNNING or locked_rotation.horizon_end_utc is None:
        return ProcessDueCheckinsResult(rotation=locked_rotation)

    current_block = floor_30m(ts=now)
    horizon_end = ensure_utc_datetime(locked_rotation.horizon_end_utc)
    if horizon_end <= current_block:
        return ProcessDueCheckinsResult(rotation=locked_rotation)

    slot_meta = await load_slot_meta_map_in_uow(
        uow=uow,
        server_id=server_id,
        rotation_id=locked_rotation.id,
    )
    if not slot_meta:
        return ProcessDueCheckinsResult(rotation=locked_rotation)

    blocks = await uow.schedule.get_blocks(
        GetBlocksInput(
            rotation_id=locked_rotation.id,
            server_id=server_id,
            start_utc=current_block,
            end_utc=horizon_end,
        )
    )
    if not blocks:
        return ProcessDueCheckinsResult(rotation=locked_rotation)

    active_checkins = await uow.checkins.list_active_for_rotation(rotation_id=locked_rotation.id)
    active_by_slot_user_start: dict[tuple[UUID, int, datetime], RotationCheckinRecord] = {}
    active_by_slot_start: dict[tuple[UUID, datetime], RotationCheckinRecord] = {}
    for checkin in active_checkins:
        if checkin.status is not RotationCheckinStatus.PINGED:
            continue
        start_ts = ensure_utc_datetime(checkin.shift_start_utc)
        active_by_slot_user_start[(checkin.slot_id, checkin.user_id, start_ts)] = checkin
        active_by_slot_start[(checkin.slot_id, start_ts)] = checkin

    blocks_by_slot: dict[UUID, dict[datetime, RotationBlockRecord]] = {}
    for block in blocks:
        blocks_by_slot.setdefault(block.slot_id, {})[ensure_utc_datetime(block.block_start_utc)] = block

    due_cutoff = now + _CHECKIN_LEAD_DELTA
    opened_checkins: list[OpenedCheckin] = []
    cancelled_stale_ids: list[UUID] = []
    cancelled_stale_msg_ids: list[int] = []
    orphan_blocks_by_key: dict[tuple[UUID, datetime], RotationBlockRecord] = {}
    wake_effects: list[NonChannelPostCommitEffect] = []

    # Phase 1: Scan ordered slots for unconfirmed shift heads matching wakes.py parity.
    for slot_id, (team_name, slot) in slot_meta.items():
        slot_map = blocks_by_slot.get(slot_id, {})
        for block_start in sorted(slot_map):
            if block_start > due_cutoff:
                break
            block = slot_map[block_start]
            if block.state is not RotationBlockState.UNCONFIRMED or block_start < current_block:
                continue

            # Ignore any predecessor strictly before current_block so outages across a
            # CONFIRMED -> UNCONFIRMED boundary never orphan the remaining unconfirmed shift.
            prev_start = block_start - BLOCK_STEP
            prev_block = slot_map.get(prev_start)
            has_valid_prev = (
                prev_block is not None and prev_block.user_id == block.user_id and prev_start >= current_block
            )
            if not block.starts_new_stint and has_valid_prev:
                continue

            if (slot_id, block.user_id, block_start) in active_by_slot_user_start:
                continue

            unconfirmed_run = walk_contiguous_user_shift_blocks(
                blocks_by_start=slot_map,
                user_id=block.user_id,
                start_utc=block_start,
                allowed_states=(RotationBlockState.UNCONFIRMED,),
            )
            if not unconfirmed_run:
                continue

            # Branch B: Outage-orphaned unconfirmed shift at current_block cannot receive a pre-start
            # check-in (CreateCheckinInput requires deadline_at <= shift_start_utc), so vacate it.
            if block_start <= now:
                for orphan_block in unconfirmed_run:
                    orphan_start = ensure_utc_datetime(orphan_block.block_start_utc)
                    orphan_blocks_by_key[(orphan_block.slot_id, orphan_start)] = orphan_block
                continue

            # Cancel any stale PINGED check-in belonging to a previous user on this exact slot/start
            # so uq_rotation_checkins_active_slot_start cannot reject the new prompt.
            stale_checkin = active_by_slot_start.get((slot_id, block_start))
            if stale_checkin is not None and stale_checkin.user_id != block.user_id:
                resolved_stale = await uow.checkins.resolve(
                    ResolveCheckinInput(
                        checkin_id=stale_checkin.id,
                        status=RotationCheckinStatus.CANCELLED,
                        resolved_at=now,
                    )
                )
                cancelled_stale_ids.append(resolved_stale.id)
                if stale_checkin.message_id is not None:
                    cancelled_stale_msg_ids.append(stale_checkin.message_id)

            # Branch A: Create a 2-stage check-in prompt; clamp deadline on late catch-up inside [start-5m, start).
            shift_end_utc = ensure_utc_datetime(unconfirmed_run[-1].block_start_utc) + BLOCK_STEP
            normal_deadline = block_start - _CHECKIN_EXPIRY_DELTA
            deadline_at = normal_deadline if now < normal_deadline else block_start
            created = await uow.checkins.create(
                CreateCheckinInput(
                    rotation_id=locked_rotation.id,
                    slot_id=slot_id,
                    user_id=block.user_id,
                    shift_start_utc=block_start,
                    shift_end_utc=shift_end_utc,
                    pinged_at=now,
                    deadline_at=deadline_at,
                )
            )
            opened_checkins.append(OpenedCheckin(checkin=created, slot=slot, team_name=team_name))
            wake_effects.append(
                SchedulerWakeEffect(
                    wake_kind=RotationWakeKind.CHECKIN_DEADLINE,
                    wake_at_utc=deadline_at,
                    rotation_id=locked_rotation.id,
                )
            )

    # Phase 2: Vacate any outage-orphaned unconfirmed shifts in one unified pass.
    updated_rotation = locked_rotation
    orphan_vacate_result: VacateBlocksResult | None = None
    if orphan_blocks_by_key:
        orphan_vacate_result = await vacate_blocks_in_uow(
            uow=uow,
            server_id=server_id,
            locked_rotation=locked_rotation,
            spec=VacateBlocksSpec(
                reason=RotationBlockVacateReason.CHECKIN_EXPIRED,
                blocks_to_vacate=tuple(orphan_blocks_by_key.values()),
                now_utc=now,
                opt_out_reason=RotationOptOutReason.CHECKIN_EXPIRED,
                playtime_end_reason=None,
                fill_reason=RotationFillReason.CHECKIN_EXPIRED,
                reschedule_future=True,
                open_imminent_fills=True,
            ),
            membership=membership,
            candidate_loader=candidate_loader,
            preloaded_candidates=preloaded_candidates,
            use_cache=use_cache,
        )
        updated_rotation = orphan_vacate_result.rotation
        wake_effects.extend(orphan_vacate_result.effects)

    return ProcessDueCheckinsResult(
        rotation=updated_rotation,
        opened_checkins=tuple(opened_checkins),
        cancelled_stale_checkin_ids=tuple(dict.fromkeys(cancelled_stale_ids)),
        cancelled_stale_checkin_message_ids=tuple(dict.fromkeys(cancelled_stale_msg_ids)),
        orphan_vacate_result=orphan_vacate_result,
        effects=merge_post_commit_effects(wake_effects),
    )


async def process_due_checkins_for_rotation(
    *,
    server_id: int,
    rotation_id: UUID,
    now_utc: datetime | None = None,
    membership: ServerMembershipSnapshot | None = None,
    dispatcher: RotationEffectDispatcher | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
    candidate_loader: SchedulingCandidateLoaderProtocol | None = None,
    use_cache: bool = True,
) -> ProcessDueCheckinsResult | None:
    """Locks a running rotation, opens due check-ins, vacates orphaned shifts, and dispatches wakes."""
    validate_positive_snowflake(value=server_id, field_name="server_id")
    validate_membership_server(server_id=server_id, membership=membership)
    read_now = resolve_utc_now(curr_time=now_utc)

    # Phase 1: Preload candidates only when an outage-orphaned unconfirmed block sits at current_block
    # so routine check-in sweeps perform zero extra eligibility/cache reads.
    async def _preload_read(uow: RotationUnitOfWork) -> RotationPreloadInputs | Literal[False] | None:
        rotation = await uow.rotations.get(GetRotationInput(server_id=server_id, rotation_id=rotation_id))
        if rotation is None or rotation.status is not RotationStatus.RUNNING:
            return None
        current_block = floor_30m(ts=read_now)
        current_blocks = await uow.schedule.get_blocks(
            GetBlocksInput(
                rotation_id=rotation.id,
                server_id=server_id,
                start_utc=current_block,
                end_utc=current_block + BLOCK_STEP,
            )
        )
        has_orphan = any(block.state is RotationBlockState.UNCONFIRMED for block in current_blocks)
        if not has_orphan:
            return False
        return await read_preload_inputs_in_uow(
            uow=uow,
            server_id=server_id,
            rotation=rotation,
            read_now=read_now,
            include_current_block=True,
        )

    preload_state = await run_uow_with_retry(
        _preload_read,
        uow_factory=uow_factory,
        idempotent=True,
        operation_name="rotation_v2.process_due_checkins.preload",
    )
    if preload_state is None:
        return None

    preloaded: PreloadedRotationCandidates | None = None
    if preload_state is not False:
        preloaded = await load_preloaded_candidates(
            server_id=server_id,
            preload_inputs=preload_state,
            membership=membership,
            candidate_loader=candidate_loader,
            use_cache=use_cache,
        )

    async def _operation(
        uow: RotationUnitOfWork,
    ) -> tuple[ProcessDueCheckinsResult | None, tuple[NonChannelPostCommitEffect, ...]]:
        now = resolve_utc_now(curr_time=now_utc)
        locked = await uow.rotations.lock_for_update(server_id=server_id, rotation_id=rotation_id)
        if locked is None or locked.status is not RotationStatus.RUNNING:
            return None, ()
        result = await process_due_checkins_in_uow(
            uow=uow,
            server_id=server_id,
            locked_rotation=locked,
            now_utc=now,
            membership=membership,
            candidate_loader=candidate_loader,
            preloaded_candidates=scoped_preload_candidates(preloaded=preloaded, rotation_id=locked.id),
            use_cache=use_cache,
        )
        if result.has_changes:
            await uow.commit()
            return result, result.effects
        return result, ()

    result, effect_result = await run_uow_with_post_commit_effects(
        operation=_operation,
        dispatcher=dispatcher,
        uow_factory=uow_factory,
        operation_name="rotation_v2.process_due_checkins",
    )
    if result is None:
        return None
    return replace(result, effect_result=effect_result)


async def confirm_checkin(
    *,
    server_id: int,
    actor: RotationActor,
    checkin_id: UUID,
    now_utc: datetime | None = None,
    dispatcher: RotationEffectDispatcher | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> ConfirmCheckinResult:
    """Confirms an active shift check-in and locks its contiguous shift blocks to the player."""
    validate_positive_snowflake(value=server_id, field_name="server_id")

    async def _operation(
        uow: RotationUnitOfWork,
    ) -> tuple[ConfirmCheckinResult, tuple[NonChannelPostCommitEffect, ...]]:
        now = resolve_utc_now(curr_time=now_utc)
        initial = await uow.checkins.get(checkin_id=checkin_id)
        if initial is None:
            raise RotationV2ServiceError.checkin_not_found(checkin_id=checkin_id)

        locked = await uow.rotations.lock_for_update(server_id=server_id, rotation_id=initial.rotation_id)
        if locked is None:
            raise RotationV2ServiceError.checkin_not_found(checkin_id=checkin_id)

        checkin = await uow.checkins.get(checkin_id=checkin_id)
        if checkin is None:
            raise RotationV2ServiceError.checkin_not_found(checkin_id=checkin_id)
        shift_start, shift_end = _validate_active_checkin_for_actor(
            rotation=locked,
            checkin=checkin,
            actor=actor,
            now_utc=now,
            action="checkin_confirm",
        )

        team_name, slot = await require_slot_meta_in_uow(
            uow=uow,
            server_id=server_id,
            rotation_id=locked.id,
            slot_id=checkin.slot_id,
            alias=locked.alias,
        )

        slot_blocks = await uow.schedule.get_blocks(
            GetBlocksInput(
                rotation_id=locked.id,
                server_id=server_id,
                start_utc=shift_start,
                end_utc=shift_end,
                slot_id=checkin.slot_id,
                user_id=checkin.user_id,
            )
        )
        blocks_by_start = {ensure_utc_datetime(block.block_start_utc): block for block in slot_blocks}
        start_block = blocks_by_start.get(shift_start)
        if start_block is None or start_block.state is not RotationBlockState.UNCONFIRMED:
            raise RotationV2ServiceError.checkin_already_resolved(
                checkin_id=checkin.id,
                checkin_status=RotationCheckinStatus.CANCELLED,
            )

        unconfirmed_run = walk_contiguous_user_shift_blocks(
            blocks_by_start=blocks_by_start,
            user_id=checkin.user_id,
            start_utc=shift_start,
            allowed_states=(RotationBlockState.UNCONFIRMED,),
            max_blocks=max(1, (shift_end - shift_start) // BLOCK_STEP),
        )
        confirmed_blocks: tuple[RotationBlockRecord, ...] = ()
        if unconfirmed_run:
            confirmed_blocks = await uow.schedule.update_blocks_state(
                UpdateBlocksStateInput(
                    rotation_id=locked.id,
                    server_id=server_id,
                    slot_id=checkin.slot_id,
                    block_starts_utc=tuple(ensure_utc_datetime(block.block_start_utc) for block in unconfirmed_run),
                    new_state=RotationBlockState.CONFIRMED,
                    curr_time=now,
                )
            )

        resolved = await uow.checkins.resolve(
            ResolveCheckinInput(
                checkin_id=checkin.id,
                status=RotationCheckinStatus.CONFIRMED,
                resolved_at=now,
            )
        )
        effects: tuple[NonChannelPostCommitEffect, ...] = (
            SchedulerWakeEffect(
                wake_kind=RotationWakeKind.PLAYTIME_BOUNDARY,
                wake_at_utc=shift_start,
                rotation_id=locked.id,
            ),
        )
        await uow.commit()
        return (
            ConfirmCheckinResult(
                rotation=locked,
                checkin=resolved,
                slot=slot,
                team_name=team_name,
                confirmed_blocks=confirmed_blocks,
            ),
            effects,
        )

    result, effect_result = await run_uow_with_post_commit_effects(
        operation=_operation,
        dispatcher=dispatcher,
        uow_factory=uow_factory,
        operation_name="rotation_v2.confirm_checkin",
    )
    return replace(result, effect_result=effect_result)


async def decline_checkin(
    *,
    server_id: int,
    actor: RotationActor,
    checkin_id: UUID,
    now_utc: datetime | None = None,
    membership: ServerMembershipSnapshot | None = None,
    dispatcher: RotationEffectDispatcher | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
    candidate_loader: SchedulingCandidateLoaderProtocol | None = None,
    use_cache: bool = True,
) -> DeclineCheckinResult:
    """Declines an active check-in, opts the player out, and re-covers future/imminent blocks."""
    validate_positive_snowflake(value=server_id, field_name="server_id")
    validate_membership_server(server_id=server_id, membership=membership)
    read_now = resolve_utc_now(curr_time=now_utc)

    # Phase 1: Authorize and gather preload inputs outside the FOR UPDATE lock.
    async def _preload_read(uow: RotationUnitOfWork) -> RotationPreloadInputs | None:
        checkin = await uow.checkins.get(checkin_id=checkin_id)
        if checkin is None:
            raise RotationV2ServiceError.checkin_not_found(checkin_id=checkin_id)
        rotation = await uow.rotations.get(GetRotationInput(server_id=server_id, rotation_id=checkin.rotation_id))
        if rotation is None:
            raise RotationV2ServiceError.checkin_not_found(checkin_id=checkin_id)
        shift_start, _ = _validate_active_checkin_for_actor(
            rotation=rotation,
            checkin=checkin,
            actor=actor,
            now_utc=read_now,
            action="checkin_decline",
        )
        start_blocks = await uow.schedule.get_blocks(
            GetBlocksInput(
                rotation_id=rotation.id,
                server_id=server_id,
                start_utc=shift_start,
                end_utc=shift_start + BLOCK_STEP,
                slot_id=checkin.slot_id,
                user_id=checkin.user_id,
            )
        )
        if not start_blocks or start_blocks[0].state is not RotationBlockState.UNCONFIRMED:
            raise RotationV2ServiceError.checkin_already_resolved(
                checkin_id=checkin.id,
                checkin_status=RotationCheckinStatus.CANCELLED,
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
        operation_name="rotation_v2.decline_checkin.preload",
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

    # Phase 3: Lock rotation, resolve check-in BEFORE vacating (so vacate does not overwrite as CANCELLED).
    async def _operation(
        uow: RotationUnitOfWork,
    ) -> tuple[DeclineCheckinResult, tuple[NonChannelPostCommitEffect, ...]]:
        now = resolve_utc_now(curr_time=now_utc)
        current_block = floor_30m(ts=now)
        initial = await uow.checkins.get(checkin_id=checkin_id)
        if initial is None:
            raise RotationV2ServiceError.checkin_not_found(checkin_id=checkin_id)

        locked = await uow.rotations.lock_for_update(server_id=server_id, rotation_id=initial.rotation_id)
        if locked is None:
            raise RotationV2ServiceError.checkin_not_found(checkin_id=checkin_id)

        checkin = await uow.checkins.get(checkin_id=checkin_id)
        if checkin is None:
            raise RotationV2ServiceError.checkin_not_found(checkin_id=checkin_id)
        shift_start, shift_end = _validate_active_checkin_for_actor(
            rotation=locked,
            checkin=checkin,
            actor=actor,
            now_utc=now,
            action="checkin_decline",
        )

        team_name, slot = await require_slot_meta_in_uow(
            uow=uow,
            server_id=server_id,
            rotation_id=locked.id,
            slot_id=checkin.slot_id,
            alias=locked.alias,
        )

        # Verify the starting block is still assigned to this user as UNCONFIRMED before resolving
        # the check-in as DECLINED so stale button clicks return CHECKIN_ALREADY_RESOLVED.
        slot_blocks = await uow.schedule.get_blocks(
            GetBlocksInput(
                rotation_id=locked.id,
                server_id=server_id,
                start_utc=shift_start,
                end_utc=shift_end,
                slot_id=checkin.slot_id,
                user_id=checkin.user_id,
            )
        )
        start_block = next(
            (block for block in slot_blocks if ensure_utc_datetime(block.block_start_utc) == shift_start),
            None,
        )
        if start_block is None or start_block.state is not RotationBlockState.UNCONFIRMED:
            raise RotationV2ServiceError.checkin_already_resolved(
                checkin_id=checkin.id,
                checkin_status=RotationCheckinStatus.CANCELLED,
            )

        resolved = await uow.checkins.resolve(
            ResolveCheckinInput(
                checkin_id=checkin.id,
                status=RotationCheckinStatus.DECLINED,
                resolved_at=now,
            )
        )

        blocks_to_vacate = _collect_unconfirmed_blocks_for_checkin(
            blocks=slot_blocks,
            checkin=checkin,
            current_block=current_block,
        )

        vacate_result = await vacate_blocks_in_uow(
            uow=uow,
            server_id=server_id,
            locked_rotation=locked,
            spec=VacateBlocksSpec(
                reason=RotationBlockVacateReason.CHECKIN_DECLINED,
                blocks_to_vacate=blocks_to_vacate,
                now_utc=now,
                opt_out_reason=RotationOptOutReason.CHECKIN_DECLINED,
                playtime_end_reason=None,
                fill_reason=RotationFillReason.CHECKIN_DECLINED,
                requested_by_user_id=actor.user_id,
                reschedule_future=True,
                open_imminent_fills=True,
            ),
            membership=membership,
            candidate_loader=candidate_loader,
            preloaded_candidates=scoped_preload_candidates(preloaded=preloaded, rotation_id=locked.id),
            use_cache=use_cache,
        )
        await uow.commit()
        return (
            DeclineCheckinResult(
                rotation=vacate_result.rotation,
                checkin=resolved,
                slot=slot,
                team_name=team_name,
                vacate_result=vacate_result,
            ),
            vacate_result.effects,
        )

    result, effect_result = await run_uow_with_post_commit_effects(
        operation=_operation,
        dispatcher=dispatcher,
        uow_factory=uow_factory,
        operation_name="rotation_v2.decline_checkin",
    )
    return replace(result, effect_result=effect_result)


async def expire_due_checkins_in_uow(
    *,
    uow: RotationUnitOfWork,
    server_id: int,
    locked_rotation: RotationRecord,
    now_utc: datetime,
    membership: ServerMembershipSnapshot | None = None,
    candidate_loader: SchedulingCandidateLoaderProtocol | None = None,
    preloaded_candidates: LoadedSchedulingCandidates | None = None,
    use_cache: bool = True,
) -> ExpireDueCheckinsResult:
    """Expires overdue `pinged` check-ins on `locked_rotation` and vacates their unconfirmed blocks."""
    validate_positive_snowflake(value=server_id, field_name="server_id")
    validate_membership_server(server_id=server_id, membership=membership)
    validate_locked_rotation_server(locked_rotation=locked_rotation, server_id=server_id)
    now = ensure_utc_datetime(now_utc)
    if locked_rotation.status is not RotationStatus.RUNNING:
        return ExpireDueCheckinsResult(rotation=locked_rotation)

    active_checkins = await uow.checkins.list_active_for_rotation(rotation_id=locked_rotation.id)
    due_checkins = [
        checkin
        for checkin in active_checkins
        if checkin.status is RotationCheckinStatus.PINGED and ensure_utc_datetime(checkin.deadline_at) <= now
    ]
    if not due_checkins:
        return ExpireDueCheckinsResult(rotation=locked_rotation)

    current_block = floor_30m(ts=now)
    # Resolve all overdue check-ins to EXPIRED before calling vacate_blocks_in_uow so Phase 3
    # cleanup does not overwrite them as CANCELLED.
    expired_checkins: list[RotationCheckinRecord] = []
    expired_msg_ids: list[int] = []
    for checkin in due_checkins:
        resolved = await uow.checkins.resolve(
            ResolveCheckinInput(
                checkin_id=checkin.id,
                status=RotationCheckinStatus.EXPIRED,
                resolved_at=now,
            )
        )
        expired_checkins.append(resolved)
        if checkin.message_id is not None:
            expired_msg_ids.append(checkin.message_id)

    window_start = min(max(current_block, ensure_utc_datetime(item.shift_start_utc)) for item in due_checkins)
    window_end = max(ensure_utc_datetime(item.shift_end_utc) for item in due_checkins)
    blocks_to_vacate_by_key: dict[tuple[UUID, datetime], RotationBlockRecord] = {}
    if window_end > window_start:
        all_blocks = await uow.schedule.get_blocks(
            GetBlocksInput(
                rotation_id=locked_rotation.id,
                server_id=server_id,
                start_utc=window_start,
                end_utc=window_end,
            )
        )
        for checkin in due_checkins:
            for block in _collect_unconfirmed_blocks_for_checkin(
                blocks=all_blocks,
                checkin=checkin,
                current_block=current_block,
            ):
                blocks_to_vacate_by_key[(block.slot_id, ensure_utc_datetime(block.block_start_utc))] = block

    vacate_result = await vacate_blocks_in_uow(
        uow=uow,
        server_id=server_id,
        locked_rotation=locked_rotation,
        spec=VacateBlocksSpec(
            reason=RotationBlockVacateReason.CHECKIN_EXPIRED,
            blocks_to_vacate=tuple(blocks_to_vacate_by_key.values()),
            now_utc=now,
            opt_out_reason=RotationOptOutReason.CHECKIN_EXPIRED,
            playtime_end_reason=None,
            fill_reason=RotationFillReason.CHECKIN_EXPIRED,
            reschedule_future=True,
            open_imminent_fills=True,
        ),
        membership=membership,
        candidate_loader=candidate_loader,
        preloaded_candidates=preloaded_candidates,
        use_cache=use_cache,
    )
    return ExpireDueCheckinsResult(
        rotation=vacate_result.rotation,
        expired_checkins=tuple(expired_checkins),
        expired_checkin_message_ids=tuple(dict.fromkeys(expired_msg_ids)),
        vacate_result=vacate_result,
        effects=vacate_result.effects,
    )


async def expire_due_checkins_for_rotation(
    *,
    server_id: int,
    rotation_id: UUID,
    now_utc: datetime | None = None,
    membership: ServerMembershipSnapshot | None = None,
    dispatcher: RotationEffectDispatcher | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
    candidate_loader: SchedulingCandidateLoaderProtocol | None = None,
    use_cache: bool = True,
) -> ExpireDueCheckinsResult | None:
    """Locks a running rotation, expires overdue check-ins, vacates their blocks, and dispatches effects."""
    validate_positive_snowflake(value=server_id, field_name="server_id")
    validate_membership_server(server_id=server_id, membership=membership)
    read_now = resolve_utc_now(curr_time=now_utc)

    # Phase 1: Skip candidate preload and the locked write pass when no deadline has arrived.
    async def _preload_read(uow: RotationUnitOfWork) -> RotationPreloadInputs | RotationRecord | None:
        rotation = await uow.rotations.get(GetRotationInput(server_id=server_id, rotation_id=rotation_id))
        if rotation is None or rotation.status is not RotationStatus.RUNNING:
            return None
        active = await uow.checkins.list_active_for_rotation(rotation_id=rotation.id)
        has_due = any(
            checkin.status is RotationCheckinStatus.PINGED and ensure_utc_datetime(checkin.deadline_at) <= read_now
            for checkin in active
        )
        if not has_due:
            return rotation
        return await read_preload_inputs_in_uow(
            uow=uow,
            server_id=server_id,
            rotation=rotation,
            read_now=read_now,
            include_current_block=True,
        )

    preload_state = await run_uow_with_retry(
        _preload_read,
        uow_factory=uow_factory,
        idempotent=True,
        operation_name="rotation_v2.expire_due_checkins.preload",
    )
    if preload_state is None:
        return None
    if isinstance(preload_state, RotationRecord):
        return ExpireDueCheckinsResult(rotation=preload_state)

    preloaded = await load_preloaded_candidates(
        server_id=server_id,
        preload_inputs=preload_state,
        membership=membership,
        candidate_loader=candidate_loader,
        use_cache=use_cache,
    )

    async def _operation(
        uow: RotationUnitOfWork,
    ) -> tuple[ExpireDueCheckinsResult | None, tuple[NonChannelPostCommitEffect, ...]]:
        now = resolve_utc_now(curr_time=now_utc)
        locked = await uow.rotations.lock_for_update(server_id=server_id, rotation_id=rotation_id)
        if locked is None or locked.status is not RotationStatus.RUNNING:
            return None, ()
        result = await expire_due_checkins_in_uow(
            uow=uow,
            server_id=server_id,
            locked_rotation=locked,
            now_utc=now,
            membership=membership,
            candidate_loader=candidate_loader,
            preloaded_candidates=scoped_preload_candidates(preloaded=preloaded, rotation_id=locked.id),
            use_cache=use_cache,
        )
        if result.has_changes:
            await uow.commit()
            return result, result.effects
        return result, ()

    result, effect_result = await run_uow_with_post_commit_effects(
        operation=_operation,
        dispatcher=dispatcher,
        uow_factory=uow_factory,
        operation_name="rotation_v2.expire_due_checkins",
    )
    if result is None:
        return None
    return replace(result, effect_result=effect_result)
