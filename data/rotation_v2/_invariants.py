"""Shared runtime invariant helpers for rotation v2 DTOs, events, and validators."""

from datetime import datetime, timedelta
from enum import StrEnum
from typing import Final
from uuid import UUID

from data.common.validators import validate_positive_snowflake, validate_uuid
from data.rotation_v2.constants import (
    MAX_SHIFT_BLOCKS,
    MAX_SHIFT_DURATION_HOURS,
    RotationBlockSource,
    RotationBlockState,
    RotationFillReason,
)

MAX_SHIFT_SPAN: Final[timedelta] = timedelta(hours=MAX_SHIFT_DURATION_HOURS)


def validate_bool(*, value: bool, field_name: str) -> None:
    """Checks that `value` is strictly a boolean instance."""
    if not isinstance(value, bool):
        raise ValueError(f"{field_name} must be a boolean")


def validate_positive_int(*, value: int, field_name: str) -> None:
    """Checks that `value` is a whole number greater than zero (rejecting booleans)."""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{field_name} must be a positive integer")


def validate_enum_member[E: StrEnum](*, value: E, enum_cls: type[E], field_name: str) -> None:
    """Checks that `value` is an instance of `enum_cls` rather than a raw string or wrong enum."""
    if not isinstance(value, enum_cls):
        raise ValueError(f"{field_name} must be a {enum_cls.__name__} value")


def validate_uuid_tuple(*, value: tuple[UUID, ...], field_name: str) -> None:
    """Checks that `value` is an immutable tuple containing only `UUID` instances."""
    if not isinstance(value, tuple):
        raise ValueError(f"{field_name} must be a tuple of UUIDs")
    for item in value:
        validate_uuid(value=item, field_name=field_name)


def validate_snowflake_tuple(
    *,
    value: tuple[int, ...],
    field_name: str,
    non_empty: bool = False,
) -> None:
    """Checks that `value` is an immutable tuple of positive Discord snowflake IDs."""
    if not isinstance(value, tuple):
        raise ValueError(f"{field_name} must be a tuple of positive integers")
    if non_empty and not value:
        raise ValueError(f"{field_name} must contain at least one user ID")
    for item in value:
        validate_positive_snowflake(value=item, field_name=field_name)


def validate_block_source_and_state(*, source: RotationBlockSource, state: RotationBlockState) -> None:
    """Verifies block source/state enums and forbids unconfirmed claim or seed blocks."""
    validate_enum_member(value=source, enum_cls=RotationBlockSource, field_name="source")
    validate_enum_member(value=state, enum_cls=RotationBlockState, field_name="state")
    # Claimed and pre-seeded blocks are locked immediately and cannot start unconfirmed.
    if source in (RotationBlockSource.CLAIM, RotationBlockSource.SEED) and state is RotationBlockState.UNCONFIRMED:
        raise ValueError(f"Block with source '{source.value}' cannot have state 'unconfirmed'")


def validate_shift_window(
    *,
    start_utc: datetime,
    end_utc: datetime,
    start_field: str = "shift_start_utc",
    end_field: str = "shift_end_utc",
) -> None:
    """Checks that a shift window has positive length and does not exceed the 18-hour cap."""
    if end_utc <= start_utc:
        raise ValueError(f"{end_field} must be after {start_field}")
    if end_utc - start_utc > MAX_SHIFT_SPAN:
        raise ValueError(f"Shift window cannot exceed {MAX_SHIFT_DURATION_HOURS} hours")


def validate_checkin_deadline(
    *,
    pinged_at: datetime,
    deadline_at: datetime,
    shift_start_utc: datetime,
    pinged_field: str = "pinged_at",
) -> None:
    """Checks that a check-in deadline falls within `[pinged_at, shift_start_utc]`."""
    if deadline_at < pinged_at:
        raise ValueError(f"deadline_at cannot be earlier than {pinged_field}")
    if deadline_at > shift_start_utc:
        raise ValueError("deadline_at cannot be after shift_start_utc")


def validate_fill_holder_reason(*, holder_user_id: int | None, reason: RotationFillReason) -> None:
    """Enforces that `holder_user_id` is only set for active `cover_requested` fill requests."""
    # One-way check: active cover sets holder_user_id (Needs Cover), while pre-start
    # imminent cover intentionally leaves it None to open an OPEN gap directly.
    if holder_user_id is not None and reason is not RotationFillReason.COVER_REQUESTED:
        raise ValueError("holder_user_id can only be set when reason is 'cover_requested'")


def validate_seed_pair(*, seeded_user_id: int | None, seeded_block_count: int | None) -> None:
    """Ensures pre-start seed user ID and block count are either both None or form a valid 1..36 block seed."""
    if (seeded_user_id is None) != (seeded_block_count is None):
        raise ValueError("seeded_user_id and seeded_block_count must both be set or None")
    if seeded_user_id is not None:
        validate_positive_snowflake(value=seeded_user_id, field_name="seeded_user_id")
    if seeded_block_count is not None and (
        isinstance(seeded_block_count, bool)
        or not isinstance(seeded_block_count, int)
        or not (1 <= seeded_block_count <= MAX_SHIFT_BLOCKS)
    ):
        raise ValueError(f"seeded_block_count must be between 1 and {MAX_SHIFT_BLOCKS}")
