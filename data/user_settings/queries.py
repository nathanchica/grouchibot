from data.common.types import SnowflakeInput
from data.user_settings.models import UserSettings
from data.user_settings.query_handlers import handle_get_user_settings


async def get_user_settings(
    *,
    user_id: SnowflakeInput,
    use_cache: bool = True,
) -> UserSettings:
    """Returns settings for a user, falling back to default settings if unset.

    Args:
        user_id: User Discord snowflake ID.
        use_cache: Whether to read from the in-memory TTL cache when available.

    Returns:
        The persisted `UserSettings`, or an unsaved default `UserSettings` when no row exists for `user_id`.
    """
    return await handle_get_user_settings(user_id=user_id, use_cache=use_cache)
