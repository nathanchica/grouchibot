import logging

import discord
from motor.motor_asyncio import AsyncIOMotorDatabase

from db.constants import DEFAULT_EMBED_COLOR
from db.models import ServerConfig
from db.server_config import get_server_config
from services.errors import AdminPermissionError
from utils.perms import is_server_admin

logger = logging.getLogger(__name__)


async def get_embed_color(
    *,
    db: AsyncIOMotorDatabase,
    guild_id: int | None,
) -> int:
    """Returns the configured embed hex color for `guild_id`, or the default color."""
    if guild_id is None:
        return DEFAULT_EMBED_COLOR.hex_value
    try:
        config = await get_server_config(db=db, server_id=str(guild_id))
        return config.embed_color.hex_value
    except Exception:
        logger.warning(
            "Failed to load server config embed color for server %s; using default",
            guild_id,
            exc_info=True,
        )
        return DEFAULT_EMBED_COLOR.hex_value


async def authorize_server_admin(
    *,
    db: AsyncIOMotorDatabase,
    guild_id: int,
    user: discord.User | discord.Member,
) -> ServerConfig:
    """Loads server config and verifies whether `user` is authorized for server admin actions.

    Raises `AdminPermissionError` when `user` lacks server admin access.
    """
    config = await get_server_config(db=db, server_id=str(guild_id))
    if not is_server_admin(user=user, admin_role_ids=config.admin_role_ids):
        raise AdminPermissionError()
    return config


def is_role_at_or_above(*, role: discord.Role, other: discord.Role) -> bool:
    """Returns True when `role` is at or above `other` in guild role hierarchy."""
    if isinstance(role, discord.Role) and isinstance(other, discord.Role):
        return role >= other
    return role.position >= other.position
