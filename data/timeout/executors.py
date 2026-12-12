from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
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
    statement = (
        select(UserTimeout)
        .where(UserTimeout.server_id == server_id, UserTimeout.user_id == user_id)
        .execution_options(populate_existing=True)
    )
    if not include_expired:
        statement = statement.where(UserTimeout.expires_at > curr_time)
    return await session.scalar(statement)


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
    statement = select(UserTimeout).where(UserTimeout.server_id == server_id).execution_options(populate_existing=True)
    if not include_expired:
        statement = statement.where(UserTimeout.expires_at > curr_time)
    statement = statement.order_by(UserTimeout.expires_at.asc(), UserTimeout.user_id.asc())
    result = await session.scalars(statement)
    return list(result.all())


async def select_servers_timeouts(
    *,
    session: AsyncSession,
    server_ids: Sequence[int],
    curr_time: datetime,
    include_expired: bool = False,
) -> list[UserTimeout]:
    """Selects `UserTimeout` rows for all unique `server_ids` ordered by server, expiration, and user.

    Args:
        session: Active SQLAlchemy async session.
        server_ids: Sequence of normalized server Discord snowflake IDs to load.
        curr_time: Current UTC timestamp used to filter expired rows when `include_expired` is `False`.
        include_expired: When `True`, include expired rows; when `False`, require `expires_at > curr_time`.

    Returns:
        List of matching `UserTimeout` rows sorted by `server_id`, `expires_at`, and `user_id` ascending.
    """
    unique_ids = list(dict.fromkeys(server_ids))
    if not unique_ids:
        return []
    statement = (
        select(UserTimeout).where(UserTimeout.server_id.in_(unique_ids)).execution_options(populate_existing=True)
    )
    if not include_expired:
        statement = statement.where(UserTimeout.expires_at > curr_time)
    statement = statement.order_by(
        UserTimeout.server_id.asc(),
        UserTimeout.expires_at.asc(),
        UserTimeout.user_id.asc(),
    )
    result = await session.scalars(statement)
    return list(result.all())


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
    insert_statement = pg_insert(UserTimeout).values(
        server_id=server_id,
        user_id=user_id,
        moderator_id=moderator_id,
        expires_at=expires_at,
        created_at=curr_time,
    )
    upsert_statement = insert_statement.on_conflict_do_update(
        index_elements=[UserTimeout.server_id, UserTimeout.user_id],
        set_={
            "moderator_id": insert_statement.excluded.moderator_id,
            "expires_at": insert_statement.excluded.expires_at,
            "created_at": insert_statement.excluded.created_at,
        },
    ).returning(UserTimeout)
    statement = select(UserTimeout).from_statement(upsert_statement).execution_options(populate_existing=True)
    result = await session.execute(statement)
    return result.scalar_one()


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
    delete_statement = (
        delete(UserTimeout)
        .where(UserTimeout.server_id == server_id, UserTimeout.user_id == user_id)
        .execution_options(synchronize_session=False)
    )
    if not include_expired:
        delete_statement = delete_statement.where(UserTimeout.expires_at > curr_time)
    returning_statement = delete_statement.returning(
        UserTimeout.server_id,
        UserTimeout.user_id,
        UserTimeout.moderator_id,
        UserTimeout.created_at,
        UserTimeout.expires_at,
    )
    row = (await session.execute(returning_statement)).one_or_none()
    if row is None:
        return None
    return UserTimeout(
        server_id=row.server_id,
        user_id=row.user_id,
        moderator_id=row.moderator_id,
        created_at=row.created_at,
        expires_at=row.expires_at,
    )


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
    statement = (
        delete(UserTimeout).where(UserTimeout.expires_at <= curr_time).execution_options(synchronize_session=False)
    )
    result = await session.execute(statement)
    return int(result.rowcount or 0)
