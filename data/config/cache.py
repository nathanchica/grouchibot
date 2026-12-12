from collections.abc import Sequence
from typing import Final

from sqlalchemy.ext.asyncio import AsyncSession

from data import client
from data.client import ClientCacheScope
from data.common.retry import run_read
from data.config import executors
from data.config.constants import DEFAULT_EMBED_COLOR
from data.config.models import ServerConfig, ServerConfigRole
from data.metrics.constants import MetricName, MetricUserType
from utils.cache import AsyncTTLCache
from utils.metrics import increment_metric

SERVER_CONFIG_CACHE_MAXSIZE: Final[int] = 1024
# Hit on every reaction event (`on_raw_reaction_add`) and command restriction check; single-process
# deployment writes through on every write, refreshes on daily UTC snapshot/maintenance wakes (25h TTL),
# and clears on deploy restart (out-of-band SQL edits wait for TTL/refresh/restart).
SERVER_CONFIG_CACHE_TTL_SECONDS: Final[int] = 90_000

_CacheKey = tuple[bool, int, int]
_config_cache: AsyncTTLCache[_CacheKey, ServerConfig] = AsyncTTLCache(
    maxsize=SERVER_CONFIG_CACHE_MAXSIZE,
    ttl=SERVER_CONFIG_CACHE_TTL_SECONDS,
)
_mutation_versions: dict[int, int] = {}


def _make_cache_key(*, server_id: int, scope: ClientCacheScope | None = None) -> _CacheKey:
    initialized, generation = scope if scope is not None else client.get_client_cache_scope()
    return (initialized, generation, server_id)


def get_server_config_cache_token() -> tuple[ClientCacheScope, int]:
    """Returns `(client_scope, cache_generation)` for safe write-through after async DB mutations."""
    return (client.get_client_cache_scope(), _config_cache.generation)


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


def put_cached_server_config(
    *,
    config: ServerConfig,
    scope: ClientCacheScope | None = None,
    cache_generation: int | None = None,
) -> bool:
    """Stores a detached clone of `config` in the cache when the client scope and generation still match."""
    if scope is not None and client.get_client_cache_scope() != scope:
        return False
    if cache_generation is not None and _config_cache.generation != cache_generation:
        return False
    _mutation_versions[config.server_id] = _mutation_versions.get(config.server_id, 0) + 1
    return _config_cache.set(
        _make_cache_key(server_id=config.server_id, scope=scope),
        clone_server_config(config=config),
        expected_generation=cache_generation,
    )


async def preload_server_configs_cache(*, server_ids: Sequence[int]) -> int:
    """Batch-loads server configurations for `server_ids` into the cache in a single DB query."""
    target_ids = list(
        dict.fromkeys(sid for sid in server_ids if isinstance(sid, int) and not isinstance(sid, bool) and sid > 0)
    )[:SERVER_CONFIG_CACHE_MAXSIZE]
    if not target_ids:
        return 0

    scope, cache_generation = get_server_config_cache_token()
    versions_before = {sid: _mutation_versions.get(sid, 0) for sid in target_ids}

    async def _read(session: AsyncSession) -> list[ServerConfig]:
        return await executors.select_server_configs(session=session, server_ids=target_ids)

    loaded = await run_read(_read)
    if client.get_client_cache_scope() != scope or _config_cache.generation != cache_generation:
        return 0

    by_id = {cfg.server_id: cfg for cfg in loaded}
    populated = 0
    for sid in target_ids:
        if _mutation_versions.get(sid, 0) != versions_before[sid]:
            continue
        cfg = by_id.get(sid)
        if cfg is None:
            cfg = ServerConfig(server_id=sid, embed_color=DEFAULT_EMBED_COLOR, roles=[])
        _config_cache.set(
            _make_cache_key(server_id=sid, scope=scope),
            clone_server_config(config=cfg),
            expected_generation=cache_generation,
        )
        populated += 1
    return populated


def invalidate_server_config_cache(
    *,
    server_id: int,
    scope: ClientCacheScope | None = None,
    cache_generation: int | None = None,
) -> bool:
    """Invalidates the cached `ServerConfig` entry for `server_id` in the active client scope."""
    if scope is not None and client.get_client_cache_scope() != scope:
        return False
    if cache_generation is not None and _config_cache.generation != cache_generation:
        return False
    _mutation_versions[server_id] = _mutation_versions.get(server_id, 0) + 1
    return _config_cache.invalidate(_make_cache_key(server_id=server_id, scope=scope))


def clear_server_config_cache() -> None:
    """Clears all cached server configuration entries across all scopes."""
    _mutation_versions.clear()
    _config_cache.clear()
