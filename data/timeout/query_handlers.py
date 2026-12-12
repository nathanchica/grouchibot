from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from data.common.retry import run_read
from data.common.types import SnowflakeInput
from data.timeout import executors
from data.timeout.cache import get_cached_server_timeouts, get_cached_user_timeout
from data.timeout.models import UserTimeout
from data.timeout.validators import GetUserTimeoutInput, GetUserTimeoutsInput


async def handle_get_user_timeout(
    *,
    server_id: SnowflakeInput,
    user_id: SnowflakeInput,
    curr_time: datetime,
    include_expired: bool = False,
    use_cache: bool = True,
) -> UserTimeout | None:
    """Validates inputs and returns a user's timeout from cache or PostgreSQL."""
    params = GetUserTimeoutInput(
        server_id=server_id,
        user_id=user_id,
        curr_time=curr_time,
        include_expired=include_expired,
        use_cache=use_cache,
    )

    if params.use_cache and not params.include_expired:
        timeout = await get_cached_user_timeout(
            server_id=params.server_id,
            user_id=params.user_id,
            curr_time=params.curr_time,
        )
        if timeout is None or timeout.expires_at <= params.curr_time:
            return None
        return timeout

    async def _read(session: AsyncSession) -> UserTimeout | None:
        return await executors.select_user_timeout(
            session=session,
            server_id=params.server_id,
            user_id=params.user_id,
            curr_time=params.curr_time,
            include_expired=params.include_expired,
        )

    loaded = await run_read(_read)
    if loaded is None:
        return None
    if not params.include_expired and loaded.expires_at <= params.curr_time:
        return None
    return loaded


async def handle_get_user_timeouts(
    *,
    server_id: SnowflakeInput,
    curr_time: datetime,
    include_expired: bool = False,
    use_cache: bool = True,
) -> list[UserTimeout]:
    """Validates inputs and lists server user timeouts sorted by `expires_at` ascending."""
    params = GetUserTimeoutsInput(
        server_id=server_id,
        curr_time=curr_time,
        include_expired=include_expired,
        use_cache=use_cache,
    )

    if params.use_cache and not params.include_expired:
        cached_map = await get_cached_server_timeouts(
            server_id=params.server_id,
            curr_time=params.curr_time,
        )
        return sorted(cached_map.values(), key=lambda row: (row.expires_at, row.user_id))

    async def _read(session: AsyncSession) -> list[UserTimeout]:
        return await executors.select_server_timeouts(
            session=session,
            server_id=params.server_id,
            curr_time=params.curr_time,
            include_expired=params.include_expired,
        )

    rows = await run_read(_read)
    if params.include_expired:
        return rows
    return [row for row in rows if row.expires_at > params.curr_time]
