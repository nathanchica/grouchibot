import asyncio
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import date, datetime, timedelta

from data.availability import mutations as data_mutations
from data.availability.queries import get_user_availability
from data.availability.types import ReplaceAvailabilityOverridesResult, ReplaceWeeklyAvailabilityResult
from data.common.errors import (
    UserAvailabilityDayOffModeError,
    UserAvailabilityOverrideCapacityError,
    UserAvailabilityOverrideSpanError,
    UserTimezoneRequiredError,
)
from data.metrics.constants import GLOBAL_METRIC_SERVER_ID, MetricName, MetricUserType
from data.user_settings.queries import get_user_settings
from services.availability.errors import (
    AvailabilityError,
    AvailabilityParseIssue,
    AvailabilityParseIssueCode,
)
from services.availability.intervals import total_weekly_minutes
from services.availability.parser import parse_availability_schedule
from services.availability.projection import (
    build_special_override_feedback,
    filter_active_overrides,
    project_effective_display_days,
    project_further_special_display_days,
)
from services.availability.special_parser import parse_override_mode, parse_special_availability_schedule
from services.availability.types import (
    AVAILABILITY_OVERRIDE_SWEEP_GRACE_DAYS,
    DEFAULT_AVAILABILITY_LOCKS,
    DEFAULT_EFFECTIVE_VIEW_DAYS,
    AvailabilityClearScope,
    AvailabilityOverride,
    AvailabilityOverrideMode,
    ClearUserAvailabilityResult,
    DeleteExpiredAvailabilityOverridesResult,
    EffectiveAvailabilityView,
    LocalAvailabilityWindow,
    PreparedSpecialAvailability,
    PreparedWeeklyAvailability,
    SaveAvailabilityResult,
    UpdateSpecialOverrideModesResult,
    UpsertSpecialAvailabilityResult,
    UserAvailabilityState,
    WeeklyAvailabilityWindow,
    require_positive_int,
)
from services.common import resolve_action_now, resolve_now
from services.context import GuildContext, UserTarget, resolve_user_target_id
from services.metrics import record_user_scoped_metric
from utils.lock import KeyedAsyncLock
from utils.metrics import increment_metric
from utils.timezone import TimezoneInfo, get_timezone_info
from utils.user import is_bot_or_system_user


def _weekly_to_local_windows(*, windows: Sequence[WeeklyAvailabilityWindow]) -> tuple[LocalAvailabilityWindow, ...]:
    return tuple(
        LocalAvailabilityWindow(
            day_of_week=window.day_of_week,
            start_minute=window.start_minute,
            end_minute=window.end_minute,
        )
        for window in windows
    )


def _local_to_weekly_windows(*, windows: Sequence[LocalAvailabilityWindow]) -> tuple[WeeklyAvailabilityWindow, ...]:
    return tuple(
        WeeklyAvailabilityWindow(
            day_of_week=window.day_of_week,
            start_minute=window.start_minute,
            end_minute=window.end_minute,
        )
        for window in windows
    )


async def _require_user_timezone_info(*, user_id: int, curr_time: datetime) -> TimezoneInfo:
    settings = await get_user_settings(user_id=user_id, use_cache=False)
    if settings.timezone is None:
        raise AvailabilityError.timezone_required(user_id=user_id)
    return get_timezone_info(iana=settings.timezone, now=curr_time)


def parse_clear_scope(*, raw_scope: AvailabilityClearScope | str) -> AvailabilityClearScope:
    """Validates and normalizes a `/availability clear` scope string or enum."""
    if isinstance(raw_scope, AvailabilityClearScope):
        return raw_scope
    if not isinstance(raw_scope, str):
        raise AvailabilityError.invalid_clear_scope(raw_scope=str(raw_scope))
    normalized = raw_scope.strip().lower()
    try:
        return AvailabilityClearScope(normalized)
    except ValueError as err:
        raise AvailabilityError.invalid_clear_scope(raw_scope=raw_scope) from err


def _resolve_optional_override_mode(
    *,
    raw_mode: AvailabilityOverrideMode | str | None,
) -> AvailabilityOverrideMode | None:
    try:
        return parse_override_mode(raw_mode=raw_mode)
    except ValueError as err:
        raise AvailabilityError.invalid_override_mode(
            raw_mode=str(raw_mode) if raw_mode is not None else None,
        ) from err


def _resolve_required_override_mode(
    *,
    raw_mode: AvailabilityOverrideMode | str,
) -> AvailabilityOverrideMode:
    parsed_mode = _resolve_optional_override_mode(raw_mode=raw_mode)
    if parsed_mode is None:
        raise AvailabilityError.invalid_override_mode(raw_mode=None)
    return parsed_mode


@contextmanager
def _translate_availability_mutation_errors(
    *,
    user_id: int,
    raw_text: str | None = None,
) -> Iterator[None]:
    try:
        yield
    except UserTimezoneRequiredError as err:
        raise AvailabilityError.timezone_required(user_id=user_id) from err
    except UserAvailabilityOverrideCapacityError as err:
        raise AvailabilityError.override_capacity_reached(
            max_overrides=err.max_overrides,
            current_count=err.current_count,
            requested_count=err.requested_count,
        ) from err
    except UserAvailabilityOverrideSpanError as err:
        stripped = (raw_text or "").strip()
        raise AvailabilityError.invalid_schedule(
            issues=(
                AvailabilityParseIssue(
                    line_number=1,
                    raw_line=stripped,
                    code=AvailabilityParseIssueCode.OVERRIDE_SPAN_EXCEEDS_24H,
                    token=stripped or None,
                    resolved_date=err.override_date,
                ),
            )
        ) from err
    except UserAvailabilityDayOffModeError as err:
        raise AvailabilityError.cannot_switch_day_off_to_add() from err


def _build_save_availability_result(
    *,
    result: ReplaceWeeklyAvailabilityResult | ReplaceAvailabilityOverridesResult,
    tz_info: TimezoneInfo,
) -> SaveAvailabilityResult:
    saved_local = _weekly_to_local_windows(windows=result.availability.weekly_windows)
    active_overrides = filter_active_overrides(
        overrides=result.availability.overrides,
        local_now=tz_info.local_time,
    )
    return SaveAvailabilityResult(
        availability=result.availability,
        timezone_info=tz_info,
        weekly_windows=saved_local,
        active_overrides=active_overrides,
        total_weekly_minutes=total_weekly_minutes(windows=saved_local),
        changed=result.changed,
        profile_deleted=result.profile_deleted,
    )


async def load_user_availability(
    *,
    user: UserTarget,
    now: datetime | None = None,
    use_cache: bool = True,
) -> UserAvailabilityState:
    """Loads a user's canonical weekly schedule, active special overrides, and timezone metadata."""
    user_id = resolve_user_target_id(target=user)
    curr_time = resolve_now(now=now)
    settings, snapshot = await asyncio.gather(
        get_user_settings(user_id=user_id, use_cache=use_cache),
        get_user_availability(user_id=user_id, use_cache=use_cache),
    )
    tz_info = get_timezone_info(iana=settings.timezone, now=curr_time) if settings.timezone is not None else None
    weekly_local = _weekly_to_local_windows(windows=snapshot.weekly_windows)
    active_overrides = (
        filter_active_overrides(overrides=snapshot.overrides, local_now=tz_info.local_time)
        if tz_info is not None
        else ()
    )
    return UserAvailabilityState(
        user_id=user_id,
        timezone_info=tz_info,
        snapshot=snapshot,
        weekly_windows=weekly_local,
        active_overrides=active_overrides,
        total_weekly_minutes=total_weekly_minutes(windows=weekly_local),
    )


async def load_availability_view(
    *,
    target_user: UserTarget,
    viewer_user: UserTarget | None = None,
    force_utc: bool = False,
    days: int = DEFAULT_EFFECTIVE_VIEW_DAYS,
    now: datetime | None = None,
    use_cache: bool = True,
) -> EffectiveAvailabilityView:
    """Projects a target user's effective availability into the viewer's timezone or UTC."""
    days_count = require_positive_int(value=days, name="days")
    target_id = resolve_user_target_id(target=target_user)
    if is_bot_or_system_user(target_user):
        raise AvailabilityError.bot_target(user=target_user, action="view")

    viewer_id = resolve_user_target_id(target=viewer_user) if viewer_user is not None else None
    is_self = viewer_id is not None and viewer_id == target_id
    curr_time = resolve_now(now=now)

    if not force_utc and viewer_id is not None and not is_self:
        target_settings, target_snapshot, viewer_settings = await asyncio.gather(
            get_user_settings(user_id=target_id, use_cache=use_cache),
            get_user_availability(user_id=target_id, use_cache=use_cache),
            get_user_settings(user_id=viewer_id, use_cache=use_cache),
        )
    else:
        target_settings, target_snapshot = await asyncio.gather(
            get_user_settings(user_id=target_id, use_cache=use_cache),
            get_user_availability(user_id=target_id, use_cache=use_cache),
        )
        viewer_settings = target_settings if (is_self and not force_utc) else None

    target_tz_info = (
        get_timezone_info(iana=target_settings.timezone, now=curr_time)
        if target_settings.timezone is not None
        else None
    )

    if force_utc or viewer_settings is None or viewer_settings.timezone is None:
        display_tz_info = get_timezone_info(iana="UTC", now=curr_time)
        viewer_has_timezone = False
    else:
        display_tz_info = get_timezone_info(iana=viewer_settings.timezone, now=curr_time)
        viewer_has_timezone = True

    active_overrides = (
        filter_active_overrides(overrides=target_snapshot.overrides, local_now=target_tz_info.local_time)
        if target_tz_info is not None
        else ()
    )
    target_has_availability = bool(target_snapshot.weekly_windows or active_overrides)

    if target_tz_info is None or not target_has_availability:
        return EffectiveAvailabilityView(
            target_user_id=target_id,
            is_self=is_self,
            target_has_timezone=target_tz_info is not None,
            target_has_availability=False,
            updated_at=None,
            display_timezone=display_tz_info,
            viewer_has_timezone=viewer_has_timezone,
            effective_days=(),
            further_special_days=(),
            forced_utc=force_utc,
        )

    display_start_date = display_tz_info.local_time.date()
    effective_days = project_effective_display_days(
        weekly_windows=target_snapshot.weekly_windows,
        active_overrides=active_overrides,
        owner_tz=target_tz_info.iana,
        display_tz=display_tz_info.iana,
        start_date=display_start_date,
        num_days=days_count,
    )
    further_special_days = project_further_special_display_days(
        weekly_windows=target_snapshot.weekly_windows,
        active_overrides=active_overrides,
        owner_tz=target_tz_info.iana,
        display_tz=display_tz_info.iana,
        after_display_date=display_start_date + timedelta(days=days_count - 1),
    )

    return EffectiveAvailabilityView(
        target_user_id=target_id,
        is_self=is_self,
        target_has_timezone=True,
        target_has_availability=True,
        updated_at=target_snapshot.updated_at,
        display_timezone=display_tz_info,
        viewer_has_timezone=viewer_has_timezone,
        effective_days=effective_days,
        further_special_days=further_special_days,
        forced_utc=force_utc,
    )


async def _commit_weekly_windows(
    *,
    user: UserTarget,
    user_id: int,
    local_windows: Sequence[LocalAvailabilityWindow],
    ctx: GuildContext | None,
    curr_time: datetime,
    locks: KeyedAsyncLock[int],
) -> SaveAvailabilityResult:
    weekly_windows = _local_to_weekly_windows(windows=local_windows)
    async with locks.acquire(user_id):
        tz_info = await _require_user_timezone_info(user_id=user_id, curr_time=curr_time)
        with _translate_availability_mutation_errors(user_id=user_id):
            result = await data_mutations.replace_weekly_availability(
                user_id=user_id,
                windows=weekly_windows,
                curr_time=curr_time,
            )

    if result.changed:
        record_user_scoped_metric(
            metric_key=MetricName.USER_AVAILABILITY_WEEKLY_UPDATED,
            user=user,
            ctx=ctx,
        )

    return _build_save_availability_result(result=result, tz_info=tz_info)


async def _commit_special_overrides(
    *,
    user: UserTarget,
    user_id: int,
    overrides: Sequence[AvailabilityOverride],
    ctx: GuildContext | None,
    curr_time: datetime,
    locks: KeyedAsyncLock[int],
    raw_text: str | None = None,
) -> SaveAvailabilityResult:
    async with locks.acquire(user_id):
        tz_info = await _require_user_timezone_info(user_id=user_id, curr_time=curr_time)
        with _translate_availability_mutation_errors(user_id=user_id, raw_text=raw_text):
            result = await data_mutations.replace_availability_overrides(
                user_id=user_id,
                overrides=overrides,
                curr_time=curr_time,
            )

    if result.changed:
        record_user_scoped_metric(
            metric_key=MetricName.USER_AVAILABILITY_SPECIAL_UPDATED,
            user=user,
            ctx=ctx,
        )

    return _build_save_availability_result(result=result, tz_info=tz_info)


async def prepare_replace_weekly_availability(
    *,
    user: UserTarget,
    raw_text: str,
    ctx: GuildContext | None = None,
    now: datetime | None = None,
) -> PreparedWeeklyAvailability:
    """Validates and parses recurring weekly availability without persisting changes."""
    user_id = resolve_user_target_id(target=user)
    curr_time = resolve_action_now(now=now, ctx=ctx)
    tz_info = await _require_user_timezone_info(user_id=user_id, curr_time=curr_time)
    local_windows = parse_availability_schedule(raw_text=raw_text)
    return PreparedWeeklyAvailability(
        timezone_info=tz_info,
        weekly_windows=local_windows,
        total_weekly_minutes=total_weekly_minutes(windows=local_windows),
    )


async def prepare_replace_special_availability(
    *,
    user: UserTarget,
    raw_text: str,
    ctx: GuildContext | None = None,
    now: datetime | None = None,
) -> PreparedSpecialAvailability:
    """Validates and parses replacement special-date overrides without persisting changes."""
    user_id = resolve_user_target_id(target=user)
    curr_time = resolve_action_now(now=now, ctx=ctx)
    tz_info = await _require_user_timezone_info(user_id=user_id, curr_time=curr_time)
    parsed_overrides = parse_special_availability_schedule(
        raw_text=raw_text,
        local_now=tz_info.local_time,
        allow_empty=True,
    )
    return PreparedSpecialAvailability(
        timezone_info=tz_info,
        overrides=parsed_overrides,
    )


async def save_prepared_weekly_availability(
    *,
    user: UserTarget,
    prepared: PreparedWeeklyAvailability,
    ctx: GuildContext | None = None,
    now: datetime | None = None,
    locks: KeyedAsyncLock[int] = DEFAULT_AVAILABILITY_LOCKS,
) -> SaveAvailabilityResult:
    """Atomically replaces a user's recurring weekly availability from a previously prepared edit."""
    user_id = resolve_user_target_id(target=user)
    curr_time = resolve_action_now(now=now, ctx=ctx)
    return await _commit_weekly_windows(
        user=user,
        user_id=user_id,
        local_windows=prepared.weekly_windows,
        ctx=ctx,
        curr_time=curr_time,
        locks=locks,
    )


async def save_prepared_special_availability(
    *,
    user: UserTarget,
    prepared: PreparedSpecialAvailability,
    ctx: GuildContext | None = None,
    now: datetime | None = None,
    locks: KeyedAsyncLock[int] = DEFAULT_AVAILABILITY_LOCKS,
) -> SaveAvailabilityResult:
    """Atomically replaces all special-date overrides for a user from a previously prepared edit."""
    user_id = resolve_user_target_id(target=user)
    curr_time = resolve_action_now(now=now, ctx=ctx)
    return await _commit_special_overrides(
        user=user,
        user_id=user_id,
        overrides=prepared.overrides,
        ctx=ctx,
        curr_time=curr_time,
        locks=locks,
    )


async def replace_weekly_availability(
    *,
    user: UserTarget,
    raw_text: str,
    ctx: GuildContext | None = None,
    now: datetime | None = None,
    locks: KeyedAsyncLock[int] = DEFAULT_AVAILABILITY_LOCKS,
) -> SaveAvailabilityResult:
    """Validates, parses, and atomically replaces a user's recurring weekly availability."""
    user_id = resolve_user_target_id(target=user)
    curr_time = resolve_action_now(now=now, ctx=ctx)

    async with locks.acquire(user_id):
        tz_info = await _require_user_timezone_info(user_id=user_id, curr_time=curr_time)
        local_windows = parse_availability_schedule(raw_text=raw_text)
        weekly_windows = _local_to_weekly_windows(windows=local_windows)
        with _translate_availability_mutation_errors(user_id=user_id):
            result = await data_mutations.replace_weekly_availability(
                user_id=user_id,
                windows=weekly_windows,
                curr_time=curr_time,
            )

    if result.changed:
        record_user_scoped_metric(
            metric_key=MetricName.USER_AVAILABILITY_WEEKLY_UPDATED,
            user=user,
            ctx=ctx,
        )

    return _build_save_availability_result(result=result, tz_info=tz_info)


async def replace_special_availability(
    *,
    user: UserTarget,
    raw_text: str,
    ctx: GuildContext | None = None,
    now: datetime | None = None,
    locks: KeyedAsyncLock[int] = DEFAULT_AVAILABILITY_LOCKS,
) -> SaveAvailabilityResult:
    """Validates, parses, and atomically replaces all special-date overrides for a user."""
    user_id = resolve_user_target_id(target=user)
    curr_time = resolve_action_now(now=now, ctx=ctx)

    async with locks.acquire(user_id):
        tz_info = await _require_user_timezone_info(user_id=user_id, curr_time=curr_time)
        parsed_overrides = parse_special_availability_schedule(
            raw_text=raw_text,
            local_now=tz_info.local_time,
            allow_empty=True,
        )
        with _translate_availability_mutation_errors(user_id=user_id, raw_text=raw_text):
            result = await data_mutations.replace_availability_overrides(
                user_id=user_id,
                overrides=parsed_overrides,
                curr_time=curr_time,
            )

    if result.changed:
        record_user_scoped_metric(
            metric_key=MetricName.USER_AVAILABILITY_SPECIAL_UPDATED,
            user=user,
            ctx=ctx,
        )

    return _build_save_availability_result(result=result, tz_info=tz_info)


async def upsert_special_availability(
    *,
    user: UserTarget,
    raw_text: str,
    mode: AvailabilityOverrideMode | str | None = None,
    ctx: GuildContext | None = None,
    now: datetime | None = None,
    locks: KeyedAsyncLock[int] = DEFAULT_AVAILABILITY_LOCKS,
) -> UpsertSpecialAvailabilityResult:
    """Parses and upserts one or more special-date overrides while preserving other active dates."""
    parsed_mode = _resolve_optional_override_mode(raw_mode=mode)
    user_id = resolve_user_target_id(target=user)
    curr_time = resolve_action_now(now=now, ctx=ctx)

    async with locks.acquire(user_id):
        tz_info = await _require_user_timezone_info(user_id=user_id, curr_time=curr_time)
        parsed_overrides = parse_special_availability_schedule(
            raw_text=raw_text,
            local_now=tz_info.local_time,
            default_mode=parsed_mode,
            allow_empty=False,
        )
        # Keep yesterday's override in case an overnight window spills into today's local hours.
        prune_before_date = tz_info.local_time.date() - timedelta(days=1)
        with _translate_availability_mutation_errors(user_id=user_id, raw_text=raw_text):
            result = await data_mutations.upsert_availability_overrides(
                user_id=user_id,
                overrides=parsed_overrides,
                curr_time=curr_time,
                merge_add=True,
                prune_before_date=prune_before_date,
            )

    if result.changed:
        record_user_scoped_metric(
            metric_key=MetricName.USER_AVAILABILITY_SPECIAL_UPSERTED,
            user=user,
            ctx=ctx,
        )

    date_feedback = build_special_override_feedback(
        overrides=result.affected_overrides,
        weekly_windows=result.availability.weekly_windows,
    )
    return UpsertSpecialAvailabilityResult(
        availability=result.availability,
        timezone_info=tz_info,
        affected_overrides=result.affected_overrides,
        date_feedback=date_feedback,
        changed=result.changed,
        expired_pruned=result.expired_pruned,
    )


async def update_special_override_modes(
    *,
    user: UserTarget,
    override_dates: Sequence[date],
    target_mode: AvailabilityOverrideMode | str,
    ctx: GuildContext | None = None,
    now: datetime | None = None,
    locks: KeyedAsyncLock[int] = DEFAULT_AVAILABILITY_LOCKS,
) -> UpdateSpecialOverrideModesResult:
    """Switches `override_mode` (`add` <-> `replace`) on existing special-date overrides."""
    parsed_mode = _resolve_required_override_mode(raw_mode=target_mode)
    if not override_dates:
        raise AvailabilityError.override_not_found()

    user_id = resolve_user_target_id(target=user)
    curr_time = resolve_action_now(now=now, ctx=ctx)

    async with locks.acquire(user_id):
        tz_info = await _require_user_timezone_info(user_id=user_id, curr_time=curr_time)
        with _translate_availability_mutation_errors(user_id=user_id):
            result = await data_mutations.update_availability_override_modes(
                user_id=user_id,
                override_dates=override_dates,
                override_mode=parsed_mode,
                curr_time=curr_time,
            )

        if not result.updated_overrides:
            raise AvailabilityError.override_not_found(missing_dates=result.missing_dates)

    if result.changed:
        record_user_scoped_metric(
            metric_key=MetricName.USER_AVAILABILITY_SPECIAL_MODE_UPDATED,
            user=user,
            ctx=ctx,
        )

    date_feedback = build_special_override_feedback(
        overrides=result.updated_overrides,
        weekly_windows=result.availability.weekly_windows,
    )
    return UpdateSpecialOverrideModesResult(
        availability=result.availability,
        timezone_info=tz_info,
        updated_overrides=result.updated_overrides,
        date_feedback=date_feedback,
        missing_dates=result.missing_dates,
        changed=result.changed,
    )


async def clear_user_availability(
    *,
    user: UserTarget,
    scope: AvailabilityClearScope | str = AvailabilityClearScope.ALL,
    ctx: GuildContext | None = None,
    now: datetime | None = None,
    locks: KeyedAsyncLock[int] = DEFAULT_AVAILABILITY_LOCKS,
) -> ClearUserAvailabilityResult:
    """Clears weekly, special, or all saved availability for a user."""
    resolved_scope = parse_clear_scope(raw_scope=scope)
    user_id = resolve_user_target_id(target=user)
    curr_time = resolve_action_now(now=now, ctx=ctx)

    async with locks.acquire(user_id):
        result = await data_mutations.clear_user_availability(
            user_id=user_id,
            curr_time=curr_time,
            scope=resolved_scope,
        )

    if result.cleared_anything:
        record_user_scoped_metric(
            metric_key=MetricName.USER_AVAILABILITY_CLEARED,
            user=user,
            ctx=ctx,
        )

    return result


async def sweep_expired_special_availability(
    *,
    now: datetime | None = None,
) -> DeleteExpiredAvailabilityOverridesResult:
    """Sweeps expired special-date overrides older than the global grace window."""
    curr_time = resolve_now(now=now)
    cutoff_date = curr_time.date() - timedelta(days=AVAILABILITY_OVERRIDE_SWEEP_GRACE_DAYS)
    result = await data_mutations.delete_expired_availability_overrides(cutoff_date=cutoff_date)
    if result.overrides_deleted > 0:
        increment_metric(
            server_id=GLOBAL_METRIC_SERVER_ID,
            metric_key=MetricName.USER_AVAILABILITY_OVERRIDES_EXPIRED_SWEPT,
            user_type=MetricUserType.SYSTEM,
            delta=result.overrides_deleted,
        )
    return result
