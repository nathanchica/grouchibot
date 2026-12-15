from data.common.types import SnowflakeInput
from data.daily_levelup.models import ServerDailyLevelupConfig
from data.daily_levelup.query_handlers import (
    handle_get_daily_levelup_config,
    handle_list_active_daily_levelup_configs,
)


async def get_daily_levelup_config(
    *,
    server_id: SnowflakeInput,
) -> ServerDailyLevelupConfig | None:
    """Returns the daily level-up configuration for a server, or `None` when unconfigured.

    Args:
        server_id: Server Discord snowflake ID.

    Returns:
        The persisted `ServerDailyLevelupConfig` with `roles` loaded, or `None` if no row exists.
    """
    return await handle_get_daily_levelup_config(server_id=server_id)


async def list_active_daily_levelup_configs() -> list[ServerDailyLevelupConfig]:
    """Returns all server daily level-up configurations that are active for daily posting.

    Returns:
        List of `ServerDailyLevelupConfig` rows (with `roles` loaded) where `channel_id` is set
        and at least one allowed role is configured.
    """
    return await handle_list_active_daily_levelup_configs()
