"""Pure domain policy guards for rotation v2 business limits and lifecycle rules."""

from datetime import datetime
from typing import assert_never

from data.common.validators import ensure_utc_datetime
from services.rotation_v2.constants import (
    MAX_ROTATION_TEAMS,
    MAX_SHIFT_BLOCKS,
    MAX_SHIFT_DURATION_HOURS,
    MAX_SHIFT_SPAN,
    MAX_SLOT_PRIORITIES,
    MAX_TEAM_SLOTS,
    ROTATION_MAX_LEADERS,
    ROTATION_MAX_MEMBERS,
    ROTATION_RESERVED_ALIASES,
)
from services.rotation_v2.errors import RotationLastSlotTargetKind, RotationV2ServiceError


def ensure_alias_not_reserved(*, alias: str) -> str:
    """Normalizes `alias` and rejects values colliding with `/rotation` subcommand names."""
    normalized = alias.strip().lower()
    if normalized in ROTATION_RESERVED_ALIASES:
        raise RotationV2ServiceError.alias_reserved(alias=normalized)
    return normalized


def ensure_shift_duration_within_limit(*, start_utc: datetime, end_utc: datetime) -> None:
    """Rejects non-positive shift windows or continuous spans longer than the configured hour cap."""
    start = ensure_utc_datetime(start_utc)
    end = ensure_utc_datetime(end_utc)
    if end <= start:
        raise ValueError("end_utc must be after start_utc")
    if end - start > MAX_SHIFT_SPAN:
        raise RotationV2ServiceError.shift_duration_exceeded(max_hours=MAX_SHIFT_DURATION_HOURS)


def ensure_seed_block_count_within_limit(*, block_count: int) -> int:
    """Checks that a pre-start seed duration falls within `1..MAX_SHIFT_BLOCKS`."""
    # Python treats bool as a subtype of int, so Pyright allows booleans unless guarded at runtime.
    if isinstance(block_count, bool):
        raise RotationV2ServiceError.seed_block_count_invalid(
            block_count=None,
            max_blocks=MAX_SHIFT_BLOCKS,
        )
    if not (1 <= block_count <= MAX_SHIFT_BLOCKS):
        raise RotationV2ServiceError.seed_block_count_invalid(
            block_count=block_count,
            max_blocks=MAX_SHIFT_BLOCKS,
        )
    return block_count


def ensure_member_capacity(
    *,
    current_count: int,
    added_count: int,
    alias: str | None = None,
) -> None:
    """Rejects roster additions that would exceed the maximum member count."""
    if added_count > 0 and current_count + added_count > ROTATION_MAX_MEMBERS:
        raise RotationV2ServiceError.member_capacity_reached(
            max_limit=ROTATION_MAX_MEMBERS,
            current_count=current_count,
            requested_count=added_count,
            alias=alias,
        )


def ensure_leader_capacity(
    *,
    current_count: int,
    added_count: int,
    alias: str | None = None,
) -> None:
    """Rejects leader promotions that would exceed the maximum leader count."""
    if added_count > 0 and current_count + added_count > ROTATION_MAX_LEADERS:
        raise RotationV2ServiceError.leader_capacity_reached(
            max_limit=ROTATION_MAX_LEADERS,
            current_count=current_count,
            requested_count=added_count,
            alias=alias,
        )


def ensure_team_capacity(*, current_count: int, alias: str | None = None) -> None:
    """Rejects creating another team when the rotation already holds the maximum."""
    if current_count >= MAX_ROTATION_TEAMS:
        raise RotationV2ServiceError.team_capacity_reached(
            max_limit=MAX_ROTATION_TEAMS,
            current_count=current_count,
            alias=alias,
        )


def ensure_slot_capacity(
    *,
    current_count: int,
    team_name: str | None = None,
    alias: str | None = None,
) -> None:
    """Rejects adding another slot when a team already holds the maximum."""
    if current_count >= MAX_TEAM_SLOTS:
        raise RotationV2ServiceError.slot_capacity_reached(
            max_limit=MAX_TEAM_SLOTS,
            current_count=current_count,
            team_name=team_name,
            alias=alias,
        )


def ensure_slot_priority_capacity(*, requested_count: int) -> None:
    """Rejects priority pools larger than the per-slot member limit."""
    if requested_count > MAX_SLOT_PRIORITIES:
        raise RotationV2ServiceError.priority_capacity_reached(
            max_limit=MAX_SLOT_PRIORITIES,
            requested_count=requested_count,
        )


def ensure_has_slots_to_start(*, slot_count: int, alias: str | None = None) -> None:
    """Requires at least one configured slot before starting a rotation."""
    if slot_count < 1:
        raise RotationV2ServiceError.no_slots_configured(alias=alias)


def ensure_not_last_slot_while_running(
    *,
    is_running: bool,
    remaining_slot_count: int,
    target_kind: RotationLastSlotTargetKind,
    alias: str | None = None,
    team_name: str | None = None,
    slot_name: str | None = None,
) -> None:
    """Blocks removing the last remaining slot (or last slotted team) while running."""
    # Stopped rotations may freely empty all teams and slots during setup.
    if not is_running or remaining_slot_count > 0:
        return
    match target_kind:
        case RotationLastSlotTargetKind.TEAM:
            raise RotationV2ServiceError.last_slotted_team_running(
                alias=alias,
                team_name=team_name,
            )
        case RotationLastSlotTargetKind.SLOT:
            raise RotationV2ServiceError.last_slot_running(
                alias=alias,
                team_name=team_name,
                slot_name=slot_name,
            )
        case _ as unreachable:
            assert_never(unreachable)
