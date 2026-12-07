from data import client
from data.common.types import SnowflakeInput
from data.common.validators import normalize_snowflake, validate_bool
from data.config import executors
from data.config.cache import get_cached_server_config
from data.config.constants import DEFAULT_EMBED_COLOR
from data.config.models import ServerConfig


async def handle_get_server_config(
    *,
    server_id: SnowflakeInput,
    use_cache: bool = True,
) -> ServerConfig:
    """Validates inputs and returns the server's configuration from cache or PostgreSQL."""
    normalized_server_id = normalize_snowflake(server_id, field_name="server_id")
    validated_use_cache = validate_bool(use_cache, field_name="use_cache")

    if validated_use_cache:
        return await get_cached_server_config(server_id=normalized_server_id)

    async with client.get_session() as session:
        loaded = await executors.select_server_config(session=session, server_id=normalized_server_id)
    if loaded is None:
        return ServerConfig(server_id=normalized_server_id, embed_color=DEFAULT_EMBED_COLOR, roles=[])
    return loaded
