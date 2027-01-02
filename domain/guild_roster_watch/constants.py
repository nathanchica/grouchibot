"""Pure constants and enums for daily guild roster watch configuration."""

from enum import StrEnum
from typing import Final

from domain.classicrank.constants import CLASSICRANK_DEFAULT_WORLD

GUILD_ROSTER_WATCH_MAX_GUILDS: Final[int] = 10
GUILD_ROSTER_WATCH_WORLD: Final[str] = CLASSICRANK_DEFAULT_WORLD


class GuildRosterWatchConfigStatus(StrEnum):
    """Activation state for a server's guild roster watch configuration."""

    ACTIVE = "active"
    MISSING_GUILDS = "missing_guilds"
    MISSING_CHANNEL = "missing_channel"
    DISABLED = "disabled"
