from dataclasses import dataclass
from enum import StrEnum
from typing import Self

from services.errors import ServiceError


class ConfigErrorCode(StrEnum):
    """Domain-specific error codes for server configuration."""

    SELF_LOCKOUT = "config_self_lockout"
    EMOJI_UNREADABLE = "config_emoji_unreadable"
    EMOJI_INVALID_FORMAT = "config_emoji_invalid_format"
    EMOJI_EXTERNAL = "config_emoji_external"
    SAME_FAME_EMOJI = "config_same_fame_emoji"
    DIVIDER_EVERYONE_ROLE = "config_divider_everyone_role"
    DIVIDER_BOT_MEMBER_MISSING = "config_divider_bot_member_missing"
    DIVIDER_ABOVE_BOT_ROLE = "config_divider_above_bot_role"
    SAVE_FAILED = "config_save_failed"


@dataclass(frozen=True, slots=True)
class ConfigErrorContext:
    """Structured metadata attached to server configuration errors."""

    raw_value: str | None = None
    is_shortcode: bool = False
    role_id: str | None = None
    bot_top_role_id: str | None = None
    bot_top_role_is_default: bool = False
    action: str | None = None
    is_db_error: bool = False


class ConfigError(ServiceError[ConfigErrorCode, ConfigErrorContext]):
    """Domain and validation exception for server configuration rejections and failures."""

    @classmethod
    def self_lockout(cls) -> Self:
        return cls(code=ConfigErrorCode.SELF_LOCKOUT, context=ConfigErrorContext())

    @classmethod
    def emoji_unreadable(cls) -> Self:
        return cls(code=ConfigErrorCode.EMOJI_UNREADABLE, context=ConfigErrorContext())

    @classmethod
    def emoji_invalid_format(cls, *, raw_value: str, is_shortcode: bool = False) -> Self:
        return cls(
            code=ConfigErrorCode.EMOJI_INVALID_FORMAT,
            context=ConfigErrorContext(raw_value=raw_value, is_shortcode=is_shortcode),
        )

    @classmethod
    def emoji_external(cls, *, raw_value: str) -> Self:
        return cls(
            code=ConfigErrorCode.EMOJI_EXTERNAL,
            context=ConfigErrorContext(raw_value=raw_value),
        )

    @classmethod
    def same_fame_emoji(cls) -> Self:
        return cls(code=ConfigErrorCode.SAME_FAME_EMOJI, context=ConfigErrorContext())

    @classmethod
    def divider_everyone_role(cls, *, role_id: str) -> Self:
        return cls(
            code=ConfigErrorCode.DIVIDER_EVERYONE_ROLE,
            context=ConfigErrorContext(role_id=role_id),
        )

    @classmethod
    def divider_bot_member_missing(cls, *, role_id: str) -> Self:
        return cls(
            code=ConfigErrorCode.DIVIDER_BOT_MEMBER_MISSING,
            context=ConfigErrorContext(role_id=role_id),
        )

    @classmethod
    def divider_above_bot_role(
        cls,
        *,
        role_id: str,
        bot_top_role_id: str,
        bot_top_role_is_default: bool = False,
    ) -> Self:
        return cls(
            code=ConfigErrorCode.DIVIDER_ABOVE_BOT_ROLE,
            context=ConfigErrorContext(
                role_id=role_id,
                bot_top_role_id=bot_top_role_id,
                bot_top_role_is_default=bot_top_role_is_default,
            ),
        )

    @classmethod
    def save_failed(cls, *, action: str, is_db_error: bool) -> Self:
        return cls(
            code=ConfigErrorCode.SAVE_FAILED,
            context=ConfigErrorContext(action=action, is_db_error=is_db_error),
        )
