from collections.abc import Sequence
from datetime import datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from data.common.errors import RotationSlotAlreadyOpenError
from data.common.validators import ensure_utc_datetime
from data.rotation.constants import RotationOptOutReason
from data.rotation.executors.overrides._helpers import (
    apply_shift_updates,
    build_end_trim_update,
    cancel_active_fill_requests,
    delete_shifts_by_ids,
    record_deleted_shift,
    walk_contiguous_shifts_forward,
)
from data.rotation.executors.overrides.common import insert_rotation_opt_out
from data.rotation.grid import floor_30m, round_nearest_30m
from data.rotation.models import RotationShift
from data.rotation.types import VacateSlotChainResult


def _reconstruct_contiguous_chain(
    *,
    anchor: RotationShift,
    user_shifts: Sequence[RotationShift],
) -> tuple[list[RotationShift], datetime, datetime]:
    """Walks backward and forward from `anchor` across contiguous same-user rows."""
    by_end = {ensure_utc_datetime(row.end_utc): row for row in user_shifts}
    chain_start = ensure_utc_datetime(anchor.start_utc)
    seen_ids: set[UUID] = {anchor.id}

    prefix: list[RotationShift] = []
    while True:
        prev = by_end.get(chain_start)
        if prev is None or prev.id in seen_ids:
            break
        seen_ids.add(prev.id)
        prefix.append(prev)
        chain_start = ensure_utc_datetime(prev.start_utc)

    prefix.reverse()
    forward_rows, chain_end = walk_contiguous_shifts_forward(
        anchor=anchor,
        same_user_shifts=user_shifts,
    )
    return [*prefix, *forward_rows], chain_start, chain_end


async def vacate_contiguous_slot_chain(
    *,
    session: AsyncSession,
    rotation_id: UUID,
    slot_id: UUID,
    target_utc: datetime,
    is_now: bool,
    curr_time: datetime,
) -> VacateSlotChainResult:
    """Vacates the contiguous same-user shift chain covering `target_utc` and records a `slot_unassigned` opt-out.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        rotation_id: Normalized rotation UUID primary key.
        slot_id: Target slot UUID inside `rotation_id`.
        target_utc: Target UTC timestamp used when `is_now` is `False`.
        is_now: When `True`, vacates starting immediately at `curr_time`.
        curr_time: Current UTC timestamp.

    Returns:
        A `VacateSlotChainResult` summarizing the vacated span, opt-out ID, and cancelled fills.
    """
    norm_now = ensure_utc_datetime(curr_time)
    lookup_utc = norm_now if is_now else ensure_utc_datetime(target_utc)

    # Step 1: Locate the active or future shift covering lookup_utc on slot_id.
    anchor_stmt = (
        select(RotationShift)
        .where(
            RotationShift.rotation_id == rotation_id,
            RotationShift.slot_id == slot_id,
            RotationShift.start_utc <= lookup_utc,
            RotationShift.end_utc > lookup_utc,
        )
        .limit(1)
        .execution_options(populate_existing=True)
    )
    anchor = await session.scalar(anchor_stmt)
    if anchor is None:
        raise RotationSlotAlreadyOpenError(slot_id=slot_id, target_utc=lookup_utc)

    target_user_id = int(anchor.user_id)

    # Step 2: Load target_user_id's shifts on slot_id from chain_lower_bound onward so we avoid
    # scanning historical shifts that ended earlier and cannot affect vacate_start or chain_end.
    chain_lower_bound = min(norm_now, floor_30m(ts=lookup_utc))
    user_shifts_stmt = (
        select(RotationShift)
        .where(
            RotationShift.rotation_id == rotation_id,
            RotationShift.slot_id == slot_id,
            RotationShift.user_id == target_user_id,
            RotationShift.end_utc >= chain_lower_bound,
        )
        .order_by(RotationShift.start_utc.asc(), RotationShift.id.asc())
        .execution_options(populate_existing=True)
    )
    user_shifts = list((await session.scalars(user_shifts_stmt)).all())
    chain_rows, chain_start, chain_end = _reconstruct_contiguous_chain(
        anchor=anchor,
        user_shifts=user_shifts,
    )

    # Step 3: Compute vacate_start_utc inside [curr_time, chain_end), falling back to floor_30m on tail ties.
    if is_now:
        vacate_start = norm_now
    else:
        candidate = max(norm_now, chain_start, round_nearest_30m(ts=lookup_utc))
        # Fall back to floor_30m so round_nearest_30m never overshoots chain_end when targeting the final minutes.
        if candidate >= chain_end:
            candidate = max(norm_now, chain_start, floor_30m(ts=lookup_utc))
        vacate_start = candidate

    if vacate_start >= chain_end:
        raise RotationSlotAlreadyOpenError(slot_id=slot_id, target_utc=lookup_utc)

    to_truncate: list[RotationShift] = []
    to_delete: list[RotationShift] = []
    for row in chain_rows:
        r_start = ensure_utc_datetime(row.start_utc)
        r_end = ensure_utc_datetime(row.end_utc)
        if r_end <= vacate_start:
            continue
        if r_start < vacate_start:
            to_truncate.append(row)
        else:
            to_delete.append(row)

    affected_ids = [row.id for row in (*to_truncate, *to_delete)]

    # Step 4: Cancel shift-linked active fill requests before truncating/deleting the vacated shifts.
    cancelled_fill_ids, cancelled_prompt_ids = await cancel_active_fill_requests(
        session=session,
        rotation_id=rotation_id,
        curr_time=norm_now,
        shift_ids=affected_ids,
    )

    superseded_message_ids: list[int] = []
    truncate_updates = [
        build_end_trim_update(
            shift=row,
            new_end_utc=vacate_start,
            curr_time=norm_now,
            superseded_message_ids=superseded_message_ids,
        ).update
        for row in to_truncate
    ]
    await apply_shift_updates(
        session=session,
        rotation_id=rotation_id,
        updates=truncate_updates,
    )

    delete_ids: list[UUID] = []
    for row in to_delete:
        record_deleted_shift(
            shift=row,
            delete_ids=delete_ids,
            superseded_message_ids=superseded_message_ids,
        )
    await delete_shifts_by_ids(
        session=session,
        rotation_id=rotation_id,
        shift_ids=delete_ids,
    )

    # Step 5: Record slot_unassigned opt-out so unlocked auto-recompute does not immediately re-slot them.
    opt_out_id = await insert_rotation_opt_out(
        session=session,
        rotation_id=rotation_id,
        user_id=target_user_id,
        start_utc=vacate_start,
        end_utc=chain_end,
        reason=RotationOptOutReason.SLOT_UNASSIGNED,
        curr_time=norm_now,
    )
    await session.flush()

    return VacateSlotChainResult(
        removed_user_id=target_user_id,
        vacated_start_utc=vacate_start,
        vacated_end_utc=chain_end,
        opt_out_id=opt_out_id,
        cancelled_fill_request_ids=cancelled_fill_ids,
        cancelled_fill_prompt_message_ids=cancelled_prompt_ids,
        superseded_checkin_message_ids=tuple(dict.fromkeys(superseded_message_ids)),
    )
