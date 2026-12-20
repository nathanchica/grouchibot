from collections.abc import Sequence
from datetime import date, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from data.availability import executors
from data.availability.cache import invalidate_user_availability_cache, invalidate_users_availability_cache
from data.availability.constants import (
    USER_MAX_AVAILABILITY_OVERRIDES,
    AvailabilityClearScope,
)
from data.availability.models import UserAvailabilityProfile
from data.availability.types import (
    AvailabilityOverride,
    ClearUserAvailabilityResult,
    DeleteExpiredAvailabilityOverridesResult,
    ReplaceAvailabilityOverridesResult,
    ReplaceWeeklyAvailabilityResult,
    SetUserAvailabilityPausedResult,
    UserAvailabilitySnapshot,
    WeeklyAvailabilityWindow,
)
from data.availability.validators import (
    ClearUserAvailabilityInput,
    DeleteExpiredAvailabilityOverridesInput,
    ReplaceAvailabilityOverridesInput,
    ReplaceWeeklyAvailabilityInput,
    SetUserAvailabilityPausedInput,
)
from data.common.errors import (
    UserAvailabilityOverrideCapacityError,
    UserTimezoneRequiredError,
)
from data.common.retry import run_transaction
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
        is_paused=bool(profile.is_paused),
    )


async def handle_replace_weekly_availability(
    *,
    user_id: int,
    windows: Sequence[WeeklyAvailabilityWindow],
    curr_time: datetime,
) -> ReplaceWeeklyAvailabilityResult:
    """Validates weekly windows, enforces timezone prerequisite, replaces weekly rows, and invalidates cache."""
    # Pass raw windows through model_validate so Pydantic rejects strings/mappings via coerce_non_string_iterable.
    params = ReplaceWeeklyAvailabilityInput.model_validate(
        {
            "user_id": user_id,
            "windows": windows,
            "curr_time": curr_time,
        }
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
    user_id: int,
    overrides: Sequence[AvailabilityOverride],
    curr_time: datetime,
) -> ReplaceAvailabilityOverridesResult:
    """Validates special-date overrides, enforces timezone & capacity, replaces override rows, and invalidates cache."""
    params = ReplaceAvailabilityOverridesInput.model_validate(
        {
            "user_id": user_id,
            "overrides": overrides,
            "curr_time": curr_time,
        }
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


async def handle_clear_user_availability(
    *,
    user_id: int,
    curr_time: datetime,
    scope: AvailabilityClearScope = AvailabilityClearScope.ALL,
) -> ClearUserAvailabilityResult:
    """Clears weekly, special, or all saved availability for `user_id` and invalidates cache."""
    params = ClearUserAvailabilityInput(
        user_id=user_id,
        curr_time=curr_time,
        scope=scope,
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


async def handle_set_user_availability_paused(
    *,
    user_id: int,
    is_paused: bool,
    curr_time: datetime,
) -> SetUserAvailabilityPausedResult:
    """Validates inputs, toggles `is_paused` on an existing availability profile, and invalidates cache."""
    params = SetUserAvailabilityPausedInput(
        user_id=user_id,
        is_paused=is_paused,
        curr_time=curr_time,
    )

    async def _write(session: AsyncSession) -> SetUserAvailabilityPausedResult:
        settings = await user_settings_executors.lock_user_settings_for_update(
            session=session,
            user_id=params.user_id,
        )
        if settings is None:
            return SetUserAvailabilityPausedResult(
                availability=UserAvailabilitySnapshot(user_id=params.user_id),
                changed=False,
                has_profile=False,
            )

        has_profile, existing = await _load_existing_snapshot(session=session, user_id=params.user_id)
        if not has_profile:
            return SetUserAvailabilityPausedResult(
                availability=existing,
                changed=False,
                has_profile=False,
            )

        if existing.is_paused == params.is_paused:
            return SetUserAvailabilityPausedResult(
                availability=existing,
                changed=False,
                has_profile=True,
            )

        profile = await executors.update_user_availability_profile_row(
            session=session,
            user_id=params.user_id,
            is_paused=params.is_paused,
            curr_time=params.curr_time,
        )
        if profile is None:
            return SetUserAvailabilityPausedResult(
                availability=UserAvailabilitySnapshot(user_id=params.user_id),
                changed=False,
                has_profile=False,
            )

        updated = _snapshot_from_profile(
            profile=profile,
            weekly_windows=existing.weekly_windows,
            overrides=existing.overrides,
        )
        return SetUserAvailabilityPausedResult(
            availability=updated,
            changed=True,
            has_profile=True,
        )

    try:
        return await run_transaction(_write, idempotent=False)
    finally:
        invalidate_user_availability_cache(user_id=params.user_id)
