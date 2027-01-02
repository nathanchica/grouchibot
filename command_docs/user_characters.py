from typing import Final

from utils.documentation import CommandDoc

CHARACTERS_COMMAND_DOCS: Final[CommandDoc] = CommandDoc(
    name="characters",
    aliases=("chars",),
    summary="Register, list, and view game characters.",
    children=(
        CommandDoc(
            name="add",
            args="<character_name>",
            summary="Register a new character (up to 10 per account, max 25 characters per name).",
        ),
        CommandDoc(
            name="remove",
            args="<character_name>",
            summary="Remove one of your registered characters by name.",
        ),
        CommandDoc(
            name="list",
            args="[@user]",
            summary="List registered characters in this server (or a specific member's).",
        ),
        CommandDoc(
            name="view",
            args="<character_name>",
            summary="View a character's photo, job, level, and in-game fame from ClassicRank.",
        ),
        CommandDoc(
            name="who",
            args="[is] <character_name>",
            summary="Look up which server member owns a registered character.",
        ),
        CommandDoc(
            name="@user add|remove",
            args="<character_name>",
            summary="(Admin only) Add or remove a character on a server member's list.",
        ),
        CommandDoc(
            name="help",
            summary="Show this characters command usage guide.",
        ),
    ),
)

WHO_COMMAND_DOCS: Final[CommandDoc] = CommandDoc(
    name="who",
    args="[is] <character_name>",
    summary="Look up which server member owns a registered character.",
)
