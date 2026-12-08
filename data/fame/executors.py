from collections.abc import Mapping, Sequence
from datetime import datetime
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from data.fame.models import FameCard, FameTransaction, UserFameTotal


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
    raise NotImplementedError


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
    raise NotImplementedError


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
    raise NotImplementedError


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
    raise NotImplementedError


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
    raise NotImplementedError


async def select_fame_card(
    *,
    session: AsyncSession,
    card_id: UUID,
    curr_time: datetime,
    include_expired: bool = False,
) -> FameCard | None:
    """Selects a `FameCard` with its ordered `targets` relationship loaded.

    Args:
        session: Active SQLAlchemy async session.
        card_id: Normalized card UUID primary key.
        curr_time: Current UTC timestamp used to filter expired cards when `include_expired` is `False`.
        include_expired: When `True`, include expired rows; when `False`, require `expires_at > curr_time`.

    Returns:
        The matching `FameCard` with `targets` loaded, or `None` if missing or expired.
    """
    raise NotImplementedError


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
    raise NotImplementedError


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
    raise NotImplementedError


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
    raise NotImplementedError


async def insert_fame_card(
    *,
    session: AsyncSession,
    card: FameCard,
) -> FameCard:
    """Persists a `FameCard` and its ordered `targets` inside an active transaction.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        card: Constructed `FameCard` instance with populated `targets`.

    Returns:
        The persisted `FameCard` with `targets` loaded.
    """
    raise NotImplementedError


async def delete_expired_fame_card_rows(
    *,
    session: AsyncSession,
    curr_time: datetime,
) -> int:
    """Deletes all `fame_cards` rows where `expires_at <= curr_time`.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        curr_time: Current UTC timestamp used as the expiration cutoff.

    Returns:
        Number of deleted `FameCard` rows.
    """
    raise NotImplementedError
