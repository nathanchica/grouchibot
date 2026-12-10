from collections.abc import Sequence
from datetime import date, datetime

from data.availability.constants import AvailabilityClearScope, AvailabilityOverrideMode
from data.availability.mutation_handlers import (
    handle_clear_user_availability,
    handle_delete_expired_availability_overrides,
    handle_replace_availability_overrides,
    handle_replace_weekly_availability,
    handle_update_availability_override_modes,
    handle_upsert_availability_overrides,
)
from data.availability.types import (
    AvailabilityOverride,
    ClearUserAvailabilityResult,
    DeleteExpiredAvailabilityOverridesResult,
    ReplaceAvailabilityOverridesResult,
    ReplaceWeeklyAvailabilityResult,
    UpdateAvailabilityOverrideModesResult,
    UpsertAvailabilityOverridesResult,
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


async def upsert_availability_overrides(
    *,
    user_id: SnowflakeInput,
    overrides: Sequence[AvailabilityOverride],
    curr_time: datetime,
    merge_add: bool = True,
    prune_before_date: date | None = None,
) -> UpsertAvailabilityOverridesResult:
    """Upserts one or more special-date overrides while preserving other active dates.

    Args:
        user_id: User Discord snowflake ID.
        overrides: Non-empty sequence of special-date overrides to upsert.
        curr_time: Current UTC timestamp written to `created_at`/`updated_at`.
        merge_add: Whether incoming `ADD` overrides union with existing `ADD` overrides on the same date.
        prune_before_date: Optional exclusive local date bound to prune expired overrides before enforcing capacity.

    Returns:
        `UpsertAvailabilityOverridesResult` with the updated snapshot, affected overrides, and pruned count.
    """
    return await handle_upsert_availability_overrides(
        user_id=user_id,
        overrides=overrides,
        curr_time=curr_time,
        merge_add=merge_add,
        prune_before_date=prune_before_date,
    )


async def update_availability_override_modes(
    *,
    user_id: SnowflakeInput,
    override_dates: Sequence[date],
    override_mode: AvailabilityOverrideMode | str,
    curr_time: datetime,
) -> UpdateAvailabilityOverrideModesResult:
    """Updates `override_mode` on existing special-date overrides without modifying their windows.

    Args:
        user_id: User Discord snowflake ID.
        override_dates: Non-empty sequence of local calendar dates to update.
        override_mode: Target `AvailabilityOverrideMode` (`'replace'` or `'add'`).
        curr_time: Current UTC timestamp written to `updated_at`.

    Returns:
        `UpdateAvailabilityOverrideModesResult` with all matched overrides in their resulting state,
        missing dates, and change status.
    """
    return await handle_update_availability_override_modes(
        user_id=user_id,
        override_dates=override_dates,
        override_mode=override_mode,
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
