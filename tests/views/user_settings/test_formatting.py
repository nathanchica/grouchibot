from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from data.user_settings.models import UserSettings
from services.user_settings.errors import UserSettingsError
from services.user_settings.types import TimezoneClearImpact, UpdateTimezoneResult
from utils.timezone import TimezoneErrorCode, TimezoneInfo, get_timezone_info
from views.user_settings.formatting import (
    MAX_AUTOCOMPLETE_CHOICE_NAME_LENGTH,
    format_local_clock_time,
    format_mention_settings_redirect_message,
    format_timezone_autocomplete_label,
    format_timezone_clear_confirm_prompt,
    format_timezone_setting_display,
    format_timezone_updated_message,
    format_user_settings_error_message,
)


def test_format_local_clock_time_handles_am_pm_midnight_and_noon() -> None:
    tz = ZoneInfo("America/Los_Angeles")
    assert format_local_clock_time(local_time=datetime(2026, 1, 15, 0, 5, tzinfo=tz)) == "Thu, Jan 15, 12:05 AM"
    assert format_local_clock_time(local_time=datetime(2026, 1, 15, 9, 30, tzinfo=tz)) == "Thu, Jan 15, 9:30 AM"
    assert format_local_clock_time(local_time=datetime(2026, 1, 15, 12, 0, tzinfo=tz)) == "Thu, Jan 15, 12:00 PM"
    assert format_local_clock_time(local_time=datetime(2026, 1, 15, 17, 45, tzinfo=tz)) == "Thu, Jan 15, 5:45 PM"


def test_format_timezone_setting_display_unset_named_utc_and_numeric_abbr() -> None:
    assert format_timezone_setting_display(timezone_info=None) == "Not set"

    winter = datetime(2026, 1, 15, 18, 0, tzinfo=UTC)
    la_info = get_timezone_info(iana="America/Los_Angeles", curr_time=winter)
    la_display = format_timezone_setting_display(timezone_info=la_info)
    assert "`America/Los_Angeles` (Pacific Standard Time, `UTC-08:00`)" in la_display
    assert "\u2014" not in la_display
    assert "Current local time: **Thu, Jan 15, 10:00 AM PST**" in la_display

    utc_info = get_timezone_info(iana="UTC", curr_time=winter)
    utc_display = format_timezone_setting_display(timezone_info=utc_info)
    assert "`UTC` (Coordinated Universal Time, `UTC+00:00`)" in utc_display
    assert "Current local time: **Thu, Jan 15, 6:00 PM UTC**" in utc_display

    sg_info = get_timezone_info(iana="Asia/Singapore", curr_time=winter)
    assert sg_info.abbreviation.startswith("+")
    sg_display = format_timezone_setting_display(timezone_info=sg_info)
    assert "`Asia/Singapore` (Singapore Standard Time, `UTC+08:00`)" in sg_display
    assert "Current local time: **Fri, Jan 16, 2:00 AM**" in sg_display
    assert "+08**" not in sg_display


def test_format_timezone_updated_message_all_four_outcomes() -> None:
    winter = datetime(2026, 1, 15, 18, 0, tzinfo=UTC)
    la_info = get_timezone_info(iana="America/Los_Angeles", curr_time=winter)

    cleared_changed = UpdateTimezoneResult(
        settings=UserSettings(user_id=222, timezone=None),
        previous_timezone="America/Los_Angeles",
        timezone_info=None,
        changed=True,
    )
    assert format_timezone_updated_message(result=cleared_changed) == "Cleared your timezone setting."

    cleared_unchanged = UpdateTimezoneResult(
        settings=UserSettings(user_id=222, timezone=None),
        previous_timezone=None,
        timezone_info=None,
        changed=False,
    )
    assert format_timezone_updated_message(result=cleared_unchanged) == "Your timezone is already unset."

    set_changed = UpdateTimezoneResult(
        settings=UserSettings(user_id=222, timezone="America/Los_Angeles"),
        previous_timezone=None,
        timezone_info=la_info,
        changed=True,
    )
    assert (
        format_timezone_updated_message(result=set_changed)
        == "Updated your timezone to `America/Los_Angeles` (Pacific Standard Time, `UTC-08:00`)."
    )

    set_unchanged = UpdateTimezoneResult(
        settings=UserSettings(user_id=222, timezone="America/Los_Angeles"),
        previous_timezone="America/Los_Angeles",
        timezone_info=la_info,
        changed=False,
    )
    assert (
        format_timezone_updated_message(result=set_unchanged)
        == "Your timezone is already set to `America/Los_Angeles` (Pacific Standard Time, `UTC-08:00`)."
    )

    cleared_with_active_avail = UpdateTimezoneResult(
        settings=UserSettings(user_id=222, timezone=None),
        previous_timezone="America/Los_Angeles",
        timezone_info=None,
        changed=True,
        availability_cleared=True,
        active_availability_cleared=True,
    )
    assert (
        format_timezone_updated_message(result=cleared_with_active_avail)
        == "Cleared your timezone setting and deleted your saved availability."
    )

    set_with_avail = UpdateTimezoneResult(
        settings=UserSettings(user_id=222, timezone="America/Los_Angeles"),
        previous_timezone="UTC",
        timezone_info=la_info,
        changed=True,
        has_saved_availability=True,
    )
    assert "Your saved availability hours and special dates will now be interpreted in this timezone." in (
        format_timezone_updated_message(result=set_with_avail)
    )


def test_format_timezone_clear_confirm_prompt_variants() -> None:
    la_info = get_timezone_info(iana="America/Los_Angeles", curr_time=datetime(2026, 1, 15, 18, 0, tzinfo=UTC))

    weekly_only = TimezoneClearImpact(
        user_id=222,
        current_timezone="America/Los_Angeles",
        timezone_info=la_info,
        has_weekly_windows=True,
        has_active_overrides=False,
        has_any_availability_rows=True,
    )
    assert "your recurring weekly schedule" in format_timezone_clear_confirm_prompt(impact=weekly_only)
    assert "upcoming special hours" not in format_timezone_clear_confirm_prompt(impact=weekly_only)

    special_only = TimezoneClearImpact(
        user_id=222,
        current_timezone="America/Los_Angeles",
        timezone_info=la_info,
        has_weekly_windows=False,
        has_active_overrides=True,
        has_any_availability_rows=True,
    )
    assert "your upcoming special hours" in format_timezone_clear_confirm_prompt(impact=special_only)

    both = TimezoneClearImpact(
        user_id=222,
        current_timezone="America/Los_Angeles",
        timezone_info=la_info,
        has_weekly_windows=True,
        has_active_overrides=True,
        has_any_availability_rows=True,
    )
    both_text = format_timezone_clear_confirm_prompt(impact=both)
    assert "your recurring weekly schedule and your upcoming special hours" in both_text
    assert "`America/Los_Angeles`" in both_text


def test_format_timezone_autocomplete_label_normal_and_truncated() -> None:
    winter = datetime(2026, 1, 15, 18, 0, tzinfo=UTC)
    la_info = get_timezone_info(iana="America/Los_Angeles", curr_time=winter)
    assert format_timezone_autocomplete_label(info=la_info) == "America/Los_Angeles - Pacific Time (UTC-08:00)"

    long_info = TimezoneInfo(
        iana="America/Argentina/ComodRivadavia",
        display_name="Argentina Very Long Descriptive Timezone Name",
        generic_name="Argentina Extraordinarily Long Regional Generic Timezone Description That Exceeds Limit",
        abbreviation="ART",
        utc_offset="UTC-03:00",
        offset_minutes=-180,
        local_time=datetime(2026, 1, 15, 15, 0, tzinfo=UTC) - timedelta(hours=3),
    )
    truncated = format_timezone_autocomplete_label(info=long_info)
    assert len(truncated) == MAX_AUTOCOMPLETE_CHOICE_NAME_LENGTH
    assert truncated.endswith("...")


def test_format_mention_settings_redirect_message() -> None:
    assert format_mention_settings_redirect_message() == "Please use `/settings` to view or edit your user settings."


def test_format_user_settings_error_message_exhaustive_and_type_checks() -> None:
    missing_msg = format_user_settings_error_message(error=UserSettingsError.timezone(code=TimezoneErrorCode.MISSING))
    assert "America/Los_Angeles" in missing_msg

    too_long_msg = format_user_settings_error_message(
        error=UserSettingsError.timezone(code=TimezoneErrorCode.TOO_LONG, raw_value="x" * 64, max_length=100)
    )
    assert "max 100 characters" in too_long_msg

    not_found_with_suggestions = format_user_settings_error_message(
        error=UserSettingsError.timezone(
            code=TimezoneErrorCode.NOT_FOUND,
            raw_value="Tokoy",
            suggestions=("Asia/Tokyo",),
        )
    )
    assert "Did you mean: `Asia/Tokyo`?" in not_found_with_suggestions

    not_found_no_suggestions = format_user_settings_error_message(
        error=UserSettingsError.timezone(code=TimezoneErrorCode.NOT_FOUND, raw_value="zzz")
    )
    assert "Could not recognize timezone `zzz`" in not_found_no_suggestions
    assert "Did you mean" not in not_found_no_suggestions

    ambiguous_with_suggestions = format_user_settings_error_message(
        error=UserSettingsError.timezone(
            code=TimezoneErrorCode.AMBIGUOUS,
            raw_value="CST",
            suggestions=("America/Chicago", "Asia/Shanghai"),
        )
    )
    assert "ambiguous" in ambiguous_with_suggestions
    assert "`America/Chicago`, `Asia/Shanghai`" in ambiguous_with_suggestions

    ambiguous_no_suggestions = format_user_settings_error_message(
        error=UserSettingsError.timezone(code=TimezoneErrorCode.AMBIGUOUS, raw_value="CST")
    )
    assert ambiguous_no_suggestions == "Timezone `CST` is ambiguous. Please specify a city or IANA zone instead."

    offset_with_suggestions = format_user_settings_error_message(
        error=UserSettingsError.timezone(
            code=TimezoneErrorCode.OFFSET_NOT_SUPPORTED,
            raw_value="UTC-8",
            suggestions=("America/Los_Angeles", "America/Vancouver"),
        )
    )
    assert "daylight saving time" in offset_with_suggestions
    assert "`America/Los_Angeles`, `America/Vancouver`" in offset_with_suggestions

    offset_no_suggestions = format_user_settings_error_message(
        error=UserSettingsError.timezone(code=TimezoneErrorCode.OFFSET_NOT_SUPPORTED, raw_value="UTC+14")
    )
    assert "daylight saving time" in offset_no_suggestions
    assert "America/Los_Angeles" in offset_no_suggestions

    with pytest.raises(TypeError, match="Unsupported user settings error"):
        format_user_settings_error_message(error=ValueError("nope"))  # type: ignore[arg-type]

    bad_ctx_err = UserSettingsError(code=TimezoneErrorCode.MISSING, context="bad")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="Unsupported user settings error"):
        format_user_settings_error_message(error=bad_ctx_err)
