import math
from datetime import timedelta
from typing import Final

import pytimeparse2

from utils.text import escape_discord_text

MIN_TIMEOUT_SECONDS: Final[int] = 60
MAX_TIMEOUT_SECONDS: Final[int] = 5 * 365 * 24 * 60 * 60
_MAX_DURATION_PREVIEW_LENGTH: Final[int] = 48


def _format_duration_preview(*, cleaned: str) -> str:
    """Truncates `cleaned` for display in error messages and escapes Discord markdown/mentions.

    Examples:
        `'@everyone 15'` -> `'@\\u200beveryone 15'`
        `'a' * 60` -> `f"{'a' * 48}..."`
    """
    preview = f"{cleaned[:_MAX_DURATION_PREVIEW_LENGTH]}..." if len(cleaned) > _MAX_DURATION_PREVIEW_LENGTH else cleaned
    return escape_discord_text(text=preview)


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
        raise ValueError("Please specify a timeout duration (e.g. `15mins` or `3 days`).")

    cleaned = " ".join(raw_duration.strip().split())
    if _is_unitless_number(value=cleaned):
        safe_preview = _format_duration_preview(cleaned=cleaned)
        raise ValueError(f"Please include a time unit with `{safe_preview}` (e.g. `15mins` or `3 days`).")

    parsed = pytimeparse2.parse(cleaned)
    if parsed is None or isinstance(parsed, bool) or not isinstance(parsed, int | float) or not math.isfinite(parsed):
        safe_preview = _format_duration_preview(cleaned=cleaned)
        raise ValueError(f"Could not understand duration `{safe_preview}`. Try something like `15mins` or `3 days`.")

    if parsed <= 0:
        raise ValueError("Timeout duration must be greater than zero.")
    if parsed < MIN_TIMEOUT_SECONDS:
        raise ValueError("Timeout duration must be at least 1 minute.")
    if parsed > MAX_TIMEOUT_SECONDS:
        raise ValueError("Timeout duration cannot exceed 5 years.")

    return timedelta(seconds=round(parsed))
