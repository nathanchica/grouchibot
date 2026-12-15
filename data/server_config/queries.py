from data.common.types import SnowflakeInput
from data.server_config.models import ServerConfig
from data.server_config.query_handlers import handle_get_server_config


async def get_server_config(
    *,
    server_id: SnowflakeInput,
    use_cache: bool = True,
) -> ServerConfig:
    """Returns the configuration for a server, falling back to default settings if unset.

    Args:
        server_id: Server Discord snowflake ID.
        use_cache: Whether to read from the startup-preloaded in-memory cache when available.

    Returns:
        The persisted `ServerConfig` (with loaded `roles`), or an unsaved default `ServerConfig`
        when no row exists for `server_id`.
    """
    return await handle_get_server_config(server_id=server_id, use_cache=use_cache)
