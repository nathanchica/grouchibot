from collections.abc import Sequence
from typing import Final

import discord

from db.models import ServerConfig
from services.config.errors import (
    AdminBlockedRoleOverlapError,
    BlockedRoleSelfLockoutError,
    ConfigError,
    ConfigSaveError,
    InvalidEmojiInputError,
    SameFameEmojiError,
    SelfLockoutError,
)
from utils.constants import GENERIC_ERROR

CONFIG_EDIT_TIMEOUT_SECONDS: Final[int] = 300
CONFIG_RESET_TIMEOUT_SECONDS: Final[int] = 60
EMOJI_REACTION_TIMEOUT_SECONDS: Final[int] = 60
MAX_ROLE_SELECT_VALUES: Final[int] = 25

SELF_LOCKOUT_ERROR: Final[str] = (
    "Cannot apply this change because it would remove your own admin access "
    "(you would no longer hold a configured admin role or have Moderate Members / Administrator permission)."
)
BLOCKED_ROLE_SELF_LOCKOUT_ERROR: Final[str] = (
    "Cannot apply this change because you currently hold one or more of the selected blocked roles, "
    "which would block your own access to the bot."
)
ROLE_OVERLAP_ERROR_PREFIX: Final[str] = (
    "Cannot apply this change because a role cannot be in both Admin Roles and Blocked Roles"
)
CONFIG_SAVE_ERROR: Final[str] = "Failed to save server configuration. Please try again later."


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


def _format_role_mentions(*, role_ids: Sequence[str], guild: discord.Guild | None) -> str:
    formatted: list[str] = []
    for role_id in role_ids:
        if guild is not None and role_id.isdigit() and guild.get_role(int(role_id)) is None:
            formatted.append(f"Deleted role (`{role_id}`)")
        else:
            formatted.append(f"<@&{role_id}>")
    return ", ".join(formatted)


def format_admin_roles_display(*, role_ids: Sequence[str], guild: discord.Guild | None) -> str:
    """Formats configured admin role IDs for display in config embeds."""
    if not role_ids:
        return "None *(defaults to Moderate Members / Administrator)*"
    return _format_role_mentions(role_ids=role_ids, guild=guild)


def format_blocked_roles_display(*, role_ids: Sequence[str], guild: discord.Guild | None) -> str:
    """Formats configured blocked role IDs for display in config embeds."""
    if not role_ids:
        return "None"
    return _format_role_mentions(role_ids=role_ids, guild=guild)


def format_config_error_message(*, error: ConfigError, guild: discord.Guild | None = None) -> str:
    """Formats a user-facing error message for expected server configuration rejections and failures."""
    if isinstance(error, SelfLockoutError):
        return SELF_LOCKOUT_ERROR
    if isinstance(error, BlockedRoleSelfLockoutError):
        return BLOCKED_ROLE_SELF_LOCKOUT_ERROR
    if isinstance(error, AdminBlockedRoleOverlapError):
        if error.overlapping_role_ids:
            roles_display = _format_role_mentions(role_ids=error.overlapping_role_ids, guild=guild)
            return f"{ROLE_OVERLAP_ERROR_PREFIX}: {roles_display}."
        return f"{ROLE_OVERLAP_ERROR_PREFIX}."
    if isinstance(error, InvalidEmojiInputError):
        if error.reason == "unreadable":
            return "Could not read that reaction emoji. Please try another."
        if error.reason == "invalid_format":
            hint = (
                " Shortcodes like `:star:` are not supported — use the emoji picker or paste the emoji itself."
                if error.is_shortcode
                else ""
            )
            return (
                f"Invalid emoji `{error.raw_value}`. Enter a standard Unicode emoji (e.g. ⭐), "
                f"a custom server emoji, or its numeric ID.{hint}"
            )
        if error.reason == "external_emoji":
            return (
                f"Custom emoji `{error.raw_value}` is not from this server. "
                "Please use a standard Unicode emoji or a custom emoji from this server."
            )
    if isinstance(error, SameFameEmojiError):
        return "fame_emoji_id and defame_emoji_id must be different"
    if isinstance(error, ConfigSaveError):
        return GENERIC_ERROR if error.is_db_error else CONFIG_SAVE_ERROR
    raise TypeError(f"Unsupported config error type: {type(error).__name__}")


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
        name="Blocked Roles",
        value=format_blocked_roles_display(role_ids=config.blocked_role_ids, guild=guild),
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
            f"- **Blocked Roles:** {format_blocked_roles_display(role_ids=config.blocked_role_ids, guild=guild)} "
            "→ `None`\n"
            f"- **Fame Emoji (+1):** {format_emoji_display(emoji_value=config.fame_emoji_id, guild=guild)} "
            "→ `Not set`\n"
            f"- **Defame Emoji (-1):** {format_emoji_display(emoji_value=config.defame_emoji_id, guild=guild)} "
            "→ `Not set`"
        ),
        color=config.embed_color.hex_value,
    )
