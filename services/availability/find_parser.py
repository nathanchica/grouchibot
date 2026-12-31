from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Final, NoReturn, assert_never, cast
from zoneinfo import ZoneInfo

from lark import Lark, Token, Transformer, UnexpectedInput

from data.common.validators import ensure_utc_datetime
from services.availability._date_parsing import (
    DATE_ENDPOINT_GRAMMAR_RULES,
    DATE_ENDPOINT_TYPES,
    DateEndpoint,
    DateEndpointTransformerMixin,
    DateResolutionContext,
    build_date_endpoint_terminals,
    resolve_date_endpoint,
)
from services.availability._time_parsing import (
    AT_PATTERN,
    ON_PATTERN,
    SINGULAR_DAY_PATTERN_ALTS,
    TIME_12H_PATTERN,
    TIME_ATOM_TYPES,
    TIME_COLON_PATTERN,
    TIME_WORD_PATTERN,
    TimeAtom,
    TimeAtomTransformerMixin,
    clean_schedule_text,
    extract_syntax_error_token,
    normalize_weekday_token,
    resolve_time_atom_to_minutes,
)
from services.availability.errors import (
    AvailabilityError,
    AvailabilityFindTimeReason,
    AvailabilityParseIssue,
    AvailabilityParseIssueCode,
)
from services.availability.projection import resolve_local_wall_time_to_utc
from services.availability.types import (
    AVAILABILITY_OVERRIDE_MAX_HORIZON_DAYS,
    DAYS_PER_WEEK,
    MAX_FIND_WHEN_INPUT_LENGTH,
    MIN_FIND_OFFSET_SECONDS,
    SECONDS_PER_DAY,
    ParsedFindTime,
    Weekday,
    coerce_zoneinfo,
)
from utils.duration import DurationErrorCode, InvalidDurationError, parse_duration
from utils.validation import require_positive_int

_ISSUE_TO_FIND_REASON: Final[dict[AvailabilityParseIssueCode, AvailabilityFindTimeReason]] = {
    AvailabilityParseIssueCode.AMBIGUOUS_NUMERIC_DATE: AvailabilityFindTimeReason.AMBIGUOUS_NUMERIC_DATE,
    AvailabilityParseIssueCode.INVALID_CALENDAR_DATE: AvailabilityFindTimeReason.INVALID_CALENDAR_DATE,
    AvailabilityParseIssueCode.PAST_DATE: AvailabilityFindTimeReason.PAST_TIME,
    AvailabilityParseIssueCode.DATE_OUT_OF_RANGE: AvailabilityFindTimeReason.OUT_OF_RANGE,
    AvailabilityParseIssueCode.WEEKDAY_DATE_MISMATCH: AvailabilityFindTimeReason.WEEKDAY_DATE_MISMATCH,
    AvailabilityParseIssueCode.INVALID_TIME_VALUE: AvailabilityFindTimeReason.INVALID_TIME_VALUE,
    AvailabilityParseIssueCode.INVALID_START_2400: AvailabilityFindTimeReason.INVALID_TIME_2400,
    AvailabilityParseIssueCode.MISSING_MERIDIEM: AvailabilityFindTimeReason.MISSING_MERIDIEM,
}

FIND_TIME_GRAMMAR: Final[str] = rf"""
    ?start: query

    ?query: _AT? time_atom -> bare_time
          | _ON? day_target _COMMA? _AT? time_atom -> target_and_time
          | _ON? day_target -> target_only
          | _AT? explicit_time_atom _COMMA? _ON? day_target -> time_and_target

    ?day_target: date_endpoint_core
               | NEXT WEEKDAY -> next_weekday
               | THIS WEEKDAY -> this_weekday
               | WEEKDAY -> bare_weekday

{DATE_ENDPOINT_GRAMMAR_RULES}

    // Match "12 noon" / "12:00 midnight" in the grammar so day numbers like "Dec 12 noon" aren't stolen.
    ?explicit_time_atom: TIME_12H -> time_12h
                       | TIME_COLON -> time_colon
                       | TIME_WORD -> time_word
                       | INT TIME_WORD -> prefixed_time_word
                       | TIME_COLON TIME_WORD -> prefixed_time_word

    ?time_atom: explicit_time_atom
              | INT -> time_bare

{build_date_endpoint_terminals(weekday_alts=SINGULAR_DAY_PATTERN_ALTS)}
    NEXT.5: /(?<![A-Za-z0-9])next(?![A-Za-z0-9])/i
    THIS.5: /(?<![A-Za-z0-9])this(?![A-Za-z0-9])/i
    _AT.5: {AT_PATTERN}
    _ON.5: {ON_PATTERN}
    TIME_WORD.3: {TIME_WORD_PATTERN}
    TIME_12H.3: {TIME_12H_PATTERN}
    TIME_COLON.3: {TIME_COLON_PATTERN}
    _COMMA: ","

    %ignore /[ \t]+/
"""


@dataclass(frozen=True, slots=True)
class _WeekdayTarget:
    raw: str
    weekday: Weekday
    force_next_week: bool = False


@dataclass(frozen=True, slots=True)
class _FindBareTime:
    time_atom: TimeAtom


@dataclass(frozen=True, slots=True)
class _FindTargetOnly:
    target: DateEndpoint | _WeekdayTarget


@dataclass(frozen=True, slots=True)
class _FindTargetAndTime:
    target: DateEndpoint | _WeekdayTarget
    time_atom: TimeAtom


_FindQueryNode = _FindBareTime | _FindTargetOnly | _FindTargetAndTime
_TARGET_NODE_TYPES: Final = (*DATE_ENDPOINT_TYPES, _WeekdayTarget)


class _FindTimeTransformer(
    DateEndpointTransformerMixin,
    TimeAtomTransformerMixin,
    Transformer[Token, _FindQueryNode],
):
    """Reduces LALR `<when>` tokens into typed internal find-query AST nodes."""

    def _build_weekday_target(
        self,
        *,
        wd_raw: str,
        prefix: str | None = None,
        force_next_week: bool = False,
    ) -> _WeekdayTarget:
        wd_clean = wd_raw.strip()
        raw = f"{prefix.strip()} {wd_clean}" if prefix is not None else wd_clean
        return _WeekdayTarget(
            raw=raw,
            weekday=normalize_weekday_token(text=wd_clean),
            force_next_week=force_next_week,
        )

    def bare_weekday(self, items: list[Token]) -> _WeekdayTarget:
        return self._build_weekday_target(wd_raw=items[0].value)

    def this_weekday(self, items: list[Token]) -> _WeekdayTarget:
        return self._build_weekday_target(wd_raw=items[1].value, prefix=items[0].value)

    def next_weekday(self, items: list[Token]) -> _WeekdayTarget:
        return self._build_weekday_target(wd_raw=items[1].value, prefix=items[0].value, force_next_week=True)

    def bare_time(self, items: list[object]) -> _FindBareTime:
        (atom,) = items
        assert isinstance(atom, TIME_ATOM_TYPES)
        return _FindBareTime(time_atom=atom)

    def target_only(self, items: list[object]) -> _FindTargetOnly:
        (target,) = items
        assert isinstance(target, _TARGET_NODE_TYPES)
        return _FindTargetOnly(target=target)

    def target_and_time(self, items: list[object]) -> _FindTargetAndTime:
        target, atom = items
        assert isinstance(target, _TARGET_NODE_TYPES)
        assert isinstance(atom, TIME_ATOM_TYPES)
        return _FindTargetAndTime(target=target, time_atom=atom)

    def time_and_target(self, items: list[object]) -> _FindTargetAndTime:
        atom, target = items
        assert isinstance(atom, TIME_ATOM_TYPES)
        assert isinstance(target, _TARGET_NODE_TYPES)
        return _FindTargetAndTime(target=target, time_atom=atom)


_FIND_TIME_LARK_PARSER: Final[Lark] = Lark(
    FIND_TIME_GRAMMAR,
    parser="lalr",
    start="start",
    transformer=_FindTimeTransformer(),
)


@dataclass(frozen=True, slots=True)
class _FindResolutionContext:
    now_utc: datetime
    tz: ZoneInfo
    local_today: date
    horizon_end: date
    max_horizon_days: int
    normalized_query: str
    date_ctx: DateResolutionContext


def _resolve_local_datetime_to_utc(
    *,
    target_date: date,
    minute_of_day: int,
    tz: ZoneInfo,
    now_utc: datetime,
) -> datetime:
    hour, minute = divmod(minute_of_day, 60)
    naive = datetime(target_date.year, target_date.month, target_date.day, hour, minute)
    utc0 = resolve_local_wall_time_to_utc(naive=naive, tz=tz, is_end=False)
    utc1 = resolve_local_wall_time_to_utc(naive=naive, tz=tz, is_end=True)
    if utc0 != utc1 and utc0 < now_utc <= utc1:
        return utc1
    return utc0


def _error_from_parse_issue(
    *,
    issue: AvailabilityParseIssue,
    fallback_token: str | None = None,
) -> AvailabilityError:
    reason = _ISSUE_TO_FIND_REASON.get(issue.code, AvailabilityFindTimeReason.SYNTAX_ERROR)
    return AvailabilityError.invalid_find_time(
        reason=reason,
        token=issue.token if issue.token is not None else fallback_token,
        resolved_date=issue.resolved_date,
        limit=issue.limit,
    )


def _resolve_time_minutes(*, atom: TimeAtom, normalized_query: str) -> int:
    outcome = resolve_time_atom_to_minutes(
        atom=atom,
        is_start=True,
        line_number=1,
        raw_line=normalized_query,
        require_slot_granularity=False,
    )
    if isinstance(outcome, AvailabilityParseIssue):
        raise _error_from_parse_issue(issue=outcome, fallback_token=atom.raw)
    return outcome


def _parse_relative_offset(
    *,
    payload: str,
    now_utc: datetime,
    max_horizon_days: int,
) -> ParsedFindTime:
    cleaned_payload = payload.strip()
    try:
        delta = parse_duration(
            raw_duration=cleaned_payload,
            min_seconds=MIN_FIND_OFFSET_SECONDS,
            max_seconds=max_horizon_days * SECONDS_PER_DAY,
        )
    except InvalidDurationError as err:
        limit: int | None = None
        token = cleaned_payload
        match err.code:
            case DurationErrorCode.MISSING:
                reason = AvailabilityFindTimeReason.MISSING_DURATION
                token = "in"
            case DurationErrorCode.UNPARSEABLE:
                reason = AvailabilityFindTimeReason.INVALID_DURATION
            case DurationErrorCode.MISSING_UNIT:
                reason = AvailabilityFindTimeReason.MISSING_DURATION_UNIT
            case DurationErrorCode.NON_POSITIVE:
                reason = AvailabilityFindTimeReason.NON_POSITIVE_DURATION
            case DurationErrorCode.TOO_SHORT:
                reason = AvailabilityFindTimeReason.DURATION_TOO_SHORT
                limit = MIN_FIND_OFFSET_SECONDS
            case DurationErrorCode.TOO_LONG:
                reason = AvailabilityFindTimeReason.DURATION_TOO_LONG
                limit = max_horizon_days
            case _:
                assert_never(err.code)
        raise AvailabilityError.invalid_find_time(reason=reason, token=token, limit=limit) from err
    return ParsedFindTime(target_utc=now_utc + delta, is_now=False)


def _resolve_bare_time(*, time_atom: TimeAtom, ctx: _FindResolutionContext) -> ParsedFindTime:
    minute_of_day = _resolve_time_minutes(atom=time_atom, normalized_query=ctx.normalized_query)
    target_utc = _resolve_local_datetime_to_utc(
        target_date=ctx.local_today,
        minute_of_day=minute_of_day,
        tz=ctx.tz,
        now_utc=ctx.now_utc,
    )
    if target_utc < ctx.now_utc:
        target_utc = _resolve_local_datetime_to_utc(
            target_date=ctx.local_today + timedelta(days=1),
            minute_of_day=minute_of_day,
            tz=ctx.tz,
            now_utc=ctx.now_utc,
        )
    return ParsedFindTime(target_utc=target_utc, is_now=False)


def _resolve_target_only(*, target: DateEndpoint | _WeekdayTarget, ctx: _FindResolutionContext) -> NoReturn:
    if not isinstance(target, _WeekdayTarget):
        _, date_issue = resolve_date_endpoint(endpoint=target, ctx=ctx.date_ctx)
        if date_issue is not None:
            raise _error_from_parse_issue(issue=date_issue)
    raise AvailabilityError.invalid_find_time(
        reason=AvailabilityFindTimeReason.MISSING_TIME,
        token=target.raw,
    )


def _resolve_date_target(*, endpoint: DateEndpoint, time_atom: TimeAtom, ctx: _FindResolutionContext) -> ParsedFindTime:
    resolved_date, date_issue = resolve_date_endpoint(endpoint=endpoint, ctx=ctx.date_ctx)
    if date_issue is not None:
        raise _error_from_parse_issue(issue=date_issue)
    assert resolved_date is not None
    minute_of_day = _resolve_time_minutes(atom=time_atom, normalized_query=ctx.normalized_query)
    target_utc = _resolve_local_datetime_to_utc(
        target_date=resolved_date,
        minute_of_day=minute_of_day,
        tz=ctx.tz,
        now_utc=ctx.now_utc,
    )
    if target_utc < ctx.now_utc:
        raise AvailabilityError.invalid_find_time(
            reason=AvailabilityFindTimeReason.PAST_TIME,
            token=ctx.normalized_query,
            resolved_date=resolved_date,
        )
    return ParsedFindTime(target_utc=target_utc, is_now=False)


def _resolve_weekday_target(
    *,
    target: _WeekdayTarget,
    time_atom: TimeAtom,
    ctx: _FindResolutionContext,
) -> ParsedFindTime:
    minute_of_day = _resolve_time_minutes(atom=time_atom, normalized_query=ctx.normalized_query)
    delta_days = (target.weekday - ctx.local_today.weekday()) % DAYS_PER_WEEK
    if target.force_next_week and delta_days == 0:
        delta_days = DAYS_PER_WEEK
    candidate_date = ctx.local_today + timedelta(days=delta_days)
    target_utc = _resolve_local_datetime_to_utc(
        target_date=candidate_date,
        minute_of_day=minute_of_day,
        tz=ctx.tz,
        now_utc=ctx.now_utc,
    )
    if not target.force_next_week and delta_days == 0 and target_utc < ctx.now_utc:
        candidate_date = ctx.local_today + timedelta(days=DAYS_PER_WEEK)
        if candidate_date <= ctx.horizon_end:
            target_utc = _resolve_local_datetime_to_utc(
                target_date=candidate_date,
                minute_of_day=minute_of_day,
                tz=ctx.tz,
                now_utc=ctx.now_utc,
            )
    if candidate_date > ctx.horizon_end:
        raise AvailabilityError.invalid_find_time(
            reason=AvailabilityFindTimeReason.OUT_OF_RANGE,
            token=ctx.normalized_query,
            resolved_date=candidate_date,
            limit=ctx.max_horizon_days,
        )
    return ParsedFindTime(target_utc=target_utc, is_now=False)


def parse_availability_find_time(
    *,
    raw_when: str | None,
    now_utc: datetime,
    timezone: str | ZoneInfo,
    max_horizon_days: int = AVAILABILITY_OVERRIDE_MAX_HORIZON_DAYS,
    max_length: int = MAX_FIND_WHEN_INPUT_LENGTH,
) -> ParsedFindTime:
    """Parses availability find `<when>` text into a validated future/current UTC timestamp."""
    resolved_now_utc = ensure_utc_datetime(now_utc)
    tz = coerce_zoneinfo(timezone=timezone)
    max_horizon_int = require_positive_int(value=max_horizon_days, name="max_horizon_days")
    max_len = require_positive_int(value=max_length, name="max_length")

    if raw_when is None:
        return ParsedFindTime(target_utc=resolved_now_utc, is_now=True)
    if len(raw_when) > max_len:
        raise AvailabilityError.invalid_find_time(
            reason=AvailabilityFindTimeReason.TOO_LONG,
            limit=max_len,
            actual_count=len(raw_when),
        )

    cleaned = clean_schedule_text(raw_text=raw_when)
    normalized = " ".join(cleaned.split())
    lowered = normalized.lower()
    if not normalized or lowered == "now":
        return ParsedFindTime(target_utc=resolved_now_utc, is_now=True)

    if lowered == "in" or lowered.startswith("in "):
        return _parse_relative_offset(
            payload=normalized[2:],
            now_utc=resolved_now_utc,
            max_horizon_days=max_horizon_int,
        )

    try:
        # Lark's type stub returns ParseTree even when the inline transformer yields _FindQueryNode.
        parsed_node = cast(_FindQueryNode, _FIND_TIME_LARK_PARSER.parse(normalized))
    except UnexpectedInput as err:
        raise AvailabilityError.invalid_find_time(
            reason=AvailabilityFindTimeReason.SYNTAX_ERROR,
            token=extract_syntax_error_token(rule_text=normalized, err=err),
        ) from err

    local_today = resolved_now_utc.astimezone(tz).date()
    horizon_end = local_today + timedelta(days=max_horizon_int)
    find_ctx = _FindResolutionContext(
        now_utc=resolved_now_utc,
        tz=tz,
        local_today=local_today,
        horizon_end=horizon_end,
        max_horizon_days=max_horizon_int,
        normalized_query=normalized,
        date_ctx=DateResolutionContext(
            local_today=local_today,
            horizon_end=horizon_end,
            max_horizon_days=max_horizon_int,
            raw_line=normalized,
        ),
    )

    match parsed_node:
        case _FindBareTime(time_atom=atom):
            return _resolve_bare_time(time_atom=atom, ctx=find_ctx)
        case _FindTargetOnly(target=target):
            _resolve_target_only(target=target, ctx=find_ctx)
        case _FindTargetAndTime(target=target, time_atom=atom):
            if isinstance(target, _WeekdayTarget):
                return _resolve_weekday_target(target=target, time_atom=atom, ctx=find_ctx)
            return _resolve_date_target(endpoint=target, time_atom=atom, ctx=find_ctx)
        case _:
            assert_never(parsed_node)
