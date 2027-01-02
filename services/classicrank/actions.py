import asyncio
import logging
import math
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from typing import Final

from pydantic import ValidationError

from data.classicrank.cache import peek_cached_classicrank_character
from data.classicrank.models import ClassicRankCharacterRecord
from data.classicrank.mutations import (
    delete_classicrank_character,
    delete_classicrank_characters,
    upsert_classicrank_character,
    upsert_classicrank_characters,
)
from data.classicrank.queries import get_classicrank_character, get_classicrank_characters
from data.classicrank.validators import (
    normalize_classicrank_character_name_key,
    normalize_classicrank_world,
)
from data.common.errors import is_database_error
from data.common.validators import ensure_utc_datetime
from data.metrics.constants import GLOBAL_METRIC_SERVER_ID, MetricName, MetricUserType
from services.classicrank.client import (
    ClassicRankClient,
    get_classicrank_client,
    normalize_classicrank_lookup_name,
    split_classicrank_batch_chunks,
)
from services.classicrank.constants import (
    CLASSICRANK_BATCH_QUERY_MAX_BYTES,
    CLASSICRANK_DEFAULT_WORLD,
    CLASSICRANK_FREE_BATCH_LIMIT,
    CLASSICRANK_SNAPSHOT_TTL_SECONDS,
)
from services.classicrank.errors import ClassicRankError, ClassicRankErrorCode
from services.classicrank.lookup_cache import (
    InflightLookupKey,
    LookupCacheState,
    get_lookup_cache_state,
    is_lookup_cache_state_active,
)
from services.classicrank.types import (
    ClassicRankBatchLookupResult,
    ClassicRankCharacter,
    ClassicRankLookupResult,
    ClassicRankLookupSource,
)
from services.common import resolve_now
from utils.metrics import increment_metric
from utils.validation import is_strict_int

logger = logging.getLogger(__name__)

_STALE_FALLBACK_ERROR_CODES: Final[frozenset[ClassicRankErrorCode]] = frozenset(
    {
        ClassicRankErrorCode.RATE_LIMITED,
        ClassicRankErrorCode.UPSTREAM_UNAVAILABLE,
        ClassicRankErrorCode.INVALID_RESPONSE,
        ClassicRankErrorCode.AUTH_FAILED,
    }
)


def _record_lookup_metric(*, metric_key: MetricName) -> None:
    increment_metric(
        server_id=GLOBAL_METRIC_SERVER_ID,
        metric_key=metric_key,
        user_type=MetricUserType.SYSTEM,
    )


def is_snapshot_fresh(*, fetched_at: datetime, curr_time: datetime, ttl: timedelta) -> bool:
    """Returns True when `fetched_at` is strictly younger than `ttl` relative to `curr_time`."""
    return (ensure_utc_datetime(curr_time) - ensure_utc_datetime(fetched_at)) < ttl


def _resolve_ttl(*, max_age: timedelta | None) -> timedelta:
    ttl = max_age if max_age is not None else timedelta(seconds=CLASSICRANK_SNAPSHOT_TTL_SECONDS)
    if ttl <= timedelta(0):
        raise ValueError("max_age must be a positive timedelta")
    return ttl


def _resolve_batch_chunk_size(*, client: ClassicRankClient) -> int:
    raw_limit = getattr(client, "batch_limit", None)
    if is_strict_int(raw_limit) and raw_limit > 0:
        return raw_limit
    return CLASSICRANK_FREE_BATCH_LIMIT


def _resolve_batch_max_query_bytes(*, client: ClassicRankClient) -> int:
    raw_limit = getattr(client, "max_query_bytes", None)
    if is_strict_int(raw_limit) and raw_limit > 0:
        return raw_limit
    return CLASSICRANK_BATCH_QUERY_MAX_BYTES


def _resolve_batch_chunk_delay_seconds(*, client: ClassicRankClient) -> float:
    raw_delay = getattr(client, "batch_chunk_delay_seconds", None)
    if isinstance(raw_delay, bool) or not isinstance(raw_delay, int | float):
        return 0.0
    delay = float(raw_delay)
    if not math.isfinite(delay) or delay <= 0:
        return 0.0
    return delay


def _should_delete_missing_row(
    *,
    world: str,
    lookup_key: str,
    existing: ClassicRankCharacterRecord | None,
    force_refresh: bool,
    state: LookupCacheState,
) -> bool:
    if not is_lookup_cache_state_active(state=state):
        return False
    if existing is not None:
        return True
    if not force_refresh:
        return False
    found, cached = peek_cached_classicrank_character(world=world, normalized_name=lookup_key)
    return not (found and cached is None)


def _log_api_failure(
    *,
    err: ClassicRankError,
    target_label: str,
    outcome_summary: str,
) -> None:
    if err.code is ClassicRankErrorCode.AUTH_FAILED:
        logger.error(
            "ClassicRank API authentication failed (status=%s, reason=%s) for %s; %s",
            err.context.status_code,
            err.context.reason,
            target_label,
            outcome_summary,
        )
        return
    logger.warning(
        "ClassicRank API lookup failed (%s) for %s; %s",
        err.code.value,
        target_label,
        outcome_summary,
    )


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


async def _load_existing_characters(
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


async def _persist_fetched_character(
    *,
    character: ClassicRankCharacter,
    curr_time: datetime,
    state: LookupCacheState,
    source_as_of: datetime | None = None,
) -> tuple[ClassicRankCharacter, datetime]:
    if not is_lookup_cache_state_active(state=state):
        return character, curr_time
    try:
        saved = await upsert_classicrank_character(
            character=character,
            curr_time=curr_time,
            source_as_of=source_as_of,
        )
        return saved.to_character(), saved.fetched_at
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


async def _persist_fetched_characters(
    *,
    characters: Sequence[ClassicRankCharacter],
    source_as_of: datetime | None,
    curr_time: datetime,
    state: LookupCacheState,
) -> dict[tuple[str, str], tuple[ClassicRankCharacter, datetime]]:
    if not characters:
        return {}
    if not is_lookup_cache_state_active(state=state):
        return {(char.world, char.normalized_name): (char, curr_time) for char in characters}
    try:
        saved_rows = await upsert_classicrank_characters(
            characters=characters,
            curr_time=curr_time,
            source_as_of=source_as_of,
        )
        return {(row.world, row.normalized_name): (row.to_character(), row.fetched_at) for row in saved_rows}
    except Exception as err:
        if isinstance(err, ValidationError) or is_database_error(exc=err):
            logger.warning(
                "ClassicRank batch DB upsert failed (%s); serving fresh API responses unpersisted",
                type(err).__qualname__,
            )
            return {(char.world, char.normalized_name): (char, curr_time) for char in characters}
        raise


async def _delete_stale_character(*, name: str, world: str, state: LookupCacheState) -> None:
    if not is_lookup_cache_state_active(state=state):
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


async def _delete_stale_characters(*, names: Sequence[str], world: str, state: LookupCacheState) -> None:
    if not names or not is_lookup_cache_state_active(state=state):
        return
    try:
        await delete_classicrank_characters(names=names, world=world)
    except Exception as err:
        if is_database_error(exc=err):
            logger.warning(
                "ClassicRank batch DB delete failed for %d missing character(s) (%s): %s",
                len(names),
                world,
                type(err).__qualname__,
            )
            return
        raise


async def _execute_single_refresh(
    *,
    normalized_name: str,
    lookup_key: str,
    world: str,
    existing: ClassicRankCharacterRecord | None,
    force_refresh: bool,
    allow_stale_fallback: bool,
    curr_time: datetime,
    client: ClassicRankClient,
    state: LookupCacheState,
) -> ClassicRankLookupResult:
    try:
        fetched = await client.fetch_character(name=normalized_name, world=world)
    except ClassicRankError as err:
        if err.code is ClassicRankErrorCode.NOT_FOUND:
            if is_lookup_cache_state_active(state=state):
                state.mark_negative(world=world, lookup_key=lookup_key)
            _record_lookup_metric(metric_key=MetricName.CLASSICRANK_LOOKUP_NOT_FOUND)
            if _should_delete_missing_row(
                world=world,
                lookup_key=lookup_key,
                existing=existing,
                force_refresh=force_refresh,
                state=state,
            ):
                await _delete_stale_character(name=normalized_name, world=world, state=state)
            raise

        if err.code in _STALE_FALLBACK_ERROR_CODES:
            if allow_stale_fallback:
                fallback_row = existing
                if fallback_row is None and force_refresh:
                    fallback_row = await _load_existing_character(
                        name=normalized_name,
                        world=world,
                        use_cache=is_lookup_cache_state_active(state=state),
                    )
                if fallback_row is not None:
                    _log_api_failure(
                        err=err,
                        target_label=f"{normalized_name} ({world})",
                        outcome_summary="serving stale cached snapshot",
                    )
                    _record_lookup_metric(metric_key=MetricName.CLASSICRANK_LOOKUP_STALE_FALLBACK)
                    return ClassicRankLookupResult(
                        character=fallback_row.to_character(),
                        fetched_at=fallback_row.fetched_at,
                        source=ClassicRankLookupSource.STALE_FALLBACK,
                    )
            if err.code is ClassicRankErrorCode.AUTH_FAILED:
                outcome_summary = (
                    "stale fallback disabled" if not allow_stale_fallback else "no stale cached snapshot available"
                )
                _log_api_failure(
                    err=err,
                    target_label=f"{normalized_name} ({world})",
                    outcome_summary=outcome_summary,
                )
            _record_lookup_metric(metric_key=MetricName.CLASSICRANK_LOOKUP_ERROR)
        raise

    persisted_char, persisted_at = await _persist_fetched_character(
        character=fetched,
        curr_time=curr_time,
        state=state,
    )
    if is_lookup_cache_state_active(state=state):
        state.clear_negative(world=world, lookup_key=lookup_key)
        state.clear_negative(world=persisted_char.world, lookup_key=persisted_char.normalized_name)
    _record_lookup_metric(metric_key=MetricName.CLASSICRANK_LOOKUP_API_FETCH)
    return ClassicRankLookupResult(
        character=persisted_char,
        fetched_at=persisted_at,
        source=ClassicRankLookupSource.API,
    )


async def lookup_classicrank_character(
    *,
    name: str,
    world: str = CLASSICRANK_DEFAULT_WORLD,
    force_refresh: bool = False,
    respect_negative_cache: bool | None = None,
    allow_stale_fallback: bool = True,
    max_age: timedelta | None = None,
    curr_time: datetime | None = None,
    client: ClassicRankClient | None = None,
) -> ClassicRankLookupResult:
    """Looks up a ClassicRank character using L1 cache -> PostgreSQL -> API with optional stale fallback."""
    normalized_name = normalize_classicrank_lookup_name(raw_name=name)
    normalized_world = normalize_classicrank_world(world=world)
    ttl = _resolve_ttl(max_age=max_age)
    curr_time = resolve_now(curr_time=curr_time)
    active_client = client if client is not None else get_classicrank_client()
    lookup_key = normalize_classicrank_character_name_key(name=normalized_name)
    state = get_lookup_cache_state()

    # Default negative-cache handling to `not force_refresh` so existing callers keep current behavior,
    # while allowing callers like Guild Applications to bypass fresh positive rows yet still honor 404 caching.
    should_respect_negative_cache = (not force_refresh) if respect_negative_cache is None else respect_negative_cache
    if should_respect_negative_cache and state.is_negative_cached(world=normalized_world, lookup_key=lookup_key):
        _record_lookup_metric(metric_key=MetricName.CLASSICRANK_LOOKUP_NEGATIVE_HIT)
        raise ClassicRankError.not_found(name=normalized_name, world=normalized_world)

    existing: ClassicRankCharacterRecord | None = None
    if not force_refresh:
        existing = await _load_existing_character(
            name=normalized_name,
            world=normalized_world,
            use_cache=is_lookup_cache_state_active(state=state),
        )
        if existing is not None and is_snapshot_fresh(fetched_at=existing.fetched_at, curr_time=curr_time, ttl=ttl):
            _record_lookup_metric(metric_key=MetricName.CLASSICRANK_LOOKUP_CACHE_HIT)
            return ClassicRankLookupResult(
                character=existing.to_character(),
                fetched_at=existing.fetched_at,
                source=ClassicRankLookupSource.CACHE,
            )

    # Separate in-flight tasks by allow_stale_fallback so strict lookups never share a fallback-enabled result.
    inflight_key = InflightLookupKey(
        client_id=id(active_client),
        world=normalized_world,
        lookup_key=lookup_key,
        allow_stale_fallback=allow_stale_fallback,
    )
    loop = asyncio.get_running_loop()
    existing_task = state.inflight_single.get(inflight_key)
    if existing_task is not None:
        if existing_task.get_loop() is loop:
            return await asyncio.shield(existing_task)
        state.inflight_single.pop(inflight_key, None)

    task = loop.create_task(
        _execute_single_refresh(
            normalized_name=normalized_name,
            lookup_key=lookup_key,
            world=normalized_world,
            existing=existing,
            force_refresh=force_refresh,
            allow_stale_fallback=allow_stale_fallback,
            curr_time=curr_time,
            client=active_client,
            state=state,
        )
    )
    state.inflight_single[inflight_key] = task

    def _cleanup(done_task: asyncio.Task[ClassicRankLookupResult]) -> None:
        if not done_task.cancelled():
            done_task.exception()
        if state.inflight_single.get(inflight_key) is done_task:
            state.inflight_single.pop(inflight_key, None)

    task.add_done_callback(_cleanup)
    return await asyncio.shield(task)


def _partition_batch_names(
    *,
    names: Sequence[str],
) -> tuple[list[tuple[str, str]], tuple[str, ...]]:
    valid_queries: list[tuple[str, str]] = []
    seen_valid_keys: set[str] = set()
    invalid_names: list[str] = []
    seen_invalid_keys: set[str] = set()

    for raw_name in names:
        try:
            normalized_name = normalize_classicrank_lookup_name(raw_name=raw_name)
        except ClassicRankError as err:
            if err.code is not ClassicRankErrorCode.INVALID_NAME or err.context.reason == "not_a_string":
                raise
            stripped = raw_name.strip()
            invalid_key = normalize_classicrank_character_name_key(name=stripped) if stripped else ""
            if invalid_key not in seen_invalid_keys:
                seen_invalid_keys.add(invalid_key)
                invalid_names.append(stripped)
            continue

        lookup_key = normalize_classicrank_character_name_key(name=normalized_name)
        if lookup_key in seen_valid_keys:
            continue
        seen_valid_keys.add(lookup_key)
        valid_queries.append((normalized_name, lookup_key))

    return valid_queries, tuple(invalid_names)


async def _apply_batch_stale_fallback(
    *,
    world: str,
    force_refresh: bool,
    failed_refresh: Sequence[tuple[str, str]],
    stale_by_key: Mapping[str, ClassicRankCharacterRecord],
    resolved_by_key: dict[str, ClassicRankLookupResult],
    failed_key_set: set[str],
    err: ClassicRankError,
    state: LookupCacheState,
) -> None:
    fallback_rows = dict(stale_by_key)
    if force_refresh:
        loaded_rows = await _load_existing_characters(
            keys=[lookup_key for _, lookup_key in failed_refresh],
            world=world,
            use_cache=is_lookup_cache_state_active(state=state),
        )
        fallback_rows.update(loaded_rows)

    stale_count = 0
    failed_count = 0
    for _, lookup_key in failed_refresh:
        stale_row = fallback_rows.get(lookup_key)
        if stale_row is not None:
            stale_count += 1
            _record_lookup_metric(metric_key=MetricName.CLASSICRANK_LOOKUP_STALE_FALLBACK)
            resolved_by_key[lookup_key] = ClassicRankLookupResult(
                character=stale_row.to_character(),
                fetched_at=stale_row.fetched_at,
                source=ClassicRankLookupSource.STALE_FALLBACK,
            )
        else:
            failed_count += 1
            _record_lookup_metric(metric_key=MetricName.CLASSICRANK_LOOKUP_ERROR)
            failed_key_set.add(lookup_key)

    _log_api_failure(
        err=err,
        target_label=world,
        outcome_summary=f"{stale_count} stale fallback, {failed_count} failed",
    )


async def lookup_classicrank_characters(
    *,
    names: Sequence[str],
    world: str = CLASSICRANK_DEFAULT_WORLD,
    force_refresh: bool = False,
    max_age: timedelta | None = None,
    curr_time: datetime | None = None,
    client: ClassicRankClient | None = None,
) -> ClassicRankBatchLookupResult:
    """Looks up multiple ClassicRank characters using L1/DB freshness and chunked batch API refreshes."""
    if isinstance(names, str | bytes):
        raise ValueError("names must be a sequence of character names")

    normalized_world = normalize_classicrank_world(world=world)
    ttl = _resolve_ttl(max_age=max_age)
    curr_time = resolve_now(curr_time=curr_time)
    active_client = client if client is not None else get_classicrank_client()
    state = get_lookup_cache_state()

    valid_queries, invalid_names = _partition_batch_names(names=names)
    if not valid_queries:
        return ClassicRankBatchLookupResult(results=(), invalid_names=invalid_names)

    resolved_by_key: dict[str, ClassicRankLookupResult] = {}
    missing_key_set: set[str] = set()
    failed_key_set: set[str] = set()
    stale_by_key: dict[str, ClassicRankCharacterRecord] = {}
    needs_refresh: list[tuple[str, str]] = []

    if force_refresh:
        needs_refresh = list(valid_queries)
    else:
        keys_to_load: list[str] = []
        for _, lookup_key in valid_queries:
            if state.is_negative_cached(world=normalized_world, lookup_key=lookup_key):
                _record_lookup_metric(metric_key=MetricName.CLASSICRANK_LOOKUP_NEGATIVE_HIT)
                missing_key_set.add(lookup_key)
                continue
            keys_to_load.append(lookup_key)

        existing_by_key = await _load_existing_characters(
            keys=keys_to_load,
            world=normalized_world,
            use_cache=is_lookup_cache_state_active(state=state),
        )

        for normalized_name, lookup_key in valid_queries:
            if lookup_key in missing_key_set:
                continue
            existing = existing_by_key.get(lookup_key)
            if existing is not None and is_snapshot_fresh(
                fetched_at=existing.fetched_at,
                curr_time=curr_time,
                ttl=ttl,
            ):
                _record_lookup_metric(metric_key=MetricName.CLASSICRANK_LOOKUP_CACHE_HIT)
                resolved_by_key[lookup_key] = ClassicRankLookupResult(
                    character=existing.to_character(),
                    fetched_at=existing.fetched_at,
                    source=ClassicRankLookupSource.CACHE,
                )
                continue
            if existing is not None:
                stale_by_key[lookup_key] = existing
            needs_refresh.append((normalized_name, lookup_key))

    batch_error: ClassicRankError | None = None
    if needs_refresh:
        chunk_size = _resolve_batch_chunk_size(client=active_client)
        max_query_bytes = _resolve_batch_max_query_bytes(client=active_client)
        chunk_delay = _resolve_batch_chunk_delay_seconds(client=active_client)
        # Share the client's chunk splitter so each loop iteration maps 1:1 to a single HTTP request.
        name_chunks = split_classicrank_batch_chunks(
            names=[normalized_name for normalized_name, _ in needs_refresh],
            batch_limit=chunk_size,
            max_query_bytes=max_query_bytes,
        )
        query_by_name = dict(needs_refresh)
        refresh_chunks = [[(name, query_by_name[name]) for name in chunk_names] for chunk_names in name_chunks]
        queried_ok: list[tuple[str, str]] = []
        failed_refresh: list[tuple[str, str]] = []
        fetched_characters: list[ClassicRankCharacter] = []
        source_as_of: datetime | None = None

        for chunk_idx, chunk in enumerate(refresh_chunks):
            # Pace multi-chunk refreshes so consecutive requests stay within read rate limits.
            if chunk_idx > 0 and chunk_delay > 0:
                await asyncio.sleep(chunk_delay)
            chunk_names = [normalized_name for normalized_name, _ in chunk]
            try:
                api_batch = await active_client.fetch_characters(
                    names=chunk_names,
                    world=normalized_world,
                )
            except ClassicRankError as err:
                if err.code is ClassicRankErrorCode.NOT_FOUND:
                    queried_ok.extend(chunk)
                    continue
                if err.code in _STALE_FALLBACK_ERROR_CODES:
                    batch_error = err
                    failed_refresh = [
                        item for remaining_chunk in refresh_chunks[chunk_idx:] for item in remaining_chunk
                    ]
                    break
                raise

            queried_ok.extend(chunk)
            fetched_characters.extend(api_batch.characters)
            if api_batch.source_as_of is not None and (source_as_of is None or api_batch.source_as_of > source_as_of):
                source_as_of = api_batch.source_as_of

        if queried_ok:
            persisted_by_key = await _persist_fetched_characters(
                characters=fetched_characters,
                source_as_of=source_as_of,
                curr_time=curr_time,
                state=state,
            )
            stale_names_to_delete: list[str] = []
            for normalized_name, lookup_key in queried_ok:
                persisted = persisted_by_key.get((normalized_world, lookup_key))
                if persisted is not None:
                    dto, fetched_at = persisted
                    if is_lookup_cache_state_active(state=state):
                        state.clear_negative(world=normalized_world, lookup_key=lookup_key)
                    _record_lookup_metric(metric_key=MetricName.CLASSICRANK_LOOKUP_API_FETCH)
                    resolved_by_key[lookup_key] = ClassicRankLookupResult(
                        character=dto,
                        fetched_at=fetched_at,
                        source=ClassicRankLookupSource.API,
                    )
                    continue

                if is_lookup_cache_state_active(state=state):
                    state.mark_negative(world=normalized_world, lookup_key=lookup_key)
                if _should_delete_missing_row(
                    world=normalized_world,
                    lookup_key=lookup_key,
                    existing=stale_by_key.get(lookup_key),
                    force_refresh=force_refresh,
                    state=state,
                ):
                    stale_names_to_delete.append(normalized_name)
                _record_lookup_metric(metric_key=MetricName.CLASSICRANK_LOOKUP_NOT_FOUND)
                missing_key_set.add(lookup_key)

            if stale_names_to_delete:
                await _delete_stale_characters(
                    names=stale_names_to_delete,
                    world=normalized_world,
                    state=state,
                )

        if batch_error is not None:
            await _apply_batch_stale_fallback(
                world=normalized_world,
                force_refresh=force_refresh,
                failed_refresh=failed_refresh,
                stale_by_key=stale_by_key,
                resolved_by_key=resolved_by_key,
                failed_key_set=failed_key_set,
                err=batch_error,
                state=state,
            )

    return ClassicRankBatchLookupResult(
        results=tuple(
            (normalized_name, resolved_by_key[lookup_key])
            for normalized_name, lookup_key in valid_queries
            if lookup_key in resolved_by_key
        ),
        missing_names=tuple(
            normalized_name for normalized_name, lookup_key in valid_queries if lookup_key in missing_key_set
        ),
        invalid_names=invalid_names,
        failed_names=tuple(
            normalized_name for normalized_name, lookup_key in valid_queries if lookup_key in failed_key_set
        ),
        error=batch_error,
    )
