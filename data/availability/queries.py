from collections.abc import Sequence
from datetime import date

from data.availability.query_handlers import (
    handle_get_user_availability,
    handle_get_users_availability,
)
from data.availability.types import UserAvailabilityBatchEntry, UserAvailabilitySnapshot
from data.common.types import SnowflakeInput


async def get_user_availability(
    *,
    user_id: SnowflakeInput,
    use_cache: bool = True,
) -> UserAvailabilitySnapshot:
    """Returns a user's global weekly availability and special-date overrides.

    Args:
        user_id: User Discord snowflake ID.
        use_cache: Whether to read from the in-memory TTL cache when available.

    Returns:
        Frozen `UserAvailabilitySnapshot` (empty snapshot when no profile is stored).
    """
    return await handle_get_user_availability(user_id=user_id, use_cache=use_cache)


async def get_users_availability(
    *,
    user_ids: Sequence[SnowflakeInput],
    override_start_date: date | None = None,
    override_end_date: date | None = None,
    include_paused: bool = False,
) -> list[UserAvailabilityBatchEntry]:
    """Batch-loads configured timezones, weekly windows, and bounded overrides for multiple users.

    Args:
        user_ids: Sequence of user Discord snowflake IDs (deduplicated preserving order).
        override_start_date: Optional inclusive lower local calendar date bound for overrides.
        override_end_date: Optional inclusive upper local calendar date bound for overrides.
        include_paused: Whether to load weekly windows and overrides for paused profiles.

    Returns:
        List of `UserAvailabilityBatchEntry` items in deduplicated `user_ids` order.
    """
    return await handle_get_users_availability(
        user_ids=user_ids,
        override_start_date=override_start_date,
        override_end_date=override_end_date,
        include_paused=include_paused,
    )
