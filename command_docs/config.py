from typing import Final

from utils.documentation import CommandDoc

CONFIG_COMMAND_DOCS: Final[CommandDoc] = CommandDoc(
    name="config",
    aliases=("settings",),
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
            summary="Reset all server settings to defaults (with confirmation).",
        ),
    ),
)
