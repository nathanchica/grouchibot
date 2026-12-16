from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Literal, Self

from data.party.constants import (
    PARTY_ALIAS_MAX_LENGTH,
    PARTY_DESCRIPTION_MAX_LENGTH,
    PARTY_MAX_LEADERS,
    PARTY_MAX_MEMBERS,
    PARTY_NAME_MAX_LENGTH,
    PartyKind,
)
from data.rotation.constants import (
    MAX_ROTATION_TEAMS,
    MAX_SLOT_PRIORITIES,
    MAX_TEAM_SLOTS,
    ROTATION_SLOT_NAME_MAX_LENGTH,
    ROTATION_TEAM_NAME_MAX_LENGTH,
)
from services.errors import EMPTY_ERROR_CONTEXT, CommonErrorCode, EmptyErrorContext, ServiceError
from services.rotation.types import RotationPrerequisiteFailure


class RotationErrorCode(StrEnum):
    """Domain-specific error codes for the rotation feature."""

    # Validation
    NAME_MISSING = "rotation_name_missing"
    NAME_TOO_LONG = "rotation_name_too_long"
    ALIAS_MISSING = "rotation_alias_missing"
    ALIAS_INVALID_FORMAT = "rotation_alias_invalid_format"
    ALIAS_RESERVED = "rotation_alias_reserved"
    DESCRIPTION_TOO_LONG = "rotation_description_too_long"
    TEAM_NAME_MISSING = "rotation_team_name_missing"
    TEAM_NAME_TOO_LONG = "rotation_team_name_too_long"
    SLOT_NAME_MISSING = "rotation_slot_name_missing"
    SLOT_NAME_TOO_LONG = "rotation_slot_name_too_long"

    # Channel / thread
    CHANNEL_INVALID_TYPE = "rotation_channel_invalid_type"
    CHANNEL_NOT_FOUND = "rotation_channel_not_found"
    CHANNEL_LOCKED = "rotation_channel_locked"
    CHANNEL_MISSING_PERMISSIONS = "rotation_channel_missing_permissions"
    CHANNEL_ALREADY_BOUND = "rotation_channel_already_bound"
    CHANNEL_NOT_BOUND = "rotation_channel_not_bound"

    # Lookup
    ROTATION_NOT_FOUND = "rotation_not_found"
    MEMBER_NOT_FOUND = "rotation_member_not_found"
    TEAM_NOT_FOUND = "rotation_team_not_found"
    SLOT_NOT_FOUND = "rotation_slot_not_found"
    SLOT_AMBIGUOUS = "rotation_slot_ambiguous"
    SLOT_TEAM_MISMATCH = "rotation_slot_team_mismatch"
    NO_TEAMS_CONFIGURED = "rotation_no_teams_configured"
    TEAM_REQUIRED_MULTI_TEAM = "rotation_team_required_multi_team"

    # Authorization
    PERMISSION_DENIED = "rotation_permission_denied"
    PRIVATE_JOIN = "rotation_private_join"

    # Conflict / capacity
    ALREADY_EXISTS = "rotation_already_exists"
    ALREADY_MEMBER = "rotation_already_member"
    CAPACITY_REACHED = "rotation_capacity_reached"
    LEADER_CAPACITY_REACHED = "rotation_leader_capacity_reached"
    TEAM_ALREADY_EXISTS = "rotation_team_already_exists"
    TEAM_CAPACITY_REACHED = "rotation_team_capacity_reached"
    SLOT_ALREADY_EXISTS = "rotation_slot_already_exists"
    SLOT_CAPACITY_REACHED = "rotation_slot_capacity_reached"
    PRIORITY_CAPACITY_REACHED = "rotation_priority_capacity_reached"

    # Domain rules
    BOT_TARGET = "rotation_bot_target"
    NOT_MEMBER = "rotation_not_member"
    TARGET_NOT_MEMBER = "rotation_target_not_member"
    PREREQUISITES_NOT_MET = "rotation_prerequisites_not_met"
    LAST_SLOTTED_TEAM_RUNNING = "rotation_last_slotted_team_running"
    LAST_SLOT_RUNNING = "rotation_last_slot_running"
    PRIORITY_NOT_ROSTER_MEMBER = "rotation_priority_not_roster_member"

    # Lifecycle
    ALREADY_RUNNING = "rotation_already_running"
    ALREADY_STOPPED = "rotation_already_stopped"
    NO_SLOTS_CONFIGURED = "rotation_no_slots_configured"


@dataclass(frozen=True, slots=True)
class RotationErrorContext:
    """Structured metadata attached to rotation domain errors."""

    alias: str | None = None
    rotation_id: str | None = None
    action: str | None = None
    user_ids: tuple[str, ...] = ()
    limit: int | None = None
    current_count: int | None = None
    requested_count: int | None = None
    channel_id: str | None = None
    conflict_alias: str | None = None
    conflict_party_kind: PartyKind | None = None
    missing_permissions: tuple[str, ...] = ()
    missing_prerequisites: tuple[RotationPrerequisiteFailure, ...] = ()
    is_leaderless: bool = False
    is_system: bool = False
    team_name: str | None = None
    slot_name: str | None = None
    matching_team_names: tuple[str, ...] = ()
    available_team_names: tuple[str, ...] = ()

    @property
    def user_id(self) -> str | None:
        """Returns the first target user ID, or None if empty."""
        return self.user_ids[0] if self.user_ids else None


RotationCode = RotationErrorCode | Literal[CommonErrorCode.GUILD_ONLY]
RotationContext = RotationErrorContext | EmptyErrorContext


class RotationError(ServiceError[RotationCode, RotationContext]):
    """Domain, validation, and permission exception for the rotation feature."""

    @classmethod
    def guild_only(cls) -> Self:
        return cls(code=CommonErrorCode.GUILD_ONLY, context=EMPTY_ERROR_CONTEXT)

    @classmethod
    def name_missing(cls) -> Self:
        return cls(code=RotationErrorCode.NAME_MISSING, context=RotationErrorContext())

    @classmethod
    def name_too_long(cls, *, max_length: int = PARTY_NAME_MAX_LENGTH) -> Self:
        return cls(code=RotationErrorCode.NAME_TOO_LONG, context=RotationErrorContext(limit=max_length))

    @classmethod
    def alias_missing(cls, *, max_length: int = PARTY_ALIAS_MAX_LENGTH) -> Self:
        return cls(code=RotationErrorCode.ALIAS_MISSING, context=RotationErrorContext(limit=max_length))

    @classmethod
    def alias_invalid_format(cls, *, alias: str, max_length: int = PARTY_ALIAS_MAX_LENGTH) -> Self:
        return cls(
            code=RotationErrorCode.ALIAS_INVALID_FORMAT,
            context=RotationErrorContext(alias=alias, limit=max_length),
        )

    @classmethod
    def alias_reserved(cls, *, alias: str) -> Self:
        return cls(code=RotationErrorCode.ALIAS_RESERVED, context=RotationErrorContext(alias=alias))

    @classmethod
    def description_too_long(cls, *, max_length: int = PARTY_DESCRIPTION_MAX_LENGTH) -> Self:
        return cls(code=RotationErrorCode.DESCRIPTION_TOO_LONG, context=RotationErrorContext(limit=max_length))

    @classmethod
    def channel_invalid_type(cls, *, channel_id: int | str | None = None) -> Self:
        """Builds an error when a selected channel is missing, from another server, or not text/thread."""
        return cls(
            code=RotationErrorCode.CHANNEL_INVALID_TYPE,
            context=RotationErrorContext(channel_id=str(channel_id) if channel_id is not None else None),
        )

    @classmethod
    def channel_not_found(cls, *, channel_id: int | str) -> Self:
        """Builds an error when a bound Discord channel or thread can no longer be found."""
        return cls(
            code=RotationErrorCode.CHANNEL_NOT_FOUND,
            context=RotationErrorContext(channel_id=str(channel_id)),
        )

    @classmethod
    def channel_locked(cls, *, channel_id: int | str) -> Self:
        """Builds an error when a target Discord thread is locked."""
        return cls(
            code=RotationErrorCode.CHANNEL_LOCKED,
            context=RotationErrorContext(channel_id=str(channel_id)),
        )

    @classmethod
    def channel_missing_permissions(
        cls,
        *,
        channel_id: int | str,
        missing_permissions: Sequence[str] = (),
    ) -> Self:
        """Builds an error when the bot lacks required view or send permissions in a channel/thread."""
        return cls(
            code=RotationErrorCode.CHANNEL_MISSING_PERMISSIONS,
            context=RotationErrorContext(
                channel_id=str(channel_id),
                missing_permissions=tuple(dict.fromkeys(missing_permissions)),
            ),
        )

    @classmethod
    def channel_already_bound(
        cls,
        *,
        channel_id: int | str,
        conflict_alias: str | None = None,
        conflict_party_kind: PartyKind | str | None = None,
    ) -> Self:
        """Builds an error when a channel is already bound to another rotation or standard party."""
        resolved_kind = (
            conflict_party_kind
            if isinstance(conflict_party_kind, PartyKind) or conflict_party_kind is None
            else PartyKind(conflict_party_kind)
        )
        return cls(
            code=RotationErrorCode.CHANNEL_ALREADY_BOUND,
            context=RotationErrorContext(
                channel_id=str(channel_id),
                conflict_alias=conflict_alias,
                conflict_party_kind=resolved_kind,
            ),
        )

    @classmethod
    def channel_not_bound(
        cls,
        *,
        channel_id: int | str | None = None,
        action: str | None = None,
    ) -> Self:
        """Builds an error when a channel-bound command is run in a channel with no rotation."""
        return cls(
            code=RotationErrorCode.CHANNEL_NOT_BOUND,
            context=RotationErrorContext(
                channel_id=str(channel_id) if channel_id is not None else None,
                action=action,
            ),
        )

    @classmethod
    def not_found(cls, *, alias: str | None = None, rotation_id: str | None = None) -> Self:
        """Builds an error when a rotation lookup by alias or UUID finds no matching record."""
        if alias is None and rotation_id is None:
            raise ValueError("Either alias or rotation_id must be provided")
        return cls(
            code=RotationErrorCode.ROTATION_NOT_FOUND,
            context=RotationErrorContext(alias=alias, rotation_id=rotation_id),
        )

    @classmethod
    def member_not_found(cls, *, user_id: int | str) -> Self:
        return cls(
            code=RotationErrorCode.MEMBER_NOT_FOUND,
            context=RotationErrorContext(user_ids=(str(user_id),)),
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
            code=RotationErrorCode.PERMISSION_DENIED,
            context=RotationErrorContext(
                action=action,
                alias=alias,
                is_leaderless=is_leaderless,
            ),
        )

    @classmethod
    def private_join(cls, *, alias: str) -> Self:
        return cls(code=RotationErrorCode.PRIVATE_JOIN, context=RotationErrorContext(alias=alias))

    @classmethod
    def already_exists(cls, *, alias: str) -> Self:
        return cls(code=RotationErrorCode.ALREADY_EXISTS, context=RotationErrorContext(alias=alias))

    @classmethod
    def already_member(cls, *, alias: str, user_id: int | str) -> Self:
        return cls(
            code=RotationErrorCode.ALREADY_MEMBER,
            context=RotationErrorContext(alias=alias, user_ids=(str(user_id),)),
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
            code=RotationErrorCode.CAPACITY_REACHED,
            context=RotationErrorContext(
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
            code=RotationErrorCode.LEADER_CAPACITY_REACHED,
            context=RotationErrorContext(
                limit=max_leaders,
                current_count=current_count,
                requested_count=requested_count,
            ),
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
            code=RotationErrorCode.BOT_TARGET,
            context=RotationErrorContext(action=action, is_system=resolved_is_system),
        )

    @classmethod
    def not_member(cls, *, alias: str, user_id: int | str, action: str) -> Self:
        return cls(
            code=RotationErrorCode.NOT_MEMBER,
            context=RotationErrorContext(alias=alias, user_ids=(str(user_id),), action=action),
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
            code=RotationErrorCode.TARGET_NOT_MEMBER,
            context=RotationErrorContext(alias=alias, action=action, user_ids=resolved_ids),
        )

    @classmethod
    def prerequisites_not_met(
        cls,
        *,
        alias: str,
        user_id: int | str,
        missing_prerequisites: Sequence[RotationPrerequisiteFailure],
    ) -> Self:
        resolved_failures = tuple(dict.fromkeys(missing_prerequisites))
        if not resolved_failures:
            raise ValueError("missing_prerequisites must contain at least one failure")
        return cls(
            code=RotationErrorCode.PREREQUISITES_NOT_MET,
            context=RotationErrorContext(
                alias=alias,
                user_ids=(str(user_id),),
                missing_prerequisites=resolved_failures,
            ),
        )

    @classmethod
    def team_name_missing(cls) -> Self:
        return cls(code=RotationErrorCode.TEAM_NAME_MISSING, context=RotationErrorContext())

    @classmethod
    def team_name_too_long(cls, *, max_length: int = ROTATION_TEAM_NAME_MAX_LENGTH) -> Self:
        return cls(code=RotationErrorCode.TEAM_NAME_TOO_LONG, context=RotationErrorContext(limit=max_length))

    @classmethod
    def slot_name_missing(cls) -> Self:
        return cls(code=RotationErrorCode.SLOT_NAME_MISSING, context=RotationErrorContext())

    @classmethod
    def slot_name_too_long(cls, *, max_length: int = ROTATION_SLOT_NAME_MAX_LENGTH) -> Self:
        return cls(code=RotationErrorCode.SLOT_NAME_TOO_LONG, context=RotationErrorContext(limit=max_length))

    @classmethod
    def team_not_found(cls, *, team_name: str | None = None, alias: str | None = None) -> Self:
        return cls(
            code=RotationErrorCode.TEAM_NOT_FOUND,
            context=RotationErrorContext(team_name=team_name, alias=alias),
        )

    @classmethod
    def slot_not_found(
        cls,
        *,
        slot_name: str | None = None,
        team_name: str | None = None,
        alias: str | None = None,
    ) -> Self:
        return cls(
            code=RotationErrorCode.SLOT_NOT_FOUND,
            context=RotationErrorContext(slot_name=slot_name, team_name=team_name, alias=alias),
        )

    @classmethod
    def slot_ambiguous(
        cls,
        *,
        slot_name: str,
        matching_team_names: Sequence[str],
        alias: str | None = None,
    ) -> Self:
        resolved_teams = tuple(dict.fromkeys(matching_team_names))
        if not resolved_teams:
            raise ValueError("matching_team_names must contain at least one team name")
        return cls(
            code=RotationErrorCode.SLOT_AMBIGUOUS,
            context=RotationErrorContext(
                slot_name=slot_name,
                matching_team_names=resolved_teams,
                alias=alias,
            ),
        )

    @classmethod
    def slot_team_mismatch(
        cls,
        *,
        slot_name: str | None = None,
        team_name: str | None = None,
        alias: str | None = None,
    ) -> Self:
        return cls(
            code=RotationErrorCode.SLOT_TEAM_MISMATCH,
            context=RotationErrorContext(slot_name=slot_name, team_name=team_name, alias=alias),
        )

    @classmethod
    def no_teams_configured(cls, *, alias: str | None = None) -> Self:
        return cls(
            code=RotationErrorCode.NO_TEAMS_CONFIGURED,
            context=RotationErrorContext(alias=alias),
        )

    @classmethod
    def team_required_multi_team(
        cls,
        *,
        available_team_names: Sequence[str] = (),
        alias: str | None = None,
    ) -> Self:
        return cls(
            code=RotationErrorCode.TEAM_REQUIRED_MULTI_TEAM,
            context=RotationErrorContext(
                available_team_names=tuple(dict.fromkeys(available_team_names)),
                alias=alias,
            ),
        )

    @classmethod
    def team_already_exists(cls, *, team_name: str, alias: str | None = None) -> Self:
        return cls(
            code=RotationErrorCode.TEAM_ALREADY_EXISTS,
            context=RotationErrorContext(team_name=team_name, alias=alias),
        )

    @classmethod
    def team_capacity_reached(
        cls,
        *,
        alias: str | None = None,
        max_teams: int = MAX_ROTATION_TEAMS,
        current_count: int | None = None,
    ) -> Self:
        return cls(
            code=RotationErrorCode.TEAM_CAPACITY_REACHED,
            context=RotationErrorContext(
                alias=alias,
                limit=max_teams,
                current_count=current_count,
            ),
        )

    @classmethod
    def slot_already_exists(
        cls,
        *,
        slot_name: str,
        team_name: str | None = None,
        alias: str | None = None,
    ) -> Self:
        return cls(
            code=RotationErrorCode.SLOT_ALREADY_EXISTS,
            context=RotationErrorContext(slot_name=slot_name, team_name=team_name, alias=alias),
        )

    @classmethod
    def slot_capacity_reached(
        cls,
        *,
        team_name: str | None = None,
        alias: str | None = None,
        max_slots: int = MAX_TEAM_SLOTS,
        current_count: int | None = None,
    ) -> Self:
        return cls(
            code=RotationErrorCode.SLOT_CAPACITY_REACHED,
            context=RotationErrorContext(
                team_name=team_name,
                alias=alias,
                limit=max_slots,
                current_count=current_count,
            ),
        )

    @classmethod
    def priority_capacity_reached(
        cls,
        *,
        slot_name: str | None = None,
        team_name: str | None = None,
        alias: str | None = None,
        max_priorities: int = MAX_SLOT_PRIORITIES,
        requested_count: int | None = None,
    ) -> Self:
        return cls(
            code=RotationErrorCode.PRIORITY_CAPACITY_REACHED,
            context=RotationErrorContext(
                slot_name=slot_name,
                team_name=team_name,
                alias=alias,
                limit=max_priorities,
                requested_count=requested_count,
            ),
        )

    @classmethod
    def last_slotted_team_running(
        cls,
        *,
        team_name: str | None = None,
        alias: str | None = None,
    ) -> Self:
        return cls(
            code=RotationErrorCode.LAST_SLOTTED_TEAM_RUNNING,
            context=RotationErrorContext(team_name=team_name, alias=alias),
        )

    @classmethod
    def last_slot_running(
        cls,
        *,
        slot_name: str | None = None,
        team_name: str | None = None,
        alias: str | None = None,
    ) -> Self:
        return cls(
            code=RotationErrorCode.LAST_SLOT_RUNNING,
            context=RotationErrorContext(slot_name=slot_name, team_name=team_name, alias=alias),
        )

    @classmethod
    def priority_not_roster_member(
        cls,
        *,
        user_ids: Sequence[int | str],
        slot_name: str | None = None,
        team_name: str | None = None,
        alias: str | None = None,
    ) -> Self:
        resolved_ids = tuple(dict.fromkeys(str(uid) for uid in user_ids))
        if not resolved_ids:
            raise ValueError("user_ids must contain at least one user ID")
        return cls(
            code=RotationErrorCode.PRIORITY_NOT_ROSTER_MEMBER,
            context=RotationErrorContext(
                user_ids=resolved_ids,
                slot_name=slot_name,
                team_name=team_name,
                alias=alias,
            ),
        )

    @classmethod
    def already_running(cls, *, alias: str | None = None) -> Self:
        """Builds an error when starting a rotation that is already running."""
        return cls(
            code=RotationErrorCode.ALREADY_RUNNING,
            context=RotationErrorContext(alias=alias),
        )

    @classmethod
    def already_stopped(cls, *, alias: str | None = None) -> Self:
        """Builds an error when stopping a rotation that is already stopped."""
        return cls(
            code=RotationErrorCode.ALREADY_STOPPED,
            context=RotationErrorContext(alias=alias),
        )

    @classmethod
    def no_slots_configured(cls, *, alias: str | None = None) -> Self:
        """Builds an error when starting a rotation that has no configured slots."""
        return cls(
            code=RotationErrorCode.NO_SLOTS_CONFIGURED,
            context=RotationErrorContext(alias=alias),
        )
