import random
from datetime import date, datetime, timedelta

import pytest
from lark import Lark
from lark.parsers.lalr_analysis import LALR_Analyzer

from services.availability.errors import (
    AvailabilityError,
    AvailabilityErrorCode,
    AvailabilityParseIssueCode,
)
from services.availability.special_parser import (
    SPECIAL_AVAILABILITY_GRAMMAR,
    format_override_window_12h,
    format_special_date_range_label,
    format_special_schedule_for_editor,
    parse_special_availability_schedule,
)
from services.availability.types import (
    AVAILABILITY_SLOT_MINUTES,
    MAX_OVERRIDE_END_MINUTE,
    MINUTES_PER_DAY,
    AvailabilityOverride,
    AvailabilityOverrideMode,
    OverrideAvailabilityWindow,
)

BASE_NOW = datetime(2026, 12, 10, 14, 17)  # Thu Dec 10, 2026 2:17 PM


def test_special_availability_grammar_has_zero_lalr_conflicts():
    parser = Lark(SPECIAL_AVAILABILITY_GRAMMAR, parser="lalr", start="rule")
    analyzer = LALR_Analyzer(parser.parser.parser_conf, debug=False, strict=True)
    analyzer.compute_lalr()


def test_parse_special_empty_and_whitespace():
    assert parse_special_availability_schedule(raw_text="", local_now=BASE_NOW) == ()
    assert parse_special_availability_schedule(raw_text="  \n\t\r\n  ", local_now=BASE_NOW) == ()
    assert parse_special_availability_schedule(raw_text="\u200d\u00a0", local_now=BASE_NOW) == ()

    with pytest.raises(AvailabilityError) as exc_info:
        parse_special_availability_schedule(raw_text="   ", local_now=BASE_NOW, allow_empty=False)
    assert exc_info.value.code is AvailabilityErrorCode.INVALID_SCHEDULE
    assert exc_info.value.context.issues[0].code is AvailabilityParseIssueCode.EMPTY_RULE


@pytest.mark.parametrize(
    ("raw_text", "expected_dates"),
    [
        ("today 6-11pm", (date(2026, 12, 10),)),
        ("tomorrow 6-11pm", (date(2026, 12, 11),)),
        ("tmr 6-11pm", (date(2026, 12, 11),)),
        ("tmrw 6-11pm", (date(2026, 12, 11),)),
        ("Dec 18 6-11pm", (date(2026, 12, 18),)),
        ("December 18 6-11pm", (date(2026, 12, 18),)),
        ("Dec 18th 6-11pm", (date(2026, 12, 18),)),
        ("Dec. 18 6-11pm", (date(2026, 12, 18),)),
        ("18 Dec 6-11pm", (date(2026, 12, 18),)),
        ("18th Dec 6-11pm", (date(2026, 12, 18),)),
        ("Dec 18, 2026 6-11pm", (date(2026, 12, 18),)),
        ("Dec 18 2026 6-11pm", (date(2026, 12, 18),)),
        ("18 Dec 2026 6-11pm", (date(2026, 12, 18),)),
        ("18 Dec, 2026 6-11pm", (date(2026, 12, 18),)),
        ("2026-12-18 6-11pm", (date(2026, 12, 18),)),
        ("Dec 18: 6-11pm", (date(2026, 12, 18),)),
        ("Dec 18, 2026: 6-11pm", (date(2026, 12, 18),)),
        ("Fri Dec 18 6-11pm", (date(2026, 12, 18),)),
        ("Fri, Dec 18 6-11pm", (date(2026, 12, 18),)),
        ("Fri, 18 Dec 6-11pm", (date(2026, 12, 18),)),
        ("Fri 18th Dec 6-11pm", (date(2026, 12, 18),)),
        ("Fri 2026-12-18 6-11pm", (date(2026, 12, 18),)),
        ("Fri, 2026-12-18 6-11pm", (date(2026, 12, 18),)),
        ("Dec 24-26 6-11pm", (date(2026, 12, 24), date(2026, 12, 25), date(2026, 12, 26))),
        ("Dec 24 to 26 6-11pm", (date(2026, 12, 24), date(2026, 12, 25), date(2026, 12, 26))),
        ("Dec 24-26, 2026 6-11pm", (date(2026, 12, 24), date(2026, 12, 25), date(2026, 12, 26))),
        ("2026-12-24 to 2026-12-26 6-11pm", (date(2026, 12, 24), date(2026, 12, 25), date(2026, 12, 26))),
        ("today - tomorrow 6-11pm", (date(2026, 12, 10), date(2026, 12, 11))),
        (
            "Dec 30 - Jan 2 6-11pm",
            (date(2026, 12, 30), date(2026, 12, 31), date(2027, 1, 1), date(2027, 1, 2)),
        ),
        (
            "Dec 30, 2026 - Jan 2 6-11pm",
            (date(2026, 12, 30), date(2026, 12, 31), date(2027, 1, 1), date(2027, 1, 2)),
        ),
        (
            "Dec 30 - Jan 2, 2027 6-11pm",
            (date(2026, 12, 30), date(2026, 12, 31), date(2027, 1, 1), date(2027, 1, 2)),
        ),
        ("Thu, Dec 24 - Sat, Dec 26 6-11pm", (date(2026, 12, 24), date(2026, 12, 25), date(2026, 12, 26))),
        ("Dec 14, Dec 16, Dec 18 6-11pm", (date(2026, 12, 14), date(2026, 12, 16), date(2026, 12, 18))),
        ("Dec 14, 16, 18 6-11pm", (date(2026, 12, 14), date(2026, 12, 16), date(2026, 12, 18))),
        (
            "Dec 14, 16-18, 20 6-11pm",
            (date(2026, 12, 14), date(2026, 12, 16), date(2026, 12, 17), date(2026, 12, 18), date(2026, 12, 20)),
        ),
        ("Dec 18, 2026, 19, 20 6-11pm", (date(2026, 12, 18), date(2026, 12, 19), date(2026, 12, 20))),
        ("today & tomorrow 6-11pm", (date(2026, 12, 10), date(2026, 12, 11))),
        ("Dec 14 and Dec 16 6-11pm", (date(2026, 12, 14), date(2026, 12, 16))),
        ("Jan 5 6-11pm", (date(2027, 1, 5),)),
    ],
)
def test_parse_special_date_expressions(raw_text: str, expected_dates: tuple[date, ...]):
    parsed = parse_special_availability_schedule(raw_text=raw_text, local_now=BASE_NOW)
    assert parsed == tuple(
        AvailabilityOverride(
            override_date=d,
            override_mode=AvailabilityOverrideMode.REPLACE,
            windows=(OverrideAvailabilityWindow(start_minute=1080, end_minute=1380),),
        )
        for d in expected_dates
    )


def test_parse_special_leap_year_and_september_variants():
    leap_now = datetime(2028, 1, 15, 10, 0)
    assert parse_special_availability_schedule(raw_text="Feb 29 6-11pm", local_now=leap_now) == (
        AvailabilityOverride(
            override_date=date(2028, 2, 29),
            override_mode=AvailabilityOverrideMode.REPLACE,
            windows=(OverrideAvailabilityWindow(start_minute=1080, end_minute=1380),),
        ),
    )

    pre_leap_now = datetime(2027, 12, 15, 10, 0)
    assert parse_special_availability_schedule(raw_text="Feb 29 6-11pm", local_now=pre_leap_now) == (
        AvailabilityOverride(
            override_date=date(2028, 2, 29),
            override_mode=AvailabilityOverrideMode.REPLACE,
            windows=(OverrideAvailabilityWindow(start_minute=1080, end_minute=1380),),
        ),
    )

    sep_now = datetime(2026, 8, 20, 10, 0)
    for sample in ("Sept 5 6-11pm", "Sept. 5 6-11pm", "Sep 5 6-11pm", "September 5 6-11pm"):
        assert parse_special_availability_schedule(raw_text=sample, local_now=sep_now) == (
            AvailabilityOverride(
                override_date=date(2026, 9, 5),
                override_mode=AvailabilityOverrideMode.REPLACE,
                windows=(OverrideAvailabilityWindow(start_minute=1080, end_minute=1380),),
            ),
        )


@pytest.mark.parametrize(
    ("raw_text", "expected_mode", "expected_windows"),
    [
        ("Dec 18 8-10pm", AvailabilityOverrideMode.REPLACE, (OverrideAvailabilityWindow(1200, 1320),)),
        ("Dec 18 + 8-10pm", AvailabilityOverrideMode.ADD, (OverrideAvailabilityWindow(1200, 1320),)),
        ("Dec 18 add 8-10pm", AvailabilityOverrideMode.ADD, (OverrideAvailabilityWindow(1200, 1320),)),
        ("Dec 18 extra 8-10pm", AvailabilityOverrideMode.ADD, (OverrideAvailabilityWindow(1200, 1320),)),
        ("Dec 18 only 8-10pm", AvailabilityOverrideMode.REPLACE, (OverrideAvailabilityWindow(1200, 1320),)),
        ("Dec 18 replace 8-10pm", AvailabilityOverrideMode.REPLACE, (OverrideAvailabilityWindow(1200, 1320),)),
        ("Dec 18 all day", AvailabilityOverrideMode.REPLACE, (OverrideAvailabilityWindow(0, 1440),)),
        ("Dec 18 + all day", AvailabilityOverrideMode.ADD, (OverrideAvailabilityWindow(0, 1440),)),
        ("Dec 18 24/7", AvailabilityOverrideMode.REPLACE, (OverrideAvailabilityWindow(0, 1440),)),
        ("Dec 18 + 24/7", AvailabilityOverrideMode.ADD, (OverrideAvailabilityWindow(0, 1440),)),
        ("Dec 18 off", AvailabilityOverrideMode.REPLACE, ()),
        ("Dec 18 unavailable", AvailabilityOverrideMode.REPLACE, ()),
        ("Dec 18 none", AvailabilityOverrideMode.REPLACE, ()),
        ("Dec 18 busy", AvailabilityOverrideMode.REPLACE, ()),
        ("Dec 18 closed", AvailabilityOverrideMode.REPLACE, ()),
        ("now for 2h", AvailabilityOverrideMode.ADD, (OverrideAvailabilityWindow(840, 960),)),
        ("only now for 2h", AvailabilityOverrideMode.REPLACE, (OverrideAvailabilityWindow(840, 960),)),
        ("+ now for 2h", AvailabilityOverrideMode.ADD, (OverrideAvailabilityWindow(840, 960),)),
    ],
)
def test_parse_special_mode_resolution_matrix(
    raw_text: str,
    expected_mode: AvailabilityOverrideMode,
    expected_windows: tuple[OverrideAvailabilityWindow, ...],
):
    parsed = parse_special_availability_schedule(
        raw_text=raw_text,
        local_now=BASE_NOW,
    )
    assert len(parsed) == 1
    assert parsed[0].override_mode is expected_mode
    assert parsed[0].windows == expected_windows


def test_parse_special_spontaneous_and_duration_shortcuts():
    # Boundary flooring: 14:00 -> 840, 14:17 -> 840, 14:30 -> 870, 23:45 -> 1410
    for minute in (0, 17, 29):
        curr_time = datetime(2026, 12, 10, 14, minute)
        assert parse_special_availability_schedule(raw_text="now for 2h", local_now=curr_time) == (
            AvailabilityOverride(
                override_date=date(2026, 12, 10),
                override_mode=AvailabilityOverrideMode.ADD,
                windows=(OverrideAvailabilityWindow(start_minute=840, end_minute=960),),
            ),
        )

    assert parse_special_availability_schedule(raw_text="for 1h 30m", local_now=datetime(2026, 12, 10, 14, 30)) == (
        AvailabilityOverride(
            override_date=date(2026, 12, 10),
            override_mode=AvailabilityOverrideMode.ADD,
            windows=(OverrideAvailabilityWindow(start_minute=870, end_minute=960),),
        ),
    )
    assert parse_special_availability_schedule(raw_text="next 3 hours", local_now=datetime(2026, 12, 10, 14, 59)) == (
        AvailabilityOverride(
            override_date=date(2026, 12, 10),
            override_mode=AvailabilityOverrideMode.ADD,
            windows=(OverrideAvailabilityWindow(start_minute=870, end_minute=1050),),
        ),
    )
    assert parse_special_availability_schedule(raw_text="now for 1.5h", local_now=BASE_NOW) == (
        AvailabilityOverride(
            override_date=date(2026, 12, 10),
            override_mode=AvailabilityOverrideMode.ADD,
            windows=(OverrideAvailabilityWindow(start_minute=840, end_minute=930),),
        ),
    )

    # Late-night 24h spillover anchored on today (23:30 + 24h -> 1410..2850)
    late_now = datetime(2026, 12, 10, 23, 45)
    assert parse_special_availability_schedule(raw_text="now for 24h", local_now=late_now) == (
        AvailabilityOverride(
            override_date=date(2026, 12, 10),
            override_mode=AvailabilityOverrideMode.ADD,
            windows=(OverrideAvailabilityWindow(start_minute=1410, end_minute=2850),),
        ),
    )

    # now - <time> / now until <time>
    assert parse_special_availability_schedule(raw_text="now - 11pm", local_now=BASE_NOW) == (
        AvailabilityOverride(
            override_date=date(2026, 12, 10),
            override_mode=AvailabilityOverrideMode.ADD,
            windows=(OverrideAvailabilityWindow(start_minute=840, end_minute=1380),),
        ),
    )
    assert parse_special_availability_schedule(raw_text="now until midnight", local_now=BASE_NOW) == (
        AvailabilityOverride(
            override_date=date(2026, 12, 10),
            override_mode=AvailabilityOverrideMode.ADD,
            windows=(OverrideAvailabilityWindow(start_minute=840, end_minute=1440),),
        ),
    )
    assert parse_special_availability_schedule(raw_text="now - 2am", local_now=datetime(2026, 12, 10, 22, 10)) == (
        AvailabilityOverride(
            override_date=date(2026, 12, 10),
            override_mode=AvailabilityOverrideMode.ADD,
            windows=(OverrideAvailabilityWindow(start_minute=1320, end_minute=1560),),
        ),
    )
    assert parse_special_availability_schedule(raw_text="now - midnight", local_now=datetime(2026, 12, 10, 0, 10)) == (
        AvailabilityOverride(
            override_date=date(2026, 12, 10),
            override_mode=AvailabilityOverrideMode.ADD,
            windows=(OverrideAvailabilityWindow(start_minute=0, end_minute=1440),),
        ),
    )

    # <time> for <duration>
    assert parse_special_availability_schedule(
        raw_text="Dec 19 8:00 AM for 24h",
        local_now=BASE_NOW,
    ) == (
        AvailabilityOverride(
            override_date=date(2026, 12, 19),
            override_mode=AvailabilityOverrideMode.REPLACE,
            windows=(OverrideAvailabilityWindow(start_minute=480, end_minute=1920),),
        ),
    )


def test_parse_special_overnight_spillover_and_multi_rule_merging():
    text = "Dec 18 + 1-3pm, Dec 18 + 2:30pm-5pm\nDec 19 9pm-2am; Dec 20 8am-10am\nDec 24-26 off & now for 2h\n"
    parsed = parse_special_availability_schedule(raw_text=text, local_now=BASE_NOW)
    assert parsed == (
        AvailabilityOverride(
            override_date=date(2026, 12, 10),
            override_mode=AvailabilityOverrideMode.ADD,
            windows=(OverrideAvailabilityWindow(840, 960),),
        ),
        AvailabilityOverride(
            override_date=date(2026, 12, 18),
            override_mode=AvailabilityOverrideMode.ADD,
            windows=(OverrideAvailabilityWindow(780, 1020),),
        ),
        AvailabilityOverride(
            override_date=date(2026, 12, 19),
            override_mode=AvailabilityOverrideMode.REPLACE,
            windows=(OverrideAvailabilityWindow(1260, 1560),),
        ),
        AvailabilityOverride(
            override_date=date(2026, 12, 20),
            override_mode=AvailabilityOverrideMode.REPLACE,
            windows=(OverrideAvailabilityWindow(480, 600),),
        ),
        AvailabilityOverride(date(2026, 12, 24), AvailabilityOverrideMode.REPLACE, ()),
        AvailabilityOverride(date(2026, 12, 25), AvailabilityOverrideMode.REPLACE, ()),
        AvailabilityOverride(date(2026, 12, 26), AvailabilityOverrideMode.REPLACE, ()),
    )


@pytest.mark.parametrize(
    ("raw_text", "expected_code", "expected_token"),
    [
        ("Mon 6-11pm", AvailabilityParseIssueCode.WEEKDAY_NOT_ALLOWED_IN_SPECIAL, "Mon"),
        ("Mon-Fri 6-11pm", AvailabilityParseIssueCode.WEEKDAY_NOT_ALLOWED_IN_SPECIAL, "Mon-Fri"),
        ("weekdays 6-11pm", AvailabilityParseIssueCode.WEEKDAY_NOT_ALLOWED_IN_SPECIAL, "weekdays"),
        ("next Fridays 6-11pm", AvailabilityParseIssueCode.WEEKDAY_NOT_ALLOWED_IN_SPECIAL, "Fridays"),
        ("Mon", AvailabilityParseIssueCode.WEEKDAY_NOT_ALLOWED_IN_SPECIAL, "Mon"),
        ("04/05 6-11pm", AvailabilityParseIssueCode.AMBIGUOUS_NUMERIC_DATE, "04/05"),
        ("12/18/2026 off", AvailabilityParseIssueCode.AMBIGUOUS_NUMERIC_DATE, "12/18/2026"),
        ("12-18-2026 6-11pm", AvailabilityParseIssueCode.AMBIGUOUS_NUMERIC_DATE, "12-18-2026"),
        ("Feb 30 6-11pm", AvailabilityParseIssueCode.INVALID_CALENDAR_DATE, "Feb 30"),
        ("Apr 31 off", AvailabilityParseIssueCode.INVALID_CALENDAR_DATE, "Apr 31"),
        ("2027-02-29 off", AvailabilityParseIssueCode.INVALID_CALENDAR_DATE, "2027-02-29"),
        ("2026-13-01 off", AvailabilityParseIssueCode.INVALID_CALENDAR_DATE, "2026-13-01"),
        ("Dec 005 6-11pm", AvailabilityParseIssueCode.INVALID_CALENDAR_DATE, "Dec 005"),
        ("Feb 29 6-11pm", AvailabilityParseIssueCode.INVALID_CALENDAR_DATE, "Feb 29"),
        ("yesterday 6-11pm", AvailabilityParseIssueCode.PAST_DATE, "yesterday"),
        ("Dec 5 6-11pm", AvailabilityParseIssueCode.PAST_DATE, "Dec 5"),
        ("2026-12-01 off", AvailabilityParseIssueCode.PAST_DATE, "2026-12-01"),
        ("2027-04-01 off", AvailabilityParseIssueCode.DATE_OUT_OF_RANGE, "2027-04-01"),
        ("Apr 1 6-11pm", AvailabilityParseIssueCode.DATE_OUT_OF_RANGE, "Apr 1"),
        ("Dec 24-26, 2027 off", AvailabilityParseIssueCode.DATE_OUT_OF_RANGE, "Dec 24-26, 2027"),
        ("Mar 9-12 off", AvailabilityParseIssueCode.DATE_OUT_OF_RANGE, "12"),
        ("Dec 26 - Dec 24 off", AvailabilityParseIssueCode.INVALID_DATE_RANGE, None),
        ("tomorrow - today off", AvailabilityParseIssueCode.INVALID_DATE_RANGE, None),
        ("2026-12-26 to 2026-12-24 off", AvailabilityParseIssueCode.INVALID_DATE_RANGE, None),
        ("Dec 10 - Jan 15 off", AvailabilityParseIssueCode.DATE_RANGE_TOO_LONG, None),
        ("Dec 18 + off", AvailabilityParseIssueCode.CONFLICTING_MODE_AND_OFF, "off"),
        ("Dec 18 add unavailable", AvailabilityParseIssueCode.CONFLICTING_MODE_AND_OFF, "unavailable"),
        (
            "Dec 18 + 1-3pm, Dec 18 8-10pm",
            AvailabilityParseIssueCode.CONFLICTING_DATE_OVERRIDE,
            "Dec 18 + 1-3pm, Dec 18 8-10pm",
        ),
        ("Dec 18 8-10pm, Dec 18 off", AvailabilityParseIssueCode.CONFLICTING_DATE_OVERRIDE, "off"),
        ("Dec 18 + 1-3pm, Dec 18 off", AvailabilityParseIssueCode.CONFLICTING_DATE_OVERRIDE, "off"),
        ("now for abc", AvailabilityParseIssueCode.INVALID_DURATION, "abc"),
        ("now for", AvailabilityParseIssueCode.INVALID_DURATION, "now for"),
        ("Dec 18 6pm for", AvailabilityParseIssueCode.INVALID_DURATION, "for"),
        ("now for 2", AvailabilityParseIssueCode.INVALID_DURATION, "2"),
        ("now for 0h", AvailabilityParseIssueCode.INVALID_DURATION, "0h"),
        ("next", AvailabilityParseIssueCode.INVALID_DURATION, "next"),
        ("now for 15m", AvailabilityParseIssueCode.DURATION_OUT_OF_RANGE, "15m"),
        ("now for 25h", AvailabilityParseIssueCode.DURATION_OUT_OF_RANGE, "25h"),
        ("Dec 18 6pm for 30h", AvailabilityParseIssueCode.DURATION_OUT_OF_RANGE, "30h"),
        ("now for 45m", AvailabilityParseIssueCode.INVALID_DURATION_GRANULARITY, "45m"),
        ("Dec 18 6pm for 1h 15m", AvailabilityParseIssueCode.INVALID_DURATION_GRANULARITY, "1h 15m"),
        (
            "Dec 18 8:00 AM for 24h, Dec 18 7:00 AM - 10:00 AM",
            AvailabilityParseIssueCode.OVERRIDE_SPAN_EXCEEDS_24H,
            "Dec 18 8:00 AM for 24h, Dec 18 7:00 AM - 10:00 AM",
        ),
        ("6-11pm", AvailabilityParseIssueCode.MISSING_DATES, None),
        ("all day", AvailabilityParseIssueCode.MISSING_DATES, None),
        ("24/7", AvailabilityParseIssueCode.MISSING_DATES, None),
        ("off", AvailabilityParseIssueCode.MISSING_DATES, "off"),
        ("+ 1-3pm", AvailabilityParseIssueCode.MISSING_DATES, None),
        ("Dec 18", AvailabilityParseIssueCode.MISSING_SCHEDULE, None),
        ("Dec 18:", AvailabilityParseIssueCode.MISSING_SCHEDULE, None),
        ("now", AvailabilityParseIssueCode.MISSING_SCHEDULE, "now"),
        ("Dec 18 6pm", AvailabilityParseIssueCode.INCOMPLETE_TIME_RANGE, "6pm"),
        ("Dec 18 6pm-", AvailabilityParseIssueCode.INCOMPLETE_TIME_RANGE, "6pm"),
        ("now -", AvailabilityParseIssueCode.INCOMPLETE_TIME_RANGE, "now"),
        ("now until", AvailabilityParseIssueCode.INCOMPLETE_TIME_RANGE, "now"),
        ("Dec 18 6:15pm-11pm", AvailabilityParseIssueCode.INVALID_GRANULARITY, "6:15pm"),
        ("Dec 18 6-11", AvailabilityParseIssueCode.MISSING_MERIDIEM, "6"),
        ("Dec 18 24:00-02:00", AvailabilityParseIssueCode.INVALID_START_2400, "24:00"),
        ("Dec 18 6pm-6pm", AvailabilityParseIssueCode.ZERO_LENGTH_RANGE, None),
        ("now - 2pm", AvailabilityParseIssueCode.ZERO_LENGTH_RANGE, None),
        ("Dec 18 6:5pm-11pm", AvailabilityParseIssueCode.SYNTAX_ERROR, "6:5pm-11pm"),
        (";;;", AvailabilityParseIssueCode.EMPTY_RULE, None),
        (",,,", AvailabilityParseIssueCode.EMPTY_RULE, None),
    ],
)
def test_parse_special_rejects_invalid_inputs_with_specific_diagnostics(
    raw_text: str,
    expected_code: AvailabilityParseIssueCode,
    expected_token: str | None,
):
    with pytest.raises(AvailabilityError) as exc_info:
        parse_special_availability_schedule(raw_text=raw_text, local_now=BASE_NOW)

    err = exc_info.value
    assert err.code is AvailabilityErrorCode.INVALID_SCHEDULE
    assert len(err.context.issues) == 1
    issue = err.context.issues[0]
    assert issue.code is expected_code
    assert issue.token == expected_token


def test_parse_special_diagnostics_rich_fields_and_multi_line_collection():
    with pytest.raises(AvailabilityError) as mismatch_exc:
        parse_special_availability_schedule(raw_text="Mon, Dec 18 6-11pm", local_now=BASE_NOW)
    mismatch_issue = mismatch_exc.value.context.issues[0]
    assert mismatch_issue.code is AvailabilityParseIssueCode.WEEKDAY_DATE_MISMATCH
    assert mismatch_issue.start_token == "Mon"
    assert mismatch_issue.end_token == "Fri"
    assert mismatch_issue.resolved_date == date(2026, 12, 18)

    with pytest.raises(AvailabilityError) as long_range_exc:
        parse_special_availability_schedule(raw_text="Dec 10 - Jan 15 off", local_now=BASE_NOW)
    long_issue = long_range_exc.value.context.issues[0]
    assert long_issue.code is AvailabilityParseIssueCode.DATE_RANGE_TOO_LONG
    assert long_issue.limit == 31
    assert long_issue.actual_count == 37

    # Feb 29 past-date inside 90d on leap year 2028
    with pytest.raises(AvailabilityError) as leap_past_exc:
        parse_special_availability_schedule(raw_text="Feb 29 6-11pm", local_now=datetime(2028, 3, 5, 10, 0))
    assert leap_past_exc.value.context.issues[0].code is AvailabilityParseIssueCode.PAST_DATE
    assert leap_past_exc.value.context.issues[0].resolved_date == date(2028, 2, 29)

    multi_raw = "\nDec 18 + 1-3pm\n04/05 6-11pm; Dec 19 9-2am\nnow for 45m\n"
    with pytest.raises(AvailabilityError) as multi_exc:
        parse_special_availability_schedule(raw_text=multi_raw, local_now=BASE_NOW)
    issues = multi_exc.value.context.issues
    assert len(issues) == 3
    assert (issues[0].line_number, issues[0].code, issues[0].token) == (
        3,
        AvailabilityParseIssueCode.AMBIGUOUS_NUMERIC_DATE,
        "04/05",
    )
    assert (issues[1].line_number, issues[1].code, issues[1].suggested_range) == (
        3,
        AvailabilityParseIssueCode.AMBIGUOUS_MERIDIEM_RANGE,
        "9pm-2am",
    )
    assert (issues[2].line_number, issues[2].code, issues[2].token) == (
        4,
        AvailabilityParseIssueCode.INVALID_DURATION_GRANULARITY,
        "45m",
    )


def test_parse_special_enforces_limits_and_parameter_bounds():
    with pytest.raises(AvailabilityError) as len_exc:
        parse_special_availability_schedule(raw_text="Dec 18 6-7pm", local_now=BASE_NOW, max_length=5)
    assert len_exc.value.code is AvailabilityErrorCode.INPUT_TOO_LONG

    many_rules = "\n".join("Dec 18 6-7pm" for _ in range(4))
    with pytest.raises(AvailabilityError) as rule_exc:
        parse_special_availability_schedule(raw_text=many_rules, local_now=BASE_NOW, max_rules=3)
    assert rule_exc.value.code is AvailabilityErrorCode.TOO_MANY_RULES

    with pytest.raises(AvailabilityError) as dates_exc:
        parse_special_availability_schedule(
            raw_text="Dec 10-15 off",
            local_now=BASE_NOW,
            max_dates=4,
        )
    assert dates_exc.value.code is AvailabilityErrorCode.TOO_MANY_OVERRIDE_DATES
    assert dates_exc.value.context.limit == 4
    assert dates_exc.value.context.actual_count == 6

    with pytest.raises(ValueError, match="local_now"):
        parse_special_availability_schedule(
            raw_text="today 6-7pm",
            local_now=date(2026, 12, 10),  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError, match="local_now"):
        parse_special_availability_schedule(
            raw_text="",
            local_now=date(2026, 12, 10),  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError, match="max_length"):
        parse_special_availability_schedule(raw_text="today 6-7pm", local_now=BASE_NOW, max_length=0)
    with pytest.raises(ValueError, match="max_rules"):
        parse_special_availability_schedule(raw_text="today 6-7pm", local_now=BASE_NOW, max_rules=0)
    with pytest.raises(ValueError, match="max_dates"):
        parse_special_availability_schedule(raw_text="today 6-7pm", local_now=BASE_NOW, max_dates=0)
    with pytest.raises(ValueError, match="max_horizon_days"):
        parse_special_availability_schedule(raw_text="today 6-7pm", local_now=BASE_NOW, max_horizon_days=-1)
    with pytest.raises(ValueError, match="max_date_range_days"):
        parse_special_availability_schedule(raw_text="today 6-7pm", local_now=BASE_NOW, max_date_range_days=0)


def test_parse_special_handles_deep_single_line_lists_and_unicode():
    repeated = ", ".join(["Dec 18 1-2pm"] * 95)
    assert parse_special_availability_schedule(
        raw_text=repeated,
        local_now=BASE_NOW,
        max_length=2000,
        max_rules=100,
    ) == (
        AvailabilityOverride(
            override_date=date(2026, 12, 18),
            override_mode=AvailabilityOverrideMode.REPLACE,
            windows=(OverrideAvailabilityWindow(780, 840),),
        ),
    )

    incomplete = "Dec 18 " + ",".join(["1"] * 495)
    with pytest.raises(AvailabilityError) as exc_info:
        parse_special_availability_schedule(raw_text=incomplete, local_now=BASE_NOW)
    assert exc_info.value.code is AvailabilityErrorCode.INVALID_SCHEDULE
    assert len(exc_info.value.context.issues) == 495
    assert all(
        issue.code is AvailabilityParseIssueCode.INCOMPLETE_TIME_RANGE for issue in exc_info.value.context.issues
    )

    unicode_sample = "Dec 18 6:00\u202fAM\u201311:00\u2009PM\u200d"
    assert parse_special_availability_schedule(raw_text=unicode_sample, local_now=BASE_NOW) == (
        AvailabilityOverride(
            override_date=date(2026, 12, 18),
            override_mode=AvailabilityOverrideMode.REPLACE,
            windows=(OverrideAvailabilityWindow(360, 1380),),
        ),
    )


def test_special_format_helpers_and_editor_serialization():
    assert format_override_window_12h(window=OverrideAvailabilityWindow(0, 1440)) == "12:00 AM - 12:00 AM"
    assert format_override_window_12h(window=OverrideAvailabilityWindow(1260, 1560)) == "9:00 PM - 2:00 AM"
    assert format_override_window_12h(window=OverrideAvailabilityWindow(480, 1920)) == "8:00 AM for 24h"

    assert (
        format_special_date_range_label(
            start_date=date(2026, 12, 18),
            end_date=date(2026, 12, 18),
            reference_date=date(2026, 12, 10),
        )
        == "Dec 18"
    )
    assert (
        format_special_date_range_label(
            start_date=date(2026, 12, 18),
            end_date=date(2026, 12, 18),
            reference_date=None,
        )
        == "Dec 18, 2026"
    )
    assert (
        format_special_date_range_label(
            start_date=date(2026, 12, 24),
            end_date=date(2026, 12, 26),
            reference_date=date(2026, 12, 10),
        )
        == "Dec 24-26"
    )
    assert (
        format_special_date_range_label(
            start_date=date(2026, 12, 30),
            end_date=date(2027, 1, 2),
            reference_date=date(2026, 12, 10),
        )
        == "Dec 30 - Jan 2"
    )
    assert (
        format_special_date_range_label(
            start_date=date(2026, 12, 30),
            end_date=date(2027, 1, 2),
            reference_date=None,
        )
        == "Dec 30, 2026 - Jan 2, 2027"
    )

    assert format_special_schedule_for_editor(overrides=()) == ""

    overrides = (
        AvailabilityOverride(
            date(2026, 12, 18),
            AvailabilityOverrideMode.ADD,
            (OverrideAvailabilityWindow(780, 900),),
        ),
        AvailabilityOverride(
            date(2026, 12, 19),
            AvailabilityOverrideMode.REPLACE,
            (OverrideAvailabilityWindow(480, 1920),),
        ),
        AvailabilityOverride(
            date(2026, 12, 20),
            AvailabilityOverrideMode.REPLACE,
            (OverrideAvailabilityWindow(0, 1440),),
        ),
        AvailabilityOverride(date(2026, 12, 24), AvailabilityOverrideMode.REPLACE, ()),
        AvailabilityOverride(date(2026, 12, 25), AvailabilityOverrideMode.REPLACE, ()),
        AvailabilityOverride(date(2026, 12, 30), AvailabilityOverrideMode.REPLACE, ()),
        AvailabilityOverride(date(2026, 12, 31), AvailabilityOverrideMode.REPLACE, ()),
        AvailabilityOverride(date(2027, 1, 1), AvailabilityOverrideMode.REPLACE, ()),
    )
    formatted = format_special_schedule_for_editor(overrides=overrides, reference_date=BASE_NOW.date())
    assert formatted == (
        "Dec 18 + 1:00 PM - 3:00 PM\nDec 19 8:00 AM for 24h\nDec 20 all day\nDec 24-25 off\nDec 30 - Jan 1 off"
    )
    assert parse_special_availability_schedule(raw_text=formatted, local_now=BASE_NOW) == overrides


def test_special_editor_serialization_lossless_randomized_round_trip():
    rng = random.Random(20261210)
    slots_per_day = MINUTES_PER_DAY // AVAILABILITY_SLOT_MINUTES  # 48

    for _ in range(200):
        # Test across year rollover inside 90-day horizon
        chosen_offsets = sorted(rng.sample(range(0, 90), k=rng.randint(1, 25)))
        # Occasionally inject a >31-day consecutive off run to exercise chunking
        if rng.random() < 0.2:
            chosen_offsets = list(range(5, 45))

        overrides: list[AvailabilityOverride] = []
        for offset in chosen_offsets:
            d = BASE_NOW.date() + timedelta(days=offset)
            kind_roll = rng.random()
            if kind_roll < 0.25:
                overrides.append(AvailabilityOverride(d, AvailabilityOverrideMode.REPLACE, ()))
                continue

            mode = AvailabilityOverrideMode.ADD if kind_roll < 0.6 else AvailabilityOverrideMode.REPLACE
            if rng.random() < 0.12:
                # 24h non-midnight or overnight window
                start_slot = rng.randint(1, slots_per_day - 1)
                dur_slots = rng.choice([slots_per_day, rng.randint(2, 16)])
                start_min = start_slot * AVAILABILITY_SLOT_MINUTES
                end_min = min(start_min + dur_slots * AVAILABILITY_SLOT_MINUTES, MAX_OVERRIDE_END_MINUTE)
                windows = (OverrideAvailabilityWindow(start_minute=start_min, end_minute=end_min),)
            else:
                mask = [rng.random() < 0.35 for _ in range(slots_per_day)]
                built: list[OverrideAvailabilityWindow] = []
                idx = 0
                while idx < slots_per_day:
                    if not mask[idx]:
                        idx += 1
                        continue
                    start_slot = idx
                    while idx < slots_per_day and mask[idx]:
                        idx += 1
                    built.append(
                        OverrideAvailabilityWindow(
                            start_minute=start_slot * AVAILABILITY_SLOT_MINUTES,
                            end_minute=idx * AVAILABILITY_SLOT_MINUTES,
                        )
                    )
                if not built:
                    built.append(OverrideAvailabilityWindow(start_minute=1080, end_minute=1200))
                windows = tuple(built)

            overrides.append(AvailabilityOverride(d, mode, windows))

        canonical = tuple(overrides)
        serialized = format_special_schedule_for_editor(
            overrides=canonical,
            reference_date=BASE_NOW.date(),
        )
        reparsed = parse_special_availability_schedule(
            raw_text=serialized,
            local_now=BASE_NOW,
            max_length=20_000,
            max_rules=200,
        )
        assert reparsed == canonical


def test_parse_special_override_span_exceeds_24h_reports_accurate_line_and_single_pass():
    multi_line = "Dec 18 6-11pm\nDec 19 8:00 AM for 24h\nDec 19 7:00 AM - 10:00 AM"
    with pytest.raises(AvailabilityError) as exc_info:
        parse_special_availability_schedule(raw_text=multi_line, local_now=BASE_NOW)
    issues = exc_info.value.context.issues
    assert len(issues) == 1
    assert issues[0].code is AvailabilityParseIssueCode.OVERRIDE_SPAN_EXCEEDS_24H
    assert issues[0].line_number == 3
    assert issues[0].raw_line == "Dec 19 7:00 AM - 10:00 AM"
    assert issues[0].resolved_date == date(2026, 12, 19)

    all_day_plus_overnight = "Dec 18 all day\nDec 18 9pm-2am"
    with pytest.raises(AvailabilityError) as exc_info_2:
        parse_special_availability_schedule(raw_text=all_day_plus_overnight, local_now=BASE_NOW)
    issue_2 = exc_info_2.value.context.issues[0]
    assert issue_2.code is AvailabilityParseIssueCode.OVERRIDE_SPAN_EXCEEDS_24H
    assert issue_2.line_number == 2
    assert issue_2.raw_line == "Dec 18 9pm-2am"

    combined_with_other_error = "Dec 17\nDec 18 8:00 AM for 24h\nDec 18 7:00 AM - 10:00 AM"
    with pytest.raises(AvailabilityError) as combined_exc:
        parse_special_availability_schedule(raw_text=combined_with_other_error, local_now=BASE_NOW)
    combined_issues = combined_exc.value.context.issues
    assert len(combined_issues) == 2
    assert (combined_issues[0].line_number, combined_issues[0].code) == (
        1,
        AvailabilityParseIssueCode.MISSING_SCHEDULE,
    )
    assert (combined_issues[1].line_number, combined_issues[1].code) == (
        3,
        AvailabilityParseIssueCode.OVERRIDE_SPAN_EXCEEDS_24H,
    )


def test_parse_special_date_range_resolution_edge_cases():
    # Midpoint year-split regressions (6 months ahead)
    sep_now = datetime(2026, 9, 10, 12, 0)
    for sample, expected_token in (
        ("Mar 10-12 off", "Mar 10-12"),
        ("Mar 10 - Mar 12 off", "Mar 10-Mar 12"),
        ("Mar 10 - Apr 2 off", "Mar 10-Apr 2"),
    ):
        with pytest.raises(AvailabilityError) as exc_info:
            parse_special_availability_schedule(raw_text=sample, local_now=sep_now)
        issue = exc_info.value.context.issues[0]
        assert issue.code is AvailabilityParseIssueCode.DATE_OUT_OF_RANGE
        assert issue.token == expected_token
        assert issue.limit == 90

    # Reversed month-day ranges stay INVALID_DATE_RANGE
    for reversed_sample in ("Dec 26-24 off", "Jan 5 - Dec 20 off"):
        with pytest.raises(AvailabilityError) as rev_exc:
            parse_special_availability_schedule(raw_text=reversed_sample, local_now=BASE_NOW)
        assert rev_exc.value.context.issues[0].code is AvailabilityParseIssueCode.INVALID_DATE_RANGE

    # Cross-year weekday check runs against resolved cross-year date
    jun_now = datetime(2026, 6, 1, 12, 0)
    with pytest.raises(AvailabilityError) as ok_wd_exc:
        parse_special_availability_schedule(raw_text="Wed, Dec 30 - Sat, Jan 2 off", local_now=jun_now)
    ok_wd_issue = ok_wd_exc.value.context.issues[0]
    assert ok_wd_issue.code is AvailabilityParseIssueCode.DATE_OUT_OF_RANGE
    assert ok_wd_issue.token == "Wed, Dec 30-Sat, Jan 2"

    with pytest.raises(AvailabilityError) as bad_wd_exc:
        parse_special_availability_schedule(raw_text="Wed, Dec 30 - Sun, Jan 2 off", local_now=jun_now)
    bad_wd_issue = bad_wd_exc.value.context.issues[0]
    assert bad_wd_issue.code is AvailabilityParseIssueCode.WEEKDAY_DATE_MISMATCH
    assert bad_wd_issue.resolved_date == date(2027, 1, 2)

    # Shorthand range inherits trailing explicit year
    with pytest.raises(AvailabilityError) as shorthand_yr_exc:
        parse_special_availability_schedule(raw_text="Dec 14, 16-18, 2027 off", local_now=BASE_NOW)
    shorthand_yr_issue = shorthand_yr_exc.value.context.issues[0]
    assert shorthand_yr_issue.code is AvailabilityParseIssueCode.DATE_OUT_OF_RANGE
    assert shorthand_yr_issue.token == "16-18, 2027"

    # ISO start + yearless month-day cross-year end
    with pytest.raises(AvailabilityError) as iso_cross_exc:
        parse_special_availability_schedule(raw_text="2027-12-28 - Jan 2 off", local_now=BASE_NOW)
    iso_cross_issue = iso_cross_exc.value.context.issues[0]
    assert iso_cross_issue.code is AvailabilityParseIssueCode.DATE_OUT_OF_RANGE
    assert iso_cross_issue.token == "2027-12-28-Jan 2"

    # Invalid calendar date with explicit year preserves inherited month/year for following shorthand
    with pytest.raises(AvailabilityError) as invalid_cal_exc:
        parse_special_availability_schedule(raw_text="Feb 30, 2027, 16 6-11pm", local_now=BASE_NOW)
    invalid_cal_issues = invalid_cal_exc.value.context.issues
    assert len(invalid_cal_issues) == 1
    assert invalid_cal_issues[0].code is AvailabilityParseIssueCode.INVALID_CALENDAR_DATE
    assert invalid_cal_issues[0].token == "Feb 30, 2027"

    # Feb 29 out of horizon when next year IS a leap year
    with pytest.raises(AvailabilityError) as leap_oor_exc:
        parse_special_availability_schedule(raw_text="Feb 29 6-11pm", local_now=datetime(2027, 11, 1, 12, 0))
    leap_oor_issue = leap_oor_exc.value.context.issues[0]
    assert leap_oor_issue.code is AvailabilityParseIssueCode.DATE_OUT_OF_RANGE
    assert leap_oor_issue.resolved_date == date(2028, 2, 29)

    # Mixed range bound issues (start in past, end out of horizon) report both issues
    with pytest.raises(AvailabilityError) as mixed_bounds_exc:
        parse_special_availability_schedule(raw_text="Dec 9 - Dec 20 off", local_now=BASE_NOW, max_horizon_days=5)
    mixed_issues = mixed_bounds_exc.value.context.issues
    assert [(i.code, i.token) for i in mixed_issues] == [
        (AvailabilityParseIssueCode.PAST_DATE, "Dec 9"),
        (AvailabilityParseIssueCode.DATE_OUT_OF_RANGE, "Dec 20"),
    ]
    assert mixed_issues[1].limit == 5


def test_parse_special_multiword_day_group_comma_year_and_bool_limits():
    for sample, expected_token in (
        ("next every day 6-11pm", "every day"),
        ("next all week 6-11pm", "all week"),
    ):
        with pytest.raises(AvailabilityError) as exc_info:
            parse_special_availability_schedule(raw_text=sample, local_now=BASE_NOW)
        issue = exc_info.value.context.issues[0]
        assert issue.code is AvailabilityParseIssueCode.WEEKDAY_NOT_ALLOWED_IN_SPECIAL
        assert issue.token == expected_token

    # Comma-year lookahead rejects 1000:00 as a time value rather than COMMA_YEAR,
    # and Mon, Mayhem is not mislexed as WEEKDAY_COMMA.
    with pytest.raises(AvailabilityError) as time_exc:
        parse_special_availability_schedule(raw_text="Dec 18 6-11pm, 1000:00-11:00", local_now=BASE_NOW)
    assert time_exc.value.context.issues[0].code is AvailabilityParseIssueCode.INVALID_TIME_VALUE
    assert time_exc.value.context.issues[0].token == "1000:00"

    with pytest.raises(AvailabilityError) as wd_exc:
        parse_special_availability_schedule(raw_text="Mon, Mayhem 6-11pm", local_now=BASE_NOW)
    assert wd_exc.value.context.issues[0].code is AvailabilityParseIssueCode.SYNTAX_ERROR
    assert wd_exc.value.context.issues[0].token == "Mayhem"

    # Chained day-first date expressions
    parsed = parse_special_availability_schedule(
        raw_text="Dec 18 6pm-8pm, 19 Dec 9pm-11pm",
        local_now=BASE_NOW,
    )
    assert parsed == (
        AvailabilityOverride(
            date(2026, 12, 18), AvailabilityOverrideMode.REPLACE, (OverrideAvailabilityWindow(1080, 1200),)
        ),
        AvailabilityOverride(
            date(2026, 12, 19), AvailabilityOverrideMode.REPLACE, (OverrideAvailabilityWindow(1260, 1380),)
        ),
    )

    # Booleans must be rejected for integer limits
    for kwarg in ("max_length", "max_rules", "max_dates", "max_horizon_days", "max_date_range_days"):
        with pytest.raises(ValueError, match="integer"):
            parse_special_availability_schedule(raw_text="today 6-7pm", local_now=BASE_NOW, **{kwarg: True})


def test_parse_special_natural_language_from_and_and():
    assert parse_special_availability_schedule(
        raw_text="Dec 18 from 8 am to 9 pm\nand Dec 19 from 7 am to 9 pm",
        local_now=BASE_NOW,
    ) == (
        AvailabilityOverride(
            date(2026, 12, 18), AvailabilityOverrideMode.REPLACE, (OverrideAvailabilityWindow(480, 1260),)
        ),
        AvailabilityOverride(
            date(2026, 12, 19), AvailabilityOverrideMode.REPLACE, (OverrideAvailabilityWindow(420, 1260),)
        ),
    )
    assert parse_special_availability_schedule(
        raw_text="today from 8 am to 9 pm",
        local_now=BASE_NOW,
    ) == (
        AvailabilityOverride(
            date(2026, 12, 10), AvailabilityOverrideMode.REPLACE, (OverrideAvailabilityWindow(480, 1260),)
        ),
    )
    assert parse_special_availability_schedule(
        raw_text="Dec 18 + from 1 pm to 3 pm",
        local_now=BASE_NOW,
    ) == (
        AvailabilityOverride(date(2026, 12, 18), AvailabilityOverrideMode.ADD, (OverrideAvailabilityWindow(780, 900),)),
    )
    assert parse_special_availability_schedule(
        raw_text="Dec 18 only from 8 am to 10 pm",
        local_now=BASE_NOW,
    ) == (
        AvailabilityOverride(
            date(2026, 12, 18), AvailabilityOverrideMode.REPLACE, (OverrideAvailabilityWindow(480, 1320),)
        ),
    )
    assert parse_special_availability_schedule(
        raw_text="Dec 18 from 8am for 3h",
        local_now=BASE_NOW,
    ) == (
        AvailabilityOverride(
            date(2026, 12, 18), AvailabilityOverrideMode.REPLACE, (OverrideAvailabilityWindow(480, 660),)
        ),
    )
    assert parse_special_availability_schedule(
        raw_text="Dec 18 from 8am to 12pm and from 2pm to 6pm",
        local_now=BASE_NOW,
    ) == (
        AvailabilityOverride(
            date(2026, 12, 18),
            AvailabilityOverrideMode.REPLACE,
            (OverrideAvailabilityWindow(480, 720), OverrideAvailabilityWindow(840, 1080)),
        ),
    )
    assert parse_special_availability_schedule(
        raw_text="from Dec 24 to 26 off",
        local_now=BASE_NOW,
    ) == (
        AvailabilityOverride(date(2026, 12, 24), AvailabilityOverrideMode.REPLACE, ()),
        AvailabilityOverride(date(2026, 12, 25), AvailabilityOverrideMode.REPLACE, ()),
        AvailabilityOverride(date(2026, 12, 26), AvailabilityOverrideMode.REPLACE, ()),
    )
    assert parse_special_availability_schedule(
        raw_text="from Dec 30 to Jan 2 from 8am to 5pm",
        local_now=BASE_NOW,
    ) == tuple(
        AvailabilityOverride(d, AvailabilityOverrideMode.REPLACE, (OverrideAvailabilityWindow(480, 1020),))
        for d in (date(2026, 12, 30), date(2026, 12, 31), date(2027, 1, 1), date(2027, 1, 2))
    )
    assert parse_special_availability_schedule(
        raw_text="from today to tomorrow 6-11pm",
        local_now=BASE_NOW,
    ) == (
        AvailabilityOverride(
            date(2026, 12, 10), AvailabilityOverrideMode.REPLACE, (OverrideAvailabilityWindow(1080, 1380),)
        ),
        AvailabilityOverride(
            date(2026, 12, 11), AvailabilityOverrideMode.REPLACE, (OverrideAvailabilityWindow(1080, 1380),)
        ),
    )
    for spontaneous in ("from now until 11pm", "from now to 11pm"):
        assert parse_special_availability_schedule(raw_text=spontaneous, local_now=BASE_NOW) == (
            AvailabilityOverride(
                date(2026, 12, 10), AvailabilityOverrideMode.ADD, (OverrideAvailabilityWindow(840, 1380),)
            ),
        )
    assert parse_special_availability_schedule(raw_text="from now for 2h", local_now=BASE_NOW) == (
        AvailabilityOverride(date(2026, 12, 10), AvailabilityOverrideMode.ADD, (OverrideAvailabilityWindow(840, 960),)),
    )
    assert parse_special_availability_schedule(raw_text="Dec 18 6-8pm; and now for 2h", local_now=BASE_NOW) == (
        AvailabilityOverride(date(2026, 12, 10), AvailabilityOverrideMode.ADD, (OverrideAvailabilityWindow(840, 960),)),
        AvailabilityOverride(
            date(2026, 12, 18), AvailabilityOverrideMode.REPLACE, (OverrideAvailabilityWindow(1080, 1200),)
        ),
    )
    assert parse_special_availability_schedule(raw_text="Dec 18 6-8pm; & now for 2h", local_now=BASE_NOW) == (
        AvailabilityOverride(date(2026, 12, 10), AvailabilityOverrideMode.ADD, (OverrideAvailabilityWindow(840, 960),)),
        AvailabilityOverride(
            date(2026, 12, 18), AvailabilityOverrideMode.REPLACE, (OverrideAvailabilityWindow(1080, 1200),)
        ),
    )
    for date_list in ("Dec 14, 16, and 18 6-11pm", "Dec 14, Dec 16, and Dec 18 6-11pm"):
        assert parse_special_availability_schedule(raw_text=date_list, local_now=BASE_NOW) == (
            AvailabilityOverride(
                date(2026, 12, 14), AvailabilityOverrideMode.REPLACE, (OverrideAvailabilityWindow(1080, 1380),)
            ),
            AvailabilityOverride(
                date(2026, 12, 16), AvailabilityOverrideMode.REPLACE, (OverrideAvailabilityWindow(1080, 1380),)
            ),
            AvailabilityOverride(
                date(2026, 12, 18), AvailabilityOverrideMode.REPLACE, (OverrideAvailabilityWindow(1080, 1380),)
            ),
        )
    assert parse_special_availability_schedule(raw_text="Dec 14, 16, & 18 6-11pm", local_now=BASE_NOW) == (
        AvailabilityOverride(
            date(2026, 12, 14), AvailabilityOverrideMode.REPLACE, (OverrideAvailabilityWindow(1080, 1380),)
        ),
        AvailabilityOverride(
            date(2026, 12, 16), AvailabilityOverrideMode.REPLACE, (OverrideAvailabilityWindow(1080, 1380),)
        ),
        AvailabilityOverride(
            date(2026, 12, 18), AvailabilityOverrideMode.REPLACE, (OverrideAvailabilityWindow(1080, 1380),)
        ),
    )
    assert parse_special_availability_schedule(raw_text="Dec 18, 2026, and Dec 19 6-11pm", local_now=BASE_NOW) == (
        AvailabilityOverride(
            date(2026, 12, 18), AvailabilityOverrideMode.REPLACE, (OverrideAvailabilityWindow(1080, 1380),)
        ),
        AvailabilityOverride(
            date(2026, 12, 19), AvailabilityOverrideMode.REPLACE, (OverrideAvailabilityWindow(1080, 1380),)
        ),
    )
    assert parse_special_availability_schedule(
        raw_text="Dec 18 8am-5pm, Dec 19 8am-5pm, and Dec 20 8am-5pm",
        local_now=BASE_NOW,
    ) == tuple(
        AvailabilityOverride(d, AvailabilityOverrideMode.REPLACE, (OverrideAvailabilityWindow(480, 1020),))
        for d in (date(2026, 12, 18), date(2026, 12, 19), date(2026, 12, 20))
    )
    assert parse_special_availability_schedule(raw_text="now for 2h, and Dec 18 6-11pm", local_now=BASE_NOW) == (
        AvailabilityOverride(date(2026, 12, 10), AvailabilityOverrideMode.ADD, (OverrideAvailabilityWindow(840, 960),)),
        AvailabilityOverride(
            date(2026, 12, 18), AvailabilityOverrideMode.REPLACE, (OverrideAvailabilityWindow(1080, 1380),)
        ),
    )


@pytest.mark.parametrize(
    ("raw_text", "expected_code", "expected_token"),
    [
        ("from 8am to 5pm", AvailabilityParseIssueCode.MISSING_DATES, None),
        ("+ from 1pm to 3pm", AvailabilityParseIssueCode.MISSING_DATES, None),
        ("and 8am to 5pm", AvailabilityParseIssueCode.MISSING_DATES, None),
        ("from Mon to Fri 6-11pm", AvailabilityParseIssueCode.WEEKDAY_NOT_ALLOWED_IN_SPECIAL, "Mon to Fri"),
        ("Dec 18 from 8am", AvailabilityParseIssueCode.INCOMPLETE_TIME_RANGE, "8am"),
        ("Dec 18 from", AvailabilityParseIssueCode.SYNTAX_ERROR, "from"),
        ("from now", AvailabilityParseIssueCode.MISSING_SCHEDULE, "now"),
        ("and", AvailabilityParseIssueCode.SYNTAX_ERROR, "and"),
        ("Dec 18 6-11pm, and", AvailabilityParseIssueCode.SYNTAX_ERROR, "and"),
    ],
)
def test_parse_special_rejects_invalid_from_and_and_patterns(
    raw_text: str,
    expected_code: AvailabilityParseIssueCode,
    expected_token: str | None,
):
    with pytest.raises(AvailabilityError) as exc_info:
        parse_special_availability_schedule(raw_text=raw_text, local_now=BASE_NOW)

    err = exc_info.value
    assert err.code is AvailabilityErrorCode.INVALID_SCHEDULE
    assert len(err.context.issues) == 1
    issue = err.context.issues[0]
    assert issue.code is expected_code
    assert issue.token == expected_token


def test_parse_special_extended_natural_language_inputs():
    expected_dec18 = (
        AvailabilityOverride(
            date(2026, 12, 18), AvailabilityOverrideMode.REPLACE, (OverrideAvailabilityWindow(480, 1020),)
        ),
    )
    for sample in (
        "Dec 18 8am until 5pm",
        "Dec 18 8am till 5pm",
        "Dec 18 8am til 5pm",
        "Dec 18 between 8am and 5pm",
        "Dec 18 starting 8am until 5pm",
        "Dec 18 starting at 8am to 5pm",
        "Dec 18 at 8am until 5pm",
        "on Dec 18 from 8am to 5pm",
        "- Dec 18 8am-5pm",
        "* Dec 18 8am-5pm",
        "• Dec 18 8am-5pm",
        "Dec 18 8am-5pm.",
        "8am to 5pm on Dec 18",
        "8am to 5pm on Dec 18.",
    ):
        assert parse_special_availability_schedule(raw_text=sample, local_now=BASE_NOW) == expected_dec18

    # "+" add mode must not be stripped as a bullet prefix
    assert parse_special_availability_schedule(raw_text="+ 1-3pm on Dec 18", local_now=BASE_NOW) == (
        AvailabilityOverride(date(2026, 12, 18), AvailabilityOverrideMode.ADD, (OverrideAvailabilityWindow(780, 900),)),
    )
    assert parse_special_availability_schedule(raw_text="6pm for 3h on Dec 18", local_now=BASE_NOW) == (
        AvailabilityOverride(
            date(2026, 12, 18), AvailabilityOverrideMode.REPLACE, (OverrideAvailabilityWindow(1080, 1260),)
        ),
    )
    assert parse_special_availability_schedule(raw_text="all-day on Dec 18", local_now=BASE_NOW) == (
        AvailabilityOverride(
            date(2026, 12, 18), AvailabilityOverrideMode.REPLACE, (OverrideAvailabilityWindow(0, 1440),)
        ),
    )
    assert parse_special_availability_schedule(raw_text="off on Dec 24-26", local_now=BASE_NOW) == (
        AvailabilityOverride(date(2026, 12, 24), AvailabilityOverrideMode.REPLACE, ()),
        AvailabilityOverride(date(2026, 12, 25), AvailabilityOverrideMode.REPLACE, ()),
        AvailabilityOverride(date(2026, 12, 26), AvailabilityOverrideMode.REPLACE, ()),
    )
    assert parse_special_availability_schedule(raw_text="between Dec 24 and 26 off", local_now=BASE_NOW) == (
        AvailabilityOverride(date(2026, 12, 24), AvailabilityOverrideMode.REPLACE, ()),
        AvailabilityOverride(date(2026, 12, 25), AvailabilityOverrideMode.REPLACE, ()),
        AvailabilityOverride(date(2026, 12, 26), AvailabilityOverrideMode.REPLACE, ()),
    )
    assert parse_special_availability_schedule(raw_text="starting now for 2h", local_now=BASE_NOW) == (
        AvailabilityOverride(date(2026, 12, 10), AvailabilityOverrideMode.ADD, (OverrideAvailabilityWindow(840, 960),)),
    )
    assert parse_special_availability_schedule(raw_text="between now and 11pm", local_now=BASE_NOW) == (
        AvailabilityOverride(
            date(2026, 12, 10), AvailabilityOverrideMode.ADD, (OverrideAvailabilityWindow(840, 1380),)
        ),
    )
    assert parse_special_availability_schedule(raw_text="now for 1.5h.", local_now=BASE_NOW) == (
        AvailabilityOverride(date(2026, 12, 10), AvailabilityOverrideMode.ADD, (OverrideAvailabilityWindow(840, 930),)),
    )
    assert parse_special_availability_schedule(raw_text="Dec 18 6pm for 2h.", local_now=BASE_NOW) == (
        AvailabilityOverride(
            date(2026, 12, 18), AvailabilityOverrideMode.REPLACE, (OverrideAvailabilityWindow(1080, 1200),)
        ),
    )

    # Ensure day number "12" in "Dec 12 noon-5pm" is not stolen by prefixed time words
    assert parse_special_availability_schedule(raw_text="Dec 12 noon-5pm", local_now=BASE_NOW) == (
        AvailabilityOverride(
            date(2026, 12, 12), AvailabilityOverrideMode.REPLACE, (OverrideAvailabilityWindow(720, 1020),)
        ),
    )
    assert parse_special_availability_schedule(raw_text="Dec 12 12 noon-5pm", local_now=BASE_NOW) == (
        AvailabilityOverride(
            date(2026, 12, 12), AvailabilityOverrideMode.REPLACE, (OverrideAvailabilityWindow(720, 1020),)
        ),
    )
    assert parse_special_availability_schedule(raw_text="Dec 12 12:00 noon-5pm", local_now=BASE_NOW) == (
        AvailabilityOverride(
            date(2026, 12, 12), AvailabilityOverrideMode.REPLACE, (OverrideAvailabilityWindow(720, 1020),)
        ),
    )
    assert parse_special_availability_schedule(raw_text="Dec 18 9pm-12 midnight", local_now=BASE_NOW) == (
        AvailabilityOverride(
            date(2026, 12, 18), AvailabilityOverrideMode.REPLACE, (OverrideAvailabilityWindow(1260, 1440),)
        ),
    )
    assert parse_special_availability_schedule(raw_text="now until 12:00 midnight", local_now=BASE_NOW) == (
        AvailabilityOverride(
            date(2026, 12, 10), AvailabilityOverrideMode.ADD, (OverrideAvailabilityWindow(840, 1440),)
        ),
    )

    # Relative weekdays and weekends (BASE_NOW is Thursday 2026-12-10)
    assert parse_special_availability_schedule(raw_text="this Friday 6-11pm", local_now=BASE_NOW) == (
        AvailabilityOverride(
            date(2026, 12, 11), AvailabilityOverrideMode.REPLACE, (OverrideAvailabilityWindow(1080, 1380),)
        ),
    )
    assert parse_special_availability_schedule(raw_text="next Friday 6-11pm", local_now=BASE_NOW) == (
        AvailabilityOverride(
            date(2026, 12, 11), AvailabilityOverrideMode.REPLACE, (OverrideAvailabilityWindow(1080, 1380),)
        ),
    )
    assert parse_special_availability_schedule(raw_text="this Thu 6-11pm", local_now=BASE_NOW) == (
        AvailabilityOverride(
            date(2026, 12, 10), AvailabilityOverrideMode.REPLACE, (OverrideAvailabilityWindow(1080, 1380),)
        ),
    )
    assert parse_special_availability_schedule(raw_text="next Thu 6-11pm", local_now=BASE_NOW) == (
        AvailabilityOverride(
            date(2026, 12, 17), AvailabilityOverrideMode.REPLACE, (OverrideAvailabilityWindow(1080, 1380),)
        ),
    )
    assert parse_special_availability_schedule(raw_text="this Fri - this Sun off", local_now=BASE_NOW) == (
        AvailabilityOverride(date(2026, 12, 11), AvailabilityOverrideMode.REPLACE, ()),
        AvailabilityOverride(date(2026, 12, 12), AvailabilityOverrideMode.REPLACE, ()),
        AvailabilityOverride(date(2026, 12, 13), AvailabilityOverrideMode.REPLACE, ()),
    )
    assert parse_special_availability_schedule(raw_text="this weekend off", local_now=BASE_NOW) == (
        AvailabilityOverride(date(2026, 12, 12), AvailabilityOverrideMode.REPLACE, ()),
        AvailabilityOverride(date(2026, 12, 13), AvailabilityOverrideMode.REPLACE, ()),
    )
    sat_now = datetime(2026, 12, 12, 10, 0)
    sun_now = datetime(2026, 12, 13, 10, 0)
    assert parse_special_availability_schedule(raw_text="this weekend off", local_now=sat_now) == (
        AvailabilityOverride(date(2026, 12, 12), AvailabilityOverrideMode.REPLACE, ()),
        AvailabilityOverride(date(2026, 12, 13), AvailabilityOverrideMode.REPLACE, ()),
    )
    assert parse_special_availability_schedule(raw_text="this weekend off", local_now=sun_now) == (
        AvailabilityOverride(date(2026, 12, 13), AvailabilityOverrideMode.REPLACE, ()),
    )
    assert parse_special_availability_schedule(raw_text="next weekend off", local_now=BASE_NOW) == (
        AvailabilityOverride(date(2026, 12, 12), AvailabilityOverrideMode.REPLACE, ()),
        AvailabilityOverride(date(2026, 12, 13), AvailabilityOverrideMode.REPLACE, ()),
    )
    assert parse_special_availability_schedule(raw_text="next weekend off", local_now=sat_now) == (
        AvailabilityOverride(date(2026, 12, 19), AvailabilityOverrideMode.REPLACE, ()),
        AvailabilityOverride(date(2026, 12, 20), AvailabilityOverrideMode.REPLACE, ()),
    )
    assert parse_special_availability_schedule(raw_text="next weekend off", local_now=sun_now) == (
        AvailabilityOverride(date(2026, 12, 19), AvailabilityOverrideMode.REPLACE, ()),
        AvailabilityOverride(date(2026, 12, 20), AvailabilityOverrideMode.REPLACE, ()),
    )

    # Horizon bounds on relative weekdays/weekends
    with pytest.raises(AvailabilityError) as rel_wd_oob:
        parse_special_availability_schedule(raw_text="next Thu off", local_now=BASE_NOW, max_horizon_days=1)
    assert rel_wd_oob.value.context.issues[0].code is AvailabilityParseIssueCode.DATE_OUT_OF_RANGE

    with pytest.raises(AvailabilityError) as rel_we_oob:
        parse_special_availability_schedule(raw_text="this weekend off", local_now=BASE_NOW, max_horizon_days=1)
    assert rel_we_oob.value.context.issues[0].code is AvailabilityParseIssueCode.DATE_OUT_OF_RANGE


@pytest.mark.parametrize(
    ("raw_text", "expected_code", "expected_token"),
    [
        ("+ off on Dec 18", AvailabilityParseIssueCode.CONFLICTING_MODE_AND_OFF, "off"),
        ("Dec 18 11 noon-5pm", AvailabilityParseIssueCode.INVALID_TIME_VALUE, "11 noon"),
        ("Dec 18 9pm-12:30 midnight", AvailabilityParseIssueCode.INVALID_TIME_VALUE, "12:30 midnight"),
        ("-", AvailabilityParseIssueCode.SYNTAX_ERROR, "-"),
        (".", AvailabilityParseIssueCode.SYNTAX_ERROR, "."),
        ("next weekdays 6-11pm", AvailabilityParseIssueCode.WEEKDAY_NOT_ALLOWED_IN_SPECIAL, "weekdays"),
        ("next every day 6-11pm", AvailabilityParseIssueCode.WEEKDAY_NOT_ALLOWED_IN_SPECIAL, "every day"),
    ],
)
def test_parse_special_rejects_invalid_extended_natural_language_patterns(
    raw_text: str,
    expected_code: AvailabilityParseIssueCode,
    expected_token: str | None,
):
    with pytest.raises(AvailabilityError) as exc_info:
        parse_special_availability_schedule(raw_text=raw_text, local_now=BASE_NOW)

    err = exc_info.value
    assert err.code is AvailabilityErrorCode.INVALID_SCHEDULE
    assert len(err.context.issues) == 1
    issue = err.context.issues[0]
    assert issue.code is expected_code
    assert issue.token == expected_token
