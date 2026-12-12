from contextlib import AbstractAsyncContextManager

from sqlalchemy.ext.asyncio import AsyncSession

from data import client
from data.client import ClientCacheScope
from data.common.retry import run_read
from data.config import executors
from data.config.constants import DEFAULT_EMBED_COLOR
from data.config.models import ServerConfig, ServerConfigRole
from data.metrics.constants import MetricName, MetricUserType
from utils.lock import KeyedAsyncLock
from utils.metrics import increment_metric

# Authoritative once `load_server_configs_cache()` runs at startup: all reads hit RAM,
# mutations serialize per `server_id` via `_server_locks` and write through on commit, and
# only ambiguous commits/cancellations mark that single `server_id` dirty for next-read reload.
# `_fallback_cache` serves unpreloaded calls (e.g., isolated unit tests).
_server_locks: KeyedAsyncLock[int] = KeyedAsyncLock()
_loaded_scope: ClientCacheScope | None = None
_authoritative_configs: dict[int, ServerConfig] = {}
_dirty_servers: set[int] = set()
_fallback_cache: dict[tuple[ClientCacheScope, int], ServerConfig] = {}
_fallback_generation: int = 0


def _default_server_config(*, server_id: int) -> ServerConfig:
    return ServerConfig(server_id=server_id, embed_color=DEFAULT_EMBED_COLOR, roles=[])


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


def server_config_lock(*, server_id: int) -> AbstractAsyncContextManager[None]:
    """Returns the per-server async lock serializing `server_id` config mutations and dirty reloads."""
    return _server_locks.acquire(server_id)


def is_server_config_cache_loaded() -> bool:
    """Returns True when the authoritative startup config cache is populated for the active client scope."""
    return _loaded_scope == client.get_client_cache_scope()


async def load_server_configs_cache() -> int:
    """Loads all persisted `ServerConfig` rows into the authoritative in-memory cache."""
    global _loaded_scope, _authoritative_configs
    scope = client.get_client_cache_scope()

    async def _read(session: AsyncSession) -> list[ServerConfig]:
        return await executors.select_all_server_configs(session=session)

    loaded = await run_read(_read)
    if client.get_client_cache_scope() != scope:
        return 0

    _authoritative_configs = {row.server_id: clone_server_config(config=row) for row in loaded}
    _loaded_scope = scope
    _dirty_servers.clear()
    _fallback_cache.clear()
    return len(_authoritative_configs)


def peek_cached_server_config(*, server_id: int) -> ServerConfig | None:
    """Synchronously returns a cloned `ServerConfig` from memory (or `None` if uncached/dirty)."""
    scope = client.get_client_cache_scope()
    if _loaded_scope == scope:
        if server_id in _dirty_servers:
            return None
        cached = _authoritative_configs.get(server_id)
        return clone_server_config(config=cached) if cached is not None else _default_server_config(server_id=server_id)

    fallback = _fallback_cache.get((scope, server_id))
    return clone_server_config(config=fallback) if fallback is not None else None


async def get_cached_server_config(*, server_id: int) -> ServerConfig:
    """Returns a cloned cached `ServerConfig` for `server_id`, loading from DB only when unpreloaded or dirty."""
    scope = client.get_client_cache_scope()
    if _loaded_scope == scope and server_id not in _dirty_servers:
        increment_metric(
            server_id=server_id,
            metric_key=MetricName.CACHE_SERVER_CONFIG_HIT,
            user_type=MetricUserType.SYSTEM,
        )
        cached = _authoritative_configs.get(server_id)
        return clone_server_config(config=cached) if cached is not None else _default_server_config(server_id=server_id)

    if _loaded_scope != scope:
        fallback = _fallback_cache.get((scope, server_id))
        if fallback is not None:
            increment_metric(
                server_id=server_id,
                metric_key=MetricName.CACHE_SERVER_CONFIG_HIT,
                user_type=MetricUserType.SYSTEM,
            )
            return clone_server_config(config=fallback)

    async with _server_locks.acquire(server_id):
        if _loaded_scope == scope and server_id not in _dirty_servers:
            increment_metric(
                server_id=server_id,
                metric_key=MetricName.CACHE_SERVER_CONFIG_HIT,
                user_type=MetricUserType.SYSTEM,
            )
            cached = _authoritative_configs.get(server_id)
            return (
                clone_server_config(config=cached)
                if cached is not None
                else _default_server_config(server_id=server_id)
            )

        if _loaded_scope != scope:
            fallback = _fallback_cache.get((scope, server_id))
            if fallback is not None:
                increment_metric(
                    server_id=server_id,
                    metric_key=MetricName.CACHE_SERVER_CONFIG_HIT,
                    user_type=MetricUserType.SYSTEM,
                )
                return clone_server_config(config=fallback)

        increment_metric(
            server_id=server_id,
            metric_key=MetricName.CACHE_SERVER_CONFIG_MISS,
            user_type=MetricUserType.SYSTEM,
        )
        gen_before = _fallback_generation

        async def _read(session: AsyncSession) -> ServerConfig | None:
            return await executors.select_server_config(session=session, server_id=server_id)

        loaded = await run_read(_read)
        resolved = (
            clone_server_config(config=loaded) if loaded is not None else _default_server_config(server_id=server_id)
        )
        if client.get_client_cache_scope() == scope:
            if _loaded_scope == scope:
                if loaded is not None:
                    _authoritative_configs[server_id] = resolved
                else:
                    _authoritative_configs.pop(server_id, None)
                _dirty_servers.discard(server_id)
            elif _fallback_generation == gen_before:
                _fallback_cache[(scope, server_id)] = resolved
        return clone_server_config(config=resolved)


def put_cached_server_config(
    *,
    config: ServerConfig,
    scope: ClientCacheScope | None = None,
) -> bool:
    """Stores a detached clone of `config` in the active cache when `scope` still matches."""
    active_scope = client.get_client_cache_scope()
    if scope is not None and active_scope != scope:
        return False

    cloned = clone_server_config(config=config)
    if _loaded_scope == active_scope:
        _authoritative_configs[config.server_id] = cloned
        _dirty_servers.discard(config.server_id)
    else:
        _fallback_cache[(active_scope, config.server_id)] = cloned
    return True


def delete_cached_server_config(
    *,
    server_id: int,
    scope: ClientCacheScope | None = None,
) -> bool:
    """Removes `server_id`'s persisted config (reverting to default) when `scope` still matches."""
    active_scope = client.get_client_cache_scope()
    if scope is not None and active_scope != scope:
        return False

    if _loaded_scope == active_scope:
        _authoritative_configs.pop(server_id, None)
        _dirty_servers.discard(server_id)
    else:
        _fallback_cache[(active_scope, server_id)] = _default_server_config(server_id=server_id)
    return True


def invalidate_server_config_cache(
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
        had_entry = _authoritative_configs.pop(server_id, None) is not None
        was_clean = server_id not in _dirty_servers
        _dirty_servers.add(server_id)
        return had_entry or was_clean
    return _fallback_cache.pop((active_scope, server_id), None) is not None


def clear_server_config_cache(*, scope: ClientCacheScope | None = None) -> None:
    """Clears all authoritative and fallback config cache state."""
    global _fallback_generation, _loaded_scope
    if scope is not None and client.get_client_cache_scope() != scope:
        return
    _fallback_generation += 1
    _loaded_scope = None
    _authoritative_configs.clear()
    _dirty_servers.clear()
    _fallback_cache.clear()
