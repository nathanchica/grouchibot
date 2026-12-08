from collections.abc import Sequence
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from data.common.types import UNSET, UnsetType
from data.config.constants import EmbedColor
from data.config.models import ServerConfig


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
    raise NotImplementedError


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
    raise NotImplementedError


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
    raise NotImplementedError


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
    raise NotImplementedError
