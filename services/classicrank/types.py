from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum

from data.classicrank.types import ClassicRankCharacter as ClassicRankCharacter
from data.classicrank.validators import normalize_classicrank_character_name_key
from data.common.validators import normalize_nfc_name_key
from services.classicrank.errors import ClassicRankError


class ClassicRankLookupSource(StrEnum):
    """Origin of a resolved ClassicRank character lookup result."""

    CACHE = "cache"
    API = "api"
    STALE_FALLBACK = "stale_fallback"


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
