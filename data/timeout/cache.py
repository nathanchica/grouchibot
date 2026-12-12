from contextlib import AbstractAsyncContextManager
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from data import client
from data.client import ClientCacheScope
from data.common.retry import run_read
from data.common.validators import ensure_utc_datetime
from data.metrics.constants import MetricName, MetricUserType
from data.timeout import executors
from data.timeout.models import UserTimeout
from utils.lock import KeyedAsyncLock
from utils.metrics import increment_metric

# Authoritative once `load_user_timeouts_cache()` runs at startup: reads evaluate `expires_at > curr_time`
# in memory, mutations serialize per `server_id` via `_server_locks` and write through on commit,
# and ambiguous commits/cancellations mark that single `server_id` dirty for next-read reload.
# `_fallback_cache` serves unpreloaded calls (e.g., isolated unit tests).
_server_locks: KeyedAsyncLock[int] = KeyedAsyncLock()
_loaded_scope: ClientCacheScope | None = None
_loaded_at: datetime | None = None
_authoritative_timeouts: dict[int, dict[int, UserTimeout]] = {}
_server_loaded_at: dict[int, datetime] = {}
_dirty_servers: set[int] = set()
_fallback_cache: dict[tuple[ClientCacheScope, int], tuple[datetime, dict[int, UserTimeout]]] = {}
_fallback_generation: int = 0


def clone_user_timeout(*, timeout: UserTimeout) -> UserTimeout:
    """Returns a detached copy of `UserTimeout` so callers cannot mutate cached ORM instances."""
    return UserTimeout(
        server_id=timeout.server_id,
        user_id=timeout.user_id,
        moderator_id=timeout.moderator_id,
        created_at=timeout.created_at,
        expires_at=timeout.expires_at,
    )


def user_timeout_lock(*, server_id: int) -> AbstractAsyncContextManager[None]:
    """Returns the per-server async lock serializing `server_id` timeout mutations and dirty reloads."""
    return _server_locks.acquire(server_id)


def is_user_timeout_cache_loaded() -> bool:
    """Returns True when the authoritative startup timeout cache is populated for the active client scope."""
    return _loaded_scope == client.get_client_cache_scope()


async def load_user_timeouts_cache(*, curr_time: datetime) -> int:
    """Loads all active `UserTimeout` rows across all servers into the authoritative in-memory cache."""
    global _loaded_scope, _loaded_at, _authoritative_timeouts
    resolved_curr_time = ensure_utc_datetime(curr_time)
    scope = client.get_client_cache_scope()

    async def _read(session: AsyncSession) -> list[UserTimeout]:
        return await executors.select_all_active_user_timeouts(
            session=session,
            curr_time=resolved_curr_time,
        )

    rows = await run_read(_read)
    if client.get_client_cache_scope() != scope:
        return 0

    grouped: dict[int, dict[int, UserTimeout]] = {}
    total = 0
    for row in rows:
        if row.expires_at > resolved_curr_time:
            grouped.setdefault(row.server_id, {})[row.user_id] = clone_user_timeout(timeout=row)
            total += 1

    _authoritative_timeouts = grouped
    _loaded_scope = scope
    _loaded_at = resolved_curr_time
    _server_loaded_at.clear()
    _dirty_servers.clear()
    _fallback_cache.clear()
    return total


async def _get_cached_server_timeouts(*, server_id: int, curr_time: datetime) -> dict[int, UserTimeout]:
    resolved_curr_time = ensure_utc_datetime(curr_time)
    scope = client.get_client_cache_scope()
    if _loaded_scope == scope and _loaded_at is not None and server_id not in _dirty_servers:
        floor = _server_loaded_at.get(server_id, _loaded_at)
        if resolved_curr_time >= floor:
            increment_metric(
                server_id=server_id,
                metric_key=MetricName.CACHE_USER_TIMEOUT_HIT,
                user_type=MetricUserType.SYSTEM,
            )
            return _authoritative_timeouts.get(server_id, {})

        increment_metric(
            server_id=server_id,
            metric_key=MetricName.CACHE_USER_TIMEOUT_MISS,
            user_type=MetricUserType.SYSTEM,
        )

        async def _historical_read(session: AsyncSession) -> list[UserTimeout]:
            return await executors.select_server_timeouts(
                session=session,
                server_id=server_id,
                curr_time=resolved_curr_time,
                include_expired=False,
            )

        historical_rows = await run_read(_historical_read)
        return {item.user_id: item for item in historical_rows if item.expires_at > resolved_curr_time}

    if _loaded_scope != scope:
        fallback_entry = _fallback_cache.get((scope, server_id))
        if fallback_entry is not None and resolved_curr_time >= fallback_entry[0]:
            increment_metric(
                server_id=server_id,
                metric_key=MetricName.CACHE_USER_TIMEOUT_HIT,
                user_type=MetricUserType.SYSTEM,
            )
            return fallback_entry[1]

    async with _server_locks.acquire(server_id):
        if _loaded_scope == scope and _loaded_at is not None and server_id not in _dirty_servers:
            floor = _server_loaded_at.get(server_id, _loaded_at)
            if resolved_curr_time >= floor:
                increment_metric(
                    server_id=server_id,
                    metric_key=MetricName.CACHE_USER_TIMEOUT_HIT,
                    user_type=MetricUserType.SYSTEM,
                )
                return _authoritative_timeouts.get(server_id, {})

        if _loaded_scope != scope:
            fallback_entry = _fallback_cache.get((scope, server_id))
            if fallback_entry is not None and resolved_curr_time >= fallback_entry[0]:
                increment_metric(
                    server_id=server_id,
                    metric_key=MetricName.CACHE_USER_TIMEOUT_HIT,
                    user_type=MetricUserType.SYSTEM,
                )
                return fallback_entry[1]

        increment_metric(
            server_id=server_id,
            metric_key=MetricName.CACHE_USER_TIMEOUT_MISS,
            user_type=MetricUserType.SYSTEM,
        )
        gen_before = _fallback_generation

        async def _read(session: AsyncSession) -> list[UserTimeout]:
            return await executors.select_server_timeouts(
                session=session,
                server_id=server_id,
                curr_time=resolved_curr_time,
                include_expired=False,
            )

        active = await run_read(_read)
        active_map = {item.user_id: item for item in active if item.expires_at > resolved_curr_time}
        if client.get_client_cache_scope() == scope:
            if _loaded_scope == scope:
                if active_map:
                    _authoritative_timeouts[server_id] = active_map
                else:
                    _authoritative_timeouts.pop(server_id, None)
                _server_loaded_at[server_id] = resolved_curr_time
                _dirty_servers.discard(server_id)
            elif _fallback_generation == gen_before:
                _fallback_cache[(scope, server_id)] = (resolved_curr_time, active_map)
        return active_map


async def get_cached_user_timeout(*, server_id: int, user_id: int, curr_time: datetime) -> UserTimeout | None:
    """Returns a cloned cached active `UserTimeout` for `(server_id, user_id)`, or `None`."""
    resolved_curr_time = ensure_utc_datetime(curr_time)
    cached = await _get_cached_server_timeouts(server_id=server_id, curr_time=resolved_curr_time)
    item = cached.get(user_id)
    if item is None or item.expires_at <= resolved_curr_time:
        return None
    return clone_user_timeout(timeout=item)


async def get_cached_server_timeouts(*, server_id: int, curr_time: datetime) -> dict[int, UserTimeout]:
    """Returns a cloned cached `{user_id: UserTimeout}` map of active timeouts for `server_id`."""
    resolved_curr_time = ensure_utc_datetime(curr_time)
    cached = await _get_cached_server_timeouts(server_id=server_id, curr_time=resolved_curr_time)
    return {
        uid: clone_user_timeout(timeout=item) for uid, item in cached.items() if item.expires_at > resolved_curr_time
    }


def apply_cached_user_timeout_upsert(
    *,
    timeout: UserTimeout,
    scope: ClientCacheScope | None = None,
) -> bool:
    """Updates an authoritative or already-cached fallback server timeout map with `timeout`."""
    active_scope = client.get_client_cache_scope()
    if scope is not None and active_scope != scope:
        return False

    if _loaded_scope == active_scope:
        if timeout.server_id in _dirty_servers:
            return False
        _authoritative_timeouts.setdefault(timeout.server_id, {})[timeout.user_id] = clone_user_timeout(timeout=timeout)
        return True

    fallback_entry = _fallback_cache.get((active_scope, timeout.server_id))
    if fallback_entry is None:
        return False
    fetched_curr_time, cached_map = fallback_entry
    updated = dict(cached_map)
    updated[timeout.user_id] = clone_user_timeout(timeout=timeout)
    _fallback_cache[(active_scope, timeout.server_id)] = (fetched_curr_time, updated)
    return True


def apply_cached_user_timeout_delete(
    *,
    server_id: int,
    user_id: int,
    scope: ClientCacheScope | None = None,
) -> bool:
    """Removes `user_id` from an authoritative or already-cached fallback server timeout map."""
    active_scope = client.get_client_cache_scope()
    if scope is not None and active_scope != scope:
        return False

    if _loaded_scope == active_scope:
        if server_id in _dirty_servers:
            return False
        server_map = _authoritative_timeouts.get(server_id)
        if server_map is None or user_id not in server_map:
            return False
        del server_map[user_id]
        if not server_map:
            _authoritative_timeouts.pop(server_id, None)
        return True

    fallback_entry = _fallback_cache.get((active_scope, server_id))
    if fallback_entry is None:
        return False
    fetched_curr_time, cached_map = fallback_entry
    updated = {uid: item for uid, item in cached_map.items() if uid != user_id}
    _fallback_cache[(active_scope, server_id)] = (fetched_curr_time, updated)
    return True


def prune_cached_expired_user_timeouts(
    *,
    curr_time: datetime,
    scope: ClientCacheScope | None = None,
) -> int:
    """Removes expired timeout entries across active-scope cached server maps."""
    global _fallback_generation
    active_scope = client.get_client_cache_scope()
    if scope is not None and active_scope != scope:
        return 0

    resolved_curr_time = ensure_utc_datetime(curr_time)
    pruned = 0
    if _loaded_scope == active_scope:
        for server_id, server_map in list(_authoritative_timeouts.items()):
            remaining = {uid: item for uid, item in server_map.items() if item.expires_at > resolved_curr_time}
            removed = len(server_map) - len(remaining)
            if removed > 0:
                if remaining:
                    _authoritative_timeouts[server_id] = remaining
                else:
                    _authoritative_timeouts.pop(server_id, None)
                pruned += removed
        return pruned

    _fallback_generation += 1
    for key, entry in list(_fallback_cache.items()):
        if key[0] != active_scope:
            continue
        fetched_curr_time, cached_map = entry
        remaining = {uid: item for uid, item in cached_map.items() if item.expires_at > resolved_curr_time}
        removed = len(cached_map) - len(remaining)
        if removed > 0:
            _fallback_cache[key] = (fetched_curr_time, remaining)
            pruned += removed
    return pruned


def invalidate_server_timeouts_cache(
    *,
    server_id: int,
    scope: ClientCacheScope | None = None,
) -> bool:
    """Marks `server_id` dirty (or drops fallback entry) so the next read refreshes from Postgres."""
    global _fallback_generation
    active_scope = client.get_client_cache_scope()
    if scope is not None and active_scope != scope:
        return False

    _fallback_generation += 1
    if _loaded_scope == active_scope:
        had_entry = _authoritative_timeouts.pop(server_id, None) is not None
        _server_loaded_at.pop(server_id, None)
        was_clean = server_id not in _dirty_servers
        _dirty_servers.add(server_id)
        return had_entry or was_clean
    return _fallback_cache.pop((active_scope, server_id), None) is not None


def clear_timeouts_cache(*, scope: ClientCacheScope | None = None) -> None:
    """Clears all authoritative and fallback server timeout cache entries."""
    global _fallback_generation, _loaded_scope, _loaded_at
    if scope is not None and client.get_client_cache_scope() != scope:
        return
    _fallback_generation += 1
    _loaded_scope = None
    _loaded_at = None
    _authoritative_timeouts.clear()
    _server_loaded_at.clear()
    _dirty_servers.clear()
    _fallback_cache.clear()
