from datetime import date, datetime

import pytest

from services.availability.intervals import (
    OverrideSpanExceedsDayError,
    coalesce_local_windows,
    coalesce_override_windows,
    group_consecutive_overrides,
    group_identical_schedule_days,
    group_windows_by_day,
    normalize_local_windows,
    normalize_override_windows,
    total_weekly_minutes,
)
from services.availability.types import (
    AvailabilityOverride,
    AvailabilityOverrideMode,
    GroupedDaySchedule,
    GroupedSpecialSchedule,
    LocalAvailabilityWindow,
    OverrideAvailabilityWindow,
    RawLocalWindow,
    RawOverrideWindow,
    Weekday,
    require_non_negative_int,
    require_plain_date,
    require_plain_int,
    require_positive_int,
)


def test_local_availability_window_validates_bounds_and_granularity():
    window = LocalAvailabilityWindow(day_of_week=Weekday.MON, start_minute=0, end_minute=1440)
    assert window.duration_minutes == 1440

    with pytest.raises(ValueError, match="integer"):
        LocalAvailabilityWindow(day_of_week=True, start_minute=0, end_minute=60)
    with pytest.raises(ValueError, match="integer"):
        LocalAvailabilityWindow(day_of_week=0, start_minute=False, end_minute=60)
    with pytest.raises(ValueError, match="integer"):
        LocalAvailabilityWindow(day_of_week=1.5, start_minute=0, end_minute=60)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="integer"):
        LocalAvailabilityWindow(day_of_week="0", start_minute=0, end_minute=60)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="integer"):
        require_plain_int(value=1.5, name="minute")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="integer"):
        require_positive_int(value=1.5, name="days")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="integer"):
        require_non_negative_int(value="0", name="offset")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="start_date must be a date"):
        require_plain_date(value="2026-12-24", name="start_date")  # type: ignore[arg-type]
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
        RawLocalWindow(day_of_week=0, start_minute=0, end_minute=True)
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


def test_raw_override_window_and_grouped_special_schedule_validation():
    overnight = RawOverrideWindow(start_minute=1260, end_minute=120)
    assert (overnight.start_minute, overnight.end_minute) == (1260, 120)
    full_24_from_8am = RawOverrideWindow(start_minute=480, end_minute=1920)
    assert (full_24_from_8am.start_minute, full_24_from_8am.end_minute) == (480, 1920)

    with pytest.raises(ValueError, match="integer"):
        RawOverrideWindow(start_minute=True, end_minute=60)
    with pytest.raises(ValueError, match="start_minute"):
        RawOverrideWindow(start_minute=-30, end_minute=60)
    with pytest.raises(ValueError, match="start_minute"):
        RawOverrideWindow(start_minute=1440, end_minute=1470)
    with pytest.raises(ValueError, match="end_minute"):
        RawOverrideWindow(start_minute=0, end_minute=2910)
    with pytest.raises(ValueError, match="multiples of 30"):
        RawOverrideWindow(start_minute=15, end_minute=60)
    with pytest.raises(ValueError, match="zero-length"):
        RawOverrideWindow(start_minute=600, end_minute=600)
    with pytest.raises(ValueError, match="exceed 1440"):
        RawOverrideWindow(start_minute=120, end_minute=1680)

    grouped_off = GroupedSpecialSchedule(
        start_date=date(2026, 12, 24),
        end_date=date(2026, 12, 26),
        override_mode=AvailabilityOverrideMode.REPLACE,
        windows=(),
    )
    assert grouped_off.is_day_off is True

    with pytest.raises(ValueError, match="start_date"):
        GroupedSpecialSchedule(
            start_date=datetime(2026, 12, 24),
            end_date=date(2026, 12, 26),
            override_mode=AvailabilityOverrideMode.REPLACE,
        )
    with pytest.raises(ValueError, match="start_date"):
        GroupedSpecialSchedule(
            start_date="2026-12-24",  # type: ignore[arg-type]
            end_date=date(2026, 12, 26),
            override_mode=AvailabilityOverrideMode.REPLACE,
        )
    with pytest.raises(ValueError, match="end_date"):
        GroupedSpecialSchedule(
            start_date=date(2026, 12, 24),
            end_date=datetime(2026, 12, 26),
            override_mode=AvailabilityOverrideMode.REPLACE,
        )
    with pytest.raises(ValueError, match="after end_date"):
        GroupedSpecialSchedule(
            start_date=date(2026, 12, 26),
            end_date=date(2026, 12, 24),
            override_mode=AvailabilityOverrideMode.REPLACE,
        )
    with pytest.raises(ValueError, match="ADD override"):
        GroupedSpecialSchedule(
            start_date=date(2026, 12, 24),
            end_date=date(2026, 12, 24),
            override_mode=AvailabilityOverrideMode.ADD,
            windows=(),
        )


def test_normalize_and_coalesce_override_windows():
    assert normalize_override_windows(raw_windows=[]) == ()
    assert coalesce_override_windows(windows=[]) == ()

    normalized = normalize_override_windows(
        raw_windows=[
            RawOverrideWindow(start_minute=1260, end_minute=120),  # 9pm-2am -> 1260..1560
            RawOverrideWindow(start_minute=1080, end_minute=1260),  # 6pm-9pm -> merges to 1080..1560
            RawOverrideWindow(start_minute=480, end_minute=600),
            # 2am-12am -> 120..1440 -> merges with 480..600 & 1080..1560
            RawOverrideWindow(start_minute=120, end_minute=0),
        ]
    )
    # Wait: 120..1440 merged with 1080..1560 is 120..1560 (1440 minutes = 24h!)
    assert normalized == (OverrideAvailabilityWindow(start_minute=120, end_minute=1560),)

    # Exceeding 24h after coalescing raises OverrideSpanExceedsDayError
    with pytest.raises(OverrideSpanExceedsDayError) as exc_info:
        normalize_override_windows(
            raw_windows=[
                RawOverrideWindow(start_minute=480, end_minute=1920),  # 8am + 24h
                RawOverrideWindow(start_minute=420, end_minute=600),  # 7am - 10am
            ]
        )
    assert (exc_info.value.start_minute, exc_info.value.end_minute) == (420, 1920)

    with pytest.raises(OverrideSpanExceedsDayError):
        coalesce_override_windows(
            windows=[
                OverrideAvailabilityWindow(start_minute=0, end_minute=600),
                OverrideAvailabilityWindow(start_minute=540, end_minute=1500),
            ]
        )


def test_group_consecutive_overrides_merges_and_chunks_by_max_run_days():
    assert group_consecutive_overrides(overrides=[]) == ()

    w_evening = (OverrideAvailabilityWindow(start_minute=1080, end_minute=1320),)
    overrides = [
        AvailabilityOverride(date(2026, 12, 26), AvailabilityOverrideMode.REPLACE, ()),
        AvailabilityOverride(date(2026, 12, 24), AvailabilityOverrideMode.REPLACE, ()),
        AvailabilityOverride(date(2026, 12, 25), AvailabilityOverrideMode.REPLACE, ()),
        AvailabilityOverride(date(2026, 12, 27), AvailabilityOverrideMode.ADD, w_evening),
        AvailabilityOverride(date(2026, 12, 28), AvailabilityOverrideMode.REPLACE, w_evening),
        AvailabilityOverride(date(2026, 12, 30), AvailabilityOverrideMode.REPLACE, ()),
        AvailabilityOverride(date(2026, 12, 31), AvailabilityOverrideMode.REPLACE, ()),
        AvailabilityOverride(date(2027, 1, 1), AvailabilityOverrideMode.REPLACE, ()),
    ]
    grouped = group_consecutive_overrides(overrides=overrides, max_run_days=2)
    assert grouped == (
        GroupedSpecialSchedule(date(2026, 12, 24), date(2026, 12, 25), AvailabilityOverrideMode.REPLACE, ()),
        GroupedSpecialSchedule(date(2026, 12, 26), date(2026, 12, 26), AvailabilityOverrideMode.REPLACE, ()),
        GroupedSpecialSchedule(date(2026, 12, 27), date(2026, 12, 27), AvailabilityOverrideMode.ADD, w_evening),
        GroupedSpecialSchedule(date(2026, 12, 28), date(2026, 12, 28), AvailabilityOverrideMode.REPLACE, w_evening),
        GroupedSpecialSchedule(date(2026, 12, 30), date(2026, 12, 31), AvailabilityOverrideMode.REPLACE, ()),
        GroupedSpecialSchedule(date(2027, 1, 1), date(2027, 1, 1), AvailabilityOverrideMode.REPLACE, ()),
    )

    with pytest.raises(ValueError, match="Duplicate override_date"):
        group_consecutive_overrides(
            overrides=[
                AvailabilityOverride(date(2026, 12, 24), AvailabilityOverrideMode.REPLACE, ()),
                AvailabilityOverride(date(2026, 12, 24), AvailabilityOverrideMode.REPLACE, ()),
            ]
        )
    with pytest.raises(ValueError, match="ADD override"):
        group_consecutive_overrides(
            overrides=[AvailabilityOverride(date(2026, 12, 24), AvailabilityOverrideMode.ADD, ())]
        )
    with pytest.raises(ValueError, match="max_run_days"):
        group_consecutive_overrides(overrides=[], max_run_days=0)
    with pytest.raises(ValueError, match="integer"):
        group_consecutive_overrides(overrides=[], max_run_days=True)
