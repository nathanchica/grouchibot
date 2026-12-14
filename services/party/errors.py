from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Final, Literal, Self

from data.party.constants import (
    MAX_TEMP_PARTY_SECONDS,
    MIN_TEMP_PARTY_SECONDS,
    PARTY_ALIAS_MAX_LENGTH,
    PARTY_BIO_MAX_LENGTH,
    PARTY_DESCRIPTION_MAX_LENGTH,
    PARTY_MAX_LEADERS,
    PARTY_MAX_MEMBERS,
    PARTY_NAME_MAX_LENGTH,
)
from services.errors import EMPTY_ERROR_CONTEXT, CommonErrorCode, EmptyErrorContext, ServiceError
from utils.duration import DurationErrorCode, DurationErrorContext


class PartyErrorCode(StrEnum):
    """Domain-specific error codes for the party feature."""

    # Validation
    NAME_MISSING = "party_name_missing"
    NAME_TOO_LONG = "party_name_too_long"
    ALIAS_MISSING = "party_alias_missing"
    ALIAS_INVALID_FORMAT = "party_alias_invalid_format"
    ALIAS_RESERVED = "party_alias_reserved"
    DESCRIPTION_TOO_LONG = "party_description_too_long"
    BIO_TOO_LONG = "party_bio_too_long"
    CHANNEL_INVALID_TYPE = "party_channel_invalid_type"

    # Mention argument parsing
    PARSE_MISSING_ALIAS = "party_parse_missing_alias"
    PARSE_ALIAS_FIRST_USAGE = "party_parse_alias_first_usage"
    PARSE_UNEXPECTED_ARGS = "party_parse_unexpected_args"
    PARSE_UNKNOWN_ACTION = "party_parse_unknown_action"
    PARSE_MISSING_TARGETS = "party_parse_missing_targets"
    PARSE_MULTIPLE_TARGETS = "party_parse_multiple_targets"
    PARSE_TOO_MANY_TARGETS = "party_parse_too_many_targets"
    PARSE_ROLE_TARGET = "party_parse_role_target"
    PARSE_MASS_MENTION_TARGET = "party_parse_mass_mention_target"
    PARSE_INVALID_TARGET_USAGE = "party_parse_invalid_target_usage"

    # Not found
    PARTY_NOT_FOUND = "party_not_found"
    MEMBER_NOT_FOUND = "party_member_not_found"

    # Authorization
    PERMISSION_DENIED = "party_permission_denied"
    PRIVATE_JOIN = "party_private_join"

    # Conflict
    ALREADY_EXISTS = "party_already_exists"
    ALREADY_MEMBER = "party_already_member"
    CAPACITY_REACHED = "party_capacity_reached"
    LEADER_CAPACITY_REACHED = "party_leader_capacity_reached"
    CHANNEL_ALREADY_ATTACHED = "party_channel_already_attached"

    # Domain rules
    BOT_TARGET = "party_bot_target"
    NOT_MEMBER = "party_not_member"
    TARGET_NOT_MEMBER = "party_target_not_member"
    SAME_PARTY = "party_same_party"
    ROTATION_PARTY = "party_rotation_party"


_PARTY_PARSE_ERROR_CODES: Final[frozenset[PartyErrorCode]] = frozenset(
    {
        PartyErrorCode.PARSE_MISSING_ALIAS,
        PartyErrorCode.PARSE_ALIAS_FIRST_USAGE,
        PartyErrorCode.PARSE_UNEXPECTED_ARGS,
        PartyErrorCode.PARSE_UNKNOWN_ACTION,
        PartyErrorCode.PARSE_MISSING_TARGETS,
        PartyErrorCode.PARSE_MULTIPLE_TARGETS,
        PartyErrorCode.PARSE_TOO_MANY_TARGETS,
        PartyErrorCode.PARSE_ROLE_TARGET,
        PartyErrorCode.PARSE_MASS_MENTION_TARGET,
        PartyErrorCode.PARSE_INVALID_TARGET_USAGE,
    }
)


@dataclass(frozen=True, slots=True)
class PartyErrorContext:
    """Structured metadata attached to party domain errors."""

    alias: str | None = None
    party_id: str | None = None
    action: str | None = None
    user_ids: tuple[str, ...] = ()
    token: str | None = None
    limit: int | None = None
    current_count: int | None = None
    requested_count: int | None = None
    channel_id: str | None = None
    conflict_alias: str | None = None
    is_leaderless: bool = False
    is_system: bool = False

    @property
    def user_id(self) -> str | None:
        """Returns the first target user ID, or None if empty."""
        return self.user_ids[0] if self.user_ids else None


PartyCode = PartyErrorCode | DurationErrorCode | Literal[CommonErrorCode.GUILD_ONLY]
PartyContext = PartyErrorContext | DurationErrorContext | EmptyErrorContext


class PartyError(ServiceError[PartyCode, PartyContext]):
    """Domain, validation, and permission exception for the party feature."""

    @classmethod
    def guild_only(cls) -> Self:
        return cls(code=CommonErrorCode.GUILD_ONLY, context=EMPTY_ERROR_CONTEXT)

    @classmethod
    def duration(
        cls,
        *,
        code: DurationErrorCode,
        raw_value: str | None = None,
        min_seconds: int | None = MIN_TEMP_PARTY_SECONDS,
        max_seconds: int | None = MAX_TEMP_PARTY_SECONDS,
    ) -> Self:
        return cls(
            code=code,
            context=DurationErrorContext(
                raw_value=raw_value,
                min_seconds=min_seconds,
                max_seconds=max_seconds,
            ),
        )

    @classmethod
    def name_missing(cls) -> Self:
        return cls(code=PartyErrorCode.NAME_MISSING, context=PartyErrorContext())

    @classmethod
    def name_too_long(cls, *, max_length: int = PARTY_NAME_MAX_LENGTH) -> Self:
        return cls(code=PartyErrorCode.NAME_TOO_LONG, context=PartyErrorContext(limit=max_length))

    @classmethod
    def alias_missing(cls, *, max_length: int = PARTY_ALIAS_MAX_LENGTH) -> Self:
        return cls(code=PartyErrorCode.ALIAS_MISSING, context=PartyErrorContext(limit=max_length))

    @classmethod
    def alias_invalid_format(cls, *, alias: str, max_length: int = PARTY_ALIAS_MAX_LENGTH) -> Self:
        return cls(
            code=PartyErrorCode.ALIAS_INVALID_FORMAT,
            context=PartyErrorContext(alias=alias, limit=max_length),
        )

    @classmethod
    def alias_reserved(cls, *, alias: str) -> Self:
        return cls(
            code=PartyErrorCode.ALIAS_RESERVED,
            context=PartyErrorContext(alias=alias),
        )

    @classmethod
    def description_too_long(cls, *, max_length: int = PARTY_DESCRIPTION_MAX_LENGTH) -> Self:
        return cls(code=PartyErrorCode.DESCRIPTION_TOO_LONG, context=PartyErrorContext(limit=max_length))

    @classmethod
    def bio_too_long(cls, *, max_length: int = PARTY_BIO_MAX_LENGTH) -> Self:
        return cls(code=PartyErrorCode.BIO_TOO_LONG, context=PartyErrorContext(limit=max_length))

    @classmethod
    def parse(
        cls,
        *,
        code: PartyErrorCode,
        action: str,
        alias: str | None = None,
        token: str | None = None,
        max_targets: int | None = None,
    ) -> Self:
        if code not in _PARTY_PARSE_ERROR_CODES:
            raise ValueError(f"Unsupported party parse error code: {code!r}")
        return cls(
            code=code,
            context=PartyErrorContext(
                action=action,
                alias=alias,
                token=token,
                limit=max_targets,
            ),
        )

    @classmethod
    def not_found(cls, *, alias: str | None = None, party_id: str | None = None) -> Self:
        if alias is None and party_id is None:
            raise ValueError("Either alias or party_id must be provided")
        return cls(
            code=PartyErrorCode.PARTY_NOT_FOUND,
            context=PartyErrorContext(alias=alias, party_id=party_id),
        )

    @classmethod
    def member_not_found(cls, *, user_id: int | str) -> Self:
        return cls(
            code=PartyErrorCode.MEMBER_NOT_FOUND,
            context=PartyErrorContext(user_ids=(str(user_id),)),
        )

    @classmethod
    def permission_denied(
        cls,
        *,
        action: str,
        alias: str | None = None,
        is_leaderless: bool = False,
    ) -> Self:
        return cls(
            code=PartyErrorCode.PERMISSION_DENIED,
            context=PartyErrorContext(
                action=action,
                alias=alias,
                is_leaderless=is_leaderless,
            ),
        )

    @classmethod
    def private_join(cls, *, alias: str) -> Self:
        return cls(code=PartyErrorCode.PRIVATE_JOIN, context=PartyErrorContext(alias=alias))

    @classmethod
    def already_exists(cls, *, alias: str) -> Self:
        return cls(code=PartyErrorCode.ALREADY_EXISTS, context=PartyErrorContext(alias=alias))

    @classmethod
    def already_member(cls, *, alias: str, user_id: int | str) -> Self:
        return cls(
            code=PartyErrorCode.ALREADY_MEMBER,
            context=PartyErrorContext(alias=alias, user_ids=(str(user_id),)),
        )

    @classmethod
    def not_member(cls, *, alias: str, user_id: int | str, action: str) -> Self:
        return cls(
            code=PartyErrorCode.NOT_MEMBER,
            context=PartyErrorContext(alias=alias, user_ids=(str(user_id),), action=action),
        )

    @classmethod
    def target_not_member(
        cls,
        *,
        alias: str,
        action: str,
        user_ids: Sequence[int | str],
    ) -> Self:
        resolved_ids = tuple(dict.fromkeys(str(uid) for uid in user_ids))
        if not resolved_ids:
            raise ValueError("user_ids must contain at least one user ID")
        return cls(
            code=PartyErrorCode.TARGET_NOT_MEMBER,
            context=PartyErrorContext(alias=alias, action=action, user_ids=resolved_ids),
        )

    @classmethod
    def bot_target(
        cls,
        *,
        action: str,
        user: object | None = None,
        is_system: bool | None = None,
    ) -> Self:
        resolved_is_system = (
            is_system
            if is_system is not None
            else (getattr(user, "system", False) is True and getattr(user, "bot", False) is not True)
        )
        return cls(
            code=PartyErrorCode.BOT_TARGET,
            context=PartyErrorContext(action=action, is_system=resolved_is_system),
        )

    @classmethod
    def same_party(cls, *, alias: str | None = None) -> Self:
        return cls(code=PartyErrorCode.SAME_PARTY, context=PartyErrorContext(alias=alias))

    @classmethod
    def rotation_party(
        cls,
        *,
        alias: str,
        action: str | None = None,
        channel_id: int | str | None = None,
    ) -> Self:
        """Builds an error when a `/party` command targets a rotation instead of a standard party."""
        return cls(
            code=PartyErrorCode.ROTATION_PARTY,
            context=PartyErrorContext(
                alias=alias,
                action=action,
                channel_id=str(channel_id) if channel_id is not None else None,
            ),
        )

    @classmethod
    def capacity_reached(
        cls,
        *,
        alias: str | None = None,
        max_members: int = PARTY_MAX_MEMBERS,
        current_count: int | None = None,
        requested_count: int | None = None,
    ) -> Self:
        return cls(
            code=PartyErrorCode.CAPACITY_REACHED,
            context=PartyErrorContext(
                alias=alias,
                limit=max_members,
                current_count=current_count,
                requested_count=requested_count,
            ),
        )

    @classmethod
    def leader_capacity_reached(
        cls,
        *,
        max_leaders: int = PARTY_MAX_LEADERS,
        current_count: int | None = None,
        requested_count: int | None = None,
    ) -> Self:
        return cls(
            code=PartyErrorCode.LEADER_CAPACITY_REACHED,
            context=PartyErrorContext(
                limit=max_leaders,
                current_count=current_count,
                requested_count=requested_count,
            ),
        )

    @classmethod
    def channel_invalid_type(cls, *, channel_id: int | str | None = None) -> Self:
        """Builds an error when a selected channel is missing, from another server, or not text/thread."""
        return cls(
            code=PartyErrorCode.CHANNEL_INVALID_TYPE,
            context=PartyErrorContext(channel_id=str(channel_id) if channel_id is not None else None),
        )

    @classmethod
    def channel_already_attached(
        cls,
        *,
        channel_id: int | str,
        conflict_alias: str | None = None,
    ) -> Self:
        """Builds an error when another party in the same server already owns the channel."""
        return cls(
            code=PartyErrorCode.CHANNEL_ALREADY_ATTACHED,
            context=PartyErrorContext(
                channel_id=str(channel_id),
                conflict_alias=conflict_alias,
            ),
        )
