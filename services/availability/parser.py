from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final, Literal, cast

from lark import Lark, Token, Transformer, UnexpectedInput

from services.availability._time_parsing import (
    ALL_DAY_PATTERN,
    AND_PATTERN,
    AT_PATTERN,
    BETWEEN_PATTERN,
    DAY_GROUP_MAP,
    DAY_GROUP_PATTERN,
    DAY_PATTERN_ALTS,
    EVERY_PATTERN,
    FROM_PATTERN,
    ON_PATTERN,
    RANGE_SEP_PATTERN,
    STARTING_PATTERN,
    TIME_12H_PATTERN,
    TIME_COLON_PATTERN,
    TIME_WORD_PATTERN,
    TWENTY_FOUR_SEVEN_PATTERN,
    UNAVAILABLE_PATTERN,
    IncompleteTimeRange,
    TimeAtomTransformerMixin,
    TimeRange,
    TimeRangeItem,
    extract_syntax_error_token,
    normalize_weekday_token,
    prepare_schedule_segments,
    resolve_time_range,
)
from services.availability._time_parsing import (
    format_minute_12h as format_minute_12h,
)
from services.availability.errors import (
    AvailabilityError,
    AvailabilityParseIssue,
    AvailabilityParseIssueCode,
)
from services.availability.intervals import (
    group_identical_schedule_days,
    normalize_local_windows,
)
from services.availability.types import (
    ALL_WEEKDAYS,
    DAYS_PER_WEEK,
    MAX_SCHEDULE_INPUT_LENGTH,
    MAX_SCHEDULE_RULES,
    MINUTES_PER_DAY,
    WEEKDAY_ABBREVS,
    LocalAvailabilityWindow,
    MinuteRange,
    RawLocalWindow,
    Weekday,
    validate_weekday_index,
)
from utils.validation import require_positive_int

AVAILABILITY_GRAMMAR: Final[str] = (
    r"""
    // Allow an optional leading "and"/"&" and trailing sentence period.
    ?rule: rule_entry _DOT?
         | leading_conj rule_entry _DOT? -> leading_conj_rule

    leading_conj: AND | AMP

    ?rule_entry: non_time_rule_entry
               | time_range leading_time_tail? -> leading_time_entry

    // Support time-first rules like "8am to 9pm on Tuesday" without adding rule_tail? after day_spec.
    leading_time_tail: (_ON | _EVERY) day_spec -> time_first_days
                     | EVERY_DAY -> time_first_every_day
                     | range_list_sep leading_time_cont -> leading_time_more

    leading_time_cont: time_range leading_time_tail? -> leading_time_chain
                     | non_time_rule_entry -> leading_time_next_rule

    non_time_rule_entry: (_ON | _EVERY)? day_spec COLON? schedule_and_rest -> rule_with_schedule
                       | (_ON | _EVERY)? day_spec COLON? -> missing_schedule_rule
                       | TWENTY_FOUR_SEVEN (_ON | _EVERY) day_spec -> all_day_first_rule
                       | TWENTY_FOUR_SEVEN EVERY_DAY -> all_day_first_every_day
                       | TWENTY_FOUR_SEVEN rule_tail? -> rule_24_7
                       | ALL_DAY (_ON | _EVERY) day_spec -> all_day_first_rule
                       | ALL_DAY EVERY_DAY -> all_day_first_every_day
                       | ALL_DAY rule_tail? -> missing_days_all_day
                       | UNAVAILABLE (_ON | _EVERY) day_spec -> unavailable_first_rule
                       | UNAVAILABLE EVERY_DAY -> unavailable_first_rule
                       | UNAVAILABLE rule_tail? -> unavailable_rule

    day_spec: day_item (day_sep day_item)*
    day_item: _FROM? DAY RANGE_SEP DAY -> day_range
            | _BETWEEN DAY between_sep DAY -> day_range
            | DAY -> day_single
            | DAY_GROUP -> day_group
            | EVERY_DAY -> day_group
    // Non-inlined so Oxford commas like ", and" always reduce to a single child element.
    day_sep: COMMA (AND | AMP)? | AMP | AND | SLASH
    ?between_sep: AND | AMP | RANGE_SEP

    schedule_and_rest: ALL_DAY rule_tail? -> all_day_and_rest
                     | TWENTY_FOUR_SEVEN rule_tail? -> all_day_and_rest
                     | UNAVAILABLE rule_tail? -> unavailable_and_rest
                     | time_range time_or_rule_tail? -> time_ranges_and_rest

    rule_tail: range_list_sep rule_entry

    time_or_rule_tail: range_list_sep time_or_rule_cont
    time_or_rule_cont: time_range time_or_rule_tail? -> more_time_ranges
                     | non_time_rule_entry -> next_rule

    // Non-inlined so ", and" and ", &" keep items[1] aligned with the following rule or range.
    range_list_sep: COMMA (AND | AMP)? | AMP | AND

    // Leading "_" on prefixes hides them from transformer items so positional indices stay unchanged.
    time_range: (_FROM | _STARTING | _AT)? time_atom RANGE_SEP time_atom -> time_range
              | _BETWEEN time_atom between_sep time_atom -> time_range
              | (_FROM | _STARTING | _AT)? time_atom RANGE_SEP -> incomplete_time_range
              | (_FROM | _STARTING | _AT)? time_atom -> incomplete_time_range

    // Match "12 noon" / "12:00 midnight" in the grammar so day numbers aren't greedily consumed by lexing.
    time_atom: TIME_12H -> time_12h
             | TIME_COLON -> time_colon
             | TIME_BARE -> time_bare
             | TIME_WORD -> time_word
             | TIME_BARE TIME_WORD -> prefixed_time_word
             | TIME_COLON TIME_WORD -> prefixed_time_word

    TWENTY_FOUR_SEVEN.5: """
    + TWENTY_FOUR_SEVEN_PATTERN
    + r"""
    // Priority 6 keeps "every day", "everyday", and "daily" intact in time-first rules before _EVERY matches.
    EVERY_DAY.6: /(?<![A-Za-z0-9])(?:every[ \t]+day|everyday|daily)(?![A-Za-z0-9])/i
    // Priority 5 keeps remaining day groups matched as DAY_GROUP rather than splitting on _EVERY.
    DAY_GROUP.5: """
    + DAY_GROUP_PATTERN
    + r"""
    ALL_DAY.4: """
    + ALL_DAY_PATTERN
    + r"""
    UNAVAILABLE.4: """
    + UNAVAILABLE_PATTERN
    + r"""
    _FROM.4: """
    + FROM_PATTERN
    + r"""
    _BETWEEN.4: """
    + BETWEEN_PATTERN
    + r"""
    _STARTING.4: """
    + STARTING_PATTERN
    + r"""
    _ON.4: """
    + ON_PATTERN
    + r"""
    _EVERY.4: """
    + EVERY_PATTERN
    + r"""
    _AT.4: """
    + AT_PATTERN
    + r"""
    DAY.3: /(?<![A-Za-z0-9])(?:"""
    + DAY_PATTERN_ALTS
    + r""")(?![A-Za-z0-9])/i
    TIME_WORD.3: """
    + TIME_WORD_PATTERN
    + r"""
    TIME_12H.3: """
    + TIME_12H_PATTERN
    + r"""
    TIME_COLON.2: """
    + TIME_COLON_PATTERN
    + r"""
    TIME_BARE.1: /(?<![A-Za-z0-9])\d+(?![A-Za-z0-9:])/i
    RANGE_SEP.2: """
    + RANGE_SEP_PATTERN
    + r"""
    AND.2: """
    + AND_PATTERN
    + r"""
    COMMA: ","
    AMP: "&"
    SLASH: "/"
    COLON: ":"
    _DOT: "."

    %ignore /[ \t]+/
"""
)


@dataclass(frozen=True, slots=True)
class _ScheduleRule:
    days: tuple[int, ...]
    ranges: tuple[TimeRangeItem, ...] | Literal["all_day"]


@dataclass(frozen=True, slots=True)
class _UnavailableRule:
    token: str


@dataclass(frozen=True, slots=True)
class _MissingDaysRule:
    pass


@dataclass(frozen=True, slots=True)
class _MissingScheduleRule:
    pass


_MISSING_DAYS_RULE: Final[_MissingDaysRule] = _MissingDaysRule()
_MISSING_SCHEDULE_RULE: Final[_MissingScheduleRule] = _MissingScheduleRule()

_ParsedRule = _ScheduleRule | _UnavailableRule | _MissingDaysRule | _MissingScheduleRule


@dataclass(frozen=True, slots=True)
class _RangeChain:
    ranges: tuple[TimeRangeItem, ...]
    trailing_rules: tuple[_ParsedRule, ...]


@dataclass(frozen=True, slots=True)
class _ScheduleChain:
    ranges: tuple[TimeRangeItem, ...] | Literal["all_day"] | _UnavailableRule
    trailing_rules: tuple[_ParsedRule, ...]


@dataclass(frozen=True, slots=True)
class _LeadingTimeTail:
    ranges: tuple[TimeRangeItem, ...]
    days: tuple[int, ...] | None
    trailing_rules: tuple[_ParsedRule, ...]


def _normalize_day_group(*, text: str) -> tuple[Weekday, ...]:
    key = " ".join(text.strip().lower().split())
    return DAY_GROUP_MAP[key]


class _AvailabilityRuleTransformer(TimeAtomTransformerMixin, Transformer[Token, tuple[_ParsedRule, ...]]):
    """Reduces LALR schedule tokens inline into strongly typed internal rule nodes."""

    def leading_conj_rule(self, items: list[object]) -> tuple[_ParsedRule, ...]:
        # Drop the optional leading conjunction ("and"/"&") and return the parsed rules.
        rules = items[1]
        assert isinstance(rules, tuple)
        return rules

    def day_single(self, items: list[Token]) -> tuple[int, ...]:
        return (normalize_weekday_token(text=items[0].value),)

    def day_range(self, items: list[Token]) -> tuple[int, ...]:
        start_day = normalize_weekday_token(text=items[0].value)
        end_day = normalize_weekday_token(text=items[2].value)
        if start_day <= end_day:
            return tuple(range(start_day, end_day + 1))
        return tuple(range(start_day, DAYS_PER_WEEK)) + tuple(range(0, end_day + 1))

    def day_group(self, items: list[Token]) -> tuple[Weekday, ...]:
        return _normalize_day_group(text=items[0].value)

    def day_spec(self, items: list[object]) -> tuple[int, ...]:
        ordered_days: list[int] = []
        seen: set[int] = set()
        for item in items:
            if isinstance(item, tuple):
                for day in item:
                    if day not in seen:
                        seen.add(day)
                        ordered_days.append(day)
        return tuple(ordered_days)

    def rule_tail(self, items: list[object]) -> tuple[_ParsedRule, ...]:
        trailing = items[1]
        assert isinstance(trailing, tuple)
        return trailing

    def all_day_and_rest(self, items: list[object]) -> _ScheduleChain:
        trailing = items[1] if len(items) > 1 else ()
        assert isinstance(trailing, tuple)
        return _ScheduleChain(ranges="all_day", trailing_rules=trailing)

    def unavailable_and_rest(self, items: list[object]) -> _ScheduleChain:
        token = items[0]
        assert isinstance(token, Token)
        trailing = items[1] if len(items) > 1 else ()
        assert isinstance(trailing, tuple)
        return _ScheduleChain(
            ranges=_UnavailableRule(token=token.value.strip()),
            trailing_rules=trailing,
        )

    def next_rule(self, items: list[object]) -> _RangeChain:
        trailing = items[0]
        assert isinstance(trailing, tuple)
        return _RangeChain(ranges=(), trailing_rules=trailing)

    def more_time_ranges(self, items: list[object]) -> _RangeChain:
        first_range = items[0]
        assert isinstance(first_range, (TimeRange, IncompleteTimeRange))
        if len(items) == 1:
            return _RangeChain(ranges=(first_range,), trailing_rules=())
        tail = items[1]
        assert isinstance(tail, _RangeChain)
        return _RangeChain(ranges=(first_range, *tail.ranges), trailing_rules=tail.trailing_rules)

    def time_or_rule_tail(self, items: list[object]) -> _RangeChain:
        tail = items[1]
        assert isinstance(tail, _RangeChain)
        return tail

    def time_ranges_and_rest(self, items: list[object]) -> _ScheduleChain:
        first_range = items[0]
        assert isinstance(first_range, (TimeRange, IncompleteTimeRange))
        if len(items) == 1:
            return _ScheduleChain(ranges=(first_range,), trailing_rules=())
        tail = items[1]
        assert isinstance(tail, _RangeChain)
        return _ScheduleChain(ranges=(first_range, *tail.ranges), trailing_rules=tail.trailing_rules)

    def rule_with_schedule(self, items: list[object]) -> tuple[_ParsedRule, ...]:
        days = items[0]
        chain = items[-1]
        assert isinstance(days, tuple)
        assert isinstance(chain, _ScheduleChain)
        if isinstance(chain.ranges, _UnavailableRule):
            return (chain.ranges, *chain.trailing_rules)
        return (_ScheduleRule(days=days, ranges=chain.ranges), *chain.trailing_rules)

    def missing_schedule_rule(self, items: list[object]) -> tuple[_ParsedRule, ...]:
        del items
        return (_MISSING_SCHEDULE_RULE,)

    def rule_24_7(self, items: list[object]) -> tuple[_ParsedRule, ...]:
        trailing = items[1] if len(items) > 1 else ()
        assert isinstance(trailing, tuple)
        return (_ScheduleRule(days=ALL_WEEKDAYS, ranges="all_day"), *trailing)

    def missing_days_all_day(self, items: list[object]) -> tuple[_ParsedRule, ...]:
        trailing = items[1] if len(items) > 1 else ()
        assert isinstance(trailing, tuple)
        return (_MISSING_DAYS_RULE, *trailing)

    def all_day_first_rule(self, items: list[object]) -> tuple[_ParsedRule, ...]:
        days = items[1]
        assert isinstance(days, tuple)
        return (_ScheduleRule(days=days, ranges="all_day"),)

    def all_day_first_every_day(self, items: list[Token]) -> tuple[_ParsedRule, ...]:
        token = items[1]
        assert isinstance(token, Token)
        return (_ScheduleRule(days=_normalize_day_group(text=token.value), ranges="all_day"),)

    def unavailable_first_rule(self, items: list[object]) -> tuple[_ParsedRule, ...]:
        token = items[0]
        assert isinstance(token, Token)
        return (_UnavailableRule(token=token.value.strip()),)

    def time_first_days(self, items: list[object]) -> _LeadingTimeTail:
        days = items[0]
        assert isinstance(days, tuple)
        return _LeadingTimeTail(ranges=(), days=days, trailing_rules=())

    def time_first_every_day(self, items: list[Token]) -> _LeadingTimeTail:
        token = items[0]
        assert isinstance(token, Token)
        return _LeadingTimeTail(ranges=(), days=_normalize_day_group(text=token.value), trailing_rules=())

    def leading_time_more(self, items: list[object]) -> _LeadingTimeTail:
        tail = items[1]
        assert isinstance(tail, _LeadingTimeTail)
        return tail

    def leading_time_chain(self, items: list[object]) -> _LeadingTimeTail:
        first_range = items[0]
        assert isinstance(first_range, (TimeRange, IncompleteTimeRange))
        if len(items) == 1:
            return _LeadingTimeTail(ranges=(first_range,), days=None, trailing_rules=())
        tail = items[1]
        assert isinstance(tail, _LeadingTimeTail)
        return _LeadingTimeTail(
            ranges=(first_range, *tail.ranges),
            days=tail.days,
            trailing_rules=tail.trailing_rules,
        )

    def leading_time_next_rule(self, items: list[object]) -> _LeadingTimeTail:
        trailing = items[0]
        assert isinstance(trailing, tuple)
        return _LeadingTimeTail(ranges=(), days=None, trailing_rules=trailing)

    def leading_time_entry(self, items: list[object]) -> tuple[_ParsedRule, ...]:
        first_range = items[0]
        assert isinstance(first_range, (TimeRange, IncompleteTimeRange))
        if len(items) == 1:
            return (_MISSING_DAYS_RULE,)
        tail = items[1]
        assert isinstance(tail, _LeadingTimeTail)
        if tail.days is not None:
            return (_ScheduleRule(days=tail.days, ranges=(first_range, *tail.ranges)), *tail.trailing_rules)
        return (_MISSING_DAYS_RULE, *tail.trailing_rules)

    def unavailable_rule(self, items: list[object]) -> tuple[_ParsedRule, ...]:
        token = items[0]
        assert isinstance(token, Token)
        trailing = items[1] if len(items) > 1 else ()
        assert isinstance(trailing, tuple)
        return (_UnavailableRule(token=token.value.strip()), *trailing)


_AVAILABILITY_LARK_PARSER: Final[Lark] = Lark(
    AVAILABILITY_GRAMMAR,
    parser="lalr",
    start="rule",
    transformer=_AvailabilityRuleTransformer(),
)


def parse_availability_schedule(
    *,
    raw_text: str,
    max_length: int = MAX_SCHEDULE_INPUT_LENGTH,
    max_rules: int = MAX_SCHEDULE_RULES,
) -> tuple[LocalAvailabilityWindow, ...]:
    """Parses multiline/semicolon weekly schedule text into normalized local availability windows."""
    max_rules_int = require_positive_int(value=max_rules, name="max_rules")
    segments = prepare_schedule_segments(
        raw_text=raw_text,
        allow_empty=True,
        max_length=max_length,
    )
    if not segments:
        return ()

    issues: list[AvailabilityParseIssue] = []
    raw_windows: list[RawLocalWindow] = []
    total_rule_count = 0

    for segment in segments:
        try:
            # Lark's type stub returns ParseTree even when the inline transformer yields tuple[_ParsedRule, ...].
            parsed_rules = cast(tuple[_ParsedRule, ...], _AVAILABILITY_LARK_PARSER.parse(segment.text))
        except UnexpectedInput as err:
            total_rule_count += 1
            issues.append(
                AvailabilityParseIssue(
                    line_number=segment.line_number,
                    raw_line=segment.raw_line,
                    code=AvailabilityParseIssueCode.SYNTAX_ERROR,
                    token=extract_syntax_error_token(rule_text=segment.text, err=err),
                )
            )
            continue

        total_rule_count += len(parsed_rules)

        for parsed_rule in parsed_rules:
            if isinstance(parsed_rule, _MissingDaysRule):
                issues.append(
                    AvailabilityParseIssue(
                        line_number=segment.line_number,
                        raw_line=segment.raw_line,
                        code=AvailabilityParseIssueCode.MISSING_DAYS,
                    )
                )
                continue

            if isinstance(parsed_rule, _MissingScheduleRule):
                issues.append(
                    AvailabilityParseIssue(
                        line_number=segment.line_number,
                        raw_line=segment.raw_line,
                        code=AvailabilityParseIssueCode.MISSING_SCHEDULE,
                    )
                )
                continue

            if isinstance(parsed_rule, _UnavailableRule):
                issues.append(
                    AvailabilityParseIssue(
                        line_number=segment.line_number,
                        raw_line=segment.raw_line,
                        code=AvailabilityParseIssueCode.UNAVAILABLE_KEYWORD_NOT_SUPPORTED,
                        token=parsed_rule.token,
                    )
                )
                continue

            if parsed_rule.ranges == "all_day":
                for day in parsed_rule.days:
                    raw_windows.append(RawLocalWindow(day_of_week=day, start_minute=0, end_minute=MINUTES_PER_DAY))
                continue

            resolved_ranges: list[MinuteRange] = []
            for range_node in parsed_rule.ranges:
                outcome = resolve_time_range(
                    node=range_node,
                    line_number=segment.line_number,
                    raw_line=segment.raw_line,
                )
                if isinstance(outcome, AvailabilityParseIssue):
                    issues.append(outcome)
                else:
                    resolved_ranges.append(outcome)

            for start_min, end_min in resolved_ranges:
                for day in parsed_rule.days:
                    raw_windows.append(RawLocalWindow(day_of_week=day, start_minute=start_min, end_minute=end_min))

    if total_rule_count > max_rules_int:
        raise AvailabilityError.too_many_rules(max_rules=max_rules_int, actual_count=total_rule_count)

    if issues:
        raise AvailabilityError.invalid_schedule(issues=issues)

    return normalize_local_windows(raw_windows=raw_windows)


def format_day_group_label(*, days: Sequence[int]) -> str:
    """Compresses sorted weekday indices (`0..6`) into compact labels like `Mon-Fri` or `Mon-Wed, Fri`."""
    if not days:
        raise ValueError("days must contain at least one weekday index")
    unique_sorted = sorted({validate_weekday_index(day=day, name="day") for day in days})

    runs: list[tuple[int, int]] = []
    run_start = unique_sorted[0]
    run_end = unique_sorted[0]
    for day in unique_sorted[1:]:
        if day == run_end + 1:
            run_end = day
        else:
            runs.append((run_start, run_end))
            run_start = day
            run_end = day
    runs.append((run_start, run_end))

    parts: list[str] = []
    for start, end in runs:
        if start == end:
            parts.append(WEEKDAY_ABBREVS[start])
        else:
            parts.append(f"{WEEKDAY_ABBREVS[start]}-{WEEKDAY_ABBREVS[end]}")
    return ", ".join(parts)


def format_schedule_for_editor(*, windows: Sequence[LocalAvailabilityWindow]) -> str:
    """Serializes canonical local windows into compact lossless Quick-Edit text grouped by identical days."""
    groups = group_identical_schedule_days(windows=windows)
    if not groups:
        return ""

    lines: list[str] = []
    for group in groups:
        day_label = format_day_group_label(days=group.days)
        if group.ranges == ((0, MINUTES_PER_DAY),):
            ranges_text = "all day"
        else:
            ranges_text = ", ".join(
                f"{format_minute_12h(minute=start)} - {format_minute_12h(minute=end)}" for start, end in group.ranges
            )
        lines.append(f"{day_label} {ranges_text}")
    return "\n".join(lines)
