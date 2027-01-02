import dataclasses
from datetime import UTC, datetime

import pytest

from domain.classicrank.models import ClassicRankCharacter, ClassicRankLookupResult, ClassicRankLookupSource
from domain.errors import CommonErrorCode
from domain.user_characters.constants import USER_CHARACTER_NAME_MAX_LENGTH
from domain.user_characters.errors import (
    UserCharactersError,
    UserCharactersErrorCode,
    UserCharactersErrorContext,
)
from domain.user_characters.models import (
    FoundCharacterRegistration,
    MissingCharacterRegistration,
    UnavailableCharacterRegistration,
)
from domain.user_characters.rules import (
    normalize_character_name,
    normalize_character_name_key,
    require_character_name,
)


def test_user_characters_error_constructors_and_frozen_dtos() -> None:
    guild_err = UserCharactersError.guild_only()
    assert guild_err.code is CommonErrorCode.GUILD_ONLY
    assert guild_err.context == UserCharactersErrorContext()

    missing_err = UserCharactersError.name_missing(action="add")
    assert missing_err.code is UserCharactersErrorCode.NAME_MISSING
    assert missing_err.context == UserCharactersErrorContext(action="add", limit=USER_CHARACTER_NAME_MAX_LENGTH)

    long_err = UserCharactersError.name_too_long(name="x" * 26, action="remove")
    assert long_err.code is UserCharactersErrorCode.NAME_TOO_LONG
    assert long_err.context.name == "x" * 26
    assert long_err.context.action == "remove"
    assert long_err.context.limit == USER_CHARACTER_NAME_MAX_LENGTH

    exists_err = UserCharactersError.already_exists(name="Hero")
    assert exists_err.code is UserCharactersErrorCode.ALREADY_EXISTS
    assert exists_err.context.name == "Hero"

    other_err = UserCharactersError.already_registered_by_other(name="Hero")
    assert other_err.code is UserCharactersErrorCode.ALREADY_REGISTERED_BY_OTHER
    assert other_err.context.name == "Hero"

    cap_err = UserCharactersError.capacity_reached(max_characters=10, current_count=10)
    assert cap_err.code is UserCharactersErrorCode.CAPACITY_REACHED
    assert cap_err.context.limit == 10
    assert cap_err.context.current_count == 10

    not_found_err = UserCharactersError.character_not_found(name="Hero")
    assert not_found_err.code is UserCharactersErrorCode.CHARACTER_NOT_FOUND
    assert not_found_err.context.name == "Hero"

    member_err = UserCharactersError.member_not_found(user_id=222)
    assert member_err.code is UserCharactersErrorCode.MEMBER_NOT_FOUND
    assert member_err.context.user_id == "222"
    assert member_err.context.action == "list"

    parse_err = UserCharactersError.parse(
        code=UserCharactersErrorCode.PARSE_UNKNOWN_ACTION,
        action="bogus",
        token="bogus",
    )
    assert parse_err.code is UserCharactersErrorCode.PARSE_UNKNOWN_ACTION
    assert parse_err.context.action == "bogus"
    assert parse_err.context.token == "bogus"

    with pytest.raises(ValueError, match="Unsupported user characters parse error code"):
        UserCharactersError.parse(code=UserCharactersErrorCode.ALREADY_EXISTS, action="add")
    with pytest.raises(ValueError, match="Unsupported user characters parse error code"):
        UserCharactersError.parse(code=UserCharactersErrorCode.ALREADY_REGISTERED_BY_OTHER, action="add")

    lookup_res = ClassicRankLookupResult(
        character=ClassicRankCharacter(
            world="windia",
            name="Hero",
            display_name="Hero",
            level=94,
            fame=220,
        ),
        fetched_at=datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC),
        source=ClassicRankLookupSource.API,
    )
    for obj, field_name, new_value in (
        (FoundCharacterRegistration(character_name="Hero", lookup_result=lookup_res), "character_name", "Other"),
        (MissingCharacterRegistration(character_name="Ghost"), "character_name", "Other"),
        (UnavailableCharacterRegistration(character_name="Timeout"), "character_name", "Other"),
    ):
        assert dataclasses.is_dataclass(obj)
        with pytest.raises(dataclasses.FrozenInstanceError):
            setattr(obj, field_name, new_value)


def test_normalize_and_require_character_name() -> None:
    assert normalize_character_name(name="  Dark\n\t Knight  ") == "Dark Knight"
    assert normalize_character_name_key(name="Cafe\u0301") == "caf\u00e9"
    assert require_character_name(raw_name="Hero", action="add") == "Hero"
    assert require_character_name(raw_name="  Dark\n\t Knight  ", action="add") == "Dark Knight"
    assert require_character_name(raw_name="Cafe\u0301", action="add") == "Caf\u00e9"
    assert require_character_name(raw_name="x" * USER_CHARACTER_NAME_MAX_LENGTH) == "x" * USER_CHARACTER_NAME_MAX_LENGTH

    for bad_missing in (None, "", "   ", "\u200b", "\x00"):
        with pytest.raises(UserCharactersError) as exc_info:
            require_character_name(raw_name=bad_missing, action="add")
        assert exc_info.value.code is UserCharactersErrorCode.NAME_MISSING
        assert exc_info.value.context.action == "add"

    with pytest.raises(TypeError, match="name must be a string"):
        require_character_name(raw_name=123, action="add")

    with pytest.raises(UserCharactersError) as long_exc:
        require_character_name(raw_name="x" * (USER_CHARACTER_NAME_MAX_LENGTH + 1), action="remove")
    assert long_exc.value.code is UserCharactersErrorCode.NAME_TOO_LONG
    assert long_exc.value.context.action == "remove"
    assert long_exc.value.context.limit == USER_CHARACTER_NAME_MAX_LENGTH
