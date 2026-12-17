from collections.abc import Iterable
from datetime import datetime

from data.common.types import SnowflakeInput, UUIDInput
from data.rotation.mutation_handlers.scheduling import (
    handle_start_rotation_schedule,
    handle_stop_rotation_schedule,
    handle_sync_rotation_shifts,
)
from data.rotation.types import (
    RotationShiftEndUpdate,
    RotationShiftWrite,
    StartRotationResult,
    StopRotationResult,
    SyncRotationShiftsResult,
)


async def sync_rotation_shifts(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    curr_time: datetime,
    horizon_end_utc: datetime | None = None,
    delete_shift_ids: Iterable[UUIDInput] = (),
    end_updates: Iterable[RotationShiftEndUpdate] = (),
    new_shifts: Iterable[RotationShiftWrite] = (),
) -> SyncRotationShiftsResult | None:
    """Applies a GiST-safe shift diff and optional horizon update to a running rotation.

    Args:
        rotation_id: Rotation UUID primary key.
        server_id: Server Discord snowflake ID.
        curr_time: Current UTC timestamp written to shift and rotation `updated_at` columns.
        horizon_end_utc: Optional new exclusive schedule horizon end in UTC.
        delete_shift_ids: Unlocked shift UUIDs in `rotation_id` to delete.
        end_updates: In-place `end_utc` trims or extensions for existing shifts in `rotation_id`.
        new_shifts: New shift descriptors to insert into `rotation_shifts`.

    Returns:
        A `SyncRotationShiftsResult`, or `None` if the rotation does not exist.
    """
    return await handle_sync_rotation_shifts(
        rotation_id=rotation_id,
        server_id=server_id,
        curr_time=curr_time,
        horizon_end_utc=horizon_end_utc,
        delete_shift_ids=delete_shift_ids,
        end_updates=end_updates,
        new_shifts=new_shifts,
    )


async def start_rotation_schedule(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    started_at: datetime,
    horizon_end_utc: datetime,
    new_shifts: Iterable[RotationShiftWrite] = (),
) -> StartRotationResult | None:
    """Starts a stopped rotation atomically, clears pre-start seeds, and inserts initial shifts.

    Args:
        rotation_id: Rotation UUID primary key.
        server_id: Server Discord snowflake ID.
        started_at: Current UTC timestamp when the rotation starts.
        horizon_end_utc: Initial exclusive schedule horizon end in UTC.
        new_shifts: Initial shift descriptors materialized for the start horizon.

    Returns:
        A `StartRotationResult`, or `None` if the rotation does not exist.
    """
    return await handle_start_rotation_schedule(
        rotation_id=rotation_id,
        server_id=server_id,
        started_at=started_at,
        horizon_end_utc=horizon_end_utc,
        new_shifts=new_shifts,
    )


async def stop_rotation_schedule(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    curr_time: datetime,
    allow_already_stopped: bool = False,
) -> StopRotationResult | None:
    """Stops a running rotation atomically, truncating active shifts and cleaning up state.

    Args:
        rotation_id: Rotation UUID primary key.
        server_id: Server Discord snowflake ID.
        curr_time: Current UTC stop timestamp.
        allow_already_stopped: If `True`, returns a `was_running=False` no-op when already stopped.

    Returns:
        A `StopRotationResult`, or `None` if the rotation does not exist.
    """
    return await handle_stop_rotation_schedule(
        rotation_id=rotation_id,
        server_id=server_id,
        curr_time=curr_time,
        allow_already_stopped=allow_already_stopped,
    )
