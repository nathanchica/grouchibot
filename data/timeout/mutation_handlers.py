from datetime import datetime

from data import client
from data.common.types import SnowflakeInput
from data.common.validators import CurrTimeInput
from data.timeout import executors
from data.timeout.cache import clear_timeouts_cache, invalidate_server_timeouts_cache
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

    async with client.get_transaction() as session:
        saved = await executors.upsert_user_timeout_row(
            session=session,
            server_id=params.server_id,
            user_id=params.user_id,
            moderator_id=params.moderator_id,
            expires_at=params.expires_at,
            curr_time=params.curr_time,
        )
    invalidate_server_timeouts_cache(server_id=params.server_id)
    return saved


async def handle_delete_user_timeout(
    *,
    server_id: SnowflakeInput,
    user_id: SnowflakeInput,
    curr_time: datetime,
    include_expired: bool = False,
) -> UserTimeout | None:
    """Validates inputs, deletes the timeout row transactionally, and invalidates server cache."""
    params = DeleteUserTimeoutInput(
        server_id=server_id,
        user_id=user_id,
        curr_time=curr_time,
        include_expired=include_expired,
    )

    async with client.get_transaction() as session:
        deleted = await executors.delete_user_timeout_row(
            session=session,
            server_id=params.server_id,
            user_id=params.user_id,
            curr_time=params.curr_time,
            include_expired=params.include_expired,
        )
    invalidate_server_timeouts_cache(server_id=params.server_id)
    return deleted


async def handle_delete_expired_user_timeouts(*, curr_time: datetime) -> int:
    """Deletes expired timeouts across all servers and clears timeout caches when rows are removed."""
    params = CurrTimeInput(curr_time=curr_time)
    async with client.get_transaction() as session:
        deleted_count = await executors.delete_expired_user_timeout_rows(
            session=session,
            curr_time=params.curr_time,
        )
    if deleted_count > 0:
        clear_timeouts_cache()
    return deleted_count
