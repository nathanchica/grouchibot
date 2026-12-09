from datetime import datetime
from typing import Final, assert_never

from services.user_settings.errors import (
    UserSettingsError,
    UserSettingsErrorCode,
    UserSettingsErrorContext,
)
from services.user_settings.types import UpdateTimezoneResult
from utils.text import format_code_preview
from utils.timezone import (
    MAX_TIMEZONE_INPUT_LENGTH,
    TimezoneErrorCode,
    TimezoneErrorContext,
    TimezoneInfo,
)

USER_SETTINGS_VIEW_TIMEOUT_SECONDS: Final[float] = 300.0
USER_SETTINGS_LAUNCHER_TIMEOUT_SECONDS: Final[float] = 180.0
USER_SETTINGS_MODAL_TIMEOUT_SECONDS: Final[float] = 300.0
MAX_AUTOCOMPLETE_CHOICE_NAME_LENGTH: Final[int] = 100


def format_local_clock_time(*, local_time: datetime) -> str:
    """Formats a localized datetime as e.g. `Thu, Jan 15, 10:00 AM` portably across OSes."""
    hour12 = local_time.hour % 12 or 12
    ampm = "AM" if local_time.hour < 12 else "PM"
    return f"{local_time.strftime('%a, %b')} {local_time.day}, {hour12}:{local_time.minute:02d} {ampm}"


def format_timezone_setting_display(*, timezone_info: TimezoneInfo | None) -> str:
    """Formats a user's configured timezone and current local time for display."""
    if timezone_info is None:
        return "Not set *(click **Set Timezone** to choose one)*"

    summary = f"`{timezone_info.iana}` — {timezone_info.display_name} (`{timezone_info.utc_offset}`)"
    clock = format_local_clock_time(local_time=timezone_info.local_time)
    if timezone_info.abbreviation and not timezone_info.abbreviation.startswith(("+", "-")):
        clock_display = f"{clock} {timezone_info.abbreviation}"
    else:
        clock_display = clock
    return f"{summary}\nCurrent local time: **{clock_display}**"


def format_timezone_updated_message(*, result: UpdateTimezoneResult) -> str:
    """Formats the confirmation text shown after setting or clearing a user's timezone."""
    info = result.timezone_info
    if info is None:
        if result.changed:
            return "Cleared your timezone setting."
        return "Your timezone is already unset."
    if result.changed:
        return f"Updated your timezone to `{info.iana}` — {info.display_name} (`{info.utc_offset}`)."
    return f"Your timezone is already set to `{info.iana}` — {info.display_name} (`{info.utc_offset}`)."


def format_timezone_autocomplete_label(*, info: TimezoneInfo) -> str:
    """Formats a slash-command autocomplete label capped at Discord's 100-character limit."""
    label = f"{info.iana} — {info.generic_name} ({info.utc_offset})"
    if len(label) <= MAX_AUTOCOMPLETE_CHOICE_NAME_LENGTH:
        return label
    return label[: MAX_AUTOCOMPLETE_CHOICE_NAME_LENGTH - 3].rstrip() + "..."


def format_settings_display_update_failed_message(*, confirmation: str, changed: bool = True) -> str:
    """Formats a fallback ephemeral notice when a modal succeeds but refreshing the view fails."""
    if changed:
        return f"{confirmation}\nI couldn't refresh the settings card, so run `/settings view` to see the updated view."
    return confirmation


def _format_timezone_suggestions(*, suggestions: tuple[str, ...]) -> str:
    return ", ".join(f"`{suggestion}`" for suggestion in suggestions)


def _format_timezone_error_message(*, code: TimezoneErrorCode, context: TimezoneErrorContext) -> str:
    match code:
        case TimezoneErrorCode.MISSING:
            return "Please enter a timezone (e.g. `America/Los_Angeles`, `PST`, or `Tokyo`)."
        case TimezoneErrorCode.TOO_LONG:
            max_len = context.max_length or MAX_TIMEZONE_INPUT_LENGTH
            return f"Timezone input is too long (max {max_len} characters)."
        case TimezoneErrorCode.NOT_FOUND:
            preview = format_code_preview(text=context.raw_value or "")
            if context.suggestions:
                formatted = _format_timezone_suggestions(suggestions=context.suggestions)
                return f"Could not recognize timezone `{preview}`. Did you mean: {formatted}?"
            return (
                f"Could not recognize timezone `{preview}`. "
                "Try an IANA zone (e.g. `America/Los_Angeles`), city (`Tokyo`), or abbreviation (`PST`)."
            )
        case TimezoneErrorCode.AMBIGUOUS:
            preview = format_code_preview(text=context.raw_value or "")
            if context.suggestions:
                formatted = _format_timezone_suggestions(suggestions=context.suggestions)
                return (
                    f"Timezone `{preview}` is ambiguous. Please specify a city or IANA zone instead, "
                    f"such as: {formatted}."
                )
            return f"Timezone `{preview}` is ambiguous. Please specify a city or IANA zone instead."
        case TimezoneErrorCode.OFFSET_NOT_SUPPORTED:
            preview = format_code_preview(text=context.raw_value or "")
            base = (
                f"Fixed UTC offsets like `{preview}` aren't supported because they don't adjust for "
                "daylight saving time."
            )
            if context.suggestions:
                formatted = _format_timezone_suggestions(suggestions=context.suggestions)
                return f"{base} Try a matching IANA zone instead, such as: {formatted}."
            return f"{base} Please enter a city or IANA zone (e.g. `America/Los_Angeles` or `Europe/London`)."
        case _:
            assert_never(code)


def format_user_settings_error_message(*, error: UserSettingsError) -> str:
    """Formats a user-facing error message for expected user settings rejections."""
    if not isinstance(error, UserSettingsError):
        raise TypeError(f"Unsupported user settings error: {type(error).__name__}")

    if isinstance(error.code, TimezoneErrorCode):
        if not isinstance(error.context, TimezoneErrorContext):
            raise TypeError(f"Unsupported user settings error: {type(error).__name__} ({error.code!r})")
        return _format_timezone_error_message(code=error.code, context=error.context)

    if not isinstance(error.code, UserSettingsErrorCode) or not isinstance(error.context, UserSettingsErrorContext):
        raise TypeError(f"Unsupported user settings error: {type(error).__name__} ({error.code!r})")

    ctx = error.context
    match error.code:
        case UserSettingsErrorCode.UNKNOWN_SETTING:
            preview = format_code_preview(text=ctx.raw_value or "")
            return f"Unknown setting `{preview}`. Available settings: `timezone`."
        case UserSettingsErrorCode.INVALID_USAGE:
            if ctx.setting == "timezone":
                return "Usage: `settings timezone [timezone]` (or omit to open the settings panel)."
            return "Usage: `settings` or `settings timezone <timezone>`."
        case _:
            assert_never(error.code)
