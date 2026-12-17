from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Final
from uuid import UUID, uuid4

from sqlalchemy import ColumnElement, delete, or_, update
from sqlalchemy.ext.asyncio import AsyncSession

from data.common.validators import ensure_utc_datetime
from data.rotation.constants import (
    MAX_SHIFT_DURATION_HOURS,
    ROTATION_CHECKIN_LEAD_MINUTES,
    RotationCheckinStatus,
    RotationFillStatus,
    RotationShiftSource,
)
from data.rotation.models import RotationFillRequest, RotationShift
from data.rotation.types import DisplacedRotationShift

CHECKIN_LEAD: Final[timedelta] = timedelta(minutes=ROTATION_CHECKIN_LEAD_MINUTES)
MAX_SHIFT_DURATION: Final[timedelta] = timedelta(hours=MAX_SHIFT_DURATION_HOURS)

ShiftUpdate = tuple[UUID, dict[str, object]]


@dataclass(frozen=True, slots=True)
class EffectiveShiftSpan:
    """Normalized in-memory shift bounds used to compute contiguous chains and check-in suppression."""

    shift_id: UUID
    user_id: int
    start_utc: datetime
    end_utc: datetime
    checkin_status: RotationCheckinStatus
    checkin_message_id: int | None


@dataclass(frozen=True, slots=True)
class ShiftTrimPlan:
    """In-place shift trim DB update paired with the resulting post-trim span."""

    update: ShiftUpdate
    effective_span: EffectiveShiftSpan


@dataclass(frozen=True, slots=True)
class _TrimCheckinUpdate:
    """Typed check-in column updates produced when trimming an existing shift's start or end bound."""

    values: dict[str, object]
    checkin_status: RotationCheckinStatus
    clears_message_id: bool
    superseded_message_id: int | None


def extract_checkin_message_id(*, shift: RotationShift) -> int | None:
    """Returns the shift's integer check-in message ID when present."""
    return int(shift.checkin_message_id) if shift.checkin_message_id is not None else None


def record_deleted_shift(
    *,
    shift: RotationShift,
    delete_ids: list[UUID],
    superseded_message_ids: list[int],
) -> None:
    """Records a shift for deletion and captures any check-in prompt message ID to supersede."""
    delete_ids.append(shift.id)
    msg_id = extract_checkin_message_id(shift=shift)
    if msg_id is not None:
        superseded_message_ids.append(msg_id)


def build_checkin_reset_values(
    *,
    checkin_status: RotationCheckinStatus,
    updated_at: datetime | None = None,
) -> dict[str, object]:
    """Builds a column-update mapping that resets check-in tracking fields to `checkin_status`."""
    values: dict[str, object] = {
        "checkin_status": checkin_status,
        "checkin_pinged_at": None,
        "checkin_message_id": None,
    }
    if updated_at is not None:
        values["updated_at"] = updated_at
    return values


def _compute_trimmed_start_checkin_fields(
    *,
    existing_status: RotationCheckinStatus,
    existing_message_id: int | None,
    new_start_utc: datetime,
    curr_time: datetime,
) -> _TrimCheckinUpdate:
    """Computes check-in field updates when an existing shift's start_utc is pushed forward."""
    if existing_status in (RotationCheckinStatus.PINGED, RotationCheckinStatus.SEEKING_FILL):
        reset_status = (
            RotationCheckinStatus.PENDING
            if new_start_utc > curr_time + CHECKIN_LEAD
            else RotationCheckinStatus.NOT_REQUIRED
        )
        return _TrimCheckinUpdate(
            values=build_checkin_reset_values(checkin_status=reset_status),
            checkin_status=reset_status,
            clears_message_id=True,
            superseded_message_id=existing_message_id,
        )

    if existing_status is RotationCheckinStatus.PENDING and new_start_utc <= curr_time + CHECKIN_LEAD:
        return _TrimCheckinUpdate(
            values={"checkin_status": RotationCheckinStatus.NOT_REQUIRED},
            checkin_status=RotationCheckinStatus.NOT_REQUIRED,
            clears_message_id=False,
            superseded_message_id=None,
        )

    # Pushing an active, imminent, or previously seamless NOT_REQUIRED shift past the 15-minute
    # threshold means the player now needs a T-15m check-in ping (unless suppressed as a seamless
    # same-user continuation within 18h).
    if existing_status is RotationCheckinStatus.NOT_REQUIRED and new_start_utc > curr_time + CHECKIN_LEAD:
        return _TrimCheckinUpdate(
            values=build_checkin_reset_values(checkin_status=RotationCheckinStatus.PENDING),
            checkin_status=RotationCheckinStatus.PENDING,
            clears_message_id=True,
            superseded_message_id=None,
        )

    return _TrimCheckinUpdate(
        values={},
        checkin_status=existing_status,
        clears_message_id=False,
        superseded_message_id=None,
    )


def _compute_trimmed_end_checkin_fields(
    *,
    existing_status: RotationCheckinStatus,
    existing_start_utc: datetime,
    existing_message_id: int | None,
    new_end_utc: datetime,
    curr_time: datetime,
) -> _TrimCheckinUpdate:
    """Computes check-in field updates when an existing shift's end_utc is pulled backward."""
    if new_end_utc <= curr_time:
        superseded_id = (
            existing_message_id
            if existing_message_id is not None
            and existing_status in (RotationCheckinStatus.PINGED, RotationCheckinStatus.SEEKING_FILL)
            else None
        )
        return _TrimCheckinUpdate(
            values=build_checkin_reset_values(checkin_status=RotationCheckinStatus.NOT_REQUIRED),
            checkin_status=RotationCheckinStatus.NOT_REQUIRED,
            clears_message_id=True,
            superseded_message_id=superseded_id,
        )

    if existing_status is RotationCheckinStatus.SEEKING_FILL:
        # Linked fill requests are cancelled when overlapped, so avoid leaving an orphaned SEEKING_FILL status.
        reset_status = (
            RotationCheckinStatus.PENDING
            if existing_start_utc > curr_time + CHECKIN_LEAD
            else RotationCheckinStatus.NOT_REQUIRED
        )
        return _TrimCheckinUpdate(
            values=build_checkin_reset_values(checkin_status=reset_status),
            checkin_status=reset_status,
            clears_message_id=True,
            superseded_message_id=existing_message_id,
        )

    return _TrimCheckinUpdate(
        values={},
        checkin_status=existing_status,
        clears_message_id=False,
        superseded_message_id=None,
    )


def build_start_trim_update(
    *,
    shift: RotationShift,
    new_start_utc: datetime,
    curr_time: datetime,
    superseded_message_ids: list[int],
) -> ShiftTrimPlan:
    """Builds an in-place start-trim DB update and its resulting post-trim `EffectiveShiftSpan`."""
    s_end = ensure_utc_datetime(shift.end_utc)
    s_msg_id = extract_checkin_message_id(shift=shift)
    values: dict[str, object] = {"start_utc": new_start_utc, "updated_at": curr_time}
    checkin_update = _compute_trimmed_start_checkin_fields(
        existing_status=shift.checkin_status,
        existing_message_id=s_msg_id,
        new_start_utc=new_start_utc,
        curr_time=curr_time,
    )
    values.update(checkin_update.values)
    if checkin_update.superseded_message_id is not None:
        superseded_message_ids.append(checkin_update.superseded_message_id)
    span = EffectiveShiftSpan(
        shift_id=shift.id,
        user_id=int(shift.user_id),
        start_utc=new_start_utc,
        end_utc=s_end,
        checkin_status=checkin_update.checkin_status,
        checkin_message_id=(None if checkin_update.clears_message_id else s_msg_id),
    )
    return ShiftTrimPlan(update=(shift.id, values), effective_span=span)


def build_end_trim_update(
    *,
    shift: RotationShift,
    new_end_utc: datetime,
    curr_time: datetime,
    superseded_message_ids: list[int],
) -> ShiftTrimPlan:
    """Builds an in-place end-trim DB update and its resulting post-trim `EffectiveShiftSpan`."""
    s_start = ensure_utc_datetime(shift.start_utc)
    s_msg_id = extract_checkin_message_id(shift=shift)
    values: dict[str, object] = {"end_utc": new_end_utc, "updated_at": curr_time}
    checkin_update = _compute_trimmed_end_checkin_fields(
        existing_status=shift.checkin_status,
        existing_start_utc=s_start,
        existing_message_id=s_msg_id,
        new_end_utc=new_end_utc,
        curr_time=curr_time,
    )
    values.update(checkin_update.values)
    if checkin_update.superseded_message_id is not None:
        superseded_message_ids.append(checkin_update.superseded_message_id)
    span = EffectiveShiftSpan(
        shift_id=shift.id,
        user_id=int(shift.user_id),
        start_utc=s_start,
        end_utc=new_end_utc,
        checkin_status=checkin_update.checkin_status,
        checkin_message_id=(None if checkin_update.clears_message_id else s_msg_id),
    )
    return ShiftTrimPlan(update=(shift.id, values), effective_span=span)


def shift_to_effective_span(*, shift: RotationShift) -> EffectiveShiftSpan:
    """Converts a `RotationShift` ORM row into a normalized `EffectiveShiftSpan`."""
    return EffectiveShiftSpan(
        shift_id=shift.id,
        user_id=int(shift.user_id),
        start_utc=ensure_utc_datetime(shift.start_utc),
        end_utc=ensure_utc_datetime(shift.end_utc),
        checkin_status=shift.checkin_status,
        checkin_message_id=extract_checkin_message_id(shift=shift),
    )


def walk_prior_chain_start(
    *,
    prior_rows: Sequence[EffectiveShiftSpan],
    user_id: int,
    target_start_utc: datetime,
) -> datetime | None:
    """Walks backwards across contiguous same-user non-seeking_fill rows ending at `target_start_utc`."""
    by_end = {
        row.end_utc: row
        for row in prior_rows
        if row.user_id == user_id and row.checkin_status is not RotationCheckinStatus.SEEKING_FILL
    }
    cursor = target_start_utc
    prior_start: datetime | None = None
    seen_ids: set[UUID] = set()
    while True:
        prev = by_end.get(cursor)
        if prev is None or prev.shift_id in seen_ids:
            break
        seen_ids.add(prev.shift_id)
        prior_start = prev.start_utc
        cursor = prev.start_utc
        # Any row that required its own check-in started a fresh 18-hour check-in cycle.
        if prev.checkin_status in (
            RotationCheckinStatus.PENDING,
            RotationCheckinStatus.PINGED,
            RotationCheckinStatus.CONFIRMED,
        ):
            break
    return prior_start


def walk_contiguous_shifts_forward(
    *,
    anchor: RotationShift,
    same_user_shifts: Sequence[RotationShift],
) -> tuple[list[RotationShift], datetime]:
    """Walks forward from `anchor` across contiguous `RotationShift` rows for the same user."""
    anchor_user_id = int(anchor.user_id)
    # Index candidate shifts by start_utc so contiguous manual/auto segments chain in O(1) per hop.
    by_start = {
        ensure_utc_datetime(shift.start_utc): shift
        for shift in same_user_shifts
        if int(shift.user_id) == anchor_user_id
    }
    chain_rows: list[RotationShift] = [anchor]
    chain_end = ensure_utc_datetime(anchor.end_utc)
    seen_ids: set[UUID] = {anchor.id}

    while True:
        nxt = by_start.get(chain_end)
        # Stop when there is no immediately adjacent shift or if a cycle is encountered.
        if nxt is None or nxt.id in seen_ids:
            break
        seen_ids.add(nxt.id)
        chain_rows.append(nxt)
        chain_end = ensure_utc_datetime(nxt.end_utc)

    return chain_rows, chain_end


def build_displaced_shift(
    *,
    shift: RotationShift,
    team_id: UUID,
    team_name: str,
    slot_name: str,
    window_start_utc: datetime,
    window_end_utc: datetime,
) -> DisplacedRotationShift:
    """Constructs a `DisplacedRotationShift` clipped to `[window_start_utc, window_end_utc)`."""
    orig_start = ensure_utc_datetime(shift.start_utc)
    orig_end = ensure_utc_datetime(shift.end_utc)
    return DisplacedRotationShift(
        shift_id=shift.id,
        team_id=team_id,
        team_name=team_name,
        slot_id=shift.slot_id,
        slot_name=slot_name,
        user_id=int(shift.user_id),
        displaced_start_utc=max(orig_start, window_start_utc),
        displaced_end_utc=min(orig_end, window_end_utc),
        original_start_utc=orig_start,
        original_end_utc=orig_end,
        checkin_message_id=extract_checkin_message_id(shift=shift),
    )


def build_shift_insert_row(
    *,
    rotation_id: UUID,
    slot_id: UUID,
    server_id: int,
    user_id: int,
    start_utc: datetime,
    end_utc: datetime,
    source: RotationShiftSource,
    checkin_status: RotationCheckinStatus,
    curr_time: datetime,
) -> dict[str, Any]:
    """Builds a `RotationShift` insert dictionary with clean check-in metadata."""
    return {
        "id": uuid4(),
        "rotation_id": rotation_id,
        "slot_id": slot_id,
        "server_id": server_id,
        "user_id": user_id,
        "start_utc": start_utc,
        "end_utc": end_utc,
        "source": source,
        "checkin_status": checkin_status,
        "checkin_message_id": None,
        "checkin_pinged_at": None,
        "created_at": curr_time,
        "updated_at": curr_time,
    }


def build_manual_shift_row(
    *,
    rotation_id: UUID,
    slot_id: UUID,
    server_id: int,
    user_id: int,
    start_utc: datetime,
    end_utc: datetime,
    checkin_status: RotationCheckinStatus,
    curr_time: datetime,
) -> tuple[dict[str, Any], RotationShift]:
    """Builds a `MANUAL` `RotationShift` insert dict and its matching ORM instance."""
    row = build_shift_insert_row(
        rotation_id=rotation_id,
        slot_id=slot_id,
        server_id=server_id,
        user_id=user_id,
        start_utc=start_utc,
        end_utc=end_utc,
        source=RotationShiftSource.MANUAL,
        checkin_status=checkin_status,
        curr_time=curr_time,
    )
    return row, RotationShift(**row)


def build_split_suffix_row(
    *,
    orig_shift: RotationShift,
    rotation_id: UUID,
    server_id: int,
    suffix_start_utc: datetime,
    suffix_end_utc: datetime,
    checkin_status: RotationCheckinStatus,
    curr_time: datetime,
) -> dict[str, Any]:
    """Builds a preserved right-hand suffix insert dict when splitting an enclosing shift."""
    return build_shift_insert_row(
        rotation_id=rotation_id,
        slot_id=orig_shift.slot_id,
        server_id=server_id,
        user_id=int(orig_shift.user_id),
        start_utc=suffix_start_utc,
        end_utc=suffix_end_utc,
        source=orig_shift.source,
        checkin_status=checkin_status,
        curr_time=curr_time,
    )


async def cancel_active_fill_requests(
    *,
    session: AsyncSession,
    rotation_id: UUID,
    curr_time: datetime,
    fill_request_ids: Sequence[UUID] = (),
    shift_ids: Sequence[UUID] = (),
) -> tuple[tuple[UUID, ...], tuple[int, ...]]:
    """Cancels matching active fill requests and returns `(cancelled_ids, prompt_ids)`."""
    unique_fill_ids = tuple(dict.fromkeys(fill_request_ids))
    unique_shift_ids = tuple(dict.fromkeys(shift_ids))
    if not unique_fill_ids and not unique_shift_ids:
        return (), ()

    if unique_fill_ids and unique_shift_ids:
        match_predicate: ColumnElement[bool] = or_(
            RotationFillRequest.id.in_(unique_fill_ids),
            RotationFillRequest.shift_id.in_(unique_shift_ids),
        )
    elif unique_fill_ids:
        match_predicate = RotationFillRequest.id.in_(unique_fill_ids)
    else:
        match_predicate = RotationFillRequest.shift_id.in_(unique_shift_ids)

    stmt = (
        update(RotationFillRequest)
        .where(
            RotationFillRequest.rotation_id == rotation_id,
            RotationFillRequest.status == RotationFillStatus.ACTIVE,
            match_predicate,
        )
        .values(
            status=RotationFillStatus.CANCELLED,
            shift_id=None,
            next_escalation_at=None,
            updated_at=curr_time,
        )
        .returning(RotationFillRequest.id, RotationFillRequest.prompt_message_id)
        .execution_options(synchronize_session=False)
    )
    rows = (await session.execute(stmt)).all()
    cancelled_ids = tuple(row.id for row in rows)
    prompt_ids = tuple(int(row.prompt_message_id) for row in rows if row.prompt_message_id is not None)
    return cancelled_ids, prompt_ids


async def delete_shifts_by_ids(
    *,
    session: AsyncSession,
    rotation_id: UUID,
    shift_ids: Sequence[UUID],
) -> None:
    """Deletes `RotationShift` rows matching `shift_ids` within `rotation_id`."""
    if not shift_ids:
        return
    await session.execute(
        delete(RotationShift)
        .where(RotationShift.rotation_id == rotation_id, RotationShift.id.in_(shift_ids))
        .execution_options(synchronize_session=False)
    )


async def apply_shift_updates(
    *,
    session: AsyncSession,
    rotation_id: UUID,
    updates: Sequence[ShiftUpdate],
) -> None:
    """Applies per-shift column updates to `RotationShift` rows within `rotation_id`."""
    for shift_id, values in updates:
        await session.execute(
            update(RotationShift)
            .where(RotationShift.rotation_id == rotation_id, RotationShift.id == shift_id)
            .values(**values)
            .execution_options(synchronize_session=False)
        )


async def reconcile_contiguous_following_checkin(
    *,
    session: AsyncSession,
    rotation_id: UUID,
    following_candidates: Sequence[EffectiveShiftSpan],
    user_id: int,
    new_end_utc: datetime,
    chain_origin_utc: datetime,
    curr_time: datetime,
    superseded_message_ids: list[int],
) -> None:
    """Reconciles check-in state on the immediately contiguous following shift at `new_end_utc`."""
    next_shift = next(
        (row for row in following_candidates if row.start_utc == new_end_utc),
        None,
    )
    if next_shift is None:
        return

    # Determine whether to suppress redundant check-in (Case A) or restore PENDING (Case B).
    target_status: RotationCheckinStatus | None = None
    if next_shift.user_id == user_id and (next_shift.end_utc - chain_origin_utc) <= MAX_SHIFT_DURATION:
        if next_shift.checkin_status in (RotationCheckinStatus.PENDING, RotationCheckinStatus.PINGED):
            target_status = RotationCheckinStatus.NOT_REQUIRED
    elif next_shift.checkin_status is RotationCheckinStatus.NOT_REQUIRED and new_end_utc > curr_time + CHECKIN_LEAD:
        target_status = RotationCheckinStatus.PENDING

    if target_status is None:
        return

    await session.execute(
        update(RotationShift)
        .where(
            RotationShift.rotation_id == rotation_id,
            RotationShift.id == next_shift.shift_id,
        )
        .values(**build_checkin_reset_values(checkin_status=target_status, updated_at=curr_time))
        .execution_options(synchronize_session=False)
    )
    if target_status is RotationCheckinStatus.NOT_REQUIRED and next_shift.checkin_message_id is not None:
        superseded_message_ids.append(next_shift.checkin_message_id)
