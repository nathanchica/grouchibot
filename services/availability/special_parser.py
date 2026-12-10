import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from enum import StrEnum
from typing import Final, Literal

from lark import Lark, Token, Transformer, UnexpectedInput

from services.availability._date_parsing import (
    DATE_ENDPOINT_TYPES,
    MONTH_PATTERN_ALTS,
    RELATIVE_DAY_OFFSETS,
    WEEKDAY_COMMA_FOLLOW_ALTS,
    DateItemNode,
    DateRangeNode,
    DateResolutionContext,
    DateSingleNode,
    DayPart,
    IsoDateEndpoint,
    MonthDateEndpoint,
    RejectedDateEndpoint,
    RelativeDayEndpoint,
    ShorthandDayNode,
    YearPart,
    format_month_day,
    normalize_month_token,
    parse_day_number,
    resolve_date_items,
)
from services.availability._time_parsing import (
    ALL_DAY_PATTERN,
    AND_PATTERN,
    DAY_ALIAS_MAP,
    DAY_GROUP_MAP,
    DAY_GROUP_PATTERN,
    DAY_PATTERN_ALTS,
    RANGE_SEP_PATTERN,
    TIME_12H_PATTERN,
    TIME_ATOM_TYPES,
    TIME_COLON_PATTERN,
    TIME_WORD_PATTERN,
    TWENTY_FOUR_SEVEN_PATTERN,
    UNAVAILABLE_PATTERN,
    IncompleteTimeRange,
    TimeAtom,
    TimeAtomTransformerMixin,
    TimeRange,
    TimeRangeItem,
    extract_syntax_error_token,
    finalize_minute_range,
    format_minute_12h,
    normalize_weekday_token,
    prepare_schedule_segments,
    resolve_time_atom_to_minutes,
    resolve_time_range,
)
from services.availability.errors import (
    AvailabilityError,
    AvailabilityParseIssue,
    AvailabilityParseIssueCode,
)
from services.availability.intervals import (
    OverrideSpanExceedsDayError,
    group_consecutive_overrides,
    normalize_override_windows,
)
from services.availability.types import (
    AVAILABILITY_OVERRIDE_MAX_HORIZON_DAYS,
    AVAILABILITY_SLOT_MINUTES,
    MAX_SCHEDULE_INPUT_LENGTH,
    MAX_SCHEDULE_RULES,
    MAX_SPECIAL_DATE_RANGE_DAYS,
    MAX_SPONTANEOUS_DURATION_SECONDS,
    MIN_SPONTANEOUS_DURATION_SECONDS,
    MINUTES_PER_DAY,
    USER_MAX_AVAILABILITY_OVERRIDES,
    AvailabilityOverride,
    AvailabilityOverrideMode,
    OverrideAvailabilityWindow,
    RawOverrideWindow,
    require_non_negative_int,
    require_plain_date,
    require_positive_int,
    validate_override_window_bounds,
)
from utils.duration import DurationErrorCode, InvalidDurationError, parse_duration

_DURATION_PAYLOAD_TAIL: Final[str] = (
    r"[ \t]+[^ \t,&;\n][^,&;\n]*?(?=[ \t]*(?:[,&]|(?<![A-Za-z0-9])and(?![A-Za-z0-9])|$))"
)

SPECIAL_AVAILABILITY_GRAMMAR: Final[str] = (
    r"""
    ?rule: rule_entry

    ?rule_entry: non_time_rule_entry
               | time_range time_or_rule_tail? -> missing_dates_time_ranges

    non_time_rule_entry: date_spec COLON? schedule_and_rest -> rule_with_schedule
                       | date_spec COLON? -> missing_schedule_rule
                       | mode_prefix? spontaneous_rule rule_tail? -> spontaneous_entry
                       | mode_prefix? all_day_kw rule_tail? -> missing_dates_all_day
                       | mode_prefix? UNAVAILABLE rule_tail? -> missing_dates_unavailable
                       | mode_prefix time_range time_or_rule_tail? -> missing_dates_time_ranges

    date_spec: date_item (list_sep date_follow_item)*

    ?date_item: date_endpoint RANGE_SEP date_range_end -> date_range
              | date_endpoint -> date_single

    ?date_follow_item: date_item
                     | day_num RANGE_SEP shorthand_range_end -> shorthand_date_range
                     | day_num -> shorthand_date_single

    ?date_range_end: date_endpoint
                   | shorthand_range_end

    shorthand_range_end: day_num year_opt -> shorthand_end

    ?date_endpoint: month_first_date
                  | day_first_date
                  | ISO_DATE -> iso_date
                  | REL_DAY -> rel_day
                  | NUMERIC_DATE -> numeric_date
                  | DAY_GROUP -> bare_weekday
                  | WEEKDAY_COMMA month_first_date -> wd_prefixed_date
                  | WEEKDAY_COMMA day_first_date -> wd_prefixed_date
                  | WEEKDAY_COMMA ISO_DATE -> wd_prefixed_iso
                  | WEEKDAY month_first_date -> wd_prefixed_date
                  | WEEKDAY ISO_DATE -> wd_prefixed_iso
                  | WEEKDAY DAY_ORD MONTH year_opt -> wd_prefixed_ord_day_first
                  | WEEKDAY -> bare_weekday

    month_first_date: MONTH day_num year_opt -> month_first
    day_first_date: day_num MONTH year_opt -> day_first
    year_opt: YEAR? -> opt_year
            | COMMA_YEAR -> comma_year

    day_num: INT | DAY_ORD

    ?spontaneous_rule: NOW FOR_DURATION -> now_for_duration
                     | NOW FOR_BARE -> now_for_empty
                     | NOW now_range_sep time_atom -> now_until_time
                     | NOW now_range_sep -> now_incomplete_range
                     | NOW -> now_missing_schedule
                     | FOR_DURATION -> for_duration
                     | FOR_BARE -> empty_duration
                     | NEXT_DURATION -> next_duration
                     | NEXT_BARE -> empty_duration

    ?now_range_sep: RANGE_SEP | UNTIL

    ?all_day_kw: ALL_DAY | TWENTY_FOUR_SEVEN

    ?mode_prefix: MODE_ADD -> mode_add
                | MODE_REPLACE -> mode_replace

    ?schedule_and_rest: mode_prefix? all_day_kw rule_tail? -> all_day_and_rest
                      | mode_prefix? UNAVAILABLE rule_tail? -> unavailable_and_rest
                      | mode_prefix? time_range time_or_rule_tail? -> time_ranges_and_rest

    rule_tail: list_sep rule_entry

    time_or_rule_tail: list_sep time_or_rule_cont
    time_or_rule_cont: time_range time_or_rule_tail? -> more_time_ranges
                     | non_time_rule_entry -> next_rule

    ?list_sep: COMMA | AMP | AND

    time_range: time_atom RANGE_SEP time_atom -> time_range
              | time_atom RANGE_SEP -> incomplete_time_range
              | time_atom FOR_DURATION -> time_for_duration
              | time_atom FOR_BARE -> time_for_empty
              | time_atom -> incomplete_time_range

    time_atom: TIME_12H -> time_12h
             | TIME_COLON -> time_colon
             | INT -> time_bare
             | TIME_WORD -> time_word

    TWENTY_FOUR_SEVEN.7: """
    + TWENTY_FOUR_SEVEN_PATTERN
    + r"""
    ISO_DATE.6: /(?<![A-Za-z0-9])\d{4}-\d{1,2}-\d{1,2}(?![A-Za-z0-9])/
    NUMERIC_DATE.6: /(?<![A-Za-z0-9])(?:\d{1,4}\/\d{1,2}(?:\/\d{1,4})?|\d{1,2}-\d{1,2}-\d{2,4})(?![A-Za-z0-9])/
    COMMA_YEAR.6: /,[ \t]*\d{4}(?![A-Za-z0-9\/]|:\d|-\d{1,2}-\d{1,2}(?![A-Za-z0-9]))/
    FOR_DURATION.5: /(?<![A-Za-z0-9])for"""
    + _DURATION_PAYLOAD_TAIL
    + r"""/i
    NEXT_DURATION.5: /(?<![A-Za-z0-9])next"""
    + _DURATION_PAYLOAD_TAIL
    + r"""/i
    ALL_DAY.5: """
    + ALL_DAY_PATTERN
    + r"""
    UNAVAILABLE.5: """
    + UNAVAILABLE_PATTERN
    + r"""
    REL_DAY.5: /(?<![A-Za-z0-9])(?:today|tomorrow|tmrw|tmr|yesterday)(?![A-Za-z0-9])/i
    NOW.5: /(?<![A-Za-z0-9])now(?![A-Za-z0-9])/i
    UNTIL.5: /(?<![A-Za-z0-9])(?:until|till|til)(?![A-Za-z0-9])/i
    FOR_BARE.4: /(?<![A-Za-z0-9])for(?![A-Za-z0-9])/i
    NEXT_BARE.4: /(?<![A-Za-z0-9])next(?![A-Za-z0-9])/i
    MODE_ADD.4: /\+|(?<![A-Za-z0-9])(?:add|extra)(?![A-Za-z0-9])/i
    MODE_REPLACE.4: /(?<![A-Za-z0-9])(?:replace|only)(?![A-Za-z0-9])/i
    MONTH.4: /(?<![A-Za-z0-9])(?:"""
    + MONTH_PATTERN_ALTS
    + r""")(?![A-Za-z0-9])/i
    DAY_GROUP.4: """
    + DAY_GROUP_PATTERN
    + r"""
    WEEKDAY_COMMA.4: /(?<![A-Za-z0-9])(?:"""
    + DAY_PATTERN_ALTS
    + r""")[ \t]*,(?=[ \t]*"""
    + WEEKDAY_COMMA_FOLLOW_ALTS
    + r""")/i
    WEEKDAY.3: /(?<![A-Za-z0-9])(?:"""
    + DAY_PATTERN_ALTS
    + r""")(?![A-Za-z0-9])/i
    TIME_WORD.3: """
    + TIME_WORD_PATTERN
    + r"""
    TIME_12H.3: """
    + TIME_12H_PATTERN
    + r"""
    DAY_ORD.3: /(?<![A-Za-z0-9])\d+(?:st|nd|rd|th)(?![A-Za-z0-9])/i
    TIME_COLON.3: """
    + TIME_COLON_PATTERN
    + r"""
    YEAR.2: /(?<![A-Za-z0-9])\d{4}(?![A-Za-z0-9]|:\d)/
    INT.1: /(?<![A-Za-z0-9])\d+(?![A-Za-z0-9]|:\d)/
    RANGE_SEP.2: """
    + RANGE_SEP_PATTERN
    + r"""
    AND.2: """
    + AND_PATTERN
    + r"""
    COMMA: ","
    AMP: "&"
    COLON: ":"

    %ignore /[ \t]+/
"""
)

_COMMA_YEAR_RE: Final[re.Pattern[str]] = re.compile(r"^,[ \t]*(\d{4})$")
_ISO_DATE_RE: Final[re.Pattern[str]] = re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})$")
_WEEKDAY_COMMA_RE: Final[re.Pattern[str]] = re.compile(r"^([A-Za-z]+\.?)[ \t]*,$")
_DURATION_PREFIX_RE: Final[re.Pattern[str]] = re.compile(r"^(?:for|next)[ \t]+(.+)$", re.IGNORECASE)

_MODE_INPUT_ALIASES: Final[dict[str, AvailabilityOverrideMode]] = {
    "add": AvailabilityOverrideMode.ADD,
    "extra": AvailabilityOverrideMode.ADD,
    "+": AvailabilityOverrideMode.ADD,
    "replace": AvailabilityOverrideMode.REPLACE,
    "only": AvailabilityOverrideMode.REPLACE,
}


class _DateOverrideKind(StrEnum):
    ADD = "add"
    REPLACE_WINDOWS = "replace_windows"
    DAY_OFF = "off"


@dataclass(frozen=True, slots=True)
class _TimeForDuration:
    start: TimeAtom
    duration_raw: str


@dataclass(frozen=True, slots=True)
class _TimeForEmpty:
    keyword: str


_SpecialTimeRangeItem = TimeRangeItem | _TimeForDuration | _TimeForEmpty
_SPECIAL_RANGE_TYPES: Final = (TimeRange, IncompleteTimeRange, _TimeForDuration, _TimeForEmpty)


@dataclass(frozen=True, slots=True)
class _UnavailableSchedule:
    token: str


@dataclass(frozen=True, slots=True)
class _SpontaneousDuration:
    keyword: Literal["now for", "for", "next"]
    duration_raw: str


@dataclass(frozen=True, slots=True)
class _SpontaneousNowUntil:
    end_atom: TimeAtom


@dataclass(frozen=True, slots=True)
class _SpontaneousParseError:
    code: AvailabilityParseIssueCode
    token: str


_SpontaneousNode = _SpontaneousDuration | _SpontaneousNowUntil | _SpontaneousParseError
_SPONTANEOUS_NODE_TYPES: Final = (_SpontaneousDuration, _SpontaneousNowUntil, _SpontaneousParseError)


@dataclass(frozen=True, slots=True)
class _SpecialScheduleRule:
    date_items: tuple[DateItemNode, ...]
    inline_mode: AvailabilityOverrideMode | None
    schedule: tuple[_SpecialTimeRangeItem, ...] | Literal["all_day"] | _UnavailableSchedule


@dataclass(frozen=True, slots=True)
class _SpecialMissingScheduleRule:
    date_items: tuple[DateItemNode, ...]


@dataclass(frozen=True, slots=True)
class _SpontaneousScheduleRule:
    node: _SpontaneousNode
    inline_mode: AvailabilityOverrideMode | None


@dataclass(frozen=True, slots=True)
class _MissingDatesRule:
    token: str | None = None


_ParsedSpecialRule = _SpecialScheduleRule | _SpecialMissingScheduleRule | _SpontaneousScheduleRule | _MissingDatesRule
_MISSING_DATES_RULE: Final[_MissingDatesRule] = _MissingDatesRule()


@dataclass(frozen=True, slots=True)
class _SpecialRangeChain:
    ranges: tuple[_SpecialTimeRangeItem, ...]
    trailing_rules: tuple[_ParsedSpecialRule, ...]


@dataclass(frozen=True, slots=True)
class _SpecialScheduleChain:
    inline_mode: AvailabilityOverrideMode | None
    schedule: tuple[_SpecialTimeRangeItem, ...] | Literal["all_day"] | _UnavailableSchedule
    trailing_rules: tuple[_ParsedSpecialRule, ...]


@dataclass(slots=True)
class _AccumulatedDateEntry:
    kind: _DateOverrideKind
    raw_windows: list[RawOverrideWindow]
    last_line_number: int
    last_raw_line: str
    last_token: str


class _SpecialAvailabilityRuleTransformer(TimeAtomTransformerMixin, Transformer[Token, tuple[_ParsedSpecialRule, ...]]):
    """Reduces LALR special-schedule tokens inline into typed internal rule nodes."""

    def day_num(self, items: list[Token]) -> DayPart:
        return parse_day_number(text=items[0].value)

    def opt_year(self, items: list[Token]) -> YearPart:
        if not items:
            return YearPart(year=None, suffix="")
        raw = items[0].value.strip()
        return YearPart(year=int(raw), suffix=f" {raw}")

    def comma_year(self, items: list[Token]) -> YearPart:
        raw = items[0].value.strip()
        match = _COMMA_YEAR_RE.match(raw)
        if match is None:  # pragma: no cover - guaranteed by COMMA_YEAR terminal regex
            raise ValueError(f"Unexpected COMMA_YEAR token: {raw!r}")
        return YearPart(year=int(match.group(1)), suffix=raw)

    def _build_month_date_endpoint(
        self,
        *,
        month_raw: str,
        day_part: DayPart,
        year_part: YearPart,
        is_month_first: bool,
    ) -> MonthDateEndpoint:
        base = f"{month_raw} {day_part.raw}" if is_month_first else f"{day_part.raw} {month_raw}"
        return MonthDateEndpoint(
            raw=f"{base}{year_part.suffix}",
            month=normalize_month_token(text=month_raw),
            day=day_part.day,
            day_digits=day_part.day_digits,
            year=year_part.year,
        )

    def month_first(self, items: list[object]) -> MonthDateEndpoint:
        month_tok, day_part, year_part = items
        assert isinstance(month_tok, Token)
        assert isinstance(day_part, DayPart)
        assert isinstance(year_part, YearPart)
        return self._build_month_date_endpoint(
            month_raw=month_tok.value.strip(),
            day_part=day_part,
            year_part=year_part,
            is_month_first=True,
        )

    def day_first(self, items: list[object]) -> MonthDateEndpoint:
        day_part, month_tok, year_part = items
        assert isinstance(day_part, DayPart)
        assert isinstance(month_tok, Token)
        assert isinstance(year_part, YearPart)
        return self._build_month_date_endpoint(
            month_raw=month_tok.value.strip(),
            day_part=day_part,
            year_part=year_part,
            is_month_first=False,
        )

    def iso_date(self, items: list[Token]) -> IsoDateEndpoint:
        raw = items[0].value.strip()
        match = _ISO_DATE_RE.match(raw)
        if match is None:  # pragma: no cover - guaranteed by ISO_DATE terminal regex
            raise ValueError(f"Unexpected ISO_DATE token: {raw!r}")
        return IsoDateEndpoint(
            raw=raw,
            year=int(match.group(1)),
            month=int(match.group(2)),
            day=int(match.group(3)),
        )

    def rel_day(self, items: list[Token]) -> RelativeDayEndpoint:
        raw = items[0].value.strip()
        return RelativeDayEndpoint(raw=raw, offset_days=RELATIVE_DAY_OFFSETS[raw.lower()])

    def numeric_date(self, items: list[Token]) -> RejectedDateEndpoint:
        return RejectedDateEndpoint(
            raw=items[0].value.strip(),
            code=AvailabilityParseIssueCode.AMBIGUOUS_NUMERIC_DATE,
        )

    def bare_weekday(self, items: list[Token]) -> RejectedDateEndpoint:
        return RejectedDateEndpoint(
            raw=items[0].value.strip(),
            code=AvailabilityParseIssueCode.WEEKDAY_NOT_ALLOWED_IN_SPECIAL,
        )

    def _attach_weekday_prefix[EndpointT: (MonthDateEndpoint, IsoDateEndpoint)](
        self,
        *,
        wd_raw: str,
        endpoint: EndpointT,
    ) -> EndpointT:
        comma_match = _WEEKDAY_COMMA_RE.match(wd_raw.strip())
        if comma_match is not None:
            wd_name = comma_match.group(1)
            prefix = f"{wd_name},"
        else:
            wd_name = wd_raw.strip()
            prefix = wd_name
        weekday_idx = normalize_weekday_token(text=wd_name)
        return replace(endpoint, raw=f"{prefix} {endpoint.raw}", expected_weekday=weekday_idx)

    def wd_prefixed_date(self, items: list[object]) -> MonthDateEndpoint:
        wd_tok, endpoint = items
        assert isinstance(wd_tok, Token)
        assert isinstance(endpoint, MonthDateEndpoint)
        return self._attach_weekday_prefix(wd_raw=wd_tok.value, endpoint=endpoint)

    def wd_prefixed_iso(self, items: list[object]) -> IsoDateEndpoint:
        wd_tok, iso_tok = items
        assert isinstance(wd_tok, Token)
        assert isinstance(iso_tok, Token)
        return self._attach_weekday_prefix(wd_raw=wd_tok.value, endpoint=self.iso_date([iso_tok]))

    def wd_prefixed_ord_day_first(self, items: list[object]) -> MonthDateEndpoint:
        wd_tok, day_ord_tok, month_tok, year_part = items
        assert isinstance(wd_tok, Token)
        assert isinstance(day_ord_tok, Token)
        assert isinstance(month_tok, Token)
        assert isinstance(year_part, YearPart)
        day_part = parse_day_number(text=day_ord_tok.value)
        day_first_ep = self._build_month_date_endpoint(
            month_raw=month_tok.value.strip(),
            day_part=day_part,
            year_part=year_part,
            is_month_first=False,
        )
        return self._attach_weekday_prefix(wd_raw=wd_tok.value, endpoint=day_first_ep)

    def shorthand_end(self, items: list[object]) -> ShorthandDayNode:
        day_part, year_part = items
        assert isinstance(day_part, DayPart)
        assert isinstance(year_part, YearPart)
        return ShorthandDayNode(
            raw=f"{day_part.raw}{year_part.suffix}",
            day=day_part.day,
            day_digits=day_part.day_digits,
            year=year_part.year,
        )

    def shorthand_date_single(self, items: list[object]) -> DateSingleNode:
        day_part = items[0]
        assert isinstance(day_part, DayPart)
        return DateSingleNode(
            item=ShorthandDayNode(raw=day_part.raw, day=day_part.day, day_digits=day_part.day_digits),
        )

    def shorthand_date_range(self, items: list[object]) -> DateRangeNode:
        start_part, sep_tok, end_node = items
        assert isinstance(start_part, DayPart)
        assert isinstance(sep_tok, Token)
        assert isinstance(end_node, ShorthandDayNode)
        return DateRangeNode(
            start=ShorthandDayNode(raw=start_part.raw, day=start_part.day, day_digits=start_part.day_digits),
            end=end_node,
            sep_raw=sep_tok.value.strip(),
        )

    def date_single(self, items: list[object]) -> DateSingleNode:
        endpoint = items[0]
        assert isinstance(endpoint, DATE_ENDPOINT_TYPES)
        return DateSingleNode(item=endpoint)

    def date_range(self, items: list[object]) -> DateRangeNode:
        start, sep_tok, end = items
        assert isinstance(start, DATE_ENDPOINT_TYPES)
        assert isinstance(sep_tok, Token)
        assert isinstance(end, (*DATE_ENDPOINT_TYPES, ShorthandDayNode))
        return DateRangeNode(start=start, end=end, sep_raw=sep_tok.value.strip())

    def date_spec(self, items: list[object]) -> tuple[DateItemNode, ...]:
        return tuple(item for item in items if isinstance(item, (DateSingleNode, DateRangeNode)))

    def mode_add(self, items: list[Token]) -> AvailabilityOverrideMode:
        del items
        return AvailabilityOverrideMode.ADD

    def mode_replace(self, items: list[Token]) -> AvailabilityOverrideMode:
        del items
        return AvailabilityOverrideMode.REPLACE

    def rule_tail(self, items: list[object]) -> tuple[_ParsedSpecialRule, ...]:
        trailing = items[1]
        assert isinstance(trailing, tuple)
        return trailing

    def _extract_duration_payload(self, *, raw_token: str) -> str:
        stripped = raw_token.strip()
        match = _DURATION_PREFIX_RE.match(stripped)
        return match.group(1).strip() if match is not None else stripped

    def time_for_duration(self, items: list[object]) -> _TimeForDuration:
        start, dur_tok = items
        assert isinstance(start, TIME_ATOM_TYPES)
        assert isinstance(dur_tok, Token)
        return _TimeForDuration(start=start, duration_raw=self._extract_duration_payload(raw_token=dur_tok.value))

    def time_for_empty(self, items: list[object]) -> _TimeForEmpty:
        for_tok = items[1]
        assert isinstance(for_tok, Token)
        return _TimeForEmpty(keyword=for_tok.value.strip())

    def next_rule(self, items: list[object]) -> _SpecialRangeChain:
        trailing = items[0]
        assert isinstance(trailing, tuple)
        return _SpecialRangeChain(ranges=(), trailing_rules=trailing)

    def more_time_ranges(self, items: list[object]) -> _SpecialRangeChain:
        first_range = items[0]
        assert isinstance(first_range, _SPECIAL_RANGE_TYPES)
        if len(items) == 1:
            return _SpecialRangeChain(ranges=(first_range,), trailing_rules=())
        tail = items[1]
        assert isinstance(tail, _SpecialRangeChain)
        return _SpecialRangeChain(ranges=(first_range, *tail.ranges), trailing_rules=tail.trailing_rules)

    def time_or_rule_tail(self, items: list[object]) -> _SpecialRangeChain:
        tail = items[1]
        assert isinstance(tail, _SpecialRangeChain)
        return tail

    def _split_optional_mode(self, items: list[object]) -> tuple[AvailabilityOverrideMode | None, list[object]]:
        if items and isinstance(items[0], AvailabilityOverrideMode):
            return items[0], items[1:]
        return None, items

    def all_day_and_rest(self, items: list[object]) -> _SpecialScheduleChain:
        inline_mode, rest = self._split_optional_mode(items)
        trailing = rest[1] if len(rest) > 1 else ()
        assert isinstance(trailing, tuple)
        return _SpecialScheduleChain(inline_mode=inline_mode, schedule="all_day", trailing_rules=trailing)

    def unavailable_and_rest(self, items: list[object]) -> _SpecialScheduleChain:
        inline_mode, rest = self._split_optional_mode(items)
        token = rest[0]
        assert isinstance(token, Token)
        trailing = rest[1] if len(rest) > 1 else ()
        assert isinstance(trailing, tuple)
        return _SpecialScheduleChain(
            inline_mode=inline_mode,
            schedule=_UnavailableSchedule(token=token.value.strip()),
            trailing_rules=trailing,
        )

    def time_ranges_and_rest(self, items: list[object]) -> _SpecialScheduleChain:
        inline_mode, rest = self._split_optional_mode(items)
        first_range = rest[0]
        assert isinstance(first_range, _SPECIAL_RANGE_TYPES)
        if len(rest) == 1:
            return _SpecialScheduleChain(inline_mode=inline_mode, schedule=(first_range,), trailing_rules=())
        tail = rest[1]
        assert isinstance(tail, _SpecialRangeChain)
        return _SpecialScheduleChain(
            inline_mode=inline_mode,
            schedule=(first_range, *tail.ranges),
            trailing_rules=tail.trailing_rules,
        )

    def rule_with_schedule(self, items: list[object]) -> tuple[_ParsedSpecialRule, ...]:
        date_items = items[0]
        chain = items[-1]
        assert isinstance(date_items, tuple)
        assert isinstance(chain, _SpecialScheduleChain)
        return (
            _SpecialScheduleRule(
                date_items=date_items,
                inline_mode=chain.inline_mode,
                schedule=chain.schedule,
            ),
            *chain.trailing_rules,
        )

    def missing_schedule_rule(self, items: list[object]) -> tuple[_ParsedSpecialRule, ...]:
        date_items = items[0]
        assert isinstance(date_items, tuple)
        return (_SpecialMissingScheduleRule(date_items=date_items),)

    def now_for_duration(self, items: list[Token]) -> _SpontaneousDuration:
        return _SpontaneousDuration(
            keyword="now for",
            duration_raw=self._extract_duration_payload(raw_token=items[1].value),
        )

    def now_for_empty(self, items: list[Token]) -> _SpontaneousParseError:
        return _SpontaneousParseError(
            code=AvailabilityParseIssueCode.INVALID_DURATION,
            token=f"{items[0].value.strip()} {items[1].value.strip()}",
        )

    def now_until_time(self, items: list[object]) -> _SpontaneousNowUntil:
        atom = items[2]
        assert isinstance(atom, TIME_ATOM_TYPES)
        return _SpontaneousNowUntil(end_atom=atom)

    def now_incomplete_range(self, items: list[Token]) -> _SpontaneousParseError:
        return _SpontaneousParseError(
            code=AvailabilityParseIssueCode.INCOMPLETE_TIME_RANGE,
            token=items[0].value.strip(),
        )

    def now_missing_schedule(self, items: list[Token]) -> _SpontaneousParseError:
        del items
        return _SpontaneousParseError(
            code=AvailabilityParseIssueCode.MISSING_SCHEDULE,
            token="now",
        )

    def for_duration(self, items: list[Token]) -> _SpontaneousDuration:
        return _SpontaneousDuration(
            keyword="for",
            duration_raw=self._extract_duration_payload(raw_token=items[0].value),
        )

    def next_duration(self, items: list[Token]) -> _SpontaneousDuration:
        return _SpontaneousDuration(
            keyword="next",
            duration_raw=self._extract_duration_payload(raw_token=items[0].value),
        )

    def empty_duration(self, items: list[Token]) -> _SpontaneousParseError:
        return _SpontaneousParseError(
            code=AvailabilityParseIssueCode.INVALID_DURATION,
            token=items[0].value.strip(),
        )

    def spontaneous_entry(self, items: list[object]) -> tuple[_ParsedSpecialRule, ...]:
        inline_mode, rest = self._split_optional_mode(items)
        node = rest[0]
        trailing = rest[1] if len(rest) > 1 else ()
        assert isinstance(node, _SPONTANEOUS_NODE_TYPES)
        assert isinstance(trailing, tuple)
        return (_SpontaneousScheduleRule(node=node, inline_mode=inline_mode), *trailing)

    def missing_dates_all_day(self, items: list[object]) -> tuple[_ParsedSpecialRule, ...]:
        _, rest = self._split_optional_mode(items)
        trailing = rest[1] if len(rest) > 1 else ()
        assert isinstance(trailing, tuple)
        return (_MISSING_DATES_RULE, *trailing)

    def missing_dates_unavailable(self, items: list[object]) -> tuple[_ParsedSpecialRule, ...]:
        _, rest = self._split_optional_mode(items)
        tok = rest[0]
        assert isinstance(tok, Token)
        trailing = rest[1] if len(rest) > 1 else ()
        assert isinstance(trailing, tuple)
        return (_MissingDatesRule(token=tok.value.strip()), *trailing)

    def missing_dates_time_ranges(self, items: list[object]) -> tuple[_ParsedSpecialRule, ...]:
        _, rest = self._split_optional_mode(items)
        if len(rest) == 1:
            return (_MISSING_DATES_RULE,)
        tail = rest[1]
        assert isinstance(tail, _SpecialRangeChain)
        return (_MISSING_DATES_RULE, *tail.trailing_rules)


_SPECIAL_AVAILABILITY_LARK_PARSER: Final[Lark] = Lark(
    SPECIAL_AVAILABILITY_GRAMMAR,
    parser="lalr",
    start="rule",
    transformer=_SpecialAvailabilityRuleTransformer(),
)


def parse_override_mode(*, raw_mode: AvailabilityOverrideMode | str | None) -> AvailabilityOverrideMode | None:
    """Normalizes a slash/UI override mode input (`add`, `replace`, or `None`) into `AvailabilityOverrideMode`."""
    if raw_mode is None:
        return None
    if isinstance(raw_mode, AvailabilityOverrideMode):
        return raw_mode
    if not isinstance(raw_mode, str):
        raise ValueError(f"override mode must be a string or AvailabilityOverrideMode, got {raw_mode!r}")
    normalized = raw_mode.strip().lower()
    if not normalized:
        return None
    mode = _MODE_INPUT_ALIASES.get(normalized)
    if mode is None:
        raise ValueError(f"Invalid override mode: {raw_mode!r}")
    return mode


def _detect_weekday_after_next(*, duration_raw: str) -> str | None:
    words = [w.rstrip(".:,") for w in duration_raw.strip().split()]
    if len(words) >= 2:
        two_word = f"{words[0]} {words[1]}".lower()
        if two_word in DAY_GROUP_MAP:
            return f"{words[0]} {words[1]}"
    if words:
        first_lower = words[0].lower()
        if first_lower in DAY_ALIAS_MAP or first_lower in DAY_GROUP_MAP:
            return words[0]
    return None


def _resolve_duration_minutes(
    *,
    duration_raw: str,
    line_number: int,
    raw_line: str,
    check_weekday_after_next: bool = False,
) -> int | AvailabilityParseIssue:
    try:
        td = parse_duration(
            raw_duration=duration_raw,
            min_seconds=MIN_SPONTANEOUS_DURATION_SECONDS,
            max_seconds=MAX_SPONTANEOUS_DURATION_SECONDS,
        )
    except InvalidDurationError as err:
        if err.code in {DurationErrorCode.TOO_SHORT, DurationErrorCode.TOO_LONG}:
            return AvailabilityParseIssue(
                line_number=line_number,
                raw_line=raw_line,
                code=AvailabilityParseIssueCode.DURATION_OUT_OF_RANGE,
                token=duration_raw.strip(),
            )
        if check_weekday_after_next:
            weekday_tok = _detect_weekday_after_next(duration_raw=duration_raw)
            if weekday_tok is not None:
                return AvailabilityParseIssue(
                    line_number=line_number,
                    raw_line=raw_line,
                    code=AvailabilityParseIssueCode.WEEKDAY_NOT_ALLOWED_IN_SPECIAL,
                    token=weekday_tok,
                )
        return AvailabilityParseIssue(
            line_number=line_number,
            raw_line=raw_line,
            code=AvailabilityParseIssueCode.INVALID_DURATION,
            token=duration_raw.strip() or None,
        )

    total_seconds = int(td.total_seconds())
    if total_seconds % (AVAILABILITY_SLOT_MINUTES * 60) != 0:
        return AvailabilityParseIssue(
            line_number=line_number,
            raw_line=raw_line,
            code=AvailabilityParseIssueCode.INVALID_DURATION_GRANULARITY,
            token=duration_raw.strip(),
        )
    return total_seconds // 60


def _resolve_special_range_node(
    *,
    node: _SpecialTimeRangeItem,
    line_number: int,
    raw_line: str,
) -> RawOverrideWindow | AvailabilityParseIssue:
    if isinstance(node, _TimeForEmpty):
        return AvailabilityParseIssue(
            line_number=line_number,
            raw_line=raw_line,
            code=AvailabilityParseIssueCode.INVALID_DURATION,
            token=node.keyword,
        )

    if isinstance(node, _TimeForDuration):
        start_outcome = resolve_time_atom_to_minutes(
            atom=node.start,
            is_start=True,
            line_number=line_number,
            raw_line=raw_line,
        )
        if isinstance(start_outcome, AvailabilityParseIssue):
            return start_outcome
        dur_outcome = _resolve_duration_minutes(
            duration_raw=node.duration_raw,
            line_number=line_number,
            raw_line=raw_line,
        )
        if isinstance(dur_outcome, AvailabilityParseIssue):
            return dur_outcome
        return RawOverrideWindow(start_minute=start_outcome, end_minute=start_outcome + dur_outcome)

    outcome = resolve_time_range(node=node, line_number=line_number, raw_line=raw_line)
    if isinstance(outcome, AvailabilityParseIssue):
        return outcome
    return RawOverrideWindow(start_minute=outcome[0], end_minute=outcome[1])


def _floored_now_minute(*, local_now: datetime) -> int:
    minute_of_day = local_now.hour * 60 + local_now.minute
    return (minute_of_day // AVAILABILITY_SLOT_MINUTES) * AVAILABILITY_SLOT_MINUTES


def _record_date_entry(
    *,
    entries_by_date: dict[date, _AccumulatedDateEntry],
    target_date: date,
    kind: _DateOverrideKind,
    windows: Sequence[RawOverrideWindow],
    token: str,
    line_number: int,
    raw_line: str,
    issues: list[AvailabilityParseIssue],
) -> None:
    existing = entries_by_date.get(target_date)
    if existing is None:
        entries_by_date[target_date] = _AccumulatedDateEntry(
            kind=kind,
            raw_windows=list(windows),
            last_line_number=line_number,
            last_raw_line=raw_line,
            last_token=token,
        )
        return
    if existing.kind != kind:
        issues.append(
            AvailabilityParseIssue(
                line_number=line_number,
                raw_line=raw_line,
                code=AvailabilityParseIssueCode.CONFLICTING_DATE_OVERRIDE,
                token=token,
                resolved_date=target_date,
            )
        )
        return
    existing.raw_windows.extend(windows)
    existing.last_line_number = line_number
    existing.last_raw_line = raw_line
    existing.last_token = token


def _resolve_rule_mode(
    *,
    inline_mode: AvailabilityOverrideMode | None,
    default_mode: AvailabilityOverrideMode | None,
    is_spontaneous: bool,
) -> AvailabilityOverrideMode:
    if inline_mode is not None:
        return inline_mode
    if default_mode is not None:
        return default_mode
    return AvailabilityOverrideMode.ADD if is_spontaneous else AvailabilityOverrideMode.REPLACE


def _mode_to_date_kind(*, mode: AvailabilityOverrideMode) -> _DateOverrideKind:
    return _DateOverrideKind.ADD if mode == AvailabilityOverrideMode.ADD else _DateOverrideKind.REPLACE_WINDOWS


def _process_spontaneous_rule(
    *,
    rule: _SpontaneousScheduleRule,
    local_today: date,
    now_start_minute: int,
    resolved_default_mode: AvailabilityOverrideMode | None,
    line_number: int,
    raw_line: str,
    entries_by_date: dict[date, _AccumulatedDateEntry],
    issues: list[AvailabilityParseIssue],
) -> None:
    snode = rule.node
    if isinstance(snode, _SpontaneousParseError):
        issues.append(
            AvailabilityParseIssue(
                line_number=line_number,
                raw_line=raw_line,
                code=snode.code,
                token=snode.token,
            )
        )
        return

    if isinstance(snode, _SpontaneousDuration):
        dur_outcome = _resolve_duration_minutes(
            duration_raw=snode.duration_raw,
            line_number=line_number,
            raw_line=raw_line,
            check_weekday_after_next=snode.keyword == "next",
        )
        if isinstance(dur_outcome, AvailabilityParseIssue):
            issues.append(dur_outcome)
            return
        raw_win = RawOverrideWindow(
            start_minute=now_start_minute,
            end_minute=now_start_minute + dur_outcome,
        )
        source_tok = f"{snode.keyword} {snode.duration_raw}"
    else:
        end_outcome = resolve_time_atom_to_minutes(
            atom=snode.end_atom,
            is_start=False,
            line_number=line_number,
            raw_line=raw_line,
        )
        if isinstance(end_outcome, AvailabilityParseIssue):
            issues.append(end_outcome)
            return
        finalized = finalize_minute_range(
            start_minute=now_start_minute,
            end_minute=end_outcome,
            start_token="now",
            end_token=snode.end_atom.raw,
            line_number=line_number,
            raw_line=raw_line,
        )
        if isinstance(finalized, AvailabilityParseIssue):
            issues.append(finalized)
            return
        raw_win = RawOverrideWindow(start_minute=finalized[0], end_minute=finalized[1])
        source_tok = f"now - {snode.end_atom.raw}"

    mode = _resolve_rule_mode(
        inline_mode=rule.inline_mode,
        default_mode=resolved_default_mode,
        is_spontaneous=True,
    )
    _record_date_entry(
        entries_by_date=entries_by_date,
        target_date=local_today,
        kind=_mode_to_date_kind(mode=mode),
        windows=(raw_win,),
        token=source_tok,
        line_number=line_number,
        raw_line=raw_line,
        issues=issues,
    )


def _process_dated_rule(
    *,
    rule: _SpecialScheduleRule,
    resolved_dates: tuple[date, ...],
    resolved_default_mode: AvailabilityOverrideMode | None,
    line_number: int,
    raw_line: str,
    entries_by_date: dict[date, _AccumulatedDateEntry],
    issues: list[AvailabilityParseIssue],
) -> None:
    if isinstance(rule.schedule, _UnavailableSchedule):
        if rule.inline_mode == AvailabilityOverrideMode.ADD:
            issues.append(
                AvailabilityParseIssue(
                    line_number=line_number,
                    raw_line=raw_line,
                    code=AvailabilityParseIssueCode.CONFLICTING_MODE_AND_OFF,
                    token=rule.schedule.token,
                )
            )
            return
        for target_date in resolved_dates:
            _record_date_entry(
                entries_by_date=entries_by_date,
                target_date=target_date,
                kind=_DateOverrideKind.DAY_OFF,
                windows=(),
                token=rule.schedule.token,
                line_number=line_number,
                raw_line=raw_line,
                issues=issues,
            )
        return

    mode = _resolve_rule_mode(
        inline_mode=rule.inline_mode,
        default_mode=resolved_default_mode,
        is_spontaneous=False,
    )
    kind = _mode_to_date_kind(mode=mode)

    if rule.schedule == "all_day":
        all_day_win = RawOverrideWindow(start_minute=0, end_minute=MINUTES_PER_DAY)
        for target_date in resolved_dates:
            _record_date_entry(
                entries_by_date=entries_by_date,
                target_date=target_date,
                kind=kind,
                windows=(all_day_win,),
                token="all day",
                line_number=line_number,
                raw_line=raw_line,
                issues=issues,
            )
        return

    resolved_windows: list[RawOverrideWindow] = []
    for range_node in rule.schedule:
        outcome = _resolve_special_range_node(
            node=range_node,
            line_number=line_number,
            raw_line=raw_line,
        )
        if isinstance(outcome, AvailabilityParseIssue):
            issues.append(outcome)
        else:
            resolved_windows.append(outcome)

    if resolved_windows and resolved_dates:
        for target_date in resolved_dates:
            _record_date_entry(
                entries_by_date=entries_by_date,
                target_date=target_date,
                kind=kind,
                windows=resolved_windows,
                token=raw_line,
                line_number=line_number,
                raw_line=raw_line,
                issues=issues,
            )


def _finalize_overrides(
    *,
    entries_by_date: dict[date, _AccumulatedDateEntry],
    issues: list[AvailabilityParseIssue],
) -> list[AvailabilityOverride]:
    overrides: list[AvailabilityOverride] = []
    for target_date in sorted(entries_by_date):
        entry = entries_by_date[target_date]
        if entry.kind == _DateOverrideKind.DAY_OFF:
            overrides.append(
                AvailabilityOverride(
                    override_date=target_date,
                    override_mode=AvailabilityOverrideMode.REPLACE,
                    windows=(),
                )
            )
            continue

        override_mode = (
            AvailabilityOverrideMode.ADD if entry.kind == _DateOverrideKind.ADD else AvailabilityOverrideMode.REPLACE
        )
        try:
            coalesced = normalize_override_windows(raw_windows=entry.raw_windows)
        except OverrideSpanExceedsDayError:
            issues.append(
                AvailabilityParseIssue(
                    line_number=entry.last_line_number,
                    raw_line=entry.last_raw_line,
                    code=AvailabilityParseIssueCode.OVERRIDE_SPAN_EXCEEDS_24H,
                    token=entry.last_token,
                    resolved_date=target_date,
                )
            )
            continue
        overrides.append(
            AvailabilityOverride(
                override_date=target_date,
                override_mode=override_mode,
                windows=coalesced,
            )
        )
    return overrides


def parse_special_availability_schedule(
    *,
    raw_text: str,
    local_now: datetime,
    default_mode: AvailabilityOverrideMode | str | None = None,
    allow_empty: bool = True,
    max_length: int = MAX_SCHEDULE_INPUT_LENGTH,
    max_rules: int = MAX_SCHEDULE_RULES,
    max_dates: int = USER_MAX_AVAILABILITY_OVERRIDES,
    max_horizon_days: int = AVAILABILITY_OVERRIDE_MAX_HORIZON_DAYS,
    max_date_range_days: int = MAX_SPECIAL_DATE_RANGE_DAYS,
) -> tuple[AvailabilityOverride, ...]:
    """Parses special-hours / one-time schedule text into sorted canonical `AvailabilityOverride` entries."""
    if not isinstance(local_now, datetime):
        raise ValueError("local_now must be a datetime")
    resolved_default_mode = parse_override_mode(raw_mode=default_mode)
    max_rules_int = require_positive_int(value=max_rules, name="max_rules")
    max_dates_int = require_positive_int(value=max_dates, name="max_dates")
    max_horizon_int = require_non_negative_int(value=max_horizon_days, name="max_horizon_days")
    max_range_int = require_positive_int(value=max_date_range_days, name="max_date_range_days")

    segments = prepare_schedule_segments(
        raw_text=raw_text,
        allow_empty=allow_empty,
        max_length=max_length,
    )
    if not segments:
        return ()

    local_today = local_now.date()
    horizon_end = local_today + timedelta(days=max_horizon_int)
    now_start_minute = _floored_now_minute(local_now=local_now)

    issues: list[AvailabilityParseIssue] = []
    entries_by_date: dict[date, _AccumulatedDateEntry] = {}
    total_rule_count = 0

    for segment in segments:
        try:
            parsed_rules: tuple[_ParsedSpecialRule, ...] = _SPECIAL_AVAILABILITY_LARK_PARSER.parse(segment.text)  # type: ignore[assignment]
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
        date_ctx = DateResolutionContext(
            local_today=local_today,
            horizon_end=horizon_end,
            max_horizon_days=max_horizon_int,
            max_date_range_days=max_range_int,
            line_number=segment.line_number,
            raw_line=segment.raw_line,
        )

        for parsed_rule in parsed_rules:
            if isinstance(parsed_rule, _MissingDatesRule):
                issues.append(
                    AvailabilityParseIssue(
                        line_number=segment.line_number,
                        raw_line=segment.raw_line,
                        code=AvailabilityParseIssueCode.MISSING_DATES,
                        token=parsed_rule.token,
                    )
                )
                continue

            if isinstance(parsed_rule, _SpecialMissingScheduleRule):
                _, date_issues = resolve_date_items(date_items=parsed_rule.date_items, ctx=date_ctx)
                if date_issues:
                    issues.extend(date_issues)
                else:
                    issues.append(
                        AvailabilityParseIssue(
                            line_number=segment.line_number,
                            raw_line=segment.raw_line,
                            code=AvailabilityParseIssueCode.MISSING_SCHEDULE,
                        )
                    )
                continue

            if isinstance(parsed_rule, _SpontaneousScheduleRule):
                _process_spontaneous_rule(
                    rule=parsed_rule,
                    local_today=local_today,
                    now_start_minute=now_start_minute,
                    resolved_default_mode=resolved_default_mode,
                    line_number=segment.line_number,
                    raw_line=segment.raw_line,
                    entries_by_date=entries_by_date,
                    issues=issues,
                )
                continue

            resolved_dates, date_issues = resolve_date_items(date_items=parsed_rule.date_items, ctx=date_ctx)
            if date_issues:
                issues.extend(date_issues)
            _process_dated_rule(
                rule=parsed_rule,
                resolved_dates=resolved_dates,
                resolved_default_mode=resolved_default_mode,
                line_number=segment.line_number,
                raw_line=segment.raw_line,
                entries_by_date=entries_by_date,
                issues=issues,
            )

    if total_rule_count > max_rules_int:
        raise AvailabilityError.too_many_rules(max_rules=max_rules_int, actual_count=total_rule_count)

    overrides = _finalize_overrides(entries_by_date=entries_by_date, issues=issues)

    if issues:
        raise AvailabilityError.invalid_schedule(issues=issues)

    if len(overrides) > max_dates_int:
        raise AvailabilityError.too_many_override_dates(max_dates=max_dates_int, actual_count=len(overrides))

    return tuple(overrides)


def format_override_window_12h(*, window: OverrideAvailabilityWindow) -> str:
    """Formats a canonical `OverrideAvailabilityWindow` losslessly in 12-hour clock notation."""
    start, end = validate_override_window_bounds(
        start_minute=window.start_minute,
        end_minute=window.end_minute,
    )
    if start > 0 and end - start == MINUTES_PER_DAY:
        return f"{format_minute_12h(minute=start)} for 24h"
    end_mod = end - MINUTES_PER_DAY if end > MINUTES_PER_DAY else end
    return f"{format_minute_12h(minute=start)} - {format_minute_12h(minute=end_mod)}"


def format_special_date_range_label(
    *,
    start_date: date,
    end_date: date,
    reference_date: date | None = None,
    max_horizon_days: int = AVAILABILITY_OVERRIDE_MAX_HORIZON_DAYS,
) -> str:
    """Formats a single special date or inclusive range (`Dec 18`, `Dec 24-26`, `Dec 30 - Jan 2`)."""
    start = require_plain_date(value=start_date, name="start_date")
    end = require_plain_date(value=end_date, name="end_date")
    if start > end:
        raise ValueError(f"start_date {start} cannot be after end_date {end}")
    horizon_int = require_non_negative_int(value=max_horizon_days, name="max_horizon_days")

    ref = require_plain_date(value=reference_date, name="reference_date") if reference_date is not None else None

    include_year = True
    if ref is not None and horizon_int < 365:
        horizon_end = ref + timedelta(days=horizon_int)
        if ref <= start <= horizon_end and ref <= end <= horizon_end:
            include_year = False

    if start == end:
        base = format_month_day(value=start)
        return f"{base}, {start.year}" if include_year else base

    if start.year == end.year and start.month == end.month:
        base = f"{format_month_day(value=start)}-{end.day}"
        return f"{base}, {start.year}" if include_year else base

    if include_year:
        return f"{format_month_day(value=start)}, {start.year} - {format_month_day(value=end)}, {end.year}"
    return f"{format_month_day(value=start)} - {format_month_day(value=end)}"


def format_special_schedule_for_editor(
    *,
    overrides: Sequence[AvailabilityOverride],
    reference_date: date | None = None,
    max_horizon_days: int = AVAILABILITY_OVERRIDE_MAX_HORIZON_DAYS,
) -> str:
    """Serializes canonical overrides into compact lossless Quick-Edit text grouped by consecutive dates."""
    groups = group_consecutive_overrides(
        overrides=overrides,
        max_run_days=MAX_SPECIAL_DATE_RANGE_DAYS,
    )
    if not groups:
        return ""

    lines: list[str] = []
    for group in groups:
        date_label = format_special_date_range_label(
            start_date=group.start_date,
            end_date=group.end_date,
            reference_date=reference_date,
            max_horizon_days=max_horizon_days,
        )
        if group.is_day_off:
            lines.append(f"{date_label} off")
            continue

        prefix = "+ " if group.override_mode == AvailabilityOverrideMode.ADD else ""
        if group.windows == (OverrideAvailabilityWindow(start_minute=0, end_minute=MINUTES_PER_DAY),):
            windows_text = "all day"
        else:
            windows_text = ", ".join(format_override_window_12h(window=w) for w in group.windows)
        lines.append(f"{date_label} {prefix}{windows_text}")

    return "\n".join(lines)
