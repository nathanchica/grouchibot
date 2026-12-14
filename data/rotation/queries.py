from data.common.types import SnowflakeInput, UUIDInput
from data.rotation.constants import DEFAULT_ROTATION_MEMBERS_PAGE_SIZE, DEFAULT_ROTATION_PAGE_SIZE, RotationStatus
from data.rotation.models import Rotation
from data.rotation.query_handlers import (
    handle_get_rotation,
    handle_get_rotation_members,
    handle_get_rotation_summary,
    handle_get_rotations,
)
from data.rotation.types import RotationListPage, RotationMembersPage, RotationSummary


async def get_rotation(
    *,
    server_id: SnowflakeInput | None = None,
    rotation_id: UUIDInput | None = None,
    alias: str | None = None,
    channel_id: SnowflakeInput | None = None,
) -> Rotation | None:
    """Fetches a single rotation by UUID, `(server_id, alias)`, or `(server_id, channel_id)`.

    Args:
        server_id: Server Discord snowflake ID (required when looking up by `alias` or
            `channel_id`, or an optional server guard when looking up by `rotation_id`).
        rotation_id: Rotation UUID primary key (provide one of `rotation_id`, `alias`, or `channel_id`).
        alias: Case-normalized rotation alias within `server_id`.
        channel_id: Bound Discord text channel or thread ID within `server_id`.

    Returns:
        The matching `Rotation` with its backing `party`, `leaders`, `members`, `teams`,
        `slots`, and `priorities` loaded, or `None` if not found.
    """
    return await handle_get_rotation(
        server_id=server_id,
        rotation_id=rotation_id,
        alias=alias,
        channel_id=channel_id,
    )


async def get_rotations(
    *,
    server_id: SnowflakeInput,
    page: int = 0,
    page_size: int = DEFAULT_ROTATION_PAGE_SIZE,
    alias_prefix: str = "",
    status: RotationStatus | str | None = None,
) -> RotationListPage:
    """Loads a paginated, filtered list of rotations for a server sorted by alias.

    Args:
        server_id: Server Discord snowflake ID.
        page: Zero-based page index (clamped to the valid page range).
        page_size: Maximum number of rotations per page (must be positive).
        alias_prefix: Optional case-insensitive prefix filter matched against `Party.alias`.
        status: Optional `RotationStatus` filter (`None` includes both running and stopped).

    Returns:
        A `RotationListPage` ordered by `alias` ascending.
    """
    return await handle_get_rotations(
        server_id=server_id,
        page=page,
        page_size=page_size,
        alias_prefix=alias_prefix,
        status=status,
    )


async def get_rotation_summary(
    *,
    server_id: SnowflakeInput,
    rotation_id: UUIDInput | None = None,
    alias: str | None = None,
    channel_id: SnowflakeInput | None = None,
    member_user_id: SnowflakeInput | None = None,
) -> RotationSummary | None:
    """Loads compact metadata, leader IDs, roster count, and team summaries for a rotation.

    Args:
        server_id: Server Discord snowflake ID.
        rotation_id: Rotation UUID primary key (provide one of `rotation_id`, `alias`, or `channel_id`).
        alias: Rotation alias within `server_id`.
        channel_id: Bound Discord text channel or thread ID within `server_id`.
        member_user_id: Optional user ID to check for active roster membership (`is_member`).

    Returns:
        A `RotationSummary` for the matching rotation, or `None` if no matching rotation exists.
    """
    return await handle_get_rotation_summary(
        server_id=server_id,
        rotation_id=rotation_id,
        alias=alias,
        channel_id=channel_id,
        member_user_id=member_user_id,
    )


async def get_rotation_members(
    *,
    server_id: SnowflakeInput,
    rotation_id: UUIDInput | None = None,
    alias: str | None = None,
    channel_id: SnowflakeInput | None = None,
    page: int = 0,
    page_size: int = DEFAULT_ROTATION_MEMBERS_PAGE_SIZE,
    leaders_first: bool = True,
) -> RotationMembersPage | None:
    """Loads one paginated slice of roster members belonging to a rotation.

    Args:
        server_id: Server Discord snowflake ID.
        rotation_id: Rotation UUID primary key (provide one of `rotation_id`, `alias`, or `channel_id`).
        alias: Rotation alias within `server_id`.
        channel_id: Bound Discord text channel or thread ID within `server_id`.
        page: Zero-based page index (clamped to the valid page range).
        page_size: Maximum number of members per page (must be positive).
        leaders_first: Whether to sort rotation leaders before non-leader roster members (ordered
            by `joined_at` ascending, then `user_id` ascending within each group).

    Returns:
        A `RotationMembersPage`, or `None` if the rotation does not exist.
    """
    return await handle_get_rotation_members(
        server_id=server_id,
        rotation_id=rotation_id,
        alias=alias,
        channel_id=channel_id,
        page=page,
        page_size=page_size,
        leaders_first=leaders_first,
    )
