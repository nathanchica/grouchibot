from datetime import datetime

from data.common.types import SnowflakeInput
from data.user_characters.models import UserCharacter
from data.user_characters.mutation_handlers import (
    handle_create_user_character,
    handle_delete_user_character,
)


async def create_user_character(
    *,
    user_id: SnowflakeInput,
    name: str,
    curr_time: datetime,
) -> UserCharacter:
    """Registers a new character for a user, enforcing global uniqueness and max character limit.

    Args:
        user_id: User Discord snowflake ID.
        name: Character name (whitespace-collapsed, single-line, max 25 characters).
        curr_time: Current UTC timestamp written to `created_at`.

    Returns:
        The persisted `UserCharacter` row.
    """
    return await handle_create_user_character(
        user_id=user_id,
        name=name,
        curr_time=curr_time,
    )


async def delete_user_character(
    *,
    user_id: SnowflakeInput,
    name: str,
) -> UserCharacter | None:
    """Deletes a user's registered character matching `name` case-insensitively.

    Args:
        user_id: User Discord snowflake ID.
        name: Character name to remove.

    Returns:
        The deleted `UserCharacter`, or `None` if no matching character existed.
    """
    return await handle_delete_user_character(
        user_id=user_id,
        name=name,
    )
