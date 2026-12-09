from collections.abc import Mapping, Sequence
from datetime import datetime

from sqlalchemy import exists, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from data.fame.models import FameMessage, FameTransaction, UserFameTotal


async def select_user_fame_total(
    *,
    session: AsyncSession,
    server_id: int,
    user_id: int,
) -> UserFameTotal | None:
    """Selects a `UserFameTotal` row for `(server_id, user_id)`.

    Args:
        session: Active SQLAlchemy async session.
        server_id: Normalized server Discord snowflake ID.
        user_id: Normalized target user Discord snowflake ID.

    Returns:
        The matching `UserFameTotal`, or `None` if no row exists.
    """
    statement = (
        select(UserFameTotal)
        .where(UserFameTotal.server_id == server_id, UserFameTotal.user_id == user_id)
        .execution_options(populate_existing=True)
    )
    return await session.scalar(statement)


async def count_server_fame_totals(
    *,
    session: AsyncSession,
    server_id: int,
) -> int:
    """Counts tracked `user_fame_totals` rows for `server_id`.

    Args:
        session: Active SQLAlchemy async session.
        server_id: Normalized server Discord snowflake ID.

    Returns:
        Total number of users with fame records in `server_id`.
    """
    statement = select(func.count()).select_from(UserFameTotal).where(UserFameTotal.server_id == server_id)
    count = await session.scalar(statement)
    return int(count or 0)


async def select_server_fame_totals_page(
    *,
    session: AsyncSession,
    server_id: int,
    offset: int,
    limit: int,
) -> list[tuple[int, int]]:
    """Selects one ranked slice of `(user_id, total_fame)` pairs ordered descending by fame.

    Args:
        session: Active SQLAlchemy async session.
        server_id: Normalized server Discord snowflake ID.
        offset: Zero-based SQL row offset.
        limit: Maximum number of rows to return.

    Returns:
        List of `(user_id, total_fame)` tuples ordered by `total_fame` descending, then
        `user_id` ascending.
    """
    statement = (
        select(UserFameTotal.user_id, UserFameTotal.total_fame)
        .where(UserFameTotal.server_id == server_id)
        .order_by(UserFameTotal.total_fame.desc(), UserFameTotal.user_id.asc())
        .offset(offset)
        .limit(limit)
    )
    result = await session.execute(statement)
    return [(int(user_id), int(total_fame)) for user_id, total_fame in result.all()]


async def select_fame_deltas_for_users(
    *,
    session: AsyncSession,
    server_id: int,
    user_ids: Sequence[int],
    since: datetime,
    until: datetime,
) -> dict[int, int]:
    """Aggregates net fame transaction deltas in `[since, until]` for `user_ids`.

    Args:
        session: Active SQLAlchemy async session.
        server_id: Normalized server Discord snowflake ID.
        user_ids: Sequence of target receiver user IDs to aggregate.
        since: Inclusive UTC lower bound on `FameTransaction.timestamp`.
        until: Inclusive UTC upper bound on `FameTransaction.timestamp`.

    Returns:
        Mapping of `{receiver_id: net_delta}` for users with matching transactions
        where `since <= timestamp <= until`.
    """
    if not user_ids:
        return {}
    unique_user_ids = list(dict.fromkeys(user_ids))
    statement = (
        select(FameTransaction.receiver_id, func.sum(FameTransaction.amount))
        .where(
            FameTransaction.server_id == server_id,
            FameTransaction.receiver_id.in_(unique_user_ids),
            FameTransaction.timestamp >= since,
            FameTransaction.timestamp <= until,
        )
        .group_by(FameTransaction.receiver_id)
    )
    result = await session.execute(statement)
    return {int(receiver_id): int(net_delta) for receiver_id, net_delta in result.all()}


async def select_fame_transaction_exists(
    *,
    session: AsyncSession,
    server_id: int,
    idempotency_key: str,
) -> bool:
    """Checks whether any `fame_transactions` row exists for `(server_id, idempotency_key)`.

    Args:
        session: Active SQLAlchemy async session.
        server_id: Normalized server Discord snowflake ID.
        idempotency_key: Normalized non-empty idempotency key.

    Returns:
        `True` if a matching row exists, otherwise `False`.
    """
    statement = select(
        exists().where(
            FameTransaction.server_id == server_id,
            FameTransaction.idempotency_key == idempotency_key,
        )
    )
    return bool(await session.scalar(statement))


async def select_fame_message(
    *,
    session: AsyncSession,
    message_id: int,
) -> FameMessage | None:
    """Selects a `FameMessage` with its ordered `targets` relationship loaded.

    Args:
        session: Active SQLAlchemy async session.
        message_id: Normalized Discord message snowflake ID.

    Returns:
        The matching `FameMessage` with `targets` loaded, or `None` if missing.
    """
    statement = (
        select(FameMessage)
        .where(FameMessage.message_id == message_id)
        .options(selectinload(FameMessage.targets))
        .execution_options(populate_existing=True)
    )
    return await session.scalar(statement)


async def insert_fame_transactions(
    *,
    session: AsyncSession,
    transactions: Sequence[FameTransaction],
) -> None:
    """Inserts one or more `FameTransaction` audit rows inside an active transaction.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        transactions: Sequence of `FameTransaction` ORM instances to persist.

    Returns:
        `None`.
    """
    if not transactions:
        return None
    session.add_all(transactions)
    await session.flush()


async def increment_user_fame_totals(
    *,
    session: AsyncSession,
    server_id: int,
    user_ids: Sequence[int],
    delta: int,
    curr_time: datetime,
) -> dict[int, int]:
    """Atomically upserts and increments `user_fame_totals.total_fame` by `delta` for `user_ids`.

    Must lock/upsert target rows in deterministic sorted `user_id` order so concurrent
    multi-user fame adjustments cannot deadlock.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        server_id: Normalized server Discord snowflake ID.
        user_ids: Ordered sequence of unique target user IDs.
        delta: Signed integer delta added to each user's running `total_fame`.
        curr_time: Current UTC timestamp written to `last_famed_at`.

    Returns:
        Mapping of `{user_id: new_total_fame}` after the upsert.
    """
    if not user_ids:
        return {}
    sorted_user_ids = sorted(set(user_ids))
    rows = [
        {
            "server_id": server_id,
            "user_id": user_id,
            "total_fame": delta,
            "last_famed_at": curr_time,
        }
        for user_id in sorted_user_ids
    ]
    insert_statement = pg_insert(UserFameTotal).values(rows)
    statement = insert_statement.on_conflict_do_update(
        index_elements=[UserFameTotal.server_id, UserFameTotal.user_id],
        set_={
            "total_fame": UserFameTotal.total_fame + insert_statement.excluded.total_fame,
            "last_famed_at": insert_statement.excluded.last_famed_at,
        },
    ).returning(UserFameTotal.user_id, UserFameTotal.total_fame)
    result = await session.execute(statement)
    return {int(user_id): int(total_fame) for user_id, total_fame in result.all()}


async def overwrite_user_fame_totals(
    *,
    session: AsyncSession,
    server_id: int,
    fame_by_user_id: Mapping[int, int],
    curr_time: datetime,
) -> dict[int, int]:
    """Atomically upserts and overwrites `user_fame_totals.total_fame` and returns prior totals.

    Must lock/upsert target rows in deterministic sorted `user_id` order so concurrent
    multi-user fame updates cannot deadlock.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        server_id: Normalized server Discord snowflake ID.
        fame_by_user_id: Mapping of `{user_id: new_total_fame}` to write.
        curr_time: Current UTC timestamp written to `last_famed_at`.

    Returns:
        Mapping of `{user_id: previous_total_fame}` prior to the overwrite (0 for newly inserted
        rows).
    """
    if not fame_by_user_id:
        return {}

    sorted_user_ids = sorted(fame_by_user_id)
    seed_rows = [
        {
            "server_id": server_id,
            "user_id": user_id,
            "total_fame": 0,
            "last_famed_at": curr_time,
        }
        for user_id in sorted_user_ids
    ]
    seed_statement = (
        pg_insert(UserFameTotal)
        .values(seed_rows)
        .on_conflict_do_nothing(index_elements=[UserFameTotal.server_id, UserFameTotal.user_id])
    )
    await session.execute(seed_statement)

    lock_statement = (
        select(UserFameTotal.user_id, UserFameTotal.total_fame)
        .where(
            UserFameTotal.server_id == server_id,
            UserFameTotal.user_id.in_(sorted_user_ids),
        )
        .order_by(UserFameTotal.user_id.asc())
        .with_for_update()
    )
    locked_result = await session.execute(lock_statement)
    previous_totals = {int(user_id): int(total_fame) for user_id, total_fame in locked_result.all()}

    overwrite_rows = [
        {
            "server_id": server_id,
            "user_id": user_id,
            "total_fame": fame_by_user_id[user_id],
            "last_famed_at": curr_time,
        }
        for user_id in sorted_user_ids
    ]
    insert_statement = pg_insert(UserFameTotal).values(overwrite_rows)
    overwrite_statement = insert_statement.on_conflict_do_update(
        index_elements=[UserFameTotal.server_id, UserFameTotal.user_id],
        set_={
            "total_fame": insert_statement.excluded.total_fame,
            "last_famed_at": insert_statement.excluded.last_famed_at,
        },
    )
    await session.execute(overwrite_statement)
    return {user_id: previous_totals.get(user_id, 0) for user_id in sorted_user_ids}


async def insert_fame_message(
    *,
    session: AsyncSession,
    fame_message: FameMessage,
) -> FameMessage:
    """Persists a `FameMessage` and its ordered `targets` inside an active transaction.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        fame_message: Constructed `FameMessage` instance with populated `targets`.

    Returns:
        The persisted `FameMessage` with `targets` loaded.
    """
    session.add(fame_message)
    await session.flush()
    statement = (
        select(FameMessage)
        .where(FameMessage.message_id == fame_message.message_id)
        .options(selectinload(FameMessage.targets))
        .execution_options(populate_existing=True)
    )
    result = await session.execute(statement)
    return result.scalar_one()


async def increment_fame_message_join_count(
    *,
    session: AsyncSession,
    message_id: int,
    delta: int = 1,
) -> int:
    """Atomically increments `fame_messages.join_count` by `delta` and returns the new count.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        message_id: Normalized Discord message snowflake ID.
        delta: Integer increment added to `join_count`.

    Returns:
        Updated `join_count` value for `message_id`.
    """
    statement = (
        update(FameMessage)
        .where(FameMessage.message_id == message_id)
        .values(join_count=FameMessage.join_count + delta)
        .returning(FameMessage.join_count)
    )
    result = await session.execute(statement)
    return int(result.scalar_one())
