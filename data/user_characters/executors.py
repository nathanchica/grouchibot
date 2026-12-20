from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import BigInteger, Text, cast, delete, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from data.user_characters.models import UserCharacter


async def select_user_characters(
    *,
    session: AsyncSession,
    user_id: int,
) -> list[UserCharacter]:
    """Selects all `UserCharacter` rows for `user_id` ordered oldest-first.

    Args:
        session: Active SQLAlchemy async session.
        user_id: Normalized user Discord snowflake ID.

    Returns:
        List of `UserCharacter` rows ordered by `created_at` ascending, then `id` ascending.
    """
    statement = (
        select(UserCharacter)
        .where(UserCharacter.user_id == user_id)
        .order_by(UserCharacter.created_at.asc(), UserCharacter.id.asc())
        .execution_options(populate_existing=True)
    )
    result = await session.scalars(statement)
    return list(result.all())


async def select_all_user_characters(*, session: AsyncSession) -> list[UserCharacter]:
    """Selects all registered `UserCharacter` rows across all users.

    Args:
        session: Active SQLAlchemy async session.

    Returns:
        List of all `UserCharacter` rows ordered deterministically by user and registration order.
    """
    statement = (
        select(UserCharacter)
        .order_by(UserCharacter.user_id.asc(), UserCharacter.created_at.asc(), UserCharacter.id.asc())
        .execution_options(populate_existing=True)
    )
    result = await session.scalars(statement)
    return list(result.all())


async def select_all_registered_character_user_ids(*, session: AsyncSession) -> set[int]:
    """Selects all distinct user IDs that have at least one registered character.

    Args:
        session: Active SQLAlchemy async session.

    Returns:
        Set of Discord user snowflake IDs with one or more rows in `user_characters`.
    """
    statement = select(UserCharacter.user_id).distinct()
    result = await session.scalars(statement)
    return set(result.all())


async def select_first_user_characters(
    *,
    session: AsyncSession,
    user_ids: Sequence[int],
) -> dict[int, UserCharacter]:
    """Selects each user's oldest registered `UserCharacter` row in a single query.

    Args:
        session: Active SQLAlchemy async session.
        user_ids: Sequence of normalized user Discord snowflake IDs.

    Returns:
        Mapping of `user_id` to their earliest `UserCharacter` row (`created_at ASC, id ASC`).
    """
    ordered_ids = list(dict.fromkeys(user_ids))
    if not ordered_ids:
        return {}

    statement = (
        select(UserCharacter)
        .distinct(UserCharacter.user_id)
        .where(UserCharacter.user_id.in_(ordered_ids))
        .order_by(
            UserCharacter.user_id.asc(),
            UserCharacter.created_at.asc(),
            UserCharacter.id.asc(),
        )
        .execution_options(populate_existing=True)
    )
    rows = (await session.scalars(statement)).all()
    return {row.user_id: row for row in rows}


async def select_user_character_by_normalized_name(
    *,
    session: AsyncSession,
    normalized_name: str,
) -> UserCharacter | None:
    """Selects a `UserCharacter` row matching `normalized_name` globally, if any.

    Args:
        session: Active SQLAlchemy async session.
        normalized_name: Case-insensitive NFC-normalized lookup key.

    Returns:
        The matching `UserCharacter`, or `None` if no character is registered with that name.
    """
    statement = (
        select(UserCharacter)
        .where(UserCharacter.normalized_name == normalized_name)
        .execution_options(populate_existing=True)
    )
    return await session.scalar(statement)


async def lock_user_characters_for_update(
    *,
    session: AsyncSession,
    user_id: int,
) -> None:
    """Acquires a transaction-scoped PostgreSQL advisory lock for `user_id`'s character list.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        user_id: Normalized user Discord snowflake ID.

    Returns:
        None.
    """
    statement = select(
        func.pg_advisory_xact_lock(
            func.hashtextextended(
                cast(f"user_characters:{user_id}", Text),
                cast(0, BigInteger),
            )
        )
    )
    await session.execute(statement)


async def insert_user_character_row(
    *,
    session: AsyncSession,
    user_id: int,
    name: str,
    normalized_name: str,
    curr_time: datetime,
) -> UserCharacter:
    """Inserts a `user_characters` row and returns the persisted `UserCharacter`.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        user_id: Normalized user Discord snowflake ID.
        name: Display-cased normalized character name.
        normalized_name: Case-insensitive NFC-normalized lookup key.
        curr_time: Current UTC timestamp written to `created_at`.

    Returns:
        The persisted `UserCharacter` row.
    """
    insert_statement = (
        pg_insert(UserCharacter)
        .values(
            user_id=user_id,
            name=name,
            normalized_name=normalized_name,
            created_at=curr_time,
        )
        .returning(UserCharacter)
    )
    statement = select(UserCharacter).from_statement(insert_statement).execution_options(populate_existing=True)
    result = await session.execute(statement)
    return result.scalar_one()


async def delete_user_character_row(
    *,
    session: AsyncSession,
    user_id: int,
    normalized_name: str,
) -> UserCharacter | None:
    """Deletes a `user_characters` row matching `(user_id, normalized_name)` and returns it.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        user_id: Normalized user Discord snowflake ID.
        normalized_name: Case-insensitive NFC-normalized lookup key.

    Returns:
        The deleted `UserCharacter`, or `None` if no matching row existed.
    """
    returning_statement = (
        delete(UserCharacter)
        .where(
            UserCharacter.user_id == user_id,
            UserCharacter.normalized_name == normalized_name,
        )
        .execution_options(synchronize_session=False)
        .returning(
            UserCharacter.id,
            UserCharacter.user_id,
            UserCharacter.name,
            UserCharacter.normalized_name,
            UserCharacter.created_at,
        )
    )
    row = (await session.execute(returning_statement)).one_or_none()
    if row is None:
        return None
    return UserCharacter(
        id=row.id,
        user_id=row.user_id,
        name=row.name,
        normalized_name=row.normalized_name,
        created_at=row.created_at,
    )
