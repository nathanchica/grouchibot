from typing import Final

from utils.documentation import CommandDoc

DAILY_LEVELUP_CONFIG_COMMAND_DOCS: Final[CommandDoc] = CommandDoc(
    name="dailylevelup",
    aliases=("levelup",),
    summary="View, edit, preview, or reset daily 00:00 UTC level-up announcement settings.",
    children=(
        CommandDoc(
            name="show",
            aliases=("view",),
            summary="Show the server's current daily level-up configuration and status.",
        ),
        CommandDoc(
            name="edit",
            aliases=("ui",),
            summary="Open an interactive panel to edit daily level-up settings and preview the card.",
        ),
        CommandDoc(
            name="reset",
            summary="Reset only daily level-up settings back to defaults (with confirmation).",
        ),
    ),
)

GUILD_ROSTER_WATCH_CONFIG_COMMAND_DOCS: Final[CommandDoc] = CommandDoc(
    name="guildrosterwatch",
    aliases=("guildwatch",),
    summary="View, edit, or reset daily 00:00 UTC Windia guild roster departure watch settings.",
    children=(
        CommandDoc(
            name="show",
            aliases=("view",),
            summary="Show the server's current guild roster watch configuration and status.",
        ),
        CommandDoc(
            name="edit",
            aliases=("ui",),
            summary="Open an interactive panel to manage watched guilds and announcement channel.",
        ),
        CommandDoc(
            name="reset",
            summary="Reset only guild roster watch settings back to defaults (with confirmation).",
        ),
    ),
)

SERVER_CONFIG_COMMAND_DOCS: Final[CommandDoc] = CommandDoc(
    name="config",
    summary="View or configure server settings for this server.",
    children=(
        CommandDoc(
            name="show",
            aliases=("view",),
            summary="Show the current server configuration.",
        ),
        CommandDoc(
            name="edit",
            aliases=("ui",),
            summary="Open an interactive panel to edit server settings.",
        ),
        CommandDoc(
            name="reset",
            summary="Reset all core server settings to defaults (with confirmation).",
        ),
        DAILY_LEVELUP_CONFIG_COMMAND_DOCS,
        GUILD_ROSTER_WATCH_CONFIG_COMMAND_DOCS,
    ),
)
