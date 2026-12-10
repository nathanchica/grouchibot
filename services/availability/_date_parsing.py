import re
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Final

from services.availability.errors import (
    AvailabilityParseIssue,
    AvailabilityParseIssueCode,
)
from services.availability.types import (
    MONTH_ABBREVS,
    WEEKDAY_ABBREVS,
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

MONTH_PATTERN_ALTS: Final[str] = "|".join(
    alias if alias in _FULL_MONTH_NAMES else rf"{alias}\.?" for alias in sorted(MONTH_ALIAS_MAP, key=len, reverse=True)
)

WEEKDAY_COMMA_FOLLOW_ALTS: Final[str] = (
    rf"(?:(?:{MONTH_PATTERN_ALTS})|\d{{4}}-\d{{1,2}}-\d{{1,2}}"
    rf"|\d+(?:st|nd|rd|th)?[ \t]+(?:{MONTH_PATTERN_ALTS}))(?![A-Za-z0-9])"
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


DateEndpoint = MonthDateEndpoint | IsoDateEndpoint | RelativeDayEndpoint | RejectedDateEndpoint
DATE_ENDPOINT_TYPES: Final[tuple[type[DateEndpoint], ...]] = (
    MonthDateEndpoint,
    IsoDateEndpoint,
    RelativeDayEndpoint,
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


DateItemNode = DateSingleNode | DateRangeNode


@dataclass(frozen=True, slots=True)
class DateResolutionContext:
    """Shared calendar bounds and physical line context for resolving date AST nodes."""

    local_today: date
    horizon_end: date
    max_horizon_days: int
    max_date_range_days: int
    line_number: int
    raw_line: str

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
        )

    if d_next is not None and d_next <= ctx.horizon_end:
        return d_next, None

    if (month, day) == (2, 29):
        if d_next is not None:
            return d_next, ctx.issue(
                code=AvailabilityParseIssueCode.DATE_OUT_OF_RANGE,
                token=token,
                resolved_date=d_next,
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
