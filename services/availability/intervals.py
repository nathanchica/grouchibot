from collections.abc import Sequence
from datetime import date, timedelta

import portion

from services.availability.types import (
    DAYS_PER_WEEK,
    MAX_SPECIAL_DATE_RANGE_DAYS,
    MINUTES_PER_DAY,
    AvailabilityOverride,
    AvailabilityOverrideMode,
    GroupedDaySchedule,
    GroupedSpecialSchedule,
    LocalAvailabilityWindow,
    MinuteRange,
    OverrideAvailabilityWindow,
    RawLocalWindow,
    RawOverrideWindow,
    require_plain_date,
    require_positive_int,
    validate_override_window_bounds,
)
from utils.validation import is_strict_int


class OverrideSpanExceedsDayError(ValueError):
    """Raised when normalized or coalesced override windows span more than 24 hours."""

    def __init__(self, *, start_minute: int, end_minute: int) -> None:
        self.start_minute = start_minute
        self.end_minute = end_minute
        super().__init__(
            f"Override window ({start_minute}, {end_minute}) exceeds maximum span of {MINUTES_PER_DAY} minutes"
        )


def extract_bounded_int_bounds(*, atomic: portion.Interval) -> tuple[int, int]:
    """Extracts finite integer `(lower, upper)` endpoints from a non-empty atomic `portion.Interval`."""
    lower = atomic.lower
    upper = atomic.upper
    # Guard against portion's +/-inf sentinel bounds on empty or unbounded intervals.
    if not is_strict_int(lower) or not is_strict_int(upper):
        raise ValueError(f"Expected bounded integer interval, got [{lower!r}, {upper!r})")
    return lower, upper


def _extract_windows_from_day_intervals(
    *,
    day_intervals: Sequence[portion.Interval],
) -> tuple[LocalAvailabilityWindow, ...]:
    windows: list[LocalAvailabilityWindow] = []
    for day in range(DAYS_PER_WEEK):
        interval = day_intervals[day]
        if interval.empty:
            continue
        for atomic in interval:
            start, end = extract_bounded_int_bounds(atomic=atomic)
            windows.append(
                LocalAvailabilityWindow(
                    day_of_week=day,
                    start_minute=start,
                    end_minute=end,
                )
            )
    return tuple(windows)


def normalize_local_windows(
    *,
    raw_windows: Sequence[RawLocalWindow],
) -> tuple[LocalAvailabilityWindow, ...]:
    """Splits overnight ranges across day boundaries and coalesces intervals per weekday."""
    day_intervals: list[portion.Interval] = [portion.empty() for _ in range(DAYS_PER_WEEK)]
    for raw in raw_windows:
        end_minute = MINUTES_PER_DAY if raw.end_minute == 0 else raw.end_minute
        if raw.start_minute < end_minute:
            day_intervals[raw.day_of_week] |= portion.closedopen(raw.start_minute, end_minute)
        else:
            day_intervals[raw.day_of_week] |= portion.closedopen(raw.start_minute, MINUTES_PER_DAY)
            next_day = (raw.day_of_week + 1) % DAYS_PER_WEEK
            day_intervals[next_day] |= portion.closedopen(0, end_minute)

    return _extract_windows_from_day_intervals(day_intervals=day_intervals)


def coalesce_local_windows(
    *,
    windows: Sequence[LocalAvailabilityWindow],
) -> tuple[LocalAvailabilityWindow, ...]:
    """Merges overlapping or adjacent same-day windows into sorted disjoint canonical intervals."""
    day_intervals: list[portion.Interval] = [portion.empty() for _ in range(DAYS_PER_WEEK)]
    for window in windows:
        day_intervals[window.day_of_week] |= portion.closedopen(window.start_minute, window.end_minute)
    return _extract_windows_from_day_intervals(day_intervals=day_intervals)


def total_weekly_minutes(*, windows: Sequence[LocalAvailabilityWindow]) -> int:
    """Computes total unique weekly available minutes after coalescing any overlapping windows."""
    canonical = coalesce_local_windows(windows=windows)
    return sum(window.duration_minutes for window in canonical)


def group_windows_by_day(
    *,
    windows: Sequence[LocalAvailabilityWindow],
) -> dict[int, tuple[LocalAvailabilityWindow, ...]]:
    """Groups coalesced windows by active weekday (`0..6` ascending)."""
    canonical = coalesce_local_windows(windows=windows)
    grouped: dict[int, list[LocalAvailabilityWindow]] = {}
    for window in canonical:
        grouped.setdefault(window.day_of_week, []).append(window)
    return {day: tuple(day_windows) for day, day_windows in grouped.items()}


def group_identical_schedule_days(
    *,
    windows: Sequence[LocalAvailabilityWindow],
) -> tuple[GroupedDaySchedule, ...]:
    """Groups weekdays that share an identical sequence of `(start_minute, end_minute)` windows."""
    by_day = group_windows_by_day(windows=windows)
    signatures_to_days: dict[tuple[MinuteRange, ...], list[int]] = {}
    for day, day_windows in by_day.items():
        signature = tuple((w.start_minute, w.end_minute) for w in day_windows)
        signatures_to_days.setdefault(signature, []).append(day)

    return tuple(
        GroupedDaySchedule(days=tuple(days), ranges=signature) for signature, days in signatures_to_days.items()
    )


def _extract_override_windows(*, interval: portion.Interval) -> tuple[OverrideAvailabilityWindow, ...]:
    if interval.empty:
        return ()
    windows: list[OverrideAvailabilityWindow] = []
    for atomic in interval:
        start, end = extract_bounded_int_bounds(atomic=atomic)
        if end - start > MINUTES_PER_DAY:
            raise OverrideSpanExceedsDayError(start_minute=start, end_minute=end)
        windows.append(OverrideAvailabilityWindow(start_minute=start, end_minute=end))
    return tuple(windows)


def normalize_override_windows(
    *,
    raw_windows: Sequence[RawOverrideWindow],
) -> tuple[OverrideAvailabilityWindow, ...]:
    """Anchors same-day/overnight override ranges to `[start, end)` (`end <= 2880`) and coalesces them."""
    combined = portion.empty()
    for raw in raw_windows:
        if raw.end_minute == 0:
            resolved_end = MINUTES_PER_DAY
        elif raw.start_minute < raw.end_minute:
            resolved_end = raw.end_minute
        else:
            resolved_end = raw.end_minute + MINUTES_PER_DAY
        combined |= portion.closedopen(raw.start_minute, resolved_end)
    return _extract_override_windows(interval=combined)


def coalesce_override_windows(
    *,
    windows: Sequence[OverrideAvailabilityWindow],
) -> tuple[OverrideAvailabilityWindow, ...]:
    """Validates and merges overlapping or adjacent override windows, enforcing the 24h max span."""
    combined = portion.empty()
    for window in windows:
        start, end = validate_override_window_bounds(
            start_minute=window.start_minute,
            end_minute=window.end_minute,
        )
        combined |= portion.closedopen(start, end)
    return _extract_override_windows(interval=combined)


def group_consecutive_overrides(
    *,
    overrides: Sequence[AvailabilityOverride],
    max_run_days: int = MAX_SPECIAL_DATE_RANGE_DAYS,
) -> tuple[GroupedSpecialSchedule, ...]:
    """Sorts overrides by date and groups consecutive dates sharing identical mode and windows."""
    max_run = require_positive_int(value=max_run_days, name="max_run_days")
    if not overrides:
        return ()

    seen_dates: set[date] = set()
    normalized: list[tuple[date, AvailabilityOverrideMode, tuple[OverrideAvailabilityWindow, ...]]] = []
    for override in overrides:
        override_date = require_plain_date(value=override.override_date, name="override_date")
        if override_date in seen_dates:
            raise ValueError(f"Duplicate override_date: {override_date.isoformat()}")
        seen_dates.add(override_date)

        mode = AvailabilityOverrideMode(override.override_mode)
        windows = coalesce_override_windows(windows=override.windows)
        if mode == AvailabilityOverrideMode.ADD and not windows:
            raise ValueError("ADD override must include at least one window")
        normalized.append((override_date, mode, windows))

    normalized.sort(key=lambda entry: entry[0])

    groups: list[GroupedSpecialSchedule] = []
    run_start, run_mode, run_windows = normalized[0]
    run_end = run_start
    for curr_date, curr_mode, curr_windows in normalized[1:]:
        can_extend = (
            curr_date == run_end + timedelta(days=1)
            and curr_mode == run_mode
            and curr_windows == run_windows
            and (run_end - run_start).days + 1 < max_run
        )
        if can_extend:
            run_end = curr_date
        else:
            groups.append(
                GroupedSpecialSchedule(
                    start_date=run_start,
                    end_date=run_end,
                    override_mode=run_mode,
                    windows=run_windows,
                )
            )
            run_start = curr_date
            run_end = curr_date
            run_mode = curr_mode
            run_windows = curr_windows

    groups.append(
        GroupedSpecialSchedule(
            start_date=run_start,
            end_date=run_end,
            override_mode=run_mode,
            windows=run_windows,
        )
    )
    return tuple(groups)
