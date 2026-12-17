from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from data.common.errors import (
    RotationCheckinStateError,
    RotationFillRequestNotFoundError,
    RotationFillRequestStateError,
)
from data.common.validators import ensure_utc_datetime
from data.rotation.constants import (
    RotationCheckinStatus,
    RotationFillStatus,
    RotationShiftSource,
)
from data.rotation.executors.overrides._helpers import (
    CHECKIN_LEAD,
    ShiftUpdate,
    apply_shift_updates,
    build_end_trim_update,
    build_split_suffix_row,
    build_start_trim_update,
    cancel_active_fill_requests,
    delete_shifts_by_ids,
    record_deleted_shift,
)
from data.rotation.models import RotationFillRequest, RotationShift


@dataclass(frozen=True, slots=True)
class TrimmedUserSlotShifts:
    """Result of trimming/deleting a player's overlapping shifts on a slot."""

    deleted_shift_ids: tuple[UUID, ...] = ()
    trimmed_shift_id: UUID | None = None
    superseded_checkin_message_ids: tuple[int, ...] = ()
    cancelled_fill_prompt_message_ids: tuple[int, ...] = ()
    original_source: RotationShiftSource | None = None


def extract_prompt_message_id(*, fill_request: RotationFillRequest | None) -> int | None:
    """Returns the Discord prompt message ID for a fill request, or `None` if unset."""
    if fill_request is None or fill_request.prompt_message_id is None:
        return None
    return int(fill_request.prompt_message_id)


async def load_fill_request(
    *,
    session: AsyncSession,
    rotation_id: UUID,
    fill_request_id: UUID,
) -> RotationFillRequest:
    """Loads a `RotationFillRequest` or raises `RotationFillRequestNotFoundError`."""
    stmt = (
        select(RotationFillRequest)
        .where(
            RotationFillRequest.rotation_id == rotation_id,
            RotationFillRequest.id == fill_request_id,
        )
        .execution_options(populate_existing=True)
    )
    fill_request = (await session.execute(stmt)).scalar_one_or_none()
    if fill_request is None:
        raise RotationFillRequestNotFoundError(fill_request_id=fill_request_id)
    return fill_request


async def load_shift_optional(
    *,
    session: AsyncSession,
    rotation_id: UUID,
    shift_id: UUID,
) -> RotationShift | None:
    """Loads a `RotationShift` by `(rotation_id, shift_id)` or returns `None`."""
    stmt = (
        select(RotationShift)
        .where(
            RotationShift.rotation_id == rotation_id,
            RotationShift.id == shift_id,
        )
        .execution_options(populate_existing=True)
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def load_active_linked_fill_and_shift(
    *,
    session: AsyncSession,
    rotation_id: UUID,
    fill_request_id: UUID,
    curr_time: datetime,
    require_holder_user_id: int | None = None,
) -> tuple[RotationFillRequest, RotationShift]:
    """Loads an active fill request and validates its linked live `seeking_fill` shift."""
    norm_now = ensure_utc_datetime(curr_time)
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
    if fill_request.shift_id is None:
        raise RotationFillRequestStateError(
            fill_request_id=fill_request_id,
            reason="fill request has no linked seeking_fill shift",
        )

    shift = await load_shift_optional(
        session=session,
        rotation_id=rotation_id,
        shift_id=fill_request.shift_id,
    )
    if shift is None or shift.checkin_status is not RotationCheckinStatus.SEEKING_FILL:
        raise RotationFillRequestStateError(
            fill_request_id=fill_request_id,
            reason="linked shift is no longer in seeking_fill status",
        )
    # Check shift end before holder check so expired fill cards consistently report closed state.
    if norm_now >= ensure_utc_datetime(shift.end_utc):
        raise RotationFillRequestStateError(
            fill_request_id=fill_request_id,
            reason="linked shift has already ended",
        )
    if require_holder_user_id is not None and int(shift.user_id) != require_holder_user_id:
        raise RotationCheckinStateError(
            shift_id=shift.id,
            current_status=shift.checkin_status,
            reason="caller is not the shift holder",
            is_wrong_holder=True,
        )
    return fill_request, shift


async def trim_and_delete_user_slot_shifts(
    *,
    session: AsyncSession,
    rotation_id: UUID,
    slot_id: UUID,
    user_id: int,
    cutoff_utc: datetime,
    window_end_utc: datetime,
    curr_time: datetime,
    cancel_fills_for_trimmed: bool = False,
) -> TrimmedUserSlotShifts:
    """Clears `[cutoff_utc, window_end_utc)` for `user_id` on `slot_id` in GiST-safe order."""
    norm_cutoff = ensure_utc_datetime(cutoff_utc)
    norm_end = ensure_utc_datetime(window_end_utc)
    norm_now = ensure_utc_datetime(curr_time)
    if norm_end <= norm_cutoff:
        return TrimmedUserSlotShifts()

    # Phase 1: Load all shifts for user_id on slot_id intersecting [norm_cutoff, norm_end).
    stmt = (
        select(RotationShift)
        .where(
            RotationShift.rotation_id == rotation_id,
            RotationShift.slot_id == slot_id,
            RotationShift.user_id == user_id,
            RotationShift.end_utc > norm_cutoff,
            RotationShift.start_utc < norm_end,
        )
        .order_by(RotationShift.start_utc.asc(), RotationShift.id.asc())
        .execution_options(populate_existing=True)
    )
    shifts = (await session.execute(stmt)).scalars().all()
    if not shifts:
        return TrimmedUserSlotShifts()

    original_source = shifts[0].source

    # Phase 2: Partition overlapping shifts into delete, end-trim, start-trim, and split-suffix.
    delete_ids: list[UUID] = []
    trim_ids: list[UUID] = []
    trim_updates: list[ShiftUpdate] = []
    split_suffix_rows: list[dict[str, Any]] = []
    superseded_checkin_ids: list[int] = []

    for row in shifts:
        row_start = ensure_utc_datetime(row.start_utc)
        row_end = ensure_utc_datetime(row.end_utc)

        if row_start >= norm_cutoff and row_end <= norm_end:
            record_deleted_shift(
                shift=row,
                delete_ids=delete_ids,
                superseded_message_ids=superseded_checkin_ids,
            )
        elif row_start < norm_cutoff:
            trim_ids.append(row.id)
            trim_plan = build_end_trim_update(
                shift=row,
                new_end_utc=norm_cutoff,
                curr_time=norm_now,
                superseded_message_ids=superseded_checkin_ids,
            )
            trim_updates.append(trim_plan.update)
            # If the shift extends past window_end_utc, preserve the untouched suffix after flushing.
            if row_end > norm_end:
                suffix_status = (
                    RotationCheckinStatus.NOT_REQUIRED
                    if norm_end <= norm_now + CHECKIN_LEAD
                    else RotationCheckinStatus.PENDING
                )
                split_suffix_rows.append(
                    build_split_suffix_row(
                        orig_shift=row,
                        rotation_id=rotation_id,
                        server_id=int(row.server_id),
                        suffix_start_utc=norm_end,
                        suffix_end_utc=row_end,
                        checkin_status=suffix_status,
                        curr_time=norm_now,
                    )
                )
        else:
            trim_ids.append(row.id)
            trim_plan = build_start_trim_update(
                shift=row,
                new_start_utc=norm_end,
                curr_time=norm_now,
                superseded_message_ids=superseded_checkin_ids,
            )
            trim_updates.append(trim_plan.update)

    # Phase 3: Cancel linked active fill requests before deleting or modifying shifts.
    fill_target_ids = tuple(delete_ids) + (tuple(trim_ids) if cancel_fills_for_trimmed else ())
    cancelled_prompt_ids: tuple[int, ...] = ()
    if fill_target_ids:
        _, cancelled_prompt_ids = await cancel_active_fill_requests(
            session=session,
            rotation_id=rotation_id,
            curr_time=norm_now,
            shift_ids=fill_target_ids,
        )

    # Phase 4: Apply trims and deletes, flushing before inserting any split-suffix rows for GiST safety.
    await apply_shift_updates(session=session, rotation_id=rotation_id, updates=trim_updates)
    await delete_shifts_by_ids(session=session, rotation_id=rotation_id, shift_ids=delete_ids)
    if split_suffix_rows:
        await session.flush()
        await session.execute(insert(RotationShift).values(split_suffix_rows))

    return TrimmedUserSlotShifts(
        deleted_shift_ids=tuple(delete_ids),
        trimmed_shift_id=trim_ids[0] if trim_ids else None,
        superseded_checkin_message_ids=tuple(dict.fromkeys(superseded_checkin_ids)),
        cancelled_fill_prompt_message_ids=cancelled_prompt_ids,
        original_source=original_source,
    )
