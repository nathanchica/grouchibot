from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from typing import Final, Literal, Self

from services.availability.types import (
    MAX_SCHEDULE_INPUT_LENGTH,
    MAX_SCHEDULE_RULES,
    USER_MAX_AVAILABILITY_OVERRIDES,
)
from services.errors import EMPTY_ERROR_CONTEXT, CommonErrorCode, EmptyErrorContext, ServiceError


class AvailabilityParseIssueCode(StrEnum):
    """Structured diagnostic codes for schedule text parsing and semantic validation errors."""

    EMPTY_RULE = "availability_parse_empty_rule"
    SYNTAX_ERROR = "availability_parse_syntax_error"
    MISSING_DAYS = "availability_parse_missing_days"
    MISSING_DATES = "availability_parse_missing_dates"
    MISSING_SCHEDULE = "availability_parse_missing_schedule"
    INCOMPLETE_TIME_RANGE = "availability_parse_incomplete_time_range"
    INVALID_TIME_VALUE = "availability_parse_invalid_time_value"
    INVALID_GRANULARITY = "availability_parse_invalid_granularity"
    INVALID_START_2400 = "availability_parse_invalid_start_2400"
    MISSING_MERIDIEM = "availability_parse_missing_meridiem"
    AMBIGUOUS_MERIDIEM_RANGE = "availability_parse_ambiguous_meridiem_range"
    ZERO_LENGTH_RANGE = "availability_parse_zero_length_range"
    UNAVAILABLE_KEYWORD_NOT_SUPPORTED = "availability_parse_unavailable_keyword_not_supported"
    WEEKDAY_NOT_ALLOWED_IN_SPECIAL = "availability_parse_weekday_not_allowed_in_special"
    AMBIGUOUS_NUMERIC_DATE = "availability_parse_ambiguous_numeric_date"
    INVALID_CALENDAR_DATE = "availability_parse_invalid_calendar_date"
    PAST_DATE = "availability_parse_past_date"
    DATE_OUT_OF_RANGE = "availability_parse_date_out_of_range"
    INVALID_DATE_RANGE = "availability_parse_invalid_date_range"
    DATE_RANGE_TOO_LONG = "availability_parse_date_range_too_long"
    WEEKDAY_DATE_MISMATCH = "availability_parse_weekday_date_mismatch"
    CONFLICTING_MODE_AND_OFF = "availability_parse_conflicting_mode_and_off"
    CONFLICTING_DATE_OVERRIDE = "availability_parse_conflicting_date_override"
    INVALID_DURATION = "availability_parse_invalid_duration"
    DURATION_OUT_OF_RANGE = "availability_parse_duration_out_of_range"
    INVALID_DURATION_GRANULARITY = "availability_parse_invalid_duration_granularity"
    OVERRIDE_SPAN_EXCEEDS_24H = "availability_parse_override_span_exceeds_24h"


@dataclass(frozen=True, slots=True)
class AvailabilityParseIssue:
    """Line-scoped diagnostic metadata for a single schedule parse failure."""

    line_number: int
    raw_line: str
    code: AvailabilityParseIssueCode
    token: str | None = None
    start_token: str | None = None
    end_token: str | None = None
    suggested_range: str | None = None
    resolved_date: date | None = None
    limit: int | None = None
    actual_count: int | None = None


class AvailabilityFindTimeReason(StrEnum):
    """Structured diagnostic reasons for `/availability find <when>` parse/validation failures."""

    TOO_LONG = "too_long"
    SYNTAX_ERROR = "syntax_error"
    MISSING_TIME = "missing_time"
    INVALID_TIME_VALUE = "invalid_time_value"
    INVALID_TIME_2400 = "invalid_time_2400"
    MISSING_MERIDIEM = "missing_meridiem"
    AMBIGUOUS_NUMERIC_DATE = "ambiguous_numeric_date"
    INVALID_CALENDAR_DATE = "invalid_calendar_date"
    WEEKDAY_DATE_MISMATCH = "weekday_date_mismatch"
    PAST_TIME = "past_time"
    OUT_OF_RANGE = "out_of_range"
    MISSING_DURATION = "missing_duration"
    INVALID_DURATION = "invalid_duration"
    MISSING_DURATION_UNIT = "missing_duration_unit"
    NON_POSITIVE_DURATION = "non_positive_duration"
    DURATION_TOO_SHORT = "duration_too_short"
    DURATION_TOO_LONG = "duration_too_long"


class AvailabilityErrorCode(StrEnum):
    """Domain-specific error codes for the availability feature."""

    INPUT_TOO_LONG = "availability_input_too_long"
    TOO_MANY_RULES = "availability_too_many_rules"
    TOO_MANY_OVERRIDE_DATES = "availability_too_many_override_dates"
    INVALID_SCHEDULE = "availability_invalid_schedule"
    INVALID_FIND_TIME = "availability_invalid_find_time"
    TIMEZONE_REQUIRED = "availability_timezone_required"
    BOT_TARGET = "availability_bot_target"
    MEMBER_NOT_FOUND = "availability_member_not_found"
    OVERRIDE_CAPACITY_REACHED = "availability_override_capacity_reached"
    OVERRIDE_NOT_FOUND = "availability_override_not_found"
    CANNOT_SWITCH_DAY_OFF_TO_ADD = "availability_cannot_switch_day_off_to_add"
    INVALID_OVERRIDE_MODE = "availability_invalid_override_mode"
    INVALID_CLEAR_SCOPE = "availability_invalid_clear_scope"
    PARSE_UNEXPECTED_ARGS = "availability_parse_unexpected_args"
    PARSE_UNKNOWN_ACTION = "availability_parse_unknown_action"
    PARSE_MULTIPLE_TARGETS = "availability_parse_multiple_targets"
    PARSE_ROLE_TARGET = "availability_parse_role_target"
    PARSE_MASS_MENTION_TARGET = "availability_parse_mass_mention_target"
    PARSE_INVALID_TARGET_USAGE = "availability_parse_invalid_target_usage"


_AVAILABILITY_PARSE_ERROR_CODES: Final[frozenset[AvailabilityErrorCode]] = frozenset(
    {
        AvailabilityErrorCode.PARSE_UNEXPECTED_ARGS,
        AvailabilityErrorCode.PARSE_UNKNOWN_ACTION,
        AvailabilityErrorCode.PARSE_MULTIPLE_TARGETS,
        AvailabilityErrorCode.PARSE_ROLE_TARGET,
        AvailabilityErrorCode.PARSE_MASS_MENTION_TARGET,
        AvailabilityErrorCode.PARSE_INVALID_TARGET_USAGE,
    }
)


@dataclass(frozen=True, slots=True)
class AvailabilityErrorContext:
    """Structured metadata attached to availability domain errors."""

    issues: tuple[AvailabilityParseIssue, ...] = ()
    limit: int | None = None
    actual_count: int | None = None
    current_count: int | None = None
    action: str | None = None
    token: str | None = None
    user_id: str | None = None
    missing_dates: tuple[date, ...] = ()
    find_reason: AvailabilityFindTimeReason | None = None
    resolved_date: date | None = None


AvailabilityCode = AvailabilityErrorCode | Literal[CommonErrorCode.GUILD_ONLY]
AvailabilityContext = AvailabilityErrorContext | EmptyErrorContext


class AvailabilityError(ServiceError[AvailabilityCode, AvailabilityContext]):
    """Domain and validation exception for availability commands and parsers."""

    @classmethod
    def guild_only(cls) -> Self:
        return cls(code=CommonErrorCode.GUILD_ONLY, context=EMPTY_ERROR_CONTEXT)

    @classmethod
    def input_too_long(
        cls,
        *,
        max_length: int = MAX_SCHEDULE_INPUT_LENGTH,
        actual_length: int | None = None,
    ) -> Self:
        return cls(
            code=AvailabilityErrorCode.INPUT_TOO_LONG,
            context=AvailabilityErrorContext(limit=max_length, actual_count=actual_length),
        )

    @classmethod
    def too_many_rules(
        cls,
        *,
        max_rules: int = MAX_SCHEDULE_RULES,
        actual_count: int | None = None,
    ) -> Self:
        return cls(
            code=AvailabilityErrorCode.TOO_MANY_RULES,
            context=AvailabilityErrorContext(limit=max_rules, actual_count=actual_count),
        )

    @classmethod
    def too_many_override_dates(
        cls,
        *,
        max_dates: int = USER_MAX_AVAILABILITY_OVERRIDES,
        actual_count: int | None = None,
    ) -> Self:
        return cls(
            code=AvailabilityErrorCode.TOO_MANY_OVERRIDE_DATES,
            context=AvailabilityErrorContext(limit=max_dates, actual_count=actual_count),
        )

    @classmethod
    def invalid_schedule(cls, *, issues: Sequence[AvailabilityParseIssue]) -> Self:
        resolved = tuple(issues)
        if not resolved:
            raise ValueError("issues must contain at least one AvailabilityParseIssue")
        return cls(
            code=AvailabilityErrorCode.INVALID_SCHEDULE,
            context=AvailabilityErrorContext(issues=resolved),
        )

    @classmethod
    def invalid_find_time(
        cls,
        *,
        reason: AvailabilityFindTimeReason,
        token: str | None = None,
        resolved_date: date | None = None,
        limit: int | None = None,
        actual_count: int | None = None,
    ) -> Self:
        return cls(
            code=AvailabilityErrorCode.INVALID_FIND_TIME,
            context=AvailabilityErrorContext(
                find_reason=reason,
                token=token,
                resolved_date=resolved_date,
                limit=limit,
                actual_count=actual_count,
            ),
        )

    @classmethod
    def timezone_required(cls, *, user_id: int | str | None = None, action: str | None = None) -> Self:
        return cls(
            code=AvailabilityErrorCode.TIMEZONE_REQUIRED,
            context=AvailabilityErrorContext(
                user_id=str(user_id) if user_id is not None else None,
                action=action,
            ),
        )

    @classmethod
    def bot_target(cls, *, user: object | None = None, action: str | None = None) -> Self:
        raw_id = getattr(user, "id", None) if user is not None else None
        return cls(
            code=AvailabilityErrorCode.BOT_TARGET,
            context=AvailabilityErrorContext(
                user_id=str(raw_id) if raw_id is not None else None,
                action=action,
            ),
        )

    @classmethod
    def member_not_found(cls, *, user_id: int | str, action: str = "view") -> Self:
        return cls(
            code=AvailabilityErrorCode.MEMBER_NOT_FOUND,
            context=AvailabilityErrorContext(user_id=str(user_id), action=action),
        )

    @classmethod
    def override_capacity_reached(
        cls,
        *,
        max_overrides: int = USER_MAX_AVAILABILITY_OVERRIDES,
        current_count: int | None = None,
        requested_count: int | None = None,
    ) -> Self:
        return cls(
            code=AvailabilityErrorCode.OVERRIDE_CAPACITY_REACHED,
            context=AvailabilityErrorContext(
                limit=max_overrides,
                current_count=current_count,
                actual_count=requested_count,
            ),
        )

    @classmethod
    def override_not_found(cls, *, missing_dates: Sequence[date] = ()) -> Self:
        return cls(
            code=AvailabilityErrorCode.OVERRIDE_NOT_FOUND,
            context=AvailabilityErrorContext(missing_dates=tuple(missing_dates)),
        )

    @classmethod
    def cannot_switch_day_off_to_add(cls) -> Self:
        return cls(
            code=AvailabilityErrorCode.CANNOT_SWITCH_DAY_OFF_TO_ADD,
            context=AvailabilityErrorContext(),
        )

    @classmethod
    def invalid_override_mode(cls, *, raw_mode: str | None = None) -> Self:
        return cls(
            code=AvailabilityErrorCode.INVALID_OVERRIDE_MODE,
            context=AvailabilityErrorContext(token=raw_mode),
        )

    @classmethod
    def invalid_clear_scope(cls, *, raw_scope: str | None = None) -> Self:
        return cls(
            code=AvailabilityErrorCode.INVALID_CLEAR_SCOPE,
            context=AvailabilityErrorContext(token=raw_scope),
        )

    @classmethod
    def parse(
        cls,
        *,
        code: AvailabilityErrorCode,
        action: str,
        token: str | None = None,
    ) -> Self:
        if code not in _AVAILABILITY_PARSE_ERROR_CODES:
            raise ValueError(f"Unsupported availability parse error code: {code!r}")
        return cls(
            code=code,
            context=AvailabilityErrorContext(action=action, token=token),
        )
