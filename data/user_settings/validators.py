import re
from functools import lru_cache
from typing import Annotated
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

from pydantic import BeforeValidator

from data.common.types import UNSET, UnsetType
from data.common.validators import DataInputModel, SnowflakeId, UtcDatetime
from data.user_settings.constants import (
    EXCLUDED_IANA_TIMEZONES,
    USER_TIMEZONE_MAX_LENGTH,
    USER_TIMEZONE_PATTERN,
)

_TIMEZONE_PATTERN_RE = re.compile(USER_TIMEZONE_PATTERN)


@lru_cache(maxsize=1)
def _get_iana_timezone_map() -> dict[str, str]:
    return {
        tz.lower(): tz
        for tz in sorted(available_timezones())
        if tz not in EXCLUDED_IANA_TIMEZONES
        and len(tz) <= USER_TIMEZONE_MAX_LENGTH
        and _TIMEZONE_PATTERN_RE.fullmatch(tz) is not None
    }


def _coerce_iana_timezone(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("timezone must be a valid IANA timezone string")

    stripped = value.strip()
    if not stripped or len(stripped) > USER_TIMEZONE_MAX_LENGTH:
        raise ValueError(f"timezone must be a non-empty IANA timezone (max {USER_TIMEZONE_MAX_LENGTH} characters)")

    canonical = _get_iana_timezone_map().get(stripped.lower())
    if canonical is None:
        raise ValueError(f"Unsupported IANA timezone: {value!r}")

    try:
        ZoneInfo(canonical)
    except ZoneInfoNotFoundError as err:
        raise ValueError(f"Unsupported IANA timezone: {value!r}") from err

    return canonical


IanaTimezone = Annotated[str, BeforeValidator(_coerce_iana_timezone)]


class GetUserSettingsInput(DataInputModel):
    """Validated input parameters for fetching a user's settings."""

    user_id: SnowflakeId
    use_cache: bool = True


class UpdateUserSettingsInput(DataInputModel):
    """Validated input parameters for upserting or partially updating a user's settings."""

    user_id: SnowflakeId
    curr_time: UtcDatetime
    timezone: IanaTimezone | UnsetType | None = UNSET


class DeleteUserSettingsInput(DataInputModel):
    """Validated input parameters for deleting a user's settings."""

    user_id: SnowflakeId
