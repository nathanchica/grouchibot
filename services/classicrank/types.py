from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from data.classicrank.validators import normalize_classicrank_character_name_key
from services.classicrank.errors import ClassicRankError


class ClassicRankLookupSource(StrEnum):
    """Origin of a resolved ClassicRank character lookup result."""

    CACHE = "cache"
    API = "api"
    STALE_FALLBACK = "stale_fallback"


@dataclass(frozen=True, slots=True)
class ClassicRankCharacter:
    """Normalized character record returned by the ClassicRank API."""

    world: str
    name: str
    display_name: str
    level: int
    job: str | None
    job_tier: int | None
    job_tier_label: str | None
    family: str | None
    fame: int
    overall_rank: int | None
    job_rank: int | None
    fame_rank: int | None
    photo_url: str | None
    verified: bool | None
    last_checked: datetime | None
    level_updated: datetime | None
    profile_url: str | None


@dataclass(frozen=True, slots=True)
class ClassicRankBatchResult:
    """Batch character lookup result from the ClassicRank API."""

    characters: tuple[ClassicRankCharacter, ...]
    source_as_of: datetime | None = None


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
    failed_names: tuple[str, ...] = ()
    error: ClassicRankError | None = None

    def get(self, *, name: str) -> ClassicRankLookupResult | None:
        """Looks up a resolved result by queried character name (case-insensitive NFC)."""
        target_key = normalize_classicrank_character_name_key(name=name.strip())
        for queried_name, lookup_result in self.results:
            if normalize_classicrank_character_name_key(name=queried_name.strip()) == target_key:
                return lookup_result
        return None
