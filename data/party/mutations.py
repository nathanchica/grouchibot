from collections.abc import Iterable, Sequence
from datetime import datetime

from data.common.types import SnowflakeInput, UUIDInput
from data.party.constants import PartyAccess, PartyCategory
from data.party.models import Party
from data.party.mutation_handlers import (
    handle_create_party,
    handle_create_party_leaders,
    handle_create_party_members,
    handle_delete_expired_party_members,
    handle_delete_party,
    handle_delete_party_leaders,
    handle_delete_party_member,
    handle_move_party_member,
    handle_update_party,
    handle_update_party_member,
)
from data.party.types import (
    CreatePartyLeadersResult,
    CreatePartyMemberInput,
    CreatePartyMembersResult,
    DeleteExpiredPartyMembersResult,
    DeletePartyLeadersResult,
    DeletePartyMemberResult,
    MovePartyMemberResult,
    PartyMembershipUpdate,
    UpdatePartyMemberResult,
    UpdatePartyResult,
)
from utils.types import UNSET, UnsetType


async def create_party(
    *,
    server_id: SnowflakeInput,
    name: str,
    alias: str,
    category: PartyCategory | str,
    creator_id: SnowflakeInput,
    curr_time: datetime,
    access: PartyAccess | str = PartyAccess.PUBLIC,
    description: str | None = None,
    creator_bio: str | None = None,
    role_id: SnowflakeInput | None = None,
    channel_id: SnowflakeInput | None = None,
) -> Party:
    """Creates a new server party with the creator as its initial leader and permanent member.

    Args:
        server_id: Server Discord snowflake ID.
        name: Single-line party display name (1-50 characters).
        alias: Unique lowercase party alias within `server_id` (1-8 chars, non-reserved).
        category: Party category preset.
        creator_id: Discord snowflake ID of the user creating the party.
        curr_time: Current UTC timestamp written to creation, leadership, and membership timestamps.
        access: Party join access mode (`PUBLIC` or `PRIVATE`).
        description: Optional single-line party description (up to 50 characters).
        creator_bio: Optional single-line member bio for the creator (up to 50 characters).
        role_id: Optional Discord role ID managed for this party.
        channel_id: Optional Discord text channel or thread ID attached to this party.

    Returns:
        The persisted `Party` with its initial `leaders` and `members` loaded.
    """
    return await handle_create_party(
        server_id=server_id,
        name=name,
        alias=alias,
        category=category,
        creator_id=creator_id,
        curr_time=curr_time,
        access=access,
        description=description,
        creator_bio=creator_bio,
        role_id=role_id,
        channel_id=channel_id,
    )


async def update_party(
    *,
    party_id: UUIDInput,
    server_id: SnowflakeInput,
    curr_time: datetime,
    name: str | UnsetType = UNSET,
    alias: str | UnsetType = UNSET,
    category: PartyCategory | str | UnsetType = UNSET,
    access: PartyAccess | str | UnsetType = UNSET,
    description: str | UnsetType | None = UNSET,
    role_id: SnowflakeInput | UnsetType | None = UNSET,
    channel_id: SnowflakeInput | UnsetType | None = UNSET,
) -> UpdatePartyResult | None:
    """Partially updates editable metadata on an existing party.

    Args:
        party_id: Party UUID primary key.
        server_id: Server Discord snowflake ID.
        curr_time: Current UTC timestamp used for pruning expired members and updating `updated_at`.
        name: Updated display name, or `UNSET` to leave unchanged.
        alias: Updated unique server alias, or `UNSET` to leave unchanged.
        category: Updated party category, or `UNSET` to leave unchanged.
        access: Updated join access mode, or `UNSET` to leave unchanged.
        description: Updated description, `None` to clear, or `UNSET` to leave unchanged.
        role_id: Updated Discord role ID, `None` to clear, or `UNSET` to leave unchanged.
        channel_id: Updated Discord text channel or thread ID, `None` to clear, or `UNSET` to leave unchanged.

    Returns:
        An `UpdatePartyResult` with the updated `Party` and any `expired_entries`, or `None` if
        missing.
    """
    return await handle_update_party(
        party_id=party_id,
        server_id=server_id,
        curr_time=curr_time,
        name=name,
        alias=alias,
        category=category,
        access=access,
        description=description,
        role_id=role_id,
        channel_id=channel_id,
    )


async def delete_party(
    *,
    party_id: UUIDInput,
    server_id: SnowflakeInput,
) -> Party | None:
    """Deletes a party and cascades to its leader and member rows.

    Args:
        party_id: Party UUID primary key.
        server_id: Server Discord snowflake ID.

    Returns:
        The deleted `Party` (with `leaders` and `members` loaded), or `None` if missing.
    """
    return await handle_delete_party(party_id=party_id, server_id=server_id)


async def create_party_members(
    *,
    party_id: UUIDInput,
    server_id: SnowflakeInput,
    members: Sequence[CreatePartyMemberInput],
    curr_time: datetime,
) -> CreatePartyMembersResult | None:
    """Adds one or more members to a party, pruning expired rows and enforcing capacity limits.

    Args:
        party_id: Party UUID primary key.
        server_id: Server Discord snowflake ID.
        members: Non-empty sequence of `CreatePartyMemberInput` specs to insert (deduplicated).
        curr_time: Current UTC timestamp used for expiration checks, `joined_at`, and `updated_at`.

    Returns:
        A `CreatePartyMembersResult` containing the updated `Party`, `created_user_ids`, and
        `skipped_user_ids`, or `None` if the party does not exist.
    """
    return await handle_create_party_members(
        party_id=party_id,
        server_id=server_id,
        members=members,
        curr_time=curr_time,
    )


async def update_party_member(
    *,
    party_id: UUIDInput,
    server_id: SnowflakeInput,
    user_id: SnowflakeInput,
    curr_time: datetime,
    membership: PartyMembershipUpdate | UnsetType = UNSET,
    bio: str | UnsetType | None = UNSET,
) -> UpdatePartyMemberResult | None:
    """Partially updates an active party member's persisted fields.

    Args:
        party_id: Party UUID primary key.
        server_id: Server Discord snowflake ID.
        user_id: Target member's Discord snowflake ID.
        curr_time: Current UTC timestamp used for expiration validation, pruning, and `updated_at`.
        membership: Coupled membership update (`PermanentMembership()` clears `expires_at`,
            `TemporaryMembership(expires_at=...)` sets a future UTC expiration), or `UNSET`
            to leave membership type and expiration unchanged.
        bio: Updated member bio, `None` to clear, or `UNSET` to leave unchanged.

    Returns:
        An `UpdatePartyMemberResult` with the updated `Party` and `found` status, or `None` if
        the party does not exist.
    """
    return await handle_update_party_member(
        party_id=party_id,
        server_id=server_id,
        user_id=user_id,
        curr_time=curr_time,
        membership=membership,
        bio=bio,
    )


async def delete_party_member(
    *,
    party_id: UUIDInput,
    server_id: SnowflakeInput,
    user_id: SnowflakeInput,
    curr_time: datetime,
) -> DeletePartyMemberResult | None:
    """Deletes a member row from a party while leaving party leaders untouched.

    Args:
        party_id: Party UUID primary key.
        server_id: Server Discord snowflake ID.
        user_id: Target user's Discord snowflake ID.
        curr_time: Current UTC timestamp used for pruning expired members and updating `updated_at`.

    Returns:
        A `DeletePartyMemberResult` with the updated `Party` and `deleted` flag, or `None` if
        the party does not exist.
    """
    return await handle_delete_party_member(
        party_id=party_id,
        server_id=server_id,
        user_id=user_id,
        curr_time=curr_time,
    )


async def create_party_leaders(
    *,
    party_id: UUIDInput,
    server_id: SnowflakeInput,
    user_ids: Iterable[SnowflakeInput],
    curr_time: datetime,
) -> CreatePartyLeadersResult | None:
    """Adds one or more leader rows to a party without requiring membership.

    Args:
        party_id: Party UUID primary key.
        server_id: Server Discord snowflake ID.
        user_ids: Non-empty iterable of user IDs to grant leadership (deduplicated).
        curr_time: Current UTC timestamp written to `promoted_at`, `updated_at`, and pruning checks.

    Returns:
        A `CreatePartyLeadersResult` with the updated `Party`, `created_user_ids`, and
        `skipped_user_ids`, or `None` if the party does not exist.
    """
    return await handle_create_party_leaders(
        party_id=party_id,
        server_id=server_id,
        user_ids=user_ids,
        curr_time=curr_time,
    )


async def delete_party_leaders(
    *,
    party_id: UUIDInput,
    server_id: SnowflakeInput,
    user_ids: Iterable[SnowflakeInput],
    curr_time: datetime,
) -> DeletePartyLeadersResult | None:
    """Removes one or more leader rows from a party.

    Args:
        party_id: Party UUID primary key.
        server_id: Server Discord snowflake ID.
        user_ids: Non-empty iterable of user IDs to remove from leadership (deduplicated).
        curr_time: Current UTC timestamp used for pruning expired members and updating `updated_at`.

    Returns:
        A `DeletePartyLeadersResult` with the updated `Party`, `deleted_user_ids`, and
        `skipped_user_ids`, or `None` if the party does not exist.
    """
    return await handle_delete_party_leaders(
        party_id=party_id,
        server_id=server_id,
        user_ids=user_ids,
        curr_time=curr_time,
    )


async def delete_expired_party_members(
    *,
    curr_time: datetime,
    server_id: SnowflakeInput | None = None,
    party_id: UUIDInput | None = None,
) -> DeleteExpiredPartyMembersResult:
    """Deletes expired temporary party members across all parties or a scoped target.

    Args:
        curr_time: Current UTC timestamp used as the expiration cutoff and written to `updated_at`.
        server_id: Optional server Discord snowflake ID to restrict cleanup to one server.
        party_id: Optional party UUID to restrict cleanup to a single party.

    Returns:
        A `DeleteExpiredPartyMembersResult` with `parties_updated`, `members_deleted`, and
        `expired_by_party` details.
    """
    return await handle_delete_expired_party_members(
        curr_time=curr_time,
        server_id=server_id,
        party_id=party_id,
    )


async def move_party_member(
    *,
    from_party_id: UUIDInput,
    to_party_id: UUIDInput,
    server_id: SnowflakeInput,
    user_id: SnowflakeInput,
    curr_time: datetime,
) -> MovePartyMemberResult | None:
    """Atomically moves a member from one party to another inside a single transaction.

    Args:
        from_party_id: Source party UUID primary key (must differ from `to_party_id`).
        to_party_id: Destination party UUID primary key (must differ from `from_party_id`).
        server_id: Server Discord snowflake ID owning both parties.
        user_id: Target user's Discord snowflake ID.
        curr_time: Current UTC timestamp used for pruning, `joined_at`, and `updated_at`.

    Returns:
        A `MovePartyMemberResult` describing both updated parties and any pruned expired members,
        or `None` if either party does not exist.
    """
    return await handle_move_party_member(
        from_party_id=from_party_id,
        to_party_id=to_party_id,
        server_id=server_id,
        user_id=user_id,
        curr_time=curr_time,
    )
