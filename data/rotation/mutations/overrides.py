from datetime import datetime

from data.common.types import SnowflakeInput, UUIDInput
from data.rotation.mutation_handlers.overrides import (
    handle_apply_rotation_slot_assign,
    handle_apply_rotation_slot_swap,
    handle_apply_rotation_slot_unassign,
    handle_clear_rotation_slot_seed,
    handle_set_rotation_slot_seed,
)
from data.rotation.types import (
    ApplyRotationSlotAssignResult,
    ApplyRotationSlotSwapResult,
    ApplyRotationSlotUnassignResult,
    ClearRotationSlotSeedResult,
    SetRotationSlotSeedResult,
)


async def set_rotation_slot_seed(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    slot_id: UUIDInput,
    user_id: SnowflakeInput,
    duration_seconds: int | None = None,
    curr_time: datetime,
) -> SetRotationSlotSeedResult | None:
    """Pre-seeds a stopped rotation slot with an initial player and optional duration.

    Args:
        rotation_id: Rotation UUID primary key.
        server_id: Server Discord snowflake ID.
        slot_id: Target slot UUID primary key.
        user_id: Permanent roster member Discord snowflake ID to seed.
        duration_seconds: Optional 30-minute-stepped duration between 1,800 and 64,800 seconds.
        curr_time: Current UTC timestamp written to `updated_at`.

    Returns:
        A `SetRotationSlotSeedResult`, or `None` if the rotation or slot does not exist.
    """
    return await handle_set_rotation_slot_seed(
        rotation_id=rotation_id,
        server_id=server_id,
        slot_id=slot_id,
        user_id=user_id,
        duration_seconds=duration_seconds,
        curr_time=curr_time,
    )


async def clear_rotation_slot_seed(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    slot_id: UUIDInput,
    curr_time: datetime,
) -> ClearRotationSlotSeedResult | None:
    """Clears a pre-start seed assignment from a stopped rotation slot.

    Args:
        rotation_id: Rotation UUID primary key.
        server_id: Server Discord snowflake ID.
        slot_id: Target slot UUID primary key.
        curr_time: Current UTC timestamp written to `updated_at`.

    Returns:
        A `ClearRotationSlotSeedResult`, or `None` if the rotation or slot does not exist.
    """
    return await handle_clear_rotation_slot_seed(
        rotation_id=rotation_id,
        server_id=server_id,
        slot_id=slot_id,
        curr_time=curr_time,
    )


async def apply_rotation_slot_assign(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    slot_id: UUIDInput,
    user_id: SnowflakeInput,
    start_utc: datetime,
    end_utc: datetime,
    curr_time: datetime,
) -> ApplyRotationSlotAssignResult | None:
    """Applies a manual slot assignment over `[start_utc, end_utc)` on a running rotation.

    Args:
        rotation_id: Rotation UUID primary key.
        server_id: Server Discord snowflake ID.
        slot_id: Target slot UUID primary key.
        user_id: Assigned player Discord snowflake ID.
        start_utc: Inclusive start of the manual shift in UTC.
        end_utc: Exclusive end of the manual shift in UTC.
        curr_time: Current UTC timestamp for check-in status and `updated_at`.

    Returns:
        An `ApplyRotationSlotAssignResult`, or `None` if the rotation or slot does not exist.
    """
    return await handle_apply_rotation_slot_assign(
        rotation_id=rotation_id,
        server_id=server_id,
        slot_id=slot_id,
        user_id=user_id,
        start_utc=start_utc,
        end_utc=end_utc,
        curr_time=curr_time,
    )


async def apply_rotation_slot_unassign(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    slot_id: UUIDInput,
    target_utc: datetime,
    is_now: bool,
    curr_time: datetime,
) -> ApplyRotationSlotUnassignResult | None:
    """Vacates a contiguous shift chain on a running rotation slot and inserts a `slot_unassigned` opt-out.

    Args:
        rotation_id: Rotation UUID primary key.
        server_id: Server Discord snowflake ID.
        slot_id: Target slot UUID primary key.
        target_utc: Target UTC timestamp used when `is_now` is `False`.
        is_now: When `True`, vacates immediately starting from `curr_time`.
        curr_time: Current UTC timestamp.

    Returns:
        An `ApplyRotationSlotUnassignResult`, or `None` if the rotation or slot does not exist.
    """
    return await handle_apply_rotation_slot_unassign(
        rotation_id=rotation_id,
        server_id=server_id,
        slot_id=slot_id,
        target_utc=target_utc,
        is_now=is_now,
        curr_time=curr_time,
    )


async def apply_rotation_slot_swap(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    slot_a_id: UUIDInput,
    slot_b_id: UUIDInput,
    curr_time: datetime,
) -> ApplyRotationSlotSwapResult | None:
    """Immediately swaps active contiguous shift chains between two slots in a running rotation.

    Args:
        rotation_id: Rotation UUID primary key.
        server_id: Server Discord snowflake ID.
        slot_a_id: First slot UUID primary key.
        slot_b_id: Second distinct slot UUID primary key.
        curr_time: Current UTC swap timestamp.

    Returns:
        An `ApplyRotationSlotSwapResult`, or `None` if the rotation or either slot does not exist.
    """
    return await handle_apply_rotation_slot_swap(
        rotation_id=rotation_id,
        server_id=server_id,
        slot_a_id=slot_a_id,
        slot_b_id=slot_b_id,
        curr_time=curr_time,
    )
