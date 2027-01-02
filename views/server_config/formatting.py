from collections.abc import Sequence
from typing import Final, assert_never

import discord

from data.server_config.constants import DEFAULT_EMBED_COLOR
from data.server_config.models import ServerConfig
from domain.classicrank.constants import CLASSICRANK_GUILD_NAME_MAX_LENGTH
from domain.daily_levelup.constants import DAILY_LEVELUP_MAX_ALLOWED_ROLES, DAILY_LEVELUP_MESSAGE_MAX_LENGTH
from domain.guild_roster_watch.constants import GUILD_ROSTER_WATCH_MAX_GUILDS
from services.server_config.errors import ServerConfigError, ServerConfigErrorCode
from utils.discord_text import escape_discord_text

SERVER_CONFIG_EDIT_TIMEOUT_SECONDS: Final[int] = 300
SERVER_CONFIG_RESET_TIMEOUT_SECONDS: Final[int] = 60
EMOJI_REACTION_TIMEOUT_SECONDS: Final[int] = 60
MAX_ROLE_SELECT_VALUES: Final[int] = 25

SELF_LOCKOUT_ERROR: Final[str] = (
    "Can't apply this change because it would remove your own admin access "
    "(you'd no longer have a configured admin role or Moderate Members / Administrator permission)."
)
SERVER_CONFIG_SAVE_ERROR: Final[str] = "Failed to save server configuration. Please try again later."

_CHANNEL_PERMISSION_LABELS: Final[dict[str, str]] = {
    "view_channel": "View Channel",
    "send_messages": "Send Messages",
    "send_messages_in_threads": "Send Messages in Threads",
    "embed_links": "Embed Links",
    "attach_files": "Attach Files",
}


def format_channel_permission_names(*, missing_permissions: Sequence[str]) -> str:
    """Formats internal Discord permission attribute names into readable labels."""
    return ", ".join(
        _CHANNEL_PERMISSION_LABELS.get(perm, perm.replace("_", " ").title()) for perm in missing_permissions
    )


def format_emoji_display(*, emoji_value: str | None, guild: discord.Guild | None) -> str:
    """Formats a stored Unicode emoji or custom emoji ID for display in config embeds."""
    if emoji_value is None:
        return "Not set"
    if emoji_value.isdigit():
        emoji = guild.get_emoji(int(emoji_value)) if guild is not None else None
        if emoji is not None:
            return f"{emoji} (`:{emoji.name}:`)"
        return f"Custom emoji (`{emoji_value}`, unavailable in this server)"
    return emoji_value


def format_role_ids_display(
    *,
    role_ids: Sequence[int | str],
    guild: discord.Guild | None,
    empty_display: str,
    show_everyone_label: bool = False,
) -> str:
    """Formats configured role IDs for display in config embeds and views without pinging."""
    if not role_ids:
        return empty_display
    formatted: list[str] = []
    for role_id in role_ids:
        if isinstance(role_id, int) and not isinstance(role_id, bool):
            numeric_id: int | None = role_id
        elif isinstance(role_id, str) and role_id.isascii() and role_id.isdigit():
            numeric_id = int(role_id)
        else:
            numeric_id = None
        if guild is not None and numeric_id is not None:
            if show_everyone_label and numeric_id == guild.id:
                formatted.append("@everyone")
            elif guild.get_role(numeric_id) is None:
                formatted.append(f"Deleted role (`{role_id}`)")
            else:
                formatted.append(f"<@&{role_id}>")
        else:
            formatted.append(f"<@&{role_id}>")
    return ", ".join(formatted)


def format_admin_roles_display(*, role_ids: Sequence[int | str], guild: discord.Guild | None) -> str:
    """Formats configured admin role IDs for display in config embeds."""
    return format_role_ids_display(
        role_ids=role_ids,
        guild=guild,
        empty_display="None *(defaults to Moderate Members / Administrator)*",
    )


def format_blocked_roles_display(*, role_ids: Sequence[int | str], guild: discord.Guild | None) -> str:
    """Formats configured blocked role IDs for display in config embeds and views."""
    return format_role_ids_display(
        role_ids=role_ids,
        guild=guild,
        empty_display="None",
    )


def _format_role_mentions(*, role_ids: Sequence[int | str]) -> str:
    return ", ".join(f"<@&{role_id}>" for role_id in role_ids)


def format_party_divider_role_display(*, role_id: int | None, guild: discord.Guild | None) -> str:
    """Formats the configured party divider role ID for display in config embeds and views."""
    if role_id is None:
        return "Not set *(new party roles use default position)*"
    if guild is not None and guild.get_role(role_id) is None:
        return f"Deleted role (`{role_id}`)"
    return f"<@&{role_id}>"


def format_server_config_error_message(*, error: ServerConfigError) -> str:
    """Formats a user-facing error message for expected server configuration rejections."""
    ctx = error.context
    match error.code:
        case ServerConfigErrorCode.SELF_LOCKOUT:
            return SELF_LOCKOUT_ERROR
        case ServerConfigErrorCode.ADMIN_BLOCKED_ROLE_OVERLAP:
            mentions = _format_role_mentions(role_ids=ctx.role_ids)
            is_single = len(ctx.role_ids) == 1
            if ctx.overlap_target == "admin":
                subject_is = "it's" if is_single else "they're"
                return (
                    f"Can't add {mentions} to admin roles because {subject_is} "
                    f"in Blocked Roles. Remove {'it' if is_single else 'them'} from Blocked Roles first."
                )
            subject_is = "it's" if is_single else "they're"
            return (
                f"Can't add {mentions} to blocked roles because {subject_is} "
                f"already {'an admin role' if is_single else 'admin roles'}. "
                f"Remove {'it' if is_single else 'them'} from Admin Roles first."
            )
        case ServerConfigErrorCode.BLOCKED_EVERYONE_ROLE:
            return "Cannot add `@everyone` to blocked roles. Please select custom roles instead."
        case ServerConfigErrorCode.BLOCKED_SELF_ROLE:
            mentions = _format_role_mentions(role_ids=ctx.role_ids)
            pronoun = "it" if len(ctx.role_ids) == 1 else "them"
            return (
                f"Can't add {mentions} to blocked roles because you have {pronoun}, "
                "which would block your own access to the bot."
            )
        case ServerConfigErrorCode.BLOCKED_PARTY_ROLE:
            mentions = _format_role_mentions(role_ids=ctx.role_ids)
            is_single = len(ctx.role_ids) == 1
            return (
                f"Cannot add {mentions} to blocked roles because {'it is' if is_single else 'they are'} "
                f"managed by {'a server party' if is_single else 'server parties'}."
            )
        case ServerConfigErrorCode.EMOJI_UNREADABLE:
            return "Could not read that reaction emoji. Please try another."
        case ServerConfigErrorCode.EMOJI_INVALID_FORMAT:
            hint = (
                " Shortcodes like `:star:` are not supported; use the emoji picker or paste the emoji itself."
                if ctx.is_shortcode
                else ""
            )
            return (
                f"Invalid emoji `{ctx.raw_value}`. Enter a standard Unicode emoji (e.g. ⭐), "
                f"a custom server emoji, or its numeric ID.{hint}"
            )
        case ServerConfigErrorCode.EMOJI_EXTERNAL:
            return (
                f"Custom emoji `{ctx.raw_value}` is not from this server. "
                "Please use a standard Unicode emoji or a custom emoji from this server."
            )
        case ServerConfigErrorCode.SAME_FAME_EMOJI:
            return "Fame and defame emojis must be different."
        case ServerConfigErrorCode.DIVIDER_EVERYONE_ROLE:
            return "Cannot use `@everyone` as the party divider role. Please select a custom role instead."
        case ServerConfigErrorCode.DIVIDER_BOT_MEMBER_MISSING:
            return "Could not verify my role hierarchy in this server. Please try again."
        case ServerConfigErrorCode.DIVIDER_ABOVE_BOT_ROLE:
            if ctx.bot_top_role_is_default:
                return (
                    f"Cannot set <@&{ctx.role_id}> as the party divider role because my highest role is `@everyone`. "
                    f"Give me a role positioned above <@&{ctx.role_id}> in Server Settings → Roles, then try again."
                )
            return (
                f"Cannot set <@&{ctx.role_id}> as the party divider role because it is at or above my highest role "
                f"(<@&{ctx.bot_top_role_id}>). Move my role above it in Server Settings → Roles, then try again."
            )
        case ServerConfigErrorCode.DAILY_LEVELUP_CHANNEL_INVALID:
            return "Please select a text channel, announcement channel, or thread from this server."
        case ServerConfigErrorCode.DAILY_LEVELUP_MESSAGE_TOO_LONG:
            max_length = ctx.max_length or DAILY_LEVELUP_MESSAGE_MAX_LENGTH
            return f"Daily level-up message must be at most {max_length} characters."
        case ServerConfigErrorCode.DAILY_LEVELUP_TOO_MANY_ROLES:
            max_roles = ctx.max_roles or DAILY_LEVELUP_MAX_ALLOWED_ROLES
            return f"You can select at most {max_roles} allowed roles."
        case ServerConfigErrorCode.GUILD_ROSTER_WATCH_DISABLED:
            return "This feature is currently disabled."
        case ServerConfigErrorCode.GUILD_ROSTER_WATCH_CHANNEL_INVALID:
            return "Please select a text channel, announcement channel, or thread from this server."
        case ServerConfigErrorCode.GUILD_ROSTER_WATCH_GUILD_NAME_MISSING:
            return "Please enter a Windia guild name."
        case ServerConfigErrorCode.GUILD_ROSTER_WATCH_GUILD_NAME_TOO_LONG:
            max_length = ctx.max_length or CLASSICRANK_GUILD_NAME_MAX_LENGTH
            return f"Guild name must be at most {max_length} characters."
        case ServerConfigErrorCode.GUILD_ROSTER_WATCH_GUILD_NAME_INVALID:
            return (
                "Invalid guild name. Avoid control characters, line breaks, and URL characters "
                "such as `/`, `\\`, `?`, `#`, or `%`."
            )
        case ServerConfigErrorCode.GUILD_ROSTER_WATCH_GUILD_ALREADY_REGISTERED:
            guild_label = escape_discord_text(text=ctx.guild_name or "That guild")
            return f"**{guild_label}** is already registered for Guild Roster Watch in this server."
        case ServerConfigErrorCode.GUILD_ROSTER_WATCH_TOO_MANY_GUILDS:
            max_guilds = ctx.max_guilds or GUILD_ROSTER_WATCH_MAX_GUILDS
            return f"You can watch at most {max_guilds} guilds per server. Remove a guild first to add another."
        case _:
            assert_never(error.code)


def build_server_config_embed(
    *,
    config: ServerConfig,
    guild: discord.Guild | None,
    title: str = "Server Configuration",
    description: str | None = None,
    daily_levelup_status: str | None = None,
    guild_roster_watch_status: str | None = None,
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
        name="Party Divider Role",
        value=format_party_divider_role_display(role_id=config.party_divider_role_id, guild=guild),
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
    if daily_levelup_status is not None:
        embed.add_field(
            name="Daily Level-Up",
            value=daily_levelup_status,
            inline=False,
        )
    if guild_roster_watch_status is not None:
        embed.add_field(
            name="Guild Roster Watch",
            value=guild_roster_watch_status,
            inline=False,
        )
    return embed


def build_server_config_reset_prompt_embed(
    *,
    config: ServerConfig,
    guild: discord.Guild | None,
) -> discord.Embed:
    """Builds the confirmation prompt embed for resetting core server configuration settings."""
    return discord.Embed(
        title="Reset Server Configuration?",
        description=(
            "This will reset core server settings to their defaults. "
            "Daily level-up and guild roster watch settings aren't affected.\n\n"
            f"- **Embed Color:** `{config.embed_color.value}` → `{DEFAULT_EMBED_COLOR.value}`\n"
            f"- **Admin Roles:** {format_admin_roles_display(role_ids=config.admin_role_ids, guild=guild)} "
            "→ `None`\n"
            f"- **Blocked Roles:** {format_blocked_roles_display(role_ids=config.blocked_role_ids, guild=guild)} "
            "→ `None`\n"
            f"- **Party Divider Role:** "
            f"{format_party_divider_role_display(role_id=config.party_divider_role_id, guild=guild)} "
            "→ `Not set`\n"
            f"- **Fame Emoji (+1):** {format_emoji_display(emoji_value=config.fame_emoji_id, guild=guild)} "
            "→ `Not set`\n"
            f"- **Defame Emoji (-1):** {format_emoji_display(emoji_value=config.defame_emoji_id, guild=guild)} "
            "→ `Not set`"
        ),
        color=config.embed_color.hex_value,
    )
