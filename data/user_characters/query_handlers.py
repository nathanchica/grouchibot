from sqlalchemy.ext.asyncio import AsyncSession

from data.common.retry import run_read
from data.common.types import SnowflakeInput
from data.user_characters import executors
from data.user_characters.cache import get_cached_user_characters
from data.user_characters.models import UserCharacter
from data.user_characters.validators import GetUserCharactersInput


async def handle_get_user_characters(
    *,
    user_id: SnowflakeInput,
    use_cache: bool = True,
) -> list[UserCharacter]:
    """Validates inputs and returns the user's characters from cache or PostgreSQL."""
    params = GetUserCharactersInput(user_id=user_id, use_cache=use_cache)

    if params.use_cache:
        return await get_cached_user_characters(user_id=params.user_id)

    async def _read(session: AsyncSession) -> list[UserCharacter]:
        return await executors.select_user_characters(session=session, user_id=params.user_id)

    return await run_read(_read)
