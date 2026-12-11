import logging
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
from data.user_characters.queries import get_user_character_by_name, get_user_characters
from data.user_characters.validators import normalize_character_name, normalize_character_name_key
from services.classicrank.actions import lookup_classicrank_character, lookup_classicrank_characters
from services.classicrank.errors import ClassicRankError, ClassicRankErrorCode
from services.classicrank.types import ClassicRankBatchLookupResult, ClassicRankLookupResult
from services.common import resolve_now
from services.context import GuildContext, UserTarget, resolve_user_target_id
from services.metrics import resolve_metric_user_type
from services.user_characters.errors import UserCharactersError
from services.user_characters.types import (
    AddUserCharacterResult,
    CharacterAddLookupStatus,
    PrepareAddUserCharacterResult,
    RemoveUserCharacterResult,
    UserCharactersSnapshot,
)
from utils.metrics import increment_metric
from utils.user import is_bot_or_system_user

logger = logging.getLogger(__name__)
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


def _reject_bot_target(*, user: UserTarget, action: str) -> None:
    """Rejects bot/system accounts as character owners."""
    if not isinstance(user, int) and is_bot_or_system_user(user):
        raise UserCharactersError.target_bot(user_id=resolve_user_target_id(target=user), action=action)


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
    include_classicrank: bool = False,
    ctx: GuildContext | None = None,
    now: datetime | None = None,
) -> UserCharactersSnapshot:
    """Loads a user's registered characters ordered oldest-first, optionally enriched via ClassicRank."""
    user_id = resolve_user_target_id(target=user)
    characters = await get_user_characters(user_id=user_id, use_cache=use_cache)
    classicrank_lookup: ClassicRankBatchLookupResult | None = None
    if include_classicrank and characters:
        lookup_now = now if now is not None else (ctx.now if ctx is not None else None)
        try:
            classicrank_lookup = await lookup_classicrank_characters(
                names=[char.name for char in characters],
                now=lookup_now,
            )
        except ClassicRankError as err:
            if err.code is not ClassicRankErrorCode.AUTH_FAILED:
                logger.warning(
                    "ClassicRank list lookup failed (%s) for user %s in server %s",
                    err.code.value,
                    user_id,
                    ctx.guild_id if ctx is not None else None,
                )
        except Exception:
            logger.warning(
                "Unexpected error during ClassicRank list lookup for user %s in server %s",
                user_id,
                ctx.guild_id if ctx is not None else None,
                exc_info=True,
            )

    return UserCharactersSnapshot(
        user_id=user_id,
        characters=tuple(characters),
        max_characters=USER_MAX_CHARACTERS,
        classicrank_lookup=classicrank_lookup,
    )


def _resolve_canonical_character_name(*, requested_name: str, lookup_result: ClassicRankLookupResult) -> str:
    requested_key = normalize_character_name_key(name=requested_name)
    for raw_candidate in (lookup_result.character.display_name, lookup_result.character.name):
        if not isinstance(raw_candidate, str):
            continue
        normalized = normalize_character_name(name=raw_candidate)
        if normalized is None:
            continue
        if len(normalized) > USER_CHARACTER_NAME_MAX_LENGTH:
            continue
        candidate_key = normalize_character_name_key(name=normalized)
        if len(candidate_key) > USER_CHARACTER_NORMALIZED_NAME_MAX_LENGTH:
            continue
        if candidate_key == requested_key:
            return normalized
    return requested_name


async def prepare_add_user_character(
    *,
    user: UserTarget,
    raw_name: str | None,
    ctx: GuildContext | None = None,
    now: datetime | None = None,
) -> PrepareAddUserCharacterResult:
    """Validates registration eligibility and fetches optional ClassicRank profile info prior to confirmation."""
    user_id = resolve_user_target_id(target=user)
    _reject_bot_target(user=user, action="add")
    name = validate_character_name(raw_name=raw_name, action="add")

    existing_by_name = await get_user_character_by_name(name=name)
    if existing_by_name is not None:
        if existing_by_name.user_id == user_id:
            raise UserCharactersError.already_exists(name=name)
        raise UserCharactersError.already_registered_by_other(name=name, owner_user_id=existing_by_name.user_id)

    existing_user_characters = await get_user_characters(user_id=user_id, use_cache=False)
    normalized_key = normalize_character_name_key(name=name)
    if any(char.normalized_name == normalized_key for char in existing_user_characters):
        raise UserCharactersError.already_exists(name=name)
    if len(existing_user_characters) >= USER_MAX_CHARACTERS:
        raise UserCharactersError.capacity_reached(
            max_characters=USER_MAX_CHARACTERS,
            current_count=len(existing_user_characters),
        )

    lookup_now = now if now is not None else (ctx.now if ctx is not None else None)
    try:
        lookup_result = await lookup_classicrank_character(name=name, now=lookup_now)
    except ClassicRankError as err:
        if err.code in (ClassicRankErrorCode.NOT_FOUND, ClassicRankErrorCode.INVALID_NAME):
            return PrepareAddUserCharacterResult(
                character_name=name,
                lookup_status=CharacterAddLookupStatus.NOT_FOUND,
                lookup_result=None,
            )
        if err.code is not ClassicRankErrorCode.AUTH_FAILED:
            logger.warning(
                "ClassicRank pre-registration lookup unavailable (%s) for %r in server %s",
                err.code.value,
                name,
                ctx.guild_id if ctx is not None else None,
            )
        return PrepareAddUserCharacterResult(
            character_name=name,
            lookup_status=CharacterAddLookupStatus.UNAVAILABLE,
            lookup_result=None,
        )

    resolved_name = _resolve_canonical_character_name(
        requested_name=name,
        lookup_result=lookup_result,
    )
    return PrepareAddUserCharacterResult(
        character_name=resolved_name,
        lookup_status=CharacterAddLookupStatus.FOUND,
        lookup_result=lookup_result,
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
    _reject_bot_target(user=user, action="add")
    curr_time = resolve_now(now=now if now is not None else (ctx.now if ctx is not None else None))
    name = validate_character_name(raw_name=raw_name, action="add")

    try:
        saved = await create_user_character(
            user_id=user_id,
            name=name,
            curr_time=curr_time,
        )
    except UserCharacterAlreadyRegisteredError as err:
        raise UserCharactersError.already_registered_by_other(name=name, owner_user_id=err.owner_user_id) from err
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
