from datetime import datetime
from typing import Final

from data.common.errors import (
    DuplicateRecordError,
    UserCharacterAlreadyRegisteredError,
    UserCharacterCapacityError,
)
from data.metrics.constants import GLOBAL_METRIC_SERVER_ID, MetricName, MetricUserType
from data.user_characters.constants import (
    USER_CHARACTER_NAME_MAX_LENGTH,
    USER_CHARACTER_NORMALIZED_NAME_MAX_LENGTH,
    USER_MAX_CHARACTERS,
)
from data.user_characters.models import UserCharacter
from data.user_characters.mutations import create_user_character, delete_user_character
from data.user_characters.queries import get_user_characters
from data.user_characters.validators import normalize_character_name, normalize_character_name_key
from services.common import resolve_now
from services.context import GuildContext, UserTarget, resolve_user_target_id
from services.metrics import resolve_metric_user_type
from services.user_characters.errors import UserCharactersError
from services.user_characters.types import (
    AddUserCharacterResult,
    RemoveUserCharacterResult,
    UserCharactersSnapshot,
)
from utils.metrics import increment_metric

MAX_CHARACTER_AUTOCOMPLETE_RESULTS: Final[int] = 25


def _record_user_character_metric(
    *,
    metric_key: MetricName,
    user: UserTarget,
    ctx: GuildContext | None,
) -> None:
    if ctx is not None:
        increment_metric(
            server_id=ctx.guild_id,
            metric_key=metric_key,
            user_type=resolve_metric_user_type(guild_id=ctx.guild_id, user=user),
        )
        return
    increment_metric(
        server_id=GLOBAL_METRIC_SERVER_ID,
        metric_key=metric_key,
        user_type=MetricUserType.REGULAR,
    )


def validate_character_name(*, raw_name: object, action: str | None = None) -> str:
    """Validates and normalizes a character name into a single-line NFC string (1-25 chars)."""
    if not isinstance(raw_name, str):
        raise UserCharactersError.name_missing(action=action, max_length=USER_CHARACTER_NAME_MAX_LENGTH)
    normalized = normalize_character_name(name=raw_name)
    if normalized is None:
        raise UserCharactersError.name_missing(action=action, max_length=USER_CHARACTER_NAME_MAX_LENGTH)
    if (
        len(normalized) > USER_CHARACTER_NAME_MAX_LENGTH
        or len(normalize_character_name_key(name=normalized)) > USER_CHARACTER_NORMALIZED_NAME_MAX_LENGTH
    ):
        raise UserCharactersError.name_too_long(
            name=normalized,
            action=action,
            max_length=USER_CHARACTER_NAME_MAX_LENGTH,
        )
    return normalized


async def load_user_characters(
    *,
    user: UserTarget,
    use_cache: bool = True,
) -> UserCharactersSnapshot:
    """Loads a user's registered characters ordered oldest-first."""
    user_id = resolve_user_target_id(target=user)
    characters = await get_user_characters(user_id=user_id, use_cache=use_cache)
    return UserCharactersSnapshot(
        user_id=user_id,
        characters=tuple(characters),
        max_characters=USER_MAX_CHARACTERS,
    )


async def add_user_character(
    *,
    user: UserTarget,
    raw_name: str | None,
    ctx: GuildContext | None = None,
    now: datetime | None = None,
) -> AddUserCharacterResult:
    """Validates and registers a new character for a user."""
    user_id = resolve_user_target_id(target=user)
    curr_time = resolve_now(now=now if now is not None else (ctx.now if ctx is not None else None))
    name = validate_character_name(raw_name=raw_name, action="add")

    try:
        saved = await create_user_character(
            user_id=user_id,
            name=name,
            curr_time=curr_time,
        )
    except UserCharacterAlreadyRegisteredError as err:
        raise UserCharactersError.already_registered_by_other(name=name) from err
    except DuplicateRecordError as err:
        raise UserCharactersError.already_exists(name=name) from err
    except UserCharacterCapacityError as err:
        raise UserCharactersError.capacity_reached(
            max_characters=err.max_characters,
            current_count=err.current_count,
        ) from err

    _record_user_character_metric(
        metric_key=MetricName.USER_CHARACTER_ADDED,
        user=user,
        ctx=ctx,
    )
    return AddUserCharacterResult(character=saved)


async def remove_user_character(
    *,
    user: UserTarget,
    raw_name: str | None,
    ctx: GuildContext | None = None,
) -> RemoveUserCharacterResult:
    """Validates and removes one of a user's registered characters by name."""
    user_id = resolve_user_target_id(target=user)
    name = validate_character_name(raw_name=raw_name, action="remove")

    deleted = await delete_user_character(
        user_id=user_id,
        name=name,
    )
    if deleted is None:
        raise UserCharactersError.character_not_found(name=name)

    _record_user_character_metric(
        metric_key=MetricName.USER_CHARACTER_REMOVED,
        user=user,
        ctx=ctx,
    )
    return RemoveUserCharacterResult(character=deleted)


async def search_user_character_candidates(
    *,
    user: UserTarget,
    query: str = "",
    limit: int = MAX_CHARACTER_AUTOCOMPLETE_RESULTS,
    use_cache: bool = True,
) -> list[UserCharacter]:
    """Searches a user's registered characters for slash autocomplete, ranking prefix matches first."""
    user_id = resolve_user_target_id(target=user)
    if limit <= 0:
        return []

    characters = await get_user_characters(user_id=user_id, use_cache=use_cache)
    normalized_query = normalize_character_name(name=query) if isinstance(query, str) else None
    if normalized_query is None:
        return characters[:limit]

    key = normalize_character_name_key(name=normalized_query)
    prefix_matches: list[UserCharacter] = []
    substring_matches: list[UserCharacter] = []
    for character in characters:
        if character.normalized_name.startswith(key):
            prefix_matches.append(character)
        elif key in character.normalized_name:
            substring_matches.append(character)
    return (prefix_matches + substring_matches)[:limit]
