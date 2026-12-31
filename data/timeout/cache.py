from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType
from typing import Final

from sqlalchemy.ext.asyncio import AsyncSession

from data.client import DbLifecycleState
from data.common.cache import AuthoritativeCache, ScopedGlobalMutation
from data.common.cache_mutations import run_cached_global_transaction, update_through_cache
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


def _with_user_timeout(current: _ServerTimeoutsEntry, *, timeout: UserTimeout) -> _ServerTimeoutsEntry:
    updated = dict(current.timeouts)
    updated[timeout.user_id] = clone_user_timeout(timeout=timeout)
    return _ServerTimeoutsEntry(loaded_at=current.loaded_at, timeouts=updated)


def _without_user_timeout(current: _ServerTimeoutsEntry, *, user_id: int) -> _ServerTimeoutsEntry | None:
    if user_id not in current.timeouts:
        return None
    remaining = {uid: item for uid, item in current.timeouts.items() if uid != user_id}
    return _ServerTimeoutsEntry(
        loaded_at=current.loaded_at,
        timeouts=remaining or _EMPTY_TIMEOUTS,
    )


def _prune_expired_timeouts_entry(
    entry: _ServerTimeoutsEntry,
    *,
    resolved_curr_time: datetime,
) -> tuple[_ServerTimeoutsEntry | None, int]:
    remaining = {uid: item for uid, item in entry.timeouts.items() if item.expires_at > resolved_curr_time}
    removed = len(entry.timeouts) - len(remaining)
    if removed == 0:
        return None, 0
    return (
        _ServerTimeoutsEntry(
            loaded_at=max(entry.loaded_at, resolved_curr_time),
            timeouts=remaining or _EMPTY_TIMEOUTS,
        ),
        removed,
    )


_user_timeout_cache: AuthoritativeCache[int, _ServerTimeoutsEntry] = AuthoritativeCache(
    default_factory=_default_timeouts_entry,
    is_default=_is_default_timeouts_entry,
)


def is_user_timeout_cache_loaded() -> bool:
    """Returns True when the authoritative startup timeout cache is populated for the active DB lifecycle state."""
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
    lifecycle_state: DbLifecycleState | None = None,
) -> bool:
    """Updates an authoritative or already-cached fallback server timeout map with `timeout`."""
    return _user_timeout_cache.update_if_cached(
        timeout.server_id,
        updater=lambda current: _with_user_timeout(current, timeout=timeout),
        lifecycle_state=lifecycle_state,
    )


def delete_cached_user_timeout(
    *,
    server_id: int,
    user_id: int,
    lifecycle_state: DbLifecycleState | None = None,
) -> bool:
    """Removes `user_id` from an authoritative or already-cached fallback server timeout map."""
    return _user_timeout_cache.update_if_cached(
        server_id,
        updater=lambda current: _without_user_timeout(current, user_id=user_id),
        lifecycle_state=lifecycle_state,
    )


def peek_cached_expired_user_timeouts(
    *,
    curr_time: datetime,
    lifecycle_state: DbLifecycleState | None = None,
) -> list[tuple[int, int]]:
    """Returns sorted `(server_id, user_id)` pairs for cached timeouts expired at or before `curr_time`."""
    resolved_curr_time = ensure_utc_datetime(curr_time)
    expired: list[tuple[int, int]] = []
    # Read active lifecycle state entries without mutating cache state or clearing inflight markers.
    for server_id, entry in _user_timeout_cache.peek_active_entries(lifecycle_state=lifecycle_state):
        for user_id, item in entry.timeouts.items():
            if item.expires_at <= resolved_curr_time:
                expired.append((server_id, user_id))
    expired.sort()
    return expired


def prune_cached_expired_user_timeouts(
    *,
    curr_time: datetime,
    lifecycle_state: DbLifecycleState | None = None,
) -> int:
    """Removes expired timeout entries across active lifecycle state cached server maps."""
    resolved_curr_time = ensure_utc_datetime(curr_time)
    pruned = 0

    def _prune_entry(entry: _ServerTimeoutsEntry) -> _ServerTimeoutsEntry | None:
        nonlocal pruned
        updated, removed = _prune_expired_timeouts_entry(entry, resolved_curr_time=resolved_curr_time)
        pruned += removed
        return updated

    _user_timeout_cache.transform_active_entries(updater=_prune_entry, lifecycle_state=lifecycle_state)
    return pruned


def invalidate_user_timeout_cache(
    *,
    server_id: int,
    lifecycle_state: DbLifecycleState | None = None,
) -> bool:
    """Marks `server_id` dirty (or drops fallback entry) so the next read refreshes from Postgres."""
    return _user_timeout_cache.invalidate(server_id, lifecycle_state=lifecycle_state)


def clear_user_timeout_cache(*, lifecycle_state: DbLifecycleState | None = None) -> None:
    """Clears all authoritative and fallback server timeout cache entries."""
    global _loaded_at
    if _user_timeout_cache.clear(lifecycle_state=lifecycle_state):
        _loaded_at = None


async def save_user_timeout_through_cache(
    *,
    server_id: int,
    operation: Callable[[AsyncSession], Awaitable[UserTimeout]],
    idempotent: bool = False,
) -> UserTimeout:
    """Serializes a `server_id` timeout upsert and updates the cached server timeout map on commit."""
    return await update_through_cache(
        _user_timeout_cache,
        server_id,
        operation=operation,
        updater=lambda current, saved: _with_user_timeout(current, timeout=saved),
        idempotent=idempotent,
    )


async def delete_user_timeout_through_cache[R](
    *,
    server_id: int,
    user_id: int,
    operation: Callable[[AsyncSession], Awaitable[R]],
    idempotent: bool = False,
) -> R:
    """Serializes a `server_id` timeout deletion and removes `user_id` from cache on commit."""
    return await update_through_cache(
        _user_timeout_cache,
        server_id,
        operation=operation,
        updater=lambda current, _deleted: _without_user_timeout(current, user_id=user_id),
        idempotent=idempotent,
    )


async def prune_expired_user_timeouts_through_cache(
    *,
    curr_time: datetime,
    operation: Callable[[AsyncSession], Awaitable[int]],
    idempotent: bool = False,
) -> int:
    """Runs a cross-server prune transaction and removes expired cached entries when rows are deleted."""
    resolved_curr_time = ensure_utc_datetime(curr_time)

    def _on_commit(deleted_count: int, tx: ScopedGlobalMutation[int, _ServerTimeoutsEntry]) -> bool:
        if deleted_count <= 0:
            return False
        tx.transform_active_entries(
            updater=lambda entry: _prune_expired_timeouts_entry(
                entry,
                resolved_curr_time=resolved_curr_time,
            )[0]
        )
        return True

    return await run_cached_global_transaction(
        _user_timeout_cache,
        operation=operation,
        on_commit=_on_commit,
        on_ambiguous_error=lambda lifecycle_state: clear_user_timeout_cache(lifecycle_state=lifecycle_state),
        idempotent=idempotent,
    )
