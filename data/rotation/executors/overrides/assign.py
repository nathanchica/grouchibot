from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from data.common.validators import ensure_utc_datetime
from data.rotation.constants import (
    MAX_SHIFT_DURATION_HOURS,
    RotationCheckinStatus,
)
from data.rotation.executors.overrides._helpers import (
    CHECKIN_LEAD,
    MAX_SHIFT_DURATION,
    EffectiveShiftSpan,
    ShiftUpdate,
    apply_shift_updates,
    build_displaced_shift,
    build_end_trim_update,
    build_manual_shift_row,
    build_split_suffix_row,
    build_start_trim_update,
    delete_shifts_by_ids,
    reconcile_contiguous_following_checkin,
    record_deleted_shift,
    shift_to_effective_span,
    walk_prior_chain_start,
)
from data.rotation.executors.overrides.common import cancel_or_trim_overlapped_fill_requests
from data.rotation.models import RotationShift
from data.rotation.types import DisplacedRotationShift, SlotIntervalOverrideResult


@dataclass(frozen=True, slots=True)
class _IntervalOverlapPlan:
    """Partitioned delete, shrink, and split-suffix work for a slot interval override."""

    delete_ids: list[UUID]
    shrink_updates: list[ShiftUpdate]
    split_suffix_specs: list[tuple[RotationShift, datetime, datetime]]
    displaced_shifts: list[DisplacedRotationShift]
    superseded_message_ids: list[int]
    effective_prior_rows: list[EffectiveShiftSpan]
    effective_following_rows: list[EffectiveShiftSpan]


def _partition_interval_overlaps(
    *,
    context_shifts: Sequence[RotationShift],
    overlapped: Sequence[RotationShift],
    user_id: int,
    norm_start: datetime,
    norm_end: datetime,
    norm_now: datetime,
    team_id: UUID,
    team_name: str,
    slot_name: str,
) -> _IntervalOverlapPlan:
    """Classifies overlapped and adjacent context shifts into GiST-safe deletes, trims, and splits."""
    delete_ids: list[UUID] = []
    shrink_updates: list[ShiftUpdate] = []
    split_suffix_specs: list[tuple[RotationShift, datetime, datetime]] = []
    displaced_shifts: list[DisplacedRotationShift] = []
    superseded_message_ids: list[int] = []
    effective_prior_rows: list[EffectiveShiftSpan] = []
    effective_following_rows: list[EffectiveShiftSpan] = []

    overlapped_id_set = {shift.id for shift in overlapped}
    for shift in context_shifts:
        if shift.id in overlapped_id_set:
            continue
        span = shift_to_effective_span(shift=shift)
        if span.end_utc <= norm_start:
            effective_prior_rows.append(span)
        elif span.start_utc >= norm_end:
            effective_following_rows.append(span)

    for shift in overlapped:
        s_start = ensure_utc_datetime(shift.start_utc)
        s_end = ensure_utc_datetime(shift.end_utc)

        if int(shift.user_id) != user_id:
            displaced_shifts.append(
                build_displaced_shift(
                    shift=shift,
                    team_id=team_id,
                    team_name=team_name,
                    slot_name=slot_name,
                    window_start_utc=norm_start,
                    window_end_utc=norm_end,
                )
            )

        if norm_start <= s_start and s_end <= norm_end:
            # Case 1: Fully covered by the new manual interval.
            record_deleted_shift(
                shift=shift,
                delete_ids=delete_ids,
                superseded_message_ids=superseded_message_ids,
            )
        elif s_start < norm_start:
            # Cases 2 & 4: Overlaps the start (or strictly encloses) -> trim prefix to norm_start.
            trim = build_end_trim_update(
                shift=shift,
                new_end_utc=norm_start,
                curr_time=norm_now,
                superseded_message_ids=superseded_message_ids,
            )
            shrink_updates.append(trim.update)
            effective_prior_rows.append(trim.effective_span)
            # Case 4: Also preserve the right-hand suffix [norm_end, s_end) for post-flush insertion.
            if norm_end < s_end:
                split_suffix_specs.append((shift, norm_end, s_end))
        else:
            # Case 3: Overlaps the end of the override -> trim start_utc forward to norm_end.
            trim = build_start_trim_update(
                shift=shift,
                new_start_utc=norm_end,
                curr_time=norm_now,
                superseded_message_ids=superseded_message_ids,
            )
            shrink_updates.append(trim.update)
            effective_following_rows.append(trim.effective_span)

    return _IntervalOverlapPlan(
        delete_ids=delete_ids,
        shrink_updates=shrink_updates,
        split_suffix_specs=split_suffix_specs,
        displaced_shifts=displaced_shifts,
        superseded_message_ids=superseded_message_ids,
        effective_prior_rows=effective_prior_rows,
        effective_following_rows=effective_following_rows,
    )


def _compute_split_suffix_checkin_status(
    *,
    orig_shift: RotationShift,
    suffix_start: datetime,
    suffix_end: datetime,
    assigned_user_id: int,
    chain_origin_utc: datetime,
    curr_time: datetime,
) -> RotationCheckinStatus:
    """Determines the check-in status for the right-hand suffix created by a Case 4 split."""
    if orig_shift.checkin_status is RotationCheckinStatus.CONFIRMED:
        return RotationCheckinStatus.CONFIRMED
    if suffix_start <= curr_time + CHECKIN_LEAD or (
        int(orig_shift.user_id) == assigned_user_id and (suffix_end - chain_origin_utc) <= MAX_SHIFT_DURATION
    ):
        return RotationCheckinStatus.NOT_REQUIRED
    return RotationCheckinStatus.PENDING


async def apply_slot_interval_override(
    *,
    session: AsyncSession,
    rotation_id: UUID,
    server_id: int,
    slot_id: UUID,
    user_id: int,
    start_utc: datetime,
    end_utc: datetime,
    curr_time: datetime,
    team_id: UUID,
    team_name: str,
    slot_name: str,
) -> SlotIntervalOverrideResult:
    """Applies a manual shift over `[start_utc, end_utc)` on `slot_id` in GiST-safe transaction order.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        rotation_id: Normalized rotation UUID primary key.
        server_id: Normalized Discord server snowflake ID owning the rotation.
        slot_id: Target slot UUID inside `rotation_id`.
        user_id: Assigned player Discord snowflake ID.
        start_utc: Inclusive start of the manual shift in UTC.
        end_utc: Exclusive end of the manual shift in UTC.
        curr_time: Current UTC timestamp for check-in thresholds and audit columns.
        team_id: Owning team UUID for displaced shift summaries.
        team_name: Owning team display name for displaced shift summaries.
        slot_name: Slot display name for displaced shift summaries.

    Returns:
        A `SlotIntervalOverrideResult` describing the inserted shift, displaced shifts,
        cancelled fill requests, and superseded check-in prompt message IDs.
    """
    norm_start = ensure_utc_datetime(start_utc)
    norm_end = ensure_utc_datetime(end_utc)
    norm_now = ensure_utc_datetime(curr_time)
    if norm_end <= norm_start:
        raise ValueError("end_utc must be after start_utc")
    if norm_end - norm_start > MAX_SHIFT_DURATION:
        raise ValueError(f"Shift duration cannot exceed {MAX_SHIFT_DURATION_HOURS} hours")

    # Step 1: Load overlapped shifts plus adjacent boundary shifts within 18h on both sides.
    context_stmt = (
        select(RotationShift)
        .where(
            RotationShift.rotation_id == rotation_id,
            RotationShift.slot_id == slot_id,
            RotationShift.end_utc >= norm_start - MAX_SHIFT_DURATION,
            RotationShift.start_utc <= norm_end,
        )
        .order_by(RotationShift.start_utc.asc(), RotationShift.id.asc())
        .execution_options(populate_existing=True)
    )
    context_shifts = list((await session.scalars(context_stmt)).all())

    overlapped = [
        shift
        for shift in context_shifts
        if ensure_utc_datetime(shift.end_utc) > norm_start and ensure_utc_datetime(shift.start_utc) < norm_end
    ]
    overlapped_ids = [shift.id for shift in overlapped]

    # Step 2: Cancel or trim overlapped active fill requests before modifying/deleting linked shifts.
    cancelled_fill_ids, cancelled_prompt_ids = await cancel_or_trim_overlapped_fill_requests(
        session=session,
        rotation_id=rotation_id,
        slot_id=slot_id,
        start_utc=norm_start,
        end_utc=norm_end,
        overlapped_shift_ids=overlapped_ids,
        curr_time=norm_now,
        cancel_all_overlapped=False,
    )

    # Step 3: Partition overlapped shifts into delete, left-trim, right-trim, and split-in-place.
    plan = _partition_interval_overlaps(
        context_shifts=context_shifts,
        overlapped=overlapped,
        user_id=user_id,
        norm_start=norm_start,
        norm_end=norm_end,
        norm_now=norm_now,
        team_id=team_id,
        team_name=team_name,
        slot_name=slot_name,
    )

    # Step 4: Execute deletions and interval shrinks, then flush so immediate GiST checks pass on insert.
    await delete_shifts_by_ids(
        session=session,
        rotation_id=rotation_id,
        shift_ids=plan.delete_ids,
    )
    await apply_shift_updates(
        session=session,
        rotation_id=rotation_id,
        updates=plan.shrink_updates,
    )
    if plan.delete_ids or plan.shrink_updates:
        await session.flush()

    # Step 5: Determine check-in state using the contiguous prior same-user chain, then insert new rows.
    prior_chain_start = walk_prior_chain_start(
        prior_rows=plan.effective_prior_rows,
        user_id=user_id,
        target_start_utc=norm_start,
    )
    within_prior_18h = prior_chain_start is not None and (norm_end - prior_chain_start) <= MAX_SHIFT_DURATION
    chain_origin_utc = prior_chain_start if within_prior_18h and prior_chain_start is not None else norm_start

    new_checkin_status = (
        RotationCheckinStatus.NOT_REQUIRED
        if norm_start <= norm_now + CHECKIN_LEAD or within_prior_18h
        else RotationCheckinStatus.PENDING
    )

    manual_row, inserted_shift = build_manual_shift_row(
        rotation_id=rotation_id,
        slot_id=slot_id,
        server_id=server_id,
        user_id=user_id,
        start_utc=norm_start,
        end_utc=norm_end,
        checkin_status=new_checkin_status,
        curr_time=norm_now,
    )
    insert_rows: list[dict[str, Any]] = [manual_row]

    for orig_shift, suffix_start, suffix_end in plan.split_suffix_specs:
        suffix_status = _compute_split_suffix_checkin_status(
            orig_shift=orig_shift,
            suffix_start=suffix_start,
            suffix_end=suffix_end,
            assigned_user_id=user_id,
            chain_origin_utc=chain_origin_utc,
            curr_time=norm_now,
        )
        insert_rows.append(
            build_split_suffix_row(
                orig_shift=orig_shift,
                rotation_id=rotation_id,
                server_id=server_id,
                suffix_start_utc=suffix_start,
                suffix_end_utc=suffix_end,
                checkin_status=suffix_status,
                curr_time=norm_now,
            )
        )

    await session.execute(insert(RotationShift).values(insert_rows))

    # Step 6: Reconcile check-in state on any contiguous following shift (suppress <=18h or restore PENDING).
    await reconcile_contiguous_following_checkin(
        session=session,
        rotation_id=rotation_id,
        following_candidates=plan.effective_following_rows,
        user_id=user_id,
        new_end_utc=norm_end,
        chain_origin_utc=chain_origin_utc,
        curr_time=norm_now,
        superseded_message_ids=plan.superseded_message_ids,
    )
    await session.flush()

    return SlotIntervalOverrideResult(
        inserted_shift=inserted_shift,
        displaced_shifts=tuple(plan.displaced_shifts),
        cancelled_fill_request_ids=cancelled_fill_ids,
        cancelled_fill_prompt_message_ids=cancelled_prompt_ids,
        superseded_checkin_message_ids=tuple(dict.fromkeys(plan.superseded_message_ids)),
    )
