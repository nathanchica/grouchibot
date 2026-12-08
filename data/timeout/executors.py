from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from data.timeout.models import UserTimeout


async def select_user_timeout(
    *,
    session: AsyncSession,
    server_id: int,
    user_id: int,
    curr_time: datetime,
    include_expired: bool = False,
) -> UserTimeout | None:
    """Selects a `UserTimeout` row for `(server_id, user_id)`.

    Args:
        session: Active SQLAlchemy async session.
        server_id: Normalized server Discord snowflake ID.
        user_id: Normalized target user Discord snowflake ID.
        curr_time: Current UTC timestamp used to filter expired rows when `include_expired` is `False`.
        include_expired: When `True`, include expired rows; when `False`, require `expires_at > curr_time`.

    Returns:
        The matching `UserTimeout`, or `None` if missing or expired.
    """
    raise NotImplementedError


async def select_server_timeouts(
    *,
    session: AsyncSession,
    server_id: int,
    curr_time: datetime,
    include_expired: bool = False,
) -> list[UserTimeout]:
    """Selects `UserTimeout` rows for `server_id` ordered by `expires_at` ascending.

    Args:
        session: Active SQLAlchemy async session.
        server_id: Normalized server Discord snowflake ID.
        curr_time: Current UTC timestamp used to filter expired rows when `include_expired` is `False`.
        include_expired: When `True`, include expired rows; when `False`, require `expires_at > curr_time`.

    Returns:
        List of matching `UserTimeout` rows sorted by `expires_at` ascending.
    """
    raise NotImplementedError


async def upsert_user_timeout_row(
    *,
    session: AsyncSession,
    server_id: int,
    user_id: int,
    moderator_id: int,
    expires_at: datetime,
    curr_time: datetime,
) -> UserTimeout:
    """Inserts or overwrites a `user_timeouts` row for `(server_id, user_id)`.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        server_id: Normalized server Discord snowflake ID.
        user_id: Normalized target user Discord snowflake ID.
        moderator_id: Normalized moderator Discord snowflake ID.
        expires_at: UTC expiration timestamp written to `expires_at`.
        curr_time: Current UTC timestamp written to `created_at`.

    Returns:
        The persisted `UserTimeout` row.
    """
    raise NotImplementedError


async def delete_user_timeout_row(
    *,
    session: AsyncSession,
    server_id: int,
    user_id: int,
    curr_time: datetime,
    include_expired: bool = False,
) -> UserTimeout | None:
    """Deletes a `user_timeouts` row for `(server_id, user_id)` and returns it if deleted.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        server_id: Normalized server Discord snowflake ID.
        user_id: Normalized target user Discord snowflake ID.
        curr_time: Current UTC timestamp used to filter expired rows when `include_expired` is `False`.
        include_expired: When `True`, delete even if expired; when `False`, delete only if `expires_at > curr_time`.

    Returns:
        The deleted `UserTimeout` row, or `None` if no matching row was deleted.
    """
    raise NotImplementedError


async def delete_expired_user_timeout_rows(
    *,
    session: AsyncSession,
    curr_time: datetime,
) -> int:
    """Deletes all `user_timeouts` rows where `expires_at <= curr_time`.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        curr_time: Current UTC timestamp used as the expiration cutoff.

    Returns:
        Number of deleted rows.
    """
    raise NotImplementedError
