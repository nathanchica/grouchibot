from datetime import datetime, timedelta

from data.common.types import SnowflakeInput, UUIDInput
from data.fame.constants import DEFAULT_FAME_BOARD_LOOKBACK, DEFAULT_FAME_BOARD_PAGE_SIZE
from data.fame.models import FameCard, UserFameTotal
from data.fame.query_handlers import (
    handle_get_fame_card,
    handle_get_user_fame_total,
    handle_get_user_fame_totals,
    handle_has_fame_transaction,
)
from data.fame.types import UserFameTotalsPage


async def get_user_fame_total(
    *,
    server_id: SnowflakeInput,
    user_id: SnowflakeInput,
) -> UserFameTotal | None:
    """Fetches a user's running net fame total record for a server.

    Args:
        server_id: Server Discord snowflake ID.
        user_id: Target user's Discord snowflake ID.

    Returns:
        The persisted `UserFameTotal` row, or `None` if the user has no fame record in `server_id`.
    """
    return await handle_get_user_fame_total(server_id=server_id, user_id=user_id)


async def get_user_fame_totals(
    *,
    server_id: SnowflakeInput,
    curr_time: datetime,
    page: int = 0,
    page_size: int = DEFAULT_FAME_BOARD_PAGE_SIZE,
    lookback: timedelta = DEFAULT_FAME_BOARD_LOOKBACK,
) -> UserFameTotalsPage:
    """Loads one ranked page of server fame totals with recent transaction deltas.

    Args:
        server_id: Server Discord snowflake ID.
        curr_time: Current UTC timestamp used as the upper bound for the `lookback` delta window.
        page: Zero-based page index (clamped to the valid page range).
        page_size: Maximum number of ranked entries per page (must be positive).
        lookback: Positive time window before `curr_time` used to aggregate transaction `delta`
            values.

    Returns:
        A `UserFameTotalsPage` ordered by `total_fame` descending, then `user_id` ascending.
    """
    return await handle_get_user_fame_totals(
        server_id=server_id,
        curr_time=curr_time,
        page=page,
        page_size=page_size,
        lookback=lookback,
    )


async def has_fame_transaction(
    *,
    server_id: SnowflakeInput,
    idempotency_key: str,
) -> bool:
    """Checks whether a fame transaction has already been recorded for an idempotency key.

    Args:
        server_id: Server Discord snowflake ID.
        idempotency_key: Non-empty idempotency key scoped to `server_id`.

    Returns:
        `True` if a matching `FameTransaction` exists, otherwise `False`.
    """
    return await handle_has_fame_transaction(server_id=server_id, idempotency_key=idempotency_key)


async def get_fame_card(
    *,
    card_id: UUIDInput,
    curr_time: datetime,
    include_expired: bool = False,
) -> FameCard | None:
    """Fetches a persisted fame action card by its UUID.

    Args:
        card_id: Fame card UUID (as a `UUID` instance or UUID string).
        curr_time: Current UTC timestamp used to check whether the card has expired.
        include_expired: Whether to return the card even if `expires_at` has passed.

    Returns:
        The `FameCard` with loaded `targets`, or `None` if missing or expired (when
        `include_expired` is `False`).
    """
    return await handle_get_fame_card(card_id=card_id, curr_time=curr_time, include_expired=include_expired)
