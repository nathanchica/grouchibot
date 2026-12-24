from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from lark import Lark
from lark.parsers.lalr_analysis import LALR_Analyzer

from services.availability.errors import (
    AvailabilityError,
    AvailabilityErrorCode,
    AvailabilityFindTimeReason,
)
from services.availability.find_parser import FIND_TIME_GRAMMAR, parse_availability_find_time
from services.availability.types import (
    AVAILABILITY_OVERRIDE_MAX_HORIZON_DAYS,
    MAX_FIND_WHEN_INPUT_LENGTH,
    MIN_FIND_OFFSET_SECONDS,
)

# 2026-12-10 10:00 AM PST == 2026-12-10 18:00 UTC (Thursday)
LA_TZ = "America/Los_Angeles"
BASE_NOW_UTC = datetime(2026, 12, 10, 18, 0, tzinfo=UTC)


def test_find_time_grammar_has_zero_lalr_conflicts() -> None:
    parser = Lark(FIND_TIME_GRAMMAR, parser="lalr", start="start")
    analyzer = LALR_Analyzer(parser.parser.parser_conf, debug=False, strict=True)
    analyzer.compute_lalr()


def test_parse_find_time_now_and_blank_inputs() -> None:
    for raw_when in (None, "", "   ", "\t\u2003\n", "\u200d", "now", "  NOW  "):
        parsed = parse_availability_find_time(
            raw_when=raw_when,
            now_utc=BASE_NOW_UTC,
            timezone=LA_TZ,
        )
        assert parsed.target_utc == BASE_NOW_UTC
        assert parsed.is_now is True

    # Naive now_utc is normalized to UTC and ZoneInfo instance is accepted directly
    naive_now = BASE_NOW_UTC.replace(tzinfo=None)
    parsed_naive = parse_availability_find_time(
        raw_when="now",
        now_utc=naive_now,
        timezone=ZoneInfo(LA_TZ),
    )
    assert parsed_naive.target_utc == BASE_NOW_UTC
    assert parsed_naive.is_now is True

    # Unicode Zs spaces & ZWJ chars are cleaned
    parsed_zwj = parse_availability_find_time(
        raw_when="tomorrow\u2003at\u200d 6pm",
        now_utc=BASE_NOW_UTC,
        timezone=LA_TZ,
    )
    assert parsed_zwj.target_utc == datetime(2026, 12, 12, 2, 0, tzinfo=UTC)
    assert parsed_zwj.is_now is False


@pytest.mark.parametrize(
    ("raw_when", "expected_delta"),
    [
        ("in 1m", timedelta(minutes=1)),
        ("in 30m", timedelta(minutes=30)),
        ("in 2hrs", timedelta(hours=2)),
        ("IN   1h   30m", timedelta(hours=1, minutes=30)),
        ("in 1.5h", timedelta(minutes=90)),
        ("in 2 days", timedelta(days=2)),
        (f"in {AVAILABILITY_OVERRIDE_MAX_HORIZON_DAYS} days", timedelta(days=AVAILABILITY_OVERRIDE_MAX_HORIZON_DAYS)),
    ],
)
def test_parse_find_time_relative_offsets(raw_when: str, expected_delta: timedelta) -> None:
    parsed = parse_availability_find_time(
        raw_when=raw_when,
        now_utc=BASE_NOW_UTC,
        timezone=LA_TZ,
    )
    assert parsed.target_utc == BASE_NOW_UTC + expected_delta
    assert parsed.is_now is False


@pytest.mark.parametrize(
    ("raw_when", "expected_reason", "expected_token"),
    [
        ("in", AvailabilityFindTimeReason.MISSING_DURATION, "in"),
        ("in   ", AvailabilityFindTimeReason.MISSING_DURATION, "in"),
        ("in in", AvailabilityFindTimeReason.INVALID_DURATION, "in"),
        ("in banana", AvailabilityFindTimeReason.INVALID_DURATION, "banana"),
        ("in 5", AvailabilityFindTimeReason.MISSING_DURATION_UNIT, "5"),
        ("in 0m", AvailabilityFindTimeReason.NON_POSITIVE_DURATION, "0m"),
        ("in -2h", AvailabilityFindTimeReason.NON_POSITIVE_DURATION, "-2h"),
        ("in 30s", AvailabilityFindTimeReason.DURATION_TOO_SHORT, "30s"),
        (
            f"in {AVAILABILITY_OVERRIDE_MAX_HORIZON_DAYS + 1} days",
            AvailabilityFindTimeReason.DURATION_TOO_LONG,
            f"{AVAILABILITY_OVERRIDE_MAX_HORIZON_DAYS + 1} days",
        ),
    ],
)
def test_parse_find_time_relative_offset_errors(
    raw_when: str,
    expected_reason: AvailabilityFindTimeReason,
    expected_token: str,
) -> None:
    with pytest.raises(AvailabilityError) as exc_info:
        parse_availability_find_time(
            raw_when=raw_when,
            now_utc=BASE_NOW_UTC,
            timezone=LA_TZ,
        )
    assert exc_info.value.code is AvailabilityErrorCode.INVALID_FIND_TIME
    assert exc_info.value.context.find_reason is expected_reason
    assert exc_info.value.context.token == expected_token
    if expected_reason is AvailabilityFindTimeReason.DURATION_TOO_SHORT:
        assert exc_info.value.context.limit == MIN_FIND_OFFSET_SECONDS
    elif expected_reason is AvailabilityFindTimeReason.DURATION_TOO_LONG:
        assert exc_info.value.context.limit == AVAILABILITY_OVERRIDE_MAX_HORIZON_DAYS


@pytest.mark.parametrize(
    ("raw_when", "expected_local"),
    [
        # Exact current local time stays today
        ("10am", datetime(2026, 12, 10, 10, 0)),
        ("10:00", datetime(2026, 12, 10, 10, 0)),
        # Later today stays today (supports arbitrary minutes like :15)
        ("noon", datetime(2026, 12, 10, 12, 0)),
        ("12 noon", datetime(2026, 12, 10, 12, 0)),
        ("12:00 noon", datetime(2026, 12, 10, 12, 0)),
        ("6pm", datetime(2026, 12, 10, 18, 0)),
        ("at 6:15pm", datetime(2026, 12, 10, 18, 15)),
        ("18:30", datetime(2026, 12, 10, 18, 30)),
        # Already passed today -> rolls to tomorrow
        ("9:59am", datetime(2026, 12, 11, 9, 59)),
        ("8am", datetime(2026, 12, 11, 8, 0)),
        ("midnight", datetime(2026, 12, 11, 0, 0)),
        ("00:00", datetime(2026, 12, 11, 0, 0)),
    ],
)
def test_parse_find_time_bare_times(raw_when: str, expected_local: datetime) -> None:
    parsed = parse_availability_find_time(
        raw_when=raw_when,
        now_utc=BASE_NOW_UTC,
        timezone=LA_TZ,
    )
    expected_utc = expected_local.replace(tzinfo=ZoneInfo(LA_TZ)).astimezone(UTC)
    assert parsed.target_utc == expected_utc
    assert parsed.is_now is False


@pytest.mark.parametrize(
    ("raw_when", "expected_reason", "expected_token"),
    [
        ("6", AvailabilityFindTimeReason.MISSING_MERIDIEM, "6"),
        ("at 18", AvailabilityFindTimeReason.MISSING_MERIDIEM, "18"),
        ("24:00", AvailabilityFindTimeReason.INVALID_TIME_2400, "24:00"),
        ("25:00", AvailabilityFindTimeReason.INVALID_TIME_VALUE, "25:00"),
        ("13pm", AvailabilityFindTimeReason.INVALID_TIME_VALUE, "13pm"),
        ("6:60pm", AvailabilityFindTimeReason.INVALID_TIME_VALUE, "6:60pm"),
        ("0pm", AvailabilityFindTimeReason.INVALID_TIME_VALUE, "0pm"),
        ("11 noon", AvailabilityFindTimeReason.INVALID_TIME_VALUE, "11 noon"),
        ("12:30 midnight", AvailabilityFindTimeReason.INVALID_TIME_VALUE, "12:30 midnight"),
        ("2026", AvailabilityFindTimeReason.INVALID_TIME_VALUE, "2026"),
    ],
)
def test_parse_find_time_invalid_time_atoms(
    raw_when: str,
    expected_reason: AvailabilityFindTimeReason,
    expected_token: str,
) -> None:
    with pytest.raises(AvailabilityError) as exc_info:
        parse_availability_find_time(
            raw_when=raw_when,
            now_utc=BASE_NOW_UTC,
            timezone=LA_TZ,
        )
    assert exc_info.value.code is AvailabilityErrorCode.INVALID_FIND_TIME
    assert exc_info.value.context.find_reason is expected_reason
    assert exc_info.value.context.token == expected_token


@pytest.mark.parametrize(
    ("raw_when", "expected_local"),
    [
        ("today 8pm", datetime(2026, 12, 10, 20, 0)),
        ("today at 10am", datetime(2026, 12, 10, 10, 0)),
        ("today 6 p.m.", datetime(2026, 12, 10, 18, 0)),
        ("tomorrow 6:15", datetime(2026, 12, 11, 6, 15)),
        ("tomorrow 6pm", datetime(2026, 12, 11, 18, 0)),
        ("tomorrow at 6:15pm", datetime(2026, 12, 11, 18, 15)),
        ("tmr 18:00", datetime(2026, 12, 11, 18, 0)),
        ("tmrw noon", datetime(2026, 12, 11, 12, 0)),
        ("dec 12 3pm", datetime(2026, 12, 12, 15, 0)),
        ("Dec 12 noon", datetime(2026, 12, 12, 12, 0)),
        ("Dec 12 12 noon", datetime(2026, 12, 12, 12, 0)),
        ("12 noon Dec 12", datetime(2026, 12, 12, 12, 0)),
        ("tomorrow at 12 midnight", datetime(2026, 12, 11, 0, 0)),
        ("Dec 12, 2026 at 3:45 PM", datetime(2026, 12, 12, 15, 45)),
        ("Dec 12, 2026, 3pm", datetime(2026, 12, 12, 15, 0)),
        ("12 Dec 3pm", datetime(2026, 12, 12, 15, 0)),
        ("12th Dec 2026 3pm", datetime(2026, 12, 12, 15, 0)),
        ("2026-12-12 15:00", datetime(2026, 12, 12, 15, 0)),
        ("Sat Dec 12 3pm", datetime(2026, 12, 12, 15, 0)),
        ("Sat, Dec 12 at 3pm", datetime(2026, 12, 12, 15, 0)),
        ("Sat, 12 Dec 3pm", datetime(2026, 12, 12, 15, 0)),
        ("Sat, 12 Dec 2026 3pm", datetime(2026, 12, 12, 15, 0)),
        ("Sat 12th Dec 3pm", datetime(2026, 12, 12, 15, 0)),
        ("Sat, 2026-12-12 3pm", datetime(2026, 12, 12, 15, 0)),
        ("3pm dec 12", datetime(2026, 12, 12, 15, 0)),
        ("at 6pm tomorrow", datetime(2026, 12, 11, 18, 0)),
        ("3pm, on dec 12", datetime(2026, 12, 12, 15, 0)),
        ("Jan 5 3pm", datetime(2027, 1, 5, 15, 0)),
    ],
)
def test_parse_find_time_explicit_dates_and_times(raw_when: str, expected_local: datetime) -> None:
    parsed = parse_availability_find_time(
        raw_when=raw_when,
        now_utc=BASE_NOW_UTC,
        timezone=LA_TZ,
    )
    expected_utc = expected_local.replace(tzinfo=ZoneInfo(LA_TZ)).astimezone(UTC)
    assert parsed.target_utc == expected_utc
    assert parsed.is_now is False


@pytest.mark.parametrize(
    ("raw_when", "expected_local"),
    [
        # BASE_NOW_UTC in LA is Thursday 2026-12-10 10:00 AM
        ("fri 6pm", datetime(2026, 12, 11, 18, 0)),
        ("Fri, 6pm", datetime(2026, 12, 11, 18, 0)),
        ("Fri, at 6pm", datetime(2026, 12, 11, 18, 0)),
        ("on Fri at 6pm", datetime(2026, 12, 11, 18, 0)),
        ("friday at 8:15pm", datetime(2026, 12, 11, 20, 15)),
        ("this fri 6pm", datetime(2026, 12, 11, 18, 0)),
        ("next fri 6pm", datetime(2026, 12, 11, 18, 0)),
        ("6pm fri", datetime(2026, 12, 11, 18, 0)),
        ("6pm on next friday", datetime(2026, 12, 11, 18, 0)),
        # Same weekday: upcoming stays today; passed rolls +7d; `next <today>` forces +7d
        ("thu 6pm", datetime(2026, 12, 10, 18, 0)),
        ("thu 8am", datetime(2026, 12, 17, 8, 0)),
        ("next thu 6pm", datetime(2026, 12, 17, 18, 0)),
        ("6pm next thursday", datetime(2026, 12, 17, 18, 0)),
        ("at 6pm, on next thu", datetime(2026, 12, 17, 18, 0)),
    ],
)
def test_parse_find_time_weekdays(raw_when: str, expected_local: datetime) -> None:
    parsed = parse_availability_find_time(
        raw_when=raw_when,
        now_utc=BASE_NOW_UTC,
        timezone=LA_TZ,
    )
    expected_utc = expected_local.replace(tzinfo=ZoneInfo(LA_TZ)).astimezone(UTC)
    assert parsed.target_utc == expected_utc
    assert parsed.is_now is False


@pytest.mark.parametrize(
    ("raw_when", "expected_token"),
    [
        ("today", "today"),
        ("tomorrow", "tomorrow"),
        ("on tomorrow", "tomorrow"),
        ("dec 12", "dec 12"),
        ("dec 12 2026", "dec 12 2026"),
        ("2026-12-12", "2026-12-12"),
        ("Sat, Dec 12", "Sat, Dec 12"),
        ("fri", "fri"),
        ("this fri", "this fri"),
        ("next fri", "next fri"),
    ],
)
def test_parse_find_time_requires_time_when_only_date_or_weekday_given(
    raw_when: str,
    expected_token: str,
) -> None:
    with pytest.raises(AvailabilityError) as exc_info:
        parse_availability_find_time(
            raw_when=raw_when,
            now_utc=BASE_NOW_UTC,
            timezone=LA_TZ,
        )
    assert exc_info.value.code is AvailabilityErrorCode.INVALID_FIND_TIME
    assert exc_info.value.context.find_reason is AvailabilityFindTimeReason.MISSING_TIME
    assert exc_info.value.context.token == expected_token


@pytest.mark.parametrize(
    ("raw_when", "expected_reason", "expected_date"),
    [
        ("yesterday", AvailabilityFindTimeReason.PAST_TIME, date(2026, 12, 9)),
        ("yesterday 6pm", AvailabilityFindTimeReason.PAST_TIME, date(2026, 12, 9)),
        ("today 8am", AvailabilityFindTimeReason.PAST_TIME, date(2026, 12, 10)),
        ("Dec 9 3pm", AvailabilityFindTimeReason.PAST_TIME, date(2026, 12, 9)),
        ("May 1 3pm", AvailabilityFindTimeReason.OUT_OF_RANGE, date(2027, 5, 1)),
        ("2028-01-01 3pm", AvailabilityFindTimeReason.OUT_OF_RANGE, date(2028, 1, 1)),
        ("04/05", AvailabilityFindTimeReason.AMBIGUOUS_NUMERIC_DATE, None),
        ("04/05 6pm", AvailabilityFindTimeReason.AMBIGUOUS_NUMERIC_DATE, None),
        ("12-18-2026 3pm", AvailabilityFindTimeReason.AMBIGUOUS_NUMERIC_DATE, None),
        ("Feb 30", AvailabilityFindTimeReason.INVALID_CALENDAR_DATE, None),
        ("Feb 30 6pm", AvailabilityFindTimeReason.INVALID_CALENDAR_DATE, None),
        ("Mon, Dec 12 3pm", AvailabilityFindTimeReason.WEEKDAY_DATE_MISMATCH, date(2026, 12, 12)),
        ("Mon, Dec 12", AvailabilityFindTimeReason.WEEKDAY_DATE_MISMATCH, date(2026, 12, 12)),
    ],
)
def test_parse_find_time_rejects_invalid_past_out_of_range_ambiguous_and_mismatched_dates(
    raw_when: str,
    expected_reason: AvailabilityFindTimeReason,
    expected_date: date | None,
) -> None:
    with pytest.raises(AvailabilityError) as exc_info:
        parse_availability_find_time(
            raw_when=raw_when,
            now_utc=BASE_NOW_UTC,
            timezone=LA_TZ,
        )
    assert exc_info.value.code is AvailabilityErrorCode.INVALID_FIND_TIME
    assert exc_info.value.context.find_reason is expected_reason
    assert exc_info.value.context.resolved_date == expected_date


@pytest.mark.parametrize(
    "raw_when",
    [
        "fridays 6pm",
        "weekdays 6pm",
        "daily 6pm",
        "tomorrow 6pm-9pm",
        "2hrs",
        "not a valid time",
    ],
)
def test_parse_find_time_rejects_syntax_errors(raw_when: str) -> None:
    with pytest.raises(AvailabilityError) as exc_info:
        parse_availability_find_time(
            raw_when=raw_when,
            now_utc=BASE_NOW_UTC,
            timezone=LA_TZ,
        )
    assert exc_info.value.code is AvailabilityErrorCode.INVALID_FIND_TIME
    assert exc_info.value.context.find_reason is AvailabilityFindTimeReason.SYNTAX_ERROR


def test_parse_find_time_limits_and_argument_validation() -> None:
    too_long = "a" * (MAX_FIND_WHEN_INPUT_LENGTH + 1)
    with pytest.raises(AvailabilityError) as too_long_exc:
        parse_availability_find_time(
            raw_when=too_long,
            now_utc=BASE_NOW_UTC,
            timezone=LA_TZ,
        )
    assert too_long_exc.value.code is AvailabilityErrorCode.INVALID_FIND_TIME
    assert too_long_exc.value.context.find_reason is AvailabilityFindTimeReason.TOO_LONG
    assert too_long_exc.value.context.limit == MAX_FIND_WHEN_INPUT_LENGTH
    assert too_long_exc.value.context.actual_count == MAX_FIND_WHEN_INPUT_LENGTH + 1

    # Small horizon enforces date, weekday, and relative bounds, while allowing bare-time tomorrow rollover
    bare_tomorrow = parse_availability_find_time(
        raw_when="8am",
        now_utc=BASE_NOW_UTC,
        timezone=LA_TZ,
        max_horizon_days=1,
    )
    assert bare_tomorrow.target_utc == datetime(2026, 12, 11, 16, 0, tzinfo=UTC)

    with pytest.raises(AvailabilityError) as date_oob:
        parse_availability_find_time(
            raw_when="dec 12 3pm",
            now_utc=BASE_NOW_UTC,
            timezone=LA_TZ,
            max_horizon_days=1,
        )
    assert date_oob.value.code is AvailabilityErrorCode.INVALID_FIND_TIME
    assert date_oob.value.context.find_reason is AvailabilityFindTimeReason.OUT_OF_RANGE
    assert date_oob.value.context.limit == 1

    with pytest.raises(AvailabilityError) as wd_oob:
        parse_availability_find_time(
            raw_when="sun 6pm",
            now_utc=BASE_NOW_UTC,
            timezone=LA_TZ,
            max_horizon_days=1,
        )
    assert wd_oob.value.code is AvailabilityErrorCode.INVALID_FIND_TIME
    assert wd_oob.value.context.find_reason is AvailabilityFindTimeReason.OUT_OF_RANGE
    assert wd_oob.value.context.limit == 1

    with pytest.raises(AvailabilityError) as rel_oob:
        parse_availability_find_time(
            raw_when="in 2 days",
            now_utc=BASE_NOW_UTC,
            timezone=LA_TZ,
            max_horizon_days=1,
        )
    assert rel_oob.value.code is AvailabilityErrorCode.INVALID_FIND_TIME
    assert rel_oob.value.context.find_reason is AvailabilityFindTimeReason.DURATION_TOO_LONG
    assert rel_oob.value.context.limit == 1

    with pytest.raises(TypeError, match="Expected datetime"):
        parse_availability_find_time(
            raw_when="now",
            now_utc="2026-12-10T18:00:00Z",  # type: ignore[arg-type]
            timezone=LA_TZ,
        )
    with pytest.raises(ValueError, match="timezone"):
        parse_availability_find_time(
            raw_when="now",
            now_utc=BASE_NOW_UTC,
            timezone="   ",
        )
    with pytest.raises(ValueError, match="Unknown IANA timezone"):
        parse_availability_find_time(
            raw_when="now",
            now_utc=BASE_NOW_UTC,
            timezone="Not/A_Real_Zone",
        )
    with pytest.raises(ValueError, match="max_horizon_days"):
        parse_availability_find_time(
            raw_when="now",
            now_utc=BASE_NOW_UTC,
            timezone=LA_TZ,
            max_horizon_days=0,
        )
    with pytest.raises(ValueError, match="max_length"):
        parse_availability_find_time(
            raw_when="now",
            now_utc=BASE_NOW_UTC,
            timezone=LA_TZ,
            max_length=0,
        )


def test_parse_find_time_dst_transitions() -> None:
    # Spring forward in America/Los_Angeles: 2026-03-08 02:00 -> 03:00 (02:30 does not exist -> 10:00 UTC)
    spring_now_utc = datetime(2026, 3, 8, 9, 0, tzinfo=UTC)  # 01:00 AM PST
    spring_gap = parse_availability_find_time(
        raw_when="today 2:30am",
        now_utc=spring_now_utc,
        timezone=LA_TZ,
    )
    assert spring_gap.target_utc == datetime(2026, 3, 8, 10, 0, tzinfo=UTC)

    # `in 2hrs` across spring-forward stays exact elapsed UTC duration
    spring_rel = parse_availability_find_time(
        raw_when="in 2hrs",
        now_utc=spring_now_utc,
        timezone=LA_TZ,
    )
    assert spring_rel.target_utc == datetime(2026, 3, 8, 11, 0, tzinfo=UTC)
    assert spring_rel.target_utc.astimezone(ZoneInfo(LA_TZ)).hour == 4

    # Fall back in America/Los_Angeles: 2026-11-01 01:30 occurs at 08:30 UTC (fold=0) and 09:30 UTC (fold=1)
    # Before first occurrence -> resolves to fold=0 (08:30 UTC)
    before_fold = parse_availability_find_time(
        raw_when="today 1:30am",
        now_utc=datetime(2026, 11, 1, 8, 0, tzinfo=UTC),
        timezone=LA_TZ,
    )
    assert before_fold.target_utc == datetime(2026, 11, 1, 8, 30, tzinfo=UTC)

    # Between first and second occurrence -> resolves to fold=1 (09:30 UTC)
    during_fold = parse_availability_find_time(
        raw_when="today 1:30am",
        now_utc=datetime(2026, 11, 1, 9, 0, tzinfo=UTC),
        timezone=LA_TZ,
    )
    assert during_fold.target_utc == datetime(2026, 11, 1, 9, 30, tzinfo=UTC)

    # After second occurrence -> today 1:30am is in the past; bare 1:30am rolls to tomorrow
    with pytest.raises(AvailabilityError) as after_fold_err:
        parse_availability_find_time(
            raw_when="today 1:30am",
            now_utc=datetime(2026, 11, 1, 10, 0, tzinfo=UTC),
            timezone=LA_TZ,
        )
    assert after_fold_err.value.context.find_reason is AvailabilityFindTimeReason.PAST_TIME

    after_fold_bare = parse_availability_find_time(
        raw_when="1:30am",
        now_utc=datetime(2026, 11, 1, 10, 0, tzinfo=UTC),
        timezone=LA_TZ,
    )
    assert after_fold_bare.target_utc == datetime(2026, 11, 2, 9, 30, tzinfo=UTC)
