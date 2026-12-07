from datetime import datetime

from data.common.types import SnowflakeInput
from data.timeout.models import UserTimeout
from data.timeout.mutation_handlers import (
    handle_delete_expired_user_timeouts,
    handle_delete_user_timeout,
    handle_update_user_timeout,
)


async def update_user_timeout(
    *,
    server_id: SnowflakeInput,
    user_id: SnowflakeInput,
    moderator_id: SnowflakeInput,
    expires_at: datetime,
) -> UserTimeout:
    """Creates or overwrites a user's bot command timeout in a server.

    Args:
        server_id: Server Discord snowflake ID.
        user_id: Timed-out user's Discord snowflake ID (cannot equal `moderator_id`).
        moderator_id: Moderator's Discord snowflake ID (cannot equal `user_id`).
        expires_at: UTC expiration timestamp (must be strictly in the future).

    Returns:
        The persisted `UserTimeout` record.
    """
    return await handle_update_user_timeout(
        server_id=server_id,
        user_id=user_id,
        moderator_id=moderator_id,
        expires_at=expires_at,
    )


async def delete_user_timeout(
    *,
    server_id: SnowflakeInput,
    user_id: SnowflakeInput,
    include_expired: bool = False,
) -> UserTimeout | None:
    """Deletes a user's timeout record from a server if present.

    Args:
        server_id: Server Discord snowflake ID.
        user_id: Target user's Discord snowflake ID.
        include_expired: Whether to also delete an expired row whose `expires_at` has passed.

    Returns:
        The deleted `UserTimeout` record, or `None` if no matching row existed.
    """
    return await handle_delete_user_timeout(
        server_id=server_id,
        user_id=user_id,
        include_expired=include_expired,
    )


async def delete_expired_user_timeouts() -> int:
    """Deletes expired user timeout records across all servers.

    Returns:
        Number of expired `UserTimeout` rows deleted.
    """
    return await handle_delete_expired_user_timeouts()
