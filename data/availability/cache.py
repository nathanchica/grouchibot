from collections.abc import Iterable
from typing import Final

from sqlalchemy.ext.asyncio import AsyncSession

from data import client
from data.availability import executors
from data.availability.types import UserAvailabilitySnapshot
from data.common.retry import run_read
from data.metrics.constants import GLOBAL_METRIC_SERVER_ID, MetricName, MetricUserType
from utils.cache import AsyncTTLCache
from utils.metrics import increment_metric

USER_AVAILABILITY_CACHE_MAXSIZE: Final[int] = 4096
# Write-through invalidation on mutations, expired-override sweeps, and timezone clears, plus read-time filtering.
USER_AVAILABILITY_CACHE_TTL_SECONDS: Final[int] = 21_600

_CacheKey = tuple[bool, int, int]
_user_availability_cache: AsyncTTLCache[_CacheKey, UserAvailabilitySnapshot] = AsyncTTLCache(
    maxsize=USER_AVAILABILITY_CACHE_MAXSIZE,
    ttl=USER_AVAILABILITY_CACHE_TTL_SECONDS,
)


def _make_cache_key(*, user_id: int) -> _CacheKey:
    initialized, generation = client.get_client_cache_scope()
    return (initialized, generation, user_id)


async def get_cached_user_availability(*, user_id: int) -> UserAvailabilitySnapshot:
    """Returns a TTL-cached `UserAvailabilitySnapshot` for `user_id`, loading from DB on cache miss."""

    async def _load() -> UserAvailabilitySnapshot:
        async def _read(session: AsyncSession) -> UserAvailabilitySnapshot:
            profile = await executors.select_user_availability_profile(session=session, user_id=user_id)
            return profile.to_snapshot() if profile is not None else UserAvailabilitySnapshot(user_id=user_id)

        return await run_read(_read)

    return await _user_availability_cache.get_or_load(
        _make_cache_key(user_id=user_id),
        loader=_load,
        on_hit=lambda: increment_metric(
            server_id=GLOBAL_METRIC_SERVER_ID,
            metric_key=MetricName.CACHE_USER_AVAILABILITY_HIT,
            user_type=MetricUserType.SYSTEM,
        ),
        on_miss=lambda: increment_metric(
            server_id=GLOBAL_METRIC_SERVER_ID,
            metric_key=MetricName.CACHE_USER_AVAILABILITY_MISS,
            user_type=MetricUserType.SYSTEM,
        ),
    )


def peek_cached_user_availability(*, user_id: int) -> UserAvailabilitySnapshot | None:
    """Synchronously returns a cached `UserAvailabilitySnapshot` if present and unexpired."""
    found, cached = _user_availability_cache.peek(_make_cache_key(user_id=user_id))
    if not found or cached is None:
        return None
    return cached


def invalidate_user_availability_cache(*, user_id: int) -> bool:
    """Invalidates the cached `UserAvailabilitySnapshot` entry for `user_id` in the active client scope."""
    return _user_availability_cache.invalidate(_make_cache_key(user_id=user_id))


def invalidate_users_availability_cache(*, user_ids: Iterable[int]) -> int:
    """Invalidates cached `UserAvailabilitySnapshot` entries for all unique `user_ids`."""
    initialized, generation = client.get_client_cache_scope()
    invalidated = 0
    for user_id in dict.fromkeys(user_ids):
        if _user_availability_cache.invalidate((initialized, generation, user_id)):
            invalidated += 1
    return invalidated


def clear_user_availability_cache() -> None:
    """Clears all cached user availability entries across all scopes."""
    _user_availability_cache.clear()
