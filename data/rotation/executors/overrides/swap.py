from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from data.common.errors import RotationSwapNoActiveHolderError
from data.common.validators import ensure_utc_datetime
from data.rotation.constants import RotationCheckinStatus
from data.rotation.executors.overrides._helpers import (
    CHECKIN_LEAD,
    MAX_SHIFT_DURATION,
    EffectiveShiftSpan,
    ShiftUpdate,
    apply_shift_updates,
    build_checkin_reset_values,
    build_displaced_shift,
    build_end_trim_update,
    build_manual_shift_row,
    build_split_suffix_row,
    build_start_trim_update,
    delete_shifts_by_ids,
    reconcile_contiguous_following_checkin,
    record_deleted_shift,
    shift_to_effective_span,
    walk_contiguous_shifts_forward,
)
from data.rotation.executors.overrides.common import cancel_or_trim_overlapped_fill_requests
from data.rotation.grid import floor_30m
from data.rotation.models import RotationShift
from data.rotation.types import DisplacedRotationShift, TwoSlotSwapResult

TeamSlotMetadata = tuple[UUID, str, str]


def _resolve_active_chain_forward(
    *,
    slot_shifts: Sequence[RotationShift],
    curr_time: datetime,
) -> tuple[int | None, list[RotationShift], datetime | None]:
    """Finds the active shift at `curr_time` and walks forward across contiguous same-user rows."""
    anchor = next(
        (
            shift
            for shift in slot_shifts
            if ensure_utc_datetime(shift.start_utc) <= curr_time < ensure_utc_datetime(shift.end_utc)
        ),
        None,
    )
    if anchor is None:
        return None, [], None

    chain_rows, chain_end = walk_contiguous_shifts_forward(
        anchor=anchor,
        same_user_shifts=slot_shifts,
    )
    return int(anchor.user_id), chain_rows, chain_end


def _partition_destination_shifts(
    *,
    slot_shifts: Sequence[RotationShift],
    chain_ids: set[UUID],
    incoming_end_utc: datetime | None,
    curr_time: datetime,
) -> tuple[list[RotationShift], list[EffectiveShiftSpan]]:
    """Splits non-swapped shifts on a destination slot into overlapped vs. untouched spans."""
    overlapped: list[RotationShift] = []
    untouched: list[EffectiveShiftSpan] = []
    for shift in slot_shifts:
        if shift.id in chain_ids:
            continue
        span = shift_to_effective_span(shift=shift)
        if incoming_end_utc is not None and span.end_utc > curr_time and span.start_utc < incoming_end_utc:
            overlapped.append(shift)
        elif incoming_end_utc is None or span.start_utc >= incoming_end_utc:
            untouched.append(span)
    return overlapped, untouched


def _plan_source_chain_mutations(
    *,
    chain_rows: Sequence[RotationShift],
    end_cap: datetime | None,
    norm_now: datetime,
    rotation_id: UUID,
    server_id: int,
    untouched_list: list[EffectiveShiftSpan],
    delete_ids: list[UUID],
    shrink_updates: list[ShiftUpdate],
    split_suffix_rows: list[dict[str, Any]],
    superseded_message_ids: list[int],
) -> None:
    """Plans GiST-safe deletes, trims, and post-cap suffix preservation for one swapped source chain."""
    if end_cap is None or not chain_rows:
        return

    for row in chain_rows:
        r_start = ensure_utc_datetime(row.start_utc)
        r_end = ensure_utc_datetime(row.end_utc)

        if r_start >= end_cap:
            # Post-cap rows stay untouched on the source slot; restore PENDING if check-in was previously
            # suppressed only because the same player held the preceding swapped-away segment.
            if (
                r_start == end_cap
                and row.checkin_status is RotationCheckinStatus.NOT_REQUIRED
                and end_cap > norm_now + CHECKIN_LEAD
            ):
                shrink_updates.append(
                    (
                        row.id,
                        build_checkin_reset_values(
                            checkin_status=RotationCheckinStatus.PENDING,
                            updated_at=norm_now,
                        ),
                    )
                )
                for idx, span in enumerate(untouched_list):
                    if span.shift_id == row.id:
                        untouched_list[idx] = replace(
                            span,
                            checkin_status=RotationCheckinStatus.PENDING,
                            checkin_message_id=None,
                        )
                        break
            continue

        if r_start < norm_now:
            # Active anchor row: trim its end back to norm_now on the source slot.
            shrink_updates.append(
                build_end_trim_update(
                    shift=row,
                    new_end_utc=norm_now,
                    curr_time=norm_now,
                    superseded_message_ids=superseded_message_ids,
                ).update
            )
            # If it also extends past the 18h swap cap, preserve [end_cap, r_end) as a fresh post-cap suffix.
            if r_end > end_cap:
                suffix_status = (
                    RotationCheckinStatus.CONFIRMED
                    if row.checkin_status is RotationCheckinStatus.CONFIRMED
                    else RotationCheckinStatus.PENDING
                )
                split_suffix_rows.append(
                    build_split_suffix_row(
                        orig_shift=row,
                        rotation_id=rotation_id,
                        server_id=server_id,
                        suffix_start_utc=end_cap,
                        suffix_end_utc=r_end,
                        checkin_status=suffix_status,
                        curr_time=norm_now,
                    )
                )
        elif r_end > end_cap:
            # Later chain row crosses end_cap: trim start forward to end_cap and keep it on the source slot.
            trim = build_start_trim_update(
                shift=row,
                new_start_utc=end_cap,
                curr_time=norm_now,
                superseded_message_ids=superseded_message_ids,
            )
            shrink_updates.append(trim.update)
            untouched_list.append(trim.effective_span)
        else:
            # Chain row falls completely inside [norm_now, end_cap): delete it from the source slot.
            record_deleted_shift(
                shift=row,
                delete_ids=delete_ids,
                superseded_message_ids=superseded_message_ids,
            )


def _plan_destination_overlap_mutations(
    *,
    slot_id: UUID,
    incoming_user_id: int | None,
    dest_end: datetime | None,
    overlapped_list: Sequence[RotationShift],
    untouched_list: list[EffectiveShiftSpan],
    team_slot_names: Mapping[UUID, TeamSlotMetadata],
    norm_now: datetime,
    delete_ids: list[UUID],
    shrink_updates: list[ShiftUpdate],
    displaced_shifts: list[DisplacedRotationShift],
    superseded_message_ids: list[int],
) -> None:
    """Collects displaced shifts and plans deletes or start-trims for one destination slot."""
    if incoming_user_id is None or dest_end is None:
        return
    disp_team_id, disp_team_name, disp_slot_name = team_slot_names[slot_id]
    for shift in overlapped_list:
        s_end = ensure_utc_datetime(shift.end_utc)
        if int(shift.user_id) != incoming_user_id:
            displaced_shifts.append(
                build_displaced_shift(
                    shift=shift,
                    team_id=disp_team_id,
                    team_name=disp_team_name,
                    slot_name=disp_slot_name,
                    window_start_utc=norm_now,
                    window_end_utc=dest_end,
                )
            )

        if s_end <= dest_end:
            record_deleted_shift(
                shift=shift,
                delete_ids=delete_ids,
                superseded_message_ids=superseded_message_ids,
            )
        else:
            trim = build_start_trim_update(
                shift=shift,
                new_start_utc=dest_end,
                curr_time=norm_now,
                superseded_message_ids=superseded_message_ids,
            )
            shrink_updates.append(trim.update)
            untouched_list.append(trim.effective_span)


async def apply_two_slot_immediate_swap(
    *,
    session: AsyncSession,
    rotation_id: UUID,
    server_id: int,
    slot_a_id: UUID,
    slot_b_id: UUID,
    team_slot_names: Mapping[UUID, TeamSlotMetadata],
    curr_time: datetime,
) -> TwoSlotSwapResult:
    """Immediately swaps active contiguous chains between `slot_a_id` and `slot_b_id` in GiST-safe order.

    Supports swapping two active holders or moving one active holder into an `OPEN` slot while
    capping carried end-times at `floor_30m(curr_time + 18h)`, cancelling overlapped active fill
    requests on both slots, and reporting every displaced upcoming shift.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        rotation_id: Normalized rotation UUID primary key.
        server_id: Normalized Discord server snowflake ID owning the rotation.
        slot_a_id: First slot UUID inside `rotation_id`.
        slot_b_id: Second distinct slot UUID inside `rotation_id`.
        team_slot_names: Mapping from `slot_id` to `(team_id, team_name, slot_name)` metadata.
        curr_time: Current UTC swap timestamp.

    Returns:
        A `TwoSlotSwapResult` describing moved holders, inserted shifts, displaced shifts,
        cancelled fill requests, and superseded check-in prompt message IDs.
    """
    if slot_a_id == slot_b_id:
        raise ValueError("slot_a_id and slot_b_id must be distinct")
    if slot_a_id not in team_slot_names or slot_b_id not in team_slot_names:
        raise ValueError("team_slot_names must include both slot_a_id and slot_b_id")

    norm_now = ensure_utc_datetime(curr_time)
    max_swap_end = floor_30m(ts=norm_now + MAX_SHIFT_DURATION)

    # Step 1: Load all active and upcoming shifts across both slots in one query.
    shifts_stmt = (
        select(RotationShift)
        .where(
            RotationShift.rotation_id == rotation_id,
            RotationShift.slot_id.in_((slot_a_id, slot_b_id)),
            RotationShift.end_utc > norm_now,
        )
        .order_by(RotationShift.slot_id.asc(), RotationShift.start_utc.asc(), RotationShift.id.asc())
        .execution_options(populate_existing=True)
    )
    all_shifts = list((await session.scalars(shifts_stmt)).all())
    shifts_a = [shift for shift in all_shifts if shift.slot_id == slot_a_id]
    shifts_b = [shift for shift in all_shifts if shift.slot_id == slot_b_id]

    user_a, chain_a_rows, chain_end_a = _resolve_active_chain_forward(slot_shifts=shifts_a, curr_time=norm_now)
    user_b, chain_b_rows, chain_end_b = _resolve_active_chain_forward(slot_shifts=shifts_b, curr_time=norm_now)

    if user_a is None and user_b is None:
        raise RotationSwapNoActiveHolderError(slot_a_id=slot_a_id, slot_b_id=slot_b_id)

    end_a = min(chain_end_a, max_swap_end) if chain_end_a is not None else None
    end_b = min(chain_end_b, max_swap_end) if chain_end_b is not None else None

    # Step 2: Partition non-swapped shifts on each destination slot into overlapped vs. untouched.
    # Only chain rows starting before end_a/end_b are swapped away; post-cap rows stay in untouched_on_a/b.
    swapped_chain_a_rows = (
        [row for row in chain_a_rows if ensure_utc_datetime(row.start_utc) < end_a] if end_a is not None else []
    )
    swapped_chain_b_rows = (
        [row for row in chain_b_rows if ensure_utc_datetime(row.start_utc) < end_b] if end_b is not None else []
    )
    overlapped_on_b, untouched_on_b = _partition_destination_shifts(
        slot_shifts=shifts_b,
        chain_ids={row.id for row in swapped_chain_b_rows},
        incoming_end_utc=end_a,
        curr_time=norm_now,
    )
    overlapped_on_a, untouched_on_a = _partition_destination_shifts(
        slot_shifts=shifts_a,
        chain_ids={row.id for row in swapped_chain_a_rows},
        incoming_end_utc=end_b,
        curr_time=norm_now,
    )

    # Step 3: Cancel all overlapped active fill requests on both slots before altering or deleting shifts.
    # Both slots' outgoing and incoming windows fall inside [norm_now, max(end_a, end_b)), leaving
    # fill requests beyond max_swap_end intact.
    cancelled_fill_ids: list[UUID] = []
    cancelled_prompt_ids: list[int] = []
    swap_window_end: datetime = end_a if end_b is None else (end_b if end_a is None else max(end_a, end_b))

    for slot_id, swapped_rows, overlapped_rows in (
        (
            slot_a_id,
            swapped_chain_a_rows,
            overlapped_on_a,
        ),
        (
            slot_b_id,
            swapped_chain_b_rows,
            overlapped_on_b,
        ),
    ):
        c_ids, p_ids = await cancel_or_trim_overlapped_fill_requests(
            session=session,
            rotation_id=rotation_id,
            slot_id=slot_id,
            start_utc=norm_now,
            end_utc=swap_window_end,
            overlapped_shift_ids=[*(row.id for row in swapped_rows), *(row.id for row in overlapped_rows)],
            curr_time=norm_now,
            cancel_all_overlapped=True,
        )
        cancelled_fill_ids.extend(c_ids)
        cancelled_prompt_ids.extend(p_ids)

    # Step 4: Collect displaced upcoming shifts and prepare delete/shrink/split mutations for both slots.
    delete_ids: list[UUID] = []
    shrink_updates: list[ShiftUpdate] = []
    split_suffix_rows: list[dict[str, Any]] = []
    displaced_shifts: list[DisplacedRotationShift] = []
    superseded_message_ids: list[int] = []

    for chain_rows, end_cap, untouched_list in (
        (chain_a_rows, end_a, untouched_on_a),
        (chain_b_rows, end_b, untouched_on_b),
    ):
        _plan_source_chain_mutations(
            chain_rows=chain_rows,
            end_cap=end_cap,
            norm_now=norm_now,
            rotation_id=rotation_id,
            server_id=server_id,
            untouched_list=untouched_list,
            delete_ids=delete_ids,
            shrink_updates=shrink_updates,
            split_suffix_rows=split_suffix_rows,
            superseded_message_ids=superseded_message_ids,
        )

    for slot_id, incoming_user_id, dest_end, overlapped_list, untouched_list in (
        (slot_b_id, user_a, end_a, overlapped_on_b, untouched_on_b),
        (slot_a_id, user_b, end_b, overlapped_on_a, untouched_on_a),
    ):
        _plan_destination_overlap_mutations(
            slot_id=slot_id,
            incoming_user_id=incoming_user_id,
            dest_end=dest_end,
            overlapped_list=overlapped_list,
            untouched_list=untouched_list,
            team_slot_names=team_slot_names,
            norm_now=norm_now,
            delete_ids=delete_ids,
            shrink_updates=shrink_updates,
            displaced_shifts=displaced_shifts,
            superseded_message_ids=superseded_message_ids,
        )

    # Step 5: Free source chains and overlapped destination windows before flush so GiST checks stay clean.
    await delete_shifts_by_ids(
        session=session,
        rotation_id=rotation_id,
        shift_ids=delete_ids,
    )
    await apply_shift_updates(
        session=session,
        rotation_id=rotation_id,
        updates=shrink_updates,
    )
    await session.flush()

    # Step 6: Insert swapped MANUAL shifts and reconcile check-ins on contiguous following shifts.
    insert_rows: list[dict[str, Any]] = []
    inserted_shifts: list[RotationShift] = []
    for dest_slot_id, incoming_user_id, dest_end in (
        (slot_b_id, user_a, end_a),
        (slot_a_id, user_b, end_b),
    ):
        if incoming_user_id is None or dest_end is None:
            continue
        row, inserted_shift = build_manual_shift_row(
            rotation_id=rotation_id,
            slot_id=dest_slot_id,
            server_id=server_id,
            user_id=incoming_user_id,
            start_utc=norm_now,
            end_utc=dest_end,
            checkin_status=RotationCheckinStatus.NOT_REQUIRED,
            curr_time=norm_now,
        )
        insert_rows.append(row)
        inserted_shifts.append(inserted_shift)

    insert_rows.extend(split_suffix_rows)
    await session.execute(insert(RotationShift).values(insert_rows))

    for incoming_user_id, dest_end, following_list in (
        (user_a, end_a, untouched_on_b),
        (user_b, end_b, untouched_on_a),
    ):
        if incoming_user_id is None or dest_end is None:
            continue
        await reconcile_contiguous_following_checkin(
            session=session,
            rotation_id=rotation_id,
            following_candidates=following_list,
            user_id=incoming_user_id,
            new_end_utc=dest_end,
            chain_origin_utc=norm_now,
            curr_time=norm_now,
            superseded_message_ids=superseded_message_ids,
        )

    await session.flush()

    displaced_shifts.sort(key=lambda item: (item.displaced_start_utc, item.team_name, item.slot_name, item.shift_id))
    return TwoSlotSwapResult(
        moved_from_a_user_id=user_a,
        moved_from_a_end_utc=end_a,
        moved_from_b_user_id=user_b,
        moved_from_b_end_utc=end_b,
        inserted_shifts=tuple(inserted_shifts),
        displaced_shifts=tuple(displaced_shifts),
        cancelled_fill_request_ids=tuple(dict.fromkeys(cancelled_fill_ids)),
        cancelled_fill_prompt_message_ids=tuple(dict.fromkeys(cancelled_prompt_ids)),
        superseded_checkin_message_ids=tuple(dict.fromkeys(superseded_message_ids)),
    )
