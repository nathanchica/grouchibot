from collections.abc import Sequence
from datetime import date, datetime

from data.availability.constants import AvailabilityClearScope
from data.availability.mutation_handlers import (
    handle_clear_user_availability,
    handle_delete_expired_availability_overrides,
    handle_replace_availability_overrides,
    handle_replace_weekly_availability,
    handle_set_user_availability_paused,
)
from data.availability.types import (
    AvailabilityOverride,
    ClearUserAvailabilityResult,
    DeleteExpiredAvailabilityOverridesResult,
    ReplaceAvailabilityOverridesResult,
    ReplaceWeeklyAvailabilityResult,
    SetUserAvailabilityPausedResult,
    WeeklyAvailabilityWindow,
)
from data.common.types import SnowflakeInput


async def replace_weekly_availability(
    *,
    user_id: SnowflakeInput,
    windows: Sequence[WeeklyAvailabilityWindow],
    curr_time: datetime,
) -> ReplaceWeeklyAvailabilityResult:
    """Replaces a user's recurring weekly availability windows atomically.

    Args:
        user_id: User Discord snowflake ID.
        windows: Sequence of recurring weekly windows (coalesced and sorted automatically).
        curr_time: Current UTC timestamp written to `created_at`/`updated_at`.

    Returns:
        `ReplaceWeeklyAvailabilityResult` describing the persisted snapshot and whether data changed.
    """
    return await handle_replace_weekly_availability(
        user_id=user_id,
        windows=windows,
        curr_time=curr_time,
    )


async def replace_availability_overrides(
    *,
    user_id: SnowflakeInput,
    overrides: Sequence[AvailabilityOverride],
    curr_time: datetime,
) -> ReplaceAvailabilityOverridesResult:
    """Replaces all special-date availability overrides for a user atomically.

    Args:
        user_id: User Discord snowflake ID.
        overrides: Sequence of special-date overrides (unique by `override_date`).
        curr_time: Current UTC timestamp written to `created_at`/`updated_at`.

    Returns:
        `ReplaceAvailabilityOverridesResult` describing the persisted snapshot and whether data changed.
    """
    return await handle_replace_availability_overrides(
        user_id=user_id,
        overrides=overrides,
        curr_time=curr_time,
    )


async def clear_user_availability(
    *,
    user_id: SnowflakeInput,
    curr_time: datetime,
    scope: AvailabilityClearScope | str = AvailabilityClearScope.ALL,
) -> ClearUserAvailabilityResult:
    """Clears weekly, special, or all saved availability for a user.

    Args:
        user_id: User Discord snowflake ID.
        curr_time: Current UTC timestamp written to `updated_at` when partial data remains.
        scope: Scope to clear (`'all'`, `'weekly'`, or `'special'`).

    Returns:
        `ClearUserAvailabilityResult` with deleted counts and resulting availability snapshot.
    """
    return await handle_clear_user_availability(
        user_id=user_id,
        curr_time=curr_time,
        scope=scope,
    )


async def delete_expired_availability_overrides(
    *,
    cutoff_date: date,
) -> DeleteExpiredAvailabilityOverridesResult:
    """Sweeps expired availability overrides strictly before `cutoff_date` and prunes empty profiles.

    Args:
        cutoff_date: Exclusive upper date bound (`override_date < cutoff_date`).

    Returns:
        `DeleteExpiredAvailabilityOverridesResult` with deleted row counts and affected user IDs.
    """
    return await handle_delete_expired_availability_overrides(cutoff_date=cutoff_date)


async def set_user_availability_paused(
    *,
    user_id: SnowflakeInput,
    is_paused: bool,
    curr_time: datetime,
) -> SetUserAvailabilityPausedResult:
    """Pauses or unpauses an existing saved availability profile for a user.

    Args:
        user_id: User Discord snowflake ID.
        is_paused: Target paused state (`True` to pause, `False` to unpause).
        curr_time: Current UTC timestamp written to `updated_at` when state changes.

    Returns:
        `SetUserAvailabilityPausedResult` with the resulting snapshot and change status.
    """
    return await handle_set_user_availability_paused(
        user_id=user_id,
        is_paused=is_paused,
        curr_time=curr_time,
    )
