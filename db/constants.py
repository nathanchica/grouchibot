from datetime import timedelta
from enum import StrEnum
from typing import Final, Literal

COLLECTION_USER_FAME_TOTALS: Final[str] = "user_fame_totals"
COLLECTION_FAME_TRANSACTIONS: Final[str] = "fame_transactions"
COLLECTION_FAME_CARDS: Final[str] = "fame_cards"
COLLECTION_SERVER_CONFIGS: Final[str] = "server_configs"
COLLECTION_USER_TIMEOUTS: Final[str] = "user_timeouts"
COLLECTION_PARTIES: Final[str] = "parties"
DEFAULT_DATABASE_NAME: Final[str] = "grouchibot"
DEFAULT_FAME_CARD_TTL: Final[timedelta] = timedelta(hours=24)
DEFAULT_TEMP_PARTY_DURATION: Final[timedelta] = timedelta(minutes=30)
MIN_TEMP_PARTY_SECONDS: Final[int] = 60
MAX_TEMP_PARTY_SECONDS: Final[int] = 5 * 365 * 24 * 60 * 60
PARTY_NAME_MAX_LENGTH: Final[int] = 50
PARTY_ALIAS_MAX_LENGTH: Final[int] = 8
PARTY_DESCRIPTION_MAX_LENGTH: Final[int] = 50
PARTY_BIO_MAX_LENGTH: Final[int] = 50
PARTY_MAX_MEMBERS: Final[int] = 1000
PARTY_MAX_LEADERS: Final[int] = 25
PARTY_MEMBERS_PAGE_SIZE: Final[int] = 15
PARTY_ALIAS_PATTERN: Final[str] = r"^[a-z0-9_-]{1,8}$"
PARTY_RESERVED_ALIASES: Final[frozenset[str]] = frozenset(
    {
        "create",
        "list",
        "view",
        "join",
        "leave",
        "help",
        "self",
        "add",
        "remove",
        "kick",
        "edit",
        "promote",
        "demote",
        "delete",
        "move",
        "mv",
    }
)


class EmbedColor(StrEnum):
    """Supported preset embed colors for server configurations."""

    AQUA = "aqua"
    BLUE = "blue"
    BLURPLE = "blurple"
    GOLD = "gold"
    GREEN = "green"
    ORANGE = "orange"
    PINK = "pink"
    PURPLE = "purple"
    RED = "red"
    TEAL = "teal"
    YELLOW = "yellow"
    GREY = "grey"
    WHITE = "white"
    BLACK = "black"

    @property
    def hex_value(self) -> int:
        """Returns the 24-bit RGB integer value for this embed color."""
        return EMBED_COLOR_VALUES[self]


EMBED_COLOR_VALUES: Final[dict[EmbedColor, int]] = {
    EmbedColor.AQUA: 0x00FFFF,
    EmbedColor.BLUE: 0x3498DB,
    EmbedColor.BLURPLE: 0x5865F2,
    EmbedColor.GOLD: 0xF1C40F,
    EmbedColor.GREEN: 0x2ECC71,
    EmbedColor.ORANGE: 0xE67E22,
    EmbedColor.PINK: 0xEB459F,
    EmbedColor.PURPLE: 0x9B59B6,
    EmbedColor.RED: 0xED4245,
    EmbedColor.TEAL: 0x1ABC9C,
    EmbedColor.YELLOW: 0xFEE75C,
    EmbedColor.GREY: 0x95A5A6,
    EmbedColor.WHITE: 0xFFFFFF,
    EmbedColor.BLACK: 0x000000,
}

DEFAULT_EMBED_COLOR: Final[EmbedColor] = EmbedColor.AQUA

TransactionType = Literal["standard", "admin_override"]
FameCardAction = Literal["raise"]


class FameSource(StrEnum):
    """Supported trigger sources for fame transactions."""

    FAME_RAISE_COMMAND = "fame_raise_command"
    FAME_DROP_COMMAND = "fame_drop_command"
    FAME_MENTION_COMMAND = "fame_mention_command"
    DEFAME_MENTION_COMMAND = "defame_mention_command"
    FAME_SET_COMMAND = "fame_set_command"
    GIVE_FAME_BUTTON = "give_fame_button"
    FAME_REACTION = "fame_reaction"
    DEFAME_REACTION = "defame_reaction"


MENTION_COMMAND_FAME_SOURCES: Final[frozenset[FameSource]] = frozenset(
    {
        FameSource.FAME_MENTION_COMMAND,
        FameSource.DEFAME_MENTION_COMMAND,
    }
)


class PartyCategory(StrEnum):
    """Supported categories for server parties."""

    TRAINING = "training"
    BOSS = "boss"
    QUEST = "quest"
    MOVIE = "movie"
    SERIES = "series"
    OTHER = "other"


class PartyAccess(StrEnum):
    """Supported join access modes for server parties."""

    PUBLIC = "public"
    PRIVATE = "private"


class PartyMembershipType(StrEnum):
    """Supported membership types for party members."""

    PERMANENT = "permanent"
    TEMPORARY = "temporary"
