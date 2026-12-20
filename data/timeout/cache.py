from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType
from typing import Final

from sqlalchemy.ext.asyncio import AsyncSession

from data.client import ClientCacheScope
from data.common.cache import AuthoritativeCache
from data.common.retry import run_read
from data.common.validators import ensure_utc_datetime
from data.metrics.constants import MetricName, MetricUserType
from data.timeout import executors
from data.timeout.models import UserTimeout
from utils.metrics import increment_metric

_EMPTY_TIMEOUTS: Final[Mapping[int, UserTimeout]] = MappingProxyType({})


@dataclass(frozen=True, slots=True)
class _ServerTimeoutsEntry:
    loaded_at: datetime
    timeouts: Mapping[int, UserTimeout]


_loaded_at: datetime | None = None


def clone_user_timeout(*, timeout: UserTimeout) -> UserTimeout:
    """Returns a detached copy of `UserTimeout` so callers cannot mutate cached ORM instances."""
    return UserTimeout(
        server_id=timeout.server_id,
        user_id=timeout.user_id,
        moderator_id=timeout.moderator_id,
        created_at=timeout.created_at,
        expires_at=timeout.expires_at,
    )


def _default_timeouts_entry(server_id: int) -> _ServerTimeoutsEntry:
    del server_id
    if _loaded_at is None:
        raise RuntimeError("Authoritative timeout cache is not loaded")
    return _ServerTimeoutsEntry(loaded_at=_loaded_at, timeouts=_EMPTY_TIMEOUTS)


def _is_default_timeouts_entry(entry: _ServerTimeoutsEntry) -> bool:
    return not entry.timeouts and _loaded_at is not None and entry.loaded_at <= _loaded_at


_user_timeout_cache: AuthoritativeCache[int, _ServerTimeoutsEntry] = AuthoritativeCache(
    default_factory=_default_timeouts_entry,
    is_default=_is_default_timeouts_entry,
)


def is_user_timeout_cache_loaded() -> bool:
    """Returns True when the authoritative startup timeout cache is populated for the active client scope."""
    return _user_timeout_cache.is_loaded()


async def load_user_timeout_cache(*, curr_time: datetime) -> int:
    """Loads all active `UserTimeout` rows across all servers into the authoritative in-memory cache."""
    global _loaded_at
    resolved_curr_time = ensure_utc_datetime(curr_time)
    total = 0

    async def _load() -> dict[int, _ServerTimeoutsEntry]:
        nonlocal total

        async def _read(session: AsyncSession) -> list[UserTimeout]:
            return await executors.select_all_active_user_timeouts(
                session=session,
                curr_time=resolved_curr_time,
            )

        rows = await run_read(_read)
        grouped: dict[int, dict[int, UserTimeout]] = {}
        total = 0
        for row in rows:
            if row.expires_at > resolved_curr_time:
                grouped.setdefault(row.server_id, {})[row.user_id] = clone_user_timeout(timeout=row)
                total += 1
        return {
            server_id: _ServerTimeoutsEntry(loaded_at=resolved_curr_time, timeouts=user_map)
            for server_id, user_map in grouped.items()
        }

    committed = await _user_timeout_cache.load_all(loader=_load)
    if not committed:
        return 0
    _loaded_at = resolved_curr_time
    return total


async def _get_server_timeouts_entry(*, server_id: int, resolved_curr_time: datetime) -> _ServerTimeoutsEntry:
    async def _load() -> _ServerTimeoutsEntry:
        async def _read(session: AsyncSession) -> list[UserTimeout]:
            return await executors.select_server_timeouts(
                session=session,
                server_id=server_id,
                curr_time=resolved_curr_time,
                include_expired=False,
            )

        active = await run_read(_read)
        active_map = {item.user_id: item for item in active if item.expires_at > resolved_curr_time}
        return _ServerTimeoutsEntry(
            loaded_at=resolved_curr_time,
            timeouts=active_map or _EMPTY_TIMEOUTS,
        )

    return await _user_timeout_cache.get_or_load(
        server_id,
        loader=_load,
        is_valid=lambda entry: resolved_curr_time >= entry.loaded_at,
        on_hit=lambda: increment_metric(
            server_id=server_id,
            metric_key=MetricName.CACHE_USER_TIMEOUT_HIT,
            user_type=MetricUserType.SYSTEM,
        ),
        on_miss=lambda: increment_metric(
            server_id=server_id,
            metric_key=MetricName.CACHE_USER_TIMEOUT_MISS,
            user_type=MetricUserType.SYSTEM,
        ),
    )


async def get_cached_user_timeout(*, server_id: int, user_id: int, curr_time: datetime) -> UserTimeout | None:
    """Returns a cloned cached active `UserTimeout` for `(server_id, user_id)`, or `None`."""
    resolved_curr_time = ensure_utc_datetime(curr_time)
    entry = await _get_server_timeouts_entry(server_id=server_id, resolved_curr_time=resolved_curr_time)
    item = entry.timeouts.get(user_id)
    if item is None or item.expires_at <= resolved_curr_time:
        return None
    return clone_user_timeout(timeout=item)


async def get_cached_server_timeouts(*, server_id: int, curr_time: datetime) -> dict[int, UserTimeout]:
    """Returns a cloned cached `{user_id: UserTimeout}` map of active timeouts for `server_id`."""
    resolved_curr_time = ensure_utc_datetime(curr_time)
    entry = await _get_server_timeouts_entry(server_id=server_id, resolved_curr_time=resolved_curr_time)
    return {
        uid: clone_user_timeout(timeout=item)
        for uid, item in entry.timeouts.items()
        if item.expires_at > resolved_curr_time
    }


def put_cached_user_timeout(
    *,
    timeout: UserTimeout,
    scope: ClientCacheScope | None = None,
) -> bool:
    """Updates an authoritative or already-cached fallback server timeout map with `timeout`."""

    def _apply(current: _ServerTimeoutsEntry) -> _ServerTimeoutsEntry:
        updated = dict(current.timeouts)
        updated[timeout.user_id] = clone_user_timeout(timeout=timeout)
        return _ServerTimeoutsEntry(loaded_at=current.loaded_at, timeouts=updated)

    return _user_timeout_cache.update_if_cached(timeout.server_id, updater=_apply, scope=scope)


def delete_cached_user_timeout(
    *,
    server_id: int,
    user_id: int,
    scope: ClientCacheScope | None = None,
) -> bool:
    """Removes `user_id` from an authoritative or already-cached fallback server timeout map."""

    def _apply(current: _ServerTimeoutsEntry) -> _ServerTimeoutsEntry | None:
        if user_id not in current.timeouts:
            return None
        remaining = {uid: item for uid, item in current.timeouts.items() if uid != user_id}
        return _ServerTimeoutsEntry(
            loaded_at=current.loaded_at,
            timeouts=remaining or _EMPTY_TIMEOUTS,
        )

    return _user_timeout_cache.update_if_cached(server_id, updater=_apply, scope=scope)


def peek_cached_expired_user_timeouts(
    *,
    curr_time: datetime,
    scope: ClientCacheScope | None = None,
) -> list[tuple[int, int]]:
    """Returns sorted `(server_id, user_id)` pairs for cached timeouts expired at or before `curr_time`."""
    resolved_curr_time = ensure_utc_datetime(curr_time)
    expired: list[tuple[int, int]] = []
    # Read active-scope entries without mutating cache state or clearing inflight markers.
    for server_id, entry in _user_timeout_cache.peek_active_entries(scope=scope):
        for user_id, item in entry.timeouts.items():
            if item.expires_at <= resolved_curr_time:
                expired.append((server_id, user_id))
    expired.sort()
    return expired


def prune_cached_expired_user_timeouts(
    *,
    curr_time: datetime,
    scope: ClientCacheScope | None = None,
) -> int:
    """Removes expired timeout entries across active-scope cached server maps."""
    resolved_curr_time = ensure_utc_datetime(curr_time)
    pruned = 0

    def _prune_entry(entry: _ServerTimeoutsEntry) -> _ServerTimeoutsEntry | None:
        nonlocal pruned
        remaining = {uid: item for uid, item in entry.timeouts.items() if item.expires_at > resolved_curr_time}
        removed = len(entry.timeouts) - len(remaining)
        if removed == 0:
            return None
        pruned += removed
        return _ServerTimeoutsEntry(
            loaded_at=max(entry.loaded_at, resolved_curr_time),
            timeouts=remaining or _EMPTY_TIMEOUTS,
        )

    _user_timeout_cache.transform_active_entries(updater=_prune_entry, scope=scope)
    return pruned


def invalidate_user_timeout_cache(
    *,
    server_id: int,
    scope: ClientCacheScope | None = None,
) -> bool:
    """Marks `server_id` dirty (or drops fallback entry) so the next read refreshes from Postgres."""
    return _user_timeout_cache.invalidate(server_id, scope=scope)


def clear_user_timeout_cache(*, scope: ClientCacheScope | None = None) -> None:
    """Clears all authoritative and fallback server timeout cache entries."""
    global _loaded_at
    if _user_timeout_cache.clear(scope=scope):
        _loaded_at = None


async def run_user_timeout_mutation[R](
    *,
    server_id: int,
    operation: Callable[[AsyncSession], Awaitable[R]],
    on_commit: Callable[[R, ClientCacheScope], object],
    idempotent: bool = False,
) -> R:
    """Serializes a `server_id` timeout transaction and writes through or invalidates on commit ambiguity."""
    return await _user_timeout_cache.run_mutation(
        server_id,
        operation=operation,
        on_commit=on_commit,
        idempotent=idempotent,
    )


async def run_user_timeout_global_mutation[R](
    *,
    operation: Callable[[AsyncSession], Awaitable[R]],
    on_commit: Callable[[R, ClientCacheScope], bool],
    idempotent: bool = False,
) -> R:
    """Runs a cross-server timeout transaction, invalidating servers touched by concurrent mutations on prune."""
    return await _user_timeout_cache.run_global_mutation(
        operation=operation,
        on_commit=on_commit,
        on_ambiguous_error=lambda scope: clear_user_timeout_cache(scope=scope),
        idempotent=idempotent,
    )
