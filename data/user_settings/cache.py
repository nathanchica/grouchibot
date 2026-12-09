from typing import Final

from sqlalchemy.ext.asyncio import AsyncSession

from data import client
from data.common.retry import run_read
from data.metrics.constants import GLOBAL_METRIC_SERVER_ID, MetricName, MetricUserType
from data.user_settings import executors
from data.user_settings.models import UserSettings
from utils.cache import AsyncTTLCache
from utils.metrics import increment_metric

USER_SETTINGS_CACHE_MAXSIZE: Final[int] = 4096
USER_SETTINGS_CACHE_TTL_SECONDS: Final[int] = 60

_CacheKey = tuple[bool, int, int]
_user_settings_cache: AsyncTTLCache[_CacheKey, UserSettings] = AsyncTTLCache(
    maxsize=USER_SETTINGS_CACHE_MAXSIZE,
    ttl=USER_SETTINGS_CACHE_TTL_SECONDS,
)


def _get_cache_scope() -> tuple[bool, int]:
    return (client.is_client_initialized(), client.get_client_generation())


def _make_cache_key(*, user_id: int) -> _CacheKey:
    initialized, generation = _get_cache_scope()
    return (initialized, generation, user_id)


def clone_user_settings(*, settings: UserSettings) -> UserSettings:
    """Returns a detached copy of `UserSettings` so callers cannot mutate cached objects."""
    return UserSettings(
        user_id=settings.user_id,
        timezone=settings.timezone,
        created_at=settings.created_at,
        updated_at=settings.updated_at,
    )


async def get_cached_user_settings(*, user_id: int) -> UserSettings:
    """Returns a cloned TTL-cached `UserSettings` for `user_id`, loading from DB on cache miss."""

    async def _load() -> UserSettings:
        async def _read(session: AsyncSession) -> UserSettings | None:
            return await executors.select_user_settings(session=session, user_id=user_id)

        loaded = await run_read(_read)
        if loaded is None:
            return UserSettings(user_id=user_id, timezone=None)
        return loaded

    cached = await _user_settings_cache.get_or_load(
        _make_cache_key(user_id=user_id),
        loader=_load,
        on_hit=lambda: increment_metric(
            server_id=GLOBAL_METRIC_SERVER_ID,
            metric_key=MetricName.CACHE_USER_SETTINGS_HIT,
            user_type=MetricUserType.SYSTEM,
        ),
        on_miss=lambda: increment_metric(
            server_id=GLOBAL_METRIC_SERVER_ID,
            metric_key=MetricName.CACHE_USER_SETTINGS_MISS,
            user_type=MetricUserType.SYSTEM,
        ),
    )
    return clone_user_settings(settings=cached)


def peek_cached_user_settings(*, user_id: int) -> UserSettings | None:
    """Synchronously returns a cloned `UserSettings` from the cache if present and unexpired."""
    found, cached = _user_settings_cache.peek(_make_cache_key(user_id=user_id))
    if not found or cached is None:
        return None
    return clone_user_settings(settings=cached)


def invalidate_user_settings_cache(*, user_id: int) -> bool:
    """Invalidates the cached `UserSettings` entry for `user_id` in the active client scope."""
    return _user_settings_cache.invalidate(_make_cache_key(user_id=user_id))


def clear_user_settings_cache() -> None:
    """Clears all cached user settings entries across all scopes."""
    _user_settings_cache.clear()
