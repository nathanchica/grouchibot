from collections.abc import Iterable
from datetime import datetime

from data.common.types import UNSET, SnowflakeInput, UnsetType, UUIDInput
from data.party.constants import PartyAccess
from data.rotation.models import Rotation
from data.rotation.mutation_handlers import (
    handle_create_rotation,
    handle_create_rotation_leaders,
    handle_create_rotation_members,
    handle_delete_rotation,
    handle_delete_rotation_leaders,
    handle_remove_rotation_member,
    handle_update_rotation,
)
from data.rotation.types import (
    CreateRotationLeadersResult,
    CreateRotationMembersResult,
    DeleteRotationLeadersResult,
    RemoveRotationMemberResult,
)


async def create_rotation(
    *,
    server_id: SnowflakeInput,
    name: str,
    alias: str,
    creator_id: SnowflakeInput,
    channel_id: SnowflakeInput,
    curr_time: datetime,
    access: PartyAccess | str = PartyAccess.PUBLIC,
    description: str | None = None,
    role_id: SnowflakeInput | None = None,
) -> Rotation:
    """Creates a new channel-bound rotation with the creator as initial leader and default `Team 1`.

    Args:
        server_id: Server Discord snowflake ID.
        name: Single-line rotation display name (1-50 characters).
        alias: Unique lowercase rotation alias within `server_id` (1-8 chars, non-reserved).
        creator_id: Discord snowflake ID of the Server Admin creating the rotation.
        channel_id: Discord text channel or thread ID bound 1:1 to this rotation.
        curr_time: Current UTC timestamp written to creation and leadership timestamps.
        access: Rotation join access mode (`PUBLIC` or `PRIVATE`).
        description: Optional single-line rotation description (up to 50 characters).
        role_id: Optional non-mentionable Discord role ID managed for this rotation.

    Returns:
        The persisted `Rotation` with its backing `party`, `leaders`, `members`, and `Team 1` loaded.
    """
    return await handle_create_rotation(
        server_id=server_id,
        name=name,
        alias=alias,
        creator_id=creator_id,
        channel_id=channel_id,
        curr_time=curr_time,
        access=access,
        description=description,
        role_id=role_id,
    )


async def update_rotation(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    curr_time: datetime,
    name: str | UnsetType = UNSET,
    alias: str | UnsetType = UNSET,
    access: PartyAccess | str | UnsetType = UNSET,
    description: str | UnsetType | None = UNSET,
    role_id: SnowflakeInput | UnsetType | None = UNSET,
    channel_id: SnowflakeInput | UnsetType = UNSET,
) -> Rotation | None:
    """Partially updates editable metadata or the bound channel on an existing rotation.

    Args:
        rotation_id: Rotation UUID primary key.
        server_id: Server Discord snowflake ID.
        curr_time: Current UTC timestamp written to `updated_at`.
        name: Updated display name, or `UNSET` to leave unchanged.
        alias: Updated unique server alias, or `UNSET` to leave unchanged.
        access: Updated join access mode, or `UNSET` to leave unchanged.
        description: Updated description, `None` to clear, or `UNSET` to leave unchanged.
        role_id: Updated Discord role ID, `None` to clear, or `UNSET` to leave unchanged.
        channel_id: Updated Discord text channel or thread ID, or `UNSET` to leave unchanged.

    Returns:
        The updated `Rotation` with relationships loaded, or `None` if missing.
    """
    return await handle_update_rotation(
        rotation_id=rotation_id,
        server_id=server_id,
        curr_time=curr_time,
        name=name,
        alias=alias,
        access=access,
        description=description,
        role_id=role_id,
        channel_id=channel_id,
    )


async def delete_rotation(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
) -> Rotation | None:
    """Deletes a rotation and cascades to its backing party, teams, slots, shifts, and fills.

    Args:
        rotation_id: Rotation UUID primary key.
        server_id: Server Discord snowflake ID.

    Returns:
        The deleted `Rotation` snapshot with relationships loaded, or `None` if missing.
    """
    return await handle_delete_rotation(
        rotation_id=rotation_id,
        server_id=server_id,
    )


async def create_rotation_members(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    user_ids: Iterable[SnowflakeInput],
    curr_time: datetime,
) -> CreateRotationMembersResult | None:
    """Adds one or more permanent members to a rotation roster while enforcing capacity limits.

    Args:
        rotation_id: Rotation UUID primary key.
        server_id: Server Discord snowflake ID.
        user_ids: Non-empty iterable of Discord user IDs to add (deduplicated).
        curr_time: Current UTC timestamp written to `joined_at` and `updated_at`.

    Returns:
        A `CreateRotationMembersResult` containing the updated `Rotation`, `created_user_ids`,
        and `skipped_user_ids`, or `None` if the rotation does not exist.
    """
    return await handle_create_rotation_members(
        rotation_id=rotation_id,
        server_id=server_id,
        user_ids=user_ids,
        curr_time=curr_time,
    )


async def remove_rotation_member(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    user_id: SnowflakeInput,
    curr_time: datetime,
) -> RemoveRotationMemberResult | None:
    """Atomically removes a user from a rotation roster, slot priorities, pre-start seeds, and shifts.

    Args:
        rotation_id: Rotation UUID primary key.
        server_id: Server Discord snowflake ID.
        user_id: Target user's Discord snowflake ID.
        curr_time: Current UTC cutoff timestamp for truncating active shifts, deleting upcoming shifts,
            and updating `updated_at`.

    Returns:
        A `RemoveRotationMemberResult` summarizing all cleaned-up state, or `None` if the rotation
        does not exist.
    """
    return await handle_remove_rotation_member(
        rotation_id=rotation_id,
        server_id=server_id,
        user_id=user_id,
        curr_time=curr_time,
    )


async def create_rotation_leaders(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    user_ids: Iterable[SnowflakeInput],
    curr_time: datetime,
) -> CreateRotationLeadersResult | None:
    """Adds one or more leader rows to a rotation without requiring roster membership.

    Args:
        rotation_id: Rotation UUID primary key.
        server_id: Server Discord snowflake ID.
        user_ids: Non-empty iterable of user IDs to promote (deduplicated).
        curr_time: Current UTC timestamp written to `promoted_at` and `updated_at`.

    Returns:
        A `CreateRotationLeadersResult` with the updated `Rotation`, `created_user_ids`, and
        `skipped_user_ids`, or `None` if the rotation does not exist.
    """
    return await handle_create_rotation_leaders(
        rotation_id=rotation_id,
        server_id=server_id,
        user_ids=user_ids,
        curr_time=curr_time,
    )


async def delete_rotation_leaders(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    user_ids: Iterable[SnowflakeInput],
    curr_time: datetime,
) -> DeleteRotationLeadersResult | None:
    """Removes one or more leader rows from a rotation (leaderless rotations are permitted).

    Args:
        rotation_id: Rotation UUID primary key.
        server_id: Server Discord snowflake ID.
        user_ids: Non-empty iterable of user IDs to demote (deduplicated).
        curr_time: Current UTC timestamp written to `updated_at`.

    Returns:
        A `DeleteRotationLeadersResult` with the updated `Rotation`, `deleted_user_ids`, and
        `skipped_user_ids`, or `None` if the rotation does not exist.
    """
    return await handle_delete_rotation_leaders(
        rotation_id=rotation_id,
        server_id=server_id,
        user_ids=user_ids,
        curr_time=curr_time,
    )
