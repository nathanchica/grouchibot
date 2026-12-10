from collections.abc import Sequence
from datetime import date
from typing import Annotated

from pydantic import AfterValidator, BeforeValidator, Field, model_validator

from data.availability.constants import (
    AVAILABILITY_SLOT_MINUTES,
    DAYS_PER_WEEK,
    MAX_OVERRIDE_END_MINUTE,
    MINUTES_PER_DAY,
    AvailabilityClearScope,
    AvailabilityOverrideMode,
)
from data.availability.types import (
    AvailabilityOverride,
    OverrideAvailabilityWindow,
    WeeklyAvailabilityWindow,
)
from data.common.errors import UserAvailabilityOverrideSpanError
from data.common.validators import (
    DataInputModel,
    FromAttributesInputModel,
    PlainDate,
    SnowflakeId,
    UniqueSnowflakes,
    UtcDatetime,
    coerce_non_string_iterable,
    str_enum_validator,
)

OverrideModeField = Annotated[AvailabilityOverrideMode, str_enum_validator(AvailabilityOverrideMode)]
ClearScopeField = Annotated[AvailabilityClearScope, str_enum_validator(AvailabilityClearScope)]


def _coerce_date_iterable(value: object) -> tuple[object, ...]:
    return coerce_non_string_iterable(value, error_message="override_dates must be an iterable of dates")


def _dedupe_sorted_dates(dates: tuple[date, ...]) -> tuple[date, ...]:
    return tuple(sorted(set(dates)))


UniquePlainDates = Annotated[
    tuple[PlainDate, ...],
    BeforeValidator(_coerce_date_iterable),
    AfterValidator(_dedupe_sorted_dates),
]


def coalesce_weekly_windows(
    *,
    windows: Sequence[WeeklyAvailabilityWindow],
) -> tuple[WeeklyAvailabilityWindow, ...]:
    """Sorts and merges overlapping or adjacent weekly windows within each weekday."""
    if not windows:
        return ()

    sorted_windows = sorted(
        windows,
        key=lambda w: (w.day_of_week, w.start_minute, w.end_minute),
    )
    merged: list[WeeklyAvailabilityWindow] = []
    for window in sorted_windows:
        if merged and merged[-1].day_of_week == window.day_of_week and window.start_minute <= merged[-1].end_minute:
            prev = merged[-1]
            merged[-1] = WeeklyAvailabilityWindow(
                day_of_week=prev.day_of_week,
                start_minute=prev.start_minute,
                end_minute=max(prev.end_minute, window.end_minute),
            )
        else:
            merged.append(window)
    return tuple(merged)


def coalesce_override_windows(
    *,
    windows: Sequence[OverrideAvailabilityWindow],
    override_date: date | None = None,
) -> tuple[OverrideAvailabilityWindow, ...]:
    """Sorts and merges overlapping or adjacent override windows, enforcing the 24-hour max span."""
    if not windows:
        return ()

    sorted_windows = sorted(windows, key=lambda w: (w.start_minute, w.end_minute))
    merged: list[OverrideAvailabilityWindow] = []
    for window in sorted_windows:
        if window.end_minute - window.start_minute > MINUTES_PER_DAY:
            raise UserAvailabilityOverrideSpanError(
                max_minutes=MINUTES_PER_DAY,
                override_date=override_date,
                merged=False,
            )
        if merged and window.start_minute <= merged[-1].end_minute:
            prev = merged[-1]
            new_end = max(prev.end_minute, window.end_minute)
            if new_end - prev.start_minute > MINUTES_PER_DAY:
                raise UserAvailabilityOverrideSpanError(
                    max_minutes=MINUTES_PER_DAY,
                    override_date=override_date,
                    merged=True,
                )
            merged[-1] = OverrideAvailabilityWindow(
                start_minute=prev.start_minute,
                end_minute=new_end,
            )
        else:
            merged.append(window)
    return tuple(merged)


class _MinuteWindowInput(FromAttributesInputModel):
    """Shared minute-range bounds and slot-granularity validation for availability windows."""

    start_minute: Annotated[int, Field(ge=0, lt=MINUTES_PER_DAY, multiple_of=AVAILABILITY_SLOT_MINUTES)]
    end_minute: Annotated[int, Field(gt=0, le=MINUTES_PER_DAY, multiple_of=AVAILABILITY_SLOT_MINUTES)]

    @model_validator(mode="after")
    def _validate_window_span(self) -> "_MinuteWindowInput":
        if self.end_minute <= self.start_minute:
            raise ValueError("end_minute must be greater than start_minute")
        if self.end_minute - self.start_minute > MINUTES_PER_DAY:
            raise ValueError(f"window duration cannot exceed {MINUTES_PER_DAY} minutes")
        return self


class WeeklyWindowItemInput(_MinuteWindowInput):
    """Validated recurring weekly availability window item."""

    day_of_week: Annotated[int, Field(ge=0, lt=DAYS_PER_WEEK)]

    def to_window(self) -> WeeklyAvailabilityWindow:
        """Converts this validated item into a `WeeklyAvailabilityWindow` DTO."""
        return WeeklyAvailabilityWindow(
            day_of_week=self.day_of_week,
            start_minute=self.start_minute,
            end_minute=self.end_minute,
        )


class OverrideWindowItemInput(_MinuteWindowInput):
    """Validated special-date availability window item."""

    end_minute: Annotated[int, Field(gt=0, le=MAX_OVERRIDE_END_MINUTE, multiple_of=AVAILABILITY_SLOT_MINUTES)]

    def to_window(self) -> OverrideAvailabilityWindow:
        """Converts this validated item into an `OverrideAvailabilityWindow` DTO."""
        return OverrideAvailabilityWindow(
            start_minute=self.start_minute,
            end_minute=self.end_minute,
        )


def _coerce_weekly_windows(value: object) -> tuple[WeeklyAvailabilityWindow, ...]:
    items = coerce_non_string_iterable(
        value,
        error_message="windows must be an iterable of WeeklyAvailabilityWindow entries",
    )
    validated = [WeeklyWindowItemInput.model_validate(item).to_window() for item in items]
    return coalesce_weekly_windows(windows=validated)


def _coerce_override_windows(value: object) -> tuple[OverrideAvailabilityWindow, ...]:
    items = coerce_non_string_iterable(
        value,
        error_message="windows must be an iterable of OverrideAvailabilityWindow entries",
    )
    validated = [OverrideWindowItemInput.model_validate(item).to_window() for item in items]
    return coalesce_override_windows(windows=validated)


NormalizedWeeklyWindows = Annotated[tuple[WeeklyAvailabilityWindow, ...], BeforeValidator(_coerce_weekly_windows)]
NormalizedOverrideWindows = Annotated[
    tuple[OverrideAvailabilityWindow, ...],
    BeforeValidator(_coerce_override_windows),
]


class AvailabilityOverrideItemInput(FromAttributesInputModel):
    """Validated special-date availability override item."""

    override_date: PlainDate
    override_mode: OverrideModeField
    windows: NormalizedOverrideWindows = ()

    @model_validator(mode="after")
    def _validate_mode_windows(self) -> "AvailabilityOverrideItemInput":
        if self.override_mode == AvailabilityOverrideMode.ADD and not self.windows:
            raise ValueError("ADD override must include at least one window")
        return self

    def to_override(self) -> AvailabilityOverride:
        """Converts this validated item into an `AvailabilityOverride` DTO."""
        return AvailabilityOverride(
            override_date=self.override_date,
            override_mode=self.override_mode,
            windows=self.windows,
        )


def _coerce_availability_overrides(value: object) -> tuple[AvailabilityOverride, ...]:
    items = coerce_non_string_iterable(
        value,
        error_message="overrides must be an iterable of AvailabilityOverride entries",
    )
    validated: list[AvailabilityOverride] = []
    seen_dates: set[date] = set()
    for item in items:
        parsed = AvailabilityOverrideItemInput.model_validate(item)
        if parsed.override_date in seen_dates:
            raise ValueError(f"Duplicate override_date: {parsed.override_date.isoformat()}")
        seen_dates.add(parsed.override_date)
        validated.append(parsed.to_override())
    return tuple(sorted(validated, key=lambda o: o.override_date))


NormalizedAvailabilityOverrides = Annotated[
    tuple[AvailabilityOverride, ...],
    BeforeValidator(_coerce_availability_overrides),
]


class GetUserAvailabilityInput(DataInputModel):
    """Validated input parameters for fetching a single user's availability snapshot."""

    user_id: SnowflakeId
    use_cache: bool = True


class GetAllUsersAvailabilityInput(DataInputModel):
    """Validated input parameters for batch-fetching all users' availability snapshots."""

    override_start_date: PlainDate | None = None
    override_end_date: PlainDate | None = None

    @model_validator(mode="after")
    def _validate_date_range(self) -> "GetAllUsersAvailabilityInput":
        if (
            self.override_start_date is not None
            and self.override_end_date is not None
            and self.override_start_date > self.override_end_date
        ):
            raise ValueError("override_start_date must be on or before override_end_date")
        return self


class GetUsersAvailabilityInput(GetAllUsersAvailabilityInput):
    """Validated input parameters for batch-fetching multiple users' availability snapshots."""

    user_ids: UniqueSnowflakes


class ReplaceWeeklyAvailabilityInput(DataInputModel):
    """Validated input parameters for replacing a user's recurring weekly windows."""

    user_id: SnowflakeId
    windows: NormalizedWeeklyWindows
    curr_time: UtcDatetime


class ReplaceAvailabilityOverridesInput(DataInputModel):
    """Validated input parameters for replacing all special-date overrides for a user."""

    user_id: SnowflakeId
    overrides: NormalizedAvailabilityOverrides
    curr_time: UtcDatetime


class UpsertAvailabilityOverridesInput(DataInputModel):
    """Validated input parameters for upserting one or more special-date overrides."""

    user_id: SnowflakeId
    overrides: Annotated[NormalizedAvailabilityOverrides, Field(min_length=1)]
    curr_time: UtcDatetime
    merge_add: bool = True
    prune_before_date: PlainDate | None = None

    @model_validator(mode="after")
    def _validate_incoming_not_pruned(self) -> "UpsertAvailabilityOverridesInput":
        if self.prune_before_date is not None:
            earliest = self.overrides[0]
            if earliest.override_date < self.prune_before_date:
                raise ValueError(
                    f"override_date {earliest.override_date.isoformat()} cannot precede "
                    f"prune_before_date {self.prune_before_date.isoformat()}"
                )
        return self


class UpdateAvailabilityOverrideModesInput(DataInputModel):
    """Validated input parameters for updating `override_mode` on existing override dates."""

    user_id: SnowflakeId
    override_dates: Annotated[UniquePlainDates, Field(min_length=1)]
    override_mode: OverrideModeField
    curr_time: UtcDatetime


class ClearUserAvailabilityInput(DataInputModel):
    """Validated input parameters for clearing weekly, special, or all availability data."""

    user_id: SnowflakeId
    curr_time: UtcDatetime
    scope: ClearScopeField = AvailabilityClearScope.ALL


class DeleteExpiredAvailabilityOverridesInput(DataInputModel):
    """Validated input parameters for sweeping expired availability overrides."""

    cutoff_date: PlainDate
