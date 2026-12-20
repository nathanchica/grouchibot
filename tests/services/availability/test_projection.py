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
    AvailableUserWindow,
    ProjectedDisplayDay,
    ProjectedDisplayWindow,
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
        UserAvailabilityBatchEntry(
            user_id=40,
            timezone="UTC",
            availability=UserAvailabilitySnapshot(
                user_id=40,
                updated_at=t_upd,
                weekly_windows=(WeeklyAvailabilityWindow(day_of_week=0, start_minute=600, end_minute=720),),
                is_paused=True,
            ),
        ),
    ]

    res = await projection.resolve_users_availability_in_utc(
        user_ids=[10, 20, 30, 40],
        window_start_utc=t_start,
        window_end_utc=t_end,
    )
    get_batch_mock.assert_awaited_once_with(
        user_ids=[10, 20, 30, 40],
        override_start_date=date(2026, 12, 12),
        override_end_date=date(2026, 12, 17),
    )
    assert res.missing_timezone_user_ids == frozenset({10})
    assert res.no_availability_user_ids == frozenset({20})
    assert res.paused_user_ids == frozenset({40})
    assert res.updated_at_by_user == {30: t_upd, 40: t_upd}
    assert res.intervals_by_user == {
        10: (),
        20: (),
        30: (
            UtcAvailabilityInterval(
                start_utc=datetime(2026, 12, 14, 10, 0, tzinfo=UTC),
                end_utc=datetime(2026, 12, 14, 12, 0, tzinfo=UTC),
            ),
        ),
        40: (),
    }
    assert ZoneInfo("UTC") is not None


async def test_resolve_users_availability_in_utc_skips_invalid_timezone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    t_start = datetime(2026, 12, 14, 0, 0, tzinfo=UTC)
    t_end = datetime(2026, 12, 15, 0, 0, tzinfo=UTC)
    monkeypatch.setattr(
        projection,
        "get_users_availability",
        AsyncMock(
            return_value=[
                UserAvailabilityBatchEntry(
                    user_id=10,
                    timezone="Invalid/Zone",
                    availability=UserAvailabilitySnapshot(
                        user_id=10,
                        updated_at=t_start,
                        weekly_windows=(WeeklyAvailabilityWindow(day_of_week=0, start_minute=600, end_minute=720),),
                    ),
                ),
                UserAvailabilityBatchEntry(
                    user_id=20,
                    timezone="UTC",
                    availability=UserAvailabilitySnapshot(
                        user_id=20,
                        updated_at=t_start,
                        weekly_windows=(WeeklyAvailabilityWindow(day_of_week=0, start_minute=600, end_minute=720),),
                    ),
                ),
            ]
        ),
    )

    res = await projection.resolve_users_availability_in_utc(
        user_ids=[10, 20],
        window_start_utc=t_start,
        window_end_utc=t_end,
    )
    assert res.missing_timezone_user_ids == frozenset({10})
    assert res.intervals_by_user[10] == ()
    assert res.intervals_by_user[20] == (
        UtcAvailabilityInterval(
            start_utc=datetime(2026, 12, 14, 10, 0, tzinfo=UTC),
            end_utc=datetime(2026, 12, 14, 12, 0, tzinfo=UTC),
        ),
    )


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


async def test_resolve_available_users_at_utc_handles_timezones_overrides_boundaries_and_lookahead(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Target: Fri 2026-12-11 03:00 UTC (Thu 2026-12-10 19:00 PST / Fri 2026-12-11 11:00 SGT)
    target_utc = datetime(2026, 12, 11, 3, 0, tzinfo=UTC)

    get_users_mock = AsyncMock(return_value=[])
    monkeypatch.setattr(projection, "get_users_availability", get_users_mock)

    assert await projection.resolve_available_users_at_utc(user_ids=[], target_utc=target_utc) == ()
    get_users_mock.assert_not_awaited()

    assert await projection.resolve_available_users_at_utc(user_ids=[1], target_utc=target_utc) == ()
    assert get_users_mock.await_args is not None
    assert get_users_mock.await_args.kwargs == {
        "user_ids": [1],
        "override_start_date": date(2026, 12, 9),
        "override_end_date": date(2026, 12, 20),
    }

    with pytest.raises(TypeError, match="Expected datetime"):
        await projection.resolve_available_users_at_utc(
            user_ids=[],
            target_utc="2026-12-11T03:00:00Z",  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError, match="positive"):
        await projection.resolve_available_users_at_utc(user_ids=[], target_utc=target_utc, lookahead_days=0)

    # User 1: LA weekly Thu 6pm-11pm (19:00-23:00 PST => 4h left until 2026-12-11 07:00 UTC)
    u1 = UserAvailabilityBatchEntry(
        user_id=1,
        timezone="America/Los_Angeles",
        availability=UserAvailabilitySnapshot(
            user_id=1,
            weekly_windows=(WeeklyAvailabilityWindow(day_of_week=3, start_minute=1080, end_minute=1380),),
        ),
    )
    # User 2: UTC 24/7 -> extends_beyond_lookahead=True, capped at target_utc + 7d
    u2 = UserAvailabilityBatchEntry(
        user_id=2,
        timezone="UTC",
        availability=UserAvailabilitySnapshot(
            user_id=2,
            weekly_windows=tuple(
                WeeklyAvailabilityWindow(day_of_week=d, start_minute=0, end_minute=1440) for d in range(7)
            ),
        ),
    )
    # User 3: UTC half-open end boundary at exactly 03:00 UTC (00:00-03:00) -> excluded
    u3 = UserAvailabilityBatchEntry(
        user_id=3,
        timezone="UTC",
        availability=UserAvailabilitySnapshot(
            user_id=3,
            weekly_windows=(WeeklyAvailabilityWindow(day_of_week=4, start_minute=0, end_minute=180),),
        ),
    )
    # User 4: UTC future window starting later at 04:00 UTC -> excluded
    u4 = UserAvailabilityBatchEntry(
        user_id=4,
        timezone="UTC",
        availability=UserAvailabilitySnapshot(
            user_id=4,
            weekly_windows=(WeeklyAvailabilityWindow(day_of_week=4, start_minute=240, end_minute=480),),
        ),
    )
    # User 5: LA weekly Thu 6pm-11pm cancelled by REPLACE day-off on Dec 10 -> excluded
    u5 = UserAvailabilityBatchEntry(
        user_id=5,
        timezone="America/Los_Angeles",
        availability=UserAvailabilitySnapshot(
            user_id=5,
            weekly_windows=(WeeklyAvailabilityWindow(day_of_week=3, start_minute=1080, end_minute=1380),),
            overrides=(AvailabilityOverride(date(2026, 12, 10), AvailabilityOverrideMode.REPLACE, ()),),
        ),
    )
    # User 6: LA ADD overnight override on Dec 10 (6pm-2am = 1080..1560) -> 7h left until 2026-12-11 10:00 UTC
    u6 = UserAvailabilityBatchEntry(
        user_id=6,
        timezone="America/Los_Angeles",
        availability=UserAvailabilitySnapshot(
            user_id=6,
            overrides=(
                AvailabilityOverride(
                    date(2026, 12, 10),
                    AvailabilityOverrideMode.ADD,
                    (OverrideAvailabilityWindow(start_minute=1080, end_minute=1560),),
                ),
            ),
        ),
    )
    # User 7: Continuous for exactly 7 days (03:00 UTC Dec 11 .. 03:00 UTC Dec 18), not beyond -> extends_beyond=False
    u7 = UserAvailabilityBatchEntry(
        user_id=7,
        timezone="UTC",
        availability=UserAvailabilitySnapshot(
            user_id=7,
            weekly_windows=(
                WeeklyAvailabilityWindow(day_of_week=4, start_minute=180, end_minute=1440),  # Fri 03:00-24:00
                *(WeeklyAvailabilityWindow(day_of_week=d, start_minute=0, end_minute=1440) for d in (5, 6, 0, 1, 2, 3)),
            ),
            overrides=(
                AvailabilityOverride(
                    date(2026, 12, 18),
                    AvailabilityOverrideMode.REPLACE,
                    (OverrideAvailabilityWindow(start_minute=0, end_minute=180),),
                ),
            ),
        ),
    )
    # User 8: Invalid timezone string -> skipped gracefully; User 9: None timezone -> skipped; User 10: empty -> skipped
    u8 = UserAvailabilityBatchEntry(
        user_id=8,
        timezone="Invalid/Zone",
        availability=UserAvailabilitySnapshot(
            user_id=8,
            weekly_windows=(WeeklyAvailabilityWindow(day_of_week=4, start_minute=0, end_minute=1440),),
        ),
    )
    u9 = UserAvailabilityBatchEntry(
        user_id=9,
        timezone=None,
        availability=UserAvailabilitySnapshot(
            user_id=9,
            weekly_windows=(WeeklyAvailabilityWindow(day_of_week=4, start_minute=0, end_minute=1440),),
        ),
    )
    u10 = UserAvailabilityBatchEntry(
        user_id=10,
        timezone="UTC",
        availability=UserAvailabilitySnapshot(user_id=10),
    )
    # User 11: UTC 24/7 but paused -> excluded even if snapshot carries windows
    u11 = UserAvailabilityBatchEntry(
        user_id=11,
        timezone="UTC",
        availability=UserAvailabilitySnapshot(
            user_id=11,
            weekly_windows=(WeeklyAvailabilityWindow(day_of_week=4, start_minute=0, end_minute=1440),),
            is_paused=True,
        ),
    )

    get_users_mock.reset_mock()
    get_users_mock.return_value = [u1, u2, u3, u4, u5, u6, u7, u8, u9, u10, u11]
    res = await projection.resolve_available_users_at_utc(
        user_ids=[1, 2, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 1],
        target_utc=target_utc,
        lookahead_days=7,
    )
    assert get_users_mock.await_args is not None
    assert get_users_mock.await_args.kwargs == {
        "user_ids": [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11],
        "override_start_date": date(2026, 12, 9),
        "override_end_date": date(2026, 12, 20),
    }
    assert res == (
        AvailableUserWindow(
            user_id=1,
            available_until_utc=datetime(2026, 12, 11, 7, 0, tzinfo=UTC),
            remaining=timedelta(hours=4),
            extends_beyond_lookahead=False,
        ),
        AvailableUserWindow(
            user_id=2,
            available_until_utc=datetime(2026, 12, 18, 3, 0, tzinfo=UTC),
            remaining=timedelta(days=7),
            extends_beyond_lookahead=True,
        ),
        AvailableUserWindow(
            user_id=6,
            available_until_utc=datetime(2026, 12, 11, 10, 0, tzinfo=UTC),
            remaining=timedelta(hours=7),
            extends_beyond_lookahead=False,
        ),
        AvailableUserWindow(
            user_id=7,
            available_until_utc=datetime(2026, 12, 18, 3, 0, tzinfo=UTC),
            remaining=timedelta(days=7),
            extends_beyond_lookahead=False,
        ),
    )

    with pytest.raises(ValueError, match="positive timedelta"):
        AvailableUserWindow(user_id=1, available_until_utc=target_utc, remaining=timedelta(0))
