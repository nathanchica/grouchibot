"""Pure constants and enums shared across ClassicRank domain, persistence, and service layers."""

from enum import StrEnum
from typing import Final

CLASSICRANK_DEFAULT_WORLD: Final[str] = "windia"
CLASSICRANK_WORLD_MAX_LENGTH: Final[int] = 32
CLASSICRANK_WORLD_PATTERN: Final[str] = r"^[a-z0-9_-]+$"

CLASSICRANK_CHARACTER_NAME_MAX_LENGTH: Final[int] = 25
CLASSICRANK_CHARACTER_NORMALIZED_NAME_MAX_LENGTH: Final[int] = CLASSICRANK_CHARACTER_NAME_MAX_LENGTH * 3
CLASSICRANK_TEXT_FIELD_MAX_LENGTH: Final[int] = 64
CLASSICRANK_GUILD_NAME_MAX_LENGTH: Final[int] = CLASSICRANK_TEXT_FIELD_MAX_LENGTH
CLASSICRANK_GUILD_NORMALIZED_NAME_MAX_LENGTH: Final[int] = CLASSICRANK_GUILD_NAME_MAX_LENGTH * 3
CLASSICRANK_URL_MAX_LENGTH: Final[int] = 2048

CLASSICRANK_SITE_URL: Final[str] = "https://classicrank.com"
CLASSICRANK_GUILD_CLOSE_MATCHES_MAX: Final[int] = 5

# Canonical job families returned by ClassicRank character snapshots.
CLASSICRANK_JOB_FAMILIES: Final[tuple[str, ...]] = (
    "Beginner",
    "Bowman",
    "Magician",
    "Pirate",
    "Thief",
    "Warrior",
)


class ClassicRankGuildSnapshotKind(StrEnum):
    """Distinguishes shared daily snapshots from per-server registration baseline snapshots."""

    DAILY = "daily"
    REGISTRATION = "registration"
