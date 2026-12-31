import logging
from collections.abc import Iterable, Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Final
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import portion

from data.availability.queries import get_users_availability
from data.availability.types import UserAvailabilityBatchEntry
from data.common.validators import ensure_utc_datetime
from services.availability.intervals import extract_bounded_int_bounds
from services.availability.types import (
    AVAILABILITY_FIND_LOOKAHEAD_DAYS,
    DAYS_PER_WEEK,
    MINUTES_PER_DAY,
    AvailabilityOverride,
    AvailabilityOverrideMode,
    AvailableUserWindow,
    MinuteRange,
    ProjectedDisplayDay,
    ProjectedDisplayWindow,
    ProjectedUsersAvailability,
    UtcAvailabilityInterval,
    WeeklyAvailabilityWindow,
    coerce_zoneinfo,
)
from utils.validation import require_plain_date, require_positive_int

_BATCH_OVERRIDE_DATE_BUFFER_DAYS: Final[int] = 2

logger = logging.getLogger(__name__)


def _extract_bounded_datetime_bounds(*, atomic: portion.Interval) -> tuple[datetime, datetime]:
    """Extracts finite `datetime` `(lower, upper)` endpoints from a non-empty atomic `portion.Interval`."""
    lower = atomic.lower
    upper = atomic.upper
    # Guard against portion's +/-inf sentinel bounds on empty or unbounded intervals.
    if not isinstance(lower, datetime) or not isinstance(upper, datetime):
        raise ValueError(f"Expected bounded datetime interval, got [{lower!r}, {upper!r})")
    return lower, upper


def _find_offset_transition_utc(*, start_utc: datetime, end_utc: datetime, tz: ZoneInfo) -> datetime:
    """Binary-searches `(start_utc, end_utc]` for the first UTC second where `tz` changes offset."""
    pre_offset = start_utc.astimezone(tz).utcoffset()
    lo = int(start_utc.timestamp())
    hi = int(end_utc.timestamp())
    if lo >= hi:
        return end_utc
    while lo + 1 < hi:
        mid = (lo + hi) // 2
        if datetime.fromtimestamp(mid, tz=UTC).astimezone(tz).utcoffset() == pre_offset:
            lo = mid
        else:
            hi = mid
    return datetime.fromtimestamp(hi, tz=UTC)


def resolve_local_wall_time_to_utc(
    *,
    naive: datetime,
    tz: ZoneInfo,
    is_end: bool,
) -> datetime:
    """Converts a naive local wall-clock datetime to UTC, handling DST gaps and fall-back folds."""
    dt0 = naive.replace(tzinfo=tz, fold=0)
    utc0 = dt0.astimezone(UTC)
    rt0 = utc0.astimezone(tz)
    dt1 = naive.replace(tzinfo=tz, fold=1)
    utc1 = dt1.astimezone(UTC)

    if rt0.replace(tzinfo=None) == naive:
        if utc0 == utc1:
            return utc0
        return utc1 if is_end else utc0

    # Nonexistent local wall time inside a spring-forward DST gap: snap to exact transition instant.
    return _find_offset_transition_utc(start_utc=utc1, end_utc=utc0, tz=tz)


def resolve_local_midnight_to_utc(*, local_date: date, tz: ZoneInfo) -> datetime:
    """Converts a local calendar midnight (`00:00`) to UTC using first-occurrence (`fold=0`) semantics."""
    return resolve_local_wall_time_to_utc(
        naive=datetime(local_date.year, local_date.month, local_date.day, 0, 0),
        tz=tz,
        is_end=False,
    )


def _local_date_minute_to_utc(
    *,
    local_date: date,
    minute: int,
    tz: ZoneInfo,
    is_end: bool,
) -> datetime:
    day_offset, mod_minute = divmod(minute, MINUTES_PER_DAY)
    target_date = local_date + timedelta(days=day_offset)
    hour, rem_min = divmod(mod_minute, 60)
    return resolve_local_wall_time_to_utc(
        naive=datetime(target_date.year, target_date.month, target_date.day, hour, rem_min),
        tz=tz,
        is_end=is_end and mod_minute != 0,
    )


def is_override_active(*, override: AvailabilityOverride, local_now: datetime) -> bool:
    """Returns True when `override` is today/future or yesterday with active overnight spillover."""
    local_today = local_now.date()
    yesterday = local_today - timedelta(days=1)
    if override.override_date >= local_today:
        return True
    if override.override_date < yesterday or override.is_day_off:
        return False
    current_minute = local_now.hour * 60 + local_now.minute
    return any(window.end_minute > MINUTES_PER_DAY + current_minute for window in override.windows)


def has_active_overrides(
    *,
    overrides: Sequence[AvailabilityOverride],
    local_now: datetime,
) -> bool:
    """Returns True when at least one override in `overrides` is active relative to `local_now`."""
    return any(is_override_active(override=override, local_now=local_now) for override in overrides)


def filter_active_overrides(
    *,
    overrides: Sequence[AvailabilityOverride],
    local_now: datetime,
) -> tuple[AvailabilityOverride, ...]:
    """Filters and sorts overrides to those currently active or upcoming relative to `local_now`."""
    active = [override for override in overrides if is_override_active(override=override, local_now=local_now)]
    active.sort(key=lambda override: override.override_date)
    return tuple(active)


def _resolve_local_day_minute_ranges(
    *,
    weekly_ranges: Sequence[MinuteRange],
    override: AvailabilityOverride | None,
) -> list[MinuteRange]:
    if override is None:
        return list(weekly_ranges)
    if override.override_mode == AvailabilityOverrideMode.REPLACE:
        return [(w.start_minute, w.end_minute) for w in override.windows]
    return [*weekly_ranges, *((w.start_minute, w.end_minute) for w in override.windows)]


def _validate_utc_window(*, window_start_utc: datetime, window_end_utc: datetime) -> tuple[datetime, datetime]:
    start_utc = ensure_utc_datetime(window_start_utc)
    end_utc = ensure_utc_datetime(window_end_utc)
    if start_utc >= end_utc:
        raise ValueError(
            f"window_start_utc ({start_utc.isoformat()}) must be before window_end_utc ({end_utc.isoformat()})"
        )
    return start_utc, end_utc


def project_user_availability_in_utc(
    *,
    weekly_windows: Sequence[WeeklyAvailabilityWindow],
    overrides: Sequence[AvailabilityOverride],
    timezone: str | ZoneInfo,
    window_start_utc: datetime,
    window_end_utc: datetime,
) -> tuple[UtcAvailabilityInterval, ...]:
    """Projects a user's weekly + special-date availability into clipped, coalesced UTC intervals."""
    start_utc, end_utc = _validate_utc_window(
        window_start_utc=window_start_utc,
        window_end_utc=window_end_utc,
    )
    if not weekly_windows and not overrides:
        return ()

    tz = coerce_zoneinfo(timezone=timezone)
    start_local_date = start_utc.astimezone(tz).date() - timedelta(days=1)
    end_local_date = end_utc.astimezone(tz).date() + timedelta(days=1)

    weekly_by_weekday: list[list[MinuteRange]] = [[] for _ in range(DAYS_PER_WEEK)]
    for window in weekly_windows:
        weekly_by_weekday[window.day_of_week].append((window.start_minute, window.end_minute))

    overrides_by_date = {override.override_date: override for override in overrides}

    combined = portion.empty()
    curr_date = start_local_date
    while curr_date <= end_local_date:
        day_ranges = _resolve_local_day_minute_ranges(
            weekly_ranges=weekly_by_weekday[curr_date.weekday()],
            override=overrides_by_date.get(curr_date),
        )

        for start_min, end_min in day_ranges:
            interval_start = _local_date_minute_to_utc(
                local_date=curr_date,
                minute=start_min,
                tz=tz,
                is_end=False,
            )
            interval_end = _local_date_minute_to_utc(
                local_date=curr_date,
                minute=end_min,
                tz=tz,
                is_end=True,
            )
            if interval_start < interval_end:
                combined |= portion.closedopen(interval_start, interval_end)

        curr_date += timedelta(days=1)

    clipped = combined & portion.closedopen(start_utc, end_utc)
    if clipped.empty:
        return ()
    return tuple(
        UtcAvailabilityInterval(start_utc=lower, end_utc=upper)
        for lower, upper in (_extract_bounded_datetime_bounds(atomic=atomic) for atomic in clipped)
    )


def _local_end_minute(*, instant_utc: datetime, tz: ZoneInfo) -> int:
    local_dt = instant_utc.astimezone(tz)
    minute = local_dt.hour * 60 + local_dt.minute
    if local_dt.second or local_dt.microsecond:
        minute = min(minute + 1, MINUTES_PER_DAY)
    return minute


def _slice_utc_interval_into_display_day(
    *,
    combined_utc: portion.Interval,
    day: date,
    tz: ZoneInfo,
) -> tuple[ProjectedDisplayWindow, ...]:
    next_day = day + timedelta(days=1)
    day_start_utc = resolve_local_midnight_to_utc(local_date=day, tz=tz)
    day_end_utc = resolve_local_midnight_to_utc(local_date=next_day, tz=tz)
    day_clipped = combined_utc & portion.closedopen(day_start_utc, day_end_utc)
    if day_clipped.empty:
        return ()

    minute_intervals = portion.empty()
    for atomic in day_clipped:
        a_utc, b_utc = _extract_bounded_datetime_bounds(atomic=atomic)
        local_a = a_utc.astimezone(tz)
        start_min = local_a.hour * 60 + local_a.minute
        a_offset = local_a.utcoffset()

        if b_utc == day_end_utc:
            end_min = MINUTES_PER_DAY
            b_offset = (day_end_utc - timedelta(microseconds=1)).astimezone(tz).utcoffset()
        else:
            local_b = b_utc.astimezone(tz)
            end_min = _local_end_minute(instant_utc=b_utc, tz=tz)
            b_offset = local_b.utcoffset()

        if a_offset is not None and b_offset is not None and a_offset > b_offset:
            # Crosses a fall-back fold transition inside the display day.
            fold_utc = _find_offset_transition_utc(start_utc=a_utc, end_utc=b_utc, tz=tz)
            pre_fold_end = _local_end_minute(instant_utc=fold_utc - timedelta(microseconds=1), tz=tz)
            if start_min < pre_fold_end:
                minute_intervals |= portion.closedopen(start_min, pre_fold_end)
            post_fold_local = fold_utc.astimezone(tz)
            post_fold_start = post_fold_local.hour * 60 + post_fold_local.minute
            if post_fold_start < end_min:
                minute_intervals |= portion.closedopen(post_fold_start, end_min)
        elif start_min < end_min:
            minute_intervals |= portion.closedopen(start_min, end_min)

    if minute_intervals.empty:
        return ()
    return tuple(
        ProjectedDisplayWindow(start_minute=start_m, end_minute=end_m)
        for start_m, end_m in (extract_bounded_int_bounds(atomic=part) for part in minute_intervals)
    )


def _intervals_to_portion(*, intervals: Sequence[UtcAvailabilityInterval]) -> portion.Interval:
    combined = portion.empty()
    for interval in intervals:
        combined |= portion.closedopen(interval.start_utc, interval.end_utc)
    return combined


def project_utc_intervals_to_display_dates(
    *,
    intervals: Sequence[UtcAvailabilityInterval],
    display_tz: str | ZoneInfo,
    start_date: date,
    num_days: int,
    baseline_intervals: Sequence[UtcAvailabilityInterval] | None = None,
) -> tuple[ProjectedDisplayDay, ...]:
    """Slices projected UTC intervals into `num_days` local calendar dates in `display_tz`."""
    resolved_start = require_plain_date(value=start_date, name="start_date")
    days_count = require_positive_int(value=num_days, name="num_days")
    tz = coerce_zoneinfo(timezone=display_tz)

    effective_combined = _intervals_to_portion(intervals=intervals)
    baseline_combined = _intervals_to_portion(intervals=baseline_intervals) if baseline_intervals is not None else None

    result: list[ProjectedDisplayDay] = []
    for offset in range(days_count):
        curr_day = resolved_start + timedelta(days=offset)
        windows = _slice_utc_interval_into_display_day(
            combined_utc=effective_combined,
            day=curr_day,
            tz=tz,
        )
        is_special = False
        if baseline_combined is not None:
            baseline_windows = _slice_utc_interval_into_display_day(
                combined_utc=baseline_combined,
                day=curr_day,
                tz=tz,
            )
            is_special = windows != baseline_windows
        result.append(ProjectedDisplayDay(display_date=curr_day, windows=windows, is_special=is_special))
    return tuple(result)


def project_effective_display_days(
    *,
    weekly_windows: Sequence[WeeklyAvailabilityWindow],
    active_overrides: Sequence[AvailabilityOverride],
    owner_tz: str | ZoneInfo,
    display_tz: str | ZoneInfo,
    start_date: date,
    num_days: int,
) -> tuple[ProjectedDisplayDay, ...]:
    """Projects a user's schedule (with special-day diffing when overrides exist) into `display_tz` dates."""
    resolved_start = require_plain_date(value=start_date, name="start_date")
    days_count = require_positive_int(value=num_days, name="num_days")
    owner_zone = coerce_zoneinfo(timezone=owner_tz)
    disp_zone = coerce_zoneinfo(timezone=display_tz)

    end_date = resolved_start + timedelta(days=days_count)
    window_start_utc = resolve_local_midnight_to_utc(local_date=resolved_start, tz=disp_zone)
    window_end_utc = resolve_local_midnight_to_utc(local_date=end_date, tz=disp_zone)

    effective_utc = project_user_availability_in_utc(
        weekly_windows=weekly_windows,
        overrides=active_overrides,
        timezone=owner_zone,
        window_start_utc=window_start_utc,
        window_end_utc=window_end_utc,
    )
    baseline_utc = (
        project_user_availability_in_utc(
            weekly_windows=weekly_windows,
            overrides=(),
            timezone=owner_zone,
            window_start_utc=window_start_utc,
            window_end_utc=window_end_utc,
        )
        if active_overrides
        else None
    )
    return project_utc_intervals_to_display_dates(
        intervals=effective_utc,
        display_tz=disp_zone,
        start_date=resolved_start,
        num_days=days_count,
        baseline_intervals=baseline_utc,
    )


def _group_consecutive_dates(*, dates: Iterable[date]) -> list[tuple[date, date]]:
    sorted_dates = sorted(set(dates))
    if not sorted_dates:
        return []
    clusters: list[tuple[date, date]] = []
    run_start = sorted_dates[0]
    run_end = sorted_dates[0]
    for candidate in sorted_dates[1:]:
        if candidate == run_end + timedelta(days=1):
            run_end = candidate
        else:
            clusters.append((run_start, run_end))
            run_start = candidate
            run_end = candidate
    clusters.append((run_start, run_end))
    return clusters


def project_further_special_display_days(
    *,
    weekly_windows: Sequence[WeeklyAvailabilityWindow],
    active_overrides: Sequence[AvailabilityOverride],
    owner_tz: str | ZoneInfo,
    display_tz: str | ZoneInfo,
    after_display_date: date,
) -> tuple[ProjectedDisplayDay, ...]:
    """Projects display dates strictly after `after_display_date` altered by active overrides."""
    if not active_overrides:
        return ()

    resolved_after = require_plain_date(value=after_display_date, name="after_display_date")
    owner_zone = coerce_zoneinfo(timezone=owner_tz)
    disp_zone = coerce_zoneinfo(timezone=display_tz)

    next_display_date = resolved_after + timedelta(days=1)
    cutoff_utc = resolve_local_midnight_to_utc(local_date=next_display_date, tz=disp_zone)

    candidate_dates: set[date] = set()
    for override in active_overrides:
        ov_start_utc = resolve_local_midnight_to_utc(local_date=override.override_date, tz=owner_zone)
        span_days = 2 if any(window.spills_overnight for window in override.windows) else 1
        ov_end_date = override.override_date + timedelta(days=span_days)
        ov_end_utc = resolve_local_midnight_to_utc(local_date=ov_end_date, tz=owner_zone)
        if ov_end_utc <= cutoff_utc:
            continue

        clamped_start = max(ov_start_utc, cutoff_utc)
        first_disp = max(clamped_start.astimezone(disp_zone).date(), next_display_date)
        last_disp = (ov_end_utc - timedelta(microseconds=1)).astimezone(disp_zone).date()
        curr = first_disp
        while curr <= last_disp:
            candidate_dates.add(curr)
            curr += timedelta(days=1)

    clusters = _group_consecutive_dates(dates=candidate_dates)
    if not clusters:
        return ()

    special_days: list[ProjectedDisplayDay] = []
    for cluster_start, cluster_end in clusters:
        projected_days = project_effective_display_days(
            weekly_windows=weekly_windows,
            active_overrides=active_overrides,
            owner_tz=owner_zone,
            display_tz=disp_zone,
            start_date=cluster_start,
            num_days=(cluster_end - cluster_start).days + 1,
        )
        for day in projected_days:
            if day.is_special:
                special_days.append(day)

    return tuple(special_days)


async def resolve_users_availability_in_utc(
    *,
    user_ids: Sequence[int],
    window_start_utc: datetime,
    window_end_utc: datetime,
    include_paused: bool = False,
    include_future_overrides: bool = False,
) -> ProjectedUsersAvailability:
    """Batch-loads users' timezones and availability and projects all schedules into UTC."""
    start_utc, end_utc = _validate_utc_window(
        window_start_utc=window_start_utc,
        window_end_utc=window_end_utc,
    )
    if not user_ids:
        return ProjectedUsersAvailability(
            window_start_utc=start_utc,
            window_end_utc=end_utc,
            intervals_by_user={},
            updated_at_by_user={},
            missing_timezone_user_ids=frozenset(),
            no_availability_user_ids=frozenset(),
            paused_user_ids=frozenset(),
            entries_by_user={},
        )

    override_start_date = start_utc.date() - timedelta(days=_BATCH_OVERRIDE_DATE_BUFFER_DAYS)
    override_end_date = end_utc.date() + timedelta(days=_BATCH_OVERRIDE_DATE_BUFFER_DAYS)
    if include_paused or include_future_overrides:
        batch_entries = await get_users_availability(
            user_ids=user_ids,
            override_start_date=override_start_date,
            override_end_date=None if include_future_overrides else override_end_date,
            include_paused=include_paused,
        )
    else:
        batch_entries = await get_users_availability(
            user_ids=user_ids,
            override_start_date=override_start_date,
            override_end_date=override_end_date,
        )

    entries_by_user: dict[int, UserAvailabilityBatchEntry] = {}
    intervals_by_user: dict[int, tuple[UtcAvailabilityInterval, ...]] = {}
    updated_at_by_user: dict[int, datetime] = {}
    missing_timezone_user_ids: set[int] = set()
    no_availability_user_ids: set[int] = set()
    paused_user_ids: set[int] = set()

    for entry in batch_entries:
        uid = entry.user_id
        entries_by_user[uid] = entry
        snap = entry.availability
        if snap.updated_at is not None:
            updated_at_by_user[uid] = snap.updated_at

        if entry.timezone is None:
            missing_timezone_user_ids.add(uid)
            intervals_by_user[uid] = ()
            continue

        if snap.is_paused:
            paused_user_ids.add(uid)
            intervals_by_user[uid] = ()
            continue

        if snap.is_empty:
            no_availability_user_ids.add(uid)
            intervals_by_user[uid] = ()
            continue

        try:
            intervals_by_user[uid] = project_user_availability_in_utc(
                weekly_windows=snap.weekly_windows,
                overrides=snap.overrides,
                timezone=entry.timezone,
                window_start_utc=start_utc,
                window_end_utc=end_utc,
            )
        except (ZoneInfoNotFoundError, ValueError):
            logger.warning(
                "Skipping availability projection for user %s due to invalid timezone %r",
                uid,
                entry.timezone,
                exc_info=True,
            )
            missing_timezone_user_ids.add(uid)
            intervals_by_user[uid] = ()

    return ProjectedUsersAvailability(
        window_start_utc=start_utc,
        window_end_utc=end_utc,
        intervals_by_user=intervals_by_user,
        updated_at_by_user=updated_at_by_user,
        missing_timezone_user_ids=frozenset(missing_timezone_user_ids),
        no_availability_user_ids=frozenset(no_availability_user_ids),
        paused_user_ids=frozenset(paused_user_ids),
        entries_by_user=entries_by_user,
    )


async def resolve_available_users_at_utc(
    *,
    user_ids: Sequence[int],
    target_utc: datetime,
    lookahead_days: int = AVAILABILITY_FIND_LOOKAHEAD_DAYS,
) -> tuple[AvailableUserWindow, ...]:
    """Finds users in `user_ids` available at `target_utc` and computes their remaining continuous duration."""
    window_start_utc = ensure_utc_datetime(target_utc)
    lookahead = require_positive_int(value=lookahead_days, name="lookahead_days")

    ordered_ids = list(dict.fromkeys(user_ids))
    if not ordered_ids:
        return ()

    window_end_utc = window_start_utc + timedelta(days=lookahead)
    probe_end_utc = window_end_utc + timedelta(minutes=1)

    batch_entries = await get_users_availability(
        user_ids=ordered_ids,
        override_start_date=window_start_utc.date() - timedelta(days=_BATCH_OVERRIDE_DATE_BUFFER_DAYS),
        override_end_date=probe_end_utc.date() + timedelta(days=_BATCH_OVERRIDE_DATE_BUFFER_DAYS),
    )

    available: list[AvailableUserWindow] = []
    for entry in batch_entries:
        if entry.timezone is None or entry.availability.is_paused or entry.availability.is_empty:
            continue
        try:
            intervals = project_user_availability_in_utc(
                weekly_windows=entry.availability.weekly_windows,
                overrides=entry.availability.overrides,
                timezone=entry.timezone,
                window_start_utc=window_start_utc,
                window_end_utc=probe_end_utc,
            )
        except (ZoneInfoNotFoundError, ValueError):
            logger.warning(
                "Skipping availability projection for user %s due to invalid timezone %r",
                entry.user_id,
                entry.timezone,
                exc_info=True,
            )
            continue

        if intervals and intervals[0].start_utc == window_start_utc:
            first_end = intervals[0].end_utc
            extends_beyond = first_end > window_end_utc
            capped_end = window_end_utc if extends_beyond else first_end
            available.append(
                AvailableUserWindow(
                    user_id=entry.user_id,
                    available_until_utc=capped_end,
                    remaining=capped_end - window_start_utc,
                    extends_beyond_lookahead=extends_beyond,
                )
            )

    return tuple(available)
