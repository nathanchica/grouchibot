from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Final, assert_never

from services.common import BlockedRoleRestriction, TimeoutRestriction, UserRestriction
from services.errors import is_database_error
from utils.constants import BOT_ACCESS_DENIED_ERROR, GENERIC_ERROR
from utils.duration import (
    DEFAULT_MAX_DURATION_SECONDS,
    DEFAULT_MIN_DURATION_SECONDS,
    DurationErrorCode,
    DurationErrorContext,
)
from utils.text import (
    format_bounded_discord_text,
    format_code_preview,
    format_discord_timestamp,
    normalize_single_line,
)
from utils.validation import is_strict_int

MAX_USER_DISPLAY_NAME_LENGTH: Final[int] = 16
DISCORD_SELECT_OPTION_TEXT_MAX_LENGTH: Final[int] = 100
_DURATION_BOUND_UNITS: Final[tuple[tuple[int, str, str], ...]] = (
    (365 * 24 * 60 * 60, "year", "years"),
    (24 * 60 * 60, "day", "days"),
    (60 * 60, "hour", "hours"),
    (60, "minute", "minutes"),
)


def _format_duration_bound(*, seconds: int) -> str:
    """Formats a positive whole-second duration bound using its largest exact unit."""
    for unit_seconds, singular, plural in _DURATION_BOUND_UNITS:
        if seconds % unit_seconds == 0:
            count = seconds // unit_seconds
            unit_label = singular if count == 1 else plural
            return f"{count} {unit_label}"
    unit_label = "second" if seconds == 1 else "seconds"
    return f"{seconds} {unit_label}"


def require_positive_int(*, value: int, name: str) -> int:
    """Validates that `value` is a non-boolean positive `int` (`> 0`) and returns it."""
    if not is_strict_int(value) or value <= 0:
        raise ValueError(f"{name} must be positive (expected integer > 0)")
    return value


def sanitize_db_error_message(*, err: BaseException, fallback: str) -> str:
    """Returns GENERIC_ERROR for database/connectivity errors, or `fallback` otherwise."""
    return GENERIC_ERROR if is_database_error(exc=err) else fallback


def format_timeout_notice(*, expires_at: datetime) -> str:
    """Formats the user-facing message shown when a timed-out user attempts an action."""
    return f"You are timed out from using bot commands until {format_discord_timestamp(timestamp=expires_at)}."


def format_user_restriction_notice(*, restriction: UserRestriction) -> str:
    """Formats the user-facing message shown when a restricted user attempts an action."""
    match restriction:
        case BlockedRoleRestriction():
            return BOT_ACCESS_DENIED_ERROR
        case TimeoutRestriction(expires_at=expires_at):
            return format_timeout_notice(expires_at=expires_at)
        case _ as unreachable:
            assert_never(unreachable)


def format_duration_error(
    *,
    code: DurationErrorCode,
    context: DurationErrorContext | None = None,
    label: str,
    examples: str,
) -> str:
    """Formats a user-facing validation error for invalid duration strings."""
    raw_value = context.raw_value if context is not None else None
    min_seconds = (
        context.min_seconds if context is not None and context.min_seconds is not None else DEFAULT_MIN_DURATION_SECONDS
    )
    max_seconds = (
        context.max_seconds if context is not None and context.max_seconds is not None else DEFAULT_MAX_DURATION_SECONDS
    )
    match code:
        case DurationErrorCode.MISSING:
            return f"Enter a {label.lower()} duration (e.g. {examples})."
        case DurationErrorCode.MISSING_UNIT:
            safe_preview = format_code_preview(text=raw_value or "")
            return f"Please include a time unit with `{safe_preview}` (e.g. {examples})."
        case DurationErrorCode.UNPARSEABLE:
            safe_preview = format_code_preview(text=raw_value or "")
            return f"Could not understand duration `{safe_preview}`. Try something like {examples}."
        case DurationErrorCode.NON_POSITIVE:
            return f"{label} duration must be greater than zero."
        case DurationErrorCode.TOO_SHORT:
            return f"{label} duration must be at least {_format_duration_bound(seconds=min_seconds)}."
        case DurationErrorCode.TOO_LONG:
            return f"{label} duration cannot exceed {_format_duration_bound(seconds=max_seconds)}."
        case _:
            assert_never(code)


def format_validation_error_messages[ErrT](
    *,
    errors: Sequence[ErrT],
    format_error: Callable[[ErrT], str],
    error_label: str = "error",
) -> str:
    """Formats one or more validation errors into a single or bulleted user-facing message."""
    if not errors:
        raise ValueError(f"errors must contain at least one {error_label}")
    if len(errors) == 1:
        return format_error(errors[0])
    lines = [f"• {format_error(err)}" for err in errors]
    return "Please fix the following issues:\n" + "\n".join(lines)


def format_select_option_text(
    *,
    text: str,
    fallback: str,
    max_length: int = DISCORD_SELECT_OPTION_TEXT_MAX_LENGTH,
) -> str:
    """Normalizes and caps plain Discord SelectOption label or description text at `max_length` characters."""
    require_positive_int(value=max_length, name="max_length")
    normalized = normalize_single_line(text=text) or normalize_single_line(text=fallback) or fallback
    if len(normalized) <= max_length:
        return normalized
    if max_length == 1:
        return "…"
    return f"{normalized[: max_length - 1]}…"


def format_user_display_name(
    *,
    user_id: str | int,
    display_name: str | None = None,
    max_length: int = MAX_USER_DISPLAY_NAME_LENGTH,
) -> str:
    """Formats a compact, escaped single-line display name bounded by `max_length`."""
    require_positive_int(value=max_length, name="max_length")
    normalized = normalize_single_line(text=display_name) if display_name is not None else None
    raw_label = normalized if normalized is not None else f"User {user_id}"
    return format_bounded_discord_text(
        text=raw_label,
        max_length=max_length,
        escape_brackets=True,
    )


def format_user_profile_link(
    *,
    user_id: str | int,
    display_name: str | None = None,
    max_length: int = MAX_USER_DISPLAY_NAME_LENGTH,
    suppress_embeds: bool = False,
) -> str:
    """Formats a clickable masked Discord profile link `[display_name](https://discord.com/users/{id})`."""
    label = format_user_display_name(
        user_id=user_id,
        display_name=display_name,
        max_length=max_length,
    )
    url = f"https://discord.com/users/{user_id}"
    # Wrap in angle brackets for plain-text replies so Discord does not unfurl a link preview card.
    if suppress_embeds:
        return f"[{label}](<{url}>)"
    return f"[{label}]({url})"


def format_pagination_footer(
    *,
    page: int,
    total_pages: int,
    total_count: int,
    singular: str,
    plural: str,
) -> str:
    """Formats the compact `-# Page X of Y` footer line for paginated LayoutViews."""
    noun = singular if total_count == 1 else plural
    if total_pages > 1:
        return f"-# Page {page + 1} of {total_pages} • {total_count} {noun}"
    return f"-# {total_count} {noun}"
