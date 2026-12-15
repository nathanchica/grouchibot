from typing import Annotated

from pydantic import Field

from data.common.types import UNSET, UnsetType
from data.common.validators import (
    DataInputModel,
    SnowflakeId,
    UniqueSnowflakes,
    UtcDatetime,
    normalize_multiline,
    unset_aware_before_validator,
)
from data.daily_levelup.constants import (
    DAILY_LEVELUP_MAX_ALLOWED_ROLES,
    DAILY_LEVELUP_MESSAGE_MAX_LENGTH,
)


def _coerce_daily_levelup_message(value: object) -> str | None:
    # Step 1: Allow explicit None to clear the custom message back to default.
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("message must be a string or None")

    # Step 2: Strip invisible control/format characters and outer whitespace while keeping line breaks.
    cleaned = normalize_multiline(text=value)

    # Step 3: Reject blank or invisible-only strings and enforce the column character limit.
    if cleaned is None:
        raise ValueError("message must be a non-empty string")
    if len(cleaned) > DAILY_LEVELUP_MESSAGE_MAX_LENGTH:
        raise ValueError(f"message must be at most {DAILY_LEVELUP_MESSAGE_MAX_LENGTH} characters")
    return cleaned


AllowedRoleIds = Annotated[UniqueSnowflakes, Field(max_length=DAILY_LEVELUP_MAX_ALLOWED_ROLES)]
UnsetOrDailyLevelupMessage = Annotated[
    str | UnsetType | None,
    unset_aware_before_validator(_coerce_daily_levelup_message),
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
