import asyncio
import time
from datetime import datetime
from typing import Final

from cachetools import TTLCache
from sqlalchemy.ext.asyncio import AsyncSession

from data import client
from data.common.retry import run_read
from data.common.validators import ensure_utc_datetime
from data.metrics.constants import MetricName, MetricUserType
from data.timeout import executors
from data.timeout.models import UserTimeout
from utils.metrics import increment_metric

TIMEOUT_CACHE_MAXSIZE: Final[int] = 1024
# Checked on every command/interaction (`check_user_restriction`); read accessors already filter `expires_at`
# dynamically against `curr_time` and every timeout mutation/sweep invalidates the server's cache entry.
TIMEOUT_CACHE_TTL_SECONDS: Final[int] = 86_400

_CacheKey = tuple[bool, int, int]
_CacheEntry = tuple[datetime, dict[int, UserTimeout]]
_InflightEntry = tuple[datetime, asyncio.Task[dict[int, UserTimeout]]]
_cache: TTLCache[_CacheKey, _CacheEntry] = TTLCache(
    maxsize=TIMEOUT_CACHE_MAXSIZE,
    ttl=TIMEOUT_CACHE_TTL_SECONDS,
    timer=time.monotonic,
)
_inflight: dict[_CacheKey, _InflightEntry] = {}


def _make_cache_key(*, server_id: int) -> _CacheKey:
    initialized, generation = client.get_client_cache_scope()
    return (initialized, generation, server_id)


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


def invalidate_server_timeouts_cache(*, server_id: int) -> bool:
    """Invalidates the cached timeout map for `server_id` in the active client scope."""
    key = _make_cache_key(server_id=server_id)
    removed_cache = _cache.pop(key, None) is not None
    removed_inflight = _inflight.pop(key, None) is not None
    return removed_cache or removed_inflight


def clear_timeouts_cache() -> None:
    """Clears all cached server timeout entries across all scopes."""
    _cache.clear()
    _inflight.clear()
