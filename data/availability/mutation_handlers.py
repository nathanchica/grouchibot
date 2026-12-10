from collections.abc import Sequence
from dataclasses import replace
from datetime import date, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from data.availability import executors
from data.availability.cache import invalidate_user_availability_cache, invalidate_users_availability_cache
from data.availability.constants import (
    USER_MAX_AVAILABILITY_OVERRIDES,
    AvailabilityClearScope,
    AvailabilityOverrideMode,
)
from data.availability.models import UserAvailabilityProfile
from data.availability.types import (
    AvailabilityOverride,
    ClearUserAvailabilityResult,
    DeleteExpiredAvailabilityOverridesResult,
    ReplaceAvailabilityOverridesResult,
    ReplaceWeeklyAvailabilityResult,
    UpdateAvailabilityOverrideModesResult,
    UpsertAvailabilityOverridesResult,
    UserAvailabilitySnapshot,
    WeeklyAvailabilityWindow,
)
from data.availability.validators import (
    ClearUserAvailabilityInput,
    DeleteExpiredAvailabilityOverridesInput,
    ReplaceAvailabilityOverridesInput,
    ReplaceWeeklyAvailabilityInput,
    UpdateAvailabilityOverrideModesInput,
    UpsertAvailabilityOverridesInput,
    coalesce_override_windows,
)
from data.common.errors import (
    UserAvailabilityDayOffModeError,
    UserAvailabilityOverrideCapacityError,
    UserTimezoneRequiredError,
)
from data.common.retry import run_transaction
from data.common.types import SnowflakeInput
from data.user_settings import executors as user_settings_executors
from data.user_settings.models import UserSettings


async def _lock_user_settings_with_timezone(*, session: AsyncSession, user_id: int) -> UserSettings:
    settings = await user_settings_executors.lock_user_settings_for_update(session=session, user_id=user_id)
    if settings is None or settings.timezone is None:
        raise UserTimezoneRequiredError(user_id=user_id)
    return settings


async def _load_existing_snapshot(*, session: AsyncSession, user_id: int) -> tuple[bool, UserAvailabilitySnapshot]:
    profile = await executors.select_user_availability_profile(session=session, user_id=user_id)
    if profile is None:
        return False, UserAvailabilitySnapshot(user_id=user_id)
    return True, profile.to_snapshot()


def _snapshot_from_profile(
    *,
    profile: UserAvailabilityProfile,
    weekly_windows: tuple[WeeklyAvailabilityWindow, ...],
    overrides: tuple[AvailabilityOverride, ...],
) -> UserAvailabilitySnapshot:
    return UserAvailabilitySnapshot(
        user_id=profile.user_id,
        created_at=profile.created_at,
        updated_at=profile.updated_at,
        weekly_windows=weekly_windows,
        overrides=overrides,
    )


def _resolve_incoming_override(
    *,
    prior: AvailabilityOverride | None,
    incoming: AvailabilityOverride,
    merge_add: bool,
) -> AvailabilityOverride:
    if (
        merge_add
        and prior is not None
        and prior.override_mode == AvailabilityOverrideMode.ADD
        and incoming.override_mode == AvailabilityOverrideMode.ADD
    ):
        merged_windows = coalesce_override_windows(
            windows=(*prior.windows, *incoming.windows),
            override_date=incoming.override_date,
        )
        return replace(incoming, windows=merged_windows)
    return incoming


async def handle_replace_weekly_availability(
    *,
    user_id: SnowflakeInput,
    windows: Sequence[WeeklyAvailabilityWindow],
    curr_time: datetime,
) -> ReplaceWeeklyAvailabilityResult:
    """Validates weekly windows, enforces timezone prerequisite, replaces weekly rows, and invalidates cache."""
    params = ReplaceWeeklyAvailabilityInput(
        user_id=user_id,
        windows=windows,  # type: ignore[arg-type]
        curr_time=curr_time,
    )

    async def _write(session: AsyncSession) -> ReplaceWeeklyAvailabilityResult:
        await _lock_user_settings_with_timezone(session=session, user_id=params.user_id)
        has_profile, existing = await _load_existing_snapshot(session=session, user_id=params.user_id)

        if not params.windows and not existing.overrides:
            if not has_profile:
                return ReplaceWeeklyAvailabilityResult(availability=existing, changed=False, profile_deleted=False)
            profile_deleted = await executors.delete_user_availability_profile_row(
                session=session,
                user_id=params.user_id,
            )
            return ReplaceWeeklyAvailabilityResult(
                availability=UserAvailabilitySnapshot(user_id=params.user_id),
                changed=profile_deleted or bool(existing.weekly_windows),
                profile_deleted=profile_deleted,
            )

        if existing.weekly_windows == params.windows:
            return ReplaceWeeklyAvailabilityResult(availability=existing, changed=False, profile_deleted=False)

        profile = await executors.upsert_user_availability_profile_row(
            session=session,
            user_id=params.user_id,
            curr_time=params.curr_time,
        )
        if existing.weekly_windows:
            await executors.delete_user_availability_window_rows(session=session, user_id=params.user_id)
        if params.windows:
            await executors.insert_user_availability_window_rows(
                session=session,
                user_id=params.user_id,
                windows=params.windows,
            )
        updated = _snapshot_from_profile(
            profile=profile,
            weekly_windows=params.windows,
            overrides=existing.overrides,
        )
        return ReplaceWeeklyAvailabilityResult(availability=updated, changed=True, profile_deleted=False)

    try:
        return await run_transaction(_write, idempotent=True)
    finally:
        invalidate_user_availability_cache(user_id=params.user_id)


async def handle_replace_availability_overrides(
    *,
    user_id: SnowflakeInput,
    overrides: Sequence[AvailabilityOverride],
    curr_time: datetime,
) -> ReplaceAvailabilityOverridesResult:
    """Validates special-date overrides, enforces timezone & capacity, replaces override rows, and invalidates cache."""
    params = ReplaceAvailabilityOverridesInput(
        user_id=user_id,
        overrides=overrides,  # type: ignore[arg-type]
        curr_time=curr_time,
    )

    async def _write(session: AsyncSession) -> ReplaceAvailabilityOverridesResult:
        await _lock_user_settings_with_timezone(session=session, user_id=params.user_id)
        has_profile, existing = await _load_existing_snapshot(session=session, user_id=params.user_id)

        if len(params.overrides) > USER_MAX_AVAILABILITY_OVERRIDES:
            raise UserAvailabilityOverrideCapacityError(
                max_overrides=USER_MAX_AVAILABILITY_OVERRIDES,
                current_count=len(existing.overrides),
                requested_count=len(params.overrides),
            )

        if not params.overrides and not existing.weekly_windows:
            if not has_profile:
                return ReplaceAvailabilityOverridesResult(availability=existing, changed=False, profile_deleted=False)
            profile_deleted = await executors.delete_user_availability_profile_row(
                session=session,
                user_id=params.user_id,
            )
            return ReplaceAvailabilityOverridesResult(
                availability=UserAvailabilitySnapshot(user_id=params.user_id),
                changed=profile_deleted or bool(existing.overrides),
                profile_deleted=profile_deleted,
            )

        if existing.overrides == params.overrides:
            return ReplaceAvailabilityOverridesResult(availability=existing, changed=False, profile_deleted=False)

        profile = await executors.upsert_user_availability_profile_row(
            session=session,
            user_id=params.user_id,
            curr_time=params.curr_time,
        )
        if not params.overrides:
            if existing.overrides:
                await executors.delete_user_availability_override_rows(session=session, user_id=params.user_id)
        else:
            existing_by_date = {override.override_date: override for override in existing.overrides}
            incoming_dates = {override.override_date for override in params.overrides}
            removed_dates = [
                override.override_date
                for override in existing.overrides
                if override.override_date not in incoming_dates
            ]
            changed_overrides = [
                override for override in params.overrides if existing_by_date.get(override.override_date) != override
            ]
            if removed_dates:
                await executors.delete_user_availability_override_rows(
                    session=session,
                    user_id=params.user_id,
                    override_dates=removed_dates,
                )
            if changed_overrides:
                await executors.upsert_user_availability_override_rows(
                    session=session,
                    user_id=params.user_id,
                    overrides=changed_overrides,
                )
        updated = _snapshot_from_profile(
            profile=profile,
            weekly_windows=existing.weekly_windows,
            overrides=params.overrides,
        )
        return ReplaceAvailabilityOverridesResult(availability=updated, changed=True, profile_deleted=False)

    try:
        return await run_transaction(_write, idempotent=True)
    finally:
        invalidate_user_availability_cache(user_id=params.user_id)


async def handle_upsert_availability_overrides(
    *,
    user_id: SnowflakeInput,
    overrides: Sequence[AvailabilityOverride],
    curr_time: datetime,
    merge_add: bool = True,
    prune_before_date: date | None = None,
) -> UpsertAvailabilityOverridesResult:
    """Upserts one or more special-date overrides, optionally merging `ADD` windows and pruning expired dates."""
    params = UpsertAvailabilityOverridesInput(
        user_id=user_id,
        overrides=overrides,  # type: ignore[arg-type]
        curr_time=curr_time,
        merge_add=merge_add,
        prune_before_date=prune_before_date,
    )

    async def _write(session: AsyncSession) -> UpsertAvailabilityOverridesResult:
        await _lock_user_settings_with_timezone(session=session, user_id=params.user_id)
        _, existing = await _load_existing_snapshot(session=session, user_id=params.user_id)

        active_by_date: dict[date, AvailabilityOverride] = {}
        expired_count = 0
        for existing_override in existing.overrides:
            if params.prune_before_date is not None and existing_override.override_date < params.prune_before_date:
                expired_count += 1
            else:
                active_by_date[existing_override.override_date] = existing_override

        resulting_by_date = dict(active_by_date)
        affected: list[AvailabilityOverride] = []
        changed_upserts: list[AvailabilityOverride] = []
        new_date_count = 0

        for incoming in params.overrides:
            prior = active_by_date.get(incoming.override_date)
            if prior is None:
                new_date_count += 1
            resolved = _resolve_incoming_override(
                prior=prior,
                incoming=incoming,
                merge_add=params.merge_add,
            )
            resulting_by_date[resolved.override_date] = resolved
            affected.append(resolved)
            if prior != resolved:
                changed_upserts.append(resolved)

        if len(resulting_by_date) > USER_MAX_AVAILABILITY_OVERRIDES:
            raise UserAvailabilityOverrideCapacityError(
                max_overrides=USER_MAX_AVAILABILITY_OVERRIDES,
                current_count=len(active_by_date),
                requested_count=new_date_count,
            )

        affected_tuple = tuple(affected)
        if expired_count == 0 and not changed_upserts:
            return UpsertAvailabilityOverridesResult(
                availability=existing,
                affected_overrides=affected_tuple,
                changed=False,
                expired_pruned=0,
            )

        final_overrides = tuple(resulting_by_date[target_date] for target_date in sorted(resulting_by_date))
        profile = await executors.upsert_user_availability_profile_row(
            session=session,
            user_id=params.user_id,
            curr_time=params.curr_time,
        )
        expired_pruned = 0
        if expired_count > 0 and params.prune_before_date is not None:
            expired_pruned = await executors.delete_user_availability_override_rows(
                session=session,
                user_id=params.user_id,
                before_date=params.prune_before_date,
            )
        if changed_upserts:
            await executors.upsert_user_availability_override_rows(
                session=session,
                user_id=params.user_id,
                overrides=changed_upserts,
            )

        updated = _snapshot_from_profile(
            profile=profile,
            weekly_windows=existing.weekly_windows,
            overrides=final_overrides,
        )
        return UpsertAvailabilityOverridesResult(
            availability=updated,
            affected_overrides=affected_tuple,
            changed=True,
            expired_pruned=expired_pruned,
        )

    try:
        return await run_transaction(_write, idempotent=True)
    finally:
        invalidate_user_availability_cache(user_id=params.user_id)


async def handle_update_availability_override_modes(
    *,
    user_id: SnowflakeInput,
    override_dates: Sequence[date],
    override_mode: AvailabilityOverrideMode | str,
    curr_time: datetime,
) -> UpdateAvailabilityOverrideModesResult:
    """Updates `override_mode` on existing override dates without modifying their windows."""
    params = UpdateAvailabilityOverrideModesInput(
        user_id=user_id,
        override_dates=override_dates,  # type: ignore[arg-type]
        override_mode=override_mode,  # type: ignore[arg-type]
        curr_time=curr_time,
    )

    async def _write(session: AsyncSession) -> UpdateAvailabilityOverrideModesResult:
        await _lock_user_settings_with_timezone(session=session, user_id=params.user_id)
        _, existing = await _load_existing_snapshot(session=session, user_id=params.user_id)

        existing_by_date = {override.override_date: override for override in existing.overrides}
        found_overrides: list[AvailabilityOverride] = []
        missing_dates: list[date] = []
        for target_date in params.override_dates:
            found = existing_by_date.get(target_date)
            if found is None:
                missing_dates.append(target_date)
            else:
                found_overrides.append(found)

        if params.override_mode == AvailabilityOverrideMode.ADD:
            day_off_dates = tuple(override.override_date for override in found_overrides if not override.windows)
            if day_off_dates:
                raise UserAvailabilityDayOffModeError(override_dates=day_off_dates)

        dates_to_update = [
            override.override_date for override in found_overrides if override.override_mode != params.override_mode
        ]
        if not dates_to_update:
            return UpdateAvailabilityOverrideModesResult(
                availability=existing,
                updated_overrides=tuple(found_overrides),
                missing_dates=tuple(missing_dates),
                changed=False,
            )

        await executors.update_user_availability_override_mode_rows(
            session=session,
            user_id=params.user_id,
            override_dates=dates_to_update,
            override_mode=params.override_mode,
        )
        profile = await executors.upsert_user_availability_profile_row(
            session=session,
            user_id=params.user_id,
            curr_time=params.curr_time,
        )

        dates_updated_set = set(dates_to_update)
        updated_by_date = {
            override.override_date: (
                replace(override, override_mode=params.override_mode)
                if override.override_date in dates_updated_set
                else override
            )
            for override in existing.overrides
        }
        new_overrides = tuple(updated_by_date[target_date] for target_date in sorted(updated_by_date))
        updated_found = tuple(updated_by_date[override.override_date] for override in found_overrides)
        updated_snapshot = _snapshot_from_profile(
            profile=profile,
            weekly_windows=existing.weekly_windows,
            overrides=new_overrides,
        )
        return UpdateAvailabilityOverrideModesResult(
            availability=updated_snapshot,
            updated_overrides=updated_found,
            missing_dates=tuple(missing_dates),
            changed=True,
        )

    try:
        return await run_transaction(_write, idempotent=True)
    finally:
        invalidate_user_availability_cache(user_id=params.user_id)


async def handle_clear_user_availability(
    *,
    user_id: SnowflakeInput,
    curr_time: datetime,
    scope: AvailabilityClearScope | str = AvailabilityClearScope.ALL,
) -> ClearUserAvailabilityResult:
    """Clears weekly, special, or all saved availability for `user_id` and invalidates cache."""
    params = ClearUserAvailabilityInput(
        user_id=user_id,
        curr_time=curr_time,
        scope=scope,  # type: ignore[arg-type]
    )

    async def _write(session: AsyncSession) -> ClearUserAvailabilityResult:
        settings = await user_settings_executors.lock_user_settings_for_update(
            session=session,
            user_id=params.user_id,
        )
        if settings is None:
            return ClearUserAvailabilityResult(
                availability=UserAvailabilitySnapshot(user_id=params.user_id),
                scope=params.scope,
                weekly_windows_deleted=0,
                overrides_deleted=0,
                profile_deleted=False,
            )

        has_profile, existing = await _load_existing_snapshot(session=session, user_id=params.user_id)
        if not has_profile:
            return ClearUserAvailabilityResult(
                availability=existing,
                scope=params.scope,
                weekly_windows_deleted=0,
                overrides_deleted=0,
                profile_deleted=False,
            )

        clear_weekly = params.scope in {AvailabilityClearScope.ALL, AvailabilityClearScope.WEEKLY}
        clear_special = params.scope in {AvailabilityClearScope.ALL, AvailabilityClearScope.SPECIAL}
        remaining_weekly = () if clear_weekly else existing.weekly_windows
        remaining_overrides = () if clear_special else existing.overrides

        if not remaining_weekly and not remaining_overrides:
            profile_deleted = await executors.delete_user_availability_profile_row(
                session=session,
                user_id=params.user_id,
            )
            return ClearUserAvailabilityResult(
                availability=UserAvailabilitySnapshot(user_id=params.user_id),
                scope=params.scope,
                weekly_windows_deleted=len(existing.weekly_windows) if profile_deleted else 0,
                overrides_deleted=len(existing.overrides) if profile_deleted else 0,
                profile_deleted=profile_deleted,
            )

        weekly_deleted = (
            await executors.delete_user_availability_window_rows(session=session, user_id=params.user_id)
            if clear_weekly and existing.weekly_windows
            else 0
        )
        overrides_deleted = (
            await executors.delete_user_availability_override_rows(session=session, user_id=params.user_id)
            if clear_special and existing.overrides
            else 0
        )
        if weekly_deleted > 0 or overrides_deleted > 0:
            profile = await executors.upsert_user_availability_profile_row(
                session=session,
                user_id=params.user_id,
                curr_time=params.curr_time,
            )
            updated = _snapshot_from_profile(
                profile=profile,
                weekly_windows=remaining_weekly,
                overrides=remaining_overrides,
            )
        else:
            updated = existing

        return ClearUserAvailabilityResult(
            availability=updated,
            scope=params.scope,
            weekly_windows_deleted=weekly_deleted,
            overrides_deleted=overrides_deleted,
            profile_deleted=False,
        )

    try:
        return await run_transaction(_write, idempotent=False)
    finally:
        invalidate_user_availability_cache(user_id=params.user_id)


async def handle_delete_expired_availability_overrides(
    *,
    cutoff_date: date,
) -> DeleteExpiredAvailabilityOverridesResult:
    """Deletes expired overrides strictly before `cutoff_date`, prunes empty profiles, and invalidates caches."""
    params = DeleteExpiredAvailabilityOverridesInput(cutoff_date=cutoff_date)
    invalidated_user_ids: set[int] = set()

    async def _write(session: AsyncSession) -> DeleteExpiredAvailabilityOverridesResult:
        candidate_user_ids = await executors.select_expired_availability_override_user_ids(
            session=session,
            cutoff_date=params.cutoff_date,
        )
        if not candidate_user_ids:
            return DeleteExpiredAvailabilityOverridesResult(
                overrides_deleted=0,
                profiles_deleted=0,
                affected_user_ids=(),
            )

        locked_user_ids = await user_settings_executors.lock_user_settings_rows_for_update(
            session=session,
            user_ids=candidate_user_ids,
        )
        if not locked_user_ids:
            return DeleteExpiredAvailabilityOverridesResult(
                overrides_deleted=0,
                profiles_deleted=0,
                affected_user_ids=(),
            )

        deleted_override_user_ids = await executors.delete_expired_availability_override_rows(
            session=session,
            user_ids=locked_user_ids,
            cutoff_date=params.cutoff_date,
        )
        affected_user_ids = tuple(sorted(set(deleted_override_user_ids)))
        invalidated_user_ids.update(affected_user_ids)

        profiles_deleted = (
            await executors.delete_empty_availability_profile_rows(
                session=session,
                user_ids=affected_user_ids,
            )
            if affected_user_ids
            else 0
        )
        return DeleteExpiredAvailabilityOverridesResult(
            overrides_deleted=len(deleted_override_user_ids),
            profiles_deleted=profiles_deleted,
            affected_user_ids=affected_user_ids,
        )

    try:
        return await run_transaction(_write, idempotent=False)
    finally:
        if invalidated_user_ids:
            invalidate_users_availability_cache(user_ids=invalidated_user_ids)
