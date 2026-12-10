import pytest

from services.availability.intervals import (
    coalesce_local_windows,
    group_identical_schedule_days,
    group_windows_by_day,
    normalize_local_windows,
    total_weekly_minutes,
)
from services.availability.types import (
    GroupedDaySchedule,
    LocalAvailabilityWindow,
    RawLocalWindow,
    Weekday,
)


def test_local_availability_window_validates_bounds_and_granularity():
    window = LocalAvailabilityWindow(day_of_week=Weekday.MON, start_minute=0, end_minute=1440)
    assert window.duration_minutes == 1440

    with pytest.raises(ValueError, match="integer"):
        LocalAvailabilityWindow(day_of_week=True, start_minute=0, end_minute=60)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="integer"):
        LocalAvailabilityWindow(day_of_week=0, start_minute=False, end_minute=60)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="day_of_week"):
        LocalAvailabilityWindow(day_of_week=-1, start_minute=0, end_minute=60)
    with pytest.raises(ValueError, match="day_of_week"):
        LocalAvailabilityWindow(day_of_week=7, start_minute=0, end_minute=60)
    with pytest.raises(ValueError, match="start_minute"):
        LocalAvailabilityWindow(day_of_week=0, start_minute=-30, end_minute=60)
    with pytest.raises(ValueError, match="start_minute"):
        LocalAvailabilityWindow(day_of_week=0, start_minute=1440, end_minute=1440)
    with pytest.raises(ValueError, match="end_minute"):
        LocalAvailabilityWindow(day_of_week=0, start_minute=60, end_minute=60)
    with pytest.raises(ValueError, match="end_minute"):
        LocalAvailabilityWindow(day_of_week=0, start_minute=120, end_minute=60)
    with pytest.raises(ValueError, match="end_minute"):
        LocalAvailabilityWindow(day_of_week=0, start_minute=120, end_minute=1470)
    with pytest.raises(ValueError, match="multiples of 30"):
        LocalAvailabilityWindow(day_of_week=0, start_minute=15, end_minute=60)
    with pytest.raises(ValueError, match="multiples of 30"):
        LocalAvailabilityWindow(day_of_week=0, start_minute=0, end_minute=45)


def test_raw_local_window_allows_overnight_and_midnight_but_rejects_invalid():
    overnight = RawLocalWindow(day_of_week=Weekday.FRI, start_minute=1260, end_minute=120)
    assert overnight.start_minute == 1260 and overnight.end_minute == 120

    midnight_end = RawLocalWindow(day_of_week=Weekday.FRI, start_minute=1080, end_minute=0)
    assert midnight_end.end_minute == 0

    full_day_zero = RawLocalWindow(day_of_week=Weekday.SUN, start_minute=0, end_minute=0)
    assert full_day_zero.start_minute == 0 and full_day_zero.end_minute == 0

    with pytest.raises(ValueError, match="integer"):
        RawLocalWindow(day_of_week=0, start_minute=0, end_minute=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="day_of_week"):
        RawLocalWindow(day_of_week=7, start_minute=0, end_minute=60)
    with pytest.raises(ValueError, match="start_minute"):
        RawLocalWindow(day_of_week=0, start_minute=1440, end_minute=1440)
    with pytest.raises(ValueError, match="end_minute"):
        RawLocalWindow(day_of_week=0, start_minute=0, end_minute=1470)
    with pytest.raises(ValueError, match="multiples of 30"):
        RawLocalWindow(day_of_week=0, start_minute=0, end_minute=15)
    with pytest.raises(ValueError, match="zero-length"):
        RawLocalWindow(day_of_week=0, start_minute=1080, end_minute=1080)


def test_normalize_local_windows_handles_same_day_midnight_and_full_day():
    assert normalize_local_windows(raw_windows=[]) == ()

    normalized = normalize_local_windows(
        raw_windows=[
            RawLocalWindow(day_of_week=Weekday.TUE, start_minute=1080, end_minute=0),
            RawLocalWindow(day_of_week=Weekday.MON, start_minute=0, end_minute=0),
            RawLocalWindow(day_of_week=Weekday.WED, start_minute=0, end_minute=1440),
            RawLocalWindow(day_of_week=Weekday.THU, start_minute=540, end_minute=720),
        ]
    )
    assert normalized == (
        LocalAvailabilityWindow(day_of_week=Weekday.MON, start_minute=0, end_minute=1440),
        LocalAvailabilityWindow(day_of_week=Weekday.TUE, start_minute=1080, end_minute=1440),
        LocalAvailabilityWindow(day_of_week=Weekday.WED, start_minute=0, end_minute=1440),
        LocalAvailabilityWindow(day_of_week=Weekday.THU, start_minute=540, end_minute=720),
    )


def test_normalize_local_windows_splits_overnight_and_wraps_sunday_to_monday():
    normalized = normalize_local_windows(
        raw_windows=[
            RawLocalWindow(day_of_week=Weekday.FRI, start_minute=1260, end_minute=120),
            RawLocalWindow(day_of_week=Weekday.SUN, start_minute=1320, end_minute=120),
        ]
    )
    assert normalized == (
        LocalAvailabilityWindow(day_of_week=Weekday.MON, start_minute=0, end_minute=120),
        LocalAvailabilityWindow(day_of_week=Weekday.FRI, start_minute=1260, end_minute=1440),
        LocalAvailabilityWindow(day_of_week=Weekday.SAT, start_minute=0, end_minute=120),
        LocalAvailabilityWindow(day_of_week=Weekday.SUN, start_minute=1320, end_minute=1440),
    )


def test_normalize_local_windows_coalesces_overlapping_touching_and_spillover():
    normalized = normalize_local_windows(
        raw_windows=[
            # Overlapping + touching + duplicate on Monday
            RawLocalWindow(day_of_week=Weekday.MON, start_minute=1200, end_minute=1380),
            RawLocalWindow(day_of_week=Weekday.MON, start_minute=1080, end_minute=1260),
            RawLocalWindow(day_of_week=Weekday.MON, start_minute=1380, end_minute=1440),
            RawLocalWindow(day_of_week=Weekday.MON, start_minute=1080, end_minute=1200),
            # Overnight spillover from Sun 10pm-2am touching Mon 2am-5am
            RawLocalWindow(day_of_week=Weekday.SUN, start_minute=1320, end_minute=120),
            RawLocalWindow(day_of_week=Weekday.MON, start_minute=120, end_minute=300),
        ]
    )
    assert normalized == (
        LocalAvailabilityWindow(day_of_week=Weekday.MON, start_minute=0, end_minute=300),
        LocalAvailabilityWindow(day_of_week=Weekday.MON, start_minute=1080, end_minute=1440),
        LocalAvailabilityWindow(day_of_week=Weekday.SUN, start_minute=1320, end_minute=1440),
    )


def test_coalesce_total_minutes_and_grouping_helpers():
    raw_list = [
        LocalAvailabilityWindow(day_of_week=Weekday.FRI, start_minute=1080, end_minute=1260),
        LocalAvailabilityWindow(day_of_week=Weekday.MON, start_minute=1080, end_minute=1200),
        LocalAvailabilityWindow(day_of_week=Weekday.MON, start_minute=1140, end_minute=1260),
        LocalAvailabilityWindow(day_of_week=Weekday.WED, start_minute=1080, end_minute=1260),
        LocalAvailabilityWindow(day_of_week=Weekday.SAT, start_minute=600, end_minute=900),
    ]
    coalesced = coalesce_local_windows(windows=raw_list)
    assert coalesced == (
        LocalAvailabilityWindow(day_of_week=Weekday.MON, start_minute=1080, end_minute=1260),
        LocalAvailabilityWindow(day_of_week=Weekday.WED, start_minute=1080, end_minute=1260),
        LocalAvailabilityWindow(day_of_week=Weekday.FRI, start_minute=1080, end_minute=1260),
        LocalAvailabilityWindow(day_of_week=Weekday.SAT, start_minute=600, end_minute=900),
    )
    # 3 days * 180m + 300m = 840m (overlap on Mon not double-counted)
    assert total_weekly_minutes(windows=raw_list) == 840

    by_day = group_windows_by_day(windows=raw_list)
    assert list(by_day.keys()) == [Weekday.MON, Weekday.WED, Weekday.FRI, Weekday.SAT]
    assert by_day[Weekday.MON] == (
        LocalAvailabilityWindow(day_of_week=Weekday.MON, start_minute=1080, end_minute=1260),
    )

    groups = group_identical_schedule_days(windows=raw_list)
    assert groups == (
        GroupedDaySchedule(days=(Weekday.MON, Weekday.WED, Weekday.FRI), ranges=((1080, 1260),)),
        GroupedDaySchedule(days=(Weekday.SAT,), ranges=((600, 900),)),
    )
