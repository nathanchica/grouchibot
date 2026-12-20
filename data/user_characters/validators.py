from enum import StrEnum
from typing import Annotated

from pydantic import BeforeValidator

from data.common.validators import (
    DataInputModel,
    SnowflakeId,
    UniqueSnowflakes,
    UtcDatetime,
    build_field_error,
    normalize_nfc_name,
    normalize_nfc_name_key,
)
from data.user_characters.constants import (
    USER_CHARACTER_NAME_MAX_LENGTH,
    USER_CHARACTER_NORMALIZED_NAME_MAX_LENGTH,
)


class UserCharacterFieldErrorType(StrEnum):
    """Structured `PydanticCustomError` error types for user character fields."""

    NAME_MISSING = "character_name_missing"
    NAME_TOO_LONG = "character_name_too_long"


def normalize_character_name(*, name: str) -> str | None:
    """Strips unsafe chars, collapses whitespace, and NFC-normalizes a character name."""
    return normalize_nfc_name(name=name)


def normalize_character_name_key(*, name: str) -> str:
    """Computes the case-insensitive NFC-normalized lookup key for a character name."""
    return normalize_nfc_name_key(name=name)


def _coerce_character_name(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("name must be a string")
    normalized = normalize_character_name(name=value)
    if normalized is None:
        raise build_field_error(
            error_type=UserCharacterFieldErrorType.NAME_MISSING,
            message_template="name must be between 1 and {max_length} characters",
            context={"max_length": USER_CHARACTER_NAME_MAX_LENGTH},
        )
    if (
        len(normalized) > USER_CHARACTER_NAME_MAX_LENGTH
        or len(normalize_character_name_key(name=normalized)) > USER_CHARACTER_NORMALIZED_NAME_MAX_LENGTH
    ):
        raise build_field_error(
            error_type=UserCharacterFieldErrorType.NAME_TOO_LONG,
            message_template="name must be at most {max_length} characters",
            context={"name": normalized, "max_length": USER_CHARACTER_NAME_MAX_LENGTH},
        )
    return normalized


CharacterName = Annotated[str, BeforeValidator(_coerce_character_name)]


class GetUserCharactersInput(DataInputModel):
    """Validated input parameters for fetching a user's registered characters."""

    user_id: SnowflakeId
    use_cache: bool = True


class GetFirstUserCharactersInput(DataInputModel):
    """Validated input parameters for fetching each user's first registered character."""

    user_ids: UniqueSnowflakes


class GetUserCharacterByNameInput(DataInputModel):
    """Validated input parameters for looking up a registered character globally by name."""

    name: CharacterName

    @property
    def normalized_name(self) -> str:
        """Returns the case-insensitive NFC-normalized key for `name`."""
        return normalize_character_name_key(name=self.name)


class CreateUserCharacterInput(DataInputModel):
    """Validated input parameters for registering a new user character."""

    user_id: SnowflakeId
    name: CharacterName
    curr_time: UtcDatetime

    @property
    def normalized_name(self) -> str:
        """Returns the case-insensitive NFC-normalized key for `name`."""
        return normalize_character_name_key(name=self.name)


class DeleteUserCharacterInput(DataInputModel):
    """Validated input parameters for deleting a registered user character by name."""

    user_id: SnowflakeId
    name: CharacterName

    @property
    def normalized_name(self) -> str:
        """Returns the case-insensitive NFC-normalized key for `name`."""
        return normalize_character_name_key(name=self.name)
