from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from typing import Literal, Self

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


class AvailabilityErrorCode(StrEnum):
    """Domain-specific error codes for the availability feature."""

    INPUT_TOO_LONG = "availability_input_too_long"
    TOO_MANY_RULES = "availability_too_many_rules"
    TOO_MANY_OVERRIDE_DATES = "availability_too_many_override_dates"
    INVALID_SCHEDULE = "availability_invalid_schedule"


@dataclass(frozen=True, slots=True)
class AvailabilityErrorContext:
    """Structured metadata attached to availability domain errors."""

    issues: tuple[AvailabilityParseIssue, ...] = ()
    limit: int | None = None
    actual_count: int | None = None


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
