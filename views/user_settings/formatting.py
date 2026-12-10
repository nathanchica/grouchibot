from datetime import datetime
from typing import Final, assert_never

from services.user_settings.errors import UserSettingsError
from services.user_settings.types import TimezoneClearImpact, UpdateTimezoneResult
from utils.text import format_code_preview, format_english_list
from utils.timezone import (
    MAX_TIMEZONE_INPUT_LENGTH,
    TimezoneErrorCode,
    TimezoneErrorContext,
    TimezoneInfo,
)

MAX_AUTOCOMPLETE_CHOICE_NAME_LENGTH: Final[int] = 100
TIMEZONE_CLEAR_TIMEOUT_SECONDS: Final[float] = 60.0


def format_local_clock_time(*, local_time: datetime) -> str:
    """Formats a localized datetime as e.g. `Thu, Jan 15, 10:00 AM` portably across OSes."""
    hour12 = local_time.hour % 12 or 12
    ampm = "AM" if local_time.hour < 12 else "PM"
    return f"{local_time.strftime('%a, %b')} {local_time.day}, {hour12}:{local_time.minute:02d} {ampm}"


def format_timezone_setting_display(*, timezone_info: TimezoneInfo | None) -> str:
    """Formats a user's configured timezone and current local time for display."""
    if timezone_info is None:
        return "Not set"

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
            if result.active_availability_cleared:
                return "Cleared your timezone setting and deleted your saved availability."
            return "Cleared your timezone setting."
        return "Your timezone is already unset."
    if result.changed:
        base = f"Updated your timezone to `{info.iana}` — {info.display_name} (`{info.utc_offset}`)."
        if result.has_saved_availability:
            return f"{base}\nYour saved availability hours and special dates will now be interpreted in this timezone."
        return base
    return f"Your timezone is already set to `{info.iana}` — {info.display_name} (`{info.utc_offset}`)."


def format_timezone_clear_confirm_prompt(*, impact: TimezoneClearImpact) -> str:
    """Formats the confirmation prompt warning about cascading availability deletion."""
    targets: list[str] = []
    if impact.has_weekly_windows:
        targets.append("your recurring weekly schedule")
    if impact.has_active_overrides:
        targets.append("your upcoming special hours")

    tz_label = f" (`{impact.current_timezone}`)" if impact.current_timezone else ""
    if targets:
        target_summary = format_english_list(items=targets)
        return (
            f"Clearing your timezone{tz_label} will also permanently delete {target_summary} "
            "so hours are never left without a timezone. This cannot be undone."
        )
    return f"Are you sure you want to clear your timezone{tz_label}?"


def format_timezone_autocomplete_label(*, info: TimezoneInfo) -> str:
    """Formats a slash-command autocomplete label capped at Discord's 100-character limit."""
    label = f"{info.iana} — {info.generic_name} ({info.utc_offset})"
    if len(label) <= MAX_AUTOCOMPLETE_CHOICE_NAME_LENGTH:
        return label
    return label[: MAX_AUTOCOMPLETE_CHOICE_NAME_LENGTH - 3].rstrip() + "..."


def format_mention_settings_redirect_message() -> str:
    """Formats the mention-command notice directing users to `/settings` slash commands."""
    return "Please use `/settings` to view or edit your user settings."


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

    if not isinstance(error.code, TimezoneErrorCode) or not isinstance(error.context, TimezoneErrorContext):
        raise TypeError(f"Unsupported user settings error: {type(error).__name__} ({error.code!r})")

    return _format_timezone_error_message(code=error.code, context=error.context)
