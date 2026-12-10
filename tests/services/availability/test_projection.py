from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

from data.availability.constants import AvailabilityOverrideMode
from data.availability.types import (
    AvailabilityOverride,
    OverrideAvailabilityWindow,
    UserAvailabilityBatchEntry,
    UserAvailabilitySnapshot,
    WeeklyAvailabilityWindow,
)
from services.availability import projection
from services.availability.types import (
    ProjectedDisplayDay,
    ProjectedDisplayWindow,
    SpecialOverrideDateFeedback,
    UtcAvailabilityInterval,
)


def test_spring_forward_dst_gap_snapping_and_coalescing():
    # America/Los_Angeles springs forward on Sun 2026-03-08 at 02:00 -> 03:00 PDT (10:00 UTC).
    la = "America/Los_Angeles"
    win_start = datetime(2026, 3, 8, 8, 0, tzinfo=UTC)  # 00:00 PST
    win_end = datetime(2026, 3, 8, 13, 0, tzinfo=UTC)  # 06:00 PDT

    # Window completely inside skipped 02:00-03:00 hour is dropped.
    skipped_only = projection.project_user_availability_in_utc(
        weekly_windows=[WeeklyAvailabilityWindow(day_of_week=6, start_minute=120, end_minute=180)],
        overrides=(),
        timezone=la,
        window_start_utc=win_start,
        window_end_utc=win_end,
    )
    assert skipped_only == ()

    # 01:00-02:30 clips cleanly at 10:00 UTC (03:00 PDT transition instant).
    before_into_gap = projection.project_user_availability_in_utc(
        weekly_windows=[WeeklyAvailabilityWindow(day_of_week=6, start_minute=60, end_minute=150)],
        overrides=(),
        timezone=la,
        window_start_utc=win_start,
        window_end_utc=win_end,
    )
    assert before_into_gap == (
        UtcAvailabilityInterval(
            start_utc=datetime(2026, 3, 8, 9, 0, tzinfo=UTC),
            end_utc=datetime(2026, 3, 8, 10, 0, tzinfo=UTC),
        ),
    )

    # 02:30-04:00 snaps start to 10:00 UTC -> 11:00 UTC.
    gap_into_after = projection.project_user_availability_in_utc(
        weekly_windows=[WeeklyAvailabilityWindow(day_of_week=6, start_minute=150, end_minute=240)],
        overrides=(),
        timezone=la,
        window_start_utc=win_start,
        window_end_utc=win_end,
    )
    assert gap_into_after == (
        UtcAvailabilityInterval(
            start_utc=datetime(2026, 3, 8, 10, 0, tzinfo=UTC),
            end_utc=datetime(2026, 3, 8, 11, 0, tzinfo=UTC),
        ),
    )

    # 01:00-04:00 spans 2 real hours (09:00 UTC -> 11:00 UTC).
    spanning_gap = projection.project_user_availability_in_utc(
        weekly_windows=[WeeklyAvailabilityWindow(day_of_week=6, start_minute=60, end_minute=240)],
        overrides=(),
        timezone=la,
        window_start_utc=win_start,
        window_end_utc=win_end,
    )
    assert spanning_gap == (
        UtcAvailabilityInterval(
            start_utc=datetime(2026, 3, 8, 9, 0, tzinfo=UTC),
            end_utc=datetime(2026, 3, 8, 11, 0, tzinfo=UTC),
        ),
    )

    # Australia/Lord_Howe springs forward 30 mins (02:00 +10:30 -> 02:30 +11:00 on 2026-10-04 = 2026-10-03 15:30 UTC).
    lh = projection.project_user_availability_in_utc(
        weekly_windows=[WeeklyAvailabilityWindow(day_of_week=6, start_minute=90, end_minute=180)],
        overrides=(),
        timezone="Australia/Lord_Howe",
        window_start_utc=datetime(2026, 10, 3, 14, 0, tzinfo=UTC),
        window_end_utc=datetime(2026, 10, 3, 17, 0, tzinfo=UTC),
    )
    assert lh == (
        UtcAvailabilityInterval(
            start_utc=datetime(2026, 10, 3, 15, 0, tzinfo=UTC),
            end_utc=datetime(2026, 10, 3, 16, 0, tzinfo=UTC),
        ),
    )

    # America/Havana springs forward at midnight 2026-03-08 00:00 -> 01:00 (05:00 UTC).
    # Adjacent all-day Saturday (day=5) and all-day Sunday (day=6) must coalesce seamlessly without gap!
    havana = projection.project_user_availability_in_utc(
        weekly_windows=[
            WeeklyAvailabilityWindow(day_of_week=5, start_minute=0, end_minute=1440),
            WeeklyAvailabilityWindow(day_of_week=6, start_minute=0, end_minute=1440),
        ],
        overrides=(),
        timezone="America/Havana",
        window_start_utc=datetime(2026, 3, 7, 5, 0, tzinfo=UTC),
        window_end_utc=datetime(2026, 3, 9, 4, 0, tzinfo=UTC),
    )
    assert havana == (
        UtcAvailabilityInterval(
            start_utc=datetime(2026, 3, 7, 5, 0, tzinfo=UTC),
            end_utc=datetime(2026, 3, 9, 4, 0, tzinfo=UTC),
        ),
    )


def test_fall_back_dst_fold_utc_and_display_slicing():
    # America/Los_Angeles falls back on Sun 2026-11-01 at 02:00 PDT -> 01:00 PST (09:00 UTC).
    la = "America/Los_Angeles"
    win_start = datetime(2026, 11, 1, 7, 0, tzinfo=UTC)  # 00:00 PDT
    win_end = datetime(2026, 11, 1, 13, 0, tzinfo=UTC)  # 05:00 PST

    # 00:00-03:00 spans 4 real hours (07:00 UTC -> 11:00 UTC)
    span_4h = projection.project_user_availability_in_utc(
        weekly_windows=[WeeklyAvailabilityWindow(day_of_week=6, start_minute=0, end_minute=180)],
        overrides=(),
        timezone=la,
        window_start_utc=win_start,
        window_end_utc=win_end,
    )
    assert span_4h == (
        UtcAvailabilityInterval(
            start_utc=datetime(2026, 11, 1, 7, 0, tzinfo=UTC),
            end_utc=datetime(2026, 11, 1, 11, 0, tzinfo=UTC),
        ),
    )
    assert span_4h[0].duration == timedelta(hours=4)

    # 01:00-01:30 uses fold=0 for start (08:00 UTC) and fold=1 for end (09:30 UTC) -> 1.5 real hours
    fold_span = projection.project_user_availability_in_utc(
        weekly_windows=[WeeklyAvailabilityWindow(day_of_week=6, start_minute=60, end_minute=90)],
        overrides=(),
        timezone=la,
        window_start_utc=win_start,
        window_end_utc=win_end,
    )
    assert fold_span == (
        UtcAvailabilityInterval(
            start_utc=datetime(2026, 11, 1, 8, 0, tzinfo=UTC),
            end_utc=datetime(2026, 11, 1, 9, 30, tzinfo=UTC),
        ),
    )

    # Display slicing of UTC intervals crossing the fall-back fold (08:30 UTC = 01:30 PDT to 09:00 UTC = 01:00 PST)
    sliced_pre_fold = projection.project_utc_intervals_to_display_dates(
        intervals=[
            UtcAvailabilityInterval(
                start_utc=datetime(2026, 11, 1, 8, 30, tzinfo=UTC),
                end_utc=datetime(2026, 11, 1, 9, 0, tzinfo=UTC),
            )
        ],
        display_tz=la,
        start_date=date(2026, 11, 1),
        num_days=1,
    )
    assert sliced_pre_fold == (
        ProjectedDisplayDay(
            display_date=date(2026, 11, 1),
            windows=(ProjectedDisplayWindow(start_minute=90, end_minute=120),),
        ),
    )

    # Crossing across fold: 08:30 UTC (01:30 PDT) -> 09:30 UTC (01:30 PST) merges to [60, 120) (01:00-02:00)
    sliced_cross_fold = projection.project_utc_intervals_to_display_dates(
        intervals=[
            UtcAvailabilityInterval(
                start_utc=datetime(2026, 11, 1, 8, 30, tzinfo=UTC),
                end_utc=datetime(2026, 11, 1, 9, 30, tzinfo=UTC),
            )
        ],
        display_tz=la,
        start_date=date(2026, 11, 1),
        num_days=1,
    )
    assert sliced_cross_fold == (
        ProjectedDisplayDay(
            display_date=date(2026, 11, 1),
            windows=(ProjectedDisplayWindow(start_minute=60, end_minute=120),),
        ),
    )


def test_non_30_min_viewer_offset_and_cross_timezone_display_days():
    # User in UTC available 00:00-02:00 on 2026-12-10; viewer in Asia/Kathmandu (+05:45) sees 05:45-07:45.
    utc_intervals = (
        UtcAvailabilityInterval(
            start_utc=datetime(2026, 12, 10, 0, 0, tzinfo=UTC),
            end_utc=datetime(2026, 12, 10, 2, 0, tzinfo=UTC),
        ),
    )
    ktm_days = projection.project_utc_intervals_to_display_dates(
        intervals=utc_intervals,
        display_tz="Asia/Kathmandu",
        start_date=date(2026, 12, 10),
        num_days=1,
    )
    assert ktm_days == (
        ProjectedDisplayDay(
            display_date=date(2026, 12, 10),
            windows=(ProjectedDisplayWindow(start_minute=345, end_minute=465),),
        ),
    )


def test_weekly_with_add_replace_off_and_overnight_spillover_projection():
    # LA owner (PST = UTC-8 in Dec):
    # Weekly Fri 6-11pm (1080..1380), Sat 10am-2pm (600..840)
    # Overrides:
    # - Fri Dec 18 (ADD): 1-3pm (780..900) + 10pm-2am overnight (1320..1560)
    #   -> merges with Fri 6-11pm to 1-3pm, 6pm-2am (into Sat Dec 19 morning without replacing Sat 10am-2pm!)
    # - Fri Dec 25 (REPLACE off): ()
    # - Sat Dec 26 (REPLACE): 8-10pm (1200..1320)
    weekly = (
        WeeklyAvailabilityWindow(day_of_week=4, start_minute=1080, end_minute=1380),
        WeeklyAvailabilityWindow(day_of_week=5, start_minute=600, end_minute=840),
    )
    overrides = (
        AvailabilityOverride(
            override_date=date(2026, 12, 18),
            override_mode=AvailabilityOverrideMode.ADD,
            windows=(
                OverrideAvailabilityWindow(780, 900),
                OverrideAvailabilityWindow(1320, 1560),
            ),
        ),
        AvailabilityOverride(
            override_date=date(2026, 12, 25),
            override_mode=AvailabilityOverrideMode.REPLACE,
            windows=(),
        ),
        AvailabilityOverride(
            override_date=date(2026, 12, 26),
            override_mode=AvailabilityOverrideMode.REPLACE,
            windows=(OverrideAvailabilityWindow(1200, 1320),),
        ),
    )
    tz = "America/Los_Angeles"
    win_start = datetime(2026, 12, 18, 8, 0, tzinfo=UTC)  # Dec 18 00:00 PST
    win_end = datetime(2026, 12, 27, 8, 0, tzinfo=UTC)  # Dec 27 00:00 PST

    effective_utc = projection.project_user_availability_in_utc(
        weekly_windows=weekly,
        overrides=overrides,
        timezone=tz,
        window_start_utc=win_start,
        window_end_utc=win_end,
    )
    baseline_utc = projection.project_user_availability_in_utc(
        weekly_windows=weekly,
        overrides=(),
        timezone=tz,
        window_start_utc=win_start,
        window_end_utc=win_end,
    )
    display_days = projection.project_utc_intervals_to_display_dates(
        intervals=effective_utc,
        display_tz=tz,
        start_date=date(2026, 12, 18),
        num_days=9,
        baseline_intervals=baseline_utc,
    )
    by_date = {d.display_date: d for d in display_days}

    # Fri Dec 18: 1-3pm (780..900) and 6pm-12am (1080..1440), marked special
    assert by_date[date(2026, 12, 18)].is_special is True
    assert by_date[date(2026, 12, 18)].windows == (
        ProjectedDisplayWindow(780, 900),
        ProjectedDisplayWindow(1080, 1440),
    )
    # Sat Dec 19: gets 12am-2am spillover (0..120) AND retains regular 10am-2pm (600..840)!
    assert by_date[date(2026, 12, 19)].is_special is True
    assert by_date[date(2026, 12, 19)].windows == (
        ProjectedDisplayWindow(0, 120),
        ProjectedDisplayWindow(600, 840),
    )
    # Fri Dec 25: off (empty) and marked special
    assert by_date[date(2026, 12, 25)].is_special is True
    assert by_date[date(2026, 12, 25)].is_empty is True
    # Sat Dec 26: replaced with 8-10pm
    assert by_date[date(2026, 12, 26)].is_special is True
    assert by_date[date(2026, 12, 26)].windows == (ProjectedDisplayWindow(1200, 1320),)


def test_active_override_filtering_and_feedback_helpers():
    two_days_ago_ov = AvailabilityOverride(
        override_date=date(2026, 12, 8),
        override_mode=AvailabilityOverrideMode.REPLACE,
        windows=(OverrideAvailabilityWindow(1260, 1560),),
    )
    yesterday_day_off = AvailabilityOverride(
        override_date=date(2026, 12, 9),
        override_mode=AvailabilityOverrideMode.REPLACE,
        windows=(),
    )
    yesterday_overnight = AvailabilityOverride(
        override_date=date(2026, 12, 9),
        override_mode=AvailabilityOverrideMode.ADD,
        windows=(OverrideAvailabilityWindow(1260, 1560),),  # spills to Dec 10 02:00 (120m)
    )
    today_ov = AvailabilityOverride(
        override_date=date(2026, 12, 10),
        override_mode=AvailabilityOverrideMode.REPLACE,
        windows=(OverrideAvailabilityWindow(600, 720),),
    )

    at_0159 = datetime(2026, 12, 10, 1, 59)
    at_0200 = datetime(2026, 12, 10, 2, 0)
    assert projection.is_override_active(override=two_days_ago_ov, local_now=at_0159) is False
    assert projection.is_override_active(override=yesterday_day_off, local_now=at_0159) is False
    assert projection.is_override_active(override=yesterday_overnight, local_now=at_0159) is True
    assert projection.is_override_active(override=yesterday_overnight, local_now=at_0200) is False
    assert projection.is_override_active(override=today_ov, local_now=at_0200) is True

    filtered = projection.filter_active_overrides(
        overrides=[today_ov, two_days_ago_ov, yesterday_day_off, yesterday_overnight],
        local_now=at_0159,
    )
    assert filtered == (yesterday_overnight, today_ov)

    # Effective local ranges: all-day weekly + overnight ADD must succeed with > 1440 span
    weekly_all_day_fri = (WeeklyAvailabilityWindow(day_of_week=4, start_minute=0, end_minute=1440),)
    fri_add_overnight = AvailabilityOverride(
        override_date=date(2026, 12, 18),  # Fri
        override_mode=AvailabilityOverrideMode.ADD,
        windows=(OverrideAvailabilityWindow(1320, 1560),),
    )
    assert projection.compute_effective_local_ranges_for_date(
        target_date=date(2026, 12, 18),
        weekly_windows=weekly_all_day_fri,
        override=fri_add_overnight,
    ) == ((0, 1560),)

    # Redundant-ADD check: covered same-day, covered overnight into Sat morning, partial/uncovered, and REPLACE
    weekly_fri_sat = (
        WeeklyAvailabilityWindow(day_of_week=4, start_minute=1080, end_minute=1440),  # Fri 6pm-12am
        WeeklyAvailabilityWindow(day_of_week=5, start_minute=0, end_minute=240),  # Sat 12am-4am
    )
    covered_ov = AvailabilityOverride(
        date(2026, 12, 18),
        AvailabilityOverrideMode.ADD,
        (OverrideAvailabilityWindow(1260, 1560),),  # Fri 9pm-2am (covered across Fri+Sat!)
    )
    uncovered_ov = AvailabilityOverride(
        date(2026, 12, 18),
        AvailabilityOverrideMode.ADD,
        (OverrideAvailabilityWindow(900, 1140),),  # Fri 3pm-7pm (partially outside 6pm-12am)
    )
    replace_ov = AvailabilityOverride(
        date(2026, 12, 18),
        AvailabilityOverrideMode.REPLACE,
        (OverrideAvailabilityWindow(1200, 1320),),
    )
    assert projection.is_override_covered_by_weekly(override=covered_ov, weekly_windows=weekly_fri_sat) is True
    assert projection.is_override_covered_by_weekly(override=uncovered_ov, weekly_windows=weekly_fri_sat) is False
    assert projection.is_override_covered_by_weekly(override=replace_ov, weekly_windows=weekly_fri_sat) is False

    feedback = projection.build_special_override_feedback(
        overrides=[covered_ov, uncovered_ov, replace_ov],
        weekly_windows=weekly_fri_sat,
    )
    assert feedback == (
        SpecialOverrideDateFeedback(
            override=covered_ov,
            effective_ranges=((1080, 1560),),
            already_covered_by_weekly=True,
        ),
        SpecialOverrideDateFeedback(
            override=uncovered_ov,
            effective_ranges=((900, 1440),),
            already_covered_by_weekly=False,
        ),
        SpecialOverrideDateFeedback(
            override=replace_ov,
            effective_ranges=((1200, 1320),),
            already_covered_by_weekly=False,
        ),
    )


def test_project_further_special_display_days_cross_tz_and_redundant_filtering():
    assert (
        projection.project_further_special_display_days(
            weekly_windows=(),
            active_overrides=(),
            owner_tz="UTC",
            display_tz="UTC",
            after_display_date=date(2026, 12, 16),
        )
        == ()
    )

    weekly = (WeeklyAvailabilityWindow(day_of_week=4, start_minute=1080, end_minute=1380),)  # Fri 6-11pm LA
    overrides = (
        # Dec 11 is inside 7-day window ending Dec 16 -> skipped
        AvailabilityOverride(date(2026, 12, 11), AvailabilityOverrideMode.REPLACE, ()),
        # Dec 18 redundant ADD (6-9pm inside 6-11pm) -> effective == baseline -> skipped
        AvailabilityOverride(
            date(2026, 12, 18),
            AvailabilityOverrideMode.ADD,
            (OverrideAvailabilityWindow(1080, 1260),),
        ),
        # Dec 25 off (Fri 6-11pm LA = Sat Dec 26 11:00-16:00 Tokyo) -> affects Sat Dec 26 in Tokyo!
        AvailabilityOverride(date(2026, 12, 25), AvailabilityOverrideMode.REPLACE, ()),
        # Jan 1 off
        AvailabilityOverride(date(2027, 1, 1), AvailabilityOverrideMode.REPLACE, ()),
    )
    further_tokyo = projection.project_further_special_display_days(
        weekly_windows=weekly,
        active_overrides=overrides,
        owner_tz="America/Los_Angeles",
        display_tz="Asia/Tokyo",
        after_display_date=date(2026, 12, 16),
    )
    assert further_tokyo == (
        ProjectedDisplayDay(display_date=date(2026, 12, 26), windows=(), is_special=True),
        ProjectedDisplayDay(display_date=date(2027, 1, 2), windows=(), is_special=True),
    )


async def test_resolve_users_availability_in_utc(monkeypatch: pytest.MonkeyPatch):
    t_start = datetime(2026, 12, 14, 0, 0, tzinfo=UTC)
    t_end = datetime(2026, 12, 15, 0, 0, tzinfo=UTC)

    get_batch_mock = AsyncMock()
    monkeypatch.setattr(projection, "get_users_availability", get_batch_mock)

    empty_res = await projection.resolve_users_availability_in_utc(
        user_ids=[],
        window_start_utc=t_start,
        window_end_utc=t_end,
    )
    assert empty_res.intervals_by_user == {}
    get_batch_mock.assert_not_awaited()

    with pytest.raises(ValueError, match="before window_end_utc"):
        await projection.resolve_users_availability_in_utc(
            user_ids=[1],
            window_start_utc=t_end,
            window_end_utc=t_start,
        )

    t_upd = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
    get_batch_mock.return_value = [
        UserAvailabilityBatchEntry(
            user_id=10,
            timezone=None,
            availability=UserAvailabilitySnapshot(user_id=10),
        ),
        UserAvailabilityBatchEntry(
            user_id=20,
            timezone="UTC",
            availability=UserAvailabilitySnapshot(user_id=20),
        ),
        UserAvailabilityBatchEntry(
            user_id=30,
            timezone="UTC",
            availability=UserAvailabilitySnapshot(
                user_id=30,
                updated_at=t_upd,
                weekly_windows=(WeeklyAvailabilityWindow(day_of_week=0, start_minute=600, end_minute=720),),
            ),
        ),
    ]

    res = await projection.resolve_users_availability_in_utc(
        user_ids=[10, 20, 30],
        window_start_utc=t_start,
        window_end_utc=t_end,
    )
    get_batch_mock.assert_awaited_once_with(
        user_ids=[10, 20, 30],
        override_start_date=date(2026, 12, 12),
        override_end_date=date(2026, 12, 17),
    )
    assert res.missing_timezone_user_ids == frozenset({10})
    assert res.no_availability_user_ids == frozenset({20})
    assert res.updated_at_by_user == {30: t_upd}
    assert res.intervals_by_user == {
        10: (),
        20: (),
        30: (
            UtcAvailabilityInterval(
                start_utc=datetime(2026, 12, 14, 10, 0, tzinfo=UTC),
                end_utc=datetime(2026, 12, 14, 12, 0, tzinfo=UTC),
            ),
        ),
    }
    assert ZoneInfo("UTC") is not None


def test_midnight_fall_back_and_day_end_fold_slicing():
    # Atlantic/Azores falls back at 2026-10-25 01:00 +00:00 -> 00:00 -01:00 (01:00 UTC).
    # Sat 22:00-24:00 must end at 00:00 UTC (fold=0), not spill an extra hour into Sunday.
    azores_sat = projection.project_user_availability_in_utc(
        weekly_windows=[WeeklyAvailabilityWindow(day_of_week=5, start_minute=1320, end_minute=1440)],
        overrides=(),
        timezone="Atlantic/Azores",
        window_start_utc=datetime(2026, 10, 24, 20, 0, tzinfo=UTC),
        window_end_utc=datetime(2026, 10, 25, 5, 0, tzinfo=UTC),
    )
    assert azores_sat == (
        UtcAvailabilityInterval(
            start_utc=datetime(2026, 10, 24, 22, 0, tzinfo=UTC),
            end_utc=datetime(2026, 10, 25, 0, 0, tzinfo=UTC),
        ),
    )

    # Sun 00:00-00:30 starts at 00:00 UTC (fold=0) and ends at 01:30 UTC (fold=1).
    azores_sun = projection.project_user_availability_in_utc(
        weekly_windows=[WeeklyAvailabilityWindow(day_of_week=6, start_minute=0, end_minute=30)],
        overrides=(),
        timezone="Atlantic/Azores",
        window_start_utc=datetime(2026, 10, 24, 20, 0, tzinfo=UTC),
        window_end_utc=datetime(2026, 10, 25, 5, 0, tzinfo=UTC),
    )
    assert azores_sun == (
        UtcAvailabilityInterval(
            start_utc=datetime(2026, 10, 25, 0, 0, tzinfo=UTC),
            end_utc=datetime(2026, 10, 25, 1, 30, tzinfo=UTC),
        ),
    )

    # Display slicing crossing a fall-back fold all the way to day_end_utc preserves repeated earlier minutes.
    la_to_midnight = projection.project_utc_intervals_to_display_dates(
        intervals=[
            UtcAvailabilityInterval(
                start_utc=datetime(2026, 11, 1, 8, 30, tzinfo=UTC),
                end_utc=datetime(2026, 11, 2, 8, 0, tzinfo=UTC),
            )
        ],
        display_tz="America/Los_Angeles",
        start_date=date(2026, 11, 1),
        num_days=1,
    )
    assert la_to_midnight == (
        ProjectedDisplayDay(
            display_date=date(2026, 11, 1),
            windows=(ProjectedDisplayWindow(start_minute=60, end_minute=1440),),
        ),
    )

    # America/Santiago falls back at 2026-04-05 03:00 UTC (2026-04-04 23:59:59 -03 -> 23:00 -04).
    santiago_to_midnight = projection.project_utc_intervals_to_display_dates(
        intervals=[
            UtcAvailabilityInterval(
                start_utc=datetime(2026, 4, 5, 2, 30, tzinfo=UTC),
                end_utc=datetime(2026, 4, 5, 4, 0, tzinfo=UTC),
            )
        ],
        display_tz="America/Santiago",
        start_date=date(2026, 4, 4),
        num_days=1,
    )
    assert santiago_to_midnight == (
        ProjectedDisplayDay(
            display_date=date(2026, 4, 4),
            windows=(ProjectedDisplayWindow(start_minute=1380, end_minute=1440),),
        ),
    )


def test_has_active_overrides_and_project_effective_display_days():
    expired_off = AvailabilityOverride(date(2026, 12, 9), AvailabilityOverrideMode.REPLACE, ())
    active_off = AvailabilityOverride(date(2026, 12, 11), AvailabilityOverrideMode.REPLACE, ())
    assert projection.has_active_overrides(overrides=(expired_off,), local_now=datetime(2026, 12, 10, 10, 0)) is False
    assert (
        projection.has_active_overrides(
            overrides=(expired_off, active_off),
            local_now=datetime(2026, 12, 10, 10, 0),
        )
        is True
    )

    weekly = (WeeklyAvailabilityWindow(day_of_week=4, start_minute=1080, end_minute=1380),)  # Fri 6-11pm
    no_ov_days = projection.project_effective_display_days(
        weekly_windows=weekly,
        active_overrides=(),
        owner_tz="UTC",
        display_tz="UTC",
        start_date=date(2026, 12, 11),
        num_days=1,
    )
    assert no_ov_days == (
        ProjectedDisplayDay(
            display_date=date(2026, 12, 11),
            windows=(ProjectedDisplayWindow(1080, 1380),),
            is_special=False,
        ),
    )

    ov_days = projection.project_effective_display_days(
        weekly_windows=weekly,
        active_overrides=(active_off,),
        owner_tz="UTC",
        display_tz="UTC",
        start_date=date(2026, 12, 11),
        num_days=1,
    )
    assert ov_days == (
        ProjectedDisplayDay(
            display_date=date(2026, 12, 11),
            windows=(),
            is_special=True,
        ),
    )
