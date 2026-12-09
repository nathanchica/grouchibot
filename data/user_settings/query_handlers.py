from sqlalchemy.ext.asyncio import AsyncSession

from data.common.retry import run_read
from data.common.types import SnowflakeInput
from data.user_settings import executors
from data.user_settings.cache import get_cached_user_settings
from data.user_settings.models import UserSettings
from data.user_settings.validators import GetUserSettingsInput


async def handle_get_user_settings(
    *,
    user_id: SnowflakeInput,
    use_cache: bool = True,
) -> UserSettings:
    """Validates inputs and returns the user's settings from cache or PostgreSQL."""
    params = GetUserSettingsInput(user_id=user_id, use_cache=use_cache)

    if params.use_cache:
        return await get_cached_user_settings(user_id=params.user_id)

    async def _read(session: AsyncSession) -> UserSettings | None:
        return await executors.select_user_settings(session=session, user_id=params.user_id)

    loaded = await run_read(_read)
    if loaded is None:
        return UserSettings(user_id=params.user_id, timezone=None)
    return loaded
