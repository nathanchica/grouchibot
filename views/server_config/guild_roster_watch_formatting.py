from collections.abc import Sequence
from datetime import datetime
from typing import Final, assert_never
from urllib.parse import quote

import discord

from data.guild_roster_watch.models import ServerGuildRosterWatchConfig, ServerGuildRosterWatchGuild
from domain.classicrank.constants import (
    CLASSICRANK_GUILD_CLOSE_MATCHES_MAX,
    CLASSICRANK_GUILD_NAME_MAX_LENGTH,
    CLASSICRANK_SITE_URL,
)
from domain.classicrank.errors import ClassicRankErrorCode
from domain.classicrank.models import ClassicRankGuild
from domain.guild_roster_watch.constants import GUILD_ROSTER_WATCH_MAX_GUILDS, GuildRosterWatchConfigStatus
from domain.guild_roster_watch.models import NotFoundWatchedGuildRegistration, UnavailableWatchedGuildRegistration
from services.server_config.guild_roster_watch import resolve_guild_roster_watch_status
from utils.discord_text import escape_discord_text, format_bounded_discord_text, format_code_preview
from views.classicrank.formatting import format_classicrank_source_footer
from views.server_config.formatting import format_channel_permission_names

GUILD_ROSTER_WATCH_SAVE_ERROR: Final[str] = "Failed to save guild roster watch configuration. Please try again later."
GUILD_ROSTER_WATCH_LOOKUP_ERROR: Final[str] = (
    "Could not reach ClassicRank right now to verify that guild. Please try again later."
)
GUILD_ROSTER_WATCH_CONFIRM_TIMEOUT_SECONDS: Final[int] = 60
_DISCORD_EMBED_FIELD_VALUE_MAX_LENGTH: Final[int] = 1024


def _resolve_classicrank_guild_url(*, guild: ClassicRankGuild) -> str:
    """Returns the guild's ClassicRank URL, falling back to a URL-encoded Windia guild path."""
    if guild.url:
        # Encode parentheses so upstream URLs cannot terminate Markdown `[label](url)` links early.
        return guild.url.replace("(", "%28").replace(")", "%29")
    world_seg = quote(guild.world, safe="")
    name_seg = quote(guild.name, safe="")
    return f"{CLASSICRANK_SITE_URL}/guilds/{world_seg}/{name_seg}"


def _resolve_guild_masters(*, guild: ClassicRankGuild) -> tuple[str, ...]:
    """Returns guild master names from metadata, falling back to roster flags when absent."""
    if guild.guild_masters:
        return guild.guild_masters
    return tuple(member.name for member in guild.roster if member.guild_master)


def _format_guild_masters_display(*, guild_masters: Sequence[str]) -> str:
    """Formats escaped guild master names within Discord's 1024-character embed field limit."""
    if not guild_masters:
        return "Unknown"
    escaped_names = [escape_discord_text(text=gm_name) for gm_name in guild_masters]
    full_value = ", ".join(escaped_names)
    if len(full_value) <= _DISCORD_EMBED_FIELD_VALUE_MAX_LENGTH:
        return full_value

    shown: list[str] = []
    for index, escaped in enumerate(escaped_names):
        remaining = len(guild_masters) - (index + 1)
        suffix = f" (+{remaining} more)" if remaining > 0 else ""
        candidate = ", ".join((*shown, escaped)) + suffix
        if len(candidate) <= _DISCORD_EMBED_FIELD_VALUE_MAX_LENGTH:
            shown.append(escaped)
            continue
        if not shown:
            # Truncate even a single oversized name cleanly rather than exceeding Discord's field limit.
            return (
                format_bounded_discord_text(
                    text=guild_masters[0],
                    max_length=_DISCORD_EMBED_FIELD_VALUE_MAX_LENGTH - len(suffix),
                    escape_brackets=False,
                )
                + suffix
            )
        remaining = len(guild_masters) - len(shown)
        return ", ".join(shown) + f" (+{remaining} more)"
    return ", ".join(shown)


def _format_guild_count_label(*, count: int) -> str:
    """Formats a singular or plural registered guild count label."""
    return "1 guild" if count == 1 else f"{count} guilds"


def format_guild_roster_watch_status_display(*, config: ServerGuildRosterWatchConfig | None) -> str:
    """Formats the activation status label for a server's guild roster watch configuration."""
    status = resolve_guild_roster_watch_status(config=config)
    match status:
        case GuildRosterWatchConfigStatus.ACTIVE:
            return "Active *(checks daily after 00:00 UTC for guild departures)*"
        case GuildRosterWatchConfigStatus.MISSING_GUILDS:
            return "Incomplete *(register at least one Windia guild to enable tracking)*"
        case GuildRosterWatchConfigStatus.MISSING_CHANNEL:
            return "Incomplete *(select an announcement channel to enable tracking)*"
        case GuildRosterWatchConfigStatus.DISABLED:
            return "Disabled *(not configured)*"
        case _:
            assert_never(status)


def format_guild_roster_watch_status_warning(
    *,
    config: ServerGuildRosterWatchConfig | None,
    missing_permissions: Sequence[str] = (),
) -> str | None:
    """Returns persistent editor warnings for incomplete config or missing channel permissions."""
    warnings: list[str] = []
    status = resolve_guild_roster_watch_status(config=config)
    if status is GuildRosterWatchConfigStatus.MISSING_GUILDS:
        warnings.append("**Incomplete:** register at least one Windia guild to enable tracking.")
    elif status is GuildRosterWatchConfigStatus.MISSING_CHANNEL:
        warnings.append("**Incomplete:** select an announcement channel to enable tracking.")

    if missing_permissions:
        perm_names = format_channel_permission_names(missing_permissions=missing_permissions)
        warnings.append(f"**Warning:** I'm missing permissions in the selected channel: {perm_names}.")

    return "\n".join(warnings) if warnings else None


def format_guild_roster_watch_compact_status(
    *,
    config: ServerGuildRosterWatchConfig | None,
    enabled: bool = True,
) -> str:
    """Formats a compact one-line status summary for `@grouchibot config show`."""
    if not enabled:
        return "Currently disabled."

    status = resolve_guild_roster_watch_status(config=config)
    hint = "Use `config guildrosterwatch show` or `config guildrosterwatch edit`."
    match status:
        case GuildRosterWatchConfigStatus.ACTIVE:
            assert config is not None
            guild_label = _format_guild_count_label(count=len(config.guilds))
            return f"Active (<#{config.channel_id}>, {guild_label}). {hint}"
        case GuildRosterWatchConfigStatus.MISSING_GUILDS:
            assert config is not None
            return f"Incomplete (<#{config.channel_id}>, no registered guilds). {hint}"
        case GuildRosterWatchConfigStatus.MISSING_CHANNEL:
            assert config is not None
            guild_label = _format_guild_count_label(count=len(config.guilds))
            return f"Incomplete (no channel, {guild_label}). {hint}"
        case GuildRosterWatchConfigStatus.DISABLED:
            return f"Disabled. {hint}"
        case _:
            assert_never(status)


def format_guild_roster_watch_channel_display(*, channel_id: int | None) -> str:
    """Formats the configured guild roster watch announcement channel ID for display."""
    if channel_id is None:
        return "Not set"
    return f"<#{channel_id}>"


def format_watched_guilds_list_display(*, guilds: Sequence[ServerGuildRosterWatchGuild]) -> str:
    """Formats registered watched guilds as a numbered escaped list for summary embeds."""
    if not guilds:
        return "None *(register at least one Windia guild to enable tracking)*"
    return "\n".join(
        f"{index}. {escape_discord_text(text=guild.guild_name)}" for index, guild in enumerate(guilds, start=1)
    )


def format_watched_guilds_inline_display(*, guilds: Sequence[ServerGuildRosterWatchGuild]) -> str:
    """Formats registered watched guilds as a comma-separated escaped list for reset summaries."""
    if not guilds:
        return "None"
    return ", ".join(escape_discord_text(text=guild.guild_name) for guild in guilds)


def format_watched_guild_not_found_message(*, result: NotFoundWatchedGuildRegistration) -> str:
    """Formats a 404 registration rejection message with up to 5 ClassicRank close-match suggestions."""
    safe_query = format_code_preview(text=result.query_name, max_length=CLASSICRANK_GUILD_NAME_MAX_LENGTH)
    base = f"Could not find Windia guild `{safe_query}` on ClassicRank."
    matches = result.close_matches[:CLASSICRANK_GUILD_CLOSE_MATCHES_MAX]
    if not matches:
        return f"{base} Check the exact in-game spelling (not banner display text) and try again."

    suggestion_lines = [
        f"- `{format_code_preview(text=name, max_length=CLASSICRANK_GUILD_NAME_MAX_LENGTH)}`" for name in matches
    ]
    return f"{base} Did you mean one of these?\n" + "\n".join(suggestion_lines)


def format_watched_guild_unavailable_message(*, result: UnavailableWatchedGuildRegistration) -> str:
    """Formats an ephemeral error message when ClassicRank could not verify a guild right now."""
    if result.error_code is ClassicRankErrorCode.AUTH_FAILED:
        return (
            "ClassicRank couldn't verify that guild right now because of an authentication issue. "
            "Please try again later."
        )
    if result.error_code is ClassicRankErrorCode.RATE_LIMITED:
        return "ClassicRank is currently rate-limiting requests. Please wait a moment and try again."
    return GUILD_ROSTER_WATCH_LOOKUP_ERROR


def build_guild_roster_watch_config_embed(
    *,
    config: ServerGuildRosterWatchConfig | None,
    embed_color: int,
    title: str = "Guild Roster Watch Configuration",
    description: str | None = None,
    missing_permissions: Sequence[str] = (),
) -> discord.Embed:
    """Builds a summary embed displaying a server's guild roster watch settings."""
    embed = discord.Embed(
        title=title,
        description=description,
        color=embed_color,
    )
    channel_id = config.channel_id if config is not None else None
    guilds = config.guilds if config is not None else ()

    embed.add_field(
        name="Status",
        value=format_guild_roster_watch_status_display(config=config),
        inline=False,
    )
    embed.add_field(
        name="Announcement Channel",
        value=format_guild_roster_watch_channel_display(channel_id=channel_id),
        inline=False,
    )
    embed.add_field(
        name=f"Registered Guilds ({len(guilds)}/{GUILD_ROSTER_WATCH_MAX_GUILDS})",
        value=format_watched_guilds_list_display(guilds=guilds),
        inline=False,
    )
    if missing_permissions:
        embed.add_field(
            name="Channel Permissions Warning",
            value=(
                "Missing required permissions in the selected channel: "
                f"{format_channel_permission_names(missing_permissions=missing_permissions)}"
            ),
            inline=False,
        )
    return embed


def build_guild_roster_watch_reset_prompt_embed(
    *,
    config: ServerGuildRosterWatchConfig | None,
    embed_color: int,
) -> discord.Embed:
    """Builds the confirmation prompt embed for resetting only guild roster watch settings."""
    channel_id = config.channel_id if config is not None else None
    guilds = config.guilds if config is not None else ()
    return discord.Embed(
        title="Reset Guild Roster Watch Settings?",
        description=(
            "This will clear only your server's guild roster watch settings and disable daily departure checks. "
            "Core server settings and Daily Level-Up settings are not affected.\n\n"
            f"- **Announcement Channel:** {format_guild_roster_watch_channel_display(channel_id=channel_id)} "
            "→ `Not set`\n"
            f"- **Registered Guilds:** {format_watched_guilds_inline_display(guilds=guilds)} "
            "→ `None`"
        ),
        color=embed_color,
    )


def build_guild_register_confirm_embed(
    *,
    guild: ClassicRankGuild,
    fetched_at: datetime,
    embed_color: int,
) -> discord.Embed:
    """Builds the confirmation card embed showing matched ClassicRank guild details before saving."""
    safe_name = escape_discord_text(text=guild.name)
    guild_url = _resolve_classicrank_guild_url(guild=guild)
    guild_masters = _resolve_guild_masters(guild=guild)
    gm_display = _format_guild_masters_display(guild_masters=guild_masters)
    source_footer = format_classicrank_source_footer(timestamp=fetched_at)

    # Show the banner display name only when ClassicRank provides one that differs from the canonical name.
    description_lines = [f"Register **{safe_name}** (Windia) for daily 00:00 UTC departure checks?"]
    if guild.display_name and guild.display_name != guild.name:
        description_lines.append(f"**Display Name:** {escape_discord_text(text=guild.display_name)}")
    description_lines.append(f"[View on ClassicRank]({guild_url})")
    description_lines.append("")
    description_lines.append(source_footer)

    embed = discord.Embed(
        title=f"Confirm Guild Registration: {safe_name}",
        description="\n".join(description_lines),
        color=embed_color,
    )
    embed.add_field(name="Guild Master(s)", value=gm_display, inline=True)
    embed.add_field(name="Members", value=str(guild.members), inline=True)
    if guild.emblem_image_url:
        embed.set_thumbnail(url=guild.emblem_image_url)
    return embed


def build_guild_register_confirmed_embed(
    *,
    guild: ClassicRankGuild,
    fetched_at: datetime,
    embed_color: int,
) -> discord.Embed:
    """Builds the post-registration confirmation embed explaining baseline capture timing."""
    safe_name = escape_discord_text(text=guild.name)
    guild_url = _resolve_classicrank_guild_url(guild=guild)
    source_footer = format_classicrank_source_footer(timestamp=fetched_at)
    description = (
        f"Registered **{safe_name}** (Windia) and captured its current roster as the baseline.\n"
        "No announcement was posted today. I'll start reporting departures on the next `00:00 UTC` check.\n\n"
        f"[View on ClassicRank]({guild_url})\n\n"
        f"{source_footer}"
    )
    return discord.Embed(
        title=f"Registered Guild: {safe_name}",
        description=description,
        color=embed_color,
    )
