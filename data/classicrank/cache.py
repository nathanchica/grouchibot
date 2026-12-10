from collections.abc import Sequence
from typing import Final

from sqlalchemy.ext.asyncio import AsyncSession

from data import client
from data.classicrank import executors
from data.classicrank.models import ClassicRankCharacterRecord
from data.common.retry import run_read
from data.metrics.constants import GLOBAL_METRIC_SERVER_ID, MetricName, MetricUserType
from utils.cache import AsyncTTLCache
from utils.metrics import increment_metric

CLASSICRANK_CACHE_MAXSIZE: Final[int] = 4096
CLASSICRANK_CACHE_TTL_SECONDS: Final[int] = 900

type _CacheScope = tuple[bool, int, int]
type _CacheKey = tuple[bool, int, int, str, str]
_cache_clear_generation: int = 0
_classicrank_character_cache: AsyncTTLCache[_CacheKey, ClassicRankCharacterRecord | None] = AsyncTTLCache(
    maxsize=CLASSICRANK_CACHE_MAXSIZE,
    ttl=CLASSICRANK_CACHE_TTL_SECONDS,
)


def get_classicrank_cache_scope() -> _CacheScope:
    """Returns the current `(is_initialized, client_generation, clear_generation)` cache isolation scope."""
    return (client.is_client_initialized(), client.get_client_generation(), _cache_clear_generation)


def _make_cache_key(*, world: str, normalized_name: str, scope: _CacheScope | None = None) -> _CacheKey:
    initialized, client_generation, clear_generation = scope if scope is not None else get_classicrank_cache_scope()
    return (initialized, client_generation, clear_generation, world, normalized_name)


def clone_classicrank_character(*, record: ClassicRankCharacterRecord) -> ClassicRankCharacterRecord:
    """Returns a detached copy of `ClassicRankCharacterRecord` so callers cannot mutate cached state."""
    return ClassicRankCharacterRecord(
        world=record.world,
        normalized_name=record.normalized_name,
        name=record.name,
        display_name=record.display_name,
        level=record.level,
        job=record.job,
        job_tier=record.job_tier,
        job_tier_label=record.job_tier_label,
        family=record.family,
        fame=record.fame,
        overall_rank=record.overall_rank,
        job_rank=record.job_rank,
        fame_rank=record.fame_rank,
        photo_url=record.photo_url,
        verified=record.verified,
        last_checked=record.last_checked,
        level_updated=record.level_updated,
        profile_url=record.profile_url,
        source_as_of=record.source_as_of,
        fetched_at=record.fetched_at,
        created_at=record.created_at,
        updated_at=record.updated_at,
    )


def _record_classicrank_cache_hit() -> None:
    increment_metric(
        server_id=GLOBAL_METRIC_SERVER_ID,
        metric_key=MetricName.CACHE_CLASSICRANK_HIT,
        user_type=MetricUserType.SYSTEM,
    )


def _record_classicrank_cache_miss() -> None:
    increment_metric(
        server_id=GLOBAL_METRIC_SERVER_ID,
        metric_key=MetricName.CACHE_CLASSICRANK_MISS,
        user_type=MetricUserType.SYSTEM,
    )


async def get_cached_classicrank_character(
    *,
    world: str,
    normalized_name: str,
) -> ClassicRankCharacterRecord | None:
    """Returns a cloned TTL-cached `ClassicRankCharacterRecord`, loading from PostgreSQL on cache miss."""

    async def _load() -> ClassicRankCharacterRecord | None:
        async def _read(session: AsyncSession) -> ClassicRankCharacterRecord | None:
            return await executors.select_classicrank_character(
                session=session,
                world=world,
                normalized_name=normalized_name,
            )

        return await run_read(_read)

    cached = await _classicrank_character_cache.get_or_load(
        _make_cache_key(world=world, normalized_name=normalized_name),
        loader=_load,
        on_hit=_record_classicrank_cache_hit,
        on_miss=_record_classicrank_cache_miss,
    )
    if cached is None:
        return None
    return clone_classicrank_character(record=cached)


async def get_cached_classicrank_characters(
    *,
    world: str,
    normalized_names: Sequence[str],
) -> list[ClassicRankCharacterRecord]:
    """Returns cloned TTL-cached `ClassicRankCharacterRecord` rows for a batch of normalized names."""
    unique_names = list(dict.fromkeys(normalized_names))
    if not unique_names:
        return []

    scope = get_classicrank_cache_scope()
    cache_keys = [_make_cache_key(world=world, normalized_name=name, scope=scope) for name in unique_names]

    async def _load_batch(missed_cache_keys: list[_CacheKey]) -> dict[_CacheKey, ClassicRankCharacterRecord | None]:
        missed_names = [key[4] for key in missed_cache_keys]

        async def _read(session: AsyncSession) -> list[ClassicRankCharacterRecord]:
            return await executors.select_classicrank_characters(
                session=session,
                world=world,
                normalized_names=missed_names,
            )

        loaded = await run_read(_read)
        return {_make_cache_key(world=world, normalized_name=row.normalized_name, scope=scope): row for row in loaded}

    loaded_map = await _classicrank_character_cache.get_many_or_load(
        cache_keys,
        loader=_load_batch,
        missing_value=None,
        on_hit=_record_classicrank_cache_hit,
        on_miss=_record_classicrank_cache_miss,
    )
    records = [row for row in loaded_map.values() if row is not None]
    records.sort(key=lambda item: item.normalized_name)
    return [clone_classicrank_character(record=row) for row in records]


def peek_cached_classicrank_character(
    *,
    world: str,
    normalized_name: str,
) -> tuple[bool, ClassicRankCharacterRecord | None]:
    """Synchronously returns `(found, cloned_record_or_none)` from the L1 cache when present and unexpired."""
    found, cached = _classicrank_character_cache.peek(_make_cache_key(world=world, normalized_name=normalized_name))
    if not found:
        return False, None
    if cached is None:
        return True, None
    return True, clone_classicrank_character(record=cached)


def put_cached_classicrank_character(
    *,
    record: ClassicRankCharacterRecord,
    scope: _CacheScope | None = None,
) -> None:
    """Stores a detached clone of `record` in the L1 cache when the client scope still matches."""
    if scope is not None and get_classicrank_cache_scope() != scope:
        return
    _classicrank_character_cache.set(
        _make_cache_key(world=record.world, normalized_name=record.normalized_name, scope=scope),
        clone_classicrank_character(record=record),
    )


def invalidate_classicrank_character_cache_for_scope(
    *,
    scope: _CacheScope,
    world: str,
    normalized_name: str,
) -> bool:
    """Invalidates the cached `ClassicRankCharacterRecord` for `(scope, world, normalized_name)`."""
    return _classicrank_character_cache.invalidate(
        _make_cache_key(world=world, normalized_name=normalized_name, scope=scope)
    )


def invalidate_classicrank_character_cache(*, world: str, normalized_name: str) -> bool:
    """Invalidates the cached `ClassicRankCharacterRecord` for `(world, normalized_name)`."""
    return _classicrank_character_cache.invalidate(_make_cache_key(world=world, normalized_name=normalized_name))


def clear_classicrank_character_cache() -> None:
    """Clears all cached ClassicRank character entries across all scopes."""
    global _cache_clear_generation
    _cache_clear_generation += 1
    _classicrank_character_cache.clear()
