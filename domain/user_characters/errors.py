"""Domain error types and codes for user characters commands."""

from dataclasses import dataclass
from enum import StrEnum
from typing import Final, Literal, Self

from domain.errors import CommonErrorCode, DomainError
from domain.user_characters.constants import USER_CHARACTER_NAME_MAX_LENGTH, USER_MAX_CHARACTERS


class UserCharactersErrorCode(StrEnum):
    """Domain-specific error codes for the user characters feature."""

    # Validation
    NAME_MISSING = "user_character_name_missing"
    NAME_TOO_LONG = "user_character_name_too_long"

    # Mention argument parsing
    PARSE_UNEXPECTED_ARGS = "user_character_parse_unexpected_args"
    PARSE_UNKNOWN_ACTION = "user_character_parse_unknown_action"
    PARSE_MULTIPLE_TARGETS = "user_character_parse_multiple_targets"
    PARSE_ROLE_TARGET = "user_character_parse_role_target"
    PARSE_MASS_MENTION_TARGET = "user_character_parse_mass_mention_target"
    PARSE_INVALID_TARGET_USAGE = "user_character_parse_invalid_target_usage"
    PARSE_ADMIN_USAGE = "user_character_parse_admin_usage"

    # Not found
    CHARACTER_NOT_FOUND = "user_character_not_found"
    CHARACTER_NOT_REGISTERED = "user_character_not_registered"
    MEMBER_NOT_FOUND = "user_character_member_not_found"

    # Target restrictions
    BOT_TARGET = "user_character_bot_target"

    # Conflict
    ALREADY_EXISTS = "user_character_already_exists"
    ALREADY_REGISTERED_BY_OTHER = "user_character_already_registered_by_other"
    CAPACITY_REACHED = "user_character_capacity_reached"


_USER_CHARACTERS_PARSE_ERROR_CODES: Final[frozenset[UserCharactersErrorCode]] = frozenset(
    {
        UserCharactersErrorCode.PARSE_UNEXPECTED_ARGS,
        UserCharactersErrorCode.PARSE_UNKNOWN_ACTION,
        UserCharactersErrorCode.PARSE_MULTIPLE_TARGETS,
        UserCharactersErrorCode.PARSE_ROLE_TARGET,
        UserCharactersErrorCode.PARSE_MASS_MENTION_TARGET,
        UserCharactersErrorCode.PARSE_INVALID_TARGET_USAGE,
        UserCharactersErrorCode.PARSE_ADMIN_USAGE,
    }
)


@dataclass(frozen=True, slots=True)
class UserCharactersErrorContext:
    """Structured metadata attached to user characters domain errors."""

    name: str | None = None
    action: str | None = None
    token: str | None = None
    user_id: str | None = None
    limit: int | None = None
    current_count: int | None = None


UserCharactersCode = UserCharactersErrorCode | Literal[CommonErrorCode.GUILD_ONLY]


class UserCharactersError(DomainError[UserCharactersCode, UserCharactersErrorContext]):
    """Domain and validation exception for user characters commands."""

    @classmethod
    def guild_only(cls) -> Self:
        return cls(code=CommonErrorCode.GUILD_ONLY, context=UserCharactersErrorContext())

    @classmethod
    def name_missing(
        cls,
        *,
        action: str | None = None,
        max_length: int = USER_CHARACTER_NAME_MAX_LENGTH,
    ) -> Self:
        return cls(
            code=UserCharactersErrorCode.NAME_MISSING,
            context=UserCharactersErrorContext(action=action, limit=max_length),
        )

    @classmethod
    def name_too_long(
        cls,
        *,
        name: str | None = None,
        action: str | None = None,
        max_length: int = USER_CHARACTER_NAME_MAX_LENGTH,
    ) -> Self:
        return cls(
            code=UserCharactersErrorCode.NAME_TOO_LONG,
            context=UserCharactersErrorContext(name=name, action=action, limit=max_length),
        )

    @classmethod
    def already_exists(cls, *, name: str) -> Self:
        return cls(
            code=UserCharactersErrorCode.ALREADY_EXISTS,
            context=UserCharactersErrorContext(name=name),
        )

    @classmethod
    def already_registered_by_other(cls, *, name: str, owner_user_id: int | str | None = None) -> Self:
        return cls(
            code=UserCharactersErrorCode.ALREADY_REGISTERED_BY_OTHER,
            context=UserCharactersErrorContext(
                name=name,
                user_id=str(owner_user_id) if owner_user_id is not None else None,
            ),
        )

    @classmethod
    def bot_target(cls, *, user_id: int | str, action: str = "add") -> Self:
        return cls(
            code=UserCharactersErrorCode.BOT_TARGET,
            context=UserCharactersErrorContext(user_id=str(user_id), action=action),
        )

    @classmethod
    def capacity_reached(
        cls,
        *,
        max_characters: int = USER_MAX_CHARACTERS,
        current_count: int | None = None,
    ) -> Self:
        return cls(
            code=UserCharactersErrorCode.CAPACITY_REACHED,
            context=UserCharactersErrorContext(limit=max_characters, current_count=current_count),
        )

    @classmethod
    def character_not_found(cls, *, name: str) -> Self:
        return cls(
            code=UserCharactersErrorCode.CHARACTER_NOT_FOUND,
            context=UserCharactersErrorContext(name=name),
        )

    @classmethod
    def character_not_registered(cls) -> Self:
        # Omit name and owner details so non-member registrations cannot leak across servers.
        return cls(
            code=UserCharactersErrorCode.CHARACTER_NOT_REGISTERED,
            context=UserCharactersErrorContext(),
        )

    @classmethod
    def member_not_found(cls, *, user_id: int | str, action: str = "list") -> Self:
        return cls(
            code=UserCharactersErrorCode.MEMBER_NOT_FOUND,
            context=UserCharactersErrorContext(user_id=str(user_id), action=action),
        )

    @classmethod
    def parse(
        cls,
        *,
        code: UserCharactersErrorCode,
        action: str,
        token: str | None = None,
    ) -> Self:
        if code not in _USER_CHARACTERS_PARSE_ERROR_CODES:
            raise ValueError(f"Unsupported user characters parse error code: {code!r}")
        return cls(
            code=code,
            context=UserCharactersErrorContext(action=action, token=token),
        )
