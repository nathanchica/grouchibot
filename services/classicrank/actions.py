import asyncio
import logging
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final

from cachetools import TTLCache
from pydantic import ValidationError

from data.classicrank.cache import clear_classicrank_character_cache
from data.classicrank.models import ClassicRankCharacterRecord
from data.classicrank.mutations import (
    delete_classicrank_character,
    upsert_classicrank_character,
    upsert_classicrank_characters,
)
from data.classicrank.queries import get_classicrank_character, get_classicrank_characters
from data.classicrank.types import ClassicRankCharacterUpsertInput
from data.classicrank.validators import (
    normalize_classicrank_character_name_key,
    normalize_classicrank_world,
)
from data.common.validators import ensure_utc_datetime
from data.metrics.constants import GLOBAL_METRIC_SERVER_ID, MetricName, MetricUserType
from services.classicrank.client import (
    ClassicRankClient,
    get_classicrank_client,
    normalize_classicrank_lookup_name,
)
from services.classicrank.constants import (
    CLASSICRANK_ALIAS_CACHE_MAXSIZE,
    CLASSICRANK_DEFAULT_WORLD,
    CLASSICRANK_NEGATIVE_CACHE_MAXSIZE,
    CLASSICRANK_NEGATIVE_CACHE_TTL_SECONDS,
    CLASSICRANK_SNAPSHOT_TTL_SECONDS,
)
from services.classicrank.errors import ClassicRankError, ClassicRankErrorCode
from services.classicrank.types import (
    ClassicRankBatchLookupResult,
    ClassicRankBatchResult,
    ClassicRankCharacter,
    ClassicRankLookupResult,
    ClassicRankLookupSource,
)
from services.common import resolve_now
from services.errors import is_database_error
from utils.metrics import increment_metric

logger = logging.getLogger(__name__)

_STALE_FALLBACK_ERROR_CODES: Final[frozenset[ClassicRankErrorCode]] = frozenset(
    {
        ClassicRankErrorCode.RATE_LIMITED,
        ClassicRankErrorCode.UPSTREAM_UNAVAILABLE,
        ClassicRankErrorCode.INVALID_RESPONSE,
        ClassicRankErrorCode.AUTH_FAILED,
    }
)


@dataclass(frozen=True, slots=True)
class _BatchLookupOutcome:
    resolved_by_key: Mapping[str, ClassicRankLookupResult]
    missing_keys: frozenset[str]
    failed_keys: frozenset[str]
    error: ClassicRankError | None


_cache_generation: int = 0
_negative_cache: TTLCache[tuple[str, str], bool] = TTLCache(
    maxsize=CLASSICRANK_NEGATIVE_CACHE_MAXSIZE,
    ttl=CLASSICRANK_NEGATIVE_CACHE_TTL_SECONDS,
    timer=time.monotonic,
)
_alias_cache: TTLCache[tuple[str, str], str] = TTLCache(
    maxsize=CLASSICRANK_ALIAS_CACHE_MAXSIZE,
    ttl=CLASSICRANK_SNAPSHOT_TTL_SECONDS,
    timer=time.monotonic,
)
_inflight_lookups: dict[
    tuple[str, str, bool, timedelta | None, datetime | None, int],
    asyncio.Task[ClassicRankLookupResult],
] = {}
_inflight_batch_lookups: dict[
    tuple[str, tuple[str, ...], bool, timedelta | None, datetime | None, int],
    asyncio.Task[_BatchLookupOutcome],
] = {}


def _record_lookup_metric(*, metric_key: MetricName) -> None:
    increment_metric(
        server_id=GLOBAL_METRIC_SERVER_ID,
        metric_key=metric_key,
        user_type=MetricUserType.SYSTEM,
    )


def is_snapshot_fresh(*, fetched_at: datetime, curr_time: datetime, ttl: timedelta) -> bool:
    """Returns True when `fetched_at` is strictly younger than `ttl` relative to `curr_time`."""
    return (ensure_utc_datetime(curr_time) - ensure_utc_datetime(fetched_at)) < ttl


def _character_record_to_dto(*, record: ClassicRankCharacterRecord) -> ClassicRankCharacter:
    """Converts a persisted `ClassicRankCharacterRecord` ORM row into a `ClassicRankCharacter` DTO."""
    return ClassicRankCharacter(
        world=record.world,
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
    )


def _character_dto_to_upsert_input(
    *,
    character: ClassicRankCharacter,
    source_as_of: datetime | None = None,
) -> ClassicRankCharacterUpsertInput:
    """Converts a `ClassicRankCharacter` API DTO into a `ClassicRankCharacterUpsertInput`."""
    return ClassicRankCharacterUpsertInput(
        world=character.world,
        name=character.name,
        display_name=character.display_name,
        level=character.level,
        fame=character.fame,
        job=character.job,
        job_tier=character.job_tier,
        job_tier_label=character.job_tier_label,
        family=character.family,
        overall_rank=character.overall_rank,
        job_rank=character.job_rank,
        fame_rank=character.fame_rank,
        photo_url=character.photo_url,
        verified=character.verified,
        last_checked=character.last_checked,
        level_updated=character.level_updated,
        profile_url=character.profile_url,
        source_as_of=source_as_of,
    )


def clear_classicrank_service_caches() -> None:
    """Clears negative, alias, in-flight, and L1 data-layer ClassicRank caches."""
    global _cache_generation
    _cache_generation += 1
    _negative_cache.clear()
    _alias_cache.clear()
    _inflight_lookups.clear()
    _inflight_batch_lookups.clear()
    clear_classicrank_character_cache()


def _resolve_ttl(*, max_age: timedelta | None) -> timedelta:
    ttl = max_age if max_age is not None else timedelta(seconds=CLASSICRANK_SNAPSHOT_TTL_SECONDS)
    if not isinstance(ttl, timedelta) or ttl <= timedelta(0):
        raise ValueError("max_age must be a positive timedelta")
    return ttl


async def _load_existing_character(
    *,
    name: str,
    world: str,
    use_cache: bool,
) -> ClassicRankCharacterRecord | None:
    try:
        return await get_classicrank_character(name=name, world=world, use_cache=use_cache)
    except Exception as err:
        if is_database_error(exc=err):
            logger.warning(
                "ClassicRank DB lookup failed for %s (%s); continuing with API fetch: %s",
                name,
                world,
                type(err).__qualname__,
            )
            return None
        raise


async def _persist_fetched_character(
    *,
    character: ClassicRankCharacter,
    curr_time: datetime,
    cache_generation: int,
    source_as_of: datetime | None = None,
) -> tuple[ClassicRankCharacter, datetime]:
    if cache_generation != _cache_generation:
        return character, curr_time
    try:
        saved = await upsert_classicrank_character(
            record=_character_dto_to_upsert_input(character=character, source_as_of=source_as_of),
            curr_time=curr_time,
        )
        return _character_record_to_dto(record=saved), saved.fetched_at
    except Exception as err:
        if isinstance(err, ValidationError) or is_database_error(exc=err):
            logger.warning(
                "ClassicRank DB upsert failed for %s (%s); serving fresh API response unpersisted: %s",
                character.name,
                character.world,
                type(err).__qualname__,
            )
            return character, curr_time
        raise


async def _delete_stale_character(*, name: str, world: str, cache_generation: int) -> None:
    if cache_generation != _cache_generation:
        return
    try:
        await delete_classicrank_character(name=name, world=world)
    except Exception as err:
        if is_database_error(exc=err):
            logger.warning(
                "ClassicRank DB delete failed for missing character %s (%s): %s",
                name,
                world,
                type(err).__qualname__,
            )
            return
        raise


async def _execute_single_lookup(
    *,
    normalized_name: str,
    lookup_key: str,
    world: str,
    force_refresh: bool,
    ttl: timedelta,
    curr_time: datetime,
    client: ClassicRankClient,
    cache_generation: int,
) -> ClassicRankLookupResult:
    neg_key = (world, lookup_key)
    canonical_key = lookup_key if force_refresh else _alias_cache.get(neg_key, lookup_key)
    existing: ClassicRankCharacterRecord | None = None

    if not force_refresh:
        existing = await _load_existing_character(
            name=canonical_key,
            world=world,
            use_cache=cache_generation == _cache_generation,
        )
        if existing is not None and is_snapshot_fresh(fetched_at=existing.fetched_at, curr_time=curr_time, ttl=ttl):
            _record_lookup_metric(metric_key=MetricName.CLASSICRANK_LOOKUP_CACHE_HIT)
            return ClassicRankLookupResult(
                character=_character_record_to_dto(record=existing),
                fetched_at=existing.fetched_at,
                source=ClassicRankLookupSource.CACHE,
            )

    try:
        fetched = await client.fetch_character(name=normalized_name, world=world)
    except ClassicRankError as err:
        if err.code is ClassicRankErrorCode.NOT_FOUND:
            if cache_generation == _cache_generation:
                _negative_cache[neg_key] = True
                _alias_cache.pop(neg_key, None)
            _record_lookup_metric(metric_key=MetricName.CLASSICRANK_LOOKUP_NOT_FOUND)
            if (existing is not None and existing.normalized_name == lookup_key) or force_refresh:
                await _delete_stale_character(
                    name=normalized_name,
                    world=world,
                    cache_generation=cache_generation,
                )
            raise
        if err.code in _STALE_FALLBACK_ERROR_CODES:
            if force_refresh:
                fallback_key = _alias_cache.get(neg_key, lookup_key)
                existing = await _load_existing_character(
                    name=fallback_key,
                    world=world,
                    use_cache=cache_generation == _cache_generation,
                )
            if existing is not None:
                if err.code is ClassicRankErrorCode.AUTH_FAILED:
                    logger.error(
                        "ClassicRank API authentication failed (status=%s, reason=%s) for %s (%s); "
                        "serving stale cached snapshot",
                        err.context.status_code,
                        err.context.reason,
                        normalized_name,
                        world,
                    )
                else:
                    logger.warning(
                        "ClassicRank API lookup failed (%s) for %s (%s); serving stale cached snapshot",
                        err.code.value,
                        normalized_name,
                        world,
                    )
                _record_lookup_metric(metric_key=MetricName.CLASSICRANK_LOOKUP_STALE_FALLBACK)
                return ClassicRankLookupResult(
                    character=_character_record_to_dto(record=existing),
                    fetched_at=existing.fetched_at,
                    source=ClassicRankLookupSource.STALE_FALLBACK,
                )
            if err.code is ClassicRankErrorCode.AUTH_FAILED:
                logger.error(
                    "ClassicRank API authentication failed (status=%s, reason=%s) for %s (%s)",
                    err.context.status_code,
                    err.context.reason,
                    normalized_name,
                    world,
                )
            _record_lookup_metric(metric_key=MetricName.CLASSICRANK_LOOKUP_ERROR)
        raise

    persisted_dto, persisted_at = await _persist_fetched_character(
        character=fetched,
        curr_time=curr_time,
        cache_generation=cache_generation,
    )
    canonical_fetched_key = normalize_classicrank_character_name_key(name=persisted_dto.name)
    if cache_generation == _cache_generation:
        _negative_cache.pop(neg_key, None)
        _negative_cache.pop((persisted_dto.world, canonical_fetched_key), None)
        if persisted_dto.world == world:
            if canonical_fetched_key != lookup_key:
                _alias_cache[neg_key] = canonical_fetched_key
            else:
                _alias_cache.pop(neg_key, None)
    _record_lookup_metric(metric_key=MetricName.CLASSICRANK_LOOKUP_API_FETCH)
    return ClassicRankLookupResult(
        character=persisted_dto,
        fetched_at=persisted_at,
        source=ClassicRankLookupSource.API,
    )


async def lookup_classicrank_character(
    *,
    name: str,
    world: str = CLASSICRANK_DEFAULT_WORLD,
    force_refresh: bool = False,
    max_age: timedelta | None = None,
    now: datetime | None = None,
    client: ClassicRankClient | None = None,
) -> ClassicRankLookupResult:
    """Looks up a ClassicRank character using L1 cache -> PostgreSQL -> API with stale fallback."""
    normalized_name = normalize_classicrank_lookup_name(raw_name=name)
    normalized_world = normalize_classicrank_world(world=world)
    ttl = _resolve_ttl(max_age=max_age)
    curr_time = resolve_now(now=now)
    active_client = client if client is not None else get_classicrank_client()
    lookup_key = normalize_classicrank_character_name_key(name=normalized_name)
    cache_generation = _cache_generation

    if not force_refresh and (normalized_world, lookup_key) in _negative_cache:
        _record_lookup_metric(metric_key=MetricName.CLASSICRANK_LOOKUP_NEGATIVE_HIT)
        raise ClassicRankError.not_found(name=normalized_name, world=normalized_world)

    explicit_now = curr_time if now is not None else None
    ttl_key = None if force_refresh else ttl
    inflight_key = (normalized_world, lookup_key, force_refresh, ttl_key, explicit_now, id(active_client))
    loop = asyncio.get_running_loop()
    existing_task = _inflight_lookups.get(inflight_key)
    if existing_task is not None:
        if existing_task.get_loop() is loop:
            return await asyncio.shield(existing_task)
        _inflight_lookups.pop(inflight_key, None)

    task = loop.create_task(
        _execute_single_lookup(
            normalized_name=normalized_name,
            lookup_key=lookup_key,
            world=normalized_world,
            force_refresh=force_refresh,
            ttl=ttl,
            curr_time=curr_time,
            client=active_client,
            cache_generation=cache_generation,
        )
    )
    _inflight_lookups[inflight_key] = task

    def _cleanup(done_task: asyncio.Task[ClassicRankLookupResult]) -> None:
        if not done_task.cancelled():
            done_task.exception()
        if _inflight_lookups.get(inflight_key) is done_task:
            _inflight_lookups.pop(inflight_key, None)

    task.add_done_callback(_cleanup)
    return await asyncio.shield(task)


async def _load_existing_characters_batch(
    *,
    keys: Sequence[str],
    world: str,
    use_cache: bool,
) -> dict[str, ClassicRankCharacterRecord]:
    if not keys:
        return {}
    try:
        rows = await get_classicrank_characters(names=keys, world=world, use_cache=use_cache)
    except Exception as err:
        if is_database_error(exc=err):
            logger.warning(
                "ClassicRank batch DB lookup failed (%s); falling back to API fetch",
                type(err).__qualname__,
            )
            return {}
        raise
    return {row.normalized_name: row for row in rows}


async def _persist_fetched_characters_batch(
    *,
    characters: Sequence[ClassicRankCharacter],
    source_as_of: datetime | None,
    curr_time: datetime,
    cache_generation: int,
) -> dict[tuple[str, str], tuple[ClassicRankCharacter, datetime]]:
    if not characters:
        return {}
    if cache_generation != _cache_generation:
        return {
            (char.world, normalize_classicrank_character_name_key(name=char.name)): (char, curr_time)
            for char in characters
        }
    try:
        saved_rows = await upsert_classicrank_characters(
            records=[_character_dto_to_upsert_input(character=char, source_as_of=source_as_of) for char in characters],
            curr_time=curr_time,
        )
        return {
            (row.world, row.normalized_name): (_character_record_to_dto(record=row), row.fetched_at)
            for row in saved_rows
        }
    except Exception as err:
        if isinstance(err, ValidationError) or is_database_error(exc=err):
            logger.warning(
                "ClassicRank batch DB upsert failed (%s); serving fresh API responses unpersisted",
                type(err).__qualname__,
            )
            return {
                (char.world, normalize_classicrank_character_name_key(name=char.name)): (char, curr_time)
                for char in characters
            }
        raise


def _dedupe_batch_queries(*, names: Sequence[str]) -> list[tuple[str, str]]:
    ordered_queries: list[tuple[str, str]] = []
    seen_keys: set[str] = set()
    for raw_name in names:
        normalized_name = normalize_classicrank_lookup_name(raw_name=raw_name)
        lookup_key = normalize_classicrank_character_name_key(name=normalized_name)
        if lookup_key in seen_keys:
            continue
        seen_keys.add(lookup_key)
        ordered_queries.append((normalized_name, lookup_key))
    return ordered_queries


async def _apply_batch_stale_fallback(
    *,
    world: str,
    force_refresh: bool,
    needs_refresh: Sequence[tuple[str, str]],
    stale_by_key: Mapping[str, ClassicRankCharacterRecord],
    resolved_by_key: dict[str, ClassicRankLookupResult],
    failed_key_set: set[str],
    err: ClassicRankError,
    cache_generation: int,
) -> None:
    fallback_rows = dict(stale_by_key)
    if force_refresh:
        fallback_canonical = {
            lookup_key: _alias_cache.get((world, lookup_key), lookup_key) for _, lookup_key in needs_refresh
        }
        loaded_rows = await _load_existing_characters_batch(
            keys=list(fallback_canonical.values()),
            world=world,
            use_cache=cache_generation == _cache_generation,
        )
        for _, lookup_key in needs_refresh:
            row = loaded_rows.get(fallback_canonical[lookup_key])
            if row is not None:
                fallback_rows[lookup_key] = row

    stale_count = 0
    failed_count = 0
    for _, lookup_key in needs_refresh:
        stale_row = fallback_rows.get(lookup_key)
        if stale_row is not None:
            stale_count += 1
            _record_lookup_metric(metric_key=MetricName.CLASSICRANK_LOOKUP_STALE_FALLBACK)
            resolved_by_key[lookup_key] = ClassicRankLookupResult(
                character=_character_record_to_dto(record=stale_row),
                fetched_at=stale_row.fetched_at,
                source=ClassicRankLookupSource.STALE_FALLBACK,
            )
        else:
            failed_count += 1
            _record_lookup_metric(metric_key=MetricName.CLASSICRANK_LOOKUP_ERROR)
            failed_key_set.add(lookup_key)

    if err.code is ClassicRankErrorCode.AUTH_FAILED:
        logger.error(
            "ClassicRank batch API authentication failed (status=%s, reason=%s) for %s (%d stale fallback, %d failed)",
            err.context.status_code,
            err.context.reason,
            world,
            stale_count,
            failed_count,
        )
    else:
        logger.warning(
            "ClassicRank batch API lookup failed (%s) for %s (%d stale fallback, %d failed)",
            err.code.value,
            world,
            stale_count,
            failed_count,
        )


def _record_batch_api_match(
    *,
    world: str,
    lookup_key: str,
    persisted: tuple[ClassicRankCharacter, datetime],
    resolved_by_key: dict[str, ClassicRankLookupResult],
    cache_generation: int,
) -> None:
    dto, fetched_at = persisted
    canonical_key = normalize_classicrank_character_name_key(name=dto.name)
    if cache_generation == _cache_generation:
        _negative_cache.pop((world, lookup_key), None)
        _negative_cache.pop((dto.world, canonical_key), None)
    _record_lookup_metric(metric_key=MetricName.CLASSICRANK_LOOKUP_API_FETCH)
    resolved_by_key[lookup_key] = ClassicRankLookupResult(
        character=dto,
        fetched_at=fetched_at,
        source=ClassicRankLookupSource.API,
    )


def _resolve_batch_api_results(
    *,
    world: str,
    force_refresh: bool,
    needs_refresh: Sequence[tuple[str, str]],
    canonical_for_query: Mapping[str, str],
    stale_by_key: Mapping[str, ClassicRankCharacterRecord],
    persisted_by_key: Mapping[tuple[str, str], tuple[ClassicRankCharacter, datetime]],
    resolved_by_key: dict[str, ClassicRankLookupResult],
    missing_key_set: set[str],
    cache_generation: int,
) -> list[str]:
    matched_returned_keys: set[tuple[str, str]] = set()
    unmatched_after_pass1: list[tuple[str, str]] = []

    # Pass 1: Direct lookup key match
    for normalized_name, lookup_key in needs_refresh:
        direct_key = (world, lookup_key)
        persisted = persisted_by_key.get(direct_key)
        if persisted is not None:
            matched_returned_keys.add(direct_key)
            if cache_generation == _cache_generation:
                _alias_cache.pop((world, lookup_key), None)
            _record_batch_api_match(
                world=world,
                lookup_key=lookup_key,
                persisted=persisted,
                resolved_by_key=resolved_by_key,
                cache_generation=cache_generation,
            )
        else:
            unmatched_after_pass1.append((normalized_name, lookup_key))

    # Pass 2: Known alias match (when not force-refreshing)
    unmatched_requested: list[tuple[str, str]] = []
    for normalized_name, lookup_key in unmatched_after_pass1:
        if not force_refresh:
            canonical_key = canonical_for_query.get(lookup_key, lookup_key)
            alias_target = (world, canonical_key)
            if canonical_key != lookup_key and alias_target in persisted_by_key:
                matched_returned_keys.add(alias_target)
                _record_batch_api_match(
                    world=world,
                    lookup_key=lookup_key,
                    persisted=persisted_by_key[alias_target],
                    resolved_by_key=resolved_by_key,
                    cache_generation=cache_generation,
                )
                continue
        unmatched_requested.append((normalized_name, lookup_key))

    if not unmatched_requested:
        return []

    # Pass 3: Unmatched 1-to-1 rename vs missing
    unmatched_returned = [key for key in persisted_by_key if key[0] == world and key not in matched_returned_keys]
    if len(unmatched_requested) == 1 and len(unmatched_returned) == 1:
        _, lookup_key = unmatched_requested[0]
        returned_key = unmatched_returned[0]
        if cache_generation == _cache_generation:
            _alias_cache[(world, lookup_key)] = returned_key[1]
        _record_batch_api_match(
            world=world,
            lookup_key=lookup_key,
            persisted=persisted_by_key[returned_key],
            resolved_by_key=resolved_by_key,
            cache_generation=cache_generation,
        )
        return []

    stale_keys_to_delete: list[str] = []
    has_unmatched_returned = bool(unmatched_returned)
    for normalized_name, lookup_key in unmatched_requested:
        if not has_unmatched_returned:
            if cache_generation == _cache_generation:
                _negative_cache[(world, lookup_key)] = True
                _alias_cache.pop((world, lookup_key), None)
            if force_refresh or (lookup_key in stale_by_key and stale_by_key[lookup_key].normalized_name == lookup_key):
                stale_keys_to_delete.append(normalized_name)
        _record_lookup_metric(metric_key=MetricName.CLASSICRANK_LOOKUP_NOT_FOUND)
        missing_key_set.add(lookup_key)
    return stale_keys_to_delete


def _build_batch_lookup_result(
    *,
    ordered_queries: Sequence[tuple[str, str]],
    outcome: _BatchLookupOutcome,
) -> ClassicRankBatchLookupResult:
    ordered_results = tuple(
        (normalized_name, outcome.resolved_by_key[lookup_key])
        for normalized_name, lookup_key in ordered_queries
        if lookup_key in outcome.resolved_by_key
    )
    ordered_missing = tuple(
        normalized_name for normalized_name, lookup_key in ordered_queries if lookup_key in outcome.missing_keys
    )
    ordered_failed = tuple(
        normalized_name for normalized_name, lookup_key in ordered_queries if lookup_key in outcome.failed_keys
    )
    return ClassicRankBatchLookupResult(
        results=ordered_results,
        missing_names=ordered_missing,
        failed_names=ordered_failed,
        error=outcome.error,
    )


async def _execute_batch_lookup(
    *,
    ordered_queries: Sequence[tuple[str, str]],
    world: str,
    force_refresh: bool,
    ttl: timedelta,
    curr_time: datetime,
    client: ClassicRankClient,
    cache_generation: int,
) -> _BatchLookupOutcome:
    resolved_by_key: dict[str, ClassicRankLookupResult] = {}
    missing_key_set: set[str] = set()
    failed_key_set: set[str] = set()
    stale_by_key: dict[str, ClassicRankCharacterRecord] = {}
    canonical_for_query: dict[str, str] = {}
    needs_refresh: list[tuple[str, str]] = []

    if force_refresh:
        needs_refresh = list(ordered_queries)
    else:
        query_keys_to_load: list[str] = []
        for _normalized_name, lookup_key in ordered_queries:
            if (world, lookup_key) in _negative_cache:
                _record_lookup_metric(metric_key=MetricName.CLASSICRANK_LOOKUP_NEGATIVE_HIT)
                missing_key_set.add(lookup_key)
                continue
            canonical_key = _alias_cache.get((world, lookup_key), lookup_key)
            canonical_for_query[lookup_key] = canonical_key
            query_keys_to_load.append(canonical_key)

        existing_by_canonical = await _load_existing_characters_batch(
            keys=query_keys_to_load,
            world=world,
            use_cache=cache_generation == _cache_generation,
        )

        for normalized_name, lookup_key in ordered_queries:
            if lookup_key in missing_key_set:
                continue
            canonical_key = canonical_for_query[lookup_key]
            existing = existing_by_canonical.get(canonical_key)
            if existing is not None and is_snapshot_fresh(
                fetched_at=existing.fetched_at,
                curr_time=curr_time,
                ttl=ttl,
            ):
                _record_lookup_metric(metric_key=MetricName.CLASSICRANK_LOOKUP_CACHE_HIT)
                resolved_by_key[lookup_key] = ClassicRankLookupResult(
                    character=_character_record_to_dto(record=existing),
                    fetched_at=existing.fetched_at,
                    source=ClassicRankLookupSource.CACHE,
                )
                continue
            if existing is not None:
                stale_by_key[lookup_key] = existing
            needs_refresh.append((normalized_name, lookup_key))

    batch_error: ClassicRankError | None = None
    if needs_refresh:
        refresh_names = [normalized_name for normalized_name, _ in needs_refresh]
        api_batch: ClassicRankBatchResult | None = None
        try:
            api_batch = await client.fetch_characters_batch(
                names=refresh_names,
                world=world,
            )
        except ClassicRankError as err:
            if err.code is ClassicRankErrorCode.NOT_FOUND:
                api_batch = ClassicRankBatchResult(characters=(), source_as_of=None)
            elif err.code not in _STALE_FALLBACK_ERROR_CODES:
                raise
            else:
                batch_error = err
                await _apply_batch_stale_fallback(
                    world=world,
                    force_refresh=force_refresh,
                    needs_refresh=needs_refresh,
                    stale_by_key=stale_by_key,
                    resolved_by_key=resolved_by_key,
                    failed_key_set=failed_key_set,
                    err=err,
                    cache_generation=cache_generation,
                )

        if api_batch is not None:
            persisted_by_key = await _persist_fetched_characters_batch(
                characters=api_batch.characters,
                source_as_of=api_batch.source_as_of,
                curr_time=curr_time,
                cache_generation=cache_generation,
            )
            stale_names_to_delete = _resolve_batch_api_results(
                world=world,
                force_refresh=force_refresh,
                needs_refresh=needs_refresh,
                canonical_for_query=canonical_for_query,
                stale_by_key=stale_by_key,
                persisted_by_key=persisted_by_key,
                resolved_by_key=resolved_by_key,
                missing_key_set=missing_key_set,
                cache_generation=cache_generation,
            )
            for stale_name in stale_names_to_delete:
                await _delete_stale_character(
                    name=stale_name,
                    world=world,
                    cache_generation=cache_generation,
                )

    return _BatchLookupOutcome(
        resolved_by_key=resolved_by_key,
        missing_keys=frozenset(missing_key_set),
        failed_keys=frozenset(failed_key_set),
        error=batch_error,
    )


async def lookup_classicrank_characters_batch(
    *,
    names: Sequence[str],
    world: str = CLASSICRANK_DEFAULT_WORLD,
    force_refresh: bool = False,
    max_age: timedelta | None = None,
    now: datetime | None = None,
    client: ClassicRankClient | None = None,
) -> ClassicRankBatchLookupResult:
    """Looks up multiple ClassicRank characters using L1/DB freshness and batch API refreshes."""
    if isinstance(names, str | bytes):
        raise ValueError("names must be a sequence of character names")

    normalized_world = normalize_classicrank_world(world=world)
    ttl = _resolve_ttl(max_age=max_age)
    curr_time = resolve_now(now=now)
    active_client = client if client is not None else get_classicrank_client()
    cache_generation = _cache_generation

    ordered_queries = _dedupe_batch_queries(names=names)
    if not ordered_queries:
        return ClassicRankBatchLookupResult(results=())

    explicit_now = curr_time if now is not None else None
    ttl_key = None if force_refresh else ttl
    normalized_name_set = tuple(sorted(lookup_key for _, lookup_key in ordered_queries))
    inflight_key = (normalized_world, normalized_name_set, force_refresh, ttl_key, explicit_now, id(active_client))
    loop = asyncio.get_running_loop()
    existing_task = _inflight_batch_lookups.get(inflight_key)
    if existing_task is not None:
        if existing_task.get_loop() is loop:
            outcome = await asyncio.shield(existing_task)
            return _build_batch_lookup_result(ordered_queries=ordered_queries, outcome=outcome)
        _inflight_batch_lookups.pop(inflight_key, None)

    task = loop.create_task(
        _execute_batch_lookup(
            ordered_queries=ordered_queries,
            world=normalized_world,
            force_refresh=force_refresh,
            ttl=ttl,
            curr_time=curr_time,
            client=active_client,
            cache_generation=cache_generation,
        )
    )
    _inflight_batch_lookups[inflight_key] = task

    def _cleanup(done_task: asyncio.Task[_BatchLookupOutcome]) -> None:
        if not done_task.cancelled():
            done_task.exception()
        if _inflight_batch_lookups.get(inflight_key) is done_task:
            _inflight_batch_lookups.pop(inflight_key, None)

    task.add_done_callback(_cleanup)
    outcome = await asyncio.shield(task)
    return _build_batch_lookup_result(ordered_queries=ordered_queries, outcome=outcome)
