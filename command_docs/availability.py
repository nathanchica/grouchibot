from typing import Final

from utils.documentation import CommandDoc

AVAILABILITY_COMMAND_DOCS: Final[CommandDoc] = CommandDoc(
    name="availability",
    aliases=("avail",),
    summary="View personal availability schedules (edits use `/availability` slash commands).",
    children=(
        CommandDoc(
            name="view",
            args="[@user]",
            summary="View your availability (or another server member's) in UTC with a local-timezone button.",
        ),
        CommandDoc(
            name="help",
            summary="Show this availability command usage guide.",
        ),
    ),
)
