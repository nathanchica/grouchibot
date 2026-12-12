import asyncio
import time
from collections.abc import Sequence
from datetime import datetime
from typing import Final

from cachetools import TTLCache
from sqlalchemy.ext.asyncio import AsyncSession

from data import client
from data.client import ClientCacheScope
from data.common.retry import run_read
from data.common.validators import ensure_utc_datetime
from data.metrics.constants import MetricName, MetricUserType
from data.timeout import executors
from data.timeout.models import UserTimeout
from utils.metrics import increment_metric

TIMEOUT_CACHE_MAXSIZE: Final[int] = 1024
# Checked on every command/interaction (`check_user_restriction`); read accessors already filter `expires_at`
# dynamically against `curr_time`, every timeout mutation/sweep updates or invalidates the cache, and daily
# UTC snapshot/maintenance wakes preload active server maps (25h TTL).
TIMEOUT_CACHE_TTL_SECONDS: Final[int] = 90_000

_CacheKey = tuple[bool, int, int]
_CacheEntry = tuple[datetime, dict[int, UserTimeout]]
_InflightEntry = tuple[datetime, asyncio.Task[dict[int, UserTimeout]]]
_cache: TTLCache[_CacheKey, _CacheEntry] = TTLCache(
    maxsize=TIMEOUT_CACHE_MAXSIZE,
    ttl=TIMEOUT_CACHE_TTL_SECONDS,
    timer=time.monotonic,
)
_inflight: dict[_CacheKey, _InflightEntry] = {}
_cache_generation: int = 0
_mutation_versions: dict[int, int] = {}


def _make_cache_key(*, server_id: int, scope: ClientCacheScope | None = None) -> _CacheKey:
    initialized, generation = scope if scope is not None else client.get_client_cache_scope()
    return (initialized, generation, server_id)


def get_timeout_cache_token() -> tuple[ClientCacheScope, int]:
    """Returns `(client_scope, cache_generation)` so mutations can ignore stale scope writes."""
    return (client.get_client_cache_scope(), _cache_generation)


def _matches_cache_token(*, scope: ClientCacheScope | None, cache_generation: int | None) -> bool:
    if scope is not None and client.get_client_cache_scope() != scope:
        return False
    return not (cache_generation is not None and _cache_generation != cache_generation)


def clone_user_timeout(*, timeout: UserTimeout) -> UserTimeout:
    """Returns a detached copy of `UserTimeout` so callers cannot mutate cached ORM instances."""
    return UserTimeout(
        server_id=timeout.server_id,
        user_id=timeout.user_id,
        moderator_id=timeout.moderator_id,
        created_at=timeout.created_at,
        expires_at=timeout.expires_at,
    )


async def _get_cached_server_timeouts(*, server_id: int, curr_time: datetime) -> dict[int, UserTimeout]:
    resolved_curr_time = ensure_utc_datetime(curr_time)
    key = _make_cache_key(server_id=server_id)
    entry = _cache.get(key)
    if entry is not None:
        fetched_curr_time, cached_map = entry
        if resolved_curr_time >= fetched_curr_time:
            increment_metric(
                server_id=server_id,
                metric_key=MetricName.CACHE_USER_TIMEOUT_HIT,
                user_type=MetricUserType.SYSTEM,
            )
            return cached_map

    loop = asyncio.get_running_loop()
    existing = _inflight.get(key)
    if existing is not None:
        inflight_curr_time, existing_task = existing
        if existing_task.get_loop() is loop:
            if resolved_curr_time >= inflight_curr_time:
                increment_metric(
                    server_id=server_id,
                    metric_key=MetricName.CACHE_USER_TIMEOUT_HIT,
                    user_type=MetricUserType.SYSTEM,
                )
                return await asyncio.shield(existing_task)
        else:
            _inflight.pop(key, None)

    increment_metric(
        server_id=server_id,
        metric_key=MetricName.CACHE_USER_TIMEOUT_MISS,
        user_type=MetricUserType.SYSTEM,
    )

    async def _read(session: AsyncSession) -> dict[int, UserTimeout]:
        active = await executors.select_server_timeouts(
            session=session,
            server_id=server_id,
            curr_time=resolved_curr_time,
            include_expired=False,
        )
        return {item.user_id: item for item in active if item.expires_at > resolved_curr_time}

    task = loop.create_task(run_read(_read))
    entry_token: _InflightEntry = (resolved_curr_time, task)
    _inflight[key] = entry_token

    def _on_load_done(done_task: asyncio.Task[dict[int, UserTimeout]]) -> None:
        try:
            if done_task.cancelled():
                return
            if done_task.exception() is not None:
                return
            if _inflight.get(key) is entry_token:
                _cache[key] = (resolved_curr_time, done_task.result())
        finally:
            if _inflight.get(key) is entry_token:
                _inflight.pop(key, None)

    task.add_done_callback(_on_load_done)
    return await asyncio.shield(task)


async def get_cached_user_timeout(*, server_id: int, user_id: int, curr_time: datetime) -> UserTimeout | None:
    """Returns a cloned TTL-cached active `UserTimeout` for `(server_id, user_id)`, or `None`."""
    resolved_curr_time = ensure_utc_datetime(curr_time)
    cached = await _get_cached_server_timeouts(server_id=server_id, curr_time=resolved_curr_time)
    item = cached.get(user_id)
    if item is None or item.expires_at <= resolved_curr_time:
        return None
    return clone_user_timeout(timeout=item)


async def get_cached_server_timeouts(*, server_id: int, curr_time: datetime) -> dict[int, UserTimeout]:
    """Returns a cloned TTL-cached `{user_id: UserTimeout}` map of active timeouts for `server_id`."""
    resolved_curr_time = ensure_utc_datetime(curr_time)
    cached = await _get_cached_server_timeouts(server_id=server_id, curr_time=resolved_curr_time)
    return {
        uid: clone_user_timeout(timeout=item) for uid, item in cached.items() if item.expires_at > resolved_curr_time
    }


def peek_cached_user_timeout(
    *,
    server_id: int,
    user_id: int,
    curr_time: datetime,
) -> tuple[bool, UserTimeout | None]:
    """Synchronously returns `(found, cloned_timeout_or_none)` from the cache when present and unexpired."""
    resolved_curr_time = ensure_utc_datetime(curr_time)
    entry = _cache.get(_make_cache_key(server_id=server_id))
    if entry is None:
        return False, None
    fetched_curr_time, cached_map = entry
    if resolved_curr_time < fetched_curr_time:
        return False, None
    item = cached_map.get(user_id)
    if item is None or item.expires_at <= resolved_curr_time:
        return True, None
    return True, clone_user_timeout(timeout=item)


def apply_cached_user_timeout_upsert(
    *,
    timeout: UserTimeout,
    scope: ClientCacheScope | None = None,
    cache_generation: int | None = None,
) -> bool:
    """Updates an already-cached server timeout map with an upserted `UserTimeout`."""
    if not _matches_cache_token(scope=scope, cache_generation=cache_generation):
        return False
    _mutation_versions[timeout.server_id] = _mutation_versions.get(timeout.server_id, 0) + 1
    key = _make_cache_key(server_id=timeout.server_id, scope=scope)
    _inflight.pop(key, None)
    entry = _cache.get(key)
    if entry is None:
        return False
    fetched_curr_time, cached_map = entry
    updated = dict(cached_map)
    updated[timeout.user_id] = clone_user_timeout(timeout=timeout)
    _cache[key] = (fetched_curr_time, updated)
    return True


def apply_cached_user_timeout_delete(
    *,
    server_id: int,
    user_id: int,
    scope: ClientCacheScope | None = None,
    cache_generation: int | None = None,
) -> bool:
    """Removes `user_id` from an already-cached server timeout map."""
    if not _matches_cache_token(scope=scope, cache_generation=cache_generation):
        return False
    _mutation_versions[server_id] = _mutation_versions.get(server_id, 0) + 1
    key = _make_cache_key(server_id=server_id, scope=scope)
    _inflight.pop(key, None)
    entry = _cache.get(key)
    if entry is None:
        return False
    fetched_curr_time, cached_map = entry
    updated = {uid: item for uid, item in cached_map.items() if uid != user_id}
    _cache[key] = (fetched_curr_time, updated)
    return True


def prune_cached_expired_user_timeouts(
    *,
    curr_time: datetime,
    scope: ClientCacheScope | None = None,
    cache_generation: int | None = None,
) -> int:
    """Removes expired timeout entries across active-scope cached server maps."""
    if not _matches_cache_token(scope=scope, cache_generation=cache_generation):
        return 0
    resolved_curr_time = ensure_utc_datetime(curr_time)
    initialized, generation = scope if scope is not None else client.get_client_cache_scope()
    pruned = 0
    for key, entry in list(_cache.items()):
        if key[0] != initialized or key[1] != generation:
            continue
        fetched_curr_time, cached_map = entry
        remaining = {uid: item for uid, item in cached_map.items() if item.expires_at > resolved_curr_time}
        removed = len(cached_map) - len(remaining)
        if removed > 0:
            server_id = key[2]
            _mutation_versions[server_id] = _mutation_versions.get(server_id, 0) + 1
            _inflight.pop(key, None)
            _cache[key] = (fetched_curr_time, remaining)
            pruned += removed
    return pruned


async def preload_server_timeouts_cache(*, server_ids: Sequence[int], curr_time: datetime) -> int:
    """Batch-loads active timeouts for `server_ids` into the cache in a single DB query."""
    target_ids = list(
        dict.fromkeys(sid for sid in server_ids if isinstance(sid, int) and not isinstance(sid, bool) and sid > 0)
    )[:TIMEOUT_CACHE_MAXSIZE]
    if not target_ids:
        return 0

    resolved_curr_time = ensure_utc_datetime(curr_time)
    scope, cache_gen = get_timeout_cache_token()
    versions_before = {sid: _mutation_versions.get(sid, 0) for sid in target_ids}

    async def _read(session: AsyncSession) -> list[UserTimeout]:
        return await executors.select_servers_timeouts(
            session=session,
            server_ids=target_ids,
            curr_time=resolved_curr_time,
            include_expired=False,
        )

    rows = await run_read(_read)
    if client.get_client_cache_scope() != scope or _cache_generation != cache_gen:
        return 0

    grouped: dict[int, dict[int, UserTimeout]] = {}
    for row in rows:
        if row.expires_at > resolved_curr_time:
            grouped.setdefault(row.server_id, {})[row.user_id] = row

    populated = 0
    for sid in target_ids:
        if _mutation_versions.get(sid, 0) != versions_before[sid]:
            continue
        key = _make_cache_key(server_id=sid, scope=scope)
        _inflight.pop(key, None)
        _cache[key] = (resolved_curr_time, grouped.get(sid, {}))
        populated += 1
    return populated


def invalidate_server_timeouts_cache(
    *,
    server_id: int,
    scope: ClientCacheScope | None = None,
    cache_generation: int | None = None,
) -> bool:
    """Invalidates the cached timeout map for `server_id` in the active client scope."""
    if not _matches_cache_token(scope=scope, cache_generation=cache_generation):
        return False
    _mutation_versions[server_id] = _mutation_versions.get(server_id, 0) + 1
    key = _make_cache_key(server_id=server_id, scope=scope)
    removed_cache = _cache.pop(key, None) is not None
    removed_inflight = _inflight.pop(key, None) is not None
    return removed_cache or removed_inflight


def clear_timeouts_cache(
    *,
    scope: ClientCacheScope | None = None,
    cache_generation: int | None = None,
) -> None:
    """Clears cached server timeout entries when the optional scope and generation token still match."""
    if not _matches_cache_token(scope=scope, cache_generation=cache_generation):
        return
    global _cache_generation
    _cache_generation += 1
    _mutation_versions.clear()
    _cache.clear()
    _inflight.clear()
