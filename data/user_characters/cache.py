from collections.abc import Sequence
from typing import Final

from sqlalchemy.ext.asyncio import AsyncSession

from data import client
from data.common.retry import run_read
from data.metrics.constants import GLOBAL_METRIC_SERVER_ID, MetricName, MetricUserType
from data.user_characters import executors
from data.user_characters.models import UserCharacter
from utils.cache import AsyncTTLCache
from utils.metrics import increment_metric

USER_CHARACTERS_CACHE_MAXSIZE: Final[int] = 4096
USER_CHARACTERS_CACHE_TTL_SECONDS: Final[int] = 60

_CacheKey = tuple[bool, int, int]
_user_characters_cache: AsyncTTLCache[_CacheKey, tuple[UserCharacter, ...]] = AsyncTTLCache(
    maxsize=USER_CHARACTERS_CACHE_MAXSIZE,
    ttl=USER_CHARACTERS_CACHE_TTL_SECONDS,
)


def _get_cache_scope() -> tuple[bool, int]:
    return (client.is_client_initialized(), client.get_client_generation())


def _make_cache_key(*, user_id: int) -> _CacheKey:
    initialized, generation = _get_cache_scope()
    return (initialized, generation, user_id)


def clone_user_character(*, character: UserCharacter) -> UserCharacter:
    """Returns a detached copy of `UserCharacter` so callers cannot mutate cached objects."""
    return UserCharacter(
        id=character.id,
        user_id=character.user_id,
        name=character.name,
        normalized_name=character.normalized_name,
        created_at=character.created_at,
    )


def clone_user_characters(*, characters: Sequence[UserCharacter]) -> list[UserCharacter]:
    """Returns a fresh list of detached copies of `UserCharacter` instances."""
    return [clone_user_character(character=character) for character in characters]


async def get_cached_user_characters(*, user_id: int) -> list[UserCharacter]:
    """Returns a cloned list of TTL-cached `UserCharacter` rows for `user_id`, loading from DB on cache miss."""

    async def _load() -> tuple[UserCharacter, ...]:
        async def _read(session: AsyncSession) -> list[UserCharacter]:
            return await executors.select_user_characters(session=session, user_id=user_id)

        loaded = await run_read(_read)
        return tuple(loaded)

    cached = await _user_characters_cache.get_or_load(
        _make_cache_key(user_id=user_id),
        loader=_load,
        on_hit=lambda: increment_metric(
            server_id=GLOBAL_METRIC_SERVER_ID,
            metric_key=MetricName.CACHE_USER_CHARACTERS_HIT,
            user_type=MetricUserType.SYSTEM,
        ),
        on_miss=lambda: increment_metric(
            server_id=GLOBAL_METRIC_SERVER_ID,
            metric_key=MetricName.CACHE_USER_CHARACTERS_MISS,
            user_type=MetricUserType.SYSTEM,
        ),
    )
    return clone_user_characters(characters=cached)


def peek_cached_user_characters(*, user_id: int) -> list[UserCharacter] | None:
    """Synchronously returns a cloned list of `UserCharacter` from the cache if present and unexpired."""
    found, cached = _user_characters_cache.peek(_make_cache_key(user_id=user_id))
    if not found or cached is None:
        return None
    return clone_user_characters(characters=cached)


def invalidate_user_characters_cache(*, user_id: int) -> bool:
    """Invalidates the cached `UserCharacter` list for `user_id` in the active client scope."""
    return _user_characters_cache.invalidate(_make_cache_key(user_id=user_id))


def clear_user_characters_cache() -> None:
    """Clears all cached user character entries across all scopes."""
    _user_characters_cache.clear()
