from dataclasses import dataclass
from datetime import datetime

from data.classicrank.constants import CLASSICRANK_DEFAULT_WORLD
from data.common.validators import normalize_nfc_name_key


@dataclass(frozen=True, slots=True)
class ClassicRankGuildPower:
    """Guild Power score and ranking snapshot from ClassicRank."""

    score: float | None = None
    rank: int | None = None
    world_rank: int | None = None
    rank_yesterday: int | None = None


@dataclass(frozen=True, slots=True)
class ClassicRankGuildRosterMember:
    """Normalized guild roster member entry from the ClassicRank API."""

    name: str
    world: str = CLASSICRANK_DEFAULT_WORLD
    level: int | None = None
    job: str | None = None
    role: str | None = None
    guild_master: bool = False
    joined_at: datetime | None = None
    seen_in_game: bool | None = None
    last_seen: datetime | None = None
    levels_7d: int | None = None
    probably_left: bool = False

    @property
    def normalized_name(self) -> str:
        """Returns the case-insensitive NFC-normalized lookup key for `name`."""
        return normalize_nfc_name_key(name=self.name)


@dataclass(frozen=True, slots=True)
class ClassicRankGuild:
    """Normalized guild metadata and optional roster snapshot from the ClassicRank API."""

    world: str
    name: str
    members: int = 0
    display_name: str | None = None
    classicrank_id: int | None = None
    game_guild_id: int | None = None
    emblem_image_url: str | None = None
    guild_masters: tuple[str, ...] = ()
    guild_type: str | None = None
    claimed: bool | None = None
    verified: bool | None = None
    capacity: int | None = None
    active_7d: int | None = None
    total_level: int | None = None
    average_level: float | None = None
    top15_average_level: float | None = None
    levels_7d: int | None = None
    guild_power: ClassicRankGuildPower | None = None
    url: str | None = None
    updated_at: datetime | None = None
    roster: tuple[ClassicRankGuildRosterMember, ...] = ()

    @property
    def normalized_name(self) -> str:
        """Returns the case-insensitive NFC-normalized lookup key for `name`."""
        return normalize_nfc_name_key(name=self.name)


@dataclass(frozen=True, slots=True)
class ClassicRankCharacter:
    """Normalized character snapshot from the ClassicRank API."""

    world: str
    name: str
    display_name: str
    level: int
    fame: int
    job: str | None = None
    job_tier: int | None = None
    job_tier_label: str | None = None
    family: str | None = None
    overall_rank: int | None = None
    job_rank: int | None = None
    fame_rank: int | None = None
    photo_url: str | None = None
    verified: bool | None = None
    last_checked: datetime | None = None
    level_updated: datetime | None = None
    profile_url: str | None = None
    guild_name: str | None = None

    @property
    def normalized_name(self) -> str:
        """Returns the case-insensitive NFC-normalized lookup key for `name`."""
        return normalize_nfc_name_key(name=self.name)
