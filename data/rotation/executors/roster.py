from collections.abc import Sequence
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import case, delete, func, insert, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from data.common.validators import ensure_utc_datetime
from data.party.constants import PartyMembershipType
from data.party.models import PartyLeader, PartyMember
from data.rotation.constants import RotationCheckinStatus, RotationFillStatus
from data.rotation.models import RotationFillRequest, RotationShift, RotationSlot, RotationSlotPriority
from data.rotation.types import VacatedRotationShift


def _build_vacated_rotation_shift(
    *,
    row: Any,
    vacated_start_utc: datetime,
    was_active: bool,
) -> VacatedRotationShift:
    """Builds a `VacatedRotationShift` DTO from a selected shift projection row."""
    return VacatedRotationShift(
        shift_id=row.id,
        slot_id=row.slot_id,
        user_id=int(row.user_id),
        original_start_utc=row.start_utc,
        original_end_utc=row.end_utc,
        vacated_start_utc=vacated_start_utc,
        vacated_end_utc=row.end_utc,
        was_active=was_active,
        checkin_status=row.checkin_status,
        checkin_message_id=(int(row.checkin_message_id) if row.checkin_message_id is not None else None),
    )


async def count_rotation_members(
    *,
    session: AsyncSession,
    rotation_id: UUID,
) -> int:
    """Counts permanent roster member rows for `rotation_id`.

    Args:
        session: Active SQLAlchemy async session.
        rotation_id: Normalized rotation UUID primary key.

    Returns:
        Number of `PartyMember` rows belonging to `rotation_id`.
    """
    statement = (
        select(func.count())
        .select_from(PartyMember)
        .where(
            PartyMember.party_id == rotation_id,
            PartyMember.membership_type == PartyMembershipType.PERMANENT,
        )
    )
    count = await session.scalar(statement)
    return int(count or 0)


async def select_rotation_members_page(
    *,
    session: AsyncSession,
    rotation_id: UUID,
    offset: int,
    limit: int,
    leaders_first: bool = True,
) -> list[PartyMember]:
    """Selects one paginated slice of `PartyMember` rows for `rotation_id`.

    Args:
        session: Active SQLAlchemy async session.
        rotation_id: Normalized rotation UUID primary key.
        offset: Zero-based SQL row offset.
        limit: Maximum number of rows to return.
        leaders_first: Whether to sort rotation leaders before non-leader roster members.

    Returns:
        List of `PartyMember` rows ordered by leadership (when enabled), `joined_at`, and `user_id`.
    """
    if limit <= 0:
        return []
    statement = (
        select(PartyMember)
        .where(
            PartyMember.party_id == rotation_id,
            PartyMember.membership_type == PartyMembershipType.PERMANENT,
        )
        .execution_options(populate_existing=True)
    )
    if leaders_first:
        statement = statement.outerjoin(
            PartyLeader,
            (PartyLeader.party_id == PartyMember.party_id) & (PartyLeader.user_id == PartyMember.user_id),
        ).order_by(
            case((PartyLeader.user_id.is_not(None), 0), else_=1).asc(),
            PartyMember.joined_at.asc(),
            PartyMember.user_id.asc(),
        )
    else:
        statement = statement.order_by(PartyMember.joined_at.asc(), PartyMember.user_id.asc())
    statement = statement.offset(offset).limit(limit)
    result = await session.scalars(statement)
    return list(result.all())


async def insert_rotation_member_rows(
    *,
    session: AsyncSession,
    members: Sequence[PartyMember],
) -> None:
    """Inserts one or more permanent `PartyMember` rows for a rotation inside an active transaction.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        members: Sequence of `PartyMember` ORM instances to insert.

    Returns:
        `None`.
    """
    if not members:
        return None
    rows = [
        {
            "party_id": member.party_id,
            "user_id": member.user_id,
            "membership_type": PartyMembershipType.PERMANENT,
            "bio": None,
            "joined_at": member.joined_at if member.joined_at is not None else func.now(),
            "expires_at": None,
        }
        for member in members
    ]
    statement = pg_insert(PartyMember).values(rows)
    statement = statement.on_conflict_do_update(
        index_elements=[PartyMember.party_id, PartyMember.user_id],
        set_={
            "membership_type": statement.excluded.membership_type,
            "bio": statement.excluded.bio,
            "joined_at": statement.excluded.joined_at,
            "expires_at": statement.excluded.expires_at,
        },
    )
    await session.execute(statement)


async def delete_rotation_member_row(
    *,
    session: AsyncSession,
    rotation_id: UUID,
    user_id: int,
) -> bool:
    """Deletes a single `party_members` row for `(rotation_id, user_id)`.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        rotation_id: Normalized rotation UUID primary key.
        user_id: Normalized target user Discord snowflake ID.

    Returns:
        `True` if the member row was deleted, otherwise `False`.
    """
    statement = (
        delete(PartyMember)
        .where(PartyMember.party_id == rotation_id, PartyMember.user_id == user_id)
        .execution_options(synchronize_session=False)
    )
    result = await session.execute(statement)
    return int(result.rowcount or 0) > 0


async def delete_rotation_slot_priorities_for_user(
    *,
    session: AsyncSession,
    rotation_id: UUID,
    user_id: int,
) -> int:
    """Deletes all `rotation_slot_priorities` rows for `user_id` across every slot in `rotation_id`.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        rotation_id: Normalized rotation UUID primary key.
        user_id: Normalized target user Discord snowflake ID.

    Returns:
        Number of priority rows deleted.
    """
    rotation_slot_ids = select(RotationSlot.id).where(RotationSlot.rotation_id == rotation_id)
    statement = (
        delete(RotationSlotPriority)
        .where(
            RotationSlotPriority.user_id == user_id,
            RotationSlotPriority.slot_id.in_(rotation_slot_ids),
        )
        .execution_options(synchronize_session=False)
    )
    result = await session.execute(statement)
    return int(result.rowcount or 0)


async def clear_rotation_slot_seeds_for_user(
    *,
    session: AsyncSession,
    rotation_id: UUID,
    user_id: int,
    curr_time: datetime,
) -> list[UUID]:
    """Clears pre-start `seeded_user_id` and `seeded_duration_seconds` referencing `user_id` in `rotation_id`.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        rotation_id: Normalized rotation UUID primary key.
        user_id: Normalized target user Discord snowflake ID.
        curr_time: Current UTC timestamp written to `rotation_slots.updated_at`.

    Returns:
        List of `RotationSlot.id` UUIDs whose seed was cleared.
    """
    statement = (
        update(RotationSlot)
        .where(
            RotationSlot.rotation_id == rotation_id,
            RotationSlot.seeded_user_id == user_id,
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


async def vacate_rotation_shifts_for_users(
    *,
    session: AsyncSession,
    rotation_id: UUID,
    user_ids: Sequence[int],
    curr_time: datetime,
) -> list[VacatedRotationShift]:
    """Truncates active shifts at `curr_time`, deletes upcoming shifts, and cancels linked active fill requests.

    Completed historical shifts (`end_utc <= curr_time`) are left untouched.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        rotation_id: Normalized rotation UUID primary key.
        user_ids: Sequence of target user Discord snowflake IDs (deduplicated).
        curr_time: Current UTC cutoff timestamp for truncating active shifts and deleting future ones.

    Returns:
        List of `VacatedRotationShift` summaries ordered by `vacated_start_utc`, `slot_id`, and `shift_id`.
    """
    unique_user_ids = list(dict.fromkeys(user_ids))
    if not unique_user_ids:
        return []
    resolved_curr_time = ensure_utc_datetime(curr_time)

    # Phase 1: Fetch all active and upcoming shifts for the target users.
    shifts_statement = (
        select(
            RotationShift.id,
            RotationShift.slot_id,
            RotationShift.user_id,
            RotationShift.start_utc,
            RotationShift.end_utc,
            RotationShift.checkin_status,
            RotationShift.checkin_message_id,
        )
        .where(
            RotationShift.rotation_id == rotation_id,
            RotationShift.user_id.in_(unique_user_ids),
            RotationShift.end_utc > resolved_curr_time,
        )
        .order_by(RotationShift.start_utc.asc(), RotationShift.id.asc())
    )
    shift_rows = (await session.execute(shifts_statement)).all()
    if not shift_rows:
        return []

    active_rows = [row for row in shift_rows if ensure_utc_datetime(row.start_utc) < resolved_curr_time]
    future_rows = [row for row in shift_rows if ensure_utc_datetime(row.start_utc) >= resolved_curr_time]
    affected_ids = [row.id for row in shift_rows]

    # Phase 2: Cancel active fill requests before updating/deleting shifts so ON DELETE SET NULL(shift_id)
    # cannot orphan a future shift's request and active shifts do not keep stale gap_end_utc prompts.
    await session.execute(
        update(RotationFillRequest)
        .where(
            RotationFillRequest.shift_id.in_(affected_ids),
            RotationFillRequest.status == RotationFillStatus.ACTIVE,
        )
        .values(
            status=RotationFillStatus.CANCELLED,
            shift_id=None,
            next_escalation_at=None,
            updated_at=resolved_curr_time,
        )
        .execution_options(synchronize_session=False)
    )

    # Phase 3: Truncate active shifts at resolved_curr_time and reset checkin_status so they leave partial wake indexes.
    vacated: list[VacatedRotationShift] = []
    if active_rows:
        active_ids = [row.id for row in active_rows]
        await session.execute(
            update(RotationShift)
            .where(RotationShift.id.in_(active_ids))
            .values(
                end_utc=resolved_curr_time,
                checkin_status=RotationCheckinStatus.NOT_REQUIRED,
                updated_at=resolved_curr_time,
            )
            .execution_options(synchronize_session=False)
        )
        for row in active_rows:
            vacated.append(
                _build_vacated_rotation_shift(
                    row=row,
                    vacated_start_utc=resolved_curr_time,
                    was_active=True,
                )
            )

    # Phase 4: Delete upcoming shifts.
    if future_rows:
        future_ids = [row.id for row in future_rows]
        await session.execute(
            delete(RotationShift).where(RotationShift.id.in_(future_ids)).execution_options(synchronize_session=False)
        )
        for row in future_rows:
            vacated.append(
                _build_vacated_rotation_shift(
                    row=row,
                    vacated_start_utc=row.start_utc,
                    was_active=False,
                )
            )

    # Phase 5: Return summaries in deterministic (vacated_start_utc, slot_id, shift_id) order.
    vacated.sort(key=lambda item: (item.vacated_start_utc, item.slot_id, item.shift_id))
    return vacated


async def vacate_rotation_shifts_for_user(
    *,
    session: AsyncSession,
    rotation_id: UUID,
    user_id: int,
    curr_time: datetime,
) -> list[VacatedRotationShift]:
    """Truncates active shifts at `curr_time`, deletes upcoming shifts, and cancels linked active fill requests.

    Completed historical shifts (`end_utc <= curr_time`) are left untouched.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        rotation_id: Normalized rotation UUID primary key.
        user_id: Normalized target user Discord snowflake ID.
        curr_time: Current UTC cutoff timestamp for truncating active shifts and deleting future ones.

    Returns:
        List of `VacatedRotationShift` summaries ordered by `vacated_start_utc`, `slot_id`, and `shift_id`.
    """
    return await vacate_rotation_shifts_for_users(
        session=session,
        rotation_id=rotation_id,
        user_ids=(user_id,),
        curr_time=curr_time,
    )


async def insert_rotation_leader_rows(
    *,
    session: AsyncSession,
    leaders: Sequence[PartyLeader],
) -> None:
    """Inserts one or more `PartyLeader` rows for a rotation inside an active transaction.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        leaders: Sequence of `PartyLeader` ORM instances to insert.

    Returns:
        `None`.
    """
    if not leaders:
        return None
    rows = [
        {
            "party_id": leader.party_id,
            "user_id": leader.user_id,
            "promoted_at": leader.promoted_at if leader.promoted_at is not None else func.now(),
        }
        for leader in leaders
    ]
    await session.execute(insert(PartyLeader).values(rows))


async def delete_rotation_leader_rows(
    *,
    session: AsyncSession,
    rotation_id: UUID,
    user_ids: Sequence[int],
) -> list[int]:
    """Deletes `party_leaders` rows matching `(rotation_id, user_id)` for `user_ids`.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        rotation_id: Normalized rotation UUID primary key.
        user_ids: Sequence of target user IDs to remove from `party_leaders`.

    Returns:
        List of deleted leader user IDs in input order.
    """
    if not user_ids:
        return []
    unique_user_ids = list(dict.fromkeys(user_ids))
    statement = (
        delete(PartyLeader)
        .where(PartyLeader.party_id == rotation_id, PartyLeader.user_id.in_(unique_user_ids))
        .returning(PartyLeader.user_id)
        .execution_options(synchronize_session=False)
    )
    result = await session.execute(statement)
    deleted_set = {int(uid) for uid in result.scalars().all()}
    return [uid for uid in unique_user_ids if uid in deleted_set]
