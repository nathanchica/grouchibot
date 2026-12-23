"""Typed domain error hierarchy for rotation v2 services."""

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Self
from uuid import UUID

from services.errors import ServiceError
from services.rotation_v2.eligibility import RotationEligibilityFailure


class RotationLastSlotTargetKind(StrEnum):
    """Target entity protected by the running rotation's last-slot guard."""

    TEAM = "team"
    SLOT = "slot"


class RotationV2ErrorCode(StrEnum):
    """Domain error codes raised by rotation v2 business rules and policies."""

    ALIAS_RESERVED = "rotation_alias_reserved"
    SHIFT_DURATION_EXCEEDED = "rotation_shift_duration_exceeded"
    SEED_BLOCK_COUNT_INVALID = "rotation_seed_block_count_invalid"
    MEMBER_CAPACITY_REACHED = "rotation_member_capacity_reached"
    LEADER_CAPACITY_REACHED = "rotation_leader_capacity_reached"
    TEAM_CAPACITY_REACHED = "rotation_team_capacity_reached"
    SLOT_CAPACITY_REACHED = "rotation_slot_capacity_reached"
    PRIORITY_CAPACITY_REACHED = "rotation_priority_capacity_reached"
    PRIORITY_NOT_ROSTER_MEMBER = "rotation_priority_not_roster_member"
    ALREADY_RUNNING = "rotation_already_running"
    ALREADY_STOPPED = "rotation_already_stopped"
    NO_SLOTS_CONFIGURED = "rotation_no_slots_configured"
    LAST_SLOTTED_TEAM_RUNNING = "rotation_last_slotted_team_running"
    LAST_SLOT_RUNNING = "rotation_last_slot_running"
    INVALID_BLOCK_TRANSITION = "rotation_invalid_block_transition"
    ROTATION_NOT_FOUND = "rotation_not_found"
    CHANNEL_NOT_BOUND = "rotation_channel_not_bound"
    PERMISSION_DENIED = "rotation_permission_denied"
    ALIAS_ALREADY_EXISTS = "rotation_alias_already_exists"
    CHANNEL_ALREADY_BOUND = "rotation_channel_already_bound"
    ROLE_ALREADY_ASSIGNED = "rotation_role_already_assigned"
    INVALID_NAME = "rotation_invalid_name"
    INVALID_ALIAS = "rotation_invalid_alias"
    INVALID_DESCRIPTION = "rotation_invalid_description"
    INVALID_TEAM_NAME = "rotation_invalid_team_name"
    INVALID_SLOT_NAME = "rotation_invalid_slot_name"
    TEAM_NOT_FOUND = "rotation_team_not_found"
    TEAM_ALREADY_EXISTS = "rotation_team_already_exists"
    NO_TEAMS_CONFIGURED = "rotation_no_teams_configured"
    TEAM_REQUIRED_MULTI_TEAM = "rotation_team_required_multi_team"
    SLOT_NOT_FOUND = "rotation_slot_not_found"
    SLOT_ALREADY_EXISTS = "rotation_slot_already_exists"
    SLOT_AMBIGUOUS = "rotation_slot_ambiguous"
    USER_NOT_IN_ROSTER = "rotation_user_not_in_roster"
    MEMBER_INELIGIBLE = "rotation_member_ineligible"
    SEED_CONFLICT = "rotation_seed_conflict"
    SEED_REQUIRES_STOPPED = "rotation_seed_requires_stopped"
    ALREADY_IN_ROSTER = "rotation_already_in_roster"
    PRIVATE_ROTATION_JOIN = "rotation_private_join"


@dataclass(frozen=True, slots=True)
class RotationV2ErrorContext:
    """Structured metadata attached to rotation v2 domain errors."""

    alias: str | None = None
    max_limit: int | None = None
    current_count: int | None = None
    requested_count: int | None = None
    max_hours: int | None = None
    max_blocks: int | None = None
    block_count: int | None = None
    team_name: str | None = None
    non_member_user_ids: tuple[int, ...] = ()
    detail: str | None = None
    rotation_id: UUID | None = None
    channel_id: int | None = None
    role_id: int | None = None
    user_id: int | None = None
    team_id: UUID | None = None
    slot_id: UUID | None = None
    slot_name: str | None = None
    conflict_alias: str | None = None
    action: str | None = None
    is_leaderless: bool | None = None
    requires_admin: bool | None = None
    available_team_names: tuple[str, ...] = ()
    matching_team_names: tuple[str, ...] = ()
    eligibility_failures: tuple[RotationEligibilityFailure, ...] = ()


class RotationV2ServiceError(ServiceError[RotationV2ErrorCode, RotationV2ErrorContext]):
    """Expected domain rule violation raised by the rotation v2 service layer."""

    @classmethod
    def alias_reserved(cls, *, alias: str) -> Self:
        return cls(
            code=RotationV2ErrorCode.ALIAS_RESERVED,
            context=RotationV2ErrorContext(alias=alias),
        )

    @classmethod
    def shift_duration_exceeded(cls, *, max_hours: int) -> Self:
        return cls(
            code=RotationV2ErrorCode.SHIFT_DURATION_EXCEEDED,
            context=RotationV2ErrorContext(max_hours=max_hours),
        )

    @classmethod
    def seed_block_count_invalid(cls, *, block_count: int | None, max_blocks: int) -> Self:
        return cls(
            code=RotationV2ErrorCode.SEED_BLOCK_COUNT_INVALID,
            context=RotationV2ErrorContext(block_count=block_count, max_blocks=max_blocks),
        )

    @classmethod
    def member_capacity_reached(
        cls,
        *,
        max_limit: int,
        current_count: int,
        requested_count: int,
        alias: str | None = None,
    ) -> Self:
        return cls(
            code=RotationV2ErrorCode.MEMBER_CAPACITY_REACHED,
            context=RotationV2ErrorContext(
                alias=alias,
                max_limit=max_limit,
                current_count=current_count,
                requested_count=requested_count,
            ),
        )

    @classmethod
    def leader_capacity_reached(
        cls,
        *,
        max_limit: int,
        current_count: int,
        requested_count: int,
        alias: str | None = None,
    ) -> Self:
        return cls(
            code=RotationV2ErrorCode.LEADER_CAPACITY_REACHED,
            context=RotationV2ErrorContext(
                alias=alias,
                max_limit=max_limit,
                current_count=current_count,
                requested_count=requested_count,
            ),
        )

    @classmethod
    def team_capacity_reached(
        cls,
        *,
        max_limit: int,
        current_count: int,
        alias: str | None = None,
    ) -> Self:
        return cls(
            code=RotationV2ErrorCode.TEAM_CAPACITY_REACHED,
            context=RotationV2ErrorContext(
                alias=alias,
                max_limit=max_limit,
                current_count=current_count,
            ),
        )

    @classmethod
    def slot_capacity_reached(
        cls,
        *,
        max_limit: int,
        current_count: int,
        team_name: str | None = None,
        alias: str | None = None,
    ) -> Self:
        return cls(
            code=RotationV2ErrorCode.SLOT_CAPACITY_REACHED,
            context=RotationV2ErrorContext(
                alias=alias,
                max_limit=max_limit,
                current_count=current_count,
                team_name=team_name,
            ),
        )

    @classmethod
    def priority_capacity_reached(cls, *, max_limit: int, requested_count: int) -> Self:
        return cls(
            code=RotationV2ErrorCode.PRIORITY_CAPACITY_REACHED,
            context=RotationV2ErrorContext(max_limit=max_limit, requested_count=requested_count),
        )

    @classmethod
    def priority_not_roster_member(
        cls,
        *,
        non_member_user_ids: Sequence[int],
        alias: str | None = None,
        team_name: str | None = None,
        slot_name: str | None = None,
    ) -> Self:
        return cls(
            code=RotationV2ErrorCode.PRIORITY_NOT_ROSTER_MEMBER,
            context=RotationV2ErrorContext(
                non_member_user_ids=tuple(non_member_user_ids),
                alias=alias,
                team_name=team_name,
                slot_name=slot_name,
            ),
        )

    @classmethod
    def already_running(cls, *, alias: str | None = None) -> Self:
        return cls(
            code=RotationV2ErrorCode.ALREADY_RUNNING,
            context=RotationV2ErrorContext(alias=alias),
        )

    @classmethod
    def already_stopped(cls, *, alias: str | None = None) -> Self:
        return cls(
            code=RotationV2ErrorCode.ALREADY_STOPPED,
            context=RotationV2ErrorContext(alias=alias),
        )

    @classmethod
    def no_slots_configured(cls, *, alias: str | None = None) -> Self:
        return cls(
            code=RotationV2ErrorCode.NO_SLOTS_CONFIGURED,
            context=RotationV2ErrorContext(alias=alias),
        )

    @classmethod
    def last_slotted_team_running(
        cls,
        *,
        alias: str | None = None,
        team_name: str | None = None,
    ) -> Self:
        return cls(
            code=RotationV2ErrorCode.LAST_SLOTTED_TEAM_RUNNING,
            context=RotationV2ErrorContext(alias=alias, team_name=team_name),
        )

    @classmethod
    def last_slot_running(
        cls,
        *,
        alias: str | None = None,
        team_name: str | None = None,
        slot_name: str | None = None,
    ) -> Self:
        return cls(
            code=RotationV2ErrorCode.LAST_SLOT_RUNNING,
            context=RotationV2ErrorContext(alias=alias, team_name=team_name, slot_name=slot_name),
        )

    @classmethod
    def invalid_block_transition(cls, *, detail: str) -> Self:
        return cls(
            code=RotationV2ErrorCode.INVALID_BLOCK_TRANSITION,
            context=RotationV2ErrorContext(detail=detail),
        )

    @classmethod
    def rotation_not_found(
        cls,
        *,
        rotation_id: UUID | None = None,
        alias: str | None = None,
    ) -> Self:
        return cls(
            code=RotationV2ErrorCode.ROTATION_NOT_FOUND,
            context=RotationV2ErrorContext(rotation_id=rotation_id, alias=alias),
        )

    @classmethod
    def channel_not_bound(
        cls,
        *,
        channel_id: int,
        action: str | None = None,
    ) -> Self:
        return cls(
            code=RotationV2ErrorCode.CHANNEL_NOT_BOUND,
            context=RotationV2ErrorContext(channel_id=channel_id, action=action),
        )

    @classmethod
    def permission_denied(
        cls,
        *,
        action: str,
        alias: str | None = None,
        is_leaderless: bool | None = None,
        requires_admin: bool | None = None,
    ) -> Self:
        return cls(
            code=RotationV2ErrorCode.PERMISSION_DENIED,
            context=RotationV2ErrorContext(
                action=action,
                alias=alias,
                is_leaderless=is_leaderless,
                requires_admin=requires_admin,
            ),
        )

    @classmethod
    def alias_already_exists(cls, *, alias: str) -> Self:
        return cls(
            code=RotationV2ErrorCode.ALIAS_ALREADY_EXISTS,
            context=RotationV2ErrorContext(alias=alias),
        )

    @classmethod
    def channel_already_bound(
        cls,
        *,
        channel_id: int,
        conflict_alias: str | None = None,
    ) -> Self:
        return cls(
            code=RotationV2ErrorCode.CHANNEL_ALREADY_BOUND,
            context=RotationV2ErrorContext(channel_id=channel_id, conflict_alias=conflict_alias),
        )

    @classmethod
    def role_already_assigned(cls, *, role_id: int) -> Self:
        return cls(
            code=RotationV2ErrorCode.ROLE_ALREADY_ASSIGNED,
            context=RotationV2ErrorContext(role_id=role_id),
        )

    @classmethod
    def invalid_name(cls, *, max_limit: int) -> Self:
        return cls(
            code=RotationV2ErrorCode.INVALID_NAME,
            context=RotationV2ErrorContext(max_limit=max_limit),
        )

    @classmethod
    def invalid_alias(cls, *, alias: str | None = None, max_limit: int | None = None) -> Self:
        return cls(
            code=RotationV2ErrorCode.INVALID_ALIAS,
            context=RotationV2ErrorContext(alias=alias, max_limit=max_limit),
        )

    @classmethod
    def invalid_description(cls, *, max_limit: int) -> Self:
        return cls(
            code=RotationV2ErrorCode.INVALID_DESCRIPTION,
            context=RotationV2ErrorContext(max_limit=max_limit),
        )

    @classmethod
    def invalid_team_name(cls, *, max_limit: int) -> Self:
        return cls(
            code=RotationV2ErrorCode.INVALID_TEAM_NAME,
            context=RotationV2ErrorContext(max_limit=max_limit),
        )

    @classmethod
    def invalid_slot_name(cls, *, max_limit: int) -> Self:
        return cls(
            code=RotationV2ErrorCode.INVALID_SLOT_NAME,
            context=RotationV2ErrorContext(max_limit=max_limit),
        )

    @classmethod
    def team_not_found(
        cls,
        *,
        team_id: UUID | None = None,
        team_name: str | None = None,
        alias: str | None = None,
    ) -> Self:
        return cls(
            code=RotationV2ErrorCode.TEAM_NOT_FOUND,
            context=RotationV2ErrorContext(team_id=team_id, team_name=team_name, alias=alias),
        )

    @classmethod
    def team_already_exists(cls, *, team_name: str, alias: str | None = None) -> Self:
        return cls(
            code=RotationV2ErrorCode.TEAM_ALREADY_EXISTS,
            context=RotationV2ErrorContext(team_name=team_name, alias=alias),
        )

    @classmethod
    def no_teams_configured(cls, *, alias: str | None = None) -> Self:
        return cls(
            code=RotationV2ErrorCode.NO_TEAMS_CONFIGURED,
            context=RotationV2ErrorContext(alias=alias),
        )

    @classmethod
    def team_required_multi_team(
        cls,
        *,
        available_team_names: Sequence[str],
        alias: str | None = None,
    ) -> Self:
        return cls(
            code=RotationV2ErrorCode.TEAM_REQUIRED_MULTI_TEAM,
            context=RotationV2ErrorContext(
                alias=alias,
                available_team_names=tuple(available_team_names),
            ),
        )

    @classmethod
    def slot_not_found(
        cls,
        *,
        slot_id: UUID | None = None,
        slot_name: str | None = None,
        team_name: str | None = None,
        alias: str | None = None,
    ) -> Self:
        return cls(
            code=RotationV2ErrorCode.SLOT_NOT_FOUND,
            context=RotationV2ErrorContext(
                slot_id=slot_id,
                slot_name=slot_name,
                team_name=team_name,
                alias=alias,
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
            code=RotationV2ErrorCode.SLOT_ALREADY_EXISTS,
            context=RotationV2ErrorContext(slot_name=slot_name, team_name=team_name, alias=alias),
        )

    @classmethod
    def slot_ambiguous(
        cls,
        *,
        slot_name: str,
        matching_team_names: Sequence[str],
        alias: str | None = None,
    ) -> Self:
        return cls(
            code=RotationV2ErrorCode.SLOT_AMBIGUOUS,
            context=RotationV2ErrorContext(
                slot_name=slot_name,
                matching_team_names=tuple(matching_team_names),
                alias=alias,
            ),
        )

    @classmethod
    def user_not_in_roster(
        cls,
        *,
        user_id: int,
        alias: str | None = None,
        action: str | None = None,
    ) -> Self:
        return cls(
            code=RotationV2ErrorCode.USER_NOT_IN_ROSTER,
            context=RotationV2ErrorContext(user_id=user_id, alias=alias, action=action),
        )

    @classmethod
    def member_ineligible(
        cls,
        *,
        user_id: int,
        eligibility_failures: Sequence[RotationEligibilityFailure],
    ) -> Self:
        return cls(
            code=RotationV2ErrorCode.MEMBER_INELIGIBLE,
            context=RotationV2ErrorContext(
                user_id=user_id,
                eligibility_failures=tuple(eligibility_failures),
            ),
        )

    @classmethod
    def seed_conflict(
        cls,
        *,
        user_id: int,
        slot_id: UUID,
        slot_name: str | None = None,
        team_name: str | None = None,
        alias: str | None = None,
    ) -> Self:
        return cls(
            code=RotationV2ErrorCode.SEED_CONFLICT,
            context=RotationV2ErrorContext(
                user_id=user_id,
                slot_id=slot_id,
                slot_name=slot_name,
                team_name=team_name,
                alias=alias,
            ),
        )

    @classmethod
    def seed_requires_stopped(
        cls,
        *,
        alias: str | None = None,
        action: str | None = None,
    ) -> Self:
        return cls(
            code=RotationV2ErrorCode.SEED_REQUIRES_STOPPED,
            context=RotationV2ErrorContext(alias=alias, action=action),
        )

    @classmethod
    def already_in_roster(
        cls,
        *,
        user_id: int,
        alias: str | None = None,
    ) -> Self:
        return cls(
            code=RotationV2ErrorCode.ALREADY_IN_ROSTER,
            context=RotationV2ErrorContext(user_id=user_id, alias=alias),
        )

    @classmethod
    def private_rotation_join(
        cls,
        *,
        alias: str | None = None,
    ) -> Self:
        return cls(
            code=RotationV2ErrorCode.PRIVATE_ROTATION_JOIN,
            context=RotationV2ErrorContext(alias=alias),
        )
