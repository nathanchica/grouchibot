from collections.abc import Sequence
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import case, delete, exists, func, insert, literal, select, update
from sqlalchemy.dialects.postgresql import aggregate_order_by
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from data.common.types import UNSET, UnsetType
from data.common.validators import ensure_utc_datetime
from data.party.constants import PartyAccess, PartyKind, PartyMembershipType
from data.party.models import Party, PartyLeader, PartyMember
from data.rotation.constants import RotationCheckinStatus, RotationFillStatus, RotationStatus
from data.rotation.models import (
    Rotation,
    RotationFillRequest,
    RotationShift,
    RotationSlot,
    RotationSlotPriority,
    RotationTeam,
)
from data.rotation.types import (
    CachedChannelBinding,
    RotationListEntry,
    RotationSummary,
    RotationTeamSummary,
    VacatedRotationShift,
)


def _row_to_cached_channel_binding(row: Any) -> CachedChannelBinding:
    """Converts a database row from `parties` joined with `rotations` into a `CachedChannelBinding`."""
    return CachedChannelBinding(
        server_id=int(row.server_id),
        channel_id=int(row.channel_id),
        party_id=row.id,
        party_kind=row.party_kind,
        alias=row.alias,
        rotation_status=row.rotation_status,
    )


def _rotation_eager_options() -> tuple[Any, ...]:
    """Returns selectinload options for all lazy='raise' rotation relationships."""
    return (
        selectinload(Rotation.party).selectinload(Party.leaders),
        selectinload(Rotation.party).selectinload(Party.members),
        selectinload(Rotation.teams).selectinload(RotationTeam.slots).selectinload(RotationSlot.priorities),
    )


def _escape_like_prefix(*, prefix: str) -> str:
    """Escapes SQL LIKE wildcard characters so prefixes match literally."""
    return prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _rotation_lookup_filters(
    *,
    server_id: int | None,
    rotation_id: UUID | None,
    alias: str | None,
    channel_id: int | None,
) -> list[object]:
    """Builds SQLAlchemy WHERE predicates for looking up one rotation."""
    provided_count = sum(value is not None for value in (rotation_id, alias, channel_id))
    if provided_count == 0:
        raise ValueError("One of rotation_id, alias, or channel_id must be provided")
    if provided_count > 1:
        raise ValueError("Provide only one of rotation_id, alias, or channel_id")

    if rotation_id is not None:
        filters: list[object] = [Rotation.id == rotation_id]
        if server_id is not None:
            filters.append(Rotation.server_id == server_id)
        return filters

    if server_id is None:
        raise ValueError("server_id is required when looking up a rotation by alias or channel_id")

    if alias is not None:
        return [
            Party.server_id == server_id,
            Party.alias == alias,
            Party.party_kind == PartyKind.ROTATION,
        ]

    # Include the partial-index predicate so PostgreSQL can plan against uq_parties_server_channel_id.
    return [
        Party.server_id == server_id,
        Party.channel_id == channel_id,
        Party.channel_id.is_not(None),
        Party.party_kind == PartyKind.ROTATION,
    ]


def _rotation_list_filters(
    *,
    server_id: int,
    alias_prefix: str,
    status: RotationStatus | None,
) -> list[object]:
    """Builds SQLAlchemy WHERE predicates for listing rotations in a server."""
    filters: list[object] = [
        Rotation.server_id == server_id,
        Party.party_kind == PartyKind.ROTATION,
    ]
    if alias_prefix:
        escaped = _escape_like_prefix(prefix=alias_prefix)
        filters.append(Party.alias.like(f"{escaped}%", escape="\\"))
    if status is not None:
        filters.append(Rotation.status == status)
    return filters


def _rotation_member_count_subquery() -> object:
    """Counts permanent roster members belonging to the correlated rotation."""
    return (
        select(func.count())
        .select_from(PartyMember)
        .where(
            PartyMember.party_id == Rotation.id,
            PartyMember.membership_type == PartyMembershipType.PERMANENT,
        )
        .correlate(Rotation)
        .scalar_subquery()
    )


def _rotation_leader_ids_subquery() -> object:
    """Aggregates rotation leader user IDs in promotion order for the correlated rotation."""
    return (
        select(
            func.array_agg(
                aggregate_order_by(
                    PartyLeader.user_id,
                    PartyLeader.promoted_at.asc(),
                    PartyLeader.sort_order.asc(),
                    PartyLeader.user_id.asc(),
                )
            )
        )
        .where(PartyLeader.party_id == Rotation.id)
        .correlate(Rotation)
        .scalar_subquery()
    )


def _rotation_team_count_subquery() -> object:
    """Counts teams belonging to the correlated rotation."""
    return (
        select(func.count())
        .select_from(RotationTeam)
        .where(RotationTeam.rotation_id == Rotation.id)
        .correlate(Rotation)
        .scalar_subquery()
    )


def _rotation_slot_count_subquery() -> object:
    """Counts slots belonging to the correlated rotation across all its teams."""
    return (
        select(func.count())
        .select_from(RotationSlot)
        .where(RotationSlot.rotation_id == Rotation.id)
        .correlate(Rotation)
        .scalar_subquery()
    )


def _team_slot_count_subquery() -> object:
    """Counts slots belonging to the correlated team."""
    return (
        select(func.count())
        .select_from(RotationSlot)
        .where(RotationSlot.team_id == RotationTeam.id)
        .correlate(RotationTeam)
        .scalar_subquery()
    )


async def select_all_channel_bindings(*, session: AsyncSession) -> list[CachedChannelBinding]:
    """Selects all channel-bound parties and rotations across every server for startup preloading.

    Args:
        session: Active SQLAlchemy async session.

    Returns:
        List of `CachedChannelBinding` records ordered by `server_id` and `channel_id` ascending.
    """
    statement = (
        select(
            Party.server_id,
            Party.channel_id,
            Party.id,
            Party.party_kind,
            Party.alias,
            Rotation.status.label("rotation_status"),
        )
        .outerjoin(Rotation, Rotation.id == Party.id)
        .where(Party.channel_id.is_not(None))
        .order_by(Party.server_id.asc(), Party.channel_id.asc())
    )
    result = await session.execute(statement)
    return [_row_to_cached_channel_binding(row) for row in result.all()]


async def select_server_channel_bindings(
    *,
    session: AsyncSession,
    server_id: int,
) -> list[CachedChannelBinding]:
    """Selects all channel-bound parties and rotations for a single server.

    Args:
        session: Active SQLAlchemy async session.
        server_id: Normalized server Discord snowflake ID.

    Returns:
        List of `CachedChannelBinding` records for `server_id` ordered by `channel_id` ascending.
    """
    statement = (
        select(
            Party.server_id,
            Party.channel_id,
            Party.id,
            Party.party_kind,
            Party.alias,
            Rotation.status.label("rotation_status"),
        )
        .outerjoin(Rotation, Rotation.id == Party.id)
        .where(Party.server_id == server_id, Party.channel_id.is_not(None))
        .order_by(Party.channel_id.asc())
    )
    result = await session.execute(statement)
    return [_row_to_cached_channel_binding(row) for row in result.all()]


async def select_channel_binding_by_channel_id(
    *,
    session: AsyncSession,
    server_id: int,
    channel_id: int,
    exclude_party_id: UUID | None = None,
) -> CachedChannelBinding | None:
    """Selects the party or rotation currently bound to `(server_id, channel_id)`, if any.

    Args:
        session: Active SQLAlchemy async session.
        server_id: Normalized server Discord snowflake ID.
        channel_id: Normalized Discord channel or thread snowflake ID.
        exclude_party_id: Optional party or rotation UUID to exclude when checking for a conflict.

    Returns:
        A `CachedChannelBinding` for the owning party or rotation, or `None` if unbound.
    """
    filters: list[object] = [
        Party.server_id == server_id,
        Party.channel_id == channel_id,
        # Include the partial-index predicate so PostgreSQL can plan against uq_parties_server_channel_id.
        Party.channel_id.is_not(None),
    ]
    if exclude_party_id is not None:
        filters.append(Party.id != exclude_party_id)

    statement = (
        select(
            Party.server_id,
            Party.channel_id,
            Party.id,
            Party.party_kind,
            Party.alias,
            Rotation.status.label("rotation_status"),
        )
        .outerjoin(Rotation, Rotation.id == Party.id)
        .where(*filters)
    )
    row = (await session.execute(statement)).one_or_none()
    if row is None:
        return None
    return _row_to_cached_channel_binding(row)


async def select_rotation(
    *,
    session: AsyncSession,
    server_id: int | None = None,
    rotation_id: UUID | None = None,
    alias: str | None = None,
    channel_id: int | None = None,
) -> Rotation | None:
    """Selects a `Rotation` with its backing `Party`, leaders, members, teams, slots, and priorities loaded.

    Args:
        session: Active SQLAlchemy async session.
        server_id: Optional normalized server ID (required when `alias` or `channel_id` is provided).
        rotation_id: Normalized rotation UUID primary key.
        alias: Normalized lowercase rotation alias within `server_id`.
        channel_id: Bound Discord channel or thread ID within `server_id`.

    Returns:
        The matching `Rotation` with all relationships eager-loaded, or `None` if missing.
    """
    filters = _rotation_lookup_filters(
        server_id=server_id,
        rotation_id=rotation_id,
        alias=alias,
        channel_id=channel_id,
    )
    statement = (
        select(Rotation)
        .join(Party, Party.id == Rotation.id)
        .where(*filters)
        .options(*_rotation_eager_options())
        .execution_options(populate_existing=True)
    )
    return await session.scalar(statement)


async def resolve_rotation_id(
    *,
    session: AsyncSession,
    server_id: int,
    rotation_id: UUID | None = None,
    alias: str | None = None,
    channel_id: int | None = None,
) -> UUID | None:
    """Verifies a rotation exists in `server_id` and returns its UUID primary key.

    Args:
        session: Active SQLAlchemy async session.
        server_id: Normalized server Discord snowflake ID.
        rotation_id: Normalized rotation UUID primary key.
        alias: Normalized lowercase rotation alias within `server_id`.
        channel_id: Bound Discord channel or thread ID within `server_id`.

    Returns:
        The matching rotation `UUID`, or `None` if no matching rotation exists.
    """
    filters = _rotation_lookup_filters(
        server_id=server_id,
        rotation_id=rotation_id,
        alias=alias,
        channel_id=channel_id,
    )
    statement = select(Rotation.id).join(Party, Party.id == Rotation.id).where(*filters)
    return await session.scalar(statement)


async def select_rotation_summary(
    *,
    session: AsyncSession,
    server_id: int,
    rotation_id: UUID | None = None,
    alias: str | None = None,
    channel_id: int | None = None,
    member_user_id: int | None = None,
) -> RotationSummary | None:
    """Selects compact `RotationSummary` metadata, leaders, roster count, and ordered team summaries.

    Args:
        session: Active SQLAlchemy async session.
        server_id: Normalized server Discord snowflake ID.
        rotation_id: Normalized rotation UUID primary key.
        alias: Normalized lowercase rotation alias within `server_id`.
        channel_id: Bound Discord channel or thread ID within `server_id`.
        member_user_id: Optional user ID to check for active roster membership (`is_member`).

    Returns:
        A `RotationSummary`, or `None` if no matching rotation exists.
    """
    filters = _rotation_lookup_filters(
        server_id=server_id,
        rotation_id=rotation_id,
        alias=alias,
        channel_id=channel_id,
    )
    is_member_expr = (
        exists()
        .where(
            PartyMember.party_id == Rotation.id,
            PartyMember.user_id == member_user_id,
            PartyMember.membership_type == PartyMembershipType.PERMANENT,
        )
        .label("is_member")
        if member_user_id is not None
        else literal(False).label("is_member")
    )
    statement = (
        select(
            Rotation.id,
            Rotation.server_id,
            Party.name,
            Party.alias,
            Party.access,
            Party.description,
            Party.role_id,
            Party.channel_id,
            Rotation.status,
            Rotation.horizon_end_utc,
            Rotation.sticky_message_id,
            Rotation.started_at,
            _rotation_member_count_subquery().label("member_count"),
            _rotation_leader_ids_subquery().label("leader_ids"),
            is_member_expr,
        )
        .join(Party, Party.id == Rotation.id)
        .where(*filters)
    )
    row = (await session.execute(statement)).one_or_none()
    if row is None:
        return None

    teams_statement = (
        select(
            RotationTeam.id,
            RotationTeam.name,
            RotationTeam.sort_order,
            _team_slot_count_subquery().label("slot_count"),
        )
        .where(RotationTeam.rotation_id == row.id)
        .order_by(RotationTeam.sort_order.asc(), RotationTeam.id.asc())
    )
    team_rows = (await session.execute(teams_statement)).all()
    teams = tuple(
        RotationTeamSummary(
            team_id=team_row.id,
            name=team_row.name,
            sort_order=int(team_row.sort_order),
            slot_count=int(team_row.slot_count or 0),
        )
        for team_row in team_rows
    )
    return RotationSummary(
        rotation_id=row.id,
        server_id=int(row.server_id),
        name=row.name,
        alias=row.alias,
        access=row.access,
        description=row.description,
        role_id=int(row.role_id) if row.role_id is not None else None,
        channel_id=int(row.channel_id),
        status=row.status,
        horizon_end_utc=ensure_utc_datetime(row.horizon_end_utc) if row.horizon_end_utc is not None else None,
        sticky_message_id=int(row.sticky_message_id) if row.sticky_message_id is not None else None,
        started_at=ensure_utc_datetime(row.started_at) if row.started_at is not None else None,
        leader_ids=tuple(int(uid) for uid in (row.leader_ids or ())),
        member_count=int(row.member_count or 0),
        teams=teams,
        is_member=bool(row.is_member),
    )


async def count_rotations(
    *,
    session: AsyncSession,
    server_id: int,
    alias_prefix: str = "",
    status: RotationStatus | None = None,
) -> int:
    """Counts `rotations` rows in `server_id` matching optional alias prefix and status filters.

    Args:
        session: Active SQLAlchemy async session.
        server_id: Normalized server Discord snowflake ID.
        alias_prefix: Normalized lowercase prefix filter (`""` for no prefix filter).
        status: Optional `RotationStatus` filter (`None` includes all statuses).

    Returns:
        Total number of matching `Rotation` rows.
    """
    filters = _rotation_list_filters(
        server_id=server_id,
        alias_prefix=alias_prefix,
        status=status,
    )
    statement = select(func.count()).select_from(Rotation).join(Party, Party.id == Rotation.id).where(*filters)
    count = await session.scalar(statement)
    return int(count or 0)


async def select_rotations_page(
    *,
    session: AsyncSession,
    server_id: int,
    offset: int,
    limit: int,
    alias_prefix: str = "",
    status: RotationStatus | None = None,
) -> list[RotationListEntry]:
    """Selects one alphabetical (`alias` ascending) slice of `RotationListEntry` projections.

    Args:
        session: Active SQLAlchemy async session.
        server_id: Normalized server Discord snowflake ID.
        offset: Zero-based SQL row offset.
        limit: Maximum number of rows to return.
        alias_prefix: Normalized lowercase prefix filter (`""` for no prefix filter).
        status: Optional `RotationStatus` filter (`None` includes all statuses).

    Returns:
        List of `RotationListEntry` rows ordered by `alias` ascending.
    """
    if limit <= 0:
        return []
    filters = _rotation_list_filters(
        server_id=server_id,
        alias_prefix=alias_prefix,
        status=status,
    )
    statement = (
        select(
            Rotation.id,
            Rotation.server_id,
            Party.name,
            Party.alias,
            Party.access,
            Party.channel_id,
            Rotation.status,
            _rotation_team_count_subquery().label("team_count"),
            _rotation_slot_count_subquery().label("slot_count"),
            _rotation_member_count_subquery().label("member_count"),
            _rotation_leader_ids_subquery().label("leader_ids"),
        )
        .join(Party, Party.id == Rotation.id)
        .where(*filters)
        .order_by(Party.alias.asc())
        .offset(offset)
        .limit(limit)
    )
    result = await session.execute(statement)
    return [
        RotationListEntry(
            rotation_id=row.id,
            server_id=int(row.server_id),
            name=row.name,
            alias=row.alias,
            access=row.access,
            channel_id=int(row.channel_id),
            status=row.status,
            team_count=int(row.team_count or 0),
            slot_count=int(row.slot_count or 0),
            member_count=int(row.member_count or 0),
            leader_ids=tuple(int(uid) for uid in (row.leader_ids or ())),
        )
        for row in result.all()
    ]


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


async def lock_rotation_for_update(
    *,
    session: AsyncSession,
    rotation_id: UUID,
    server_id: int,
) -> Rotation | None:
    """Acquires `FOR UPDATE` row locks on both `parties` and `rotations` and loads child relationships.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        rotation_id: Normalized rotation UUID primary key.
        server_id: Normalized server Discord snowflake ID.

    Returns:
        The locked `Rotation` with all relationships loaded, or `None` if missing.
    """
    statement = (
        select(Rotation)
        .join(Party, Party.id == Rotation.id)
        .where(Rotation.id == rotation_id, Rotation.server_id == server_id)
        .with_for_update(of=[Party, Rotation])
        .options(*_rotation_eager_options())
        .execution_options(populate_existing=True)
    )
    return await session.scalar(statement)


async def insert_rotation(
    *,
    session: AsyncSession,
    rotation: Rotation,
) -> Rotation:
    """Inserts a new `Rotation` along with its backing `Party`, initial leader, and default team.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        rotation: Constructed `Rotation` ORM instance with `party` and initial `teams`.

    Returns:
        The persisted `Rotation` with all relationships loaded.
    """
    session.add(rotation)
    await session.flush()
    statement = (
        select(Rotation)
        .where(Rotation.id == rotation.id)
        .options(*_rotation_eager_options())
        .execution_options(populate_existing=True)
    )
    result = await session.execute(statement)
    return result.scalar_one()


async def update_rotation_party_row(
    *,
    session: AsyncSession,
    rotation_id: UUID,
    server_id: int,
    curr_time: datetime,
    name: str | UnsetType = UNSET,
    alias: str | UnsetType = UNSET,
    access: PartyAccess | UnsetType = UNSET,
    description: str | UnsetType | None = UNSET,
    role_id: int | UnsetType | None = UNSET,
    channel_id: int | UnsetType = UNSET,
) -> bool:
    """Applies partial column updates to a rotation's backing `parties` row and bumps `updated_at`.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        rotation_id: Normalized rotation UUID primary key.
        server_id: Normalized server Discord snowflake ID.
        curr_time: Current UTC timestamp written to `parties.updated_at`.
        name: Updated display name, or `UNSET` to leave unchanged.
        alias: Updated lowercase alias, or `UNSET` to leave unchanged.
        access: Updated `PartyAccess`, or `UNSET` to leave unchanged.
        description: Updated description, `None` to clear, or `UNSET` to leave unchanged.
        role_id: Updated Discord role ID, `None` to clear, or `UNSET` to leave unchanged.
        channel_id: Updated bound Discord channel or thread ID, or `UNSET` to leave unchanged.

    Returns:
        `True` if a matching rotation party row was updated, otherwise `False`.
    """
    update_values: dict[str, object] = {"updated_at": curr_time}
    for column_name, value in (
        ("name", name),
        ("alias", alias),
        ("access", access),
        ("description", description),
        ("role_id", role_id),
        ("channel_id", channel_id),
    ):
        if not isinstance(value, UnsetType):
            update_values[column_name] = value

    statement = (
        update(Party)
        .where(
            Party.id == rotation_id,
            Party.server_id == server_id,
            Party.party_kind == PartyKind.ROTATION,
        )
        .values(**update_values)
        .execution_options(synchronize_session=False)
    )
    result = await session.execute(statement)
    return int(result.rowcount or 0) > 0


async def touch_rotation_updated_at(
    *,
    session: AsyncSession,
    rotation_id: UUID,
    curr_time: datetime,
    touch_party: bool = True,
    clear_sticky_message_id: bool = False,
) -> None:
    """Updates `updated_at` on `rotations` (and optionally `parties`) after related mutations.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        rotation_id: Normalized rotation UUID primary key.
        curr_time: Current UTC timestamp written to `updated_at`.
        touch_party: Whether to also update `parties.updated_at`.
        clear_sticky_message_id: Whether to clear `rotations.sticky_message_id` to `NULL`.

    Returns:
        `None`.
    """
    rotation_values: dict[str, object] = {"updated_at": curr_time}
    if clear_sticky_message_id:
        rotation_values["sticky_message_id"] = None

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


async def delete_rotation_row(
    *,
    session: AsyncSession,
    rotation_id: UUID,
    server_id: int,
) -> Rotation | None:
    """Deletes a rotation's backing `parties` row (cascading to `rotations` and children) and returns its snapshot.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        rotation_id: Normalized rotation UUID primary key.
        server_id: Normalized server Discord snowflake ID.

    Returns:
        The pre-delete `Rotation` with all relationships loaded, or `None` if missing.
    """
    existing = await lock_rotation_for_update(
        session=session,
        rotation_id=rotation_id,
        server_id=server_id,
    )
    if existing is None:
        return None

    # Detach both ORM objects before the bulk DELETE so callers can read the returned snapshot safely.
    session.expunge(existing.party)
    session.expunge(existing)
    await session.execute(
        delete(Party)
        .where(
            Party.id == rotation_id,
            Party.server_id == server_id,
            Party.party_kind == PartyKind.ROTATION,
        )
        .execution_options(synchronize_session=False)
    )
    return existing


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
            RotationShift.user_id == user_id,
            RotationShift.end_utc > curr_time,
        )
        .order_by(RotationShift.start_utc.asc(), RotationShift.id.asc())
    )
    shift_rows = (await session.execute(shifts_statement)).all()
    if not shift_rows:
        return []

    active_rows = [row for row in shift_rows if ensure_utc_datetime(row.start_utc) < curr_time]
    future_rows = [row for row in shift_rows if ensure_utc_datetime(row.start_utc) >= curr_time]
    affected_ids = [row.id for row in shift_rows]

    # Cancel active fill requests before updating/deleting shifts so ON DELETE SET NULL(shift_id)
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
            updated_at=curr_time,
        )
        .execution_options(synchronize_session=False)
    )

    vacated: list[VacatedRotationShift] = []
    if active_rows:
        active_ids = [row.id for row in active_rows]
        # Reset checkin_status to not_required so truncated historical shifts drop out of partial wake indexes.
        await session.execute(
            update(RotationShift)
            .where(RotationShift.id.in_(active_ids))
            .values(
                end_utc=curr_time,
                checkin_status=RotationCheckinStatus.NOT_REQUIRED,
                updated_at=curr_time,
            )
            .execution_options(synchronize_session=False)
        )
        for row in active_rows:
            vacated.append(
                VacatedRotationShift(
                    shift_id=row.id,
                    slot_id=row.slot_id,
                    user_id=int(row.user_id),
                    original_start_utc=row.start_utc,
                    original_end_utc=row.end_utc,
                    vacated_start_utc=curr_time,
                    vacated_end_utc=row.end_utc,
                    was_active=True,
                    checkin_status=row.checkin_status,
                    checkin_message_id=(int(row.checkin_message_id) if row.checkin_message_id is not None else None),
                )
            )

    if future_rows:
        future_ids = [row.id for row in future_rows]
        await session.execute(
            delete(RotationShift).where(RotationShift.id.in_(future_ids)).execution_options(synchronize_session=False)
        )
        for row in future_rows:
            vacated.append(
                VacatedRotationShift(
                    shift_id=row.id,
                    slot_id=row.slot_id,
                    user_id=int(row.user_id),
                    original_start_utc=row.start_utc,
                    original_end_utc=row.end_utc,
                    vacated_start_utc=row.start_utc,
                    vacated_end_utc=row.end_utc,
                    was_active=False,
                    checkin_status=row.checkin_status,
                    checkin_message_id=(int(row.checkin_message_id) if row.checkin_message_id is not None else None),
                )
            )

    vacated.sort(key=lambda item: (item.vacated_start_utc, item.slot_id, item.shift_id))
    return vacated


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
