from datetime import timedelta
from typing import Final

from discord.ext import commands
from discord.ext.commands.view import StringView

from services.timeout.errors import TimeoutServiceError
from utils.duration import (
    DEFAULT_MAX_DURATION_SECONDS,
    DEFAULT_MIN_DURATION_SECONDS,
    InvalidDurationError,
    parse_duration,
)

MIN_TIMEOUT_SECONDS: Final[int] = DEFAULT_MIN_DURATION_SECONDS
MAX_TIMEOUT_SECONDS: Final[int] = DEFAULT_MAX_DURATION_SECONDS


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
        raise TimeoutServiceError.invalid_quotes() from err
    if not first_token:
        return "", ""
    view.skip_ws()
    remainder = view.read_rest().strip()
    return first_token, remainder


def parse_timeout_duration(*, raw_duration: str | None) -> timedelta:
    """Parses a natural-language duration string (e.g. '15mins', '3 days') into a validated timedelta."""
    try:
        return parse_duration(
            raw_duration=raw_duration,
            min_seconds=MIN_TIMEOUT_SECONDS,
            max_seconds=MAX_TIMEOUT_SECONDS,
        )
    except InvalidDurationError as err:
        raise TimeoutServiceError.duration(
            code=err.code,
            raw_value=err.context.raw_value,
            min_seconds=err.context.min_seconds,
            max_seconds=err.context.max_seconds,
        ) from err
