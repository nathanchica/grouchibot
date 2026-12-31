from collections.abc import Sequence
from typing import Final

from sqlalchemy.ext.asyncio import AsyncSession

from data import client
from data.classicrank import executors
from data.classicrank.models import ClassicRankCharacterRecord
from data.client import DbLifecycleState
from data.common.retry import run_read
from data.metrics.constants import GLOBAL_METRIC_SERVER_ID, MetricName, MetricUserType
from utils.cache import AsyncTTLCache
from utils.metrics import increment_metric

CLASSICRANK_CACHE_MAXSIZE: Final[int] = 4096
CLASSICRANK_CACHE_TTL_SECONDS: Final[int] = 900

type _CacheKey = tuple[bool, int, str, str]
_classicrank_character_cache: AsyncTTLCache[_CacheKey, ClassicRankCharacterRecord | None] = AsyncTTLCache(
    maxsize=CLASSICRANK_CACHE_MAXSIZE,
    ttl=CLASSICRANK_CACHE_TTL_SECONDS,
)


def get_classicrank_cache_token() -> tuple[DbLifecycleState, int]:
    """Returns `(db_lifecycle_state, cache_generation)` for safe write-through after async DB mutations."""
    return (client.get_db_lifecycle_state(), _classicrank_character_cache.generation)


def _make_cache_key(*, world: str, normalized_name: str, lifecycle_state: DbLifecycleState | None = None) -> _CacheKey:
    initialized, db_lifecycle_id = lifecycle_state if lifecycle_state is not None else client.get_db_lifecycle_state()
    return (initialized, db_lifecycle_id, world, normalized_name)


def clone_classicrank_character(*, record: ClassicRankCharacterRecord) -> ClassicRankCharacterRecord:
    """Returns a detached copy of `ClassicRankCharacterRecord` so callers cannot mutate cached state."""
    return record.clone()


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
    return cached.clone()


async def get_cached_classicrank_characters(
    *,
    world: str,
    normalized_names: Sequence[str],
) -> list[ClassicRankCharacterRecord]:
    """Returns cloned TTL-cached `ClassicRankCharacterRecord` rows for a batch of normalized names."""
    unique_names = list(dict.fromkeys(normalized_names))
    if not unique_names:
        return []

    lifecycle_state = client.get_db_lifecycle_state()
    cache_keys = [
        _make_cache_key(world=world, normalized_name=name, lifecycle_state=lifecycle_state) for name in unique_names
    ]

    async def _load_batch(missed_cache_keys: list[_CacheKey]) -> dict[_CacheKey, ClassicRankCharacterRecord | None]:
        missed_names = [key[3] for key in missed_cache_keys]

        async def _read(session: AsyncSession) -> list[ClassicRankCharacterRecord]:
            return await executors.select_classicrank_characters(
                session=session,
                world=world,
                normalized_names=missed_names,
            )

        loaded = await run_read(_read)
        return {
            _make_cache_key(world=world, normalized_name=row.normalized_name, lifecycle_state=lifecycle_state): row
            for row in loaded
        }

    loaded_map = await _classicrank_character_cache.get_many_or_load(
        cache_keys,
        loader=_load_batch,
        missing_value=None,
        on_hit=_record_classicrank_cache_hit,
        on_miss=_record_classicrank_cache_miss,
    )
    records = [row for row in loaded_map.values() if row is not None]
    records.sort(key=lambda item: item.normalized_name)
    return [row.clone() for row in records]


def peek_cached_classicrank_character(
    *,
    world: str,
    normalized_name: str,
) -> tuple[bool, ClassicRankCharacterRecord | None]:
    """Synchronously returns `(found, cloned_record_or_none)` from the L1 cache when present and unexpired."""
    hit = _classicrank_character_cache.peek(_make_cache_key(world=world, normalized_name=normalized_name))
    if not hit[0]:
        return False, None
    if hit[1] is None:
        return True, None
    return True, hit[1].clone()


def put_cached_classicrank_character(
    *,
    record: ClassicRankCharacterRecord,
    lifecycle_state: DbLifecycleState | None = None,
    cache_generation: int | None = None,
) -> None:
    """Stores a detached clone of `record` in the L1 cache when the DB lifecycle state and generation still match."""
    if lifecycle_state is not None and client.get_db_lifecycle_state() != lifecycle_state:
        return
    _classicrank_character_cache.set(
        _make_cache_key(world=record.world, normalized_name=record.normalized_name, lifecycle_state=lifecycle_state),
        record.clone(),
        expected_generation=cache_generation,
    )


def invalidate_classicrank_character_cache(
    *,
    world: str,
    normalized_name: str,
    lifecycle_state: DbLifecycleState | None = None,
) -> bool:
    """Invalidates the cached `ClassicRankCharacterRecord` for `(world, normalized_name)` in `lifecycle_state`."""
    return _classicrank_character_cache.invalidate(
        _make_cache_key(world=world, normalized_name=normalized_name, lifecycle_state=lifecycle_state)
    )


def clear_classicrank_character_cache() -> None:
    """Clears all cached ClassicRank character entries across all DB lifecycle states."""
    _classicrank_character_cache.clear()
