from enum import StrEnum
from typing import Annotated

from pydantic import BeforeValidator, Field

from data.common.validators import (
    DataInputModel,
    SnowflakeId,
    UniqueSnowflakes,
    UtcDatetime,
    build_field_error,
    unset_aware_before_validator,
)
from data.daily_levelup.constants import (
    DAILY_LEVELUP_MAX_ALLOWED_ROLES,
    DAILY_LEVELUP_MESSAGE_MAX_LENGTH,
)
from utils.text import normalize_multiline
from utils.types import UNSET, UnsetType


class DailyLevelupFieldErrorType(StrEnum):
    """Structured `PydanticCustomError` error types for daily level-up configuration fields."""

    MESSAGE_TOO_LONG = "daily_levelup_message_too_long"


def _coerce_daily_levelup_message_value(value: object, *, clear_on_blank: bool) -> str | None:
    # Step 1: Allow explicit None to clear the custom message back to default.
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("message must be a string or None")

    # Step 2: Strip invisible control/format characters and outer whitespace while keeping line breaks.
    cleaned = normalize_multiline(text=value)

    # Step 3: Either clear blank/invisible-only input to None or reject it, then enforce the length limit.
    if cleaned is None:
        if clear_on_blank:
            return None
        raise ValueError("message must be a non-empty string")
    if len(cleaned) > DAILY_LEVELUP_MESSAGE_MAX_LENGTH:
        raise build_field_error(
            error_type=DailyLevelupFieldErrorType.MESSAGE_TOO_LONG,
            message_template="message must be at most {max_length} characters",
            context={"max_length": DAILY_LEVELUP_MESSAGE_MAX_LENGTH},
        )
    return cleaned


def _coerce_daily_levelup_message(value: object) -> str | None:
    return _coerce_daily_levelup_message_value(value, clear_on_blank=False)


def _coerce_clearable_daily_levelup_message(value: object) -> str | None:
    return _coerce_daily_levelup_message_value(value, clear_on_blank=True)


AllowedRoleIds = Annotated[UniqueSnowflakes, Field(max_length=DAILY_LEVELUP_MAX_ALLOWED_ROLES)]
UnsetOrDailyLevelupMessage = Annotated[
    str | UnsetType | None,
    unset_aware_before_validator(_coerce_daily_levelup_message),
]
ClearableDailyLevelupMessage = Annotated[
    str | None,
    BeforeValidator(_coerce_clearable_daily_levelup_message),
]


class GetDailyLevelupConfigInput(DataInputModel):
    """Validated input parameters for fetching a server's daily level-up configuration."""

    server_id: SnowflakeId


class DeleteDailyLevelupConfigInput(DataInputModel):
    """Validated input parameters for deleting a server's daily level-up configuration."""

    server_id: SnowflakeId


class UpdateDailyLevelupConfigInput(DataInputModel):
    """Validated input parameters for upserting or partially updating a daily level-up configuration."""

    server_id: SnowflakeId
    curr_time: UtcDatetime
    channel_id: SnowflakeId | UnsetType | None = UNSET
    message: UnsetOrDailyLevelupMessage = UNSET
    allowed_role_ids: AllowedRoleIds | UnsetType = UNSET
    show_streaks: bool | UnsetType = UNSET
