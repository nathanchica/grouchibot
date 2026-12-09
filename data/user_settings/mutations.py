from datetime import datetime

from data.common.types import UNSET, SnowflakeInput, UnsetType
from data.user_settings.models import UserSettings
from data.user_settings.mutation_handlers import handle_delete_user_settings, handle_update_user_settings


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
        The persisted `UserSettings` row.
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
        The deleted `UserSettings`, or `None` if no settings row existed.
    """
    return await handle_delete_user_settings(user_id=user_id)
