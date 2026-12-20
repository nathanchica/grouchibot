from collections.abc import Sequence
from datetime import datetime
from typing import Any, cast
from uuid import UUID

from sqlalchemy import ColumnElement, ScalarSelect, case, delete, exists, func, insert, or_, select, update
from sqlalchemy.dialects.postgresql import aggregate_order_by
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from data.common.validators import ensure_utc_datetime
from data.party.constants import PartyAccess, PartyCategory, PartyKind, PartyMembershipType
from data.party.models import Party, PartyLeader, PartyMember
from data.party.types import ExpiredPartyMembers, PartyListEntry, PartyRoleSnapshot, PartySummary
from utils.types import UNSET, UnsetType


def _active_member_predicate(*, curr_time: datetime) -> ColumnElement[bool]:
    return or_(PartyMember.expires_at.is_(None), PartyMember.expires_at > curr_time)


def _escape_like_prefix(*, prefix: str) -> str:
    return prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _party_lookup_filters(
    *,
    server_id: int | None,
    party_id: UUID | None,
    alias: str | None,
) -> list[ColumnElement[bool]]:
    if party_id is not None:
        filters: list[ColumnElement[bool]] = [Party.id == party_id]
        if server_id is not None:
            filters.append(Party.server_id == server_id)
        return filters
    if alias is not None:
        if server_id is None:
            raise ValueError("server_id is required when looking up a party by alias")
        return [Party.server_id == server_id, Party.alias == alias]
    raise ValueError("Either party_id or alias must be provided")


def _party_list_filters(
    *,
    server_id: int,
    curr_time: datetime,
    categories: Sequence[PartyCategory] | None,
    alias_prefix: str,
    exclude_alias: str | None,
    member_user_id: int | None,
    leader_user_id: int | None,
    party_kind: PartyKind | None = PartyKind.STANDARD,
) -> list[ColumnElement[bool]]:
    filters: list[ColumnElement[bool]] = [Party.server_id == server_id]
    if party_kind is not None:
        filters.append(Party.party_kind == party_kind)
    if categories is not None:
        filters.append(Party.category.in_(list(dict.fromkeys(categories))))
    if alias_prefix:
        escaped = _escape_like_prefix(prefix=alias_prefix)
        filters.append(Party.alias.like(f"{escaped}%", escape="\\"))
    if exclude_alias is not None:
        filters.append(Party.alias != exclude_alias)

    relation_clauses: list[ColumnElement[bool]] = []
    if member_user_id is not None:
        relation_clauses.append(
            exists().where(
                PartyMember.party_id == Party.id,
                PartyMember.user_id == member_user_id,
                _active_member_predicate(curr_time=curr_time),
            )
        )
    if leader_user_id is not None:
        relation_clauses.append(
            exists().where(
                PartyLeader.party_id == Party.id,
                PartyLeader.user_id == leader_user_id,
            )
        )
    if len(relation_clauses) == 1:
        filters.append(relation_clauses[0])
    elif len(relation_clauses) > 1:
        filters.append(or_(*relation_clauses))
    return filters


def _active_member_count_subquery(*, curr_time: datetime) -> ScalarSelect[int]:
    return (
        select(func.count())
        .select_from(PartyMember)
        .where(
            PartyMember.party_id == Party.id,
            _active_member_predicate(curr_time=curr_time),
        )
        .correlate(Party)
        .scalar_subquery()
    )


def _ordered_leader_ids_subquery() -> ScalarSelect[list[int] | None]:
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
        .where(PartyLeader.party_id == Party.id)
        .correlate(Party)
        .scalar_subquery()
    )


async def select_party(
    *,
    session: AsyncSession,
    curr_time: datetime,
    server_id: int | None = None,
    party_id: UUID | None = None,
    alias: str | None = None,
    include_expired: bool = False,
) -> Party | None:
    """Selects a `Party` with ordered `leaders` and `members` loaded.

    Callers reloading inside a write session rely on `populate_existing=True` (or prior
    `session.expire_all()`) so already-loaded `leaders`/`members` collections are refreshed.

    Args:
        session: Active SQLAlchemy async session.
        curr_time: Current UTC timestamp used to filter expired members when `include_expired` is `False`.
        server_id: Optional normalized server ID (required when `alias` is provided).
        party_id: Normalized party UUID primary key (provide either `party_id` or `alias`).
        alias: Normalized lowercase party alias (used when `party_id` is `None`).
        include_expired: When `True`, include expired `PartyMember` rows; when `False`, require active rows.

    Returns:
        The matching `Party` with `leaders` and `members` loaded, or `None` if missing.
    """
    filters = _party_lookup_filters(server_id=server_id, party_id=party_id, alias=alias)
    members_loader = (
        selectinload(Party.members)
        if include_expired
        else selectinload(Party.members.and_(_active_member_predicate(curr_time=curr_time)))
    )
    statement = (
        select(Party)
        .where(*filters)
        .options(selectinload(Party.leaders), members_loader)
        .execution_options(populate_existing=True)
    )
    return await session.scalar(statement)


async def count_parties(
    *,
    session: AsyncSession,
    server_id: int,
    curr_time: datetime,
    categories: Sequence[PartyCategory] | None = None,
    alias_prefix: str = "",
    exclude_alias: str | None = None,
    member_user_id: int | None = None,
    leader_user_id: int | None = None,
    party_kind: PartyKind | None = PartyKind.STANDARD,
) -> int:
    """Counts `parties` rows matching server, category, alias, and membership/leadership filters.

    Args:
        session: Active SQLAlchemy async session.
        server_id: Normalized server Discord snowflake ID.
        curr_time: Current UTC timestamp used to filter active memberships.
        categories: Optional sequence of `PartyCategory` filters.
        alias_prefix: Normalized lowercase prefix filter (`""` for no prefix filter).
        exclude_alias: Optional lowercase alias to exclude.
        member_user_id: Optional user ID matching active members.
        leader_user_id: Optional user ID matching leaders (unioned with `member_user_id` if both).
        party_kind: Optional `PartyKind` filter (defaults to standard parties; `None` includes all kinds).

    Returns:
        Total number of matching `Party` rows.
    """
    if categories is not None and len(categories) == 0:
        return 0
    filters = _party_list_filters(
        server_id=server_id,
        curr_time=curr_time,
        categories=categories,
        alias_prefix=alias_prefix,
        exclude_alias=exclude_alias,
        member_user_id=member_user_id,
        leader_user_id=leader_user_id,
        party_kind=party_kind,
    )
    statement = select(func.count()).select_from(Party).where(*filters)
    count = await session.scalar(statement)
    return int(count or 0)


async def select_parties_page(
    *,
    session: AsyncSession,
    server_id: int,
    offset: int,
    limit: int,
    curr_time: datetime,
    categories: Sequence[PartyCategory] | None = None,
    alias_prefix: str = "",
    exclude_alias: str | None = None,
    member_user_id: int | None = None,
    leader_user_id: int | None = None,
    party_kind: PartyKind | None = PartyKind.STANDARD,
) -> list[PartyListEntry]:
    """Selects one alphabetical (`alias` ascending) slice of `PartyListEntry` projections.

    Args:
        session: Active SQLAlchemy async session.
        server_id: Normalized server Discord snowflake ID.
        offset: Zero-based SQL row offset.
        limit: Maximum number of rows to return.
        curr_time: Current UTC timestamp used to filter active members for counts and membership filters.
        categories: Optional sequence of `PartyCategory` filters.
        alias_prefix: Normalized lowercase prefix filter (`""` for no prefix filter).
        exclude_alias: Optional lowercase alias to exclude.
        member_user_id: Optional user ID matching active members.
        leader_user_id: Optional user ID matching leaders (unioned with `member_user_id` if both).
        party_kind: Optional `PartyKind` filter (defaults to standard parties; `None` includes all kinds).

    Returns:
        List of `PartyListEntry` rows ordered by `alias` ascending.
    """
    if (categories is not None and len(categories) == 0) or limit <= 0:
        return []
    filters = _party_list_filters(
        server_id=server_id,
        curr_time=curr_time,
        categories=categories,
        alias_prefix=alias_prefix,
        exclude_alias=exclude_alias,
        member_user_id=member_user_id,
        leader_user_id=leader_user_id,
        party_kind=party_kind,
    )
    statement = (
        select(
            Party.id,
            Party.server_id,
            Party.name,
            Party.alias,
            Party.category,
            Party.access,
            _active_member_count_subquery(curr_time=curr_time).label("member_count"),
            _ordered_leader_ids_subquery().label("leader_ids"),
        )
        .where(*filters)
        .order_by(Party.alias.asc())
        .offset(offset)
        .limit(limit)
    )
    result = await session.execute(statement)
    return [
        PartyListEntry(
            party_id=row.id,
            server_id=int(row.server_id),
            name=row.name,
            alias=row.alias,
            category=row.category,
            access=row.access,
            member_count=int(row.member_count or 0),
            leader_ids=tuple(int(uid) for uid in (row.leader_ids or ())),
        )
        for row in result.all()
    ]


async def select_party_summary(
    *,
    session: AsyncSession,
    server_id: int,
    curr_time: datetime,
    party_id: UUID | None = None,
    alias: str | None = None,
) -> PartySummary | None:
    """Selects compact `PartySummary` metadata, ordered `leader_ids`, and active member count.

    Args:
        session: Active SQLAlchemy async session.
        server_id: Normalized server Discord snowflake ID.
        curr_time: Current UTC timestamp used to count active (non-expired) members.
        party_id: Normalized party UUID primary key (provide either `party_id` or `alias`).
        alias: Normalized lowercase party alias (used when `party_id` is `None`).

    Returns:
        A `PartySummary`, or `None` if no matching party exists.
    """
    filters = _party_lookup_filters(server_id=server_id, party_id=party_id, alias=alias)
    statement = select(
        Party.id,
        Party.server_id,
        Party.name,
        Party.alias,
        Party.category,
        Party.access,
        Party.description,
        Party.role_id,
        Party.channel_id,
        Party.party_kind,
        _active_member_count_subquery(curr_time=curr_time).label("member_count"),
        _ordered_leader_ids_subquery().label("leader_ids"),
    ).where(*filters)
    row = (await session.execute(statement)).one_or_none()
    if row is None:
        return None
    return PartySummary(
        party_id=row.id,
        server_id=int(row.server_id),
        name=row.name,
        alias=row.alias,
        category=row.category,
        access=row.access,
        description=row.description,
        leader_ids=tuple(int(uid) for uid in (row.leader_ids or ())),
        member_count=int(row.member_count or 0),
        role_id=int(row.role_id) if row.role_id is not None else None,
        channel_id=int(row.channel_id) if row.channel_id is not None else None,
        party_kind=row.party_kind,
    )


async def resolve_party_id(
    *,
    session: AsyncSession,
    server_id: int,
    party_id: UUID | None = None,
    alias: str | None = None,
) -> UUID | None:
    """Verifies a party exists in `server_id` and returns its UUID primary key.

    Args:
        session: Active SQLAlchemy async session.
        server_id: Normalized server Discord snowflake ID.
        party_id: Normalized party UUID primary key (provide either `party_id` or `alias`).
        alias: Normalized lowercase party alias (used when `party_id` is `None`).

    Returns:
        The matching party `UUID`, or `None` if no matching party exists.
    """
    filters = _party_lookup_filters(server_id=server_id, party_id=party_id, alias=alias)
    statement = select(Party.id).where(*filters)
    return await session.scalar(statement)


async def select_party_alias_by_channel_id(
    *,
    session: AsyncSession,
    server_id: int,
    channel_id: int,
    exclude_party_id: UUID | None = None,
) -> str | None:
    """Selects the alias of a party currently holding `(server_id, channel_id)`, if any.

    Args:
        session: Active SQLAlchemy async session.
        server_id: Normalized server Discord snowflake ID.
        channel_id: Normalized Discord channel or thread snowflake ID.
        exclude_party_id: Optional party UUID to exclude when checking for a conflict.

    Returns:
        The owning party's lowercase alias, or `None` if no matching party holds `channel_id`.
    """
    filters: list[ColumnElement[bool]] = [
        Party.server_id == server_id,
        Party.channel_id == channel_id,
        # Include the partial-index predicate so PostgreSQL can plan against uq_parties_server_channel_id.
        Party.channel_id.is_not(None),
    ]
    if exclude_party_id is not None:
        filters.append(Party.id != exclude_party_id)
    statement = select(Party.alias).where(*filters)
    return await session.scalar(statement)


async def count_party_members(
    *,
    session: AsyncSession,
    party_id: UUID,
    curr_time: datetime,
    include_expired: bool = False,
) -> int:
    """Counts member rows for `party_id`, optionally including expired temporary members.

    Args:
        session: Active SQLAlchemy async session.
        party_id: Normalized party UUID primary key.
        curr_time: Current UTC timestamp used to filter expired members when `include_expired` is `False`.
        include_expired: When `True`, include expired rows; when `False`, count only active rows.

    Returns:
        Number of matching `PartyMember` rows.
    """
    statement = select(func.count()).select_from(PartyMember).where(PartyMember.party_id == party_id)
    if not include_expired:
        statement = statement.where(_active_member_predicate(curr_time=curr_time))
    count = await session.scalar(statement)
    return int(count or 0)


async def select_party_members_page(
    *,
    session: AsyncSession,
    party_id: UUID,
    offset: int,
    limit: int,
    curr_time: datetime,
    include_expired: bool = False,
    leaders_first: bool = True,
) -> list[PartyMember]:
    """Selects one paginated slice of `PartyMember` rows for `party_id`.

    Args:
        session: Active SQLAlchemy async session.
        party_id: Normalized party UUID primary key.
        offset: Zero-based SQL row offset.
        limit: Maximum number of rows to return.
        curr_time: Current UTC timestamp used to filter expired members when `include_expired` is `False`.
        include_expired: When `True`, include expired rows; when `False`, select only active rows.
        leaders_first: Whether to sort party leaders before non-leader members.

    Returns:
        List of `PartyMember` rows ordered by leadership (when enabled), `joined_at`, and `user_id`.
    """
    if limit <= 0:
        return []
    statement = select(PartyMember).where(PartyMember.party_id == party_id).execution_options(populate_existing=True)
    if not include_expired:
        statement = statement.where(_active_member_predicate(curr_time=curr_time))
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


async def select_party_role_snapshot(
    *,
    session: AsyncSession,
    party_id: UUID,
    server_id: int,
    curr_time: datetime,
    user_ids: Sequence[int] | None = None,
) -> PartyRoleSnapshot | None:
    """Selects a lightweight `PartyRoleSnapshot` for Discord role reconciliation.

    Args:
        session: Active SQLAlchemy async session.
        party_id: Normalized party UUID primary key.
        server_id: Normalized server Discord snowflake ID.
        curr_time: Current UTC timestamp used to filter active memberships.
        user_ids: Optional subset of user IDs to check for active membership.

    Returns:
        A `PartyRoleSnapshot`, or `None` if the party does not exist.
    """
    if not user_ids:
        statement = select(Party.alias, Party.role_id, Party.party_kind).where(
            Party.id == party_id, Party.server_id == server_id
        )
        row = (await session.execute(statement)).one_or_none()
        if row is None:
            return None
        return PartyRoleSnapshot(
            alias=row.alias,
            role_id=int(row.role_id) if row.role_id is not None else None,
            active_member_ids=frozenset(),
            party_kind=PartyKind(row.party_kind),
        )

    target_user_ids = list(dict.fromkeys(user_ids))
    active_members_subquery = (
        select(func.array_agg(PartyMember.user_id))
        .where(
            PartyMember.party_id == Party.id,
            PartyMember.user_id.in_(target_user_ids),
            _active_member_predicate(curr_time=curr_time),
        )
        .correlate(Party)
        .scalar_subquery()
    )
    statement = select(
        Party.alias,
        Party.role_id,
        Party.party_kind,
        active_members_subquery.label("active_member_ids"),
    ).where(Party.id == party_id, Party.server_id == server_id)
    row = (await session.execute(statement)).one_or_none()
    if row is None:
        return None
    return PartyRoleSnapshot(
        alias=row.alias,
        role_id=int(row.role_id) if row.role_id is not None else None,
        active_member_ids=frozenset(int(uid) for uid in (row.active_member_ids or ())),
        party_kind=PartyKind(row.party_kind),
    )


async def select_party_role_ids(
    *,
    session: AsyncSession,
    server_id: int,
    role_ids: Sequence[int] | None = None,
) -> list[int]:
    """Selects non-null `Party.role_id` values in `server_id`.

    Args:
        session: Active SQLAlchemy async session.
        server_id: Normalized server Discord snowflake ID.
        role_ids: Optional sequence of role IDs to filter against while preserving order.

    Returns:
        List of matching managed party role IDs.
    """
    if role_ids is not None:
        if not role_ids:
            return []
        ordered_role_ids = list(dict.fromkeys(role_ids))
        statement = select(Party.role_id).where(
            Party.server_id == server_id,
            Party.role_id.is_not(None),
            Party.role_id.in_(ordered_role_ids),
        )
        result = await session.scalars(statement)
        matched = {int(rid) for rid in result.all() if rid is not None}
        return [rid for rid in ordered_role_ids if rid in matched]

    statement = (
        select(Party.role_id)
        .where(Party.server_id == server_id, Party.role_id.is_not(None))
        .order_by(Party.role_id.asc())
    )
    result = await session.scalars(statement)
    return [int(rid) for rid in result.all() if rid is not None]


async def select_next_party_member_expiration(
    *,
    session: AsyncSession,
) -> datetime | None:
    """Selects the earliest non-null `PartyMember.expires_at` timestamp across all parties.

    Args:
        session: Active SQLAlchemy async session.

    Returns:
        Earliest UTC expiration `datetime`, or `None` when no temporary members exist.
    """
    statement = select(func.min(PartyMember.expires_at)).where(PartyMember.expires_at.is_not(None))
    result = await session.scalar(statement)
    return ensure_utc_datetime(result) if result is not None else None


async def lock_party_for_update(
    *,
    session: AsyncSession,
    party_id: UUID,
    server_id: int,
) -> Party | None:
    """Acquires a `FOR UPDATE` row lock on a party and loads its `leaders` and `members`.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        party_id: Normalized party UUID primary key.
        server_id: Normalized server Discord snowflake ID.

    Returns:
        The locked `Party` with `leaders` and `members` loaded, or `None` if missing.
    """
    statement = (
        select(Party)
        .where(Party.id == party_id, Party.server_id == server_id)
        .with_for_update()
        .options(selectinload(Party.leaders), selectinload(Party.members))
        .execution_options(populate_existing=True)
    )
    return await session.scalar(statement)


async def lock_parties_for_update(
    *,
    session: AsyncSession,
    server_id: int,
    party_ids: Sequence[UUID],
) -> dict[UUID, Party]:
    """Acquires deterministic `FOR UPDATE` row locks on multiple parties ordered by UUID.

    Must execute with explicit `ORDER BY parties.id FOR UPDATE` in SQL so concurrent
    transactions lock rows in deterministic UUID order and cannot deadlock.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        server_id: Normalized server Discord snowflake ID.
        party_ids: Sequence of party UUID primary keys to lock in sorted order.

    Returns:
        Mapping of `{party_id: locked_Party}` for all found parties.
    """
    if not party_ids:
        return {}
    sorted_party_ids = sorted(set(party_ids))
    statement = (
        select(Party)
        .where(Party.server_id == server_id, Party.id.in_(sorted_party_ids))
        .order_by(Party.id.asc())
        .with_for_update()
        .options(selectinload(Party.leaders), selectinload(Party.members))
        .execution_options(populate_existing=True)
    )
    result = await session.scalars(statement)
    return {party.id: party for party in result.all()}


async def insert_party(
    *,
    session: AsyncSession,
    party: Party,
) -> Party:
    """Inserts a new `Party` along with its initial `leaders` and `members`.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        party: Constructed `Party` ORM instance with initial `leaders` and `members`.

    Returns:
        The persisted `Party` with relationships loaded.
    """
    session.add(party)
    await session.flush()
    statement = (
        select(Party)
        .where(Party.id == party.id)
        .options(selectinload(Party.leaders), selectinload(Party.members))
        .execution_options(populate_existing=True)
    )
    result = await session.execute(statement)
    return result.scalar_one()


async def update_party_row(
    *,
    session: AsyncSession,
    party_id: UUID,
    server_id: int,
    curr_time: datetime,
    name: str | UnsetType = UNSET,
    alias: str | UnsetType = UNSET,
    category: PartyCategory | UnsetType = UNSET,
    access: PartyAccess | UnsetType = UNSET,
    description: str | UnsetType | None = UNSET,
    role_id: int | UnsetType | None = UNSET,
    channel_id: int | UnsetType | None = UNSET,
) -> Party | None:
    """Applies partial column updates to a `parties` row and bumps `updated_at`.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        party_id: Normalized party UUID primary key.
        server_id: Normalized server Discord snowflake ID.
        curr_time: Current UTC timestamp written to `updated_at`.
        name: Updated display name, or `UNSET` to leave unchanged.
        alias: Updated lowercase alias, or `UNSET` to leave unchanged.
        category: Updated `PartyCategory`, or `UNSET` to leave unchanged.
        access: Updated `PartyAccess`, or `UNSET` to leave unchanged.
        description: Updated description, `None` to clear, or `UNSET` to leave unchanged.
        role_id: Updated Discord role ID, `None` to clear, or `UNSET` to leave unchanged.
        channel_id: Updated Discord channel or thread ID, `None` to clear, or `UNSET` to leave unchanged.

    Returns:
        The updated `Party`, or `None` if no matching party exists.
    """
    update_values: dict[str, object] = {"updated_at": curr_time}
    for column_name, value in (
        ("name", name),
        ("alias", alias),
        ("category", category),
        ("access", access),
        ("description", description),
        ("role_id", role_id),
        ("channel_id", channel_id),
    ):
        if not isinstance(value, UnsetType):
            update_values[column_name] = value

    update_statement = (
        update(Party).where(Party.id == party_id, Party.server_id == server_id).values(**update_values).returning(Party)
    )
    statement = (
        select(Party)
        .from_statement(update_statement)
        .options(selectinload(Party.leaders), selectinload(Party.members))
        .execution_options(populate_existing=True)
    )
    return await session.scalar(statement)


async def delete_party_row(
    *,
    session: AsyncSession,
    party_id: UUID,
    server_id: int,
) -> Party | None:
    """Deletes a `parties` row (cascading to leaders/members) and returns the pre-delete snapshot.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        party_id: Normalized party UUID primary key.
        server_id: Normalized server Discord snowflake ID.

    Returns:
        The deleted `Party` with `leaders` and `members` loaded, or `None` if missing.
    """
    statement = (
        select(Party)
        .where(Party.id == party_id, Party.server_id == server_id)
        .with_for_update()
        .options(selectinload(Party.leaders), selectinload(Party.members))
        .execution_options(populate_existing=True)
    )
    existing = await session.scalar(statement)
    if existing is None:
        return None

    session.expunge(existing)
    await session.execute(
        delete(Party)
        .where(Party.id == party_id, Party.server_id == server_id)
        .execution_options(synchronize_session=False)
    )
    return existing


async def delete_expired_party_member_rows(
    *,
    session: AsyncSession,
    curr_time: datetime,
    server_id: int | None = None,
    party_id: UUID | None = None,
) -> tuple[ExpiredPartyMembers, ...]:
    """Deletes expired `party_members` rows (`expires_at <= curr_time`) and bumps affected parties' `updated_at`.

    Must lock affected `parties` rows in deterministic `ORDER BY parties.id FOR UPDATE` order
    before deleting from `party_members` and updating `parties.updated_at` so standalone cleanup
    cannot deadlock with `_run_locked_party_tx` or `lock_parties_for_update`. Must bind `curr_time`
    (never SQL `func.now()`) and avoid stale ORM identity-map conflicts when subsequent writes
    in the same session re-insert a pruned `(party_id, user_id)`.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        curr_time: Current UTC timestamp used as the expiration cutoff and written to `updated_at`.
        server_id: Optional server Discord snowflake ID filter.
        party_id: Optional party UUID primary key filter.

    Returns:
        Tuple of `ExpiredPartyMembers` grouped by affected party.
    """
    has_expired_member = exists(
        select(1).where(
            PartyMember.party_id == Party.id,
            PartyMember.expires_at.is_not(None),
            PartyMember.expires_at <= curr_time,
        )
    )
    lock_filters: list[ColumnElement[bool]] = [has_expired_member]
    if server_id is not None:
        lock_filters.append(Party.server_id == server_id)
    if party_id is not None:
        lock_filters.append(Party.id == party_id)

    lock_statement = (
        select(Party.id, Party.server_id, Party.alias, Party.role_id)
        .where(*lock_filters)
        .order_by(Party.id.asc())
        .with_for_update()
    )
    locked_rows = (await session.execute(lock_statement)).all()
    if not locked_rows:
        return ()

    locked_party_meta: dict[UUID, tuple[int, str, int | None]] = {
        row.id: (int(row.server_id), row.alias, int(row.role_id) if row.role_id is not None else None)
        for row in locked_rows
    }
    locked_party_ids = list(locked_party_meta)

    delete_statement = (
        delete(PartyMember)
        .where(
            PartyMember.party_id.in_(locked_party_ids),
            PartyMember.expires_at.is_not(None),
            PartyMember.expires_at <= curr_time,
        )
        .returning(PartyMember.party_id, PartyMember.user_id)
        .execution_options(synchronize_session=False)
    )
    deleted_rows = (await session.execute(delete_statement)).all()
    if not deleted_rows:
        return ()

    deleted_by_party: dict[UUID, list[int]] = {}
    for row in deleted_rows:
        deleted_by_party.setdefault(row.party_id, []).append(int(row.user_id))

    affected_party_ids = [pid for pid in locked_party_ids if pid in deleted_by_party]
    update_statement = (
        update(Party)
        .where(Party.id.in_(affected_party_ids))
        .values(updated_at=curr_time)
        .execution_options(synchronize_session=False)
    )
    await session.execute(update_statement)

    return tuple(
        ExpiredPartyMembers(
            server_id=locked_party_meta[pid][0],
            party_id=pid,
            alias=locked_party_meta[pid][1],
            role_id=locked_party_meta[pid][2],
            user_ids=tuple(sorted(deleted_by_party[pid])),
        )
        for pid in affected_party_ids
    )


def _default_if_none(value: object, *, default: object) -> object:
    # Plain declarative ORM models leave omitted columns as None in Python;
    # explicit None in Core insert().values() binds SQL NULL and bypasses column defaults.
    return default if value is None else value


def _build_party_member_insert_row(member: PartyMember) -> dict[str, object]:
    return {
        "party_id": member.party_id,
        "user_id": member.user_id,
        "membership_type": _default_if_none(member.membership_type, default=PartyMembershipType.PERMANENT),
        "bio": member.bio,
        "joined_at": _default_if_none(member.joined_at, default=func.now()),
        "expires_at": member.expires_at,
    }


def _build_party_leader_insert_row(leader: PartyLeader) -> dict[str, object]:
    return {
        "party_id": leader.party_id,
        "user_id": leader.user_id,
        "promoted_at": _default_if_none(leader.promoted_at, default=func.now()),
    }


async def insert_party_member_rows(
    *,
    session: AsyncSession,
    members: Sequence[PartyMember],
) -> None:
    """Inserts one or more `PartyMember` rows inside an active transaction.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        members: Sequence of `PartyMember` ORM instances to insert.

    Returns:
        `None`.
    """
    if not members:
        return None
    rows = [_build_party_member_insert_row(member) for member in members]
    await session.execute(insert(PartyMember).values(rows))


async def update_party_member_row(
    *,
    session: AsyncSession,
    party_id: UUID,
    user_id: int,
    membership_type: PartyMembershipType | UnsetType = UNSET,
    expires_at: datetime | UnsetType | None = UNSET,
    bio: str | UnsetType | None = UNSET,
) -> bool:
    """Updates an existing `party_members` row for `(party_id, user_id)`.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        party_id: Normalized party UUID primary key.
        user_id: Normalized member Discord snowflake ID.
        membership_type: Updated `PartyMembershipType`, or `UNSET` to leave unchanged.
        expires_at: Updated UTC expiration (`None` for permanent), or `UNSET` to leave unchanged.
        bio: Updated member bio, `None` to clear, or `UNSET` to leave unchanged.

    Returns:
        `True` if a row was updated, otherwise `False`.
    """
    update_values: dict[str, object] = {}
    for column_name, value in (
        ("membership_type", membership_type),
        ("expires_at", expires_at),
        ("bio", bio),
    ):
        if not isinstance(value, UnsetType):
            update_values[column_name] = value

    if not update_values:
        return False

    statement = (
        update(PartyMember)
        .where(PartyMember.party_id == party_id, PartyMember.user_id == user_id)
        .values(**update_values)
        .execution_options(synchronize_session=False)
    )
    result = cast(CursorResult[Any], await session.execute(statement))
    return int(result.rowcount or 0) > 0


async def delete_party_member_row(
    *,
    session: AsyncSession,
    party_id: UUID,
    user_id: int,
) -> bool:
    """Deletes a single `party_members` row for `(party_id, user_id)`.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        party_id: Normalized party UUID primary key.
        user_id: Normalized target user Discord snowflake ID.

    Returns:
        `True` if the member row was deleted, otherwise `False`.
    """
    statement = (
        delete(PartyMember)
        .where(PartyMember.party_id == party_id, PartyMember.user_id == user_id)
        .execution_options(synchronize_session=False)
    )
    result = cast(CursorResult[Any], await session.execute(statement))
    return int(result.rowcount or 0) > 0


async def insert_party_leader_rows(
    *,
    session: AsyncSession,
    leaders: Sequence[PartyLeader],
) -> None:
    """Inserts one or more `PartyLeader` rows inside an active transaction.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        leaders: Sequence of `PartyLeader` ORM instances to insert.

    Returns:
        `None`.
    """
    if not leaders:
        return None
    rows = [_build_party_leader_insert_row(leader) for leader in leaders]
    await session.execute(insert(PartyLeader).values(rows))


async def delete_party_leader_rows(
    *,
    session: AsyncSession,
    party_id: UUID,
    user_ids: Sequence[int],
) -> list[int]:
    """Deletes `party_leaders` rows matching `(party_id, user_id)` for `user_ids`.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        party_id: Normalized party UUID primary key.
        user_ids: Sequence of target user IDs to delete from `party_leaders`.

    Returns:
        List of deleted leader user IDs.
    """
    if not user_ids:
        return []
    unique_user_ids = list(dict.fromkeys(user_ids))
    statement = (
        delete(PartyLeader)
        .where(PartyLeader.party_id == party_id, PartyLeader.user_id.in_(unique_user_ids))
        .returning(PartyLeader.user_id)
        .execution_options(synchronize_session=False)
    )
    result = await session.execute(statement)
    deleted_set = {int(uid) for uid in result.scalars().all()}
    return [uid for uid in unique_user_ids if uid in deleted_set]


async def touch_party_updated_at(
    *,
    session: AsyncSession,
    party_id: UUID,
    curr_time: datetime,
) -> None:
    """Updates `parties.updated_at` to `curr_time` for `party_id` after child-table mutations.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        party_id: Normalized party UUID primary key.
        curr_time: Current UTC timestamp written to `parties.updated_at`.

    Returns:
        `None`.
    """
    statement = (
        update(Party)
        .where(Party.id == party_id)
        .values(updated_at=curr_time)
        .execution_options(synchronize_session=False)
    )
    await session.execute(statement)
