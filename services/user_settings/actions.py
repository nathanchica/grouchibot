import asyncio
from datetime import datetime

from data.availability.queries import get_user_availability
from data.availability.types import UserAvailabilitySnapshot
from data.metrics.constants import MetricName
from data.user_settings.mutations import update_user_settings
from data.user_settings.queries import get_user_settings
from domain.timezone import (
    MAX_TIMEZONE_AUTOCOMPLETE_RESULTS,
    InvalidTimezoneError,
    TimezoneInfo,
    get_timezone_info,
    resolve_timezone,
    search_timezones,
)
from domain.user_settings.errors import UserSettingsError
from domain.user_settings.models import TimezoneClearImpact
from services.availability.projection import has_active_overrides
from services.availability.types import DEFAULT_AVAILABILITY_LOCKS
from services.common import resolve_action_now, resolve_now
from services.context import GuildContext, UserTarget, resolve_user_target_id
from services.metrics import record_user_scoped_metric
from services.rotation_hooks import notify_rotation_user_updated
from services.user_settings.types import (
    UpdateTimezoneResult,
    UserSettingsSnapshot,
)
from utils.lock import KeyedAsyncLock


def _summarize_active_availability(
    *,
    snapshot: UserAvailabilitySnapshot,
    timezone_info: TimezoneInfo | None,
) -> tuple[bool, bool]:
    has_weekly = snapshot.has_weekly_windows
    has_active_ov = (
        has_active_overrides(overrides=snapshot.overrides, local_now=timezone_info.local_time)
        if timezone_info is not None
        else False
    )
    return has_weekly, has_active_ov


async def load_user_settings(
    *,
    user: UserTarget,
    use_cache: bool = True,
    curr_time: datetime | None = None,
) -> UserSettingsSnapshot:
    """Loads a user's settings and resolves display metadata for configured values."""
    user_id = resolve_user_target_id(target=user)
    curr_time = resolve_now(curr_time=curr_time)
    settings = await get_user_settings(user_id=user_id, use_cache=use_cache)
    tz_info = get_timezone_info(iana=settings.timezone, curr_time=curr_time) if settings.timezone is not None else None
    return UserSettingsSnapshot(settings=settings, timezone_info=tz_info)


async def inspect_timezone_clear_impact(
    *,
    user: UserTarget,
    curr_time: datetime | None = None,
) -> TimezoneClearImpact:
    """Inspects whether clearing `user`'s timezone would delete active or saved availability."""
    user_id = resolve_user_target_id(target=user)
    curr_time = resolve_now(curr_time=curr_time)
    settings, availability = await asyncio.gather(
        get_user_settings(user_id=user_id, use_cache=False),
        get_user_availability(user_id=user_id, use_cache=False),
    )
    tz_info = get_timezone_info(iana=settings.timezone, curr_time=curr_time) if settings.timezone is not None else None
    has_weekly, has_active_ov = _summarize_active_availability(
        snapshot=availability,
        timezone_info=tz_info,
    )
    return TimezoneClearImpact(
        user_id=user_id,
        current_timezone=settings.timezone,
        timezone_info=tz_info,
        has_weekly_windows=has_weekly,
        has_active_overrides=has_active_ov,
        has_any_availability_rows=availability.has_availability,
    )


async def set_user_timezone(
    *,
    user: UserTarget,
    raw_timezone: str | None,
    ctx: GuildContext | None = None,
    curr_time: datetime | None = None,
    locks: KeyedAsyncLock[int] = DEFAULT_AVAILABILITY_LOCKS,
) -> UpdateTimezoneResult:
    """Validates and persists a user's timezone from friendly input."""
    user_id = resolve_user_target_id(target=user)
    curr_time = resolve_action_now(curr_time=curr_time, ctx=ctx)

    try:
        canonical_tz = resolve_timezone(raw_timezone=raw_timezone, curr_time=curr_time)
    except InvalidTimezoneError as err:
        raise UserSettingsError.from_timezone_error(error=err) from err

    async with locks.acquire(user_id):
        current, availability = await asyncio.gather(
            get_user_settings(user_id=user_id, use_cache=False),
            get_user_availability(user_id=user_id, use_cache=False),
        )
        previous_timezone = current.timezone
        saved = await update_user_settings(
            user_id=user_id,
            curr_time=curr_time,
            timezone=canonical_tz,
        )

    tz_info = get_timezone_info(iana=canonical_tz, curr_time=curr_time)
    has_weekly, has_active_ov = _summarize_active_availability(
        snapshot=availability,
        timezone_info=tz_info,
    )
    changed = saved.timezone != previous_timezone
    if changed:
        record_user_scoped_metric(
            metric_key=MetricName.USER_SETTINGS_TIMEZONE_UPDATED,
            user=user,
            ctx=ctx,
        )
        notify_rotation_user_updated(user_id=user_id)
    return UpdateTimezoneResult(
        settings=saved,
        previous_timezone=previous_timezone,
        timezone_info=tz_info,
        changed=changed,
        has_saved_availability=has_weekly or has_active_ov,
    )


async def clear_user_timezone(
    *,
    user: UserTarget,
    ctx: GuildContext | None = None,
    curr_time: datetime | None = None,
    locks: KeyedAsyncLock[int] = DEFAULT_AVAILABILITY_LOCKS,
) -> UpdateTimezoneResult:
    """Clears a user's configured timezone (and cascades any saved availability) if currently set."""
    user_id = resolve_user_target_id(target=user)
    curr_time = resolve_action_now(curr_time=curr_time, ctx=ctx)

    async with locks.acquire(user_id):
        current = await get_user_settings(user_id=user_id, use_cache=False)
        if current.timezone is None:
            return UpdateTimezoneResult(
                settings=current,
                previous_timezone=None,
                timezone_info=None,
                changed=False,
                has_saved_availability=False,
                availability_cleared=False,
                active_availability_cleared=False,
            )

        existing_avail = await get_user_availability(user_id=user_id, use_cache=False)
        prev_tz_info = get_timezone_info(iana=current.timezone, curr_time=curr_time)
        has_weekly, has_active_ov = _summarize_active_availability(
            snapshot=existing_avail,
            timezone_info=prev_tz_info,
        )
        had_active_availability = has_weekly or has_active_ov
        had_persisted_availability = existing_avail.has_availability
        previous_timezone = current.timezone
        saved = await update_user_settings(
            user_id=user_id,
            curr_time=curr_time,
            timezone=None,
        )

    record_user_scoped_metric(
        metric_key=MetricName.USER_SETTINGS_TIMEZONE_CLEARED,
        user=user,
        ctx=ctx,
    )
    if had_persisted_availability:
        record_user_scoped_metric(
            metric_key=MetricName.USER_AVAILABILITY_CLEARED,
            user=user,
            ctx=ctx,
        )
    notify_rotation_user_updated(user_id=user_id)
    return UpdateTimezoneResult(
        settings=saved,
        previous_timezone=previous_timezone,
        timezone_info=None,
        changed=True,
        has_saved_availability=False,
        availability_cleared=had_persisted_availability,
        active_availability_cleared=had_active_availability,
    )


def search_timezone_candidates(
    *,
    query: str = "",
    limit: int = MAX_TIMEZONE_AUTOCOMPLETE_RESULTS,
    curr_time: datetime | None = None,
) -> list[TimezoneInfo]:
    """Searches canonical IANA timezones for slash command autocomplete."""
    return search_timezones(query=query, limit=limit, curr_time=resolve_now(curr_time=curr_time))
