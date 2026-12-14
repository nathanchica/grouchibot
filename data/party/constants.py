from datetime import timedelta
from enum import StrEnum
from typing import Final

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
DEFAULT_PARTY_PAGE_SIZE: Final[int] = 25
DEFAULT_PARTY_MEMBERS_PAGE_SIZE: Final[int] = PARTY_MEMBERS_PAGE_SIZE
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
        "avail",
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


class PartyKind(StrEnum):
    """Supported kinds for rows stored in `parties`."""

    STANDARD = "standard"
    ROTATION = "rotation"
