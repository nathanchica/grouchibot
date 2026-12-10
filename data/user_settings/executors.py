from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from data.common.types import UNSET, UnsetType
from data.user_settings.models import UserSettings


async def select_user_settings(
    *,
    session: AsyncSession,
    user_id: int,
) -> UserSettings | None:
    """Selects a `UserSettings` row for `user_id`.

    Args:
        session: Active SQLAlchemy async session.
        user_id: Normalized user Discord snowflake ID.

    Returns:
        The matching `UserSettings`, or `None` if no row exists.
    """
    statement = select(UserSettings).where(UserSettings.user_id == user_id).execution_options(populate_existing=True)
    return await session.scalar(statement)


async def upsert_user_settings_row(
    *,
    session: AsyncSession,
    user_id: int,
    curr_time: datetime,
    timezone: str | UnsetType | None = UNSET,
) -> UserSettings:
    """Inserts or partially updates a `user_settings` row for `user_id`.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        user_id: Normalized user Discord snowflake ID.
        curr_time: Current UTC timestamp written to `created_at` (on insert) and `updated_at`.
        timezone: Canonical IANA timezone string, `None` to clear, or `UNSET` to leave unchanged.

    Returns:
        The persisted `UserSettings` row.
    """
    optional_updates: dict[str, object] = {}
    if not isinstance(timezone, UnsetType):
        optional_updates["timezone"] = timezone

    insert_values: dict[str, object] = {
        "user_id": user_id,
        "created_at": curr_time,
        "updated_at": curr_time,
        **optional_updates,
    }
    insert_statement = pg_insert(UserSettings).values(**insert_values)
    update_values: dict[str, object] = {
        "updated_at": insert_statement.excluded.updated_at,
        **{col_name: insert_statement.excluded[col_name] for col_name in optional_updates},
    }
    upsert_statement = insert_statement.on_conflict_do_update(
        index_elements=[UserSettings.user_id],
        set_=update_values,
    ).returning(UserSettings)
    statement = select(UserSettings).from_statement(upsert_statement).execution_options(populate_existing=True)
    result = await session.execute(statement)
    return result.scalar_one()


async def delete_user_settings_row(
    *,
    session: AsyncSession,
    user_id: int,
) -> UserSettings | None:
    """Deletes a `user_settings` row for `user_id` and returns it.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        user_id: Normalized user Discord snowflake ID.

    Returns:
        The deleted `UserSettings`, or `None` if no row existed.
    """
    returning_statement = (
        delete(UserSettings)
        .where(UserSettings.user_id == user_id)
        .execution_options(synchronize_session=False)
        .returning(
            UserSettings.user_id,
            UserSettings.timezone,
            UserSettings.created_at,
            UserSettings.updated_at,
        )
    )
    row = (await session.execute(returning_statement)).one_or_none()
    if row is None:
        return None
    return UserSettings(
        user_id=row.user_id,
        timezone=row.timezone,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


async def lock_user_settings_for_update(
    *,
    session: AsyncSession,
    user_id: int,
) -> UserSettings | None:
    """Locks and returns a `UserSettings` row for `user_id` with `FOR UPDATE`.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        user_id: Normalized user Discord snowflake ID.

    Returns:
        The locked `UserSettings` row, or `None` if no row exists.
    """
    statement = (
        select(UserSettings)
        .where(UserSettings.user_id == user_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return await session.scalar(statement)


async def lock_user_settings_rows_for_update(
    *,
    session: AsyncSession,
    user_ids: Sequence[int],
) -> list[int]:
    """Locks existing `user_settings` rows in ascending `user_id` order with `FOR UPDATE`.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        user_ids: Sequence of normalized user Discord snowflake IDs to lock.

    Returns:
        Sorted list of locked `user_id` values present in `user_settings`.
    """
    ordered_ids = sorted(set(user_ids))
    if not ordered_ids:
        return []

    statement = (
        select(UserSettings.user_id)
        .where(UserSettings.user_id.in_(ordered_ids))
        .order_by(UserSettings.user_id.asc())
        .with_for_update()
    )
    result = await session.scalars(statement)
    return list(result.all())
