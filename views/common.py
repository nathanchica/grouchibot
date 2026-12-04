import logging
from datetime import datetime
from typing import Final

import discord
from motor.motor_asyncio import AsyncIOMotorDatabase

from db.errors import TimeoutLookupError, is_database_error
from db.models import ServerConfig
from db.timeouts import fetch_active_timeout
from services.common import authorize_server_admin
from services.errors import AdminPermissionError
from utils.constants import (
    ADMIN_PERMISSION_ERROR,
    CONFIG_LOAD_ERROR,
    GENERIC_ERROR,
    GUILD_ONLY_ERROR,
)
from utils.interactions import send_ephemeral_notice
from utils.text import format_discord_timestamp

logger = logging.getLogger(__name__)

CALLER_ONLY_CONTROL_ERROR: Final[str] = "Only the admin who ran this command can use these controls."
CALLER_ONLY_USER_CONTROL_ERROR: Final[str] = "Only the user who ran this command can use these controls."


def format_timeout_notice(*, expires_at: datetime) -> str:
    """Formats the user-facing message shown when a timed-out user attempts an action."""
    return f"You are timed out from using bot commands until {format_discord_timestamp(timestamp=expires_at)}."


def sanitize_db_error_message(*, err: BaseException, fallback: str) -> str:
    """Returns GENERIC_ERROR for database/connectivity errors, or `fallback` otherwise."""
    return GENERIC_ERROR if is_database_error(exc=err) else fallback


async def _authorize_not_timed_out(
    *,
    interaction: discord.Interaction,
    db: AsyncIOMotorDatabase,
    guild_id: int,
) -> bool:
    try:
        timeout = await fetch_active_timeout(
            db=db,
            guild_id=guild_id,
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


async def authorize_guild_user_interaction(
    *,
    interaction: discord.Interaction,
    db: AsyncIOMotorDatabase,
) -> bool:
    """Verifies guild presence and active timeout status for shared interactive controls and modals."""
    if interaction.guild is None:
        await send_ephemeral_notice(interaction=interaction, message=GUILD_ONLY_ERROR)
        return False

    return await _authorize_not_timed_out(
        interaction=interaction,
        db=db,
        guild_id=interaction.guild.id,
    )


async def authorize_caller_interaction(
    *,
    interaction: discord.Interaction,
    author_id: int,
    db: AsyncIOMotorDatabase,
    caller_error: str = CALLER_ONLY_CONTROL_ERROR,
) -> bool:
    """Verifies guild, caller identity, and active timeout status without checking admin permissions."""
    if interaction.guild is None:
        await send_ephemeral_notice(interaction=interaction, message=GUILD_ONLY_ERROR)
        return False

    if interaction.user.id != author_id:
        await send_ephemeral_notice(interaction=interaction, message=caller_error)
        return False

    return await _authorize_not_timed_out(
        interaction=interaction,
        db=db,
        guild_id=interaction.guild.id,
    )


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
        return await authorize_server_admin(
            db=db,
            guild_id=interaction.guild.id,
            user=interaction.user,
        )
    except AdminPermissionError:
        await send_ephemeral_notice(interaction=interaction, message=ADMIN_PERMISSION_ERROR)
        return None
    except Exception as err:
        logger.exception("Failed to load server config for server %s", interaction.guild.id)
        await send_ephemeral_notice(
            interaction=interaction,
            message=sanitize_db_error_message(err=err, fallback=CONFIG_LOAD_ERROR),
        )
        return None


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
