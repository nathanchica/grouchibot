from collections.abc import Sequence
from datetime import datetime
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from data.common.types import UNSET, UnsetType
from data.party.constants import PartyAccess, PartyCategory, PartyMembershipType
from data.party.models import Party, PartyLeader, PartyMember
from data.party.types import ExpiredPartyMembers, PartyListEntry, PartyRoleSnapshot, PartySummary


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
    raise NotImplementedError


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

    Returns:
        Total number of matching `Party` rows.
    """
    raise NotImplementedError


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

    Returns:
        List of `PartyListEntry` rows ordered by `alias` ascending.
    """
    raise NotImplementedError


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
    raise NotImplementedError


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
    raise NotImplementedError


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
    raise NotImplementedError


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
    raise NotImplementedError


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
    raise NotImplementedError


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
    raise NotImplementedError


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
    raise NotImplementedError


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
    raise NotImplementedError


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
    raise NotImplementedError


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

    Returns:
        The updated `Party`, or `None` if no matching party exists.
    """
    raise NotImplementedError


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
    raise NotImplementedError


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
    cannot deadlock with `_locked_party_tx` or `lock_parties_for_update`. Must bind `curr_time`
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
    raise NotImplementedError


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
    raise NotImplementedError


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
    raise NotImplementedError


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
    raise NotImplementedError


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
    raise NotImplementedError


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
    raise NotImplementedError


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
    raise NotImplementedError
