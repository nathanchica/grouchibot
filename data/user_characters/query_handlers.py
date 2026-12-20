from collections.abc import Sequence

from sqlalchemy.ext.asyncio import AsyncSession

from data.common.retry import run_read
from data.user_characters import executors
from data.user_characters.cache import get_cached_user_characters
from data.user_characters.models import UserCharacter
from data.user_characters.validators import (
    GetFirstUserCharactersInput,
    GetUserCharacterByNameInput,
    GetUserCharactersInput,
)


async def handle_get_user_characters(
    *,
    user_id: int,
    use_cache: bool = True,
) -> list[UserCharacter]:
    """Validates inputs and returns the user's characters from cache or PostgreSQL."""
    params = GetUserCharactersInput(user_id=user_id, use_cache=use_cache)

    if params.use_cache:
        return await get_cached_user_characters(user_id=params.user_id)

    async def _read(session: AsyncSession) -> list[UserCharacter]:
        return await executors.select_user_characters(session=session, user_id=params.user_id)

    return await run_read(_read)


async def handle_get_user_character_by_name(*, name: str) -> UserCharacter | None:
    """Validates input and returns the globally registered character matching `name`, if any."""
    params = GetUserCharacterByNameInput(name=name)

    async def _read(session: AsyncSession) -> UserCharacter | None:
        return await executors.select_user_character_by_normalized_name(
            session=session,
            normalized_name=params.normalized_name,
        )

    return await run_read(_read)


async def handle_get_first_user_characters(
    *,
    user_ids: Sequence[int],
) -> dict[int, UserCharacter]:
    """Validates inputs and returns each user's oldest registered character from PostgreSQL."""
    # Validate through model_validate so BeforeValidators reject strings cleanly.
    params = GetFirstUserCharactersInput.model_validate({"user_ids": user_ids})
    if not params.user_ids:
        return {}

    async def _read(session: AsyncSession) -> dict[int, UserCharacter]:
        return await executors.select_first_user_characters(session=session, user_ids=params.user_ids)

    return await run_read(_read)


async def handle_get_all_user_characters() -> list[UserCharacter]:
    """Reads all registered `UserCharacter` rows directly from PostgreSQL."""

    async def _read(session: AsyncSession) -> list[UserCharacter]:
        return await executors.select_all_user_characters(session=session)

    return await run_read(_read)


async def handle_get_all_registered_character_user_ids() -> set[int]:
    """Reads all distinct user IDs with at least one registered character from PostgreSQL."""

    async def _read(session: AsyncSession) -> set[int]:
        return await executors.select_all_registered_character_user_ids(session=session)

    return await run_read(_read)
