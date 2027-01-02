from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import delete, insert, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from data.daily_levelup.models import ServerDailyLevelupConfig, ServerDailyLevelupRole
from domain.daily_levelup.constants import DEFAULT_DAILY_LEVELUP_SHOW_STREAKS
from utils.types import UNSET, UnsetType


async def select_daily_levelup_config(
    *,
    session: AsyncSession,
    server_id: int,
) -> ServerDailyLevelupConfig | None:
    """Selects a `ServerDailyLevelupConfig` row with its ordered `roles` relationship loaded.

    Args:
        session: Active SQLAlchemy async session.
        server_id: Normalized server Discord snowflake ID.

    Returns:
        The matching `ServerDailyLevelupConfig` with `roles` loaded, or `None` if no row exists.
    """
    statement = (
        select(ServerDailyLevelupConfig)
        .where(ServerDailyLevelupConfig.server_id == server_id)
        .options(selectinload(ServerDailyLevelupConfig.roles))
        .execution_options(populate_existing=True)
    )
    return await session.scalar(statement)


async def select_active_daily_levelup_configs(*, session: AsyncSession) -> list[ServerDailyLevelupConfig]:
    """Selects all active `ServerDailyLevelupConfig` rows (channel set and at least one allowed role).

    Args:
        session: Active SQLAlchemy async session.

    Returns:
        List of active `ServerDailyLevelupConfig` rows with `roles` loaded, ordered by `server_id`.
    """
    # Require both a destination channel and at least one allowlisted role before considering a server active.
    statement = (
        select(ServerDailyLevelupConfig)
        .where(
            ServerDailyLevelupConfig.channel_id.is_not(None),
            ServerDailyLevelupConfig.roles.any(),
        )
        .order_by(ServerDailyLevelupConfig.server_id.asc())
        .options(selectinload(ServerDailyLevelupConfig.roles))
        .execution_options(populate_existing=True)
    )
    result = await session.scalars(statement)
    return list(result.all())


async def upsert_daily_levelup_config_row(
    *,
    session: AsyncSession,
    server_id: int,
    curr_time: datetime,
    channel_id: int | UnsetType | None = UNSET,
    message: str | UnsetType | None = UNSET,
    show_streaks: bool | UnsetType = UNSET,
) -> ServerDailyLevelupConfig:
    """Inserts or partially updates a `server_daily_levelup_configs` row for `server_id`.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        server_id: Normalized server Discord snowflake ID.
        curr_time: Current UTC timestamp written to `created_at` (on insert) and `updated_at`.
        channel_id: Target Discord channel ID, `None` to clear, or `UNSET` to leave unchanged on update.
        message: Trimmed custom announcement description, `None` to clear, or `UNSET` to leave unchanged.
        show_streaks: Whether to display level-up streaks on cards, or `UNSET` to leave unchanged.

    Returns:
        The persisted `ServerDailyLevelupConfig` row (with `roles` loaded).
    """
    # Step 1: Collect only explicitly provided optional fields so UNSET fields stay untouched on update.
    optional_updates: dict[str, object] = {}
    if not isinstance(channel_id, UnsetType):
        optional_updates["channel_id"] = channel_id
    if not isinstance(message, UnsetType):
        optional_updates["message"] = message
    if not isinstance(show_streaks, UnsetType):
        optional_updates["show_streaks"] = show_streaks

    # Step 2: Build PostgreSQL INSERT ... ON CONFLICT DO UPDATE and return the updated row with roles loaded.
    # Supply the default show_streaks value for new rows while only updating it on conflict when explicitly passed.
    insert_values: dict[str, object] = {
        "server_id": server_id,
        "show_streaks": DEFAULT_DAILY_LEVELUP_SHOW_STREAKS,
        "created_at": curr_time,
        "updated_at": curr_time,
        **optional_updates,
    }
    insert_statement = pg_insert(ServerDailyLevelupConfig).values(**insert_values)
    update_values: dict[str, object] = {
        "updated_at": insert_statement.excluded.updated_at,
        **{col_name: insert_statement.excluded[col_name] for col_name in optional_updates},
    }
    upsert_statement = insert_statement.on_conflict_do_update(
        index_elements=[ServerDailyLevelupConfig.server_id],
        set_=update_values,
    ).returning(ServerDailyLevelupConfig)
    statement = (
        select(ServerDailyLevelupConfig)
        .from_statement(upsert_statement)
        .options(selectinload(ServerDailyLevelupConfig.roles))
        .execution_options(populate_existing=True)
    )
    result = await session.execute(statement)
    return result.scalar_one()


async def sync_daily_levelup_roles(
    *,
    session: AsyncSession,
    server_id: int,
    curr_time: datetime,
    allowed_role_ids: Sequence[int] | UnsetType = UNSET,
) -> None:
    """Replaces configured allowed role rows for `server_id` in `server_daily_levelup_roles`.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        server_id: Normalized server Discord snowflake ID.
        curr_time: Current UTC timestamp written to `created_at` on newly inserted role rows.
        allowed_role_ids: Ordered allowed role IDs to persist, or `UNSET` to leave roles untouched.

    Returns:
        `None`.
    """
    if isinstance(allowed_role_ids, UnsetType):
        return None

    # Delete all existing roles for this server before inserting the replacement list in order.
    await session.execute(
        delete(ServerDailyLevelupRole)
        .where(ServerDailyLevelupRole.server_id == server_id)
        .execution_options(synchronize_session=False)
    )
    if allowed_role_ids:
        rows_to_insert = [
            {
                "server_id": server_id,
                "role_id": role_id,
                "created_at": curr_time,
            }
            for role_id in allowed_role_ids
        ]
        await session.execute(insert(ServerDailyLevelupRole).values(rows_to_insert))


async def delete_daily_levelup_config_row(
    *,
    session: AsyncSession,
    server_id: int,
) -> ServerDailyLevelupConfig | None:
    """Deletes a `server_daily_levelup_configs` row (cascading to `server_daily_levelup_roles`) and returns it.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        server_id: Normalized server Discord snowflake ID.

    Returns:
        The deleted `ServerDailyLevelupConfig` (with `roles` loaded), or `None` if no row existed.
    """
    # Step 1: Lock the parent row and load its roles before deleting so callers can inspect what was removed.
    statement = (
        select(ServerDailyLevelupConfig)
        .where(ServerDailyLevelupConfig.server_id == server_id)
        .with_for_update()
        .options(selectinload(ServerDailyLevelupConfig.roles))
        .execution_options(populate_existing=True)
    )
    existing = await session.scalar(statement)
    if existing is None:
        return None

    # Step 2: Detach the loaded snapshot before issuing the DELETE (child role rows cascade in Postgres).
    session.expunge(existing)
    await session.execute(
        delete(ServerDailyLevelupConfig)
        .where(ServerDailyLevelupConfig.server_id == server_id)
        .execution_options(synchronize_session=False)
    )
    return existing
