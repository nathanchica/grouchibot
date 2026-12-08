from data import client
from data.common.clock import pin_clock, utc_now
from data.common.types import SnowflakeInput
from data.timeout import executors
from data.timeout.cache import get_cached_user_timeout
from data.timeout.models import UserTimeout
from data.timeout.validators import GetUserTimeoutInput, GetUserTimeoutsInput


async def handle_get_user_timeout(
    *,
    server_id: SnowflakeInput,
    user_id: SnowflakeInput,
    include_expired: bool = False,
    use_cache: bool = True,
) -> UserTimeout | None:
    """Validates inputs and returns a user's timeout from cache or PostgreSQL."""
    params = GetUserTimeoutInput(
        server_id=server_id,
        user_id=user_id,
        include_expired=include_expired,
        use_cache=use_cache,
    )

    if params.use_cache and not params.include_expired:
        timeout = await get_cached_user_timeout(server_id=params.server_id, user_id=params.user_id)
        if timeout is None or timeout.expires_at <= utc_now():
            return None
        return timeout

    with pin_clock() as now:
        async with client.get_session() as session:
            loaded = await executors.select_user_timeout(
                session=session,
                server_id=params.server_id,
                user_id=params.user_id,
                include_expired=params.include_expired,
            )
    if loaded is None:
        return None
    if not params.include_expired and loaded.expires_at <= now:
        return None
    return loaded


async def handle_get_user_timeouts(
    *,
    server_id: SnowflakeInput,
    include_expired: bool = False,
) -> list[UserTimeout]:
    """Validates inputs and lists server user timeouts sorted by `expires_at` ascending."""
    params = GetUserTimeoutsInput(server_id=server_id, include_expired=include_expired)

    with pin_clock() as now:
        async with client.get_session() as session:
            rows = await executors.select_server_timeouts(
                session=session,
                server_id=params.server_id,
                include_expired=params.include_expired,
            )
    if params.include_expired:
        return rows
    return [row for row in rows if row.expires_at > now]
