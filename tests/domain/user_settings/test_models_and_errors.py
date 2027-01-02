import pytest

from domain.timezone import InvalidTimezoneError, TimezoneErrorCode, get_timezone_info
from domain.user_settings.errors import UserSettingsError
from domain.user_settings.models import TimezoneClearImpact


def test_timezone_clear_impact_has_saved_availability() -> None:
    tz_info = get_timezone_info(iana="UTC")
    assert (
        TimezoneClearImpact(
            user_id=123,
            current_timezone="UTC",
            timezone_info=tz_info,
        ).has_saved_availability
        is False
    )
    assert (
        TimezoneClearImpact(
            user_id=123,
            current_timezone="UTC",
            timezone_info=tz_info,
            has_weekly_windows=True,
        ).has_saved_availability
        is True
    )
    assert (
        TimezoneClearImpact(
            user_id=123,
            current_timezone="UTC",
            timezone_info=tz_info,
            has_active_overrides=True,
        ).has_saved_availability
        is True
    )
    assert (
        TimezoneClearImpact(
            user_id=123,
            current_timezone="UTC",
            timezone_info=tz_info,
            has_any_availability_rows=True,
        ).has_saved_availability
        is False
    )


def test_user_settings_error_constructors() -> None:
    err = UserSettingsError.timezone(
        code=TimezoneErrorCode.AMBIGUOUS,
        raw_value="CST",
        suggestions=["America/Chicago", "Asia/Shanghai"],
    )
    assert err.code is TimezoneErrorCode.AMBIGUOUS
    assert err.context.raw_value == "CST"
    assert err.context.suggestions == ("America/Chicago", "Asia/Shanghai")

    tz_err = InvalidTimezoneError(
        code=TimezoneErrorCode.TOO_LONG,
        raw_value="x" * 10,
        max_length=100,
    )
    wrapped = UserSettingsError.from_timezone_error(error=tz_err)
    assert wrapped.code is TimezoneErrorCode.TOO_LONG
    assert wrapped.context == tz_err.context

    with pytest.raises(UserSettingsError):
        raise wrapped
