from data.common.types import SnowflakeInput
from data.timeout.models import UserTimeout


async def get_user_timeout(
    *,
    server_id: SnowflakeInput,
    user_id: SnowflakeInput,
    include_expired: bool = False,
    use_cache: bool = True,
) -> UserTimeout | None:
    """Fetches a user's bot command timeout record in a server.

    Args:
        server_id: Server Discord snowflake ID.
        user_id: Target user's Discord snowflake ID.
        include_expired: Whether to return the timeout record even if `expires_at` has passed.
        use_cache: Whether to read from the in-memory TTL cache when available.

    Returns:
        The matching `UserTimeout`, or `None` if missing or expired (when `include_expired` is
        `False`).
    """
    raise NotImplementedError


async def get_user_timeouts(
    *,
    server_id: SnowflakeInput,
    include_expired: bool = False,
) -> list[UserTimeout]:
    """Lists user timeout records for a server ordered by soonest expiration.

    Args:
        server_id: Server Discord snowflake ID.
        include_expired: Whether to include rows whose `expires_at` has passed.

    Returns:
        List of `UserTimeout` rows for `server_id` sorted by `expires_at` ascending.
    """
    raise NotImplementedError
