import logging
from datetime import datetime
from typing import Final, assert_never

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
from utils.duration import (
    DEFAULT_MAX_DURATION_SECONDS,
    DEFAULT_MIN_DURATION_SECONDS,
    DurationErrorCode,
    DurationErrorContext,
)
from utils.interactions import send_ephemeral_notice
from utils.text import format_code_preview, format_discord_timestamp

logger = logging.getLogger(__name__)

CALLER_ONLY_CONTROL_ERROR: Final[str] = "Only the admin who ran this command can use these controls."
CALLER_ONLY_USER_CONTROL_ERROR: Final[str] = "Only the user who ran this command can use these controls."


def format_timeout_notice(*, expires_at: datetime) -> str:
    """Formats the user-facing message shown when a timed-out user attempts an action."""
    return f"You are timed out from using bot commands until {format_discord_timestamp(timestamp=expires_at)}."


def _format_duration_bound(*, seconds: int) -> str:
    """Formats a positive whole-second duration bound using its largest exact unit."""
    units = (
        (365 * 24 * 60 * 60, "year", "years"),
        (24 * 60 * 60, "day", "days"),
        (60 * 60, "hour", "hours"),
        (60, "minute", "minutes"),
    )
    for unit_seconds, singular, plural in units:
        if seconds % unit_seconds == 0:
            count = seconds // unit_seconds
            unit_label = singular if count == 1 else plural
            return f"{count} {unit_label}"
    unit_label = "second" if seconds == 1 else "seconds"
    return f"{seconds} {unit_label}"


def format_duration_error(
    *,
    code: DurationErrorCode,
    context: DurationErrorContext | None = None,
    label: str,
    examples: str,
) -> str:
    """Formats a user-facing validation error for invalid duration strings."""
    raw_value = context.raw_value if context is not None else None
    min_seconds = (
        context.min_seconds if context is not None and context.min_seconds is not None else DEFAULT_MIN_DURATION_SECONDS
    )
    max_seconds = (
        context.max_seconds if context is not None and context.max_seconds is not None else DEFAULT_MAX_DURATION_SECONDS
    )
    match code:
        case DurationErrorCode.MISSING:
            return f"Please specify a {label.lower()} duration (e.g. {examples})."
        case DurationErrorCode.MISSING_UNIT:
            safe_preview = format_code_preview(text=raw_value or "")
            return f"Please include a time unit with `{safe_preview}` (e.g. {examples})."
        case DurationErrorCode.UNPARSEABLE:
            safe_preview = format_code_preview(text=raw_value or "")
            return f"Could not understand duration `{safe_preview}`. Try something like {examples}."
        case DurationErrorCode.NON_POSITIVE:
            return f"{label} duration must be greater than zero."
        case DurationErrorCode.TOO_SHORT:
            return f"{label} duration must be at least {_format_duration_bound(seconds=min_seconds)}."
        case DurationErrorCode.TOO_LONG:
            return f"{label} duration cannot exceed {_format_duration_bound(seconds=max_seconds)}."
        case _:
            assert_never(code)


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
