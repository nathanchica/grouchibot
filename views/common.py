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


class _ComponentAuthError(Exception):
    """Raised when a UI component interaction fails authorization and needs an ephemeral notice."""


async def _validate_caller_and_timeout(
    *,
    interaction: discord.Interaction,
    author_id: int,
    db: AsyncIOMotorDatabase | None,
    require_db: bool,
) -> AsyncIOMotorDatabase | None:
    """Verifies guild, caller identity, optional DB availability, and active timeout status."""
    if interaction.guild is None:
        raise _ComponentAuthError(GUILD_ONLY_ERROR)

    if interaction.user.id != author_id:
        raise _ComponentAuthError(CALLER_ONLY_CONTROL_ERROR)

    resolved_db = db if db is not None else getattr(interaction.client, "db", None)
    if require_db and resolved_db is None:
        logger.error("Component interaction rejected in server %s: db is None", interaction.guild.id)
        raise _ComponentAuthError(GENERIC_ERROR)

    try:
        timeout = await fetch_active_timeout(
            db=resolved_db,
            guild_id=interaction.guild.id,
            user_id=interaction.user.id,
        )
    except TimeoutLookupError as err:
        raise _ComponentAuthError(GENERIC_ERROR) from err
    if timeout is not None:
        raise _ComponentAuthError(format_timeout_notice(expires_at=timeout.expires_at))

    return resolved_db


def sanitize_db_error_message(*, err: BaseException, fallback: str) -> str:
    """Returns GENERIC_ERROR for database/connectivity errors, or `fallback` otherwise."""
    return GENERIC_ERROR if is_database_error(exc=err) else fallback


async def _authorize_admin_component(
    *,
    interaction: discord.Interaction,
    author_id: int,
    db: AsyncIOMotorDatabase | None,
) -> tuple[AsyncIOMotorDatabase, ServerConfig]:
    resolved_db = await _validate_caller_and_timeout(
        interaction=interaction,
        author_id=author_id,
        db=db,
        require_db=True,
    )
    if resolved_db is None:
        raise _ComponentAuthError(GENERIC_ERROR)

    try:
        latest_config = await get_server_config(db=resolved_db, server_id=str(interaction.guild.id))
    except Exception as err:
        logger.exception("Failed to load server config for server %s", interaction.guild.id)
        raise _ComponentAuthError(sanitize_db_error_message(err=err, fallback=CONFIG_LOAD_ERROR)) from err

    if not is_server_admin(user=interaction.user, admin_role_ids=latest_config.admin_role_ids):
        raise _ComponentAuthError(ADMIN_PERMISSION_ERROR)

    return resolved_db, latest_config


async def authorize_caller_interaction(
    *,
    interaction: discord.Interaction,
    author_id: int,
    db: AsyncIOMotorDatabase | None,
) -> bool:
    """Verifies guild, caller identity, and active timeout status for non-saving UI controls."""
    try:
        await _validate_caller_and_timeout(
            interaction=interaction,
            author_id=author_id,
            db=db,
            require_db=False,
        )
    except _ComponentAuthError as err:
        await send_ephemeral_notice(interaction=interaction, message=str(err))
        return False
    return True


async def authorize_component_interaction(
    *,
    interaction: discord.Interaction,
    author_id: int,
    db: AsyncIOMotorDatabase | None,
) -> tuple[AsyncIOMotorDatabase, ServerConfig] | None:
    """Verifies guild, caller identity, DB availability, timeout status, and current admin permission."""
    try:
        return await _authorize_admin_component(
            interaction=interaction,
            author_id=author_id,
            db=db,
        )
    except _ComponentAuthError as err:
        await send_ephemeral_notice(interaction=interaction, message=str(err))
        return None
