import math
from datetime import timedelta
from typing import Final

import pytimeparse2
from discord.ext import commands
from discord.ext.commands.view import StringView

from services.timeout.errors import InvalidTimeoutDurationError, TimeoutQuoteError
from utils.text import format_code_preview

MIN_TIMEOUT_SECONDS: Final[int] = 60
MAX_TIMEOUT_SECONDS: Final[int] = 5 * 365 * 24 * 60 * 60


def split_first_token(*, raw_text: str) -> tuple[str, str]:
    """Splits the first shell/mention-quoted token from the remainder of `raw_text`.

    Examples:
        `'<@12345> 15mins'` -> `('<@12345>', '15mins')`
        `'"Jake Smith" 1h 30m'` -> `('Jake Smith', '1h 30m')`
    """
    view = StringView(raw_text.strip())
    try:
        first_token = view.get_quoted_word()
    except commands.ArgumentParsingError as err:
        raise TimeoutQuoteError() from err
    if not first_token:
        return "", ""
    view.skip_ws()
    remainder = view.read_rest().strip()
    return first_token, remainder


def _is_unitless_number(*, value: str) -> bool:
    """Returns True when `value` is a bare numeric literal lacking time units or clock colons."""
    normalized = value.strip()
    if normalized.startswith(("+", "-")):
        normalized = normalized[1:].lstrip()
    if not normalized or normalized.lower() in {"inf", "infinity", "nan"}:
        return False
    try:
        float(normalized)
    except ValueError:
        return False
    return True


def parse_timeout_duration(*, raw_duration: str | None) -> timedelta:
    """Parses a natural-language duration string (e.g. '15mins', '3 days') into a validated timedelta."""
    if raw_duration is None or not raw_duration.strip():
        raise InvalidTimeoutDurationError("Please specify a timeout duration (e.g. `15mins` or `3 days`).")

    cleaned = " ".join(raw_duration.strip().split())
    if _is_unitless_number(value=cleaned):
        safe_preview = format_code_preview(text=cleaned)
        raise InvalidTimeoutDurationError(
            f"Please include a time unit with `{safe_preview}` (e.g. `15mins` or `3 days`)."
        )

    parsed = pytimeparse2.parse(cleaned)
    if parsed is None or isinstance(parsed, bool) or not isinstance(parsed, int | float) or not math.isfinite(parsed):
        safe_preview = format_code_preview(text=cleaned)
        raise InvalidTimeoutDurationError(
            f"Could not understand duration `{safe_preview}`. Try something like `15mins` or `3 days`."
        )

    if parsed <= 0:
        raise InvalidTimeoutDurationError("Timeout duration must be greater than zero.")
    if parsed < MIN_TIMEOUT_SECONDS:
        raise InvalidTimeoutDurationError("Timeout duration must be at least 1 minute.")
    if parsed > MAX_TIMEOUT_SECONDS:
        raise InvalidTimeoutDurationError("Timeout duration cannot exceed 5 years.")

    return timedelta(seconds=round(parsed))
