from collections.abc import Sequence

from data.user_characters.models import UserCharacter
from data.user_characters.query_handlers import (
    handle_get_all_registered_character_user_ids,
    handle_get_all_user_characters,
    handle_get_first_user_characters,
    handle_get_user_character_by_name,
    handle_get_user_characters,
)


async def get_user_characters(
    *,
    user_id: int,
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


async def get_user_character_by_name(*, name: str) -> UserCharacter | None:
    """Returns the globally registered character matching `name` case-insensitively, if any.

    Args:
        name: Character name to look up.

    Returns:
        The matching `UserCharacter` row, or `None` if no character is registered with that name.
    """
    return await handle_get_user_character_by_name(name=name)


async def get_first_user_characters(
    *,
    user_ids: Sequence[int],
) -> dict[int, UserCharacter]:
    """Returns each user's oldest registered character keyed by `user_id`.

    Args:
        user_ids: Sequence of user Discord snowflake IDs (deduplicated preserving order).

    Returns:
        Mapping of `user_id` to their first registered `UserCharacter` row (`created_at ASC, id ASC`).
    """
    return await handle_get_first_user_characters(user_ids=user_ids)


async def get_all_user_characters() -> list[UserCharacter]:
    """Returns all registered user characters across all users.

    Returns:
        List of all `UserCharacter` rows ordered by `user_id`, `created_at`, and `id` ascending.
    """
    return await handle_get_all_user_characters()


async def get_all_registered_character_user_ids() -> set[int]:
    """Returns all distinct user IDs that have at least one registered character.

    Returns:
        Set of Discord user snowflake IDs with one or more rows in `user_characters`.
    """
    return await handle_get_all_registered_character_user_ids()
