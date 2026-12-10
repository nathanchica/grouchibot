from collections.abc import Sequence

import portion as P

from services.availability.types import (
    DAYS_PER_WEEK,
    MINUTES_PER_DAY,
    GroupedDaySchedule,
    LocalAvailabilityWindow,
    MinuteRange,
    RawLocalWindow,
)


def _extract_windows_from_day_intervals(
    *,
    day_intervals: Sequence[P.Interval],
) -> tuple[LocalAvailabilityWindow, ...]:
    windows: list[LocalAvailabilityWindow] = []
    for day in range(DAYS_PER_WEEK):
        interval = day_intervals[day]
        if interval.empty:
            continue
        for atomic in interval:
            windows.append(
                LocalAvailabilityWindow(
                    day_of_week=day,
                    start_minute=int(atomic.lower),
                    end_minute=int(atomic.upper),
                )
            )
    return tuple(windows)


def normalize_local_windows(
    *,
    raw_windows: Sequence[RawLocalWindow],
) -> tuple[LocalAvailabilityWindow, ...]:
    """Splits overnight ranges across day boundaries and coalesces intervals per weekday."""
    day_intervals: list[P.Interval] = [P.empty() for _ in range(DAYS_PER_WEEK)]
    for raw in raw_windows:
        end_minute = MINUTES_PER_DAY if raw.end_minute == 0 else raw.end_minute
        if raw.start_minute < end_minute:
            day_intervals[raw.day_of_week] |= P.closedopen(raw.start_minute, end_minute)
        else:
            day_intervals[raw.day_of_week] |= P.closedopen(raw.start_minute, MINUTES_PER_DAY)
            next_day = (raw.day_of_week + 1) % DAYS_PER_WEEK
            day_intervals[next_day] |= P.closedopen(0, end_minute)

    return _extract_windows_from_day_intervals(day_intervals=day_intervals)


def coalesce_local_windows(
    *,
    windows: Sequence[LocalAvailabilityWindow],
) -> tuple[LocalAvailabilityWindow, ...]:
    """Merges overlapping or adjacent same-day windows into sorted disjoint canonical intervals."""
    day_intervals: list[P.Interval] = [P.empty() for _ in range(DAYS_PER_WEEK)]
    for window in windows:
        day_intervals[window.day_of_week] |= P.closedopen(window.start_minute, window.end_minute)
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
