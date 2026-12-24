import random

import pytest
from lark import Lark
from lark.parsers.lalr_analysis import LALR_Analyzer

from services.availability.errors import (
    AvailabilityError,
    AvailabilityErrorCode,
    AvailabilityParseIssueCode,
)
from services.availability.parser import (
    AVAILABILITY_GRAMMAR,
    format_day_group_label,
    format_minute_12h,
    format_schedule_for_editor,
    parse_availability_schedule,
)
from services.availability.types import (
    AVAILABILITY_SLOT_MINUTES,
    DAYS_PER_WEEK,
    MINUTES_PER_DAY,
    LocalAvailabilityWindow,
    Weekday,
)


def test_parse_empty_and_whitespace_returns_empty_tuple():
    assert parse_availability_schedule(raw_text="") == ()
    assert parse_availability_schedule(raw_text="   \n\t\r\n  ") == ()
    assert parse_availability_schedule(raw_text="\u200b\u00a0") == ()


@pytest.mark.parametrize(
    ("raw_text", "expected_days"),
    [
        ("Mon 6-11pm", (0,)),
        ("Monday 6-11pm", (0,)),
        ("Mondays 6-11pm", (0,)),
        ("Mo. 6-11pm", (0,)),
        ("Tue 6-11pm", (1,)),
        ("Tues 6-11pm", (1,)),
        ("Tuesday 6-11pm", (1,)),
        ("Tu 6-11pm", (1,)),
        ("Wed 6-11pm", (2,)),
        ("Weds 6-11pm", (2,)),
        ("Wednesday 6-11pm", (2,)),
        ("We 6-11pm", (2,)),
        ("Thu 6-11pm", (3,)),
        ("Thur 6-11pm", (3,)),
        ("Thurs 6-11pm", (3,)),
        ("Thursday 6-11pm", (3,)),
        ("Th 6-11pm", (3,)),
        ("Fri 6-11pm", (4,)),
        ("Friday 6-11pm", (4,)),
        ("Fr 6-11pm", (4,)),
        ("Sat 6-11pm", (5,)),
        ("Saturday 6-11pm", (5,)),
        ("Sa 6-11pm", (5,)),
        ("Sun 6-11pm", (6,)),
        ("Sunday 6-11pm", (6,)),
        ("Su 6-11pm", (6,)),
        ("Mon-Fri 6-11pm", (0, 1, 2, 3, 4)),
        ("Mon to Fri 6-11pm", (0, 1, 2, 3, 4)),
        ("Mon thru Fri 6-11pm", (0, 1, 2, 3, 4)),
        ("Mon through Fri 6-11pm", (0, 1, 2, 3, 4)),
        ("Fri-Mon 6-11pm", (0, 4, 5, 6)),
        ("Mon-Mon 6-11pm", (0,)),
        ("Mon, Wed, Fri 6-11pm", (0, 2, 4)),
        ("Mon/Wed/Fri 6-11pm", (0, 2, 4)),
        ("Mon & Fri 6-11pm", (0, 4)),
        ("Mon and Fri 6-11pm", (0, 4)),
        ("Mon-Wed, Fri 6-11pm", (0, 1, 2, 4)),
        ("weekdays 6-11pm", (0, 1, 2, 3, 4)),
        ("weekday 6-11pm", (0, 1, 2, 3, 4)),
        ("weekends 6-11pm", (5, 6)),
        ("weekend 6-11pm", (5, 6)),
        ("daily 6-11pm", (0, 1, 2, 3, 4, 5, 6)),
        ("everyday 6-11pm", (0, 1, 2, 3, 4, 5, 6)),
        ("every day 6-11pm", (0, 1, 2, 3, 4, 5, 6)),
        ("all 6-11pm", (0, 1, 2, 3, 4, 5, 6)),
        ("all week 6-11pm", (0, 1, 2, 3, 4, 5, 6)),
        ("all days 6-11pm", (0, 1, 2, 3, 4, 5, 6)),
        ("Mon.: 6-11pm", (0,)),
        ("MON-FRI:6-11PM", (0, 1, 2, 3, 4)),
    ],
)
def test_parse_day_expressions_and_groups(raw_text: str, expected_days: tuple[int, ...]):
    windows = parse_availability_schedule(raw_text=raw_text)
    assert windows == tuple(
        LocalAvailabilityWindow(day_of_week=day, start_minute=1080, end_minute=1380) for day in expected_days
    )


@pytest.mark.parametrize(
    "raw_text",
    [
        "Sun all day",
        "Sun allday",
        "Sun anytime",
        "Sun any time",
        "Sun 24h",
        "Sun 24hr",
        "Sun 24hrs",
        "Sun 24 hours",
        "Sun 24/7",
        "Sun 12am-12am",
        "Sun 00:00-00:00",
        "Sun 00:00-24:00",
        "Sun midnight-midnight",
        "Sun 12am-midnight",
    ],
)
def test_parse_single_day_all_day_variants(raw_text: str):
    assert parse_availability_schedule(raw_text=raw_text) == (
        LocalAvailabilityWindow(day_of_week=Weekday.SUN, start_minute=0, end_minute=1440),
    )


def test_parse_standalone_24_7():
    assert parse_availability_schedule(raw_text="24/7") == tuple(
        LocalAvailabilityWindow(day_of_week=day, start_minute=0, end_minute=1440) for day in range(DAYS_PER_WEEK)
    )
    assert parse_availability_schedule(raw_text="24 / 7") == tuple(
        LocalAvailabilityWindow(day_of_week=day, start_minute=0, end_minute=1440) for day in range(DAYS_PER_WEEK)
    )


@pytest.mark.parametrize(
    ("raw_text", "expected_start", "expected_end"),
    [
        ("Mon 6pm-11pm", 1080, 1380),
        ("Mon 6p-11p", 1080, 1380),
        ("Mon 6:30a - 11:30a", 390, 690),
        ("Mon 6 A - 11 P", 360, 1380),
        ("Mon 6-11p", 1080, 1380),
        ("Mon 6:30 p.m. - 11:00 a.m.", 1110, 660),  # overnight handled separately below if needed
        ("Mon 6:30am - 11:30am", 390, 690),
        ("Mon 12pm-4pm", 720, 960),
        ("Mon 12-4pm", 720, 960),
        ("Mon 12-4am", 0, 240),
        ("Mon 6-11pm", 1080, 1380),
        ("Mon 6:30-11pm", 1110, 1380),
        ("Mon 9:30-11:30am", 570, 690),
        ("Mon 06:30-11pm", 390, 1380),
        ("Mon 09:00-5pm", 540, 1020),
        ("Mon 18:30-11pm", 1110, 1380),
        ("Mon 18:30-23:00", 1110, 1380),
        ("Mon 00:00-12:00", 0, 720),
        ("Mon noon-5pm", 720, 1020),
        ("Mon 9am\u2013noon", 540, 720),
        ("Mon 6pm\u201424:00", 1080, 1440),
        ("Mon 6pm~11pm", 1080, 1380),
        ("Mon 6pm to 11pm", 1080, 1380),
        ("Mon 6pm thru 11pm", 1080, 1380),
        ("Mon 6pm through 11pm", 1080, 1380),
    ],
)
def test_parse_time_formats_and_separators(raw_text: str, expected_start: int, expected_end: int):
    windows = parse_availability_schedule(raw_text=raw_text)
    if expected_start < expected_end:
        assert windows == (
            LocalAvailabilityWindow(day_of_week=Weekday.MON, start_minute=expected_start, end_minute=expected_end),
        )
    else:
        assert windows == (
            LocalAvailabilityWindow(day_of_week=Weekday.MON, start_minute=expected_start, end_minute=1440),
            LocalAvailabilityWindow(day_of_week=Weekday.TUE, start_minute=0, end_minute=expected_end),
        )


def test_parse_multiple_ranges_semicolons_unicode_and_coalescing():
    text = (
        "Mon-Fri:\u00a06-11pm;  \r\n"
        "\r\n"
        "Sat 1:30pm-5pm, 4:30pm-7pm & 9pm-2am;\n"
        "Sun 2am-3am and 10pm-midnight;\n"
        "Sun 9pm-10pm\n"
    )
    windows = parse_availability_schedule(raw_text=text)
    assert windows == (
        LocalAvailabilityWindow(day_of_week=Weekday.MON, start_minute=1080, end_minute=1380),
        LocalAvailabilityWindow(day_of_week=Weekday.TUE, start_minute=1080, end_minute=1380),
        LocalAvailabilityWindow(day_of_week=Weekday.WED, start_minute=1080, end_minute=1380),
        LocalAvailabilityWindow(day_of_week=Weekday.THU, start_minute=1080, end_minute=1380),
        LocalAvailabilityWindow(day_of_week=Weekday.FRI, start_minute=1080, end_minute=1380),
        LocalAvailabilityWindow(day_of_week=Weekday.SAT, start_minute=810, end_minute=1140),
        LocalAvailabilityWindow(day_of_week=Weekday.SAT, start_minute=1260, end_minute=1440),
        LocalAvailabilityWindow(day_of_week=Weekday.SUN, start_minute=0, end_minute=180),
        LocalAvailabilityWindow(day_of_week=Weekday.SUN, start_minute=1260, end_minute=1440),
    )


def test_parse_sunday_overnight_wraps_to_monday_and_coalesces():
    windows = parse_availability_schedule(raw_text="Sun 10pm-2am\nMon 1am-4am")
    assert windows == (
        LocalAvailabilityWindow(day_of_week=Weekday.MON, start_minute=0, end_minute=240),
        LocalAvailabilityWindow(day_of_week=Weekday.SUN, start_minute=1320, end_minute=1440),
    )


@pytest.mark.parametrize(
    ("raw_text", "expected_start", "expected_end", "expected_suggestion"),
    [
        ("Sat 9-2am", "9", "2am", "9pm-2am"),
        ("Sat 9-12am", "9", "12am", "9pm-12am"),
        ("Sat 11-12pm", "11", "12pm", "11am-12pm"),
        ("Mon 9-5pm", "9", "5pm", "9am-5pm"),
        ("Mon 9:30-2am", "9:30", "2am", "9:30pm-2am"),
        ("Sat 9-2a", "9", "2a", "9pm-2a"),
        ("Mon 6-6pm", "6", "6pm", "6am-6pm"),
        ("Mon 6:30-6:30pm", "6:30", "6:30pm", "6:30am-6:30pm"),
        ("Mon 12-12pm", "12", "12pm", "12am-12pm"),
        ("Mon 12-12am", "12", "12am", None),
        ("Mon 12:00-12:00am", "12:00", "12:00am", None),
    ],
)
def test_parse_rejects_ambiguous_meridiem_ranges(
    raw_text: str,
    expected_start: str,
    expected_end: str,
    expected_suggestion: str | None,
):
    with pytest.raises(AvailabilityError) as exc_info:
        parse_availability_schedule(raw_text=raw_text)

    err = exc_info.value
    assert err.code is AvailabilityErrorCode.INVALID_SCHEDULE
    assert len(err.context.issues) == 1
    issue = err.context.issues[0]
    assert issue.code is AvailabilityParseIssueCode.AMBIGUOUS_MERIDIEM_RANGE
    assert issue.start_token == expected_start
    assert issue.end_token == expected_end
    assert issue.suggested_range == expected_suggestion


@pytest.mark.parametrize(
    ("raw_text", "expected_code", "expected_token"),
    [
        ("Mon 6-11", AvailabilityParseIssueCode.MISSING_MERIDIEM, "6"),
        ("Mon 18-23", AvailabilityParseIssueCode.MISSING_MERIDIEM, "18"),
        ("Mon 6pm-11", AvailabilityParseIssueCode.MISSING_MERIDIEM, "11"),
        ("Mon 18:00-23", AvailabilityParseIssueCode.MISSING_MERIDIEM, "23"),
        ("Mon 9-midnight", AvailabilityParseIssueCode.MISSING_MERIDIEM, "9"),
        ("Mon 9-noon", AvailabilityParseIssueCode.MISSING_MERIDIEM, "9"),
        ("Mon 13-5pm", AvailabilityParseIssueCode.MISSING_MERIDIEM, "13"),
        ("Mon 6:15pm-11pm", AvailabilityParseIssueCode.INVALID_GRANULARITY, "6:15pm"),
        ("Mon 18:00-23:45", AvailabilityParseIssueCode.INVALID_GRANULARITY, "23:45"),
        ("Mon 0pm-5pm", AvailabilityParseIssueCode.INVALID_TIME_VALUE, "0pm"),
        ("Mon 13pm-15pm", AvailabilityParseIssueCode.INVALID_TIME_VALUE, "13pm"),
        ("Mon 25:00-26:00", AvailabilityParseIssueCode.INVALID_TIME_VALUE, "25:00"),
        ("Mon 24:30-25:00", AvailabilityParseIssueCode.INVALID_TIME_VALUE, "24:30"),
        ("Mon 6:60pm-11pm", AvailabilityParseIssueCode.INVALID_TIME_VALUE, "6:60pm"),
        ("Mon 99-100", AvailabilityParseIssueCode.INVALID_TIME_VALUE, "99"),
        ("Mon 24:00-02:00", AvailabilityParseIssueCode.INVALID_START_2400, "24:00"),
        ("Sun off", AvailabilityParseIssueCode.UNAVAILABLE_KEYWORD_NOT_SUPPORTED, "off"),
        ("Wed none", AvailabilityParseIssueCode.UNAVAILABLE_KEYWORD_NOT_SUPPORTED, "none"),
        ("Thu unavailable", AvailabilityParseIssueCode.UNAVAILABLE_KEYWORD_NOT_SUPPORTED, "unavailable"),
        ("Fri busy", AvailabilityParseIssueCode.UNAVAILABLE_KEYWORD_NOT_SUPPORTED, "busy"),
        ("Sat closed", AvailabilityParseIssueCode.UNAVAILABLE_KEYWORD_NOT_SUPPORTED, "closed"),
        ("6-11pm", AvailabilityParseIssueCode.MISSING_DAYS, None),
        ("all day", AvailabilityParseIssueCode.MISSING_DAYS, None),
        ("18:00-23:00", AvailabilityParseIssueCode.MISSING_DAYS, None),
        ("Mon-Fri", AvailabilityParseIssueCode.MISSING_SCHEDULE, None),
        ("Mon-Fri:", AvailabilityParseIssueCode.MISSING_SCHEDULE, None),
        ("Mon 6pm", AvailabilityParseIssueCode.INCOMPLETE_TIME_RANGE, "6pm"),
        ("Mon 6pm-11pm, 2am", AvailabilityParseIssueCode.INCOMPLETE_TIME_RANGE, "2am"),
        ("Mon 6pm-", AvailabilityParseIssueCode.INCOMPLETE_TIME_RANGE, "6pm"),
        (";;;", AvailabilityParseIssueCode.EMPTY_RULE, None),
        (",,,", AvailabilityParseIssueCode.EMPTY_RULE, None),
        (";\n;", AvailabilityParseIssueCode.EMPTY_RULE, None),
        (",\n;", AvailabilityParseIssueCode.EMPTY_RULE, None),
        (", Mon 6-11pm", AvailabilityParseIssueCode.SYNTAX_ERROR, ","),
        ("Mon 6-11pm, , Tue 7-9pm", AvailabilityParseIssueCode.SYNTAX_ERROR, ","),
        ("Mon 6 a.m - 11 p.m", AvailabilityParseIssueCode.SYNTAX_ERROR, "a.m"),
        ("Funday 6-11pm", AvailabilityParseIssueCode.SYNTAX_ERROR, "Funday"),
        ("Mon 6pm 11pm", AvailabilityParseIssueCode.SYNTAX_ERROR, "11pm"),
        ("Mon 6:5pm-11pm", AvailabilityParseIssueCode.SYNTAX_ERROR, "6:5pm-11pm"),
    ],
)
def test_parse_rejects_invalid_rules_with_specific_diagnostics(
    raw_text: str,
    expected_code: AvailabilityParseIssueCode,
    expected_token: str | None,
):
    with pytest.raises(AvailabilityError) as exc_info:
        parse_availability_schedule(raw_text=raw_text)

    err = exc_info.value
    assert err.code is AvailabilityErrorCode.INVALID_SCHEDULE
    assert len(err.context.issues) == 1
    issue = err.context.issues[0]
    assert issue.code is expected_code
    assert issue.token == expected_token


@pytest.mark.parametrize(
    ("raw_text", "expected_start", "expected_end"),
    [
        ("Mon 6pm-6pm", "6pm", "6pm"),
        ("Mon 12pm-12pm", "12pm", "12pm"),
        ("Mon noon-noon", "noon", "noon"),
        ("Mon 18:00-18:00", "18:00", "18:00"),
    ],
)
def test_parse_rejects_non_midnight_zero_length_ranges(
    raw_text: str,
    expected_start: str,
    expected_end: str,
):
    with pytest.raises(AvailabilityError) as exc_info:
        parse_availability_schedule(raw_text=raw_text)

    err = exc_info.value
    assert err.code is AvailabilityErrorCode.INVALID_SCHEDULE
    issue = err.context.issues[0]
    assert issue.code is AvailabilityParseIssueCode.ZERO_LENGTH_RANGE
    assert issue.start_token == expected_start
    assert issue.end_token == expected_end


def test_parse_collects_multiple_errors_with_accurate_physical_line_numbers():
    raw_text = "\nMon-Fri 6-11pm\n\nSat 9-2am; Sun 6:15pm-8pm, 9:45pm-11pm\nWed off\n6-11pm\n"
    with pytest.raises(AvailabilityError) as exc_info:
        parse_availability_schedule(raw_text=raw_text)

    err = exc_info.value
    assert err.code is AvailabilityErrorCode.INVALID_SCHEDULE
    issues = err.context.issues
    assert len(issues) == 5

    assert (issues[0].line_number, issues[0].code, issues[0].suggested_range) == (
        4,
        AvailabilityParseIssueCode.AMBIGUOUS_MERIDIEM_RANGE,
        "9pm-2am",
    )
    assert issues[0].raw_line == "Sat 9-2am; Sun 6:15pm-8pm, 9:45pm-11pm"

    assert (issues[1].line_number, issues[1].code, issues[1].token) == (
        4,
        AvailabilityParseIssueCode.INVALID_GRANULARITY,
        "6:15pm",
    )
    assert (issues[2].line_number, issues[2].code, issues[2].token) == (
        4,
        AvailabilityParseIssueCode.INVALID_GRANULARITY,
        "9:45pm",
    )
    assert (issues[3].line_number, issues[3].code, issues[3].token) == (
        5,
        AvailabilityParseIssueCode.UNAVAILABLE_KEYWORD_NOT_SUPPORTED,
        "off",
    )
    assert (issues[4].line_number, issues[4].code) == (
        6,
        AvailabilityParseIssueCode.MISSING_DAYS,
    )


def test_parse_enforces_length_and_rule_count_limits():
    with pytest.raises(AvailabilityError) as len_exc:
        parse_availability_schedule(raw_text="Mon 6-7pm", max_length=5)
    assert len_exc.value.code is AvailabilityErrorCode.INPUT_TOO_LONG
    assert len_exc.value.context.limit == 5
    assert len_exc.value.context.actual_count == 9

    many_rules = "\n".join("Mon 6-7pm" for _ in range(4))
    with pytest.raises(AvailabilityError) as rule_exc:
        parse_availability_schedule(raw_text=many_rules, max_rules=3)
    assert rule_exc.value.code is AvailabilityErrorCode.TOO_MANY_RULES
    assert rule_exc.value.context.limit == 3
    assert rule_exc.value.context.actual_count == 4

    comma_rules = "Mon 6-7pm, Tue 6-7pm, Wed 6-7pm, Thu 6-7pm"
    with pytest.raises(AvailabilityError) as comma_rule_exc:
        parse_availability_schedule(raw_text=comma_rules, max_rules=3)
    assert comma_rule_exc.value.code is AvailabilityErrorCode.TOO_MANY_RULES
    assert comma_rule_exc.value.context.limit == 3
    assert comma_rule_exc.value.context.actual_count == 4


def test_parse_single_line_multi_rule_comma_and_amp():
    windows = parse_availability_schedule(raw_text="mon-fri 8am-5pm, weds 6-9pm, thurs 6-7pm, sat 10pm-3am")
    assert windows == (
        LocalAvailabilityWindow(day_of_week=Weekday.MON, start_minute=480, end_minute=1020),
        LocalAvailabilityWindow(day_of_week=Weekday.TUE, start_minute=480, end_minute=1020),
        LocalAvailabilityWindow(day_of_week=Weekday.WED, start_minute=480, end_minute=1020),
        LocalAvailabilityWindow(day_of_week=Weekday.WED, start_minute=1080, end_minute=1260),
        LocalAvailabilityWindow(day_of_week=Weekday.THU, start_minute=480, end_minute=1020),
        LocalAvailabilityWindow(day_of_week=Weekday.THU, start_minute=1080, end_minute=1140),
        LocalAvailabilityWindow(day_of_week=Weekday.FRI, start_minute=480, end_minute=1020),
        LocalAvailabilityWindow(day_of_week=Weekday.SAT, start_minute=1320, end_minute=1440),
        LocalAvailabilityWindow(day_of_week=Weekday.SUN, start_minute=0, end_minute=180),
    )
    assert format_schedule_for_editor(windows=windows) == (
        "Mon-Tue, Fri 8:00 AM - 5:00 PM\n"
        "Wed 8:00 AM - 5:00 PM, 6:00 PM - 9:00 PM\n"
        "Thu 8:00 AM - 5:00 PM, 6:00 PM - 7:00 PM\n"
        "Sat 10:00 PM - 12:00 AM\n"
        "Sun 12:00 AM - 3:00 AM"
    )

    mixed = parse_availability_schedule(raw_text="mon 11am-2pm, 5pm-8pm, tues 8am-5pm")
    assert mixed == (
        LocalAvailabilityWindow(day_of_week=Weekday.MON, start_minute=660, end_minute=840),
        LocalAvailabilityWindow(day_of_week=Weekday.MON, start_minute=1020, end_minute=1200),
        LocalAvailabilityWindow(day_of_week=Weekday.TUE, start_minute=480, end_minute=1020),
    )
    assert format_schedule_for_editor(windows=mixed) == (
        "Mon 11:00 AM - 2:00 PM, 5:00 PM - 8:00 PM\nTue 8:00 AM - 5:00 PM"
    )

    multi_day_and_range = parse_availability_schedule(raw_text="mon, wed, fri 8am-12pm, 1pm-5pm, sat, sun 10pm-3am")
    assert multi_day_and_range == (
        LocalAvailabilityWindow(day_of_week=Weekday.MON, start_minute=0, end_minute=180),
        LocalAvailabilityWindow(day_of_week=Weekday.MON, start_minute=480, end_minute=720),
        LocalAvailabilityWindow(day_of_week=Weekday.MON, start_minute=780, end_minute=1020),
        LocalAvailabilityWindow(day_of_week=Weekday.WED, start_minute=480, end_minute=720),
        LocalAvailabilityWindow(day_of_week=Weekday.WED, start_minute=780, end_minute=1020),
        LocalAvailabilityWindow(day_of_week=Weekday.FRI, start_minute=480, end_minute=720),
        LocalAvailabilityWindow(day_of_week=Weekday.FRI, start_minute=780, end_minute=1020),
        LocalAvailabilityWindow(day_of_week=Weekday.SAT, start_minute=1320, end_minute=1440),
        LocalAvailabilityWindow(day_of_week=Weekday.SUN, start_minute=0, end_minute=180),
        LocalAvailabilityWindow(day_of_week=Weekday.SUN, start_minute=1320, end_minute=1440),
    )

    amp_and_all_day = parse_availability_schedule(raw_text="mon-fri 8am-5pm & sat all day and sun 1-5pm")
    assert amp_and_all_day == (
        LocalAvailabilityWindow(day_of_week=Weekday.MON, start_minute=480, end_minute=1020),
        LocalAvailabilityWindow(day_of_week=Weekday.TUE, start_minute=480, end_minute=1020),
        LocalAvailabilityWindow(day_of_week=Weekday.WED, start_minute=480, end_minute=1020),
        LocalAvailabilityWindow(day_of_week=Weekday.THU, start_minute=480, end_minute=1020),
        LocalAvailabilityWindow(day_of_week=Weekday.FRI, start_minute=480, end_minute=1020),
        LocalAvailabilityWindow(day_of_week=Weekday.SAT, start_minute=0, end_minute=1440),
        LocalAvailabilityWindow(day_of_week=Weekday.SUN, start_minute=780, end_minute=1020),
    )

    subsequent_multi_day = parse_availability_schedule(raw_text="mon-fri 8am-5pm, weds, thurs 6-9pm")
    assert subsequent_multi_day == (
        LocalAvailabilityWindow(day_of_week=Weekday.MON, start_minute=480, end_minute=1020),
        LocalAvailabilityWindow(day_of_week=Weekday.TUE, start_minute=480, end_minute=1020),
        LocalAvailabilityWindow(day_of_week=Weekday.WED, start_minute=480, end_minute=1020),
        LocalAvailabilityWindow(day_of_week=Weekday.WED, start_minute=1080, end_minute=1260),
        LocalAvailabilityWindow(day_of_week=Weekday.THU, start_minute=480, end_minute=1020),
        LocalAvailabilityWindow(day_of_week=Weekday.THU, start_minute=1080, end_minute=1260),
        LocalAvailabilityWindow(day_of_week=Weekday.FRI, start_minute=480, end_minute=1020),
    )


def test_parse_single_line_multi_rule_error_diagnostics():
    with pytest.raises(AvailabilityError) as ambig_exc:
        parse_availability_schedule(raw_text="mon-fri 8am-5pm, sat 9-2am")
    assert len(ambig_exc.value.context.issues) == 1
    assert ambig_exc.value.context.issues[0].code is AvailabilityParseIssueCode.AMBIGUOUS_MERIDIEM_RANGE
    assert ambig_exc.value.context.issues[0].suggested_range == "9pm-2am"

    with pytest.raises(AvailabilityError) as missing_sched_exc:
        parse_availability_schedule(raw_text="mon 11am-2pm, tues")
    assert len(missing_sched_exc.value.context.issues) == 1
    assert missing_sched_exc.value.context.issues[0].code is AvailabilityParseIssueCode.MISSING_SCHEDULE

    with pytest.raises(AvailabilityError) as unavail_exc:
        parse_availability_schedule(raw_text="mon-fri 8am-5pm, wed off")
    assert len(unavail_exc.value.context.issues) == 1
    assert unavail_exc.value.context.issues[0].code is AvailabilityParseIssueCode.UNAVAILABLE_KEYWORD_NOT_SUPPORTED
    assert unavail_exc.value.context.issues[0].token == "off"

    with pytest.raises(AvailabilityError) as multi_issue_exc:
        parse_availability_schedule(raw_text="mon 6:15pm-8pm, sat 9-2am")
    issues = multi_issue_exc.value.context.issues
    assert len(issues) == 2
    assert (issues[0].line_number, issues[0].code, issues[0].token) == (
        1,
        AvailabilityParseIssueCode.INVALID_GRANULARITY,
        "6:15pm",
    )
    assert (issues[1].line_number, issues[1].code, issues[1].suggested_range) == (
        1,
        AvailabilityParseIssueCode.AMBIGUOUS_MERIDIEM_RANGE,
        "9pm-2am",
    )

    with pytest.raises(AvailabilityError) as missing_days_exc:
        parse_availability_schedule(raw_text="6-11pm, mon 1-5pm")
    assert len(missing_days_exc.value.context.issues) == 1
    assert missing_days_exc.value.context.issues[0].code is AvailabilityParseIssueCode.MISSING_DAYS


def test_format_helpers_and_editor_serialization():
    assert format_minute_12h(minute=0) == "12:00 AM"
    assert format_minute_12h(minute=30) == "12:30 AM"
    assert format_minute_12h(minute=720) == "12:00 PM"
    assert format_minute_12h(minute=1080) == "6:00 PM"
    assert format_minute_12h(minute=1110) == "6:30 PM"
    assert format_minute_12h(minute=1440) == "12:00 AM"

    assert format_day_group_label(days=[0, 1, 2, 3, 4]) == "Mon-Fri"
    assert format_day_group_label(days=[5, 6]) == "Sat-Sun"
    assert format_day_group_label(days=[0, 1, 2, 4]) == "Mon-Wed, Fri"
    assert format_day_group_label(days=[0, 2, 4]) == "Mon, Wed, Fri"
    assert format_day_group_label(days=[0, 1, 2, 3, 4, 5, 6]) == "Mon-Sun"

    assert format_schedule_for_editor(windows=()) == ""

    windows = parse_availability_schedule(raw_text="Mon-Fri 6-11pm\nSat 1:30pm-5pm, 9pm-2am\nSun all day")
    formatted = format_schedule_for_editor(windows=windows)
    assert formatted == ("Mon-Fri 6:00 PM - 11:00 PM\nSat 1:30 PM - 5:00 PM, 9:00 PM - 12:00 AM\nSun all day")
    assert parse_availability_schedule(raw_text=formatted) == windows


def test_editor_serialization_lossless_randomized_round_trip():
    rng = random.Random(20261209)
    slots_per_day = MINUTES_PER_DAY // AVAILABILITY_SLOT_MINUTES  # 48

    for _ in range(200):
        windows: list[LocalAvailabilityWindow] = []
        for day in range(DAYS_PER_WEEK):
            # Pick random non-overlapping slots via 48-bit boolean mask
            mask = [rng.random() < 0.35 for _ in range(slots_per_day)]
            idx = 0
            while idx < slots_per_day:
                if not mask[idx]:
                    idx += 1
                    continue
                start_slot = idx
                while idx < slots_per_day and mask[idx]:
                    idx += 1
                windows.append(
                    LocalAvailabilityWindow(
                        day_of_week=day,
                        start_minute=start_slot * AVAILABILITY_SLOT_MINUTES,
                        end_minute=idx * AVAILABILITY_SLOT_MINUTES,
                    )
                )

        canonical = tuple(windows)
        serialized = format_schedule_for_editor(windows=canonical)
        reparsed = parse_availability_schedule(raw_text=serialized, max_length=10_000)
        assert reparsed == canonical


def test_availability_grammar_has_zero_lalr_conflicts():
    parser = Lark(AVAILABILITY_GRAMMAR, parser="lalr", start="rule")
    analyzer = LALR_Analyzer(parser.parser.parser_conf, debug=False, strict=True)
    analyzer.compute_lalr()


def test_parse_handles_deep_single_line_lists_without_recursion_error():
    repeated_rules = ", ".join(["Mo 1-2pm"] * 95)
    assert parse_availability_schedule(raw_text=repeated_rules, max_rules=100) == (
        LocalAvailabilityWindow(day_of_week=Weekday.MON, start_minute=780, end_minute=840),
    )

    incomplete_chain = "Mon " + ",".join(["1"] * 495)
    with pytest.raises(AvailabilityError) as exc_info:
        parse_availability_schedule(raw_text=incomplete_chain)
    assert exc_info.value.code is AvailabilityErrorCode.INVALID_SCHEDULE
    assert len(exc_info.value.context.issues) == 495
    assert all(
        issue.code is AvailabilityParseIssueCode.INCOMPLETE_TIME_RANGE for issue in exc_info.value.context.issues
    )


def test_parse_normalizes_unicode_spaces_zwj_and_dashes():
    assert parse_availability_schedule(raw_text="\u200d") == ()

    expected = (LocalAvailabilityWindow(day_of_week=Weekday.MON, start_minute=360, end_minute=1380),)
    for sample in (
        "Mon 6:00\u202fAM - 11:00\u202fPM",
        "Mon 6:00\u2009AM - 11:00\u2009PM",
        "Mon 6am - 11pm\u200d",
        "Mon 6am\u201011pm",
        "Mon 6am\u201111pm",
        "Mon 6am\uff0d11pm",
    ):
        assert parse_availability_schedule(raw_text=sample) == expected


def test_parse_generalized_chaining_and_diagnostics():
    all_week = tuple(LocalAvailabilityWindow(day_of_week=day, start_minute=0, end_minute=1440) for day in range(7))
    assert parse_availability_schedule(raw_text="24/7, Mon 6-11pm") == all_week
    assert parse_availability_schedule(raw_text="Mon 6-11pm, 24/7") == all_week
    assert parse_availability_schedule(raw_text="24/7,") == all_week
    assert parse_availability_schedule(raw_text="Mon 6-11pm,\nTue 7-9pm,") == (
        LocalAvailabilityWindow(day_of_week=Weekday.MON, start_minute=1080, end_minute=1380),
        LocalAvailabilityWindow(day_of_week=Weekday.TUE, start_minute=1140, end_minute=1260),
    )
    assert parse_availability_schedule(raw_text="Sun 24 h") == (
        LocalAvailabilityWindow(day_of_week=Weekday.SUN, start_minute=0, end_minute=1440),
    )

    with pytest.raises(AvailabilityError) as trailing_inc_exc:
        parse_availability_schedule(raw_text="Mon 6pm-,")
    assert len(trailing_inc_exc.value.context.issues) == 1
    assert trailing_inc_exc.value.context.issues[0].code is AvailabilityParseIssueCode.INCOMPLETE_TIME_RANGE
    assert trailing_inc_exc.value.context.issues[0].token == "6pm"

    with pytest.raises(AvailabilityError) as mid_inc_exc:
        parse_availability_schedule(raw_text="Mon 6pm-, 8pm-10pm")
    assert len(mid_inc_exc.value.context.issues) == 1
    assert mid_inc_exc.value.context.issues[0].code is AvailabilityParseIssueCode.INCOMPLETE_TIME_RANGE
    assert mid_inc_exc.value.context.issues[0].token == "6pm"

    with pytest.raises(AvailabilityError) as multi_mid_exc:
        parse_availability_schedule(raw_text="Mon 6pm-, Tue 9-2am")
    multi_issues = multi_mid_exc.value.context.issues
    assert len(multi_issues) == 2
    assert (multi_issues[0].code, multi_issues[0].token) == (
        AvailabilityParseIssueCode.INCOMPLETE_TIME_RANGE,
        "6pm",
    )
    assert (multi_issues[1].code, multi_issues[1].suggested_range) == (
        AvailabilityParseIssueCode.AMBIGUOUS_MERIDIEM_RANGE,
        "9pm-2am",
    )


@pytest.mark.parametrize(
    ("raw_text", "expected_code", "expected_token"),
    [
        ("none", AvailabilityParseIssueCode.UNAVAILABLE_KEYWORD_NOT_SUPPORTED, "none"),
        ("off", AvailabilityParseIssueCode.UNAVAILABLE_KEYWORD_NOT_SUPPORTED, "off"),
        ("unavailable", AvailabilityParseIssueCode.UNAVAILABLE_KEYWORD_NOT_SUPPORTED, "unavailable"),
        ("Mon 6-11pm, off", AvailabilityParseIssueCode.UNAVAILABLE_KEYWORD_NOT_SUPPORTED, "off"),
        ("Mon all day, 6-11pm", AvailabilityParseIssueCode.MISSING_DAYS, None),
        ("Mon 6-11pm, all day", AvailabilityParseIssueCode.MISSING_DAYS, None),
        ("Mon 06-11pm", AvailabilityParseIssueCode.MISSING_MERIDIEM, "06"),
        ("Mon 09-5pm", AvailabilityParseIssueCode.MISSING_MERIDIEM, "09"),
        ("Mon 600pm-1100pm", AvailabilityParseIssueCode.INVALID_TIME_VALUE, "600pm"),
        ("Mon 100:00-11:00", AvailabilityParseIssueCode.INVALID_TIME_VALUE, "100:00"),
        ("Mon 006pm-11pm", AvailabilityParseIssueCode.INVALID_TIME_VALUE, "006pm"),
        ("Mon 000:00-05:00", AvailabilityParseIssueCode.INVALID_TIME_VALUE, "000:00"),
        ("Mon 00006-11pm", AvailabilityParseIssueCode.INVALID_TIME_VALUE, "00006"),
    ],
)
def test_parse_rejects_additional_invalid_patterns_with_specific_codes(
    raw_text: str,
    expected_code: AvailabilityParseIssueCode,
    expected_token: str | None,
):
    with pytest.raises(AvailabilityError) as exc_info:
        parse_availability_schedule(raw_text=raw_text)
    assert exc_info.value.code is AvailabilityErrorCode.INVALID_SCHEDULE
    assert len(exc_info.value.context.issues) == 1
    issue = exc_info.value.context.issues[0]
    assert issue.code is expected_code
    assert issue.token == expected_token


def test_parse_reports_exact_rule_count_and_validates_bounds():
    mixed_rules = "Mon 6-7pm, Tue 6-7pm\nWed 6-7pm\nThu 6-7pm\nFri 6-7pm"
    with pytest.raises(AvailabilityError) as exc_info:
        parse_availability_schedule(raw_text=mixed_rules, max_rules=3)
    assert exc_info.value.code is AvailabilityErrorCode.TOO_MANY_RULES
    assert exc_info.value.context.limit == 3
    assert exc_info.value.context.actual_count == 5

    with pytest.raises(ValueError, match="max_length"):
        parse_availability_schedule(raw_text="Mon 6-7pm", max_length=0)
    with pytest.raises(ValueError, match="integer"):
        parse_availability_schedule(raw_text="Mon 6-7pm", max_length=True)
    with pytest.raises(ValueError, match="max_rules"):
        parse_availability_schedule(raw_text="Mon 6-7pm", max_rules=0)
    with pytest.raises(ValueError, match="integer"):
        parse_availability_schedule(raw_text="Mon 6-7pm", max_rules=True)
    with pytest.raises(ValueError, match="minute"):
        format_minute_12h(minute=True)
    with pytest.raises(ValueError, match="minute"):
        format_minute_12h(minute=1441)
    with pytest.raises(ValueError, match="days"):
        format_day_group_label(days=[])
    with pytest.raises(ValueError, match="day"):
        format_day_group_label(days=[7])
    with pytest.raises(ValueError, match="integer"):
        format_day_group_label(days=[True])


def test_parse_natural_language_from_and_leading_and():
    raw_text = (
        "Tuesday from 8 am to 9 pm\n"
        "Wednesday from 8 am to 9 pm\n"
        "Thursday from 8 am to 5 pm\n"
        "Friday from 4 pm to 10 pm\n"
        "Saturday from 7 am to 9 pm\n"
        "and sunday from 7 am to 9 pm"
    )
    assert parse_availability_schedule(raw_text=raw_text) == (
        LocalAvailabilityWindow(day_of_week=Weekday.TUE, start_minute=480, end_minute=1260),
        LocalAvailabilityWindow(day_of_week=Weekday.WED, start_minute=480, end_minute=1260),
        LocalAvailabilityWindow(day_of_week=Weekday.THU, start_minute=480, end_minute=1020),
        LocalAvailabilityWindow(day_of_week=Weekday.FRI, start_minute=960, end_minute=1320),
        LocalAvailabilityWindow(day_of_week=Weekday.SAT, start_minute=420, end_minute=1260),
        LocalAvailabilityWindow(day_of_week=Weekday.SUN, start_minute=420, end_minute=1260),
    )

    assert parse_availability_schedule(raw_text="from Mon to Fri 8am to 5pm") == tuple(
        LocalAvailabilityWindow(day_of_week=day, start_minute=480, end_minute=1020) for day in range(5)
    )
    assert parse_availability_schedule(raw_text="from Mon to Fri from 8am to 5pm") == tuple(
        LocalAvailabilityWindow(day_of_week=day, start_minute=480, end_minute=1020) for day in range(5)
    )
    assert parse_availability_schedule(raw_text="Sat from 8am to 12pm and from 2pm to 6pm") == (
        LocalAvailabilityWindow(day_of_week=Weekday.SAT, start_minute=480, end_minute=720),
        LocalAvailabilityWindow(day_of_week=Weekday.SAT, start_minute=840, end_minute=1080),
    )
    assert parse_availability_schedule(raw_text="Tue: from 08:30-17:00") == (
        LocalAvailabilityWindow(day_of_week=Weekday.TUE, start_minute=510, end_minute=1020),
    )
    assert parse_availability_schedule(raw_text="Sat 7am-9pm; and Sun 7am-9pm") == (
        LocalAvailabilityWindow(day_of_week=Weekday.SAT, start_minute=420, end_minute=1260),
        LocalAvailabilityWindow(day_of_week=Weekday.SUN, start_minute=420, end_minute=1260),
    )
    assert parse_availability_schedule(raw_text="Sat 7am-9pm,\n& Sun 7am-9pm") == (
        LocalAvailabilityWindow(day_of_week=Weekday.SAT, start_minute=420, end_minute=1260),
        LocalAvailabilityWindow(day_of_week=Weekday.SUN, start_minute=420, end_minute=1260),
    )
    assert parse_availability_schedule(raw_text="Mon, Wed, and Fri 8am-5pm") == (
        LocalAvailabilityWindow(day_of_week=Weekday.MON, start_minute=480, end_minute=1020),
        LocalAvailabilityWindow(day_of_week=Weekday.WED, start_minute=480, end_minute=1020),
        LocalAvailabilityWindow(day_of_week=Weekday.FRI, start_minute=480, end_minute=1020),
    )
    assert parse_availability_schedule(raw_text="Mon, Wed, & Fri 8am-5pm") == (
        LocalAvailabilityWindow(day_of_week=Weekday.MON, start_minute=480, end_minute=1020),
        LocalAvailabilityWindow(day_of_week=Weekday.WED, start_minute=480, end_minute=1020),
        LocalAvailabilityWindow(day_of_week=Weekday.FRI, start_minute=480, end_minute=1020),
    )
    assert parse_availability_schedule(raw_text="Mon 8am-10am, 12pm-2pm, and 5pm-8pm") == (
        LocalAvailabilityWindow(day_of_week=Weekday.MON, start_minute=480, end_minute=600),
        LocalAvailabilityWindow(day_of_week=Weekday.MON, start_minute=720, end_minute=840),
        LocalAvailabilityWindow(day_of_week=Weekday.MON, start_minute=1020, end_minute=1200),
    )
    assert parse_availability_schedule(raw_text="Mon 8am-5pm, Tue 8am-5pm, and Wed 8am-5pm") == (
        LocalAvailabilityWindow(day_of_week=Weekday.MON, start_minute=480, end_minute=1020),
        LocalAvailabilityWindow(day_of_week=Weekday.TUE, start_minute=480, end_minute=1020),
        LocalAvailabilityWindow(day_of_week=Weekday.WED, start_minute=480, end_minute=1020),
    )
    assert parse_availability_schedule(raw_text="Mon 8am-5pm, Tue 8am-5pm, & Wed 8am-5pm") == (
        LocalAvailabilityWindow(day_of_week=Weekday.MON, start_minute=480, end_minute=1020),
        LocalAvailabilityWindow(day_of_week=Weekday.TUE, start_minute=480, end_minute=1020),
        LocalAvailabilityWindow(day_of_week=Weekday.WED, start_minute=480, end_minute=1020),
    )


@pytest.mark.parametrize(
    ("raw_text", "expected_code", "expected_token"),
    [
        ("from 8am to 5pm", AvailabilityParseIssueCode.MISSING_DAYS, None),
        ("and 8am to 5pm", AvailabilityParseIssueCode.MISSING_DAYS, None),
        ("Mon from 8am", AvailabilityParseIssueCode.INCOMPLETE_TIME_RANGE, "8am"),
        ("Mon from 8am to", AvailabilityParseIssueCode.INCOMPLETE_TIME_RANGE, "8am"),
        ("Mon from", AvailabilityParseIssueCode.SYNTAX_ERROR, "from"),
        ("and", AvailabilityParseIssueCode.SYNTAX_ERROR, "and"),
        ("&", AvailabilityParseIssueCode.SYNTAX_ERROR, "&"),
        ("from", AvailabilityParseIssueCode.SYNTAX_ERROR, "from"),
        ("and and Mon 6-11pm", AvailabilityParseIssueCode.SYNTAX_ERROR, "and"),
        ("Mon 6-11pm and", AvailabilityParseIssueCode.SYNTAX_ERROR, "and"),
        ("Mon 6-11pm, and", AvailabilityParseIssueCode.SYNTAX_ERROR, "and"),
        ("Mon, , and Tue 6-11pm", AvailabilityParseIssueCode.SYNTAX_ERROR, ","),
        ("from Mon 6-11pm", AvailabilityParseIssueCode.SYNTAX_ERROR, "6"),
    ],
)
def test_parse_rejects_invalid_from_and_and_patterns(
    raw_text: str,
    expected_code: AvailabilityParseIssueCode,
    expected_token: str | None,
):
    with pytest.raises(AvailabilityError) as exc_info:
        parse_availability_schedule(raw_text=raw_text)

    err = exc_info.value
    assert err.code is AvailabilityErrorCode.INVALID_SCHEDULE
    assert len(err.context.issues) == 1
    issue = err.context.issues[0]
    assert issue.code is expected_code
    assert issue.token == expected_token


def test_parse_extended_natural_language_inputs():
    # until / till / til
    expected_evening = (LocalAvailabilityWindow(day_of_week=Weekday.MON, start_minute=480, end_minute=1020),)
    for sample in (
        "Mon 8am until 5pm",
        "Mon 8am till 5pm",
        "Mon 8am til 5pm",
        "Mon between 8am and 5pm",
        "Mon between 8am to 5pm",
        "Mon starting 8am until 5pm",
        "Mon starting at 8am to 5pm",
        "Mon at 8am until 5pm",
        "on Mon from 8am to 5pm",
        "every Monday from 8am to 5pm",
        "- Mon 8am-5pm",
        "* Mon 8am-5pm",
        "*Mon 8am-5pm",
        "• Mon 8am-5pm",
        "Mon 8am-5pm.",
        "8am to 5pm on Monday",
        "8am to 5pm on Monday.",
    ):
        assert parse_availability_schedule(raw_text=sample) == expected_evening

    # between for day ranges and chained windows
    assert parse_availability_schedule(raw_text="between Mon and Fri 8am-5pm") == tuple(
        LocalAvailabilityWindow(day_of_week=day, start_minute=480, end_minute=1020) for day in range(5)
    )
    assert parse_availability_schedule(raw_text="Mon between 8am and 12pm, between 2pm and 5pm") == (
        LocalAvailabilityWindow(day_of_week=Weekday.MON, start_minute=480, end_minute=720),
        LocalAvailabilityWindow(day_of_week=Weekday.MON, start_minute=840, end_minute=1020),
    )

    # all-day, 12 noon, 12:00 noon, 12 midnight, 12:00 midnight
    assert parse_availability_schedule(raw_text="Sun all-day") == (
        LocalAvailabilityWindow(day_of_week=Weekday.SUN, start_minute=0, end_minute=1440),
    )
    assert parse_availability_schedule(raw_text="all day on Sun") == (
        LocalAvailabilityWindow(day_of_week=Weekday.SUN, start_minute=0, end_minute=1440),
    )
    assert parse_availability_schedule(raw_text="24/7 on weekends") == (
        LocalAvailabilityWindow(day_of_week=Weekday.SAT, start_minute=0, end_minute=1440),
        LocalAvailabilityWindow(day_of_week=Weekday.SUN, start_minute=0, end_minute=1440),
    )
    assert parse_availability_schedule(raw_text="Mon 12 noon-5pm") == (
        LocalAvailabilityWindow(day_of_week=Weekday.MON, start_minute=720, end_minute=1020),
    )
    assert parse_availability_schedule(raw_text="Mon 12:00 noon to 5pm") == (
        LocalAvailabilityWindow(day_of_week=Weekday.MON, start_minute=720, end_minute=1020),
    )
    assert parse_availability_schedule(raw_text="Mon 9pm-12 midnight") == (
        LocalAvailabilityWindow(day_of_week=Weekday.MON, start_minute=1260, end_minute=1440),
    )
    assert parse_availability_schedule(raw_text="Mon 9pm until 12:00 midnight") == (
        LocalAvailabilityWindow(day_of_week=Weekday.MON, start_minute=1260, end_minute=1440),
    )

    # Time-first multi-window and multi-day
    assert parse_availability_schedule(raw_text="from 8am to 12pm and 2pm to 5pm on Mon, Wed, and Fri") == (
        LocalAvailabilityWindow(day_of_week=Weekday.MON, start_minute=480, end_minute=720),
        LocalAvailabilityWindow(day_of_week=Weekday.MON, start_minute=840, end_minute=1020),
        LocalAvailabilityWindow(day_of_week=Weekday.WED, start_minute=480, end_minute=720),
        LocalAvailabilityWindow(day_of_week=Weekday.WED, start_minute=840, end_minute=1020),
        LocalAvailabilityWindow(day_of_week=Weekday.FRI, start_minute=480, end_minute=720),
        LocalAvailabilityWindow(day_of_week=Weekday.FRI, start_minute=840, end_minute=1020),
    )
    assert parse_availability_schedule(raw_text="6-11pm every weekday") == tuple(
        LocalAvailabilityWindow(day_of_week=day, start_minute=1080, end_minute=1380) for day in range(5)
    )
    for daily_sample in ("6-11pm every day", "6-11pm everyday", "6-11pm daily"):
        assert parse_availability_schedule(raw_text=daily_sample) == tuple(
            LocalAvailabilityWindow(day_of_week=day, start_minute=1080, end_minute=1380) for day in range(7)
        )
    for all_day_daily in ("all day every day", "24/7 every day"):
        assert parse_availability_schedule(raw_text=all_day_daily) == tuple(
            LocalAvailabilityWindow(day_of_week=day, start_minute=0, end_minute=1440) for day in range(7)
        )
    # Trailing period coexisting with p.m.
    assert parse_availability_schedule(raw_text="Mon 1:00 p.m. to 6:30 p.m.") == (
        LocalAvailabilityWindow(day_of_week=Weekday.MON, start_minute=780, end_minute=1110),
    )


@pytest.mark.parametrize(
    ("raw_text", "expected_code", "expected_token"),
    [
        ("Mon 11 noon-5pm", AvailabilityParseIssueCode.INVALID_TIME_VALUE, "11 noon"),
        ("Mon 12:30 noon-5pm", AvailabilityParseIssueCode.INVALID_TIME_VALUE, "12:30 noon"),
        ("Mon 9pm-11 midnight", AvailabilityParseIssueCode.INVALID_TIME_VALUE, "11 midnight"),
        ("off on Sun", AvailabilityParseIssueCode.UNAVAILABLE_KEYWORD_NOT_SUPPORTED, "off"),
        ("off every day", AvailabilityParseIssueCode.UNAVAILABLE_KEYWORD_NOT_SUPPORTED, "off"),
        ("-", AvailabilityParseIssueCode.SYNTAX_ERROR, "-"),
        ("- ,", AvailabilityParseIssueCode.SYNTAX_ERROR, "-"),
        ("- ; Mon 6-11pm", AvailabilityParseIssueCode.SYNTAX_ERROR, "-"),
        ("* ; Mon 6-11pm", AvailabilityParseIssueCode.SYNTAX_ERROR, "*"),
        (".", AvailabilityParseIssueCode.SYNTAX_ERROR, "."),
        ("Mon 6-11pm..", AvailabilityParseIssueCode.SYNTAX_ERROR, "."),
        ("6-11pm, Mon 1-5pm", AvailabilityParseIssueCode.MISSING_DAYS, None),
    ],
)
def test_parse_rejects_invalid_extended_natural_language_patterns(
    raw_text: str,
    expected_code: AvailabilityParseIssueCode,
    expected_token: str | None,
):
    with pytest.raises(AvailabilityError) as exc_info:
        parse_availability_schedule(raw_text=raw_text)

    err = exc_info.value
    assert err.code is AvailabilityErrorCode.INVALID_SCHEDULE
    assert len(err.context.issues) == 1
    issue = err.context.issues[0]
    assert issue.code is expected_code
    assert issue.token == expected_token
