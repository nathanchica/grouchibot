from collections.abc import Iterable
from datetime import datetime

from data.common.types import SnowflakeInput, UUIDInput
from data.rotation.constants import RotationFillReason, RotationOptOutReason, RotationStatus
from data.rotation.executors.fills import claim as fill_claim_executors
from data.rotation.executors.fills import cover as fill_cover_executors
from data.rotation.executors.fills import requests as fill_request_executors
from data.rotation.mutation_handlers.common import (
    LockedRotationContext,
    find_slot_by_id,
    guard_shift_exclusion_errors,
    require_rotation_status,
    run_locked_rotation_tx,
    touch_and_reload_rotation,
)
from data.rotation.types import (
    ClaimRotationGapResult,
    CreateOpenSlotFillRequestResult,
    DropSeekingFillShiftResult,
    FinalizeSeekingFillResult,
    KeepSeekingFillShiftResult,
    PrepareSeekingFillTailResult,
    RecordFillEscalationBatchResult,
    ReleaseShiftChainForCoverResult,
)
from data.rotation.validators import (
    ClaimRotationGapInput,
    CreateOpenSlotFillRequestInput,
    DropSeekingFillShiftInput,
    FinalizeSeekingFillInput,
    KeepSeekingFillShiftInput,
    PrepareSeekingFillTailInput,
    RecordFillEscalationBatchInput,
    ReleaseShiftChainForCoverInput,
)


async def handle_release_shift_chain_for_cover(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    slot_id: UUIDInput,
    user_id: SnowflakeInput,
    effective_cutoff_utc: datetime,
    chain_start_utc: datetime,
    chain_end_utc: datetime,
    curr_time: datetime,
) -> ReleaseShiftChainForCoverResult | None:
    """Validates inputs and releases a future shift chain (`>= ceil_30m(now + 15m)`) for cover."""
    params = ReleaseShiftChainForCoverInput(
        rotation_id=rotation_id,
        server_id=server_id,
        slot_id=slot_id,
        user_id=user_id,
        effective_cutoff_utc=effective_cutoff_utc,
        chain_start_utc=chain_start_utc,
        chain_end_utc=chain_end_utc,
        curr_time=curr_time,
    )

    async def _operation(ctx: LockedRotationContext) -> ReleaseShiftChainForCoverResult | None:
        require_rotation_status(rotation=ctx.rotation, expected_status=RotationStatus.RUNNING)
        if find_slot_by_id(rotation=ctx.rotation, slot_id=params.slot_id) is None:
            return None
        superseded_checkin_ids, cancelled_prompt_ids = await fill_cover_executors.release_shift_chain_for_cover(
            session=ctx.session,
            rotation_id=params.rotation_id,
            slot_id=params.slot_id,
            user_id=params.user_id,
            effective_cutoff_utc=params.effective_cutoff_utc,
            chain_start_utc=params.chain_start_utc,
            chain_end_utc=params.chain_end_utc,
            curr_time=params.curr_time,
        )
        reloaded = await touch_and_reload_rotation(
            session=ctx.session,
            server_id=params.server_id,
            rotation_id=params.rotation_id,
            curr_time=params.curr_time,
        )
        return ReleaseShiftChainForCoverResult(
            rotation=reloaded,
            slot_id=params.slot_id,
            user_id=params.user_id,
            effective_cutoff_utc=params.effective_cutoff_utc,
            chain_start_utc=params.chain_start_utc,
            chain_end_utc=params.chain_end_utc,
            superseded_checkin_message_ids=superseded_checkin_ids,
            cancelled_fill_prompt_message_ids=cancelled_prompt_ids,
        )

    return await run_locked_rotation_tx(
        rotation_id=params.rotation_id,
        server_id=params.server_id,
        curr_time=params.curr_time,
        operation=_operation,
    )


async def handle_prepare_seeking_fill_tail_and_opt_out(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    slot_id: UUIDInput,
    user_id: SnowflakeInput,
    opt_out_start_utc: datetime,
    chain_end_utc: datetime,
    tail_cutoff_utc: datetime,
    reason: RotationOptOutReason | str,
    curr_time: datetime,
) -> PrepareSeekingFillTailResult | None:
    """Validates inputs, records opt-out, and clears the unlocked tail prior to recompute."""
    params = PrepareSeekingFillTailInput(
        rotation_id=rotation_id,
        server_id=server_id,
        slot_id=slot_id,
        user_id=user_id,
        opt_out_start_utc=opt_out_start_utc,
        chain_end_utc=chain_end_utc,
        tail_cutoff_utc=tail_cutoff_utc,
        reason=reason,
        curr_time=curr_time,
    )

    async def _operation(ctx: LockedRotationContext) -> PrepareSeekingFillTailResult | None:
        require_rotation_status(rotation=ctx.rotation, expected_status=RotationStatus.RUNNING)
        if find_slot_by_id(rotation=ctx.rotation, slot_id=params.slot_id) is None:
            return None
        tail_data = await fill_cover_executors.prepare_seeking_fill_tail_and_opt_out(
            session=ctx.session,
            rotation_id=params.rotation_id,
            slot_id=params.slot_id,
            user_id=params.user_id,
            opt_out_start_utc=params.opt_out_start_utc,
            chain_end_utc=params.chain_end_utc,
            tail_cutoff_utc=params.tail_cutoff_utc,
            reason=params.reason,
            curr_time=params.curr_time,
        )
        reloaded = await touch_and_reload_rotation(
            session=ctx.session,
            server_id=params.server_id,
            rotation_id=params.rotation_id,
            curr_time=params.curr_time,
        )
        return PrepareSeekingFillTailResult(
            rotation=reloaded,
            slot_id=params.slot_id,
            user_id=params.user_id,
            opt_out_start_utc=params.opt_out_start_utc,
            chain_end_utc=params.chain_end_utc,
            tail_cutoff_utc=params.tail_cutoff_utc,
            deleted_shift_ids=tail_data.deleted_shift_ids,
            trimmed_shift_id=tail_data.trimmed_shift_id,
            superseded_checkin_message_ids=tail_data.superseded_checkin_message_ids,
            cancelled_fill_prompt_message_ids=tail_data.cancelled_fill_prompt_message_ids,
        )

    return await run_locked_rotation_tx(
        rotation_id=params.rotation_id,
        server_id=params.server_id,
        curr_time=params.curr_time,
        operation=_operation,
    )


async def handle_finalize_seeking_fill_shift_and_request(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    slot_id: UUIDInput,
    user_id: SnowflakeInput,
    seeking_start_utc: datetime,
    max_end_utc: datetime,
    requested_by_user_id: SnowflakeInput | None = None,
    reason: RotationFillReason | str,
    curr_time: datetime,
) -> FinalizeSeekingFillResult | None:
    """Validates inputs, coalesces a `seeking_fill` shift, and creates its 1:1 active fill request."""
    params = FinalizeSeekingFillInput(
        rotation_id=rotation_id,
        server_id=server_id,
        slot_id=slot_id,
        user_id=user_id,
        seeking_start_utc=seeking_start_utc,
        max_end_utc=max_end_utc,
        requested_by_user_id=requested_by_user_id,
        reason=reason,
        curr_time=curr_time,
    )

    async def _operation(ctx: LockedRotationContext) -> FinalizeSeekingFillResult | None:
        require_rotation_status(rotation=ctx.rotation, expected_status=RotationStatus.RUNNING)
        if find_slot_by_id(rotation=ctx.rotation, slot_id=params.slot_id) is None:
            return None
        with guard_shift_exclusion_errors():
            (
                shift,
                fill_request,
                superseded_checkin_ids,
                cancelled_prompt_ids,
            ) = await fill_cover_executors.finalize_seeking_fill_shift_and_request(
                session=ctx.session,
                rotation_id=params.rotation_id,
                server_id=params.server_id,
                slot_id=params.slot_id,
                user_id=params.user_id,
                seeking_start_utc=params.seeking_start_utc,
                max_end_utc=params.max_end_utc,
                requested_by_user_id=params.requested_by_user_id,
                reason=params.reason,
                curr_time=params.curr_time,
            )
        # Detach flushed ORM rows before expire_all() runs during rotation reload.
        ctx.session.expunge(shift)
        ctx.session.expunge(fill_request)
        reloaded = await touch_and_reload_rotation(
            session=ctx.session,
            server_id=params.server_id,
            rotation_id=params.rotation_id,
            curr_time=params.curr_time,
        )
        return FinalizeSeekingFillResult(
            rotation=reloaded,
            shift=shift,
            fill_request=fill_request,
            superseded_checkin_message_ids=superseded_checkin_ids,
            cancelled_fill_prompt_message_ids=cancelled_prompt_ids,
        )

    return await run_locked_rotation_tx(
        rotation_id=params.rotation_id,
        server_id=params.server_id,
        curr_time=params.curr_time,
        operation=_operation,
    )


async def handle_create_open_slot_fill_request(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    slot_id: UUIDInput,
    gap_start_utc: datetime,
    gap_end_utc: datetime,
    reason: RotationFillReason | str,
    requested_by_user_id: SnowflakeInput | None = None,
    curr_time: datetime,
) -> CreateOpenSlotFillRequestResult | None:
    """Validates inputs and creates or coalesces an open-slot (`shift_id IS NULL`) fill request."""
    params = CreateOpenSlotFillRequestInput(
        rotation_id=rotation_id,
        server_id=server_id,
        slot_id=slot_id,
        gap_start_utc=gap_start_utc,
        gap_end_utc=gap_end_utc,
        reason=reason,
        requested_by_user_id=requested_by_user_id,
        curr_time=curr_time,
    )

    async def _operation(ctx: LockedRotationContext) -> CreateOpenSlotFillRequestResult | None:
        require_rotation_status(rotation=ctx.rotation, expected_status=RotationStatus.RUNNING)
        if find_slot_by_id(rotation=ctx.rotation, slot_id=params.slot_id) is None:
            return None
        fill_request, coalesced, cancelled_prompt_ids = await fill_request_executors.create_open_slot_fill_request(
            session=ctx.session,
            rotation_id=params.rotation_id,
            slot_id=params.slot_id,
            gap_start_utc=params.gap_start_utc,
            gap_end_utc=params.gap_end_utc,
            reason=params.reason,
            requested_by_user_id=params.requested_by_user_id,
            curr_time=params.curr_time,
        )
        # Detach the flushed ORM row before expire_all() runs during rotation reload.
        ctx.session.expunge(fill_request)
        reloaded = await touch_and_reload_rotation(
            session=ctx.session,
            server_id=params.server_id,
            rotation_id=params.rotation_id,
            curr_time=params.curr_time,
        )
        return CreateOpenSlotFillRequestResult(
            rotation=reloaded,
            fill_request=fill_request,
            coalesced=coalesced,
            cancelled_fill_prompt_message_ids=cancelled_prompt_ids,
        )

    return await run_locked_rotation_tx(
        rotation_id=params.rotation_id,
        server_id=params.server_id,
        curr_time=params.curr_time,
        operation=_operation,
    )


async def handle_record_fill_escalation_batch(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    fill_request_id: UUIDInput,
    pinged_user_ids: Iterable[SnowflakeInput],
    prompt_message_id: SnowflakeInput | None = None,
    next_escalation_at: datetime | None,
    curr_time: datetime,
) -> RecordFillEscalationBatchResult | None:
    """Validates inputs and records a fill escalation batch on an active fill request."""
    params = RecordFillEscalationBatchInput(
        rotation_id=rotation_id,
        server_id=server_id,
        fill_request_id=fill_request_id,
        pinged_user_ids=pinged_user_ids,
        prompt_message_id=prompt_message_id,
        next_escalation_at=next_escalation_at,
        curr_time=curr_time,
    )

    async def _operation(ctx: LockedRotationContext) -> RecordFillEscalationBatchResult | None:
        require_rotation_status(rotation=ctx.rotation, expected_status=RotationStatus.RUNNING)
        fill_request, previous_prompt_message_id = await fill_request_executors.record_fill_escalation_batch(
            session=ctx.session,
            rotation_id=params.rotation_id,
            fill_request_id=params.fill_request_id,
            pinged_user_ids=params.pinged_user_ids,
            prompt_message_id=params.prompt_message_id,
            next_escalation_at=params.next_escalation_at,
            curr_time=params.curr_time,
        )
        # Detach the flushed ORM row before expire_all() runs during rotation reload.
        ctx.session.expunge(fill_request)
        reloaded = await touch_and_reload_rotation(
            session=ctx.session,
            server_id=params.server_id,
            rotation_id=params.rotation_id,
            curr_time=params.curr_time,
        )
        return RecordFillEscalationBatchResult(
            rotation=reloaded,
            fill_request=fill_request,
            previous_prompt_message_id=previous_prompt_message_id,
        )

    return await run_locked_rotation_tx(
        rotation_id=params.rotation_id,
        server_id=params.server_id,
        curr_time=params.curr_time,
        operation=_operation,
    )


async def handle_keep_seeking_fill_shift(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    fill_request_id: UUIDInput,
    user_id: SnowflakeInput,
    curr_time: datetime,
) -> KeepSeekingFillShiftResult | None:
    """Validates inputs and confirms a `seeking_fill` shift via `Keep Shift`."""
    params = KeepSeekingFillShiftInput(
        rotation_id=rotation_id,
        server_id=server_id,
        fill_request_id=fill_request_id,
        user_id=user_id,
        curr_time=curr_time,
    )

    async def _operation(ctx: LockedRotationContext) -> KeepSeekingFillShiftResult | None:
        require_rotation_status(rotation=ctx.rotation, expected_status=RotationStatus.RUNNING)
        shift, prompt_message_id, cleared_opt_out_count = await fill_request_executors.keep_seeking_fill_shift(
            session=ctx.session,
            rotation_id=params.rotation_id,
            fill_request_id=params.fill_request_id,
            user_id=params.user_id,
            curr_time=params.curr_time,
        )
        # Detach the flushed ORM row before expire_all() runs during rotation reload.
        ctx.session.expunge(shift)
        reloaded = await touch_and_reload_rotation(
            session=ctx.session,
            server_id=params.server_id,
            rotation_id=params.rotation_id,
            curr_time=params.curr_time,
        )
        return KeepSeekingFillShiftResult(
            rotation=reloaded,
            shift=shift,
            fill_request_id=params.fill_request_id,
            prompt_message_id=prompt_message_id,
            cleared_opt_out_count=cleared_opt_out_count,
        )

    return await run_locked_rotation_tx(
        rotation_id=params.rotation_id,
        server_id=params.server_id,
        curr_time=params.curr_time,
        operation=_operation,
    )


async def handle_drop_seeking_fill_shift(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    fill_request_id: UUIDInput,
    curr_time: datetime,
) -> DropSeekingFillShiftResult | None:
    """Validates inputs and drops a `seeking_fill` shift via `Drop Shift`."""
    params = DropSeekingFillShiftInput(
        rotation_id=rotation_id,
        server_id=server_id,
        fill_request_id=fill_request_id,
        curr_time=curr_time,
    )

    async def _operation(ctx: LockedRotationContext) -> DropSeekingFillShiftResult | None:
        require_rotation_status(rotation=ctx.rotation, expected_status=RotationStatus.RUNNING)
        dropped = await fill_request_executors.drop_seeking_fill_shift(
            session=ctx.session,
            rotation_id=params.rotation_id,
            fill_request_id=params.fill_request_id,
            curr_time=params.curr_time,
        )
        # Detach the flushed ORM row before expire_all() runs during rotation reload.
        ctx.session.expunge(dropped.fill_request)
        reloaded = await touch_and_reload_rotation(
            session=ctx.session,
            server_id=params.server_id,
            rotation_id=params.rotation_id,
            curr_time=params.curr_time,
        )
        return DropSeekingFillShiftResult(
            rotation=reloaded,
            slot_id=dropped.slot_id,
            user_id=dropped.user_id,
            dropped_at=params.curr_time,
            fill_request=dropped.fill_request,
            fill_request_closed=dropped.fill_request_closed,
            prompt_message_id=dropped.prompt_message_id,
        )

    return await run_locked_rotation_tx(
        rotation_id=params.rotation_id,
        server_id=params.server_id,
        curr_time=params.curr_time,
        operation=_operation,
    )


async def handle_claim_rotation_gap(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    user_id: SnowflakeInput,
    slot_id: UUIDInput,
    fill_request_id: UUIDInput | None = None,
    target_gap_start_utc: datetime | None = None,
    requested_duration_seconds: int | None = None,
    is_full: bool = False,
    curr_time: datetime,
) -> ClaimRotationGapResult | None:
    """Validates inputs and atomically claims an open or `seeking_fill` rotation gap."""
    params = ClaimRotationGapInput(
        rotation_id=rotation_id,
        server_id=server_id,
        user_id=user_id,
        slot_id=slot_id,
        fill_request_id=fill_request_id,
        target_gap_start_utc=target_gap_start_utc,
        requested_duration_seconds=requested_duration_seconds,
        is_full=is_full,
        curr_time=curr_time,
    )

    async def _operation(ctx: LockedRotationContext) -> ClaimRotationGapResult | None:
        require_rotation_status(rotation=ctx.rotation, expected_status=RotationStatus.RUNNING)
        if find_slot_by_id(rotation=ctx.rotation, slot_id=params.slot_id) is None:
            return None
        with guard_shift_exclusion_errors():
            claimed = await fill_claim_executors.claim_rotation_gap(
                session=ctx.session,
                rotation=ctx.rotation,
                user_id=params.user_id,
                slot_id=params.slot_id,
                fill_request_id=params.fill_request_id,
                target_gap_start_utc=params.target_gap_start_utc,
                requested_duration_seconds=params.requested_duration_seconds,
                is_full=params.is_full,
                curr_time=params.curr_time,
            )
        # Detach flushed ORM rows before expire_all() runs during rotation reload.
        ctx.session.expunge(claimed.shift)
        if claimed.fill_request is not None:
            ctx.session.expunge(claimed.fill_request)
        reloaded = await touch_and_reload_rotation(
            session=ctx.session,
            server_id=params.server_id,
            rotation_id=params.rotation_id,
            curr_time=params.curr_time,
        )
        return ClaimRotationGapResult(
            rotation=reloaded,
            shift=claimed.shift,
            slot_id=params.slot_id,
            claimer_user_id=params.user_id,
            relieved_user_id=claimed.relieved_user_id,
            claim_start_utc=claimed.claim_start_utc,
            claim_end_utc=claimed.claim_end_utc,
            fill_request=claimed.fill_request,
            fill_request_closed=claimed.fill_request_closed,
            prompt_message_id=claimed.prompt_message_id,
            superseded_checkin_message_ids=claimed.superseded_checkin_message_ids,
        )

    return await run_locked_rotation_tx(
        rotation_id=params.rotation_id,
        server_id=params.server_id,
        curr_time=params.curr_time,
        operation=_operation,
    )
