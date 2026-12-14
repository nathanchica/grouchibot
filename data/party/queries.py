from collections.abc import Iterable, Sequence
from datetime import datetime

from data.common.types import SnowflakeInput, UUIDInput
from data.party.constants import (
    DEFAULT_PARTY_MEMBERS_PAGE_SIZE,
    DEFAULT_PARTY_PAGE_SIZE,
    PartyCategory,
    PartyKind,
)
from data.party.models import Party
from data.party.query_handlers import (
    handle_get_next_party_member_expiration,
    handle_get_parties,
    handle_get_party,
    handle_get_party_members,
    handle_get_party_role_ids,
    handle_get_party_role_snapshot,
    handle_get_party_summary,
)
from data.party.types import PartyListPage, PartyMembersPage, PartyRoleSnapshot, PartySummary


async def get_party(
    *,
    curr_time: datetime,
    server_id: SnowflakeInput | None = None,
    party_id: UUIDInput | None = None,
    alias: str | None = None,
    include_expired: bool = False,
) -> Party | None:
    """Fetches a single party by UUID or `(server_id, alias)`.

    Args:
        curr_time: Current UTC timestamp used to filter expired members when `include_expired` is `False`.
        server_id: Server Discord snowflake ID (required when looking up by `alias`, or an
            optional server guard when looking up by `party_id`).
        party_id: Party UUID primary key (provide either `party_id` or `alias`).
        alias: Case-normalized party alias within `server_id` (used when `party_id` is `None`).
        include_expired: Whether to include expired temporary members in `Party.members`.

    Returns:
        The matching `Party` with `leaders` and `members` loaded, or `None` if not found.
    """
    return await handle_get_party(
        curr_time=curr_time,
        server_id=server_id,
        party_id=party_id,
        alias=alias,
        include_expired=include_expired,
    )


async def get_parties(
    *,
    server_id: SnowflakeInput,
    curr_time: datetime,
    page: int = 0,
    page_size: int = DEFAULT_PARTY_PAGE_SIZE,
    categories: Sequence[PartyCategory | str] | None = None,
    alias_prefix: str = "",
    exclude_alias: str | None = None,
    member_user_id: SnowflakeInput | None = None,
    leader_user_id: SnowflakeInput | None = None,
    party_kind: PartyKind | str | None = PartyKind.STANDARD,
) -> PartyListPage:
    """Loads a paginated, filtered list of parties for a server sorted by alias.

    Args:
        server_id: Server Discord snowflake ID.
        curr_time: Current UTC timestamp used to filter active memberships.
        page: Zero-based page index (clamped to the valid page range).
        page_size: Maximum number of parties per page (must be positive).
        categories: Optional sequence of `PartyCategory` values to restrict results to.
        alias_prefix: Optional case-insensitive prefix filter matched against `Party.alias`.
        exclude_alias: Optional party alias to exclude from results.
        member_user_id: Optional user ID filtering to parties with active membership (combined
            via union with `leader_user_id` when both are provided).
        leader_user_id: Optional user ID filtering to parties where the user is a leader
            (combined via union with `member_user_id` when both are provided).
        party_kind: Optional `PartyKind` filter (defaults to standard parties; `None` includes all kinds).

    Returns:
        A `PartyListPage` ordered by `alias` ascending.
    """
    return await handle_get_parties(
        server_id=server_id,
        curr_time=curr_time,
        page=page,
        page_size=page_size,
        categories=categories,
        alias_prefix=alias_prefix,
        exclude_alias=exclude_alias,
        member_user_id=member_user_id,
        leader_user_id=leader_user_id,
        party_kind=party_kind,
    )


async def get_party_summary(
    *,
    server_id: SnowflakeInput,
    curr_time: datetime,
    party_id: UUIDInput | None = None,
    alias: str | None = None,
) -> PartySummary | None:
    """Loads compact metadata, leader IDs, and active member count for a party.

    Args:
        server_id: Server Discord snowflake ID.
        curr_time: Current UTC timestamp used to count active (non-expired) members.
        party_id: Party UUID primary key (provide either `party_id` or `alias`).
        alias: Party alias within `server_id` (used when `party_id` is `None`).

    Returns:
        A `PartySummary` for the matching party, or `None` if no matching party exists.
    """
    return await handle_get_party_summary(
        server_id=server_id,
        curr_time=curr_time,
        party_id=party_id,
        alias=alias,
    )


async def get_party_members(
    *,
    server_id: SnowflakeInput,
    curr_time: datetime,
    party_id: UUIDInput | None = None,
    alias: str | None = None,
    page: int = 0,
    page_size: int = DEFAULT_PARTY_MEMBERS_PAGE_SIZE,
    include_expired: bool = False,
    leaders_first: bool = True,
) -> PartyMembersPage | None:
    """Loads one paginated slice of members belonging to a party.

    Args:
        server_id: Server Discord snowflake ID.
        curr_time: Current UTC timestamp used to filter expired members when `include_expired` is `False`.
        party_id: Party UUID primary key (provide either `party_id` or `alias`).
        alias: Party alias within `server_id` (used when `party_id` is `None`).
        page: Zero-based page index (clamped to the valid page range).
        page_size: Maximum number of members per page (must be positive).
        include_expired: Whether to include expired temporary members in the roster.
        leaders_first: Whether to sort party leaders before non-leader members (ordered by
            `joined_at` ascending, then `user_id` ascending within each group).

    Returns:
        A members-only `PartyMembersPage`, or `None` if the party does not exist.
    """
    return await handle_get_party_members(
        server_id=server_id,
        curr_time=curr_time,
        party_id=party_id,
        alias=alias,
        page=page,
        page_size=page_size,
        include_expired=include_expired,
        leaders_first=leaders_first,
    )


async def get_party_role_snapshot(
    *,
    party_id: UUIDInput,
    server_id: SnowflakeInput,
    curr_time: datetime,
    user_ids: Sequence[SnowflakeInput] | None = None,
) -> PartyRoleSnapshot | None:
    """Fetches a lightweight authoritative snapshot for party role reconciliation.

    Args:
        party_id: Party UUID primary key.
        server_id: Server Discord snowflake ID.
        curr_time: Current UTC timestamp used to filter active memberships.
        user_ids: Optional subset of user IDs to check for active membership.

    Returns:
        A `PartyRoleSnapshot` with the party's alias, `role_id`, `party_kind`, and active subset of
        `user_ids` (empty when `user_ids` is `None`), or `None` if the party does not exist.
    """
    return await handle_get_party_role_snapshot(
        party_id=party_id,
        server_id=server_id,
        curr_time=curr_time,
        user_ids=user_ids,
    )


async def get_party_role_ids(
    *,
    server_id: SnowflakeInput,
    role_ids: Iterable[SnowflakeInput] | None = None,
) -> list[int]:
    """Returns Discord role IDs managed by parties in a server.

    Args:
        server_id: Server Discord snowflake ID.
        role_ids: Optional iterable of role IDs to filter against while preserving input order.

    Returns:
        List of matching managed party role IDs in `server_id`.
    """
    return await handle_get_party_role_ids(server_id=server_id, role_ids=role_ids)


async def get_next_party_member_expiration() -> datetime | None:
    """Returns the earliest non-null temporary party member expiration timestamp across all parties.

    Returns:
        Earliest UTC expiration `datetime`, or `None` when no temporary members exist.
    """
    return await handle_get_next_party_member_expiration()
