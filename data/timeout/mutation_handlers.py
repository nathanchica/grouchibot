from datetime import datetime

from data import client
from data.common.clock import ensure_utc_datetime, pin_clock
from data.common.types import SnowflakeInput
from data.common.validators import normalize_snowflake, validate_bool
from data.timeout import executors
from data.timeout.cache import clear_timeouts_cache, invalidate_server_timeouts_cache
from data.timeout.models import UserTimeout


async def handle_update_user_timeout(
    *,
    server_id: SnowflakeInput,
    user_id: SnowflakeInput,
    moderator_id: SnowflakeInput,
    expires_at: datetime,
) -> UserTimeout:
    """Validates timeout inputs, upserts the timeout transactionally, and invalidates server cache."""
    normalized_server_id = normalize_snowflake(server_id, field_name="server_id")
    normalized_user_id = normalize_snowflake(user_id, field_name="user_id")
    normalized_moderator_id = normalize_snowflake(moderator_id, field_name="moderator_id")
    if normalized_user_id == normalized_moderator_id:
        raise ValueError("user_id and moderator_id must be different")

    normalized_expires_at = ensure_utc_datetime(expires_at)
    with pin_clock() as now:
        if normalized_expires_at <= now:
            raise ValueError("expires_at must be in the future")

        async with client.get_transaction() as session:
            saved = await executors.upsert_user_timeout_row(
                session=session,
                server_id=normalized_server_id,
                user_id=normalized_user_id,
                moderator_id=normalized_moderator_id,
                expires_at=normalized_expires_at,
            )
    invalidate_server_timeouts_cache(server_id=normalized_server_id)
    return saved


async def handle_delete_user_timeout(
    *,
    server_id: SnowflakeInput,
    user_id: SnowflakeInput,
    include_expired: bool = False,
) -> UserTimeout | None:
    """Validates inputs, deletes the timeout row transactionally, and invalidates server cache."""
    normalized_server_id = normalize_snowflake(server_id, field_name="server_id")
    normalized_user_id = normalize_snowflake(user_id, field_name="user_id")
    validated_include_expired = validate_bool(include_expired, field_name="include_expired")

    async with client.get_transaction() as session:
        deleted = await executors.delete_user_timeout_row(
            session=session,
            server_id=normalized_server_id,
            user_id=normalized_user_id,
            include_expired=validated_include_expired,
        )
    invalidate_server_timeouts_cache(server_id=normalized_server_id)
    return deleted


async def handle_delete_expired_user_timeouts() -> int:
    """Deletes expired timeouts across all servers and clears timeout caches when rows are removed."""
    async with client.get_transaction() as session:
        deleted_count = await executors.delete_expired_user_timeout_rows(session=session)
    if deleted_count > 0:
        clear_timeouts_cache()
    return deleted_count
