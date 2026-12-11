from typing import Final

from sqlalchemy.ext.asyncio import AsyncSession

from data import client
from data.common.retry import run_read
from data.config import executors
from data.config.constants import DEFAULT_EMBED_COLOR
from data.config.models import ServerConfig, ServerConfigRole
from data.metrics.constants import MetricName, MetricUserType
from utils.cache import AsyncTTLCache
from utils.metrics import increment_metric

SERVER_CONFIG_CACHE_MAXSIZE: Final[int] = 1024
# Hit on every reaction event (`on_raw_reaction_add`) and command restriction check; single-process
# deployment invalidates on every write and clears on deploy restart (out-of-band SQL edits wait for TTL/restart).
SERVER_CONFIG_CACHE_TTL_SECONDS: Final[int] = 86_400

_CacheKey = tuple[bool, int, int]
_config_cache: AsyncTTLCache[_CacheKey, ServerConfig] = AsyncTTLCache(
    maxsize=SERVER_CONFIG_CACHE_MAXSIZE,
    ttl=SERVER_CONFIG_CACHE_TTL_SECONDS,
)


def _make_cache_key(*, server_id: int) -> _CacheKey:
    initialized, generation = client.get_client_cache_scope()
    return (initialized, generation, server_id)


def clone_server_config(*, config: ServerConfig) -> ServerConfig:
    """Returns a detached copy of `ServerConfig` and its `roles` so callers cannot mutate cached objects."""
    cloned_roles = [
        ServerConfigRole(
            server_id=role.server_id,
            role_id=role.role_id,
            role_type=role.role_type,
            sort_order=role.sort_order,
            created_at=role.created_at,
        )
        for role in config.roles
    ]
    return ServerConfig(
        server_id=config.server_id,
        embed_color=config.embed_color,
        party_divider_role_id=config.party_divider_role_id,
        fame_emoji_id=config.fame_emoji_id,
        defame_emoji_id=config.defame_emoji_id,
        created_at=config.created_at,
        updated_at=config.updated_at,
        roles=cloned_roles,
    )


async def get_cached_server_config(*, server_id: int) -> ServerConfig:
    """Returns a cloned TTL-cached `ServerConfig` for `server_id`, loading from DB on cache miss."""

    async def _load() -> ServerConfig:
        async def _read(session: AsyncSession) -> ServerConfig | None:
            return await executors.select_server_config(session=session, server_id=server_id)

        loaded = await run_read(_read)
        if loaded is None:
            return ServerConfig(server_id=server_id, embed_color=DEFAULT_EMBED_COLOR, roles=[])
        return loaded

    cached = await _config_cache.get_or_load(
        _make_cache_key(server_id=server_id),
        loader=_load,
        on_hit=lambda: increment_metric(
            server_id=server_id,
            metric_key=MetricName.CACHE_SERVER_CONFIG_HIT,
            user_type=MetricUserType.SYSTEM,
        ),
        on_miss=lambda: increment_metric(
            server_id=server_id,
            metric_key=MetricName.CACHE_SERVER_CONFIG_MISS,
            user_type=MetricUserType.SYSTEM,
        ),
    )
    return clone_server_config(config=cached)


def peek_cached_server_config(*, server_id: int) -> ServerConfig | None:
    """Synchronously returns a cloned `ServerConfig` from the cache if present and unexpired."""
    found, cached = _config_cache.peek(_make_cache_key(server_id=server_id))
    if not found or cached is None:
        return None
    return clone_server_config(config=cached)


def invalidate_server_config_cache(*, server_id: int) -> bool:
    """Invalidates the cached `ServerConfig` entry for `server_id` in the active client scope."""
    return _config_cache.invalidate(_make_cache_key(server_id=server_id))


def clear_server_config_cache() -> None:
    """Clears all cached server configuration entries across all scopes."""
    _config_cache.clear()
