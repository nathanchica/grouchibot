from datetime import datetime, timedelta
from typing import Final
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from data.common.errors import RotationCheckinStateError, RotationShiftNotFoundError
from data.common.validators import ensure_utc_datetime
from data.rotation.constants import (
    ROTATION_CHECKIN_LEAD_MINUTES,
    RotationCheckinStatus,
    RotationFillReason,
    RotationFillStatus,
    RotationOptOutReason,
)
from data.rotation.executors.overrides._helpers import (
    cancel_active_fill_requests,
    delete_shifts_by_ids,
    extract_checkin_message_id,
    walk_contiguous_shifts_forward,
)
from data.rotation.executors.overrides.common import insert_rotation_opt_out
from data.rotation.models import RotationFillRequest, RotationShift
from data.rotation.types import DeclinedShiftCheckinData

NOSHOW_AUTO_VACATE_DELAY: Final[timedelta] = timedelta(minutes=ROTATION_CHECKIN_LEAD_MINUTES)


async def _load_rotation_shift(
    *,
    session: AsyncSession,
    rotation_id: UUID,
    shift_id: UUID,
) -> RotationShift:
    """Loads a `RotationShift` by `(rotation_id, shift_id)` or raises `RotationShiftNotFoundError`."""
    stmt = (
        select(RotationShift)
        .where(
            RotationShift.rotation_id == rotation_id,
            RotationShift.id == shift_id,
        )
        .execution_options(populate_existing=True)
    )
    shift = (await session.execute(stmt)).scalar_one_or_none()
    if shift is None:
        raise RotationShiftNotFoundError(shift_id=shift_id)
    return shift


async def _load_pinged_shift_for_holder(
    *,
    session: AsyncSession,
    rotation_id: UUID,
    shift_id: UUID,
    user_id: int,
    norm_now: datetime,
) -> RotationShift:
    """Loads a shift and verifies it is still live, held by `user_id`, and in `pinged` status."""
    shift = await _load_rotation_shift(session=session, rotation_id=rotation_id, shift_id=shift_id)
    if norm_now >= ensure_utc_datetime(shift.end_utc):
        raise RotationCheckinStateError(
            shift_id=shift_id,
            current_status=shift.checkin_status,
            reason="shift has already ended",
        )
    if int(shift.user_id) != user_id:
        raise RotationCheckinStateError(
            shift_id=shift_id,
            current_status=shift.checkin_status,
            reason="caller is not the shift holder",
            is_wrong_holder=True,
        )
    if shift.checkin_status is not RotationCheckinStatus.PINGED:
        raise RotationCheckinStateError(
            shift_id=shift_id,
            current_status=shift.checkin_status,
            expected_status=RotationCheckinStatus.PINGED,
        )
    return shift


async def mark_shift_checkin_pinged(
    *,
    session: AsyncSession,
    rotation_id: UUID,
    shift_id: UUID,
    checkin_message_id: int,
    curr_time: datetime,
) -> RotationShift:
    """Transitions a `pending` shift to `pinged` and records its check-in message metadata.

    Args:
        session: Active SQLAlchemy async session.
        rotation_id: Owning rotation UUID.
        shift_id: Target shift UUID.
        checkin_message_id: Discord message ID of the posted check-in card.
        curr_time: Current UTC timestamp recorded as `checkin_pinged_at` and `updated_at`.

    Returns:
        The updated `RotationShift` row.
    """
    norm_now = ensure_utc_datetime(curr_time)
    shift = await _load_rotation_shift(session=session, rotation_id=rotation_id, shift_id=shift_id)
    if shift.checkin_status is not RotationCheckinStatus.PENDING:
        raise RotationCheckinStateError(
            shift_id=shift_id,
            current_status=shift.checkin_status,
            expected_status=RotationCheckinStatus.PENDING,
        )

    shift.checkin_status = RotationCheckinStatus.PINGED
    shift.checkin_pinged_at = norm_now
    shift.checkin_message_id = checkin_message_id
    shift.updated_at = norm_now
    await session.flush()
    return shift


async def confirm_shift_checkin(
    *,
    session: AsyncSession,
    rotation_id: UUID,
    shift_id: UUID,
    user_id: int,
    curr_time: datetime,
) -> tuple[RotationShift, int | None]:
    """Confirms a `pinged` handover check-in on behalf of the shift holder.

    Args:
        session: Active SQLAlchemy async session.
        rotation_id: Owning rotation UUID.
        shift_id: Target shift UUID.
        user_id: Discord user ID of the player clicking `Confirm`.
        curr_time: Current UTC timestamp written to `updated_at`.

    Returns:
        A tuple of `(updated_shift, checkin_message_id)`.
    """
    norm_now = ensure_utc_datetime(curr_time)
    shift = await _load_pinged_shift_for_holder(
        session=session,
        rotation_id=rotation_id,
        shift_id=shift_id,
        user_id=user_id,
        norm_now=norm_now,
    )

    checkin_message_id = extract_checkin_message_id(shift=shift)
    shift.checkin_status = RotationCheckinStatus.CONFIRMED
    shift.updated_at = norm_now
    await session.flush()
    return shift, checkin_message_id


async def decline_shift_checkin(
    *,
    session: AsyncSession,
    rotation_id: UUID,
    shift_id: UUID,
    user_id: int,
    curr_time: datetime,
) -> DeclinedShiftCheckinData:
    """Declines a `pinged` check-in, deletes the contiguous chain, and records an opt-out.

    Args:
        session: Active SQLAlchemy async session.
        rotation_id: Owning rotation UUID.
        shift_id: Target shift UUID.
        user_id: Discord user ID of the player clicking `Can't Make It`.
        curr_time: Current UTC timestamp written to opt-out creation.

    Returns:
        A `DeclinedShiftCheckinData` summarizing the vacated chain and superseded card IDs.
    """
    norm_now = ensure_utc_datetime(curr_time)
    # Phase 1: Validate that the shift is still live, pinged, and held by the caller.
    shift = await _load_pinged_shift_for_holder(
        session=session,
        rotation_id=rotation_id,
        shift_id=shift_id,
        user_id=user_id,
        norm_now=norm_now,
    )

    # Phase 2: Load same-user shifts from the declined shift's start onward and walk the contiguous chain.
    slot_stmt = (
        select(RotationShift)
        .where(
            RotationShift.rotation_id == rotation_id,
            RotationShift.slot_id == shift.slot_id,
            RotationShift.user_id == user_id,
            RotationShift.start_utc >= shift.start_utc,
        )
        .order_by(RotationShift.start_utc.asc(), RotationShift.id.asc())
        .execution_options(populate_existing=True)
    )
    following_shifts = (await session.execute(slot_stmt)).scalars().all()
    chain, chain_end_utc = walk_contiguous_shifts_forward(
        anchor=shift,
        same_user_shifts=following_shifts,
    )
    chain_start_utc = ensure_utc_datetime(chain[0].start_utc)
    deleted_shift_ids = tuple(row.id for row in chain)
    checkin_message_id = extract_checkin_message_id(shift=shift)
    superseded_message_ids = tuple(
        dict.fromkeys(
            msg_id
            for row in chain[1:]
            if (msg_id := extract_checkin_message_id(shift=row)) is not None and msg_id != checkin_message_id
        )
    )

    # Phase 3: Cancel any active fill requests linked to the chain, delete the shifts, and insert opt-out.
    _, cancelled_fill_prompt_ids = await cancel_active_fill_requests(
        session=session,
        rotation_id=rotation_id,
        curr_time=norm_now,
        shift_ids=deleted_shift_ids,
    )
    await delete_shifts_by_ids(
        session=session,
        rotation_id=rotation_id,
        shift_ids=deleted_shift_ids,
    )
    await insert_rotation_opt_out(
        session=session,
        rotation_id=rotation_id,
        user_id=user_id,
        start_utc=chain_start_utc,
        end_utc=chain_end_utc,
        reason=RotationOptOutReason.CHECKIN_DECLINED,
        curr_time=norm_now,
    )
    await session.flush()
    return DeclinedShiftCheckinData(
        slot_id=shift.slot_id,
        chain_start_utc=chain_start_utc,
        chain_end_utc=chain_end_utc,
        deleted_shift_ids=deleted_shift_ids,
        checkin_message_id=checkin_message_id,
        superseded_checkin_message_ids=superseded_message_ids,
        cancelled_fill_prompt_message_ids=cancelled_fill_prompt_ids,
    )


async def auto_vacate_unconfirmed_noshow(
    *,
    session: AsyncSession,
    rotation_id: UUID,
    shift_id: UUID,
    curr_time: datetime,
) -> tuple[UUID, int, RotationFillRequest]:
    """Deletes an unconfirmed `seeking_fill` shift at T+15m and detaches its active fill request.

    Args:
        session: Active SQLAlchemy async session.
        rotation_id: Owning rotation UUID.
        shift_id: Target `seeking_fill` shift UUID.
        curr_time: Current UTC timestamp at or after `shift.start_utc + 15m`.

    Returns:
        A tuple of `(slot_id, user_id, updated_fill_request)`.
    """
    norm_now = ensure_utc_datetime(curr_time)
    # Phase 1: Verify the shift is seeking_fill and linked to an active checkin_unconfirmed fill request.
    shift = await _load_rotation_shift(session=session, rotation_id=rotation_id, shift_id=shift_id)
    if shift.checkin_status is not RotationCheckinStatus.SEEKING_FILL:
        raise RotationCheckinStateError(
            shift_id=shift_id,
            current_status=shift.checkin_status,
            expected_status=RotationCheckinStatus.SEEKING_FILL,
        )

    # Only shifts with an active checkin_unconfirmed fill request auto-vacate at T+15m.
    # Shifts escalated via /rotation cover (cover_requested) must never auto-vacate.
    fill_stmt = (
        select(RotationFillRequest)
        .where(
            RotationFillRequest.rotation_id == rotation_id,
            RotationFillRequest.shift_id == shift.id,
            RotationFillRequest.status == RotationFillStatus.ACTIVE,
        )
        .execution_options(populate_existing=True)
    )
    fill_request = (await session.execute(fill_stmt)).scalar_one_or_none()
    if fill_request is None or fill_request.reason is not RotationFillReason.CHECKIN_UNCONFIRMED:
        raise RotationCheckinStateError(
            shift_id=shift_id,
            current_status=shift.checkin_status,
            reason="shift is not linked to an active checkin_unconfirmed fill request",
        )

    shift_start = ensure_utc_datetime(shift.start_utc)
    shift_end = ensure_utc_datetime(shift.end_utc)
    if norm_now < shift_start + NOSHOW_AUTO_VACATE_DELAY or norm_now >= shift_end:
        raise RotationCheckinStateError(
            shift_id=shift_id,
            current_status=shift.checkin_status,
            reason="shift is outside the T+15m no-show window",
        )

    slot_id = shift.slot_id
    user_id = int(shift.user_id)

    # Phase 2: Detach the fill request before deleting the shift so FK/unique constraints hold.
    # If advancing gap_start_utc to curr_time closes the remaining window, mark the request expired
    # rather than violating ck_rotation_fill_requests_gap_end_after_start.
    new_gap_start = max(ensure_utc_datetime(fill_request.gap_start_utc), norm_now)
    gap_end = ensure_utc_datetime(fill_request.gap_end_utc)
    fill_request.shift_id = None
    fill_request.updated_at = norm_now
    if new_gap_start >= gap_end:
        fill_request.status = RotationFillStatus.EXPIRED
        fill_request.next_escalation_at = None
    else:
        fill_request.gap_start_utc = new_gap_start
    await session.flush()

    # Phase 3: Delete the unplayed shift so zero fairness hours are credited to the no-show player.
    await delete_shifts_by_ids(
        session=session,
        rotation_id=rotation_id,
        shift_ids=(shift.id,),
    )
    await session.flush()
    return slot_id, user_id, fill_request
