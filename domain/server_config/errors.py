"""Domain error types and codes for server configuration."""

from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from typing import Literal, Self

from domain.errors import DomainError


class ServerConfigErrorCode(StrEnum):
    """Domain-specific error codes for server configuration."""

    SELF_LOCKOUT = "server_config_self_lockout"
    ADMIN_BLOCKED_ROLE_OVERLAP = "server_config_admin_blocked_role_overlap"
    BLOCKED_EVERYONE_ROLE = "server_config_blocked_everyone_role"
    BLOCKED_SELF_ROLE = "server_config_blocked_self_role"
    BLOCKED_PARTY_ROLE = "server_config_blocked_party_role"
    EMOJI_UNREADABLE = "server_config_emoji_unreadable"
    EMOJI_INVALID_FORMAT = "server_config_emoji_invalid_format"
    EMOJI_EXTERNAL = "server_config_emoji_external"
    SAME_FAME_EMOJI = "server_config_same_fame_emoji"
    DIVIDER_EVERYONE_ROLE = "server_config_divider_everyone_role"
    DIVIDER_BOT_MEMBER_MISSING = "server_config_divider_bot_member_missing"
    DIVIDER_ABOVE_BOT_ROLE = "server_config_divider_above_bot_role"
    DAILY_LEVELUP_CHANNEL_INVALID = "server_config_daily_levelup_channel_invalid"
    DAILY_LEVELUP_MESSAGE_TOO_LONG = "server_config_daily_levelup_message_too_long"
    DAILY_LEVELUP_TOO_MANY_ROLES = "server_config_daily_levelup_too_many_roles"
    GUILD_ROSTER_WATCH_DISABLED = "server_config_guild_roster_watch_disabled"
    GUILD_ROSTER_WATCH_CHANNEL_INVALID = "server_config_guild_roster_watch_channel_invalid"
    GUILD_ROSTER_WATCH_GUILD_NAME_MISSING = "server_config_guild_roster_watch_guild_name_missing"
    GUILD_ROSTER_WATCH_GUILD_NAME_TOO_LONG = "server_config_guild_roster_watch_guild_name_too_long"
    GUILD_ROSTER_WATCH_GUILD_NAME_INVALID = "server_config_guild_roster_watch_guild_name_invalid"
    GUILD_ROSTER_WATCH_GUILD_ALREADY_REGISTERED = "server_config_guild_roster_watch_guild_already_registered"
    GUILD_ROSTER_WATCH_TOO_MANY_GUILDS = "server_config_guild_roster_watch_too_many_guilds"


@dataclass(frozen=True, slots=True)
class ServerConfigErrorContext:
    """Structured metadata attached to server configuration errors."""

    raw_value: str | None = None
    is_shortcode: bool = False
    role_id: str | None = None
    role_ids: tuple[str, ...] = ()
    overlap_target: Literal["admin", "blocked"] | None = None
    bot_top_role_id: str | None = None
    bot_top_role_is_default: bool = False
    channel_id: str | None = None
    max_length: int | None = None
    max_roles: int | None = None
    guild_name: str | None = None
    max_guilds: int | None = None


class ServerConfigError(DomainError[ServerConfigErrorCode, ServerConfigErrorContext]):
    """Domain and validation exception for expected server configuration rejections."""

    @classmethod
    def self_lockout(cls) -> Self:
        return cls(code=ServerConfigErrorCode.SELF_LOCKOUT, context=ServerConfigErrorContext())

    @classmethod
    def admin_blocked_role_overlap(
        cls,
        *,
        role_ids: Iterable[int | str],
        overlap_target: Literal["admin", "blocked"],
    ) -> Self:
        return cls(
            code=ServerConfigErrorCode.ADMIN_BLOCKED_ROLE_OVERLAP,
            context=ServerConfigErrorContext(
                role_ids=tuple(str(rid) for rid in role_ids),
                overlap_target=overlap_target,
            ),
        )

    @classmethod
    def blocked_everyone_role(cls, *, role_id: int | str) -> Self:
        return cls(
            code=ServerConfigErrorCode.BLOCKED_EVERYONE_ROLE,
            context=ServerConfigErrorContext(role_id=str(role_id)),
        )

    @classmethod
    def blocked_self_role(cls, *, role_ids: Iterable[int | str]) -> Self:
        return cls(
            code=ServerConfigErrorCode.BLOCKED_SELF_ROLE,
            context=ServerConfigErrorContext(role_ids=tuple(str(rid) for rid in role_ids)),
        )

    @classmethod
    def blocked_party_role(cls, *, role_ids: Iterable[int | str]) -> Self:
        return cls(
            code=ServerConfigErrorCode.BLOCKED_PARTY_ROLE,
            context=ServerConfigErrorContext(role_ids=tuple(str(rid) for rid in role_ids)),
        )

    @classmethod
    def emoji_unreadable(cls) -> Self:
        return cls(code=ServerConfigErrorCode.EMOJI_UNREADABLE, context=ServerConfigErrorContext())

    @classmethod
    def emoji_invalid_format(cls, *, raw_value: str, is_shortcode: bool = False) -> Self:
        return cls(
            code=ServerConfigErrorCode.EMOJI_INVALID_FORMAT,
            context=ServerConfigErrorContext(raw_value=raw_value, is_shortcode=is_shortcode),
        )

    @classmethod
    def emoji_external(cls, *, raw_value: str) -> Self:
        return cls(
            code=ServerConfigErrorCode.EMOJI_EXTERNAL,
            context=ServerConfigErrorContext(raw_value=raw_value),
        )

    @classmethod
    def same_fame_emoji(cls) -> Self:
        return cls(code=ServerConfigErrorCode.SAME_FAME_EMOJI, context=ServerConfigErrorContext())

    @classmethod
    def divider_everyone_role(cls, *, role_id: int | str) -> Self:
        return cls(
            code=ServerConfigErrorCode.DIVIDER_EVERYONE_ROLE,
            context=ServerConfigErrorContext(role_id=str(role_id)),
        )

    @classmethod
    def divider_bot_member_missing(cls, *, role_id: int | str) -> Self:
        return cls(
            code=ServerConfigErrorCode.DIVIDER_BOT_MEMBER_MISSING,
            context=ServerConfigErrorContext(role_id=str(role_id)),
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
            code=ServerConfigErrorCode.DIVIDER_ABOVE_BOT_ROLE,
            context=ServerConfigErrorContext(
                role_id=str(role_id),
                bot_top_role_id=str(bot_top_role_id),
                bot_top_role_is_default=bot_top_role_is_default,
            ),
        )

    @classmethod
    def daily_levelup_channel_invalid(cls, *, channel_id: int | str | None = None) -> Self:
        return cls(
            code=ServerConfigErrorCode.DAILY_LEVELUP_CHANNEL_INVALID,
            context=ServerConfigErrorContext(
                channel_id=str(channel_id) if channel_id is not None else None,
            ),
        )

    @classmethod
    def daily_levelup_message_too_long(cls, *, max_length: int) -> Self:
        return cls(
            code=ServerConfigErrorCode.DAILY_LEVELUP_MESSAGE_TOO_LONG,
            context=ServerConfigErrorContext(max_length=max_length),
        )

    @classmethod
    def daily_levelup_too_many_roles(cls, *, max_roles: int) -> Self:
        return cls(
            code=ServerConfigErrorCode.DAILY_LEVELUP_TOO_MANY_ROLES,
            context=ServerConfigErrorContext(max_roles=max_roles),
        )

    @classmethod
    def guild_roster_watch_disabled(cls) -> Self:
        return cls(
            code=ServerConfigErrorCode.GUILD_ROSTER_WATCH_DISABLED,
            context=ServerConfigErrorContext(),
        )

    @classmethod
    def guild_roster_watch_channel_invalid(cls, *, channel_id: int | str | None = None) -> Self:
        return cls(
            code=ServerConfigErrorCode.GUILD_ROSTER_WATCH_CHANNEL_INVALID,
            context=ServerConfigErrorContext(
                channel_id=str(channel_id) if channel_id is not None else None,
            ),
        )

    @classmethod
    def guild_roster_watch_guild_name_missing(cls) -> Self:
        return cls(
            code=ServerConfigErrorCode.GUILD_ROSTER_WATCH_GUILD_NAME_MISSING,
            context=ServerConfigErrorContext(),
        )

    @classmethod
    def guild_roster_watch_guild_name_too_long(cls, *, max_length: int) -> Self:
        return cls(
            code=ServerConfigErrorCode.GUILD_ROSTER_WATCH_GUILD_NAME_TOO_LONG,
            context=ServerConfigErrorContext(max_length=max_length),
        )

    @classmethod
    def guild_roster_watch_guild_name_invalid(cls, *, raw_value: str | None = None) -> Self:
        return cls(
            code=ServerConfigErrorCode.GUILD_ROSTER_WATCH_GUILD_NAME_INVALID,
            context=ServerConfigErrorContext(raw_value=raw_value),
        )

    @classmethod
    def guild_roster_watch_guild_already_registered(cls, *, guild_name: str) -> Self:
        return cls(
            code=ServerConfigErrorCode.GUILD_ROSTER_WATCH_GUILD_ALREADY_REGISTERED,
            context=ServerConfigErrorContext(guild_name=guild_name),
        )

    @classmethod
    def guild_roster_watch_too_many_guilds(cls, *, max_guilds: int) -> Self:
        return cls(
            code=ServerConfigErrorCode.GUILD_ROSTER_WATCH_TOO_MANY_GUILDS,
            context=ServerConfigErrorContext(max_guilds=max_guilds),
        )
