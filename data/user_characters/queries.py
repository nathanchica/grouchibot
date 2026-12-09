from data.common.types import SnowflakeInput
from data.user_characters.models import UserCharacter
from data.user_characters.query_handlers import handle_get_user_characters


async def get_user_characters(
    *,
    user_id: SnowflakeInput,
    use_cache: bool = True,
) -> list[UserCharacter]:
    """Returns a user's registered characters ordered oldest-first.

    Args:
        user_id: User Discord snowflake ID.
        use_cache: Whether to read from the in-memory TTL cache when available.

    Returns:
        List of `UserCharacter` rows for `user_id` ordered by insertion order (oldest first).
    """
    return await handle_get_user_characters(user_id=user_id, use_cache=use_cache)
