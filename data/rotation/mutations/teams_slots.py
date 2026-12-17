from collections.abc import Iterable
from datetime import datetime

from data.common.types import SnowflakeInput, UUIDInput
from data.rotation.mutation_handlers.teams_slots import (
    handle_create_rotation_slot,
    handle_create_rotation_team,
    handle_delete_rotation_slot,
    handle_delete_rotation_team,
    handle_rename_rotation_slot,
    handle_rename_rotation_team,
    handle_set_rotation_slot_priorities,
)
from data.rotation.types import (
    CreateRotationSlotResult,
    CreateRotationTeamResult,
    DeleteRotationSlotResult,
    DeleteRotationTeamResult,
    RenameRotationSlotResult,
    RenameRotationTeamResult,
    SetRotationSlotPrioritiesResult,
)


async def create_rotation_team(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    name: str,
    curr_time: datetime,
) -> CreateRotationTeamResult | None:
    """Adds a new named team to a rotation while enforcing `MAX_ROTATION_TEAMS`.

    Args:
        rotation_id: Rotation UUID primary key.
        server_id: Server Discord snowflake ID.
        name: Single-line team display name (1-50 characters).
        curr_time: Current UTC timestamp written to creation and `updated_at`.

    Returns:
        A `CreateRotationTeamResult`, or `None` if the rotation does not exist.
    """
    return await handle_create_rotation_team(
        rotation_id=rotation_id,
        server_id=server_id,
        name=name,
        curr_time=curr_time,
    )


async def rename_rotation_team(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    team_id: UUIDInput,
    name: str,
    curr_time: datetime,
) -> RenameRotationTeamResult | None:
    """Renames an existing rotation team (including case-only renames).

    Args:
        rotation_id: Rotation UUID primary key.
        server_id: Server Discord snowflake ID.
        team_id: Target team UUID primary key.
        name: New single-line team display name (1-50 characters).
        curr_time: Current UTC timestamp written to `updated_at`.

    Returns:
        A `RenameRotationTeamResult`, or `None` if the rotation or team does not exist.
    """
    return await handle_rename_rotation_team(
        rotation_id=rotation_id,
        server_id=server_id,
        team_id=team_id,
        name=name,
        curr_time=curr_time,
    )


async def delete_rotation_team(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    team_id: UUIDInput,
    curr_time: datetime,
) -> DeleteRotationTeamResult | None:
    """Deletes a rotation team while guarding against deleting the last slotted team when running.

    Args:
        rotation_id: Rotation UUID primary key.
        server_id: Server Discord snowflake ID.
        team_id: Target team UUID primary key.
        curr_time: Current UTC timestamp written to `updated_at`.

    Returns:
        A `DeleteRotationTeamResult`, or `None` if the rotation or team does not exist.
    """
    return await handle_delete_rotation_team(
        rotation_id=rotation_id,
        server_id=server_id,
        team_id=team_id,
        curr_time=curr_time,
    )


async def create_rotation_slot(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    team_id: UUIDInput,
    name: str,
    curr_time: datetime,
) -> CreateRotationSlotResult | None:
    """Adds a new named map slot to a team while enforcing `MAX_TEAM_SLOTS`.

    Args:
        rotation_id: Rotation UUID primary key.
        server_id: Server Discord snowflake ID.
        team_id: Owning team UUID primary key.
        name: Single-line slot display name (1-30 characters).
        curr_time: Current UTC timestamp written to creation and `updated_at`.

    Returns:
        A `CreateRotationSlotResult`, or `None` if the rotation or team does not exist.
    """
    return await handle_create_rotation_slot(
        rotation_id=rotation_id,
        server_id=server_id,
        team_id=team_id,
        name=name,
        curr_time=curr_time,
    )


async def rename_rotation_slot(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    slot_id: UUIDInput,
    name: str,
    curr_time: datetime,
) -> RenameRotationSlotResult | None:
    """Renames an existing rotation slot (including case-only renames).

    Args:
        rotation_id: Rotation UUID primary key.
        server_id: Server Discord snowflake ID.
        slot_id: Target slot UUID primary key.
        name: New single-line slot display name (1-30 characters).
        curr_time: Current UTC timestamp written to `updated_at`.

    Returns:
        A `RenameRotationSlotResult`, or `None` if the rotation or slot does not exist.
    """
    return await handle_rename_rotation_slot(
        rotation_id=rotation_id,
        server_id=server_id,
        slot_id=slot_id,
        name=name,
        curr_time=curr_time,
    )


async def delete_rotation_slot(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    slot_id: UUIDInput,
    curr_time: datetime,
) -> DeleteRotationSlotResult | None:
    """Deletes a rotation slot while guarding against deleting the last slot when running.

    Args:
        rotation_id: Rotation UUID primary key.
        server_id: Server Discord snowflake ID.
        slot_id: Target slot UUID primary key.
        curr_time: Current UTC timestamp written to `updated_at`.

    Returns:
        A `DeleteRotationSlotResult`, or `None` if the rotation or slot does not exist.
    """
    return await handle_delete_rotation_slot(
        rotation_id=rotation_id,
        server_id=server_id,
        slot_id=slot_id,
        curr_time=curr_time,
    )


async def set_rotation_slot_priorities(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    slot_id: UUIDInput,
    user_ids: Iterable[SnowflakeInput],
    curr_time: datetime,
) -> SetRotationSlotPrioritiesResult | None:
    """Atomically replaces a slot's priority pool after verifying permanent roster membership.

    Args:
        rotation_id: Rotation UUID primary key.
        server_id: Server Discord snowflake ID.
        slot_id: Target slot UUID primary key.
        user_ids: Iterable of permanent roster member user IDs (empty clears the pool).
        curr_time: Current UTC timestamp written to new priority rows and `updated_at`.

    Returns:
        A `SetRotationSlotPrioritiesResult`, or `None` if the rotation or slot does not exist.
    """
    return await handle_set_rotation_slot_priorities(
        rotation_id=rotation_id,
        server_id=server_id,
        slot_id=slot_id,
        user_ids=user_ids,
        curr_time=curr_time,
    )
