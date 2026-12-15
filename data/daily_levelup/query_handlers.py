from sqlalchemy.ext.asyncio import AsyncSession

from data.common.retry import run_read
from data.common.types import SnowflakeInput
from data.daily_levelup import executors
from data.daily_levelup.models import ServerDailyLevelupConfig
from data.daily_levelup.validators import GetDailyLevelupConfigInput


async def handle_get_daily_levelup_config(
    *,
    server_id: SnowflakeInput,
) -> ServerDailyLevelupConfig | None:
    """Validates `server_id` and returns the server's daily level-up configuration from PostgreSQL."""
    params = GetDailyLevelupConfigInput(server_id=server_id)

    async def _read(session: AsyncSession) -> ServerDailyLevelupConfig | None:
        return await executors.select_daily_levelup_config(session=session, server_id=params.server_id)

    return await run_read(_read)


async def handle_list_active_daily_levelup_configs() -> list[ServerDailyLevelupConfig]:
    """Returns all daily level-up configurations that have a channel and at least one allowed role."""

    async def _read(session: AsyncSession) -> list[ServerDailyLevelupConfig]:
        return await executors.select_active_daily_levelup_configs(session=session)

    return await run_read(_read)
