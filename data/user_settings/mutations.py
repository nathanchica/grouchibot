from datetime import datetime

from data.common.types import SnowflakeInput
from data.user_settings.models import UserSettings
from data.user_settings.mutation_handlers import handle_delete_user_settings, handle_update_user_settings
from utils.types import UNSET, UnsetType


async def update_user_settings(
    *,
    user_id: SnowflakeInput,
    curr_time: datetime,
    timezone: str | UnsetType | None = UNSET,
) -> UserSettings:
    """Creates or partially updates a user's settings.

    Args:
        user_id: User Discord snowflake ID.
        curr_time: Current UTC timestamp written to `created_at`/`updated_at` fields.
        timezone: Canonical or case-insensitive IANA timezone name to set, `None` to clear,
            or `UNSET` to leave unchanged.

    Returns:
        The persisted `UserSettings` row. Note: passing `timezone=None` also deletes
        any saved user availability profile and invalidates its cache.
    """
    return await handle_update_user_settings(
        user_id=user_id,
        curr_time=curr_time,
        timezone=timezone,
    )


async def delete_user_settings(
    *,
    user_id: SnowflakeInput,
) -> UserSettings | None:
    """Deletes a user's settings record.

    Args:
        user_id: User Discord snowflake ID.

    Returns:
        The deleted `UserSettings`, or `None` if no settings row existed. Note: deleting
        user settings also cascades deletion of any saved user availability and invalidates its cache.
    """
    return await handle_delete_user_settings(user_id=user_id)
