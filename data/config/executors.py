from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import delete, insert, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from data.common.types import UNSET, UnsetType
from data.config.constants import DEFAULT_EMBED_COLOR, EmbedColor, ServerConfigRoleType
from data.config.models import ServerConfig, ServerConfigRole


async def select_server_config(
    *,
    session: AsyncSession,
    server_id: int,
) -> ServerConfig | None:
    """Selects a `ServerConfig` row with its ordered `roles` relationship loaded.

    Callers reloading inside a write session rely on `populate_existing=True` (or prior
    `session.expire_all()`) so already-loaded `roles` collections are refreshed.

    Args:
        session: Active SQLAlchemy async session.
        server_id: Normalized server Discord snowflake ID.

    Returns:
        The matching `ServerConfig` with `roles` loaded, or `None` if no row exists.
    """
    statement = (
        select(ServerConfig)
        .where(ServerConfig.server_id == server_id)
        .options(selectinload(ServerConfig.roles))
        .execution_options(populate_existing=True)
    )
    return await session.scalar(statement)


async def select_server_configs(
    *,
    session: AsyncSession,
    server_ids: Sequence[int],
) -> list[ServerConfig]:
    """Selects `ServerConfig` rows (with `roles` loaded) for all unique `server_ids`.

    Args:
        session: Active SQLAlchemy async session.
        server_ids: Sequence of normalized server Discord snowflake IDs to load.

    Returns:
        List of matching `ServerConfig` rows with `roles` loaded (empty when `server_ids` is empty).
    """
    unique_ids = list(dict.fromkeys(server_ids))
    if not unique_ids:
        return []
    statement = (
        select(ServerConfig)
        .where(ServerConfig.server_id.in_(unique_ids))
        .options(selectinload(ServerConfig.roles))
        .execution_options(populate_existing=True)
    )
    result = await session.scalars(statement)
    return list(result.all())


async def upsert_server_config_row(
    *,
    session: AsyncSession,
    server_id: int,
    curr_time: datetime,
    embed_color: EmbedColor | UnsetType = UNSET,
    party_divider_role_id: int | UnsetType | None = UNSET,
    fame_emoji_id: str | UnsetType | None = UNSET,
    defame_emoji_id: str | UnsetType | None = UNSET,
) -> ServerConfig:
    """Inserts or partially updates a `server_configs` row for `server_id`.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        server_id: Normalized server Discord snowflake ID.
        curr_time: Current UTC timestamp written to `created_at` (on insert) and `updated_at`.
        embed_color: Validated `EmbedColor` to set, or `UNSET` to leave unchanged on update.
        party_divider_role_id: Divider role ID, `None` to clear, or `UNSET` to leave unchanged.
        fame_emoji_id: Normalized fame emoji, `None` to clear, or `UNSET` to leave unchanged.
        defame_emoji_id: Normalized defame emoji, `None` to clear, or `UNSET` to leave unchanged.

    Returns:
        The persisted `ServerConfig` row (with `roles` loaded).
    """
    optional_updates: dict[str, object] = {}
    if not isinstance(embed_color, UnsetType):
        optional_updates["embed_color"] = embed_color
    if not isinstance(party_divider_role_id, UnsetType):
        optional_updates["party_divider_role_id"] = party_divider_role_id
    if not isinstance(fame_emoji_id, UnsetType):
        optional_updates["fame_emoji_id"] = fame_emoji_id
    if not isinstance(defame_emoji_id, UnsetType):
        optional_updates["defame_emoji_id"] = defame_emoji_id

    insert_values: dict[str, object] = {
        "server_id": server_id,
        "embed_color": DEFAULT_EMBED_COLOR if isinstance(embed_color, UnsetType) else embed_color,
        "created_at": curr_time,
        "updated_at": curr_time,
        **optional_updates,
    }
    insert_statement = pg_insert(ServerConfig).values(**insert_values)
    update_values: dict[str, object] = {
        "updated_at": insert_statement.excluded.updated_at,
        **{col_name: insert_statement.excluded[col_name] for col_name in optional_updates},
    }
    upsert_statement = insert_statement.on_conflict_do_update(
        index_elements=[ServerConfig.server_id],
        set_=update_values,
    ).returning(ServerConfig)
    statement = (
        select(ServerConfig)
        .from_statement(upsert_statement)
        .options(selectinload(ServerConfig.roles))
        .execution_options(populate_existing=True)
    )
    result = await session.execute(statement)
    return result.scalar_one()


async def sync_server_config_roles(
    *,
    session: AsyncSession,
    server_id: int,
    curr_time: datetime,
    admin_role_ids: Sequence[int] | UnsetType = UNSET,
    blocked_role_ids: Sequence[int] | UnsetType = UNSET,
) -> None:
    """Replaces configured admin and/or blocked role rows for `server_id` in `server_config_roles`.

    All replaced role types must be deleted before inserting new rows so swapping a role
    between admin and blocked in one call does not raise `pk_server_config_roles`.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        server_id: Normalized server Discord snowflake ID.
        curr_time: Current UTC timestamp written to `created_at` on newly inserted role rows.
        admin_role_ids: Ordered admin role IDs to persist, or `UNSET` to leave admin roles untouched.
        blocked_role_ids: Ordered blocked role IDs to persist, or `UNSET` to leave blocked roles untouched.

    Returns:
        `None`.
    """
    role_types_to_replace: list[ServerConfigRoleType] = []
    rows_to_insert: list[dict[str, object]] = []

    for role_type, role_ids in (
        (ServerConfigRoleType.ADMIN, admin_role_ids),
        (ServerConfigRoleType.BLOCKED, blocked_role_ids),
    ):
        if isinstance(role_ids, UnsetType):
            continue
        role_types_to_replace.append(role_type)
        rows_to_insert.extend(
            {
                "server_id": server_id,
                "role_id": role_id,
                "role_type": role_type,
                "created_at": curr_time,
            }
            for role_id in role_ids
        )

    if not role_types_to_replace:
        return None

    await session.execute(
        delete(ServerConfigRole)
        .where(
            ServerConfigRole.server_id == server_id,
            ServerConfigRole.role_type.in_(role_types_to_replace),
        )
        .execution_options(synchronize_session=False)
    )
    if rows_to_insert:
        await session.execute(insert(ServerConfigRole).values(rows_to_insert))


async def delete_server_config_row(
    *,
    session: AsyncSession,
    server_id: int,
) -> ServerConfig | None:
    """Deletes a `server_configs` row (cascading to `server_config_roles`) and returns it.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        server_id: Normalized server Discord snowflake ID.

    Returns:
        The deleted `ServerConfig` (with `roles` loaded), or `None` if no row existed.
    """
    statement = (
        select(ServerConfig)
        .where(ServerConfig.server_id == server_id)
        .with_for_update()
        .options(selectinload(ServerConfig.roles))
        .execution_options(populate_existing=True)
    )
    existing = await session.scalar(statement)
    if existing is None:
        return None

    session.expunge(existing)
    await session.execute(
        delete(ServerConfig).where(ServerConfig.server_id == server_id).execution_options(synchronize_session=False)
    )
    return existing
