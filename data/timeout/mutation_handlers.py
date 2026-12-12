from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from data.common.retry import run_transaction
from data.common.types import SnowflakeInput
from data.common.validators import CurrTimeInput
from data.timeout import executors
from data.timeout.cache import (
    apply_cached_user_timeout_delete,
    apply_cached_user_timeout_upsert,
    clear_timeouts_cache,
    get_timeout_cache_token,
    invalidate_server_timeouts_cache,
    prune_cached_expired_user_timeouts,
)
from data.timeout.models import UserTimeout
from data.timeout.validators import DeleteUserTimeoutInput, UpdateUserTimeoutInput


async def handle_update_user_timeout(
    *,
    server_id: SnowflakeInput,
    user_id: SnowflakeInput,
    moderator_id: SnowflakeInput,
    expires_at: datetime,
    curr_time: datetime,
) -> UserTimeout:
    """Validates timeout inputs, upserts the timeout transactionally, and invalidates server cache."""
    params = UpdateUserTimeoutInput(
        server_id=server_id,
        user_id=user_id,
        moderator_id=moderator_id,
        expires_at=expires_at,
        curr_time=curr_time,
    )

    async def _write(session: AsyncSession) -> UserTimeout:
        return await executors.upsert_user_timeout_row(
            session=session,
            server_id=params.server_id,
            user_id=params.user_id,
            moderator_id=params.moderator_id,
            expires_at=params.expires_at,
            curr_time=params.curr_time,
        )

    scope, cache_generation = get_timeout_cache_token()
    try:
        saved = await run_transaction(_write, idempotent=True)
    except BaseException:
        invalidate_server_timeouts_cache(
            server_id=params.server_id,
            scope=scope,
            cache_generation=cache_generation,
        )
        raise
    apply_cached_user_timeout_upsert(
        timeout=saved,
        scope=scope,
        cache_generation=cache_generation,
    )
    return saved


async def handle_delete_user_timeout(
    *,
    server_id: SnowflakeInput,
    user_id: SnowflakeInput,
    curr_time: datetime,
    include_expired: bool = False,
) -> UserTimeout | None:
    """Validates inputs, deletes the timeout row transactionally, and updates server cache."""
    params = DeleteUserTimeoutInput(
        server_id=server_id,
        user_id=user_id,
        curr_time=curr_time,
        include_expired=include_expired,
    )

    async def _write(session: AsyncSession) -> UserTimeout | None:
        return await executors.delete_user_timeout_row(
            session=session,
            server_id=params.server_id,
            user_id=params.user_id,
            curr_time=params.curr_time,
            include_expired=params.include_expired,
        )

    scope, cache_generation = get_timeout_cache_token()
    try:
        deleted = await run_transaction(_write)
    except BaseException:
        invalidate_server_timeouts_cache(
            server_id=params.server_id,
            scope=scope,
            cache_generation=cache_generation,
        )
        raise
    apply_cached_user_timeout_delete(
        server_id=params.server_id,
        user_id=params.user_id,
        scope=scope,
        cache_generation=cache_generation,
    )
    return deleted


async def handle_delete_expired_user_timeouts(*, curr_time: datetime) -> int:
    """Deletes expired timeouts across all servers and prunes cached entries when rows are removed."""
    params = CurrTimeInput(curr_time=curr_time)

    async def _write(session: AsyncSession) -> int:
        return await executors.delete_expired_user_timeout_rows(
            session=session,
            curr_time=params.curr_time,
        )

    scope, cache_generation = get_timeout_cache_token()
    try:
        deleted_count = await run_transaction(_write)
    except BaseException:
        clear_timeouts_cache(scope=scope, cache_generation=cache_generation)
        raise
    if deleted_count > 0:
        prune_cached_expired_user_timeouts(
            curr_time=params.curr_time,
            scope=scope,
            cache_generation=cache_generation,
        )
    return deleted_count
