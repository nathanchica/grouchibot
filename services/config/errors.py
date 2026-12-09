from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from typing import Literal, Self

from services.errors import ServiceError


class ConfigErrorCode(StrEnum):
    """Domain-specific error codes for server configuration."""

    SELF_LOCKOUT = "config_self_lockout"
    ADMIN_BLOCKED_ROLE_OVERLAP = "config_admin_blocked_role_overlap"
    BLOCKED_EVERYONE_ROLE = "config_blocked_everyone_role"
    BLOCKED_SELF_ROLE = "config_blocked_self_role"
    BLOCKED_PARTY_ROLE = "config_blocked_party_role"
    EMOJI_UNREADABLE = "config_emoji_unreadable"
    EMOJI_INVALID_FORMAT = "config_emoji_invalid_format"
    EMOJI_EXTERNAL = "config_emoji_external"
    SAME_FAME_EMOJI = "config_same_fame_emoji"
    DIVIDER_EVERYONE_ROLE = "config_divider_everyone_role"
    DIVIDER_BOT_MEMBER_MISSING = "config_divider_bot_member_missing"
    DIVIDER_ABOVE_BOT_ROLE = "config_divider_above_bot_role"


@dataclass(frozen=True, slots=True)
class ConfigErrorContext:
    """Structured metadata attached to server configuration errors."""

    raw_value: str | None = None
    is_shortcode: bool = False
    role_id: str | None = None
    role_ids: tuple[str, ...] = ()
    overlap_target: Literal["admin", "blocked"] | None = None
    bot_top_role_id: str | None = None
    bot_top_role_is_default: bool = False


class ConfigError(ServiceError[ConfigErrorCode, ConfigErrorContext]):
    """Domain and validation exception for expected server configuration rejections."""

    @classmethod
    def self_lockout(cls) -> Self:
        return cls(code=ConfigErrorCode.SELF_LOCKOUT, context=ConfigErrorContext())

    @classmethod
    def admin_blocked_role_overlap(
        cls,
        *,
        role_ids: Iterable[int | str],
        overlap_target: Literal["admin", "blocked"],
    ) -> Self:
        return cls(
            code=ConfigErrorCode.ADMIN_BLOCKED_ROLE_OVERLAP,
            context=ConfigErrorContext(
                role_ids=tuple(str(rid) for rid in role_ids),
                overlap_target=overlap_target,
            ),
        )

    @classmethod
    def blocked_everyone_role(cls, *, role_id: int | str) -> Self:
        return cls(
            code=ConfigErrorCode.BLOCKED_EVERYONE_ROLE,
            context=ConfigErrorContext(role_id=str(role_id)),
        )

    @classmethod
    def blocked_self_role(cls, *, role_ids: Iterable[int | str]) -> Self:
        return cls(
            code=ConfigErrorCode.BLOCKED_SELF_ROLE,
            context=ConfigErrorContext(role_ids=tuple(str(rid) for rid in role_ids)),
        )

    @classmethod
    def blocked_party_role(cls, *, role_ids: Iterable[int | str]) -> Self:
        return cls(
            code=ConfigErrorCode.BLOCKED_PARTY_ROLE,
            context=ConfigErrorContext(role_ids=tuple(str(rid) for rid in role_ids)),
        )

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
    def divider_everyone_role(cls, *, role_id: int | str) -> Self:
        return cls(
            code=ConfigErrorCode.DIVIDER_EVERYONE_ROLE,
            context=ConfigErrorContext(role_id=str(role_id)),
        )

    @classmethod
    def divider_bot_member_missing(cls, *, role_id: int | str) -> Self:
        return cls(
            code=ConfigErrorCode.DIVIDER_BOT_MEMBER_MISSING,
            context=ConfigErrorContext(role_id=str(role_id)),
        )

    @classmethod
    def divider_above_bot_role(
        cls,
        *,
        role_id: int | str,
        bot_top_role_id: int | str,
        bot_top_role_is_default: bool = False,
    ) -> Self:
        return cls(
            code=ConfigErrorCode.DIVIDER_ABOVE_BOT_ROLE,
            context=ConfigErrorContext(
                role_id=str(role_id),
                bot_top_role_id=str(bot_top_role_id),
                bot_top_role_is_default=bot_top_role_is_default,
            ),
        )
