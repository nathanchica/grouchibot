from collections.abc import Sequence
from datetime import datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import delete, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from data.common.types import UNSET, UnsetType
from data.common.validators import ensure_utc_datetime
from data.party.models import Party
from data.rotation.constants import (
    MAX_SHIFT_DURATION_HOURS,
    RotationCheckinStatus,
    RotationFillStatus,
    RotationStatus,
)
from data.rotation.models import (
    Rotation,
    RotationFillRequest,
    RotationOptOut,
    RotationShift,
    RotationSlot,
)
from data.rotation.types import (
    RotationShiftEndUpdate,
    RotationShiftWrite,
    RunningRotationRef,
)


async def select_rotation_shifts_in_window(
    *,
    session: AsyncSession,
    rotation_id: UUID,
    start_utc: datetime,
    end_utc: datetime,
) -> list[RotationShift]:
    """Selects all shifts in `rotation_id` intersecting `[start_utc, end_utc)`.

    Args:
        session: Active SQLAlchemy async session.
        rotation_id: Normalized rotation UUID primary key.
        start_utc: Inclusive lower bound of the query window in UTC.
        end_utc: Exclusive upper bound of the query window in UTC.

    Returns:
        List of `RotationShift` rows ordered by `start_utc`, `slot_id`, and `id`.
    """
    if end_utc <= start_utc:
        return []
    statement = (
        select(RotationShift)
        .where(
            RotationShift.rotation_id == rotation_id,
            RotationShift.end_utc > start_utc,
            RotationShift.start_utc < end_utc,
        )
        .order_by(
            RotationShift.start_utc.asc(),
            RotationShift.slot_id.asc(),
            RotationShift.id.asc(),
        )
        .execution_options(populate_existing=True)
    )
    result = await session.scalars(statement)
    return list(result.all())


async def select_other_running_server_shifts_in_window(
    *,
    session: AsyncSession,
    server_id: int,
    exclude_rotation_id: UUID,
    start_utc: datetime,
    end_utc: datetime,
) -> list[RotationShift]:
    """Selects shifts across other running rotations in `server_id` intersecting `[start_utc, end_utc)`.

    Args:
        session: Active SQLAlchemy async session.
        server_id: Normalized Discord server snowflake ID.
        exclude_rotation_id: Rotation UUID to exclude (the rotation currently being scheduled).
        start_utc: Inclusive lower bound of the query window in UTC.
        end_utc: Exclusive upper bound of the query window in UTC.

    Returns:
        List of `RotationShift` rows from other running rotations ordered by `start_utc`, `user_id`, and `id`.
    """
    if end_utc <= start_utc:
        return []
    statement = (
        select(RotationShift)
        .join(Rotation, Rotation.id == RotationShift.rotation_id)
        .where(
            Rotation.server_id == server_id,
            Rotation.status == RotationStatus.RUNNING,
            Rotation.id != exclude_rotation_id,
            RotationShift.end_utc > start_utc,
            RotationShift.start_utc < end_utc,
        )
        .order_by(
            RotationShift.start_utc.asc(),
            RotationShift.user_id.asc(),
            RotationShift.id.asc(),
        )
        .execution_options(populate_existing=True)
    )
    result = await session.scalars(statement)
    return list(result.all())


async def select_rotation_opt_outs_in_window(
    *,
    session: AsyncSession,
    rotation_id: UUID,
    start_utc: datetime,
    end_utc: datetime,
) -> list[RotationOptOut]:
    """Selects opt-out windows in `rotation_id` intersecting `[start_utc, end_utc)`.

    Args:
        session: Active SQLAlchemy async session.
        rotation_id: Normalized rotation UUID primary key.
        start_utc: Inclusive lower bound of the query window in UTC.
        end_utc: Exclusive upper bound of the query window in UTC.

    Returns:
        List of `RotationOptOut` rows ordered by `start_utc`, `user_id`, and `id`.
    """
    if end_utc <= start_utc:
        return []
    statement = (
        select(RotationOptOut)
        .where(
            RotationOptOut.rotation_id == rotation_id,
            RotationOptOut.end_utc > start_utc,
            RotationOptOut.start_utc < end_utc,
        )
        .order_by(
            RotationOptOut.start_utc.asc(),
            RotationOptOut.user_id.asc(),
            RotationOptOut.id.asc(),
        )
        .execution_options(populate_existing=True)
    )
    result = await session.scalars(statement)
    return list(result.all())


async def select_running_rotations_for_server(
    *,
    session: AsyncSession,
    server_id: int,
) -> list[RunningRotationRef]:
    """Selects lightweight references to all running rotations in `server_id` in deterministic start order.

    Args:
        session: Active SQLAlchemy async session.
        server_id: Normalized Discord server snowflake ID.

    Returns:
        List of `RunningRotationRef` entries ordered by `started_at` ascending (nulls last) then `id`.
    """
    statement = (
        select(Rotation.id, Rotation.started_at)
        .where(
            Rotation.server_id == server_id,
            Rotation.status == RotationStatus.RUNNING,
        )
        .order_by(Rotation.started_at.asc().nullslast(), Rotation.id.asc())
    )
    rows = (await session.execute(statement)).all()
    return [RunningRotationRef(rotation_id=row.id, started_at=row.started_at) for row in rows]


async def clear_all_rotation_slot_seeds(
    *,
    session: AsyncSession,
    rotation_id: UUID,
    curr_time: datetime,
) -> list[UUID]:
    """Clears all pre-start seed user and duration fields across every seeded slot in `rotation_id`.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        rotation_id: Normalized rotation UUID primary key.
        curr_time: Current UTC timestamp written to `rotation_slots.updated_at`.

    Returns:
        List of `RotationSlot.id` UUIDs that had a seed cleared.
    """
    statement = (
        update(RotationSlot)
        .where(
            RotationSlot.rotation_id == rotation_id,
            RotationSlot.seeded_user_id.is_not(None),
        )
        .values(
            seeded_user_id=None,
            seeded_duration_seconds=None,
            updated_at=curr_time,
        )
        .returning(RotationSlot.id)
        .execution_options(synchronize_session=False)
    )
    result = await session.execute(statement)
    return list(result.scalars().all())


async def _partition_shift_end_updates(
    *,
    session: AsyncSession,
    rotation_id: UUID,
    end_updates: Sequence[RotationShiftEndUpdate],
) -> tuple[list[RotationShiftEndUpdate], list[RotationShiftEndUpdate]]:
    """Loads existing shift bounds and splits end-time edits into shrink vs. extend batches."""
    if not end_updates:
        return [], []

    update_ids = [item.shift_id for item in end_updates]
    existing_stmt = select(
        RotationShift.id,
        RotationShift.start_utc,
        RotationShift.end_utc,
    ).where(
        RotationShift.rotation_id == rotation_id,
        RotationShift.id.in_(update_ids),
    )
    existing_rows = (await session.execute(existing_stmt)).all()
    existing_by_id = {
        row.id: (ensure_utc_datetime(row.start_utc), ensure_utc_datetime(row.end_utc)) for row in existing_rows
    }

    shrink_updates: list[RotationShiftEndUpdate] = []
    extend_updates: list[RotationShiftEndUpdate] = []
    max_duration = timedelta(hours=MAX_SHIFT_DURATION_HOURS)

    for item in end_updates:
        bounds = existing_by_id.get(item.shift_id)
        if bounds is None:
            raise ValueError(f"Shift '{item.shift_id}' does not belong to rotation '{rotation_id}'")
        start_utc, existing_end_utc = bounds
        if item.new_end_utc <= start_utc:
            raise ValueError(f"Updated end_utc for shift '{item.shift_id}' must be after start_utc")
        if item.new_end_utc - start_utc > max_duration:
            raise ValueError(
                f"Updated duration for shift '{item.shift_id}' cannot exceed {MAX_SHIFT_DURATION_HOURS} hours"
            )
        if item.new_end_utc < existing_end_utc:
            shrink_updates.append(item)
        elif item.new_end_utc > existing_end_utc:
            extend_updates.append(item)

    return shrink_updates, extend_updates


async def _apply_shift_end_updates(
    *,
    session: AsyncSession,
    rotation_id: UUID,
    updates: Sequence[RotationShiftEndUpdate],
    curr_time: datetime,
) -> int:
    """Applies a batch of `end_utc` updates scoped to `rotation_id` and returns updated row count."""
    updated_count = 0
    for item in updates:
        statement = (
            update(RotationShift)
            .where(
                RotationShift.rotation_id == rotation_id,
                RotationShift.id == item.shift_id,
            )
            .values(end_utc=item.new_end_utc, updated_at=curr_time)
            .execution_options(synchronize_session=False)
        )
        result = await session.execute(statement)
        updated_count += int(result.rowcount or 0)
    return updated_count


async def apply_rotation_shift_diff(
    *,
    session: AsyncSession,
    rotation_id: UUID,
    server_id: int,
    curr_time: datetime,
    delete_shift_ids: Sequence[UUID] = (),
    end_updates: Sequence[RotationShiftEndUpdate] = (),
    new_shifts: Sequence[RotationShiftWrite] = (),
) -> tuple[int, int, list[RotationShift]]:
    """Applies a shift diff in GiST-safe order (delete -> shrink -> flush -> extend -> insert -> flush).

    PostgreSQL verifies `excl_rotation_shifts_slot_time` and `excl_rotation_shifts_server_user_time`
    immediately on each statement. Deleting replaced shifts and shrinking trimmed shifts before flushing
    frees their time windows so extending straddling shifts and inserting new shifts cannot collide.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        rotation_id: Normalized rotation UUID primary key.
        server_id: Normalized Discord server snowflake ID owning the rotation.
        curr_time: Current UTC timestamp written to `created_at` and `updated_at`.
        delete_shift_ids: Shift UUIDs in `rotation_id` to delete.
        end_updates: In-place `end_utc` trim/extension descriptors for existing shifts in `rotation_id`.
        new_shifts: New shift descriptors to insert into `rotation_shifts`.

    Returns:
        Tuple of `(deleted_count, updated_count, inserted_shifts)`.
    """
    if not delete_shift_ids and not end_updates and not new_shifts:
        return 0, 0, []

    # Step 1: Load existing bounds for end_updates so we verify ownership and split shrink vs. extend.
    shrink_updates, extend_updates = await _partition_shift_end_updates(
        session=session,
        rotation_id=rotation_id,
        end_updates=end_updates,
    )

    # Step 2: Free occupied time windows first by deleting replaced shifts and shrinking trimmed shifts.
    deleted_count = 0
    unique_delete_ids = list(dict.fromkeys(delete_shift_ids))
    if unique_delete_ids:
        delete_stmt = (
            delete(RotationShift)
            .where(
                RotationShift.rotation_id == rotation_id,
                RotationShift.id.in_(unique_delete_ids),
            )
            .execution_options(synchronize_session=False)
        )
        delete_res = await session.execute(delete_stmt)
        deleted_count = int(delete_res.rowcount or 0)

    updated_count = 0
    if shrink_updates:
        updated_count += await _apply_shift_end_updates(
            session=session,
            rotation_id=rotation_id,
            updates=shrink_updates,
            curr_time=curr_time,
        )

    # Flush deletions and shrinks before extending or inserting shifts so immediate GiST checks pass.
    if unique_delete_ids or shrink_updates:
        await session.flush()

    # Step 3: Extend straddling shifts and insert newly materialized shifts into the freed windows.
    if extend_updates:
        updated_count += await _apply_shift_end_updates(
            session=session,
            rotation_id=rotation_id,
            updates=extend_updates,
            curr_time=curr_time,
        )

    inserted_shifts: list[RotationShift] = []
    if new_shifts:
        insert_rows: list[dict[str, object]] = []
        for item in new_shifts:
            shift_id = uuid4()
            insert_rows.append(
                {
                    "id": shift_id,
                    "rotation_id": rotation_id,
                    "slot_id": item.slot_id,
                    "server_id": server_id,
                    "user_id": item.user_id,
                    "start_utc": item.start_utc,
                    "end_utc": item.end_utc,
                    "source": item.source,
                    "checkin_status": item.checkin_status,
                    "checkin_message_id": None,
                    "checkin_pinged_at": None,
                    "created_at": curr_time,
                    "updated_at": curr_time,
                }
            )
            inserted_shifts.append(
                RotationShift(
                    id=shift_id,
                    rotation_id=rotation_id,
                    slot_id=item.slot_id,
                    server_id=server_id,
                    user_id=item.user_id,
                    start_utc=item.start_utc,
                    end_utc=item.end_utc,
                    source=item.source,
                    checkin_status=item.checkin_status,
                    checkin_message_id=None,
                    checkin_pinged_at=None,
                    created_at=curr_time,
                    updated_at=curr_time,
                )
            )
        await session.execute(insert(RotationShift).values(insert_rows))

    if extend_updates or new_shifts:
        await session.flush()

    return deleted_count, updated_count, inserted_shifts


async def delete_rotation_shifts_from(
    *,
    session: AsyncSession,
    rotation_id: UUID,
    from_utc: datetime,
) -> int:
    """Deletes all shifts in `rotation_id` whose `start_utc >= from_utc`.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        rotation_id: Normalized rotation UUID primary key.
        from_utc: Inclusive UTC lower bound on `start_utc`.

    Returns:
        Number of deleted `RotationShift` rows.
    """
    statement = (
        delete(RotationShift)
        .where(
            RotationShift.rotation_id == rotation_id,
            RotationShift.start_utc >= from_utc,
        )
        .execution_options(synchronize_session=False)
    )
    result = await session.execute(statement)
    return int(result.rowcount or 0)


async def truncate_and_delete_shifts_on_stop(
    *,
    session: AsyncSession,
    rotation_id: UUID,
    curr_time: datetime,
) -> tuple[int, int]:
    """Truncates active shifts at `curr_time` and deletes upcoming shifts `>= curr_time` when stopping.

    Completed historical shifts (`end_utc <= curr_time`) are preserved for rolling 7-day fairness.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        rotation_id: Normalized rotation UUID primary key.
        curr_time: Current UTC stop timestamp.

    Returns:
        Tuple of `(truncated_count, deleted_count)`.
    """
    # Step 1: Truncate active shifts in place and mark not_required so they drop out of wake indexes.
    truncate_stmt = (
        update(RotationShift)
        .where(
            RotationShift.rotation_id == rotation_id,
            RotationShift.start_utc < curr_time,
            RotationShift.end_utc > curr_time,
        )
        .values(
            end_utc=curr_time,
            checkin_status=RotationCheckinStatus.NOT_REQUIRED,
            updated_at=curr_time,
        )
        .execution_options(synchronize_session=False)
    )
    truncate_res = await session.execute(truncate_stmt)
    truncated_count = int(truncate_res.rowcount or 0)

    # Step 2: Delete upcoming shifts that have not started yet so players are immediately freed.
    deleted_count = await delete_rotation_shifts_from(
        session=session,
        rotation_id=rotation_id,
        from_utc=curr_time,
    )
    return truncated_count, deleted_count


async def cancel_active_fill_requests_for_rotation(
    *,
    session: AsyncSession,
    rotation_id: UUID,
    curr_time: datetime,
) -> list[UUID]:
    """Marks all active fill requests for `rotation_id` as cancelled and clears linked shift pointers.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        rotation_id: Normalized rotation UUID primary key.
        curr_time: Current UTC timestamp written to `updated_at`.

    Returns:
        List of cancelled `RotationFillRequest.id` UUIDs.
    """
    statement = (
        update(RotationFillRequest)
        .where(
            RotationFillRequest.rotation_id == rotation_id,
            RotationFillRequest.status == RotationFillStatus.ACTIVE,
        )
        .values(
            status=RotationFillStatus.CANCELLED,
            shift_id=None,
            next_escalation_at=None,
            updated_at=curr_time,
        )
        .returning(RotationFillRequest.id)
        .execution_options(synchronize_session=False)
    )
    result = await session.execute(statement)
    return list(result.scalars().all())


async def delete_opt_outs_for_rotation(
    *,
    session: AsyncSession,
    rotation_id: UUID,
) -> int:
    """Deletes all `rotation_opt_outs` rows belonging to `rotation_id`.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        rotation_id: Normalized rotation UUID primary key.

    Returns:
        Number of deleted `RotationOptOut` rows.
    """
    statement = (
        delete(RotationOptOut)
        .where(RotationOptOut.rotation_id == rotation_id)
        .execution_options(synchronize_session=False)
    )
    result = await session.execute(statement)
    return int(result.rowcount or 0)


async def update_rotation_lifecycle_state(
    *,
    session: AsyncSession,
    rotation_id: UUID,
    curr_time: datetime,
    status: RotationStatus | UnsetType = UNSET,
    started_at: datetime | UnsetType | None = UNSET,
    horizon_end_utc: datetime | UnsetType | None = UNSET,
    sticky_message_id: int | UnsetType | None = UNSET,
    touch_party: bool = True,
) -> None:
    """Updates lifecycle status, schedule timestamps, and sticky state on `rotations`.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        rotation_id: Normalized rotation UUID primary key.
        curr_time: Current UTC timestamp written to `updated_at`.
        status: Optional new `RotationStatus`, or `UNSET` to leave unchanged.
        started_at: Optional start timestamp (or `None`), or `UNSET` to leave unchanged.
        horizon_end_utc: Optional schedule horizon end timestamp (or `None`), or `UNSET` to leave unchanged.
        sticky_message_id: Optional sticky message ID (or `None`), or `UNSET` to leave unchanged.
        touch_party: Whether to also update `parties.updated_at`.

    Returns:
        `None`.
    """
    rotation_values: dict[str, object] = {"updated_at": curr_time}
    if not isinstance(status, UnsetType):
        rotation_values["status"] = status
    if not isinstance(started_at, UnsetType):
        rotation_values["started_at"] = started_at
    if not isinstance(horizon_end_utc, UnsetType):
        rotation_values["horizon_end_utc"] = horizon_end_utc
    if not isinstance(sticky_message_id, UnsetType):
        rotation_values["sticky_message_id"] = sticky_message_id

    await session.execute(
        update(Rotation)
        .where(Rotation.id == rotation_id)
        .values(**rotation_values)
        .execution_options(synchronize_session=False)
    )
    if touch_party:
        await session.execute(
            update(Party)
            .where(Party.id == rotation_id)
            .values(updated_at=curr_time)
            .execution_options(synchronize_session=False)
        )
