from typing import Final

from async_lru import alru_cache
from sqlalchemy.ext.asyncio import AsyncSession

from data import client
from data.common.retry import run_read
from data.config import executors
from data.config.constants import DEFAULT_EMBED_COLOR
from data.config.models import ServerConfig, ServerConfigRole

SERVER_CONFIG_CACHE_MAXSIZE: Final[int] = 1024
SERVER_CONFIG_CACHE_TTL_SECONDS: Final[int] = 60


def _get_cache_scope() -> tuple[bool, int]:
    return (client.is_client_initialized(), client.get_client_generation())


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


@alru_cache(maxsize=SERVER_CONFIG_CACHE_MAXSIZE, ttl=SERVER_CONFIG_CACHE_TTL_SECONDS)
async def _get_cached_server_config(*, scope: object, server_id: int) -> ServerConfig:
    del scope

    async def _read(session: AsyncSession) -> ServerConfig | None:
        return await executors.select_server_config(session=session, server_id=server_id)

    loaded = await run_read(_read)
    if loaded is None:
        return ServerConfig(server_id=server_id, embed_color=DEFAULT_EMBED_COLOR, roles=[])
    return loaded


async def get_cached_server_config(*, server_id: int) -> ServerConfig:
    """Returns a cloned TTL-cached `ServerConfig` for `server_id`, loading from DB on cache miss."""
    cached = await _get_cached_server_config(scope=_get_cache_scope(), server_id=server_id)
    return clone_server_config(config=cached)


def invalidate_server_config_cache(*, server_id: int) -> bool:
    """Invalidates the cached `ServerConfig` entry for `server_id` in the active client scope."""
    return _get_cached_server_config.cache_invalidate(scope=_get_cache_scope(), server_id=server_id)


def clear_server_config_cache() -> None:
    """Clears all cached server configuration entries across all scopes."""
    _get_cached_server_config.cache_clear()
