import asyncio
import time
from dataclasses import dataclass, field

from cachetools import TTLCache

from data.classicrank.cache import clear_classicrank_character_cache
from services.classicrank.constants import (
    CLASSICRANK_NEGATIVE_CACHE_MAXSIZE,
    CLASSICRANK_NEGATIVE_CACHE_TTL_SECONDS,
)
from services.classicrank.types import ClassicRankLookupResult


@dataclass(frozen=True, slots=True, kw_only=True)
class CharacterLookupKey:
    """Composite cache key identifying a ClassicRank character by world and normalized name."""

    world: str
    lookup_key: str


@dataclass(frozen=True, slots=True, kw_only=True)
class InflightLookupKey:
    """Single-flight key scoping concurrent ClassicRank API requests by client, target, and fallback policy."""

    client_id: int
    world: str
    lookup_key: str
    allow_stale_fallback: bool


@dataclass(slots=True)
class LookupCacheState:
    """In-memory upstream API lookup cache state (negative 404 cache and in-flight single-flight requests)."""

    negative_cache: TTLCache[CharacterLookupKey, bool] = field(
        default_factory=lambda: TTLCache(
            maxsize=CLASSICRANK_NEGATIVE_CACHE_MAXSIZE,
            ttl=CLASSICRANK_NEGATIVE_CACHE_TTL_SECONDS,
            timer=time.monotonic,
        )
    )
    inflight_single: dict[InflightLookupKey, asyncio.Task[ClassicRankLookupResult]] = field(default_factory=dict)

    def is_negative_cached(self, *, world: str, lookup_key: str) -> bool:
        """Returns True when the upstream API recently reported 404 for `(world, lookup_key)`."""
        return CharacterLookupKey(world=world, lookup_key=lookup_key) in self.negative_cache

    def mark_negative(self, *, world: str, lookup_key: str) -> None:
        """Records a recent upstream 404 for `(world, lookup_key)`."""
        self.negative_cache[CharacterLookupKey(world=world, lookup_key=lookup_key)] = True

    def clear_negative(self, *, world: str, lookup_key: str) -> None:
        """Removes any cached upstream 404 entry for `(world, lookup_key)`."""
        self.negative_cache.pop(CharacterLookupKey(world=world, lookup_key=lookup_key), None)


_cache_state: LookupCacheState = LookupCacheState()


def get_lookup_cache_state() -> LookupCacheState:
    """Returns the currently active upstream ClassicRank lookup cache state."""
    return _cache_state


def is_lookup_cache_state_active(*, state: LookupCacheState) -> bool:
    """Returns True when `state` has not been replaced by `clear_classicrank_caches()`."""
    # In-flight lookups capture the state object at start so a cache reset prevents stale writes.
    return state is _cache_state


def clear_classicrank_caches() -> None:
    """Clears upstream negative/in-flight caches and the L1 data-layer ClassicRank character cache."""
    global _cache_state
    _cache_state = LookupCacheState()
    clear_classicrank_character_cache()
