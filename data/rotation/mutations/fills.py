from collections.abc import Iterable
from datetime import datetime

from data.common.types import SnowflakeInput, UUIDInput
from data.rotation.constants import RotationFillReason, RotationOptOutReason
from data.rotation.mutation_handlers.fills import (
    handle_claim_rotation_gap,
    handle_create_open_slot_fill_request,
    handle_drop_seeking_fill_shift,
    handle_finalize_seeking_fill_shift_and_request,
    handle_keep_seeking_fill_shift,
    handle_prepare_seeking_fill_tail_and_opt_out,
    handle_record_fill_escalation_batch,
    handle_release_shift_chain_for_cover,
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


async def release_shift_chain_for_cover(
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
    """Releases a future shift chain (`>= ceil_30m(now + 15m)`) and records a `cover_requested` opt-out.

    Args:
        rotation_id: Rotation UUID primary key.
        server_id: Server Discord snowflake ID.
        slot_id: Target slot UUID.
        user_id: Shift holder Discord snowflake ID.
        effective_cutoff_utc: Inclusive UTC cutoff from which the chain is released.
        chain_start_utc: Inclusive start of the contiguous chain.
        chain_end_utc: Exclusive end of the contiguous chain.
        curr_time: Current UTC timestamp.

    Returns:
        A `ReleaseShiftChainForCoverResult`, or `None` if the rotation or slot does not exist.
    """
    return await handle_release_shift_chain_for_cover(
        rotation_id=rotation_id,
        server_id=server_id,
        slot_id=slot_id,
        user_id=user_id,
        effective_cutoff_utc=effective_cutoff_utc,
        chain_start_utc=chain_start_utc,
        chain_end_utc=chain_end_utc,
        curr_time=curr_time,
    )


async def prepare_seeking_fill_tail_and_opt_out(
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
    """Records an opt-out and clears the unlocked shift tail before `recompute_running_rotation_locked`.

    Args:
        rotation_id: Rotation UUID primary key.
        server_id: Server Discord snowflake ID.
        slot_id: Target slot UUID.
        user_id: Shift holder Discord snowflake ID.
        opt_out_start_utc: Inclusive start of the `RotationOptOut` window.
        chain_end_utc: Exclusive end of the `RotationOptOut` and shift chain window.
        tail_cutoff_utc: Unlocked tail cutoff (`ceil_30m(now + 15m)`) cleared prior to recompute.
        reason: Opt-out reason (`cover_requested` or `checkin_unconfirmed`).
        curr_time: Current UTC timestamp.

    Returns:
        A `PrepareSeekingFillTailResult`, or `None` if the rotation or slot does not exist.
    """
    return await handle_prepare_seeking_fill_tail_and_opt_out(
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


async def finalize_seeking_fill_shift_and_request(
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
    """Coalesces a `seeking_fill` shift and creates its 1:1 active `RotationFillRequest`.

    Args:
        rotation_id: Rotation UUID primary key.
        server_id: Server Discord snowflake ID.
        slot_id: Target slot UUID.
        user_id: Holder Discord snowflake ID.
        seeking_start_utc: Inclusive start of the `seeking_fill` window.
        max_end_utc: Exclusive upper bound (typically original `chain_end_utc`).
        requested_by_user_id: Optional user ID that triggered the fill request.
        reason: Fill request reason (`cover_requested` or `checkin_unconfirmed`).
        curr_time: Current UTC timestamp.

    Returns:
        A `FinalizeSeekingFillResult`, or `None` if the rotation or slot does not exist.
    """
    return await handle_finalize_seeking_fill_shift_and_request(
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


async def create_open_slot_fill_request(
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
    """Creates or coalesces an active open-slot (`shift_id IS NULL`) `RotationFillRequest`.

    Args:
        rotation_id: Rotation UUID primary key.
        server_id: Server Discord snowflake ID.
        slot_id: Target slot UUID.
        gap_start_utc: Inclusive start of the uncovered gap in UTC.
        gap_end_utc: Exclusive end of the uncovered gap in UTC.
        reason: Fill request reason (`slot_vacated` or `checkin_declined`).
        requested_by_user_id: Optional user ID that triggered the fill request.
        curr_time: Current UTC timestamp.

    Returns:
        A `CreateOpenSlotFillRequestResult`, or `None` if the rotation or slot does not exist.
    """
    return await handle_create_open_slot_fill_request(
        rotation_id=rotation_id,
        server_id=server_id,
        slot_id=slot_id,
        gap_start_utc=gap_start_utc,
        gap_end_utc=gap_end_utc,
        reason=reason,
        requested_by_user_id=requested_by_user_id,
        curr_time=curr_time,
    )


async def record_fill_escalation_batch(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    fill_request_id: UUIDInput,
    pinged_user_ids: Iterable[SnowflakeInput],
    prompt_message_id: SnowflakeInput | None = None,
    next_escalation_at: datetime | None,
    curr_time: datetime,
) -> RecordFillEscalationBatchResult | None:
    """Records a 10-player fill escalation batch on an active `RotationFillRequest`.

    Args:
        rotation_id: Rotation UUID primary key.
        server_id: Server Discord snowflake ID.
        fill_request_id: Target active fill request UUID.
        pinged_user_ids: Newly pinged Discord user IDs in this batch.
        prompt_message_id: Discord message ID of the newly posted fill card, or `None` when
            updating escalation state without posting a replacement card.
        next_escalation_at: Next 5-minute escalation timestamp in UTC, or `None` when exhausted.
        curr_time: Current UTC timestamp.

    Returns:
        A `RecordFillEscalationBatchResult`, or `None` if the rotation does not exist.
    """
    return await handle_record_fill_escalation_batch(
        rotation_id=rotation_id,
        server_id=server_id,
        fill_request_id=fill_request_id,
        pinged_user_ids=pinged_user_ids,
        prompt_message_id=prompt_message_id,
        next_escalation_at=next_escalation_at,
        curr_time=curr_time,
    )


async def keep_seeking_fill_shift(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    fill_request_id: UUIDInput,
    user_id: SnowflakeInput,
    curr_time: datetime,
) -> KeepSeekingFillShiftResult | None:
    """Confirms a `seeking_fill` shift (`Keep Shift`), cancels its fill request, and cleans opt-outs.

    Args:
        rotation_id: Rotation UUID primary key.
        server_id: Server Discord snowflake ID.
        fill_request_id: Target active fill request UUID.
        user_id: Discord user ID of the shift holder clicking `Keep Shift`.
        curr_time: Current UTC timestamp.

    Returns:
        A `KeepSeekingFillShiftResult`, or `None` if the rotation does not exist.
    """
    return await handle_keep_seeking_fill_shift(
        rotation_id=rotation_id,
        server_id=server_id,
        fill_request_id=fill_request_id,
        user_id=user_id,
        curr_time=curr_time,
    )


async def drop_seeking_fill_shift(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    fill_request_id: UUIDInput,
    curr_time: datetime,
) -> DropSeekingFillShiftResult | None:
    """Drops a `seeking_fill` shift (`Drop Shift`), records `shift_dropped`, and detaches its fill request.

    Args:
        rotation_id: Rotation UUID primary key.
        server_id: Server Discord snowflake ID.
        fill_request_id: Target active fill request UUID.
        curr_time: Current UTC timestamp.

    Returns:
        A `DropSeekingFillShiftResult`, or `None` if the rotation does not exist.
    """
    return await handle_drop_seeking_fill_shift(
        rotation_id=rotation_id,
        server_id=server_id,
        fill_request_id=fill_request_id,
        curr_time=curr_time,
    )


async def claim_rotation_gap(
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
    """Atomically claims an open or `seeking_fill` rotation gap with GiST-safe ordering.

    Args:
        rotation_id: Rotation UUID primary key.
        server_id: Server Discord snowflake ID.
        user_id: Claimer Discord snowflake ID.
        slot_id: Target slot UUID.
        fill_request_id: Optional active fill request UUID when claiming from a fill card.
        target_gap_start_utc: Optional target gap start UTC when claiming from the sticky board.
        requested_duration_seconds: Requested duration in seconds when `is_full` is `False`.
        is_full: Whether to claim the entire live gap (clamped to 18 hours).
        curr_time: Current UTC timestamp.

    Returns:
        A `ClaimRotationGapResult`, or `None` if the rotation or slot does not exist.
    """
    return await handle_claim_rotation_gap(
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
