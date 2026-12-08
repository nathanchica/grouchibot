import asyncio
import time
from collections import OrderedDict
from datetime import datetime
from typing import Final

from sqlalchemy.ext.asyncio import AsyncSession

from data import client
from data.common.retry import run_read
from data.common.validators import ensure_utc_datetime
from data.timeout import executors
from data.timeout.models import UserTimeout

TIMEOUT_CACHE_MAXSIZE: Final[int] = 1024
TIMEOUT_CACHE_TTL_SECONDS: Final[int] = 60

_CacheKey = tuple[bool, int, int]
_CacheEntry = tuple[float, datetime, dict[int, UserTimeout]]
_InflightEntry = tuple[datetime, asyncio.Task[dict[int, UserTimeout]]]
_cache: OrderedDict[_CacheKey, _CacheEntry] = OrderedDict()
_inflight: dict[_CacheKey, _InflightEntry] = {}


def _get_cache_scope() -> tuple[bool, int]:
    return (client.is_client_initialized(), client.get_client_generation())


def _make_cache_key(*, server_id: int) -> _CacheKey:
    initialized, generation = _get_cache_scope()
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
    now_monotonic = time.monotonic()
    entry = _cache.get(key)
    if entry is not None:
        expires_monotonic, fetched_curr_time, cached_map = entry
        if now_monotonic < expires_monotonic and resolved_curr_time >= fetched_curr_time:
            _cache.move_to_end(key)
            return cached_map
        if now_monotonic >= expires_monotonic:
            _cache.pop(key, None)

    loop = asyncio.get_running_loop()
    existing = _inflight.get(key)
    if existing is not None:
        inflight_curr_time, existing_task = existing
        if existing_task.get_loop() is loop:
            if resolved_curr_time >= inflight_curr_time:
                return await asyncio.shield(existing_task)
        else:
            _inflight.pop(key, None)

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
                _cache[key] = (
                    time.monotonic() + TIMEOUT_CACHE_TTL_SECONDS,
                    resolved_curr_time,
                    done_task.result(),
                )
                _cache.move_to_end(key)
                while len(_cache) > TIMEOUT_CACHE_MAXSIZE:
                    _cache.popitem(last=False)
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
