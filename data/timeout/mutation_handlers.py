from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from data import client
from data.common.cache import should_invalidate_cache_on_error
from data.common.retry import run_transaction
from data.common.types import SnowflakeInput
from data.common.validators import CurrTimeInput
from data.timeout import executors
from data.timeout.cache import (
    clear_user_timeout_cache,
    delete_cached_user_timeout,
    prune_cached_expired_user_timeouts,
    put_cached_user_timeout,
    run_user_timeout_mutation,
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
    """Validates timeout inputs, upserts the timeout transactionally, and writes through to cache."""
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

    return await run_user_timeout_mutation(
        server_id=params.server_id,
        operation=_write,
        on_commit=lambda saved, scope: put_cached_user_timeout(timeout=saved, scope=scope),
        idempotent=True,
    )


async def handle_delete_user_timeout(
    *,
    server_id: SnowflakeInput,
    user_id: SnowflakeInput,
    curr_time: datetime,
    include_expired: bool = False,
) -> UserTimeout | None:
    """Validates inputs, deletes the timeout row transactionally, and writes through to cache."""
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

    return await run_user_timeout_mutation(
        server_id=params.server_id,
        operation=_write,
        on_commit=lambda _deleted, scope: delete_cached_user_timeout(
            server_id=params.server_id,
            user_id=params.user_id,
            scope=scope,
        ),
    )


async def handle_delete_expired_user_timeouts(*, curr_time: datetime) -> int:
    """Deletes expired timeouts across all servers and prunes cached entries when rows are removed."""
    params = CurrTimeInput(curr_time=curr_time)

    async def _write(session: AsyncSession) -> int:
        return await executors.delete_expired_user_timeout_rows(
            session=session,
            curr_time=params.curr_time,
        )

    scope = client.get_client_cache_scope()
    try:
        deleted_count = await run_transaction(_write)
    except BaseException as err:
        if should_invalidate_cache_on_error(exc=err):
            clear_user_timeout_cache(scope=scope)
        raise
    if deleted_count > 0:
        prune_cached_expired_user_timeouts(curr_time=params.curr_time, scope=scope)
    return deleted_count
