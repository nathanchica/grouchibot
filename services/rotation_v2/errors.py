"""Typed domain error hierarchy for rotation v2 services."""

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Self

from services.errors import ServiceError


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
    ) -> Self:
        return cls(
            code=RotationV2ErrorCode.MEMBER_CAPACITY_REACHED,
            context=RotationV2ErrorContext(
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
    ) -> Self:
        return cls(
            code=RotationV2ErrorCode.LEADER_CAPACITY_REACHED,
            context=RotationV2ErrorContext(
                max_limit=max_limit,
                current_count=current_count,
                requested_count=requested_count,
            ),
        )

    @classmethod
    def team_capacity_reached(cls, *, max_limit: int, current_count: int) -> Self:
        return cls(
            code=RotationV2ErrorCode.TEAM_CAPACITY_REACHED,
            context=RotationV2ErrorContext(max_limit=max_limit, current_count=current_count),
        )

    @classmethod
    def slot_capacity_reached(
        cls,
        *,
        max_limit: int,
        current_count: int,
        team_name: str | None = None,
    ) -> Self:
        return cls(
            code=RotationV2ErrorCode.SLOT_CAPACITY_REACHED,
            context=RotationV2ErrorContext(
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
    def priority_not_roster_member(cls, *, non_member_user_ids: Sequence[int]) -> Self:
        return cls(
            code=RotationV2ErrorCode.PRIORITY_NOT_ROSTER_MEMBER,
            context=RotationV2ErrorContext(non_member_user_ids=tuple(non_member_user_ids)),
        )

    @classmethod
    def already_running(cls) -> Self:
        return cls(code=RotationV2ErrorCode.ALREADY_RUNNING, context=RotationV2ErrorContext())

    @classmethod
    def already_stopped(cls) -> Self:
        return cls(code=RotationV2ErrorCode.ALREADY_STOPPED, context=RotationV2ErrorContext())

    @classmethod
    def no_slots_configured(cls) -> Self:
        return cls(code=RotationV2ErrorCode.NO_SLOTS_CONFIGURED, context=RotationV2ErrorContext())

    @classmethod
    def last_slotted_team_running(cls) -> Self:
        return cls(code=RotationV2ErrorCode.LAST_SLOTTED_TEAM_RUNNING, context=RotationV2ErrorContext())

    @classmethod
    def last_slot_running(cls) -> Self:
        return cls(code=RotationV2ErrorCode.LAST_SLOT_RUNNING, context=RotationV2ErrorContext())

    @classmethod
    def invalid_block_transition(cls, *, detail: str) -> Self:
        return cls(
            code=RotationV2ErrorCode.INVALID_BLOCK_TRANSITION,
            context=RotationV2ErrorContext(detail=detail),
        )
