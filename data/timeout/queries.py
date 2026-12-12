from datetime import datetime

from data.common.types import SnowflakeInput
from data.timeout.models import UserTimeout
from data.timeout.query_handlers import handle_get_user_timeout, handle_get_user_timeouts


async def get_user_timeout(
    *,
    server_id: SnowflakeInput,
    user_id: SnowflakeInput,
    curr_time: datetime,
    include_expired: bool = False,
    use_cache: bool = True,
) -> UserTimeout | None:
    """Fetches a user's bot command timeout record in a server.

    Args:
        server_id: Server Discord snowflake ID.
        user_id: Target user's Discord snowflake ID.
        curr_time: Current UTC timestamp used to filter expired rows when `include_expired` is `False`.
        include_expired: Whether to return the timeout record even if `expires_at` has passed.
        use_cache: Whether to read from the startup-preloaded in-memory cache when available.

    Returns:
        The matching `UserTimeout`, or `None` if missing or expired (when `include_expired` is
        `False`).
    """
    return await handle_get_user_timeout(
        server_id=server_id,
        user_id=user_id,
        curr_time=curr_time,
        include_expired=include_expired,
        use_cache=use_cache,
    )


async def get_user_timeouts(
    *,
    server_id: SnowflakeInput,
    curr_time: datetime,
    include_expired: bool = False,
    use_cache: bool = True,
) -> list[UserTimeout]:
    """Lists user timeout records for a server ordered by soonest expiration.

    Args:
        server_id: Server Discord snowflake ID.
        curr_time: Current UTC timestamp used to filter expired rows when `include_expired` is `False`.
        include_expired: Whether to include rows whose `expires_at` has passed.
        use_cache: Whether to read from the startup-preloaded in-memory cache when available.

    Returns:
        List of `UserTimeout` rows for `server_id` sorted by `expires_at` ascending.
    """
    return await handle_get_user_timeouts(
        server_id=server_id,
        curr_time=curr_time,
        include_expired=include_expired,
        use_cache=use_cache,
    )
