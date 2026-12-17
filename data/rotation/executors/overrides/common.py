from collections.abc import Sequence
from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import ColumnElement, and_, insert, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from data.common.validators import ensure_utc_datetime
from data.party.models import Party
from data.rotation.constants import RotationFillStatus, RotationOptOutReason, RotationStatus
from data.rotation.executors.overrides._helpers import (
    CHECKIN_LEAD,
    cancel_active_fill_requests,
)
from data.rotation.grid import ceil_30m
from data.rotation.models import (
    Rotation,
    RotationFillRequest,
    RotationOptOut,
    RotationShift,
    RotationSlot,
    RotationTeam,
)
from data.rotation.types import UserShiftOverlapConflict


async def select_user_shift_overlap_conflict(
    *,
    session: AsyncSession,
    server_id: int,
    user_id: int,
    start_utc: datetime,
    end_utc: datetime,
    exclude_rotation_id: UUID | None = None,
    exclude_slot_ids: Sequence[UUID] = (),
) -> UserShiftOverlapConflict | None:
    """Finds the earliest running shift in `server_id` blocking `[start_utc, end_utc)` for `user_id`.

    Args:
        session: Active SQLAlchemy async session.
        server_id: Normalized Discord server snowflake ID.
        user_id: Target user Discord snowflake ID.
        start_utc: Inclusive start bound of the candidate shift in UTC.
        end_utc: Exclusive end bound of the candidate shift in UTC.
        exclude_rotation_id: Optional rotation UUID scoping `exclude_slot_ids` (ignored when
            `exclude_slot_ids` is empty).
        exclude_slot_ids: Slot UUIDs whose existing shifts may be overwritten without triggering conflict.

    Returns:
        A `UserShiftOverlapConflict` describing the earliest overlapping running shift, or `None`.
    """
    norm_start = ensure_utc_datetime(start_utc)
    norm_end = ensure_utc_datetime(end_utc)
    if norm_end <= norm_start:
        return None

    # Only running rotations can hold active/future conflicting shifts; stopped rotations have none.
    # Include RotationShift.server_id so PostgreSQL can filter directly via the (server_id, user_id, ...) GiST index.
    filters: list[ColumnElement[bool]] = [
        Rotation.server_id == server_id,
        Rotation.status == RotationStatus.RUNNING,
        RotationShift.server_id == server_id,
        RotationShift.user_id == user_id,
        RotationShift.end_utc > norm_start,
        RotationShift.start_utc < norm_end,
    ]
    unique_exclude_slot_ids = tuple(dict.fromkeys(exclude_slot_ids))
    # Allow overwriting shifts on target slot(s) within exclude_rotation_id, while still catching
    # conflicts on any other slot in the same rotation or any other running rotation in server_id.
    if exclude_rotation_id is not None and unique_exclude_slot_ids:
        filters.append(
            or_(
                RotationShift.rotation_id != exclude_rotation_id,
                RotationShift.slot_id.notin_(unique_exclude_slot_ids),
            )
        )
    elif unique_exclude_slot_ids:
        filters.append(RotationShift.slot_id.notin_(unique_exclude_slot_ids))

    # Order by start_utc then id so callers always see the earliest blocking shift deterministically.
    statement = (
        select(
            RotationShift.rotation_id,
            Party.alias,
            RotationSlot.team_id,
            RotationTeam.name.label("team_name"),
            RotationShift.slot_id,
            RotationSlot.name.label("slot_name"),
            RotationShift.start_utc,
            RotationShift.end_utc,
        )
        .join(Rotation, Rotation.id == RotationShift.rotation_id)
        .join(Party, Party.id == Rotation.id)
        .join(RotationSlot, RotationSlot.id == RotationShift.slot_id)
        .join(RotationTeam, RotationTeam.id == RotationSlot.team_id)
        .where(*filters)
        .order_by(RotationShift.start_utc.asc(), RotationShift.id.asc())
        .limit(1)
    )
    row = (await session.execute(statement)).one_or_none()
    if row is None:
        return None
    return UserShiftOverlapConflict(
        rotation_id=row.rotation_id,
        alias=row.alias,
        team_id=row.team_id,
        team_name=row.team_name,
        slot_id=row.slot_id,
        slot_name=row.slot_name,
        start_utc=row.start_utc,
        end_utc=row.end_utc,
    )


async def select_slot_shifts_in_window(
    *,
    session: AsyncSession,
    rotation_id: UUID,
    slot_ids: Sequence[UUID],
    start_utc: datetime,
    end_utc: datetime,
) -> list[RotationShift]:
    """Selects shifts for target `slot_ids` intersecting `[start_utc, end_utc)`.

    Args:
        session: Active SQLAlchemy async session.
        rotation_id: Normalized rotation UUID primary key.
        slot_ids: Target slot UUIDs inside `rotation_id`.
        start_utc: Inclusive lower bound of the query window in UTC.
        end_utc: Exclusive upper bound of the query window in UTC.

    Returns:
        List of `RotationShift` rows ordered by `slot_id`, `start_utc`, and `id`.
    """
    unique_slot_ids = tuple(dict.fromkeys(slot_ids))
    norm_start = ensure_utc_datetime(start_utc)
    norm_end = ensure_utc_datetime(end_utc)
    if not unique_slot_ids or norm_end <= norm_start:
        return []

    statement = (
        select(RotationShift)
        .where(
            RotationShift.rotation_id == rotation_id,
            RotationShift.slot_id.in_(unique_slot_ids),
            RotationShift.end_utc > norm_start,
            RotationShift.start_utc < norm_end,
        )
        .order_by(
            RotationShift.slot_id.asc(),
            RotationShift.start_utc.asc(),
            RotationShift.id.asc(),
        )
        .execution_options(populate_existing=True)
    )
    result = await session.scalars(statement)
    return list(result.all())


async def update_rotation_slot_seed(
    *,
    session: AsyncSession,
    rotation_id: UUID,
    slot_id: UUID,
    seeded_user_id: int | None,
    seeded_duration_seconds: int | None,
    curr_time: datetime,
) -> bool:
    """Updates `seeded_user_id`, `seeded_duration_seconds`, and `updated_at` on one `RotationSlot`.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        rotation_id: Normalized rotation UUID primary key.
        slot_id: Target slot UUID primary key.
        seeded_user_id: Discord user ID to pre-seed, or `None` to clear the seed.
        seeded_duration_seconds: Optional 30-minute-stepped duration in seconds, or `None`.
        curr_time: Current UTC timestamp written to `updated_at`.

    Returns:
        `True` if the slot row existed and was updated, otherwise `False`.
    """
    if seeded_user_id is None and seeded_duration_seconds is not None:
        raise ValueError("seeded_duration_seconds must be None when seeded_user_id is None")

    norm_now = ensure_utc_datetime(curr_time)
    statement = (
        update(RotationSlot)
        .where(RotationSlot.rotation_id == rotation_id, RotationSlot.id == slot_id)
        .values(
            seeded_user_id=seeded_user_id,
            seeded_duration_seconds=seeded_duration_seconds,
            updated_at=norm_now,
        )
        .execution_options(synchronize_session=False)
    )
    result = await session.execute(statement)
    return int(result.rowcount or 0) > 0


async def cancel_or_trim_overlapped_fill_requests(
    *,
    session: AsyncSession,
    rotation_id: UUID,
    slot_id: UUID,
    start_utc: datetime,
    end_utc: datetime,
    overlapped_shift_ids: Sequence[UUID],
    curr_time: datetime,
    cancel_all_overlapped: bool = False,
) -> tuple[tuple[UUID, ...], tuple[int, ...]]:
    """Cancels or trims active fill requests on `slot_id` overlapped by `[start_utc, end_utc)`.

    Cancels shift-linked, fully covered, or post-cutoff active requests (and all overlapped
    requests when `cancel_all_overlapped=True`), while trimming partial pre-cutoff prefixes or
    suffixes cleanly.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        rotation_id: Normalized rotation UUID primary key.
        slot_id: Target slot UUID inside `rotation_id`.
        start_utc: Inclusive start of the overriding interval in UTC.
        end_utc: Exclusive end of the overriding interval in UTC.
        overlapped_shift_ids: Shift UUIDs on `slot_id` being deleted or modified by this override.
        curr_time: Current UTC timestamp for computing `ceil_30m(curr_time + 15m)` and `updated_at`.
        cancel_all_overlapped: When `True`, cancels every overlapped request without partial trimming.

    Returns:
        Tuple of `(cancelled_request_ids, cancelled_prompt_message_ids)`.
    """
    norm_start = ensure_utc_datetime(start_utc)
    norm_end = ensure_utc_datetime(end_utc)
    norm_now = ensure_utc_datetime(curr_time)
    if norm_end <= norm_start:
        raise ValueError("end_utc must be after start_utc")

    unique_shift_ids = tuple(dict.fromkeys(overlapped_shift_ids))

    # Step 1: Load active fill requests on slot_id that overlap [start_utc, end_utc) or link to affected shifts.
    overlap_predicate: ColumnElement[bool] = and_(
        RotationFillRequest.gap_end_utc > norm_start,
        RotationFillRequest.gap_start_utc < norm_end,
    )
    if unique_shift_ids:
        match_predicate: ColumnElement[bool] = or_(
            overlap_predicate,
            RotationFillRequest.shift_id.in_(unique_shift_ids),
        )
    else:
        match_predicate = overlap_predicate

    stmt = (
        select(RotationFillRequest)
        .where(
            RotationFillRequest.rotation_id == rotation_id,
            RotationFillRequest.slot_id == slot_id,
            RotationFillRequest.status == RotationFillStatus.ACTIVE,
            match_predicate,
        )
        .order_by(RotationFillRequest.gap_start_utc.asc(), RotationFillRequest.id.asc())
        .execution_options(populate_existing=True)
    )
    requests = list((await session.scalars(stmt)).all())
    if not requests:
        return (), ()

    # Step 2: Partition overlapped requests into full cancellations vs. pre-cutoff prefix/suffix trims.
    recompute_cutoff = ceil_30m(ts=norm_now + CHECKIN_LEAD)
    to_cancel: list[RotationFillRequest] = []
    trim_updates: list[tuple[UUID, datetime, datetime]] = []

    for req in requests:
        gap_start = ensure_utc_datetime(req.gap_start_utc)
        gap_end = ensure_utc_datetime(req.gap_end_utc)

        # Shift-linked requests, fully covered requests, and swap overlaps cannot be partially trimmed.
        if cancel_all_overlapped or req.shift_id is not None or (norm_start <= gap_start and gap_end <= norm_end):
            to_cancel.append(req)
            continue

        # Preserve a pre-cutoff uncovered prefix when it still extends beyond curr_time.
        has_pre_cutoff_prefix = gap_start < norm_start and norm_start > norm_now and gap_start < recompute_cutoff
        has_pre_cutoff_suffix = norm_end < gap_end and norm_end < recompute_cutoff

        if has_pre_cutoff_prefix:
            trimmed_end = min(norm_start, recompute_cutoff)
            if trimmed_end > gap_start and trimmed_end > norm_now:
                trim_updates.append((req.id, gap_start, trimmed_end))
                continue

        if has_pre_cutoff_suffix:
            # Clamp suffix bounds to [norm_now, recompute_cutoff] so past intervals and unlocked blocks stay clean.
            trimmed_start = max(norm_end, norm_now)
            trimmed_end = min(gap_end, recompute_cutoff)
            if trimmed_end > trimmed_start:
                trim_updates.append((req.id, trimmed_start, trimmed_end))
                continue

        to_cancel.append(req)

    # Step 3: Persist cancellations and interval trims.
    cancelled_ids: list[UUID] = []
    prompt_message_ids: list[int] = []

    if to_cancel:
        cancelled_tuple, prompt_tuple = await cancel_active_fill_requests(
            session=session,
            rotation_id=rotation_id,
            curr_time=norm_now,
            fill_request_ids=[req.id for req in to_cancel],
        )
        cancelled_ids.extend(cancelled_tuple)
        prompt_message_ids.extend(prompt_tuple)

    for req_id, new_gap_start, new_gap_end in trim_updates:
        await session.execute(
            update(RotationFillRequest)
            .where(
                RotationFillRequest.rotation_id == rotation_id,
                RotationFillRequest.id == req_id,
                RotationFillRequest.status == RotationFillStatus.ACTIVE,
            )
            .values(
                gap_start_utc=new_gap_start,
                gap_end_utc=new_gap_end,
                updated_at=norm_now,
            )
            .execution_options(synchronize_session=False)
        )

    return tuple(cancelled_ids), tuple(prompt_message_ids)


async def insert_rotation_opt_out(
    *,
    session: AsyncSession,
    rotation_id: UUID,
    user_id: int,
    start_utc: datetime,
    end_utc: datetime,
    reason: RotationOptOutReason,
    curr_time: datetime,
) -> UUID:
    """Inserts a `rotation_opt_outs` row preventing immediate re-scheduling for `[start_utc, end_utc)`.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        rotation_id: Normalized rotation UUID primary key.
        user_id: Target user Discord snowflake ID.
        start_utc: Inclusive start of the opt-out window in UTC.
        end_utc: Exclusive end of the opt-out window in UTC.
        reason: Structured `RotationOptOutReason` explaining why the opt-out was recorded.
        curr_time: Current UTC timestamp written to `created_at`.

    Returns:
        The newly generated `RotationOptOut.id` UUID.
    """
    norm_start = ensure_utc_datetime(start_utc)
    norm_end = ensure_utc_datetime(end_utc)
    norm_now = ensure_utc_datetime(curr_time)
    if norm_end <= norm_start:
        raise ValueError("Opt-out end_utc must be after start_utc")

    opt_out_id = uuid4()
    await session.execute(
        insert(RotationOptOut).values(
            id=opt_out_id,
            rotation_id=rotation_id,
            user_id=user_id,
            start_utc=norm_start,
            end_utc=norm_end,
            reason=reason,
            created_at=norm_now,
        )
    )
    return opt_out_id
