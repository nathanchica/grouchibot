import re
from dataclasses import dataclass, replace
from datetime import date, timedelta
from typing import Final

from lark import Token

from services.availability._time_parsing import normalize_weekday_token
from services.availability.errors import (
    AvailabilityParseIssue,
    AvailabilityParseIssueCode,
)
from services.availability.types import (
    DAYS_PER_WEEK,
    MONTH_ABBREVS,
    WEEKDAY_ABBREVS,
    Weekday,
)

MONTH_ALIAS_MAP: Final[dict[str, int]] = {
    "jan": 1,
    "january": 1,
    "feb": 2,
    "february": 2,
    "mar": 3,
    "march": 3,
    "apr": 4,
    "april": 4,
    "may": 5,
    "jun": 6,
    "june": 6,
    "jul": 7,
    "july": 7,
    "aug": 8,
    "august": 8,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "oct": 10,
    "october": 10,
    "nov": 11,
    "november": 11,
    "dec": 12,
    "december": 12,
}

_FULL_MONTH_NAMES: Final[frozenset[str]] = frozenset(
    {
        "january",
        "february",
        "march",
        "april",
        "may",
        "june",
        "july",
        "august",
        "september",
        "october",
        "november",
        "december",
    }
)

_MONTH_PATTERN_ALTS: Final[str] = "|".join(
    alias if alias in _FULL_MONTH_NAMES else rf"{alias}\.?" for alias in sorted(MONTH_ALIAS_MAP, key=len, reverse=True)
)

_WEEKDAY_COMMA_FOLLOW_ALTS: Final[str] = (
    rf"(?:(?:{_MONTH_PATTERN_ALTS})|\d{{4}}-\d{{1,2}}-\d{{1,2}}"
    rf"|\d+(?:st|nd|rd|th)?[ \t]+(?:{_MONTH_PATTERN_ALTS}))(?![A-Za-z0-9])"
)

RELATIVE_DAY_OFFSETS: Final[dict[str, int]] = {
    "today": 0,
    "tomorrow": 1,
    "tmr": 1,
    "tmrw": 1,
    "yesterday": -1,
}

_MONTH_MAX_DAYS: Final[tuple[int, ...]] = (0, 31, 29, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)
_ORDINAL_SUFFIX_RE: Final[re.Pattern[str]] = re.compile(r"^(\d+)(?:st|nd|rd|th)$", re.IGNORECASE)
_COMMA_YEAR_RE: Final[re.Pattern[str]] = re.compile(r"^,[ \t]*(\d{4})$")
_ISO_DATE_RE: Final[re.Pattern[str]] = re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})$")
_WEEKDAY_COMMA_RE: Final[re.Pattern[str]] = re.compile(r"^([A-Za-z]+\.?)[ \t]*,$")

_ISO_DATE_PATTERN: Final[str] = r"/(?<![A-Za-z0-9])\d{4}-\d{1,2}-\d{1,2}(?![A-Za-z0-9])/"
_NUMERIC_DATE_PATTERN: Final[str] = (
    r"/(?<![A-Za-z0-9])(?:\d{1,4}\/\d{1,2}(?:\/\d{1,4})?|\d{1,2}-\d{1,2}-\d{2,4})(?![A-Za-z0-9])/"
)
_COMMA_YEAR_PATTERN: Final[str] = r"/,[ \t]*\d{4}(?![A-Za-z0-9\/]|:\d|-\d{1,2}-\d{1,2}(?![A-Za-z0-9]))/"
_REL_DAY_PATTERN: Final[str] = r"/(?<![A-Za-z0-9])(?:today|tomorrow|tmrw|tmr|yesterday)(?![A-Za-z0-9])/i"
_MONTH_PATTERN: Final[str] = rf"/(?<![A-Za-z0-9])(?:{_MONTH_PATTERN_ALTS})(?![A-Za-z0-9])/i"
_DAY_ORD_PATTERN: Final[str] = r"/(?<![A-Za-z0-9])\d+(?:st|nd|rd|th)(?![A-Za-z0-9])/i"
_YEAR_PATTERN: Final[str] = r"/(?<![A-Za-z0-9])\d{4}(?![A-Za-z0-9]|:\d)/"
_INT_PATTERN: Final[str] = r"/(?<![A-Za-z0-9])\d+(?![A-Za-z0-9]|:\d)/"

DATE_ENDPOINT_GRAMMAR_RULES: Final[str] = r"""
    ?date_endpoint_core: month_first_date
                       | day_first_date
                       | ISO_DATE -> iso_date
                       | REL_DAY -> rel_day
                       | NUMERIC_DATE -> numeric_date
                       | WEEKDAY_COMMA month_first_date -> wd_prefixed_date
                       | WEEKDAY_COMMA day_first_date -> wd_prefixed_date
                       | WEEKDAY_COMMA ISO_DATE -> wd_prefixed_iso
                       | WEEKDAY month_first_date -> wd_prefixed_date
                       | WEEKDAY ISO_DATE -> wd_prefixed_iso
                       | WEEKDAY DAY_ORD MONTH year_opt -> wd_prefixed_ord_day_first

    month_first_date: MONTH day_num year_opt -> month_first
    day_first_date: day_num MONTH year_opt -> day_first
    year_opt: YEAR? -> opt_year
            | COMMA_YEAR -> comma_year

    day_num: INT | DAY_ORD
"""


def build_date_endpoint_terminals(*, weekday_alts: str) -> str:
    """Builds the shared Lark terminal declarations for calendar date endpoints."""
    return (
        rf"    ISO_DATE.6: {_ISO_DATE_PATTERN}" + "\n"
        rf"    NUMERIC_DATE.6: {_NUMERIC_DATE_PATTERN}" + "\n"
        rf"    COMMA_YEAR.6: {_COMMA_YEAR_PATTERN}" + "\n"
        rf"    REL_DAY.5: {_REL_DAY_PATTERN}" + "\n"
        rf"    MONTH.4: {_MONTH_PATTERN}" + "\n"
        rf"    WEEKDAY_COMMA.4: /(?<![A-Za-z0-9])(?:{weekday_alts})[ \t]*,(?=[ \t]*{_WEEKDAY_COMMA_FOLLOW_ALTS})/i"
        + "\n"
        rf"    WEEKDAY.3: /(?<![A-Za-z0-9])(?:{weekday_alts})(?![A-Za-z0-9])/i" + "\n"
        rf"    DAY_ORD.3: {_DAY_ORD_PATTERN}" + "\n"
        rf"    YEAR.2: {_YEAR_PATTERN}" + "\n"
        rf"    INT.1: {_INT_PATTERN}"
    )


@dataclass(frozen=True, slots=True)
class YearPart:
    """Optional year suffix parsed from a month-day or shorthand date node."""

    year: int | None
    suffix: str


@dataclass(frozen=True, slots=True)
class DayPart:
    """Parsed calendar day-of-month number and digit length."""

    raw: str
    day: int
    day_digits: int


@dataclass(frozen=True, slots=True)
class MonthDateEndpoint:
    """Parsed `Dec 18` or `18 Dec` calendar date endpoint with optional year and weekday."""

    raw: str
    month: int
    day: int
    day_digits: int
    year: int | None
    expected_weekday: int | None = None


@dataclass(frozen=True, slots=True)
class IsoDateEndpoint:
    """Parsed `YYYY-MM-DD` calendar date endpoint with optional weekday prefix."""

    raw: str
    year: int
    month: int
    day: int
    expected_weekday: int | None = None


@dataclass(frozen=True, slots=True)
class RelativeDayEndpoint:
    """Parsed relative day keyword (`today`, `tomorrow`, `yesterday`)."""

    raw: str
    offset_days: int


@dataclass(frozen=True, slots=True)
class RelativeWeekdayEndpoint:
    """Parsed relative weekday (`this Friday`, `next Monday`)."""

    raw: str
    weekday: Weekday
    force_next_week: bool = False


@dataclass(frozen=True, slots=True)
class RejectedDateEndpoint:
    """Date endpoint rejected syntactically (ambiguous numeric date or bare weekday/group)."""

    raw: str
    code: AvailabilityParseIssueCode


@dataclass(frozen=True, slots=True)
class ShorthandDayNode:
    """Follow-up day-number item inheriting month (and explicit year) from a prior item."""

    raw: str
    day: int
    day_digits: int
    year: int | None = None


DateEndpoint = (
    MonthDateEndpoint | IsoDateEndpoint | RelativeDayEndpoint | RelativeWeekdayEndpoint | RejectedDateEndpoint
)
DATE_ENDPOINT_TYPES: Final[tuple[type[DateEndpoint], ...]] = (
    MonthDateEndpoint,
    IsoDateEndpoint,
    RelativeDayEndpoint,
    RelativeWeekdayEndpoint,
    RejectedDateEndpoint,
)


@dataclass(frozen=True, slots=True)
class DateSingleNode:
    """Single date item in a special-availability `date_spec`."""

    item: DateEndpoint | ShorthandDayNode


@dataclass(frozen=True, slots=True)
class DateRangeNode:
    """Inclusive date range item in a special-availability `date_spec`."""

    start: DateEndpoint | ShorthandDayNode
    end: DateEndpoint | ShorthandDayNode
    sep_raw: str


@dataclass(frozen=True, slots=True)
class RelativeWeekendNode:
    """Parsed relative weekend (`this weekend`, `next weekend`)."""

    raw: str
    force_next_week: bool = False


DateItemNode = DateSingleNode | DateRangeNode | RelativeWeekendNode
DATE_ITEM_TYPES: Final[tuple[type[DateItemNode], ...]] = (
    DateSingleNode,
    DateRangeNode,
    RelativeWeekendNode,
)


@dataclass(frozen=True, slots=True)
class DateResolutionContext:
    """Shared calendar bounds and physical line context for resolving date AST nodes."""

    local_today: date
    horizon_end: date
    max_horizon_days: int
    max_date_range_days: int = 1
    line_number: int = 1
    raw_line: str = ""

    def issue(
        self,
        *,
        code: AvailabilityParseIssueCode,
        token: str | None = None,
        start_token: str | None = None,
        end_token: str | None = None,
        resolved_date: date | None = None,
        limit: int | None = None,
        actual_count: int | None = None,
    ) -> AvailabilityParseIssue:
        return AvailabilityParseIssue(
            line_number=self.line_number,
            raw_line=self.raw_line,
            code=code,
            token=token,
            start_token=start_token,
            end_token=end_token,
            resolved_date=resolved_date,
            limit=limit,
            actual_count=actual_count,
        )


@dataclass(frozen=True, slots=True)
class _EndpointResolution:
    resolved_date: date | None
    inherited_month: int | None
    explicit_year: int | None
    issue: AvailabilityParseIssue | None


@dataclass(frozen=True, slots=True)
class _DateRangeResolution:
    dates: tuple[date, ...]
    next_month: int | None
    next_explicit_year: int | None
    issues: tuple[AvailabilityParseIssue, ...]


def normalize_month_token(*, text: str) -> int:
    """Normalizes a month name or abbreviation (e.g. `Sept.`) to `1..12`."""
    key = text.strip().rstrip(".").lower()
    return MONTH_ALIAS_MAP[key]


def parse_day_number(*, text: str) -> DayPart:
    """Parses an integer or ordinal day token (e.g. `18th`) into a `DayPart`."""
    stripped = text.strip()
    ord_match = _ORDINAL_SUFFIX_RE.match(stripped)
    digits = ord_match.group(1) if ord_match is not None else stripped
    return DayPart(raw=stripped, day=int(digits), day_digits=len(digits))


def format_month_day(*, value: date) -> str:
    """Formats a calendar date as `Mon D` (e.g. `Dec 18`)."""
    return f"{MONTH_ABBREVS[value.month - 1]} {value.day}"


class DateEndpointTransformerMixin:
    """Shared Lark transformer methods for calendar date endpoints."""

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


def _safe_date(*, year: int, month: int, day: int) -> date | None:
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _is_valid_calendar_day_pair(*, month: int, day: int) -> bool:
    if not (1 <= month <= 12):
        return False
    return 1 <= day <= _MONTH_MAX_DAYS[month]


def _check_date_bounds(
    *,
    resolved: date,
    token: str,
    ctx: DateResolutionContext,
) -> AvailabilityParseIssue | None:
    if resolved < ctx.local_today:
        return ctx.issue(
            code=AvailabilityParseIssueCode.PAST_DATE,
            token=token,
            resolved_date=resolved,
        )
    if resolved > ctx.horizon_end:
        return ctx.issue(
            code=AvailabilityParseIssueCode.DATE_OUT_OF_RANGE,
            token=token,
            resolved_date=resolved,
            limit=ctx.max_horizon_days,
        )
    return None


def _check_weekday_mismatch(
    *,
    resolved: date,
    expected_weekday: int | None,
    token: str,
    ctx: DateResolutionContext,
) -> AvailabilityParseIssue | None:
    if expected_weekday is not None and resolved.weekday() != expected_weekday:
        return ctx.issue(
            code=AvailabilityParseIssueCode.WEEKDAY_DATE_MISMATCH,
            token=token,
            start_token=WEEKDAY_ABBREVS[expected_weekday],
            end_token=WEEKDAY_ABBREVS[resolved.weekday()],
            resolved_date=resolved,
        )
    return None


def _validate_resolved_date(
    *,
    resolved: date,
    token: str,
    expected_weekday: int | None,
    check_bounds: bool,
    ctx: DateResolutionContext,
) -> AvailabilityParseIssue | None:
    mismatch = _check_weekday_mismatch(
        resolved=resolved,
        expected_weekday=expected_weekday,
        token=token,
        ctx=ctx,
    )
    if mismatch is not None:
        return mismatch
    if check_bounds:
        return _check_date_bounds(resolved=resolved, token=token, ctx=ctx)
    return None


def _resolve_inferred_month_day(
    *,
    month: int,
    day: int,
    token: str,
    ctx: DateResolutionContext,
) -> tuple[date | None, AvailabilityParseIssue | None]:
    if not _is_valid_calendar_day_pair(month=month, day=day):
        return None, ctx.issue(
            code=AvailabilityParseIssueCode.INVALID_CALENDAR_DATE,
            token=token,
        )

    d_this = _safe_date(year=ctx.local_today.year, month=month, day=day)
    d_next = _safe_date(year=ctx.local_today.year + 1, month=month, day=day)

    if d_this is not None and d_this >= ctx.local_today:
        if d_this <= ctx.horizon_end:
            return d_this, None
        return d_this, ctx.issue(
            code=AvailabilityParseIssueCode.DATE_OUT_OF_RANGE,
            token=token,
            resolved_date=d_this,
            limit=ctx.max_horizon_days,
        )

    if d_next is not None and d_next <= ctx.horizon_end:
        return d_next, None

    if (month, day) == (2, 29):
        if d_next is not None:
            return d_next, ctx.issue(
                code=AvailabilityParseIssueCode.DATE_OUT_OF_RANGE,
                token=token,
                resolved_date=d_next,
                limit=ctx.max_horizon_days,
            )
        if d_this is not None and (ctx.local_today - d_this) <= timedelta(days=ctx.max_horizon_days):
            return d_this, ctx.issue(
                code=AvailabilityParseIssueCode.PAST_DATE,
                token=token,
                resolved_date=d_this,
            )
        return None, ctx.issue(
            code=AvailabilityParseIssueCode.INVALID_CALENDAR_DATE,
            token=token,
        )

    assert d_this is not None and d_next is not None
    if (ctx.local_today - d_this) <= (d_next - ctx.local_today):
        return d_this, ctx.issue(
            code=AvailabilityParseIssueCode.PAST_DATE,
            token=token,
            resolved_date=d_this,
        )
    return d_next, ctx.issue(
        code=AvailabilityParseIssueCode.DATE_OUT_OF_RANGE,
        token=token,
        resolved_date=d_next,
        limit=ctx.max_horizon_days,
    )


def _resolve_month_day_date(
    *,
    month: int,
    day: int,
    day_digits: int,
    raw: str,
    explicit_year: int | None,
    expected_weekday: int | None,
    check_bounds: bool,
    ctx: DateResolutionContext,
) -> _EndpointResolution:
    if day_digits > 2:
        return _EndpointResolution(
            resolved_date=None,
            inherited_month=month,
            explicit_year=explicit_year,
            issue=ctx.issue(code=AvailabilityParseIssueCode.INVALID_CALENDAR_DATE, token=raw),
        )

    if explicit_year is not None:
        resolved = _safe_date(year=explicit_year, month=month, day=day)
        if resolved is None:
            return _EndpointResolution(
                resolved_date=None,
                inherited_month=month,
                explicit_year=explicit_year,
                issue=ctx.issue(code=AvailabilityParseIssueCode.INVALID_CALENDAR_DATE, token=raw),
            )
        issue = _validate_resolved_date(
            resolved=resolved,
            token=raw,
            expected_weekday=expected_weekday,
            check_bounds=check_bounds,
            ctx=ctx,
        )
        return _EndpointResolution(
            resolved_date=resolved,
            inherited_month=month,
            explicit_year=explicit_year,
            issue=issue,
        )

    resolved_inferred, inferred_issue = _resolve_inferred_month_day(
        month=month,
        day=day,
        token=raw,
        ctx=ctx,
    )
    if inferred_issue is not None and (
        check_bounds or inferred_issue.code == AvailabilityParseIssueCode.INVALID_CALENDAR_DATE
    ):
        return _EndpointResolution(
            resolved_date=resolved_inferred,
            inherited_month=month,
            explicit_year=None,
            issue=inferred_issue,
        )
    assert resolved_inferred is not None
    wd_issue = _check_weekday_mismatch(
        resolved=resolved_inferred,
        expected_weekday=expected_weekday,
        token=raw,
        ctx=ctx,
    )
    return _EndpointResolution(
        resolved_date=resolved_inferred,
        inherited_month=month,
        explicit_year=None,
        issue=wd_issue,
    )


def _resolve_endpoint(
    *,
    endpoint: DateEndpoint,
    ctx: DateResolutionContext,
    check_bounds: bool = True,
    override_year: int | None = None,
) -> _EndpointResolution:
    if isinstance(endpoint, RejectedDateEndpoint):
        return _EndpointResolution(
            resolved_date=None,
            inherited_month=None,
            explicit_year=None,
            issue=ctx.issue(code=endpoint.code, token=endpoint.raw),
        )

    if isinstance(endpoint, RelativeDayEndpoint):
        resolved = ctx.local_today + timedelta(days=endpoint.offset_days)
        issue = _check_date_bounds(resolved=resolved, token=endpoint.raw, ctx=ctx) if check_bounds else None
        return _EndpointResolution(
            resolved_date=resolved,
            inherited_month=None,
            explicit_year=None,
            issue=issue,
        )

    if isinstance(endpoint, RelativeWeekdayEndpoint):
        # Match find_parser semantics: "this <day>" uses the upcoming occurrence;
        # "next <day>" advances a week when today already matches that weekday.
        delta_days = (endpoint.weekday - ctx.local_today.weekday()) % DAYS_PER_WEEK
        if endpoint.force_next_week and delta_days == 0:
            delta_days = DAYS_PER_WEEK
        resolved = ctx.local_today + timedelta(days=delta_days)
        issue = _check_date_bounds(resolved=resolved, token=endpoint.raw, ctx=ctx) if check_bounds else None
        return _EndpointResolution(
            resolved_date=resolved,
            inherited_month=None,
            explicit_year=None,
            issue=issue,
        )

    if isinstance(endpoint, IsoDateEndpoint):
        resolved = _safe_date(year=endpoint.year, month=endpoint.month, day=endpoint.day)
        if resolved is None:
            return _EndpointResolution(
                resolved_date=None,
                inherited_month=None,
                explicit_year=None,
                issue=ctx.issue(code=AvailabilityParseIssueCode.INVALID_CALENDAR_DATE, token=endpoint.raw),
            )
        issue = _validate_resolved_date(
            resolved=resolved,
            token=endpoint.raw,
            expected_weekday=endpoint.expected_weekday,
            check_bounds=check_bounds,
            ctx=ctx,
        )
        return _EndpointResolution(
            resolved_date=resolved,
            inherited_month=None,
            explicit_year=None,
            issue=issue,
        )

    effective_year = override_year if override_year is not None else endpoint.year
    return _resolve_month_day_date(
        month=endpoint.month,
        day=endpoint.day,
        day_digits=endpoint.day_digits,
        raw=endpoint.raw,
        explicit_year=effective_year,
        expected_weekday=endpoint.expected_weekday,
        check_bounds=check_bounds,
        ctx=ctx,
    )


def _resolve_shorthand_day(
    *,
    node: ShorthandDayNode,
    inherited_month: int | None,
    inherited_year: int | None,
    ctx: DateResolutionContext,
    check_bounds: bool = True,
) -> _EndpointResolution:
    if inherited_month is None:
        return _EndpointResolution(
            resolved_date=None,
            inherited_month=None,
            explicit_year=None,
            issue=ctx.issue(code=AvailabilityParseIssueCode.SYNTAX_ERROR, token=node.raw),
        )

    effective_year = node.year if node.year is not None else inherited_year
    return _resolve_month_day_date(
        month=inherited_month,
        day=node.day,
        day_digits=node.day_digits,
        raw=node.raw,
        explicit_year=effective_year,
        expected_weekday=None,
        check_bounds=check_bounds,
        ctx=ctx,
    )


def _check_rejected_range_endpoints(
    *,
    start: DateEndpoint | ShorthandDayNode,
    end: DateEndpoint | ShorthandDayNode,
    sep_raw: str,
    ctx: DateResolutionContext,
) -> AvailabilityParseIssue | None:
    if isinstance(start, RejectedDateEndpoint) and isinstance(end, RejectedDateEndpoint):
        if start.code == end.code == AvailabilityParseIssueCode.WEEKDAY_NOT_ALLOWED_IN_SPECIAL:
            token = f"{start.raw}{sep_raw}{end.raw}" if sep_raw == "-" else f"{start.raw} {sep_raw} {end.raw}"
            return ctx.issue(code=start.code, token=token)
        if end.code == AvailabilityParseIssueCode.AMBIGUOUS_NUMERIC_DATE:
            return ctx.issue(code=end.code, token=end.raw)
        return ctx.issue(code=start.code, token=start.raw)
    if isinstance(start, RejectedDateEndpoint):
        return ctx.issue(code=start.code, token=start.raw)
    if isinstance(end, RejectedDateEndpoint):
        return ctx.issue(code=end.code, token=end.raw)
    return None


def _resolve_date_range_node(
    *,
    node: DateRangeNode,
    last_month: int | None,
    last_explicit_year: int | None,
    ctx: DateResolutionContext,
) -> _DateRangeResolution:
    start = node.start
    end = node.end

    rejected_issue = _check_rejected_range_endpoints(
        start=start,
        end=end,
        sep_raw=node.sep_raw,
        ctx=ctx,
    )
    if rejected_issue is not None:
        return _DateRangeResolution(dates=(), next_month=None, next_explicit_year=None, issues=(rejected_issue,))

    start_override_year: int | None = None
    if isinstance(start, ShorthandDayNode):
        if last_explicit_year is None and isinstance(end, ShorthandDayNode) and end.year is not None:
            start_override_year = end.year
    elif isinstance(start, MonthDateEndpoint) and start.year is None:
        if isinstance(end, ShorthandDayNode) and end.year is not None:
            start_override_year = end.year
        elif isinstance(end, (MonthDateEndpoint, IsoDateEndpoint)) and end.year is not None:
            start_override_year = end.year - 1 if start.month > end.month else end.year

    if isinstance(start, ShorthandDayNode):
        start_inherited_year = start_override_year if start_override_year is not None else last_explicit_year
        start_res = _resolve_shorthand_day(
            node=start,
            inherited_month=last_month,
            inherited_year=start_inherited_year,
            ctx=ctx,
            check_bounds=False,
        )
    else:
        start_res = _resolve_endpoint(
            endpoint=start,
            ctx=ctx,
            check_bounds=False,
            override_year=start_override_year,
        )

    if start_res.issue is not None:
        return _DateRangeResolution(
            dates=(),
            next_month=start_res.inherited_month,
            next_explicit_year=start_res.explicit_year,
            issues=(start_res.issue,),
        )
    assert start_res.resolved_date is not None
    start_date = start_res.resolved_date
    start_has_explicit_year = start_res.explicit_year is not None or isinstance(start, IsoDateEndpoint)

    if isinstance(end, ShorthandDayNode):
        if start_res.inherited_month is None:
            return _DateRangeResolution(
                dates=(),
                next_month=None,
                next_explicit_year=None,
                issues=(ctx.issue(code=AvailabilityParseIssueCode.SYNTAX_ERROR, token=end.raw),),
            )
        end_effective_year = end.year if end.year is not None else start_date.year
        end_res = _resolve_month_day_date(
            month=start_res.inherited_month,
            day=end.day,
            day_digits=end.day_digits,
            raw=end.raw,
            explicit_year=end_effective_year,
            expected_weekday=None,
            check_bounds=False,
            ctx=ctx,
        )
        next_month: int | None = start_res.inherited_month
        next_explicit_year = end.year if end.year is not None else start_res.explicit_year
    else:
        end_override_year: int | None = None
        propagate_explicit_year = False
        if isinstance(end, MonthDateEndpoint) and end.year is None:
            if start_has_explicit_year:
                end_override_year = start_date.year + 1 if end.month < start_date.month else start_date.year
                propagate_explicit_year = True
            elif end.month == start_date.month:
                end_override_year = start_date.year
            else:
                _, inferred_issue = _resolve_inferred_month_day(
                    month=end.month,
                    day=end.day,
                    token=end.raw,
                    ctx=ctx,
                )
                if inferred_issue is not None and (
                    inferred_issue.code is not AvailabilityParseIssueCode.INVALID_CALENDAR_DATE
                    or (end.month, end.day) == (2, 29)
                ):
                    end_override_year = start_date.year + 1 if end.month < start_date.month else start_date.year

        end_res = _resolve_endpoint(
            endpoint=end,
            ctx=ctx,
            check_bounds=False,
            override_year=end_override_year,
        )
        next_month = end_res.inherited_month
        if isinstance(end, MonthDateEndpoint) and end.year is None and not propagate_explicit_year:
            next_explicit_year = None
        else:
            next_explicit_year = end_res.explicit_year

    if end_res.issue is not None:
        return _DateRangeResolution(
            dates=(),
            next_month=next_month,
            next_explicit_year=next_explicit_year,
            issues=(end_res.issue,),
        )
    assert end_res.resolved_date is not None
    end_date = end_res.resolved_date

    if end_date < start_date:
        return _DateRangeResolution(
            dates=(),
            next_month=next_month,
            next_explicit_year=next_explicit_year,
            issues=(
                ctx.issue(
                    code=AvailabilityParseIssueCode.INVALID_DATE_RANGE,
                    start_token=start.raw,
                    end_token=end.raw,
                ),
            ),
        )

    span_days = (end_date - start_date).days + 1
    if span_days > ctx.max_date_range_days:
        return _DateRangeResolution(
            dates=(),
            next_month=next_month,
            next_explicit_year=next_explicit_year,
            issues=(
                ctx.issue(
                    code=AvailabilityParseIssueCode.DATE_RANGE_TOO_LONG,
                    start_token=start.raw,
                    end_token=end.raw,
                    limit=ctx.max_date_range_days,
                    actual_count=span_days,
                ),
            ),
        )

    start_bound_issue = _check_date_bounds(resolved=start_date, token=start.raw, ctx=ctx)
    end_bound_issue = _check_date_bounds(resolved=end_date, token=end.raw, ctx=ctx)
    if start_bound_issue is not None and end_bound_issue is not None:
        if start_bound_issue.code == end_bound_issue.code:
            range_sep = node.sep_raw if node.sep_raw == "-" else f" {node.sep_raw} "
            range_issues: tuple[AvailabilityParseIssue, ...] = (
                ctx.issue(
                    code=start_bound_issue.code,
                    token=f"{start.raw}{range_sep}{end.raw}",
                    resolved_date=start_bound_issue.resolved_date,
                    limit=start_bound_issue.limit,
                ),
            )
        else:
            range_issues = (start_bound_issue, end_bound_issue)
    elif start_bound_issue is not None:
        range_issues = (start_bound_issue,)
    elif end_bound_issue is not None:
        range_issues = (end_bound_issue,)
    else:
        range_issues = ()

    if range_issues:
        return _DateRangeResolution(
            dates=(),
            next_month=next_month,
            next_explicit_year=next_explicit_year,
            issues=range_issues,
        )

    dates = tuple(start_date + timedelta(days=offset) for offset in range(span_days))
    return _DateRangeResolution(
        dates=dates,
        next_month=next_month,
        next_explicit_year=next_explicit_year,
        issues=(),
    )


def _resolve_relative_weekend(
    *,
    node: RelativeWeekendNode,
    ctx: DateResolutionContext,
) -> tuple[tuple[date, ...], tuple[AvailabilityParseIssue, ...]]:
    """Resolves `this weekend` or `next weekend` to concrete Sat/Sun dates within horizon bounds."""
    if not node.force_next_week and ctx.local_today.weekday() == Weekday.SUN:
        candidates: tuple[date, ...] = (ctx.local_today,)
    else:
        sat_delta = (Weekday.SAT - ctx.local_today.weekday()) % DAYS_PER_WEEK
        if node.force_next_week and sat_delta == 0:
            sat_delta = DAYS_PER_WEEK
        sat = ctx.local_today + timedelta(days=sat_delta)
        candidates = (sat, sat + timedelta(days=1))

    for candidate in candidates:
        bound_issue = _check_date_bounds(resolved=candidate, token=node.raw, ctx=ctx)
        if bound_issue is not None:
            return (), (bound_issue,)
    return candidates, ()


def resolve_date_items(
    *,
    date_items: tuple[DateItemNode, ...],
    ctx: DateResolutionContext,
) -> tuple[tuple[date, ...], list[AvailabilityParseIssue]]:
    """Resolves parsed date items into deduplicated ordered calendar dates and diagnostic issues."""
    ordered_dates: list[date] = []
    seen_dates: set[date] = set()
    issues: list[AvailabilityParseIssue] = []
    last_month: int | None = None
    last_explicit_year: int | None = None

    for item in date_items:
        if isinstance(item, RelativeWeekendNode):
            weekend_dates, weekend_issues = _resolve_relative_weekend(node=item, ctx=ctx)
            last_month = None
            last_explicit_year = None
            if weekend_issues:
                issues.extend(weekend_issues)
            else:
                for d in weekend_dates:
                    if d not in seen_dates:
                        seen_dates.add(d)
                        ordered_dates.append(d)
            continue

        if isinstance(item, DateRangeNode):
            range_res = _resolve_date_range_node(
                node=item,
                last_month=last_month,
                last_explicit_year=last_explicit_year,
                ctx=ctx,
            )
            last_month = range_res.next_month
            last_explicit_year = range_res.next_explicit_year
            if range_res.issues:
                issues.extend(range_res.issues)
            else:
                for d in range_res.dates:
                    if d not in seen_dates:
                        seen_dates.add(d)
                        ordered_dates.append(d)
            continue

        inner = item.item
        if isinstance(inner, ShorthandDayNode):
            ep_res = _resolve_shorthand_day(
                node=inner,
                inherited_month=last_month,
                inherited_year=last_explicit_year,
                ctx=ctx,
            )
            last_explicit_year = ep_res.explicit_year
        else:
            ep_res = _resolve_endpoint(endpoint=inner, ctx=ctx)
            last_month = ep_res.inherited_month
            last_explicit_year = ep_res.explicit_year

        if ep_res.issue is not None:
            issues.append(ep_res.issue)
        elif ep_res.resolved_date is not None and ep_res.resolved_date not in seen_dates:
            seen_dates.add(ep_res.resolved_date)
            ordered_dates.append(ep_res.resolved_date)

    return tuple(ordered_dates), issues


def resolve_date_endpoint(
    *,
    endpoint: DateEndpoint,
    ctx: DateResolutionContext,
    check_bounds: bool = True,
    override_year: int | None = None,
) -> tuple[date | None, AvailabilityParseIssue | None]:
    """Resolves a single parsed `DateEndpoint` AST node into `(resolved_date, issue)`."""
    res = _resolve_endpoint(
        endpoint=endpoint,
        ctx=ctx,
        check_bounds=check_bounds,
        override_year=override_year,
    )
    return res.resolved_date, res.issue
