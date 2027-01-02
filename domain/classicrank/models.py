"""Pure frozen DTOs for ClassicRank character, guild, and lookup results."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum

from domain.classicrank.constants import CLASSICRANK_DEFAULT_WORLD
from domain.classicrank.errors import ClassicRankError
from domain.classicrank.normalization import normalize_classicrank_character_name_key
from utils.text import normalize_nfc_name_key


class ClassicRankLookupSource(StrEnum):
    """Origin of a resolved ClassicRank character lookup result."""

    CACHE = "cache"
    API = "api"
    STALE_FALLBACK = "stale_fallback"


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


@dataclass(frozen=True, slots=True)
class ClassicRankApiBatch:
    """Batch character lookup result from the ClassicRank API."""

    characters: tuple[ClassicRankCharacter, ...]
    source_as_of: datetime | None = None


@dataclass(frozen=True, slots=True)
class ClassicRankGuildSearchMatch:
    """Summary guild row returned by the ClassicRank guild search endpoint."""

    world: str
    name: str
    classicrank_id: int | None = None
    members: int | None = None
    url: str | None = None

    @property
    def normalized_name(self) -> str:
        """Returns the case-insensitive NFC-normalized lookup key for `name`."""
        return normalize_nfc_name_key(name=self.name)


@dataclass(frozen=True, slots=True)
class ClassicRankGuildSearchResult:
    """Guild exact-name search result including optional `meta.close_matches` suggestions."""

    world: str
    query: str
    matches: tuple[ClassicRankGuildSearchMatch, ...] = ()
    close_matches: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ClassicRankLookupResult:
    """Resolved character lookup result with freshness and source metadata."""

    character: ClassicRankCharacter
    fetched_at: datetime
    source: ClassicRankLookupSource

    @property
    def is_stale(self) -> bool:
        """Returns True when the result came from a stale DB fallback after an API failure."""
        return self.source is ClassicRankLookupSource.STALE_FALLBACK


@dataclass(frozen=True, slots=True)
class ClassicRankBatchLookupResult:
    """Resolved batch character lookup result across cache, DB, and ClassicRank API."""

    results: tuple[tuple[str, ClassicRankLookupResult], ...]
    missing_names: tuple[str, ...] = ()
    invalid_names: tuple[str, ...] = ()
    failed_names: tuple[str, ...] = ()
    error: ClassicRankError | None = None
    _by_key: Mapping[str, ClassicRankLookupResult] = field(init=False, repr=False, compare=False, hash=False)

    def __post_init__(self) -> None:
        index = {
            normalize_classicrank_character_name_key(name=queried_name.strip()): lookup_result
            for queried_name, lookup_result in self.results
        }
        object.__setattr__(self, "_by_key", index)

    def get(self, *, name: str) -> ClassicRankLookupResult | None:
        """Looks up a resolved result by queried character name (case-insensitive NFC) in O(1)."""
        return self._by_key.get(normalize_classicrank_character_name_key(name=name.strip()))
