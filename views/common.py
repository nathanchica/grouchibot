import logging
from typing import Final

import discord
from motor.motor_asyncio import AsyncIOMotorDatabase

from db import ServerConfig, TimeoutLookupError, fetch_active_timeout, get_server_config, is_database_error
from utils.constants import (
    ADMIN_PERMISSION_ERROR,
    CONFIG_LOAD_ERROR,
    GENERIC_ERROR,
    GUILD_ONLY_ERROR,
)
from utils.interactions import send_ephemeral_notice
from utils.perms import is_server_admin
from utils.timeouts import format_timeout_notice

logger = logging.getLogger(__name__)

CALLER_ONLY_CONTROL_ERROR: Final[str] = "Only the admin who ran this command can use these controls."


def sanitize_db_error_message(*, err: BaseException, fallback: str) -> str:
    """Returns GENERIC_ERROR for database/connectivity errors, or `fallback` otherwise."""
    return GENERIC_ERROR if is_database_error(exc=err) else fallback


async def authorize_caller_interaction(
    *,
    interaction: discord.Interaction,
    author_id: int,
    db: AsyncIOMotorDatabase,
) -> bool:
    """Verifies guild, caller identity, and active timeout status without checking admin permissions."""
    if interaction.guild is None:
        await send_ephemeral_notice(interaction=interaction, message=GUILD_ONLY_ERROR)
        return False

    if interaction.user.id != author_id:
        await send_ephemeral_notice(interaction=interaction, message=CALLER_ONLY_CONTROL_ERROR)
        return False

    try:
        timeout = await fetch_active_timeout(
            db=db,
            guild_id=interaction.guild.id,
            user_id=interaction.user.id,
        )
    except TimeoutLookupError:
        await send_ephemeral_notice(interaction=interaction, message=GENERIC_ERROR)
        return False
    if timeout is not None:
        await send_ephemeral_notice(
            interaction=interaction,
            message=format_timeout_notice(expires_at=timeout.expires_at),
        )
        return False

    return True


async def authorize_admin_config(
    *,
    interaction: discord.Interaction,
    author_id: int,
    db: AsyncIOMotorDatabase,
) -> ServerConfig | None:
    """Verifies caller, timeout, and current admin permission, returning the latest ServerConfig or None."""
    if not await authorize_caller_interaction(
        interaction=interaction,
        author_id=author_id,
        db=db,
    ):
        return None

    try:
        latest_config = await get_server_config(db=db, server_id=str(interaction.guild.id))
    except Exception as err:
        logger.exception("Failed to load server config for server %s", interaction.guild.id)
        await send_ephemeral_notice(
            interaction=interaction,
            message=sanitize_db_error_message(err=err, fallback=CONFIG_LOAD_ERROR),
        )
        return None

    if not is_server_admin(user=interaction.user, admin_role_ids=latest_config.admin_role_ids):
        await send_ephemeral_notice(interaction=interaction, message=ADMIN_PERMISSION_ERROR)
        return None

    return latest_config


async def authorize_admin_interaction(
    *,
    interaction: discord.Interaction,
    author_id: int,
    db: AsyncIOMotorDatabase,
) -> bool:
    """Verifies guild, caller identity, timeout status, and current admin permission."""
    return (
        await authorize_admin_config(
            interaction=interaction,
            author_id=author_id,
            db=db,
        )
        is not None
    )
