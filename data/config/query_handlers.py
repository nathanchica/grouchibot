from sqlalchemy.ext.asyncio import AsyncSession

from data.common.retry import run_read
from data.common.types import SnowflakeInput
from data.config import executors
from data.config.cache import get_cached_server_config
from data.config.constants import DEFAULT_EMBED_COLOR
from data.config.models import ServerConfig
from data.config.validators import GetServerConfigInput


async def handle_get_server_config(
    *,
    server_id: SnowflakeInput,
    use_cache: bool = True,
) -> ServerConfig:
    """Validates inputs and returns the server's configuration from cache or PostgreSQL."""
    params = GetServerConfigInput(server_id=server_id, use_cache=use_cache)

    if params.use_cache:
        return await get_cached_server_config(server_id=params.server_id)

    async def _read(session: AsyncSession) -> ServerConfig | None:
        return await executors.select_server_config(session=session, server_id=params.server_id)

    loaded = await run_read(_read)
    if loaded is None:
        return ServerConfig(server_id=params.server_id, embed_color=DEFAULT_EMBED_COLOR, roles=[])
    return loaded
