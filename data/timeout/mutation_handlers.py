from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from data.common.validators import CurrTimeInput
from data.timeout import executors
from data.timeout.cache import (
    delete_user_timeout_through_cache,
    prune_expired_user_timeouts_through_cache,
    save_user_timeout_through_cache,
)
from data.timeout.models import UserTimeout
from data.timeout.validators import DeleteUserTimeoutInput, UpdateUserTimeoutInput


async def handle_update_user_timeout(
    *,
    server_id: int,
    user_id: int,
    moderator_id: int,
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

    return await save_user_timeout_through_cache(
        server_id=params.server_id,
        operation=_write,
        idempotent=True,
    )


async def handle_delete_user_timeout(
    *,
    server_id: int,
    user_id: int,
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

    return await delete_user_timeout_through_cache(
        server_id=params.server_id,
        user_id=params.user_id,
        operation=_write,
    )


async def handle_delete_expired_user_timeouts(*, curr_time: datetime) -> int:
    """Deletes expired timeouts across all servers and prunes cached entries when rows are removed."""
    params = CurrTimeInput(curr_time=curr_time)

    async def _write(session: AsyncSession) -> int:
        return await executors.delete_expired_user_timeout_rows(
            session=session,
            curr_time=params.curr_time,
        )

    return await prune_expired_user_timeouts_through_cache(
        curr_time=params.curr_time,
        operation=_write,
    )
