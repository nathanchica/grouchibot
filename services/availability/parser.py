import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final, Literal

from lark import Lark, Token, Transformer, UnexpectedInput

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
    AVAILABILITY_SLOT_MINUTES,
    DAYS_PER_WEEK,
    MAX_SCHEDULE_INPUT_LENGTH,
    MAX_SCHEDULE_RULES,
    MINUTES_PER_DAY,
    NOON_MINUTE,
    WEEKDAY_ABBREVS,
    WEEKDAYS,
    WEEKEND_DAYS,
    LocalAvailabilityWindow,
    MinuteRange,
    RawLocalWindow,
    Weekday,
    require_plain_int,
    validate_weekday_index,
)
from utils.text import strip_unsafe_chars

Meridiem = Literal["am", "pm"]

_DAY_ALIAS_MAP: Final[dict[str, Weekday]] = {
    "mo": Weekday.MON,
    "mon": Weekday.MON,
    "monday": Weekday.MON,
    "mondays": Weekday.MON,
    "tu": Weekday.TUE,
    "tue": Weekday.TUE,
    "tues": Weekday.TUE,
    "tuesday": Weekday.TUE,
    "tuesdays": Weekday.TUE,
    "we": Weekday.WED,
    "wed": Weekday.WED,
    "weds": Weekday.WED,
    "wednesday": Weekday.WED,
    "wednesdays": Weekday.WED,
    "th": Weekday.THU,
    "thu": Weekday.THU,
    "thur": Weekday.THU,
    "thurs": Weekday.THU,
    "thursday": Weekday.THU,
    "thursdays": Weekday.THU,
    "fr": Weekday.FRI,
    "fri": Weekday.FRI,
    "friday": Weekday.FRI,
    "fridays": Weekday.FRI,
    "sa": Weekday.SAT,
    "sat": Weekday.SAT,
    "saturday": Weekday.SAT,
    "saturdays": Weekday.SAT,
    "su": Weekday.SUN,
    "sun": Weekday.SUN,
    "sunday": Weekday.SUN,
    "sundays": Weekday.SUN,
}

_DAY_GROUP_MAP: Final[dict[str, tuple[Weekday, ...]]] = {
    "weekday": WEEKDAYS,
    "weekdays": WEEKDAYS,
    "weekend": WEEKEND_DAYS,
    "weekends": WEEKEND_DAYS,
    "daily": ALL_WEEKDAYS,
    "everyday": ALL_WEEKDAYS,
    "every day": ALL_WEEKDAYS,
    "all": ALL_WEEKDAYS,
    "all week": ALL_WEEKDAYS,
    "all days": ALL_WEEKDAYS,
}

_DAY_PATTERN_ALTS: Final[str] = "|".join(
    alias if alias.endswith(("day", "days")) else rf"{alias}\.?"
    for alias in sorted(_DAY_ALIAS_MAP, key=len, reverse=True)
)

AVAILABILITY_GRAMMAR: Final[str] = (
    r"""
    rule: rule_entry

    rule_entry: non_time_rule_entry
              | time_range time_or_rule_tail? -> missing_days_time_ranges

    non_time_rule_entry: day_spec COLON? schedule_and_rest -> rule_with_schedule
                       | day_spec COLON? -> missing_schedule_rule
                       | TWENTY_FOUR_SEVEN rule_tail? -> rule_24_7
                       | ALL_DAY rule_tail? -> missing_days_all_day
                       | UNAVAILABLE rule_tail? -> unavailable_rule

    day_spec: day_item (day_sep day_item)*
    day_item: DAY RANGE_SEP DAY -> day_range
            | DAY -> day_single
            | DAY_GROUP -> day_group
    day_sep: COMMA | AMP | AND | SLASH

    schedule_and_rest: ALL_DAY rule_tail? -> all_day_and_rest
                     | TWENTY_FOUR_SEVEN rule_tail? -> all_day_and_rest
                     | UNAVAILABLE rule_tail? -> unavailable_and_rest
                     | time_range time_or_rule_tail? -> time_ranges_and_rest

    rule_tail: range_list_sep rule_entry

    time_or_rule_tail: range_list_sep time_or_rule_cont
    time_or_rule_cont: time_range time_or_rule_tail? -> more_time_ranges
                     | non_time_rule_entry -> next_rule

    range_list_sep: COMMA | AMP | AND

    time_range: time_atom RANGE_SEP time_atom -> time_range
              | time_atom RANGE_SEP -> incomplete_time_range
              | time_atom -> incomplete_time_range

    time_atom: TIME_12H -> time_12h
             | TIME_COLON -> time_colon
             | TIME_BARE -> time_bare
             | TIME_WORD -> time_word

    TWENTY_FOUR_SEVEN.5: /(?<![A-Za-z0-9])24[ \t]*\/[ \t]*7(?![A-Za-z0-9])/i
    ALL_DAY.4: /(?<![A-Za-z0-9])(?:all[ \t]+day|allday|any[ \t]*time|24[ \t]*(?:hrs?|hours?|h))(?![A-Za-z0-9])/i
    UNAVAILABLE.4: /(?<![A-Za-z0-9])(?:unavailable|off|none|busy|closed)(?![A-Za-z0-9])/i
    DAY_GROUP.4: /(?<![A-Za-z0-9])(?:weekdays?|weekends?|every[ \t]+day|everyday|daily"""
    r"""|all[ \t]+week|all[ \t]+days|all(?![ \t]+day(?![A-Za-z0-9])))(?![A-Za-z0-9])/i
    DAY.3: /(?<![A-Za-z0-9])(?:""" + _DAY_PATTERN_ALTS + r""")(?![A-Za-z0-9])/i
    TIME_WORD.3: /(?<![A-Za-z0-9])(?:noon|midnight)(?![A-Za-z0-9])/i
    TIME_12H.3: /(?<![A-Za-z0-9])\d+(?::\d{2})?[ \t]*(?:a\.m\.|p\.m\.|am|pm|a|p)(?![A-Za-z0-9.])/i
    TIME_COLON.2: /(?<![A-Za-z0-9])\d+:\d{2}(?![A-Za-z0-9])/i
    TIME_BARE.1: /(?<![A-Za-z0-9])\d+(?![A-Za-z0-9:])/i
    RANGE_SEP.2: /[-\u2010\u2011\u2012\u2013\u2014\u2015\u2212\uff0d~]"""
    r"""|(?<![A-Za-z0-9])(?:through|thru|to)(?![A-Za-z0-9])/i
    AND.2: /(?<![A-Za-z0-9])and(?![A-Za-z0-9])/i
    COMMA: ","
    AMP: "&"
    SLASH: "/"
    COLON: ":"

    %ignore /[ \t]+/
"""
)

_TIME_12H_RE: Final[re.Pattern[str]] = re.compile(
    r"^(\d+)(?::(\d{2}))?[ \t]*(a\.m\.|p\.m\.|am|pm|a|p)$",
    re.IGNORECASE,
)
_TIME_COLON_RE: Final[re.Pattern[str]] = re.compile(r"^(\d+):(\d{2})$")


@dataclass(frozen=True, slots=True)
class _RuleSegment:
    line_number: int
    raw_line: str
    text: str


@dataclass(frozen=True, slots=True)
class _Time12h:
    raw: str
    hour: int
    minute: int
    meridiem: Meridiem
    hour_digits: int


@dataclass(frozen=True, slots=True)
class _TimeColon:
    raw: str
    hour: int
    minute: int
    has_leading_zero: bool
    hour_digits: int


@dataclass(frozen=True, slots=True)
class _TimeBare:
    raw: str
    hour: int
    has_leading_zero: bool
    hour_digits: int


@dataclass(frozen=True, slots=True)
class _TimeWord:
    raw: str
    minute_of_day: int


_TimeAtom = _Time12h | _TimeColon | _TimeBare | _TimeWord


@dataclass(frozen=True, slots=True)
class _TimeRange:
    start: _TimeAtom
    end: _TimeAtom


@dataclass(frozen=True, slots=True)
class _IncompleteTimeRange:
    atom: _TimeAtom


_TimeRangeItem = _TimeRange | _IncompleteTimeRange


@dataclass(frozen=True, slots=True)
class _ScheduleRule:
    days: tuple[int, ...]
    ranges: tuple[_TimeRangeItem, ...] | Literal["all_day"]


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
    ranges: tuple[_TimeRangeItem, ...]
    trailing_rules: tuple[_ParsedRule, ...]


@dataclass(frozen=True, slots=True)
class _ScheduleChain:
    ranges: tuple[_TimeRangeItem, ...] | Literal["all_day"] | _UnavailableRule
    trailing_rules: tuple[_ParsedRule, ...]


def _clean_schedule_text(*, raw_text: str) -> str:
    cleaned = strip_unsafe_chars(text=raw_text).replace("\r\n", "\n").replace("\r", "\n")
    normalized_chars: list[str] = []
    for ch in cleaned:
        # strip_unsafe_chars preserves U+200D (ZWJ) for composite emojis; drop it for schedule text.
        if ch == "\u200d":
            continue
        if unicodedata.category(ch) == "Zs":
            normalized_chars.append(" ")
        else:
            normalized_chars.append(ch)
    return "".join(normalized_chars)


def _normalize_day_token(*, text: str) -> int:
    key = text.strip().rstrip(".").lower()
    return _DAY_ALIAS_MAP[key]


def _normalize_day_group(*, text: str) -> tuple[Weekday, ...]:
    key = " ".join(text.strip().lower().split())
    return _DAY_GROUP_MAP[key]


class _AvailabilityRuleTransformer(Transformer[Token, tuple[_ParsedRule, ...]]):
    """Reduces LALR schedule tokens inline into strongly typed internal rule nodes."""

    def rule(self, items: list[object]) -> tuple[_ParsedRule, ...]:
        rules = items[0]
        assert isinstance(rules, tuple)
        return rules

    def rule_entry(self, items: list[object]) -> tuple[_ParsedRule, ...]:
        rules = items[0]
        assert isinstance(rules, tuple)
        return rules

    def non_time_rule_entry(self, items: list[object]) -> tuple[_ParsedRule, ...]:
        rules = items[0]
        assert isinstance(rules, tuple)
        return rules

    def day_single(self, items: list[Token]) -> tuple[int, ...]:
        return (_normalize_day_token(text=items[0].value),)

    def day_range(self, items: list[Token]) -> tuple[int, ...]:
        start_day = _normalize_day_token(text=items[0].value)
        end_day = _normalize_day_token(text=items[2].value)
        if start_day <= end_day:
            return tuple(range(start_day, end_day + 1))
        return tuple(range(start_day, DAYS_PER_WEEK)) + tuple(range(0, end_day + 1))

    def day_group(self, items: list[Token]) -> tuple[Weekday, ...]:
        return _normalize_day_group(text=items[0].value)

    def day_sep(self, items: list[Token]) -> Token:
        return items[0]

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

    def time_12h(self, items: list[Token]) -> _Time12h:
        raw = items[0].value.strip()
        match = _TIME_12H_RE.match(raw)
        if match is None:  # pragma: no cover - guaranteed by TIME_12H terminal regex
            raise ValueError(f"Unexpected TIME_12H token: {raw!r}")
        hour_str = match.group(1)
        hour = int(hour_str)
        minute = int(match.group(2)) if match.group(2) is not None else 0
        meridiem_raw = match.group(3).lower().replace(".", "")
        meridiem: Meridiem = "am" if meridiem_raw.startswith("a") else "pm"
        return _Time12h(
            raw=raw,
            hour=hour,
            minute=minute,
            meridiem=meridiem,
            hour_digits=len(hour_str),
        )

    def time_colon(self, items: list[Token]) -> _TimeColon:
        raw = items[0].value.strip()
        match = _TIME_COLON_RE.match(raw)
        if match is None:  # pragma: no cover - guaranteed by TIME_COLON terminal regex
            raise ValueError(f"Unexpected TIME_COLON token: {raw!r}")
        hour_str = match.group(1)
        hour_digits = len(hour_str)
        return _TimeColon(
            raw=raw,
            hour=int(hour_str),
            minute=int(match.group(2)),
            has_leading_zero=hour_digits >= 2 and hour_str.startswith("0"),
            hour_digits=hour_digits,
        )

    def time_bare(self, items: list[Token]) -> _TimeBare:
        raw = items[0].value.strip()
        hour_digits = len(raw)
        return _TimeBare(
            raw=raw,
            hour=int(raw),
            has_leading_zero=hour_digits >= 2 and raw.startswith("0"),
            hour_digits=hour_digits,
        )

    def time_word(self, items: list[Token]) -> _TimeWord:
        raw = items[0].value.strip()
        minute = NOON_MINUTE if raw.lower() == "noon" else 0
        return _TimeWord(raw=raw, minute_of_day=minute)

    def range_list_sep(self, items: list[Token]) -> Token:
        return items[0]

    def time_range(self, items: list[object]) -> _TimeRange:
        start = items[0]
        end = items[2]
        assert isinstance(start, (_Time12h, _TimeColon, _TimeBare, _TimeWord))
        assert isinstance(end, (_Time12h, _TimeColon, _TimeBare, _TimeWord))
        return _TimeRange(start=start, end=end)

    def incomplete_time_range(self, items: list[object]) -> _IncompleteTimeRange:
        atom = items[0]
        assert isinstance(atom, (_Time12h, _TimeColon, _TimeBare, _TimeWord))
        return _IncompleteTimeRange(atom=atom)

    def next_rule(self, items: list[object]) -> _RangeChain:
        trailing = items[0]
        assert isinstance(trailing, tuple)
        return _RangeChain(ranges=(), trailing_rules=trailing)

    def more_time_ranges(self, items: list[object]) -> _RangeChain:
        first_range = items[0]
        assert isinstance(first_range, (_TimeRange, _IncompleteTimeRange))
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
        assert isinstance(first_range, (_TimeRange, _IncompleteTimeRange))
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

    def missing_days_time_ranges(self, items: list[object]) -> tuple[_ParsedRule, ...]:
        if len(items) == 1:
            return (_MISSING_DAYS_RULE,)
        tail = items[1]
        assert isinstance(tail, _RangeChain)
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


def _12h_to_minutes(*, hour: int, minute: int, meridiem: Meridiem) -> int:
    hour_mod = 0 if hour == 12 else hour
    base = 0 if meridiem == "am" else NOON_MINUTE
    return base + hour_mod * 60 + minute


def _format_suggested_start(*, atom: _TimeColon | _TimeBare, meridiem: Meridiem) -> str:
    if isinstance(atom, _TimeBare):
        return f"{atom.hour}{meridiem}"
    return f"{atom.hour}:{atom.minute:02d}{meridiem}"


def _validate_atom_syntax(
    *,
    atom: _TimeAtom,
    is_start: bool,
    line_number: int,
    raw_line: str,
) -> AvailabilityParseIssue | None:
    if isinstance(atom, _TimeWord):
        return None

    if isinstance(atom, _Time12h):
        if atom.hour_digits > 2 or not (1 <= atom.hour <= 12) or not (0 <= atom.minute <= 59):
            return AvailabilityParseIssue(
                line_number=line_number,
                raw_line=raw_line,
                code=AvailabilityParseIssueCode.INVALID_TIME_VALUE,
                token=atom.raw,
            )
        if atom.minute % AVAILABILITY_SLOT_MINUTES != 0:
            return AvailabilityParseIssue(
                line_number=line_number,
                raw_line=raw_line,
                code=AvailabilityParseIssueCode.INVALID_GRANULARITY,
                token=atom.raw,
            )
        return None

    if isinstance(atom, _TimeColon):
        if atom.hour_digits > 2:
            return AvailabilityParseIssue(
                line_number=line_number,
                raw_line=raw_line,
                code=AvailabilityParseIssueCode.INVALID_TIME_VALUE,
                token=atom.raw,
            )
        if atom.hour == 24 and atom.minute == 0:
            if is_start:
                return AvailabilityParseIssue(
                    line_number=line_number,
                    raw_line=raw_line,
                    code=AvailabilityParseIssueCode.INVALID_START_2400,
                    token=atom.raw,
                )
            return None
        if atom.hour > 23 or atom.minute > 59:
            return AvailabilityParseIssue(
                line_number=line_number,
                raw_line=raw_line,
                code=AvailabilityParseIssueCode.INVALID_TIME_VALUE,
                token=atom.raw,
            )
        if atom.minute % AVAILABILITY_SLOT_MINUTES != 0:
            return AvailabilityParseIssue(
                line_number=line_number,
                raw_line=raw_line,
                code=AvailabilityParseIssueCode.INVALID_GRANULARITY,
                token=atom.raw,
            )
        return None

    # _TimeBare
    if atom.hour_digits > 2 or atom.hour > 24:
        return AvailabilityParseIssue(
            line_number=line_number,
            raw_line=raw_line,
            code=AvailabilityParseIssueCode.INVALID_TIME_VALUE,
            token=atom.raw,
        )
    return None


def _can_inherit_meridiem(*, start: _TimeAtom, end: _TimeAtom) -> bool:
    if not isinstance(end, _Time12h):
        return False
    return isinstance(start, (_TimeBare, _TimeColon)) and 1 <= start.hour <= 12 and not start.has_leading_zero


def _resolve_time_range(
    *,
    node: _TimeRangeItem,
    line_number: int,
    raw_line: str,
) -> MinuteRange | AvailabilityParseIssue:
    if isinstance(node, _IncompleteTimeRange):
        return AvailabilityParseIssue(
            line_number=line_number,
            raw_line=raw_line,
            code=AvailabilityParseIssueCode.INCOMPLETE_TIME_RANGE,
            token=node.atom.raw,
        )

    start_issue = _validate_atom_syntax(
        atom=node.start,
        is_start=True,
        line_number=line_number,
        raw_line=raw_line,
    )
    if start_issue is not None:
        return start_issue

    end_issue = _validate_atom_syntax(
        atom=node.end,
        is_start=False,
        line_number=line_number,
        raw_line=raw_line,
    )
    if end_issue is not None:
        return end_issue

    start = node.start
    end = node.end

    if _can_inherit_meridiem(start=start, end=end):
        assert isinstance(end, _Time12h)
        assert isinstance(start, (_TimeBare, _TimeColon))
        start_minute_part = 0 if isinstance(start, _TimeBare) else start.minute
        start_min = _12h_to_minutes(hour=start.hour, minute=start_minute_part, meridiem=end.meridiem)
        end_min = _12h_to_minutes(hour=end.hour, minute=end.minute, meridiem=end.meridiem)
        if start_min < end_min:
            return (start_min, end_min)

        if start_min == 0 and end_min == 0:
            suggested_range: str | None = None
        else:
            opposite: Meridiem = "pm" if end.meridiem == "am" else "am"
            suggested_start = _format_suggested_start(atom=start, meridiem=opposite)
            suggested_range = f"{suggested_start}-{end.raw}"

        return AvailabilityParseIssue(
            line_number=line_number,
            raw_line=raw_line,
            code=AvailabilityParseIssueCode.AMBIGUOUS_MERIDIEM_RANGE,
            start_token=start.raw,
            end_token=end.raw,
            suggested_range=suggested_range,
        )

    if isinstance(start, _TimeBare):
        return AvailabilityParseIssue(
            line_number=line_number,
            raw_line=raw_line,
            code=AvailabilityParseIssueCode.MISSING_MERIDIEM,
            token=start.raw,
        )
    if isinstance(end, _TimeBare):
        return AvailabilityParseIssue(
            line_number=line_number,
            raw_line=raw_line,
            code=AvailabilityParseIssueCode.MISSING_MERIDIEM,
            token=end.raw,
        )

    start_min = _atom_to_minutes(atom=start)
    end_min = _atom_to_minutes(atom=end)

    if start_min == 0 and end_min in {0, MINUTES_PER_DAY}:
        return (0, MINUTES_PER_DAY)

    if start_min == end_min:
        return AvailabilityParseIssue(
            line_number=line_number,
            raw_line=raw_line,
            code=AvailabilityParseIssueCode.ZERO_LENGTH_RANGE,
            start_token=start.raw,
            end_token=end.raw,
        )

    return (start_min, end_min)


def _atom_to_minutes(*, atom: _Time12h | _TimeColon | _TimeWord) -> int:
    if isinstance(atom, _TimeWord):
        return atom.minute_of_day
    if isinstance(atom, _Time12h):
        return _12h_to_minutes(hour=atom.hour, minute=atom.minute, meridiem=atom.meridiem)
    return atom.hour * 60 + atom.minute


def _extract_syntax_error_token(*, rule_text: str, err: UnexpectedInput) -> str | None:
    token = getattr(err, "token", None)
    if isinstance(token, Token) and token.type != "$END" and token.value.strip():
        return token.value.strip()

    column = getattr(err, "column", None)
    if isinstance(column, int) and column >= 1:
        idx = min(column - 1, max(len(rule_text) - 1, 0))
        tail = rule_text[idx:].strip()
        if tail:
            return tail.split(maxsplit=1)[0]
    return rule_text.strip() or None


def _extract_rule_segments(
    *,
    cleaned_text: str,
) -> tuple[list[_RuleSegment], tuple[int, str] | None]:
    segments: list[_RuleSegment] = []
    first_nonempty_line: tuple[int, str] | None = None

    for line_number, physical_line in enumerate(cleaned_text.split("\n"), start=1):
        stripped_line = physical_line.strip()
        if not stripped_line:
            continue
        if first_nonempty_line is None:
            first_nonempty_line = (line_number, stripped_line)
        for piece in physical_line.split(";"):
            rule_text = piece.rstrip(" \t,").strip()
            if rule_text:
                segments.append(_RuleSegment(line_number=line_number, raw_line=stripped_line, text=rule_text))

    return segments, first_nonempty_line


def parse_availability_schedule(
    *,
    raw_text: str,
    max_length: int = MAX_SCHEDULE_INPUT_LENGTH,
    max_rules: int = MAX_SCHEDULE_RULES,
) -> tuple[LocalAvailabilityWindow, ...]:
    """Parses multiline/semicolon weekly schedule text into normalized local availability windows."""
    if max_length <= 0:
        raise ValueError(f"max_length must be positive, got {max_length}")
    if max_rules <= 0:
        raise ValueError(f"max_rules must be positive, got {max_rules}")

    if len(raw_text) > max_length:
        raise AvailabilityError.input_too_long(max_length=max_length, actual_length=len(raw_text))

    cleaned = _clean_schedule_text(raw_text=raw_text)
    if not cleaned.strip():
        return ()

    segments, first_nonempty_line = _extract_rule_segments(cleaned_text=cleaned)
    if not segments:
        assert first_nonempty_line is not None
        line_num, line_raw = first_nonempty_line
        raise AvailabilityError.invalid_schedule(
            issues=(
                AvailabilityParseIssue(
                    line_number=line_num,
                    raw_line=line_raw,
                    code=AvailabilityParseIssueCode.EMPTY_RULE,
                ),
            )
        )

    issues: list[AvailabilityParseIssue] = []
    raw_windows: list[RawLocalWindow] = []
    total_rule_count = 0

    for segment in segments:
        try:
            parsed_rules: tuple[_ParsedRule, ...] = _AVAILABILITY_LARK_PARSER.parse(segment.text)  # type: ignore[assignment]
        except UnexpectedInput as err:
            total_rule_count += 1
            issues.append(
                AvailabilityParseIssue(
                    line_number=segment.line_number,
                    raw_line=segment.raw_line,
                    code=AvailabilityParseIssueCode.SYNTAX_ERROR,
                    token=_extract_syntax_error_token(rule_text=segment.text, err=err),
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
                outcome = _resolve_time_range(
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

    if total_rule_count > max_rules:
        raise AvailabilityError.too_many_rules(max_rules=max_rules, actual_count=total_rule_count)

    if issues:
        raise AvailabilityError.invalid_schedule(issues=issues)

    return normalize_local_windows(raw_windows=raw_windows)


def format_minute_12h(*, minute: int) -> str:
    """Formats a minute-of-day integer (`0..1440`) as `H:MM AM/PM` (`0` and `1440` -> `12:00 AM`)."""
    minute_int = require_plain_int(value=minute, name="minute")
    if not (0 <= minute_int <= MINUTES_PER_DAY):
        raise ValueError(f"minute must be in 0..{MINUTES_PER_DAY}, got {minute_int!r}")
    if minute_int in {0, MINUTES_PER_DAY}:
        return "12:00 AM"
    hour24, rem = divmod(minute_int, 60)
    ampm = "AM" if hour24 < 12 else "PM"
    hour12 = hour24 % 12 or 12
    return f"{hour12}:{rem:02d} {ampm}"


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
