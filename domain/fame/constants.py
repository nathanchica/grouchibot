"""Pure constants, limits, and enums for server fame."""

from datetime import timedelta
from enum import StrEnum
from typing import Final, Literal

DEFAULT_FAME_BOARD_LOOKBACK: Final[timedelta] = timedelta(days=7)
DEFAULT_FAME_BOARD_PAGE_SIZE: Final[int] = 10
DEFAULT_FAME_JOIN_EMOJI: Final[str] = "👍"
REACTION_FAME_MAX_AGE: Final[timedelta] = timedelta(hours=24)
MAX_FAME_TARGETS: Final[int] = 50

FameAction = Literal["raise", "drop"]


class FameTransactionType(StrEnum):
    """Supported transaction types for fame audit records."""

    STANDARD = "standard"
    ADMIN_OVERRIDE = "admin_override"


class FameSource(StrEnum):
    """Supported trigger sources for fame transactions."""

    FAME_RAISE_COMMAND = "fame_raise_command"
    FAME_DROP_COMMAND = "fame_drop_command"
    FAME_MENTION_COMMAND = "fame_mention_command"
    DEFAME_MENTION_COMMAND = "defame_mention_command"
    FAME_SET_COMMAND = "fame_set_command"
    GIVE_FAME_BUTTON = "give_fame_button"
    FAME_REPLY_REACTION = "fame_reply_reaction"
    FAME_REACTION = "fame_reaction"
    DEFAME_REACTION = "defame_reaction"


MENTION_COMMAND_FAME_SOURCES: Final[frozenset[FameSource]] = frozenset(
    {
        FameSource.FAME_MENTION_COMMAND,
        FameSource.DEFAME_MENTION_COMMAND,
    }
)
