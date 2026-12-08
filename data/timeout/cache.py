from typing import Final

from async_lru import alru_cache

from data import client
from data.common.clock import pin_clock
from data.timeout import executors
from data.timeout.models import UserTimeout

TIMEOUT_CACHE_MAXSIZE: Final[int] = 1024
TIMEOUT_CACHE_TTL_SECONDS: Final[int] = 60


def _get_cache_scope() -> tuple[bool, int]:
    return (client.is_client_initialized(), client.get_client_generation())


def clone_user_timeout(*, timeout: UserTimeout) -> UserTimeout:
    """Returns a detached copy of `UserTimeout` so callers cannot mutate cached ORM instances."""
    return UserTimeout(
        server_id=timeout.server_id,
        user_id=timeout.user_id,
        moderator_id=timeout.moderator_id,
        created_at=timeout.created_at,
        expires_at=timeout.expires_at,
    )


@alru_cache(maxsize=TIMEOUT_CACHE_MAXSIZE, ttl=TIMEOUT_CACHE_TTL_SECONDS)
async def _get_cached_server_timeouts(*, scope: object, server_id: int) -> dict[int, UserTimeout]:
    del scope
    with pin_clock() as now:
        async with client.get_session() as session:
            active = await executors.select_server_timeouts(
                session=session,
                server_id=server_id,
                include_expired=False,
            )
    return {item.user_id: item for item in active if item.expires_at > now}


async def get_cached_user_timeout(*, server_id: int, user_id: int) -> UserTimeout | None:
    """Returns a cloned TTL-cached `UserTimeout` for `(server_id, user_id)` if present."""
    cached = await _get_cached_server_timeouts(scope=_get_cache_scope(), server_id=server_id)
    item = cached.get(user_id)
    return clone_user_timeout(timeout=item) if item is not None else None


async def get_cached_server_timeouts(*, server_id: int) -> dict[int, UserTimeout]:
    """Returns a cloned TTL-cached `{user_id: UserTimeout}` map of active timeouts for `server_id`."""
    cached = await _get_cached_server_timeouts(scope=_get_cache_scope(), server_id=server_id)
    return {uid: clone_user_timeout(timeout=item) for uid, item in cached.items()}


def invalidate_server_timeouts_cache(*, server_id: int) -> bool:
    """Invalidates the cached timeout map for `server_id` in the active client scope."""
    return _get_cached_server_timeouts.cache_invalidate(scope=_get_cache_scope(), server_id=server_id)


def clear_timeouts_cache() -> None:
    """Clears all cached server timeout entries across all scopes."""
    _get_cached_server_timeouts.cache_clear()
