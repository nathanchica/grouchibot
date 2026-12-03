from typing import Final

from utils.documentation import CommandDoc

TIMEOUT_COMMAND_DOCS: Final[CommandDoc] = CommandDoc(
    name="timeout",
    summary="Time out users from using bot commands, cancel active timeouts, or list timed-out users.",
    children=(
        CommandDoc(
            name="@user <time>",
            summary="Time out a member from bot commands (e.g. `15mins`, `3 days`; min 1 minute, max 5 years).",
        ),
        CommandDoc(
            name="cancel",
            args="@user",
            summary="End a user's active timeout early.",
        ),
        CommandDoc(
            name="list",
            summary="List all currently timed-out users and when their timeouts end.",
        ),
    ),
)
