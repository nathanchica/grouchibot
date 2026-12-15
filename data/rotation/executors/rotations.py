from datetime import datetime
from uuid import UUID

from sqlalchemy import delete, exists, func, literal, literal_column, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from data.common.types import UNSET, UnsetType
from data.common.validators import ensure_utc_datetime
from data.party.constants import PartyAccess, PartyKind, PartyMembershipType
from data.party.models import Party, PartyMember
from data.rotation.constants import MAX_TEAM_SLOTS, RotationStatus
from data.rotation.executors.common import (
    _rotation_eager_options,
    _rotation_leader_ids_subquery,
    _rotation_list_filters,
    _rotation_lookup_filters,
    _rotation_member_count_subquery,
    _rotation_slot_count_subquery,
    _rotation_team_count_subquery,
    _select_rotation_slot_summaries,
    _team_active_slot_count_subquery,
    _team_seeded_slot_count_subquery,
    _team_slot_count_subquery,
    lock_rotation_for_update,
)
from data.rotation.models import Rotation, RotationTeam
from data.rotation.types import (
    RotationListEntry,
    RotationSlotSummary,
    RotationSummary,
    RotationTeamSummary,
)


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


async def select_rotation_summary(
    *,
    session: AsyncSession,
    server_id: int,
    rotation_id: UUID | None = None,
    alias: str | None = None,
    channel_id: int | None = None,
    member_user_id: int | None = None,
    as_of_utc: datetime | None = None,
) -> RotationSummary | None:
    """Selects compact `RotationSummary` metadata, leaders, roster count, and ordered team summaries.

    Args:
        session: Active SQLAlchemy async session.
        server_id: Normalized server Discord snowflake ID.
        rotation_id: Normalized rotation UUID primary key.
        alias: Normalized lowercase rotation alias within `server_id`.
        channel_id: Bound Discord channel or thread ID within `server_id`.
        member_user_id: Optional user ID to check for active roster membership (`is_member`).
        as_of_utc: Optional UTC timestamp used to compute active shift holders when running.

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

    include_active = row.status is RotationStatus.RUNNING and as_of_utc is not None
    active_count_expr = (
        _team_active_slot_count_subquery(curr_time=as_of_utc).label("active_slot_count")
        if include_active and as_of_utc is not None
        else literal_column("0").label("active_slot_count")
    )
    teams_statement = (
        select(
            RotationTeam.id,
            RotationTeam.name,
            RotationTeam.sort_order,
            _team_slot_count_subquery().label("slot_count"),
            _team_seeded_slot_count_subquery().label("seeded_slot_count"),
            active_count_expr,
        )
        .where(RotationTeam.rotation_id == row.id)
        .order_by(RotationTeam.sort_order.asc(), RotationTeam.id.asc())
    )
    team_rows = (await session.execute(teams_statement)).all()

    total_slots = sum(int(team_row.slot_count or 0) for team_row in team_rows)
    slots_by_team: dict[UUID, list[RotationSlotSummary]] = {}
    # Only load inline slot rows when the entire rotation fits inside the inline display budget.
    if 0 < total_slots <= MAX_TEAM_SLOTS:
        slot_summaries = await _select_rotation_slot_summaries(
            session=session,
            rotation_id=row.id,
            include_active=include_active,
            as_of_utc=as_of_utc,
        )
        for slot_summary in slot_summaries:
            slots_by_team.setdefault(slot_summary.team_id, []).append(slot_summary)

    teams = tuple(
        RotationTeamSummary(
            team_id=team_row.id,
            name=team_row.name,
            sort_order=int(team_row.sort_order),
            slot_count=int(team_row.slot_count or 0),
            slots=tuple(slots_by_team.get(team_row.id, ())),
            seeded_slot_count=int(getattr(team_row, "seeded_slot_count", 0) or 0),
            active_slot_count=int(getattr(team_row, "active_slot_count", 0) or 0) if include_active else 0,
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
