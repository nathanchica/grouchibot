from typing import Final

from domain.fame.constants import MAX_FAME_TARGETS
from utils.documentation import CommandDoc

FAME_COMMAND_DOCS: Final[CommandDoc] = CommandDoc(
    name="fame",
    summary="Give +1 fame to mentioned users, check a user's fame level, or view the fame board.",
    children=(
        CommandDoc(
            name="@user...",
            summary=(
                f"Raise fame by 1 for up to {MAX_FAME_TARGETS} mentioned users "
                "(extra text after the mentions is ignored). "
                "Others can react to your message to raise the mentioned users' fame too."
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
    summary="Drop fame by 1 for one or more mentioned users.",
    children=(
        CommandDoc(
            name="@user...",
            summary=(
                f"Drop fame by 1 for up to {MAX_FAME_TARGETS} mentioned users "
                "(extra text after the mentions is ignored)."
            ),
        ),
    ),
)
