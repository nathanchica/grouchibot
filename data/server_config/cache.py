from collections.abc import Awaitable, Callable

from sqlalchemy.ext.asyncio import AsyncSession

from data.client import DbLifecycleState
from data.common.cache import AuthoritativeCache
from data.common.cache_mutations import delete_through_cache, save_through_cache
from data.common.retry import run_read
from data.metrics.constants import MetricName, MetricUserType
from data.server_config import executors
from data.server_config.models import ServerConfig, ServerConfigRole
from domain.server_config.constants import DEFAULT_EMBED_COLOR
from utils.metrics import increment_metric


def default_server_config(*, server_id: int) -> ServerConfig:
    """Returns an unsaved default `ServerConfig` for `server_id`."""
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


_server_config_cache: AuthoritativeCache[int, ServerConfig] = AuthoritativeCache(
    default_factory=lambda server_id: default_server_config(server_id=server_id),
)


def is_server_config_cache_loaded() -> bool:
    """Returns True when the authoritative startup config cache is populated for the active DB lifecycle state."""
    return _server_config_cache.is_loaded()


async def load_server_config_cache() -> int:
    """Loads all persisted `ServerConfig` rows into the authoritative in-memory cache."""
    loaded_by_server: dict[int, ServerConfig] = {}

    async def _load() -> dict[int, ServerConfig]:
        async def _read(session: AsyncSession) -> list[ServerConfig]:
            return await executors.select_all_server_configs(session=session)

        rows = await run_read(_read)
        loaded_by_server.clear()
        for row in rows:
            loaded_by_server[row.server_id] = clone_server_config(config=row)
        return loaded_by_server

    committed = await _server_config_cache.load_all(loader=_load)
    return len(loaded_by_server) if committed else 0


def peek_cached_server_config(*, server_id: int) -> ServerConfig | None:
    """Synchronously returns a cloned `ServerConfig` from memory (or `None` if uncached/dirty)."""
    peek = _server_config_cache.peek(server_id)
    if peek[0] is True:
        return clone_server_config(config=peek[1])
    return None


async def get_cached_server_config(*, server_id: int) -> ServerConfig:
    """Returns a cloned cached `ServerConfig` for `server_id`, loading from DB only when unpreloaded or dirty."""

    async def _load() -> ServerConfig | None:
        async def _read(session: AsyncSession) -> ServerConfig | None:
            return await executors.select_server_config(session=session, server_id=server_id)

        loaded = await run_read(_read)
        return clone_server_config(config=loaded) if loaded is not None else None

    resolved = await _server_config_cache.get_or_load(
        server_id,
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
    return clone_server_config(config=resolved)


def put_cached_server_config(
    *,
    config: ServerConfig,
    lifecycle_state: DbLifecycleState | None = None,
) -> bool:
    """Stores a detached clone of `config` in the active cache when `lifecycle_state` still matches."""
    return _server_config_cache.set(
        config.server_id,
        value=clone_server_config(config=config),
        lifecycle_state=lifecycle_state,
    )


def delete_cached_server_config(
    *,
    server_id: int,
    lifecycle_state: DbLifecycleState | None = None,
) -> bool:
    """Removes `server_id`'s persisted config (reverting to default) when `lifecycle_state` still matches."""
    return _server_config_cache.delete(server_id, lifecycle_state=lifecycle_state)


def invalidate_server_config_cache(
    *,
    server_id: int,
    lifecycle_state: DbLifecycleState | None = None,
) -> bool:
    """Marks `server_id` dirty (or drops fallback entry) so the next read refreshes from Postgres."""
    return _server_config_cache.invalidate(server_id, lifecycle_state=lifecycle_state)


def clear_server_config_cache(*, lifecycle_state: DbLifecycleState | None = None) -> None:
    """Clears all authoritative and fallback config cache state."""
    _server_config_cache.clear(lifecycle_state=lifecycle_state)


async def save_server_config_through_cache(
    *,
    server_id: int,
    operation: Callable[[AsyncSession], Awaitable[ServerConfig]],
    idempotent: bool = False,
) -> ServerConfig:
    """Serializes a `server_id` config upsert and stores a detached clone on commit."""
    return await save_through_cache(
        _server_config_cache,
        server_id,
        operation=operation,
        to_cache_value=lambda saved: clone_server_config(config=saved),
        idempotent=idempotent,
    )


async def delete_server_config_through_cache[R](
    *,
    server_id: int,
    operation: Callable[[AsyncSession], Awaitable[R]],
    idempotent: bool = False,
) -> R:
    """Serializes a `server_id` config deletion and reverts cache to default on commit."""
    return await delete_through_cache(
        _server_config_cache,
        server_id,
        operation=operation,
        idempotent=idempotent,
    )
