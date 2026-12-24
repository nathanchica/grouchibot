from typing import Final

from command_docs.availability import AVAILABILITY_COMMAND_DOCS
from command_docs.fame import DEFAME_COMMAND_DOCS, FAME_COMMAND_DOCS
from command_docs.party import PARTY_COMMAND_DOCS
from command_docs.profile import PROFILE_COMMAND_DOCS
from command_docs.server_config import SERVER_CONFIG_COMMAND_DOCS
from command_docs.timeout import TIMEOUT_COMMAND_DOCS
from command_docs.user_characters import CHARACTERS_COMMAND_DOCS, WHO_COMMAND_DOCS
from command_docs.user_settings import SETTINGS_COMMAND_DOCS
from utils.documentation import CommandDoc

HELP_COMMAND_DOCS: Final[CommandDoc] = CommandDoc(
    name="help",
    summary="Available top-level mention commands. Run a command without arguments to view its detailed usage.",
    children=(
        FAME_COMMAND_DOCS,
        DEFAME_COMMAND_DOCS,
        SERVER_CONFIG_COMMAND_DOCS,
        PROFILE_COMMAND_DOCS,
        TIMEOUT_COMMAND_DOCS,
        PARTY_COMMAND_DOCS,
        SETTINGS_COMMAND_DOCS,
        CHARACTERS_COMMAND_DOCS,
        WHO_COMMAND_DOCS,
        AVAILABILITY_COMMAND_DOCS,
        CommandDoc(
            name="help",
            summary="Show available top-level mention commands and their usage.",
        ),
    ),
)
