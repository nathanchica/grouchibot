"""Typed domain error hierarchy for rotation v2 services."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Self
from uuid import UUID

from data.rotation_v2.constants import RotationCheckinStatus, RotationFillStatus
from services.errors import ServiceError
from services.rotation_v2.eligibility import RotationEligibilityFailure


class RotationDurationErrorReason(StrEnum):
    """Reason codes describing why a shift, cover, or claim duration string was rejected."""

    MISSING = "missing"
    MISSING_UNIT = "missing_unit"
    UNPARSEABLE = "unparseable"
    NON_POSITIVE = "non_positive"
    TOO_SHORT = "too_short"
    TOO_LONG = "too_long"
    INVALID_UNTIL = "invalid_until"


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
    ROTATION_NOT_RUNNING = "rotation_not_running"
    INVALID_DURATION = "rotation_invalid_duration"
    CHECKIN_NOT_FOUND = "rotation_checkin_not_found"
    CHECKIN_ALREADY_RESOLVED = "rotation_checkin_already_resolved"
    CHECKIN_NOT_ASSIGNED_USER = "rotation_checkin_not_assigned_user"
    NO_SCHEDULED_BLOCKS = "rotation_no_scheduled_blocks"
    NOT_IN_ACTIVE_SHIFT = "rotation_not_in_active_shift"
    COVER_BLOCKS_NOT_ASSIGNED = "rotation_cover_blocks_not_assigned"
    COVER_ALREADY_ACTIVE = "rotation_cover_already_active"
    FILL_REQUEST_NOT_FOUND = "rotation_fill_request_not_found"
    FILL_REQUEST_ALREADY_CLOSED = "rotation_fill_request_already_closed"
    FILL_REQUEST_NOT_HOLDER_BACKED = "rotation_fill_request_not_holder_backed"
    FILL_NOT_HOLDER = "rotation_fill_not_holder"
    CLAIM_GAP_UNAVAILABLE = "rotation_claim_gap_unavailable"
    CLAIM_WINDOW_NOT_IMMINENT = "rotation_claim_window_not_imminent"
    CLAIM_ALREADY_HOLDER = "rotation_claim_already_holder"
    CLAIM_EXCEEDS_GAP = "rotation_claim_exceeds_gap"
    CLAIM_USER_CONFLICT = "rotation_claim_user_conflict"
    WHEN_OUTSIDE_HORIZON = "rotation_when_outside_horizon"
    ASSIGN_USER_CONFLICT = "rotation_assign_user_conflict"
    SLOT_ALREADY_OPEN = "rotation_slot_already_open"
    SWAP_SAME_SLOT = "rotation_swap_same_slot"
    SWAP_NO_ACTIVE_HOLDER = "rotation_swap_no_active_holder"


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
    checkin_id: UUID | None = None
    checkin_status: RotationCheckinStatus | None = None
    fill_request_id: UUID | None = None
    fill_status: RotationFillStatus | None = None
    start_utc: datetime | None = None
    end_utc: datetime | None = None
    conflict_rotation_id: UUID | None = None
    conflict_slot_id: UUID | None = None
    conflict_slot_name: str | None = None
    conflict_team_name: str | None = None
    second_slot_id: UUID | None = None
    second_slot_name: str | None = None
    second_team_name: str | None = None
    duration_reason: RotationDurationErrorReason | None = None
    raw_value: str | None = None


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

    @classmethod
    def rotation_not_running(
        cls,
        *,
        alias: str | None = None,
        action: str | None = None,
    ) -> Self:
        return cls(
            code=RotationV2ErrorCode.ROTATION_NOT_RUNNING,
            context=RotationV2ErrorContext(alias=alias, action=action),
        )

    @classmethod
    def invalid_duration(
        cls,
        *,
        reason: RotationDurationErrorReason,
        raw_value: str | None = None,
        max_hours: int | None = None,
    ) -> Self:
        return cls(
            code=RotationV2ErrorCode.INVALID_DURATION,
            context=RotationV2ErrorContext(
                duration_reason=reason,
                raw_value=raw_value,
                max_hours=max_hours,
            ),
        )

    @classmethod
    def checkin_not_found(cls, *, checkin_id: UUID) -> Self:
        return cls(
            code=RotationV2ErrorCode.CHECKIN_NOT_FOUND,
            context=RotationV2ErrorContext(checkin_id=checkin_id),
        )

    @classmethod
    def checkin_already_resolved(
        cls,
        *,
        checkin_id: UUID,
        checkin_status: RotationCheckinStatus,
    ) -> Self:
        return cls(
            code=RotationV2ErrorCode.CHECKIN_ALREADY_RESOLVED,
            context=RotationV2ErrorContext(
                checkin_id=checkin_id,
                checkin_status=checkin_status,
            ),
        )

    @classmethod
    def checkin_not_assigned_user(
        cls,
        *,
        checkin_id: UUID,
        user_id: int,
    ) -> Self:
        return cls(
            code=RotationV2ErrorCode.CHECKIN_NOT_ASSIGNED_USER,
            context=RotationV2ErrorContext(checkin_id=checkin_id, user_id=user_id),
        )

    @classmethod
    def no_scheduled_blocks(
        cls,
        *,
        alias: str | None = None,
        user_id: int | None = None,
    ) -> Self:
        return cls(
            code=RotationV2ErrorCode.NO_SCHEDULED_BLOCKS,
            context=RotationV2ErrorContext(alias=alias, user_id=user_id),
        )

    @classmethod
    def not_in_active_shift(
        cls,
        *,
        alias: str | None = None,
        user_id: int | None = None,
    ) -> Self:
        return cls(
            code=RotationV2ErrorCode.NOT_IN_ACTIVE_SHIFT,
            context=RotationV2ErrorContext(alias=alias, user_id=user_id),
        )

    @classmethod
    def cover_blocks_not_assigned(
        cls,
        *,
        alias: str | None = None,
        user_id: int | None = None,
        start_utc: datetime | None = None,
        end_utc: datetime | None = None,
    ) -> Self:
        return cls(
            code=RotationV2ErrorCode.COVER_BLOCKS_NOT_ASSIGNED,
            context=RotationV2ErrorContext(
                alias=alias,
                user_id=user_id,
                start_utc=start_utc,
                end_utc=end_utc,
            ),
        )

    @classmethod
    def cover_already_active(
        cls,
        *,
        alias: str | None = None,
        slot_id: UUID | None = None,
        slot_name: str | None = None,
        team_name: str | None = None,
        fill_request_id: UUID | None = None,
    ) -> Self:
        return cls(
            code=RotationV2ErrorCode.COVER_ALREADY_ACTIVE,
            context=RotationV2ErrorContext(
                alias=alias,
                slot_id=slot_id,
                slot_name=slot_name,
                team_name=team_name,
                fill_request_id=fill_request_id,
            ),
        )

    @classmethod
    def fill_request_not_found(cls, *, fill_request_id: UUID) -> Self:
        return cls(
            code=RotationV2ErrorCode.FILL_REQUEST_NOT_FOUND,
            context=RotationV2ErrorContext(fill_request_id=fill_request_id),
        )

    @classmethod
    def fill_request_already_closed(
        cls,
        *,
        fill_request_id: UUID,
        fill_status: RotationFillStatus,
    ) -> Self:
        return cls(
            code=RotationV2ErrorCode.FILL_REQUEST_ALREADY_CLOSED,
            context=RotationV2ErrorContext(
                fill_request_id=fill_request_id,
                fill_status=fill_status,
            ),
        )

    @classmethod
    def fill_request_not_holder_backed(cls, *, fill_request_id: UUID) -> Self:
        return cls(
            code=RotationV2ErrorCode.FILL_REQUEST_NOT_HOLDER_BACKED,
            context=RotationV2ErrorContext(fill_request_id=fill_request_id),
        )

    @classmethod
    def fill_not_holder(
        cls,
        *,
        fill_request_id: UUID,
        user_id: int,
    ) -> Self:
        return cls(
            code=RotationV2ErrorCode.FILL_NOT_HOLDER,
            context=RotationV2ErrorContext(fill_request_id=fill_request_id, user_id=user_id),
        )

    @classmethod
    def claim_gap_unavailable(
        cls,
        *,
        alias: str | None = None,
        slot_id: UUID | None = None,
        slot_name: str | None = None,
        team_name: str | None = None,
        fill_request_id: UUID | None = None,
        start_utc: datetime | None = None,
    ) -> Self:
        return cls(
            code=RotationV2ErrorCode.CLAIM_GAP_UNAVAILABLE,
            context=RotationV2ErrorContext(
                alias=alias,
                slot_id=slot_id,
                slot_name=slot_name,
                team_name=team_name,
                fill_request_id=fill_request_id,
                start_utc=start_utc,
            ),
        )

    @classmethod
    def claim_window_not_imminent(
        cls,
        *,
        alias: str | None = None,
        slot_id: UUID | None = None,
        slot_name: str | None = None,
        team_name: str | None = None,
        start_utc: datetime | None = None,
    ) -> Self:
        return cls(
            code=RotationV2ErrorCode.CLAIM_WINDOW_NOT_IMMINENT,
            context=RotationV2ErrorContext(
                alias=alias,
                slot_id=slot_id,
                slot_name=slot_name,
                team_name=team_name,
                start_utc=start_utc,
            ),
        )

    @classmethod
    def claim_already_holder(
        cls,
        *,
        alias: str | None = None,
        slot_id: UUID | None = None,
        slot_name: str | None = None,
        team_name: str | None = None,
        user_id: int | None = None,
    ) -> Self:
        return cls(
            code=RotationV2ErrorCode.CLAIM_ALREADY_HOLDER,
            context=RotationV2ErrorContext(
                alias=alias,
                slot_id=slot_id,
                slot_name=slot_name,
                team_name=team_name,
                user_id=user_id,
            ),
        )

    @classmethod
    def claim_exceeds_gap(
        cls,
        *,
        alias: str | None = None,
        slot_id: UUID | None = None,
        slot_name: str | None = None,
        team_name: str | None = None,
        block_count: int | None = None,
        max_blocks: int | None = None,
        start_utc: datetime | None = None,
        end_utc: datetime | None = None,
    ) -> Self:
        return cls(
            code=RotationV2ErrorCode.CLAIM_EXCEEDS_GAP,
            context=RotationV2ErrorContext(
                alias=alias,
                slot_id=slot_id,
                slot_name=slot_name,
                team_name=team_name,
                block_count=block_count,
                max_blocks=max_blocks,
                start_utc=start_utc,
                end_utc=end_utc,
            ),
        )

    @classmethod
    def claim_user_conflict(
        cls,
        *,
        user_id: int,
        start_utc: datetime | None = None,
        conflict_rotation_id: UUID | None = None,
        conflict_alias: str | None = None,
        alias: str | None = None,
    ) -> Self:
        return cls(
            code=RotationV2ErrorCode.CLAIM_USER_CONFLICT,
            context=RotationV2ErrorContext(
                user_id=user_id,
                start_utc=start_utc,
                conflict_rotation_id=conflict_rotation_id,
                conflict_alias=conflict_alias,
                alias=alias,
            ),
        )

    @classmethod
    def when_outside_horizon(
        cls,
        *,
        alias: str | None = None,
        start_utc: datetime | None = None,
        end_utc: datetime | None = None,
    ) -> Self:
        return cls(
            code=RotationV2ErrorCode.WHEN_OUTSIDE_HORIZON,
            context=RotationV2ErrorContext(
                alias=alias,
                start_utc=start_utc,
                end_utc=end_utc,
            ),
        )

    @classmethod
    def assign_user_conflict(
        cls,
        *,
        user_id: int,
        start_utc: datetime | None = None,
        conflict_rotation_id: UUID | None = None,
        conflict_alias: str | None = None,
        conflict_slot_id: UUID | None = None,
        conflict_slot_name: str | None = None,
        conflict_team_name: str | None = None,
        alias: str | None = None,
    ) -> Self:
        return cls(
            code=RotationV2ErrorCode.ASSIGN_USER_CONFLICT,
            context=RotationV2ErrorContext(
                user_id=user_id,
                start_utc=start_utc,
                conflict_rotation_id=conflict_rotation_id,
                conflict_alias=conflict_alias,
                conflict_slot_id=conflict_slot_id,
                conflict_slot_name=conflict_slot_name,
                conflict_team_name=conflict_team_name,
                alias=alias,
            ),
        )

    @classmethod
    def slot_already_open(
        cls,
        *,
        alias: str | None = None,
        team_name: str | None = None,
        slot_id: UUID | None = None,
        slot_name: str | None = None,
        start_utc: datetime | None = None,
        end_utc: datetime | None = None,
    ) -> Self:
        return cls(
            code=RotationV2ErrorCode.SLOT_ALREADY_OPEN,
            context=RotationV2ErrorContext(
                alias=alias,
                team_name=team_name,
                slot_id=slot_id,
                slot_name=slot_name,
                start_utc=start_utc,
                end_utc=end_utc,
            ),
        )

    @classmethod
    def swap_same_slot(
        cls,
        *,
        alias: str | None = None,
        team_name: str | None = None,
        slot_id: UUID | None = None,
        slot_name: str | None = None,
    ) -> Self:
        return cls(
            code=RotationV2ErrorCode.SWAP_SAME_SLOT,
            context=RotationV2ErrorContext(
                alias=alias,
                team_name=team_name,
                slot_id=slot_id,
                slot_name=slot_name,
            ),
        )

    @classmethod
    def swap_no_active_holder(
        cls,
        *,
        alias: str | None = None,
        slot_id: UUID | None = None,
        slot_name: str | None = None,
        team_name: str | None = None,
        second_slot_id: UUID | None = None,
        second_slot_name: str | None = None,
        second_team_name: str | None = None,
    ) -> Self:
        return cls(
            code=RotationV2ErrorCode.SWAP_NO_ACTIVE_HOLDER,
            context=RotationV2ErrorContext(
                alias=alias,
                slot_id=slot_id,
                slot_name=slot_name,
                team_name=team_name,
                second_slot_id=second_slot_id,
                second_slot_name=second_slot_name,
                second_team_name=second_team_name,
            ),
        )
