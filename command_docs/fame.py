from typing import Final

from services.fame.parser import MAX_FAME_TARGETS
from utils.constants import MAX_FAME_MESSAGE_LENGTH
from utils.documentation import CommandDoc

FAME_COMMAND_DOCS: Final[CommandDoc] = CommandDoc(
    name="fame",
    summary="Give +1 fame to mentioned users, check a user's fame level, or view the fame board.",
    children=(
        CommandDoc(
            name="@user... [message]",
            summary=(
                f"Raise fame by 1 for up to {MAX_FAME_TARGETS} mentioned users "
                f"(optional message up to {MAX_FAME_MESSAGE_LENGTH} chars). "
                "Mention yourself alongside others to include yourself in the 24-hour Give fame button."
            ),
        ),
        CommandDoc(
            name="check",
            args="@user",
            summary="Check a mentioned user's fame level.",
        ),
        CommandDoc(
            name="board",
            summary="View the server's fame board and 7-day changes.",
        ),
    ),
)

DEFAME_COMMAND_DOCS: Final[CommandDoc] = CommandDoc(
    name="defame",
    summary="Drop fame by 1 for one or more mentioned users, with an optional message.",
    children=(
        CommandDoc(
            name="@user... [message]",
            summary=(
                f"Drop fame by 1 for up to {MAX_FAME_TARGETS} mentioned users "
                f"(optional message up to {MAX_FAME_MESSAGE_LENGTH} chars)."
            ),
        ),
    ),
)
