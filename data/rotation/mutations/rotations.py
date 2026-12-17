from datetime import datetime

from data.common.types import SnowflakeInput, UUIDInput
from data.party.constants import PartyAccess
from data.rotation.models import Rotation
from data.rotation.mutation_handlers.rotations import (
    handle_create_rotation,
    handle_delete_rotation,
    handle_update_rotation,
)
from utils.types import UNSET, UnsetType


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
