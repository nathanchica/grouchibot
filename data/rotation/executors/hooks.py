from datetime import datetime
from uuid import UUID

from sqlalchemy import ColumnElement, false, func, select, true, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from data.party.constants import PartyMembershipType
from data.party.models import PartyMember
from data.rotation.models import Rotation, RotationShift
from data.rotation.types import GuildRotationMemberEntry, UserRotationRef


async def select_user_rotations(
    *,
    session: AsyncSession,
    user_id: int,
    curr_time: datetime,
    server_id: int | None = None,
) -> list[UserRotationRef]:
    """Selects rotations where `user_id` is a permanent roster member or holds an active/future shift.

    Args:
        session: Active SQLAlchemy async session.
        user_id: Target user Discord snowflake ID.
        curr_time: Current UTC cutoff used to include shifts with `end_utc > curr_time`.
        server_id: Optional Discord server snowflake ID to restrict the scan to one guild.

    Returns:
        List of `UserRotationRef` entries ordered by `server_id` ascending, `started_at` ascending
        (nulls last), and `rotation_id` ascending.
    """
    # Phase 1: Match rotations where the user is on the permanent rotation roster.
    roster_branch = select(
        PartyMember.party_id.label("rotation_id"),
        true().label("is_roster_member"),
        false().label("has_active_or_future_shift"),
    ).where(
        PartyMember.user_id == user_id,
        PartyMember.membership_type == PartyMembershipType.PERMANENT,
    )

    # Phase 2: Match rotations where the user currently holds an active or upcoming shift.
    shift_filters: list[ColumnElement[bool]] = [
        RotationShift.user_id == user_id,
        RotationShift.end_utc > curr_time,
    ]
    if server_id is not None:
        shift_filters.append(RotationShift.server_id == server_id)

    shift_branch = select(
        RotationShift.rotation_id.label("rotation_id"),
        false().label("is_roster_member"),
        true().label("has_active_or_future_shift"),
    ).where(*shift_filters)

    # Phase 3: Combine both match sets and aggregate membership/shift flags per rotation.
    # Joining Rotation guarantees party_kind = 'rotation' and matching server_id via fk_rotations_party_server_kind.
    matched = union_all(roster_branch, shift_branch).subquery("matched_user_rotations")
    statement = select(
        Rotation.server_id,
        Rotation.id.label("rotation_id"),
        Rotation.status,
        Rotation.started_at,
        func.bool_or(matched.c.is_roster_member).label("is_roster_member"),
        func.bool_or(matched.c.has_active_or_future_shift).label("has_active_or_future_shift"),
    ).join(matched, matched.c.rotation_id == Rotation.id)
    if server_id is not None:
        statement = statement.where(Rotation.server_id == server_id)
    statement = statement.group_by(
        Rotation.server_id,
        Rotation.id,
        Rotation.status,
        Rotation.started_at,
    ).order_by(
        Rotation.server_id.asc(),
        Rotation.started_at.asc().nullslast(),
        Rotation.id.asc(),
    )
    rows = (await session.execute(statement)).all()
    return [
        UserRotationRef(
            server_id=int(row.server_id),
            rotation_id=row.rotation_id,
            status=row.status,
            started_at=row.started_at,
            is_roster_member=bool(row.is_roster_member),
            has_active_or_future_shift=bool(row.has_active_or_future_shift),
        )
        for row in rows
    ]


async def select_guild_rotation_roster_members(
    *,
    session: AsyncSession,
    server_id: int,
) -> list[GuildRotationMemberEntry]:
    """Selects all permanent rotation roster member entries for `server_id`.

    Args:
        session: Active SQLAlchemy async session.
        server_id: Normalized Discord server snowflake ID.

    Returns:
        List of `GuildRotationMemberEntry` rows ordered by `started_at` ascending (nulls last),
        `rotation_id` ascending, and `user_id` ascending.
    """
    statement = (
        select(
            Rotation.id.label("rotation_id"),
            Rotation.status,
            Rotation.started_at,
            PartyMember.user_id,
        )
        .join(PartyMember, PartyMember.party_id == Rotation.id)
        .where(
            Rotation.server_id == server_id,
            PartyMember.membership_type == PartyMembershipType.PERMANENT,
        )
        .order_by(
            Rotation.started_at.asc().nullslast(),
            Rotation.id.asc(),
            PartyMember.user_id.asc(),
        )
    )
    rows = (await session.execute(statement)).all()
    return [
        GuildRotationMemberEntry(
            rotation_id=row.rotation_id,
            status=row.status,
            started_at=row.started_at,
            user_id=int(row.user_id),
        )
        for row in rows
    ]


async def select_rotation_scheduled_holder_ids(
    *,
    session: AsyncSession,
    rotation_id: UUID,
    curr_time: datetime,
) -> list[int]:
    """Selects distinct user IDs holding an active or upcoming shift in `rotation_id`.

    Args:
        session: Active SQLAlchemy async session.
        rotation_id: Normalized rotation UUID primary key.
        curr_time: Current UTC cutoff used to include shifts with `end_utc > curr_time`.

    Returns:
        Sorted list of distinct Discord user IDs holding shifts ending after `curr_time`.
    """
    statement = (
        select(RotationShift.user_id)
        .distinct()
        .where(
            RotationShift.rotation_id == rotation_id,
            RotationShift.end_utc > curr_time,
        )
        .order_by(RotationShift.user_id.asc())
    )
    result = await session.scalars(statement)
    return [int(user_id) for user_id in result.all()]
