from collections.abc import Iterable
from datetime import datetime

from data.common.types import SnowflakeInput
from data.daily_levelup.models import ServerDailyLevelupConfig
from data.daily_levelup.mutation_handlers import (
    handle_delete_daily_levelup_config,
    handle_update_daily_levelup_config,
)
from utils.types import UNSET, UnsetType


async def update_daily_levelup_config(
    *,
    server_id: SnowflakeInput,
    curr_time: datetime,
    channel_id: SnowflakeInput | UnsetType | None = UNSET,
    message: str | UnsetType | None = UNSET,
    allowed_role_ids: Iterable[SnowflakeInput] | UnsetType = UNSET,
) -> ServerDailyLevelupConfig:
    """Creates or partially updates a server's daily level-up configuration.

    Args:
        server_id: Server Discord snowflake ID.
        curr_time: Current UTC timestamp written to config `created_at`/`updated_at` fields.
        channel_id: Target Discord channel ID for daily announcements, `None` to clear,
            or `UNSET` to leave unchanged.
        message: Custom embed description (1-500 visible characters after trimming), `None` to clear,
            or `UNSET` to leave unchanged.
        allowed_role_ids: Replacement allowed role IDs (deduplicated, up to 25),
            or `UNSET` to leave unchanged.

    Returns:
        The persisted `ServerDailyLevelupConfig` with updated `roles`.
    """
    return await handle_update_daily_levelup_config(
        server_id=server_id,
        curr_time=curr_time,
        channel_id=channel_id,
        message=message,
        allowed_role_ids=allowed_role_ids,
    )


async def delete_daily_levelup_config(
    *,
    server_id: SnowflakeInput,
) -> ServerDailyLevelupConfig | None:
    """Deletes a server's daily level-up configuration record.

    Args:
        server_id: Server Discord snowflake ID.

    Returns:
        The deleted `ServerDailyLevelupConfig` (with its loaded `roles`), or `None` if no config row existed.
    """
    return await handle_delete_daily_levelup_config(server_id=server_id)
