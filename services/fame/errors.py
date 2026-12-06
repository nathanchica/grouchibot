from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Final, Literal, Self

from db.constants import FameSource
from services.errors import EMPTY_ERROR_CONTEXT, CommonErrorCode, EmptyErrorContext, ServiceError


class FameErrorCode(StrEnum):
    """Domain-specific error codes for the fame feature."""

    # Mention argument parsing
    PARSE_MISSING_TARGETS = "fame_parse_missing_targets"
    PARSE_TOO_MANY_TARGETS = "fame_parse_too_many_targets"
    PARSE_ROLE_TARGET = "fame_parse_role_target"
    PARSE_MASS_MENTION_TARGET = "fame_parse_mass_mention_target"
    PARSE_MISSING_CHECK_TARGET = "fame_parse_missing_check_target"
    PARSE_MULTIPLE_CHECK_TARGETS = "fame_parse_multiple_check_targets"
    PARSE_INVALID_CHECK_USAGE = "fame_parse_invalid_check_usage"
    PARSE_INVALID_BOARD_USAGE = "fame_parse_invalid_board_usage"

    # Domain & validation
    MEMBER_NOT_FOUND = "fame_member_not_found"
    MESSAGE_TOO_LONG = "fame_message_too_long"
    MESSAGE_CONTAINS_URL_OR_INVITE = "fame_message_contains_url_or_invite"
    SELF_FAME = "fame_self_fame"
    BOT_TARGET = "fame_bot_target"
    ALREADY_GAVE_BUTTON = "fame_already_gave_button"
    DUPLICATE_ACTION = "fame_duplicate_action"


_FAME_PARSE_ERROR_CODES: Final[frozenset[FameErrorCode]] = frozenset(
    {
        FameErrorCode.PARSE_MISSING_TARGETS,
        FameErrorCode.PARSE_TOO_MANY_TARGETS,
        FameErrorCode.PARSE_ROLE_TARGET,
        FameErrorCode.PARSE_MASS_MENTION_TARGET,
        FameErrorCode.PARSE_MISSING_CHECK_TARGET,
        FameErrorCode.PARSE_MULTIPLE_CHECK_TARGETS,
        FameErrorCode.PARSE_INVALID_CHECK_USAGE,
        FameErrorCode.PARSE_INVALID_BOARD_USAGE,
    }
)


@dataclass(frozen=True, slots=True)
class FameErrorContext:
    """Structured metadata attached to fame domain errors."""

    action: str | None = None
    user_id: int | None = None
    max_targets: int | None = None
    max_length: int | None = None
    is_system: bool = False
    source: FameSource | None = None
    target_ids: tuple[str, ...] = ()


FameCode = FameErrorCode | Literal[CommonErrorCode.GUILD_ONLY]
FameContext = FameErrorContext | EmptyErrorContext


class FameError(ServiceError[FameCode, FameContext]):
    """Domain and validation exception for expected fame rule rejections."""

    @classmethod
    def guild_only(cls) -> Self:
        return cls(code=CommonErrorCode.GUILD_ONLY, context=EMPTY_ERROR_CONTEXT)

    @classmethod
    def parse(
        cls,
        *,
        code: FameErrorCode,
        action: str = "raise",
        max_targets: int | None = None,
    ) -> Self:
        if code not in _FAME_PARSE_ERROR_CODES:
            raise ValueError(f"Unsupported fame parse error code: {code!r}")
        if code is FameErrorCode.PARSE_TOO_MANY_TARGETS and max_targets is None:
            raise ValueError("max_targets is required for PARSE_TOO_MANY_TARGETS")
        return cls(
            code=code,
            context=FameErrorContext(action=action, max_targets=max_targets),
        )

    @classmethod
    def member_not_found(cls, *, user_id: int) -> Self:
        return cls(
            code=FameErrorCode.MEMBER_NOT_FOUND,
            context=FameErrorContext(user_id=user_id),
        )

    @classmethod
    def message_too_long(cls, *, max_length: int) -> Self:
        return cls(
            code=FameErrorCode.MESSAGE_TOO_LONG,
            context=FameErrorContext(max_length=max_length),
        )

    @classmethod
    def message_contains_url_or_invite(cls) -> Self:
        return cls(
            code=FameErrorCode.MESSAGE_CONTAINS_URL_OR_INVITE,
            context=FameErrorContext(),
        )

    @classmethod
    def self_fame(cls, *, action: str) -> Self:
        return cls(
            code=FameErrorCode.SELF_FAME,
            context=FameErrorContext(action=action),
        )

    @classmethod
    def bot_target(cls, *, action: str, is_system: bool = False) -> Self:
        return cls(
            code=FameErrorCode.BOT_TARGET,
            context=FameErrorContext(action=action, is_system=is_system),
        )

    @classmethod
    def already_gave_button(cls) -> Self:
        return cls(
            code=FameErrorCode.ALREADY_GAVE_BUTTON,
            context=FameErrorContext(),
        )

    @classmethod
    def duplicate_action(cls, *, source: FameSource, target_ids: Sequence[str]) -> Self:
        return cls(
            code=FameErrorCode.DUPLICATE_ACTION,
            context=FameErrorContext(source=source, target_ids=tuple(target_ids)),
        )
