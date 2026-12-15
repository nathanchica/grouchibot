from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import func, literal_column, select, update
from sqlalchemy.dialects.postgresql import aggregate_order_by
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from data.party.constants import PartyKind, PartyMembershipType
from data.party.models import Party, PartyLeader, PartyMember
from data.rotation.constants import RotationStatus
from data.rotation.models import (
    Rotation,
    RotationShift,
    RotationSlot,
    RotationSlotPriority,
    RotationTeam,
)
from data.rotation.types import CachedChannelBinding, RotationSlotSummary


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


def _team_seeded_slot_count_subquery() -> object:
    """Counts pre-start seeded slots belonging to the correlated team."""
    return (
        select(func.count())
        .select_from(RotationSlot)
        .where(
            RotationSlot.team_id == RotationTeam.id,
            RotationSlot.seeded_user_id.is_not(None),
        )
        .correlate(RotationTeam)
        .scalar_subquery()
    )


def _team_active_slot_count_subquery(*, curr_time: datetime) -> object:
    """Counts slots on the correlated team that have an active shift covering `curr_time`."""
    return (
        select(func.count(func.distinct(RotationShift.slot_id)))
        .select_from(RotationShift)
        .join(RotationSlot, RotationSlot.id == RotationShift.slot_id)
        .where(
            RotationSlot.team_id == RotationTeam.id,
            RotationShift.start_utc <= curr_time,
            RotationShift.end_utc > curr_time,
        )
        .correlate(RotationTeam)
        .scalar_subquery()
    )


def _slot_priority_count_subquery() -> object:
    """Counts priority members configured on the correlated slot."""
    return (
        select(func.count())
        .select_from(RotationSlotPriority)
        .where(RotationSlotPriority.slot_id == RotationSlot.id)
        .correlate(RotationSlot)
        .scalar_subquery()
    )


def _row_to_slot_summary(row: Any) -> RotationSlotSummary:
    """Maps a `RotationSlot` summary query row into a `RotationSlotSummary` dataclass."""
    active_user_id = getattr(row, "active_user_id", None)
    active_checkin_status = getattr(row, "active_checkin_status", None)
    return RotationSlotSummary(
        slot_id=row.id,
        team_id=row.team_id,
        name=row.name,
        sort_order=int(row.sort_order),
        seeded_user_id=int(row.seeded_user_id) if row.seeded_user_id is not None else None,
        seeded_duration_seconds=(int(row.seeded_duration_seconds) if row.seeded_duration_seconds is not None else None),
        priority_count=int(getattr(row, "priority_count", 0) or 0),
        active_user_id=int(active_user_id) if active_user_id is not None else None,
        active_checkin_status=active_checkin_status if active_user_id is not None else None,
    )


def _slot_summary_columns(
    *,
    include_active: bool,
    as_of_utc: datetime | None,
) -> list[Any]:
    """Builds the shared column list for slot summary queries with optional active shift fields."""
    columns: list[Any] = [
        RotationSlot.id,
        RotationSlot.team_id,
        RotationSlot.name,
        RotationSlot.sort_order,
        RotationSlot.seeded_user_id,
        RotationSlot.seeded_duration_seconds,
        _slot_priority_count_subquery().label("priority_count"),
    ]
    if include_active and as_of_utc is not None:
        columns.extend(
            (
                RotationShift.user_id.label("active_user_id"),
                RotationShift.checkin_status.label("active_checkin_status"),
            )
        )
    else:
        columns.extend(
            (
                literal_column("NULL").label("active_user_id"),
                literal_column("NULL").label("active_checkin_status"),
            )
        )
    return columns


def _apply_active_shift_outerjoin(
    *,
    statement: Any,
    include_active: bool,
    as_of_utc: datetime | None,
) -> Any:
    """Attaches the active shift outer join when running-state shift holders are requested."""
    if not (include_active and as_of_utc is not None):
        return statement
    return statement.outerjoin(
        RotationShift,
        (RotationShift.slot_id == RotationSlot.id)
        & (RotationShift.start_utc <= as_of_utc)
        & (RotationShift.end_utc > as_of_utc),
    )


async def _select_rotation_slot_summaries(
    *,
    session: AsyncSession,
    rotation_id: UUID,
    team_id: UUID | None = None,
    include_active: bool = False,
    as_of_utc: datetime | None = None,
) -> list[RotationSlotSummary]:
    """Selects ordered `RotationSlotSummary` rows for a rotation or a single team."""
    predicates: list[object] = [RotationSlot.rotation_id == rotation_id]
    if team_id is not None:
        predicates.append(RotationSlot.team_id == team_id)

    columns = _slot_summary_columns(include_active=include_active, as_of_utc=as_of_utc)
    statement = select(*columns).join(RotationTeam, RotationTeam.id == RotationSlot.team_id)
    statement = _apply_active_shift_outerjoin(
        statement=statement,
        include_active=include_active,
        as_of_utc=as_of_utc,
    )
    statement = statement.where(*predicates).order_by(
        RotationTeam.sort_order.asc(),
        RotationTeam.id.asc(),
        RotationSlot.sort_order.asc(),
        RotationSlot.id.asc(),
    )
    rows = (await session.execute(statement)).all()
    return [_row_to_slot_summary(row) for row in rows]


async def _select_rotation_team_slots_checked(
    *,
    session: AsyncSession,
    rotation_id: UUID,
    team_id: UUID,
    include_active: bool = False,
    as_of_utc: datetime | None = None,
) -> tuple[bool, list[RotationSlotSummary]]:
    """Checks team existence and loads ordered slots in one statement (`(team_exists, slots)`)."""
    columns = _slot_summary_columns(include_active=include_active, as_of_utc=as_of_utc)
    # Outer-join from RotationTeam so a deleted team returns 0 rows while a 0-slot team returns 1 row.
    statement = select(RotationTeam.id.label("team_row_id"), *columns).outerjoin(
        RotationSlot,
        (RotationSlot.team_id == RotationTeam.id) & (RotationSlot.rotation_id == rotation_id),
    )
    statement = _apply_active_shift_outerjoin(
        statement=statement,
        include_active=include_active,
        as_of_utc=as_of_utc,
    )
    statement = statement.where(
        RotationTeam.rotation_id == rotation_id,
        RotationTeam.id == team_id,
    ).order_by(
        RotationSlot.sort_order.asc(),
        RotationSlot.id.asc(),
    )
    rows = (await session.execute(statement)).all()
    if not rows:
        return False, []
    return True, [_row_to_slot_summary(row) for row in rows if row.id is not None]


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
