from collections.abc import Sequence
from typing import Final, assert_never

import discord

from data.daily_levelup.constants import DEFAULT_DAILY_LEVELUP_MESSAGE
from data.daily_levelup.models import ServerDailyLevelupConfig
from services.classicrank.daily_levelup_types import DailyLevelupPreview
from services.server_config.daily_levelup import (
    DailyLevelupConfigStatus,
    resolve_daily_levelup_show_streaks,
    resolve_daily_levelup_status,
)
from views.server_config.formatting import format_channel_permission_names, format_role_ids_display

DAILY_LEVELUP_SAVE_ERROR: Final[str] = "Failed to save daily level-up configuration. Please try again later."
DAILY_LEVELUP_PREVIEW_ERROR: Final[str] = "Failed to render daily level-up preview. Please try again later."


def format_daily_levelup_status_display(*, config: ServerDailyLevelupConfig | None) -> str:
    """Formats the activation status label for a server's daily level-up configuration."""
    status = resolve_daily_levelup_status(config=config)
    match status:
        case DailyLevelupConfigStatus.ACTIVE:
            return "Active *(posts daily after 00:00 UTC when members level up)*"
        case DailyLevelupConfigStatus.MISSING_ROLES:
            return "Incomplete *(select at least one allowed role to enable posting)*"
        case DailyLevelupConfigStatus.MISSING_CHANNEL:
            return "Incomplete *(select an announcement channel to enable posting)*"
        case DailyLevelupConfigStatus.DISABLED:
            return "Disabled *(not configured)*"
        case _:
            assert_never(status)


def format_daily_levelup_status_warning(
    *,
    config: ServerDailyLevelupConfig | None,
    missing_permissions: Sequence[str] = (),
) -> str | None:
    """Returns persistent editor/show warnings for incomplete config or missing channel permissions."""
    warnings: list[str] = []
    status = resolve_daily_levelup_status(config=config)
    if status is DailyLevelupConfigStatus.MISSING_ROLES:
        warnings.append("**Incomplete:** select at least one allowed role to enable posting.")
    elif status is DailyLevelupConfigStatus.MISSING_CHANNEL:
        warnings.append("**Incomplete:** select an announcement channel to enable posting.")

    if missing_permissions:
        perm_names = format_channel_permission_names(missing_permissions=missing_permissions)
        warnings.append(f"**Warning:** I'm missing permissions in the selected channel: {perm_names}.")

    return "\n".join(warnings) if warnings else None


def format_daily_levelup_compact_status(
    *,
    config: ServerDailyLevelupConfig | None,
) -> str:
    """Formats a compact one-line status summary for `@grouchibot config show`."""
    status = resolve_daily_levelup_status(config=config)
    hint = "Use `config dailylevelup show` or `config dailylevelup edit`."
    if status is DailyLevelupConfigStatus.ACTIVE:
        assert config is not None
        role_count = len(config.allowed_role_ids)
        role_label = "1 role" if role_count == 1 else f"{role_count} roles"
        return f"Active (<#{config.channel_id}>, {role_label}). {hint}"
    if status is DailyLevelupConfigStatus.MISSING_ROLES:
        assert config is not None
        return f"Incomplete (<#{config.channel_id}>, no allowed roles). {hint}"
    if status is DailyLevelupConfigStatus.MISSING_CHANNEL:
        assert config is not None
        role_count = len(config.allowed_role_ids)
        role_label = "1 role" if role_count == 1 else f"{role_count} roles"
        return f"Incomplete (no channel, {role_label}). {hint}"
    return f"Disabled. {hint}"


def format_daily_levelup_channel_display(*, channel_id: int | None) -> str:
    """Formats the configured daily level-up announcement channel ID for display."""
    if channel_id is None:
        return "Not set"
    return f"<#{channel_id}>"


def format_daily_levelup_roles_display(
    *,
    role_ids: Sequence[int | str],
    guild: discord.Guild | None,
) -> str:
    """Formats configured allowed role IDs for display without pinging."""
    return format_role_ids_display(
        role_ids=role_ids,
        guild=guild,
        empty_display="None *(select at least one role to enable posting)*",
        show_everyone_label=True,
    )


def format_daily_levelup_message_display(*, message: str | None) -> str:
    """Formats the custom daily level-up message or shows the default fallback."""
    if message is None:
        return f"{DEFAULT_DAILY_LEVELUP_MESSAGE} *(default)*"
    return message


def format_daily_levelup_streaks_display(*, show_streaks: bool) -> str:
    """Formats the daily level-up streak display toggle for config embeds and editor panels."""
    if show_streaks:
        return "Enabled *(shows 🔥2+ for consecutive UTC days)*"
    return "Disabled *(streaks hidden)*"


def format_daily_levelup_preview_header(*, preview: DailyLevelupPreview) -> str:
    """Formats the ephemeral preview header clarifying sample vs live data and no-post behavior."""
    if preview.is_sample:
        return "Preview using **sample rows** (no eligible level-ups recorded yet today). Nothing was posted or saved."
    row_label = "1 level-up" if len(preview.rows) == 1 else f"{len(preview.rows)} level-ups"
    return f"Preview using **today's live data** ({row_label}). Nothing was posted or saved."


def build_daily_levelup_config_embed(
    *,
    config: ServerDailyLevelupConfig | None,
    guild: discord.Guild | None,
    embed_color: int,
    title: str = "Daily Level-Up Configuration",
    description: str | None = None,
    missing_permissions: Sequence[str] = (),
) -> discord.Embed:
    """Builds a summary embed displaying a server's daily level-up announcement settings."""
    embed = discord.Embed(
        title=title,
        description=description,
        color=embed_color,
    )
    channel_id = config.channel_id if config is not None else None
    role_ids = config.allowed_role_ids if config is not None else ()
    message = config.message if config is not None else None
    show_streaks = resolve_daily_levelup_show_streaks(config=config)

    embed.add_field(
        name="Status",
        value=format_daily_levelup_status_display(config=config),
        inline=False,
    )
    embed.add_field(
        name="Announcement Channel",
        value=format_daily_levelup_channel_display(channel_id=channel_id),
        inline=False,
    )
    embed.add_field(
        name="Allowed Roles",
        value=format_daily_levelup_roles_display(role_ids=role_ids, guild=guild),
        inline=False,
    )
    embed.add_field(
        name="Message",
        value=format_daily_levelup_message_display(message=message),
        inline=False,
    )
    embed.add_field(
        name="Level-Up Streaks",
        value=format_daily_levelup_streaks_display(show_streaks=show_streaks),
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


def build_daily_levelup_reset_prompt_embed(
    *,
    config: ServerDailyLevelupConfig | None,
    guild: discord.Guild | None,
    embed_color: int,
) -> discord.Embed:
    """Builds the confirmation prompt embed for resetting daily level-up settings."""
    channel_id = config.channel_id if config is not None else None
    role_ids = config.allowed_role_ids if config is not None else ()
    message = config.message if config is not None else None
    show_streaks = resolve_daily_levelup_show_streaks(config=config)
    return discord.Embed(
        title="Reset Daily Level-Up Settings?",
        description=(
            "This will clear only your server's daily level-up settings and disable daily announcements. "
            "Core server settings (embed color, admin roles, blocked roles, party divider, fame emojis) "
            "are not affected.\n\n"
            f"- **Announcement Channel:** {format_daily_levelup_channel_display(channel_id=channel_id)} "
            "→ `Not set`\n"
            f"- **Allowed Roles:** {format_daily_levelup_roles_display(role_ids=role_ids, guild=guild)} "
            "→ `None`\n"
            f"- **Message:** {format_daily_levelup_message_display(message=message)} "
            f"→ `{DEFAULT_DAILY_LEVELUP_MESSAGE}` *(default)*\n"
            f"- **Level-Up Streaks:** {format_daily_levelup_streaks_display(show_streaks=show_streaks)} "
            "→ `Enabled` *(default)*"
        ),
        color=embed_color,
    )
