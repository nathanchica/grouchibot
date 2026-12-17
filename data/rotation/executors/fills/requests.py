from collections.abc import Sequence
from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from data.common.errors import RotationFillRequestStateError
from data.common.validators import ensure_utc_datetime
from data.rotation.constants import (
    RotationCheckinStatus,
    RotationFillReason,
    RotationFillStatus,
    RotationOptOutReason,
)
from data.rotation.executors.fills._helpers import (
    extract_prompt_message_id,
    load_active_linked_fill_and_shift,
    load_fill_request,
)
from data.rotation.executors.overrides._helpers import (
    cancel_active_fill_requests,
    delete_shifts_by_ids,
)
from data.rotation.executors.overrides.common import insert_rotation_opt_out
from data.rotation.models import RotationFillRequest, RotationOptOut, RotationShift
from data.rotation.types import DroppedSeekingFillShiftData


async def create_open_slot_fill_request(
    *,
    session: AsyncSession,
    rotation_id: UUID,
    slot_id: UUID,
    gap_start_utc: datetime,
    gap_end_utc: datetime,
    reason: RotationFillReason,
    requested_by_user_id: int | None,
    curr_time: datetime,
) -> tuple[RotationFillRequest, bool, tuple[int, ...]]:
    """Creates or coalesces an active open-slot (`shift_id IS NULL`) `RotationFillRequest`.

    Args:
        session: Active SQLAlchemy async session.
        rotation_id: Target rotation UUID.
        slot_id: Target slot UUID.
        gap_start_utc: Inclusive start of the uncovered gap in UTC.
        gap_end_utc: Exclusive end of the uncovered gap in UTC.
        reason: Fill request reason (`slot_vacated` or `checkin_declined`).
        requested_by_user_id: Optional user ID that triggered the fill request.
        curr_time: Current UTC timestamp.

    Returns:
        A tuple of `(fill_request, coalesced, cancelled_fill_prompt_message_ids)` where `coalesced`
        is `True` if one or more existing active open-slot fill requests on `slot_id` were merged.
    """
    norm_start = ensure_utc_datetime(gap_start_utc)
    norm_end = ensure_utc_datetime(gap_end_utc)
    norm_now = ensure_utc_datetime(curr_time)
    if norm_end <= norm_start:
        raise ValueError("gap_end_utc must be after gap_start_utc")

    # Phase 1: Load all active open-slot fill requests on slot_id touching or overlapping [norm_start, norm_end).
    stmt = (
        select(RotationFillRequest)
        .where(
            RotationFillRequest.rotation_id == rotation_id,
            RotationFillRequest.slot_id == slot_id,
            RotationFillRequest.status == RotationFillStatus.ACTIVE,
            RotationFillRequest.shift_id.is_(None),
            RotationFillRequest.gap_end_utc >= norm_start,
            RotationFillRequest.gap_start_utc <= norm_end,
        )
        .order_by(RotationFillRequest.gap_start_utc.asc(), RotationFillRequest.id.asc())
        .execution_options(populate_existing=True)
    )
    matches = (await session.execute(stmt)).scalars().all()
    if matches:
        # Phase 2a: Expand the earliest matching request across all bridged requests and cancel extras.
        primary = matches[0]
        merged_start = min(norm_start, *(ensure_utc_datetime(req.gap_start_utc) for req in matches))
        merged_end = max(norm_end, *(ensure_utc_datetime(req.gap_end_utc) for req in matches))
        merged_pinged = list(dict.fromkeys(uid for req in matches for uid in (req.pinged_user_ids or ())))

        primary.gap_start_utc = merged_start
        primary.gap_end_utc = merged_end
        primary.pinged_user_ids = merged_pinged
        primary.updated_at = norm_now

        cancelled_prompt_ids: tuple[int, ...] = ()
        if len(matches) > 1:
            _, cancelled_prompt_ids = await cancel_active_fill_requests(
                session=session,
                rotation_id=rotation_id,
                curr_time=norm_now,
                fill_request_ids=[req.id for req in matches[1:]],
            )
        await session.flush()
        return primary, True, cancelled_prompt_ids

    # Phase 2b: Create a fresh open-slot fill request when no touching/overlapping request exists.
    created = RotationFillRequest(
        id=uuid4(),
        rotation_id=rotation_id,
        slot_id=slot_id,
        shift_id=None,
        requested_by_user_id=requested_by_user_id,
        reason=reason,
        gap_start_utc=norm_start,
        gap_end_utc=norm_end,
        status=RotationFillStatus.ACTIVE,
        pinged_user_ids=[],
        next_escalation_at=None,
        prompt_message_id=None,
        created_at=norm_now,
        updated_at=norm_now,
    )
    session.add(created)
    await session.flush()
    return created, False, ()


async def record_fill_escalation_batch(
    *,
    session: AsyncSession,
    rotation_id: UUID,
    fill_request_id: UUID,
    pinged_user_ids: Sequence[int],
    prompt_message_id: int | None,
    next_escalation_at: datetime | None,
    curr_time: datetime,
) -> tuple[RotationFillRequest, int | None]:
    """Appends newly pinged user IDs and updates prompt/escalation metadata on an active fill request.

    Args:
        session: Active SQLAlchemy async session.
        rotation_id: Target rotation UUID.
        fill_request_id: Target fill request UUID.
        pinged_user_ids: Newly pinged Discord user IDs in this batch.
        prompt_message_id: Discord message ID of the newly posted fill card, or `None` when no new
            card was posted (for example, when marking candidate exhaustion).
        next_escalation_at: Next 5-minute escalation timestamp in UTC, or `None` when exhausted.
        curr_time: Current UTC timestamp.

    Returns:
        A tuple of `(updated_fill_request, previous_prompt_message_id)`.
    """
    norm_now = ensure_utc_datetime(curr_time)
    norm_next = ensure_utc_datetime(next_escalation_at) if next_escalation_at is not None else None
    fill_request = await load_fill_request(
        session=session,
        rotation_id=rotation_id,
        fill_request_id=fill_request_id,
    )
    if fill_request.status is not RotationFillStatus.ACTIVE:
        raise RotationFillRequestStateError(
            fill_request_id=fill_request_id,
            current_status=fill_request.status,
        )

    previous_prompt_message_id: int | None = None
    if prompt_message_id is not None:
        existing_prompt = extract_prompt_message_id(fill_request=fill_request)
        if existing_prompt != prompt_message_id:
            previous_prompt_message_id = existing_prompt
        fill_request.prompt_message_id = prompt_message_id

    merged_pinged = list(dict.fromkeys([*(fill_request.pinged_user_ids or ()), *pinged_user_ids]))
    fill_request.pinged_user_ids = merged_pinged
    fill_request.next_escalation_at = norm_next
    fill_request.updated_at = norm_now
    await session.flush()
    return fill_request, previous_prompt_message_id


async def keep_seeking_fill_shift(
    *,
    session: AsyncSession,
    rotation_id: UUID,
    fill_request_id: UUID,
    user_id: int,
    curr_time: datetime,
) -> tuple[RotationShift, int | None, int]:
    """Confirms a `seeking_fill` shift (`Keep Shift`), cancels its fill request, and cleans opt-outs.

    Args:
        session: Active SQLAlchemy async session.
        rotation_id: Target rotation UUID.
        fill_request_id: Target active fill request UUID.
        user_id: Discord user ID of the shift holder clicking `Keep Shift`.
        curr_time: Current UTC timestamp.

    Returns:
        A tuple of `(confirmed_shift, prompt_message_id, cleared_opt_out_count)`.
    """
    norm_now = ensure_utc_datetime(curr_time)
    fill_request, shift = await load_active_linked_fill_and_shift(
        session=session,
        rotation_id=rotation_id,
        fill_request_id=fill_request_id,
        curr_time=norm_now,
        require_holder_user_id=user_id,
    )

    prompt_message_id = extract_prompt_message_id(fill_request=fill_request)
    fill_request.status = RotationFillStatus.CANCELLED
    fill_request.shift_id = None
    fill_request.next_escalation_at = None
    fill_request.updated_at = norm_now

    # Clean up cover_requested and checkin_unconfirmed opt-outs from shift.start_utc onward
    # so subsequent recomputes do not keep excluding the player who chose to keep their shift.
    shift_start = ensure_utc_datetime(shift.start_utc)
    opt_out_stmt = (
        select(RotationOptOut)
        .where(
            RotationOptOut.rotation_id == rotation_id,
            RotationOptOut.user_id == user_id,
            or_(
                RotationOptOut.reason == RotationOptOutReason.COVER_REQUESTED,
                RotationOptOut.reason == RotationOptOutReason.CHECKIN_UNCONFIRMED,
            ),
            RotationOptOut.end_utc > shift_start,
        )
        .execution_options(populate_existing=True)
    )
    opt_outs = (await session.execute(opt_out_stmt)).scalars().all()
    delete_opt_out_ids: list[UUID] = []
    cleared_count = 0
    for opt_out in opt_outs:
        cleared_count += 1
        if ensure_utc_datetime(opt_out.start_utc) >= shift_start:
            delete_opt_out_ids.append(opt_out.id)
        else:
            opt_out.end_utc = shift_start

    if delete_opt_out_ids:
        await session.execute(
            delete(RotationOptOut)
            .where(RotationOptOut.id.in_(delete_opt_out_ids))
            .execution_options(synchronize_session=False)
        )

    shift.checkin_status = RotationCheckinStatus.CONFIRMED
    shift.updated_at = norm_now
    await session.flush()
    return shift, prompt_message_id, cleared_count


async def drop_seeking_fill_shift(
    *,
    session: AsyncSession,
    rotation_id: UUID,
    fill_request_id: UUID,
    curr_time: datetime,
) -> DroppedSeekingFillShiftData:
    """Drops a `seeking_fill` shift (`Drop Shift`), records `shift_dropped`, and detaches its fill request.

    Args:
        session: Active SQLAlchemy async session.
        rotation_id: Target rotation UUID.
        fill_request_id: Target active fill request UUID.
        curr_time: Current UTC timestamp.

    Returns:
        A `DroppedSeekingFillShiftData` summarizing the dropped shift and updated fill request.
    """
    norm_now = ensure_utc_datetime(curr_time)
    # Phase 1: Load and validate the active fill request and live seeking_fill shift.
    fill_request, shift = await load_active_linked_fill_and_shift(
        session=session,
        rotation_id=rotation_id,
        fill_request_id=fill_request_id,
        curr_time=norm_now,
    )

    slot_id = shift.slot_id
    user_id = int(shift.user_id)
    shift_start = ensure_utc_datetime(shift.start_utc)
    shift_end = ensure_utc_datetime(shift.end_utc)
    prompt_message_id = extract_prompt_message_id(fill_request=fill_request)

    # Phase 2: Record shift_dropped opt-out and detach the fill request before trimming/deleting the shift.
    opt_out_start = max(norm_now, shift_start)
    await insert_rotation_opt_out(
        session=session,
        rotation_id=rotation_id,
        user_id=user_id,
        start_utc=opt_out_start,
        end_utc=shift_end,
        reason=RotationOptOutReason.SHIFT_DROPPED,
        curr_time=norm_now,
    )

    new_gap_start = max(ensure_utc_datetime(fill_request.gap_start_utc), norm_now)
    gap_end = ensure_utc_datetime(fill_request.gap_end_utc)
    fill_request.shift_id = None
    fill_request.updated_at = norm_now
    if new_gap_start >= gap_end:
        fill_request.status = RotationFillStatus.EXPIRED
        fill_request.next_escalation_at = None
        fill_request_closed = True
    else:
        fill_request.gap_start_utc = new_gap_start
        fill_request_closed = False

    await session.flush()

    # Phase 3: Trim active shifts to curr_time (clearing seeking_fill) or delete future shifts outright.
    if shift_start < norm_now:
        shift.end_utc = norm_now
        shift.checkin_status = RotationCheckinStatus.NOT_REQUIRED
        shift.checkin_pinged_at = None
        shift.checkin_message_id = None
        shift.updated_at = norm_now
    else:
        await delete_shifts_by_ids(session=session, rotation_id=rotation_id, shift_ids=(shift.id,))

    await session.flush()
    return DroppedSeekingFillShiftData(
        slot_id=slot_id,
        user_id=user_id,
        fill_request=fill_request,
        fill_request_closed=fill_request_closed,
        prompt_message_id=prompt_message_id,
    )
