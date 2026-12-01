import logging
from collections.abc import Iterable, Sequence
from typing import Final

import discord
from motor.motor_asyncio import AsyncIOMotorDatabase

from db import ServerConfig, fetch_active_timeout, get_server_config
from utils.constants import (
    ADMIN_PERMISSION_ERROR,
    CONFIG_LOAD_ERROR,
    DB_UNAVAILABLE_ERROR,
    GUILD_ONLY_ERROR,
)
from utils.emoji import normalize_emoji
from utils.perms import is_server_admin
from utils.timeouts import format_timeout_notice

logger = logging.getLogger(__name__)

CONFIG_EDIT_TIMEOUT_SECONDS: Final[int] = 300
CONFIG_RESET_TIMEOUT_SECONDS: Final[int] = 60
EMOJI_REACTION_TIMEOUT_SECONDS: Final[int] = 60
MAX_ROLE_SELECT_VALUES: Final[int] = 25

SELF_LOCKOUT_ERROR: Final[str] = (
    "Cannot apply this change because it would remove your own admin access "
    "(you would no longer hold a configured admin role or have Moderate Members / Administrator permission)."
)
CALLER_ONLY_CONTROL_ERROR: Final[str] = "Only the admin who ran this command can use these controls."
CONFIG_SAVE_ERROR: Final[str] = "Failed to save server configuration. Please try again later."


def would_lock_out_admin(
    *,
    user: discord.User | discord.Member,
    proposed_role_ids: Iterable[str],
) -> bool:
    """Returns True if applying `proposed_role_ids` would revoke the caller's own admin access."""
    return not is_server_admin(user=user, admin_role_ids=proposed_role_ids)


def format_emoji_display(*, emoji_value: str | None, guild: discord.Guild | None) -> str:
    """Formats a stored Unicode emoji or custom emoji ID for display in config embeds."""
    if emoji_value is None:
        return "Not set"
    if emoji_value.isdigit():
        emoji = guild.get_emoji(int(emoji_value)) if guild is not None else None
        if emoji is not None:
            return f"{emoji} (`:{emoji.name}:`)"
        return f"Custom emoji (`{emoji_value}`) — unavailable in this server"
    return emoji_value


def format_admin_roles_display(*, role_ids: Sequence[str], guild: discord.Guild | None) -> str:
    """Formats configured admin role IDs for display in config embeds."""
    if not role_ids:
        return "None *(defaults to Moderate Members / Administrator)*"
    formatted: list[str] = []
    for role_id in role_ids:
        if guild is not None and role_id.isdigit() and guild.get_role(int(role_id)) is None:
            formatted.append(f"Deleted role (`{role_id}`)")
        else:
            formatted.append(f"<@&{role_id}>")
    return ", ".join(formatted)


def validate_emoji_input(
    *,
    raw: str | None,
    guild: discord.Guild | None,
    field_name: str,
) -> str | None:
    """Validates an optional emoji input and ensures custom emojis belong to `guild`."""
    if raw is None or not raw.strip():
        return None
    stripped = raw.strip()
    try:
        parsed = normalize_emoji(stripped, field_name=field_name)
    except ValueError as err:
        hint = (
            " Shortcodes like `:star:` are not supported — use the emoji picker or paste the emoji itself."
            if stripped.startswith(":") and stripped.endswith(":") and len(stripped) > 2
            else ""
        )
        raise ValueError(
            f"Invalid emoji `{stripped}`. Enter a standard Unicode emoji (e.g. ⭐), "
            f"a custom server emoji, or its numeric ID.{hint}"
        ) from err

    if parsed.isdigit() and guild is not None and guild.get_emoji(int(parsed)) is None:
        raise ValueError(
            f"Custom emoji `{parsed}` is not from this server. "
            "Please use a standard Unicode emoji or a custom emoji from this server."
        )
    return parsed


def build_config_embed(
    *,
    config: ServerConfig,
    guild: discord.Guild | None,
    title: str = "Server Configuration",
    description: str | None = None,
) -> discord.Embed:
    """Builds a summary embed displaying a server's configured settings."""
    embed = discord.Embed(
        title=title,
        description=description,
        color=config.embed_color.hex_value,
    )
    embed.add_field(
        name="Embed Color",
        value=f"`{config.embed_color.value}` (`#{config.embed_color.hex_value:06X}`)",
        inline=False,
    )
    embed.add_field(
        name="Admin Roles",
        value=format_admin_roles_display(role_ids=config.admin_role_ids, guild=guild),
        inline=False,
    )
    embed.add_field(
        name="Fame Emoji (+1)",
        value=format_emoji_display(emoji_value=config.fame_emoji_id, guild=guild),
        inline=False,
    )
    embed.add_field(
        name="Defame Emoji (-1)",
        value=format_emoji_display(emoji_value=config.defame_emoji_id, guild=guild),
        inline=False,
    )
    return embed


def build_reset_prompt_embed(
    *,
    config: ServerConfig,
    guild: discord.Guild | None,
) -> discord.Embed:
    """Builds the confirmation prompt embed for resetting all server configuration settings."""
    default_config = ServerConfig(server_id=config.server_id)
    return discord.Embed(
        title="Reset Server Configuration?",
        description=(
            "This will reset all server settings back to their defaults.\n\n"
            f"- **Embed Color:** `{config.embed_color.value}` → `{default_config.embed_color.value}`\n"
            f"- **Admin Roles:** {format_admin_roles_display(role_ids=config.admin_role_ids, guild=guild)} "
            "→ `None`\n"
            f"- **Fame Emoji (+1):** {format_emoji_display(emoji_value=config.fame_emoji_id, guild=guild)} "
            "→ `Not set`\n"
            f"- **Defame Emoji (-1):** {format_emoji_display(emoji_value=config.defame_emoji_id, guild=guild)} "
            "→ `Not set`"
        ),
        color=config.embed_color.hex_value,
    )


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
        raise _ComponentAuthError(DB_UNAVAILABLE_ERROR)

    timeout = await fetch_active_timeout(
        db=resolved_db,
        guild_id=interaction.guild.id,
        user_id=interaction.user.id,
    )
    if timeout is not None:
        raise _ComponentAuthError(format_timeout_notice(expires_at=timeout.expires_at))

    return resolved_db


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
        raise _ComponentAuthError(DB_UNAVAILABLE_ERROR)

    try:
        latest_config = await get_server_config(db=resolved_db, server_id=str(interaction.guild.id))
    except Exception as err:
        logger.exception("Failed to load server config for server %s", interaction.guild.id)
        raise _ComponentAuthError(CONFIG_LOAD_ERROR) from err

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
        await interaction.response.send_message(str(err), ephemeral=True)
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
        await interaction.response.send_message(str(err), ephemeral=True)
        return None
