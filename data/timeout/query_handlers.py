from data import client
from data.common.clock import pin_clock, utc_now
from data.common.types import SnowflakeInput
from data.common.validators import normalize_snowflake, validate_bool
from data.timeout import executors
from data.timeout.cache import get_cached_server_timeouts
from data.timeout.models import UserTimeout


async def handle_get_user_timeout(
    *,
    server_id: SnowflakeInput,
    user_id: SnowflakeInput,
    include_expired: bool = False,
    use_cache: bool = True,
) -> UserTimeout | None:
    """Validates inputs and returns a user's timeout from cache or PostgreSQL."""
    normalized_server_id = normalize_snowflake(server_id, field_name="server_id")
    normalized_user_id = normalize_snowflake(user_id, field_name="user_id")
    validated_include_expired = validate_bool(include_expired, field_name="include_expired")
    validated_use_cache = validate_bool(use_cache, field_name="use_cache")

    if validated_use_cache and not validated_include_expired:
        server_timeouts = await get_cached_server_timeouts(server_id=normalized_server_id)
        timeout = server_timeouts.get(normalized_user_id)
        if timeout is None or timeout.expires_at <= utc_now():
            return None
        return timeout

    with pin_clock() as now:
        async with client.get_session() as session:
            loaded = await executors.select_user_timeout(
                session=session,
                server_id=normalized_server_id,
                user_id=normalized_user_id,
                include_expired=validated_include_expired,
            )
    if loaded is None:
        return None
    if not validated_include_expired and loaded.expires_at <= now:
        return None
    return loaded


async def handle_get_user_timeouts(
    *,
    server_id: SnowflakeInput,
    include_expired: bool = False,
) -> list[UserTimeout]:
    """Validates inputs and lists server user timeouts sorted by `expires_at` ascending."""
    normalized_server_id = normalize_snowflake(server_id, field_name="server_id")
    validated_include_expired = validate_bool(include_expired, field_name="include_expired")

    with pin_clock() as now:
        async with client.get_session() as session:
            rows = await executors.select_server_timeouts(
                session=session,
                server_id=normalized_server_id,
                include_expired=validated_include_expired,
            )
    if validated_include_expired:
        return rows
    return [row for row in rows if row.expires_at > now]
