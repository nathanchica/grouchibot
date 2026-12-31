from datetime import UTC, datetime
from typing import Any

import pytest

from services.common import BlockedRoleRestriction, TimeoutRestriction
from services.errors import DatabaseUnavailableError
from utils.constants import BOT_ACCESS_DENIED_ERROR, GENERIC_ERROR
from utils.duration import DurationErrorCode, DurationErrorContext
from views.formatting import (
    MAX_USER_DISPLAY_NAME_LENGTH,
    format_duration_error,
    format_pagination_footer,
    format_select_option_text,
    format_timeout_notice,
    format_user_display_name,
    format_user_profile_link,
    format_user_restriction_notice,
    format_validation_error_messages,
    require_positive_int,
    sanitize_db_error_message,
)

_DURATION_ERROR_FORMAT_CASES: list[tuple[DurationErrorCode, DurationErrorContext | None, str]] = [
    (
        DurationErrorCode.MISSING,
        None,
        "Enter a temporary duration (e.g. `30m`, `1h 30m`, or `2d`).",
    ),
    (
        DurationErrorCode.MISSING_UNIT,
        DurationErrorContext(raw_value="15"),
        "Please include a time unit with `15` (e.g. `30m`, `1h 30m`, or `2d`).",
    ),
    (
        DurationErrorCode.UNPARSEABLE,
        DurationErrorContext(raw_value="soon"),
        "Could not understand duration `soon`. Try something like `30m`, `1h 30m`, or `2d`.",
    ),
    (
        DurationErrorCode.NON_POSITIVE,
        DurationErrorContext(),
        "Temporary duration must be greater than zero.",
    ),
    (
        DurationErrorCode.TOO_SHORT,
        DurationErrorContext(),
        "Temporary duration must be at least 1 minute.",
    ),
    (
        DurationErrorCode.TOO_LONG,
        DurationErrorContext(),
        "Temporary duration cannot exceed 5 years.",
    ),
    (
        DurationErrorCode.TOO_SHORT,
        DurationErrorContext(min_seconds=1, max_seconds=None),
        "Temporary duration must be at least 1 second.",
    ),
    (
        DurationErrorCode.TOO_SHORT,
        DurationErrorContext(min_seconds=30, max_seconds=7200),
        "Temporary duration must be at least 30 seconds.",
    ),
    (
        DurationErrorCode.TOO_LONG,
        DurationErrorContext(min_seconds=30, max_seconds=7200),
        "Temporary duration cannot exceed 2 hours.",
    ),
]


def test_format_timeout_notice_and_sanitize_db_error_message() -> None:
    expires_at = datetime(2025, 6, 1, 12, 0, tzinfo=UTC)
    assert format_timeout_notice(expires_at=expires_at) == (
        f"You are timed out from using bot commands until <t:{int(expires_at.timestamp())}:F>."
    )
    assert format_user_restriction_notice(restriction=BlockedRoleRestriction()) == BOT_ACCESS_DENIED_ERROR
    assert format_user_restriction_notice(restriction=TimeoutRestriction(expires_at=expires_at)) == (
        format_timeout_notice(expires_at=expires_at)
    )

    assert sanitize_db_error_message(err=DatabaseUnavailableError("down"), fallback="custom") == GENERIC_ERROR
    assert sanitize_db_error_message(err=TimeoutError("timed out"), fallback="custom") == GENERIC_ERROR
    assert sanitize_db_error_message(err=ValueError("bad"), fallback="custom") == "custom"


@pytest.mark.parametrize(
    ("code", "context", "expected"),
    _DURATION_ERROR_FORMAT_CASES,
)
def test_format_duration_error_handles_all_codes(
    code: DurationErrorCode,
    context: DurationErrorContext | None,
    expected: str,
) -> None:
    assert (
        format_duration_error(
            code=code,
            context=context,
            label="Temporary",
            examples="`30m`, `1h 30m`, or `2d`",
        )
        == expected
    )


def test_format_duration_error_covers_every_enum_code() -> None:
    covered = {code for code, _, _ in _DURATION_ERROR_FORMAT_CASES}
    assert covered == set(DurationErrorCode)


def test_shared_user_display_pagination_and_select_text_helpers() -> None:
    assert require_positive_int(value=5, name="page_size") == 5
    bad_positive_ints: tuple[Any, ...] = (0, -1, True, "5", 5.5, float("nan"), None)
    for bad in bad_positive_ints:
        with pytest.raises(ValueError, match="page_size must be positive"):
            require_positive_int(value=bad, name="page_size")

    with pytest.raises(ValueError, match="max_length must be positive"):
        format_user_display_name(user_id=100, max_length=0)
    with pytest.raises(ValueError, match="max_length must be positive"):
        format_user_display_name(user_id=100, max_length=True)

    assert format_user_display_name(user_id=100, display_name="Alice") == "Alice"
    assert format_user_display_name(user_id=100, display_name="   ") == "User 100"
    assert format_user_display_name(user_id=100, display_name="A" * 25) == f"{'A' * 15}…"
    assert format_user_display_name(user_id=100, display_name="Alice", max_length=1) == "…"
    assert len(format_user_display_name(user_id=100, display_name="*" * 30)) <= MAX_USER_DISPLAY_NAME_LENGTH
    assert format_user_profile_link(user_id=100, display_name="Alice") == "[Alice](https://discord.com/users/100)"
    assert (
        format_user_profile_link(user_id=100, display_name="Alice", suppress_embeds=True)
        == "[Alice](<https://discord.com/users/100>)"
    )

    assert (
        format_pagination_footer(page=1, total_pages=3, total_count=45, singular="character", plural="characters")
        == "-# Page 2 of 3 • 45 characters"
    )
    assert (
        format_pagination_footer(page=0, total_pages=1, total_count=1, singular="character", plural="characters")
        == "-# 1 character"
    )

    assert format_select_option_text(text="  Hello\n  World  ", fallback="Default") == "Hello World"
    assert format_select_option_text(text="   \u200b  ", fallback="  Fallback Label  ") == "Fallback Label"
    assert format_select_option_text(text="A" * 120, fallback="Fallback") == ("A" * 99) + "…"
    assert format_select_option_text(text="Long", fallback="Fallback", max_length=1) == "…"
    for bad_max_len in (0, -1, True):
        with pytest.raises(ValueError, match="max_length must be positive"):
            format_select_option_text(
                text="Hello",
                fallback="Fallback",
                max_length=bad_max_len,
            )


def test_format_validation_error_messages() -> None:
    assert format_validation_error_messages(errors=("one",), format_error=lambda e: f"err:{e}") == "err:one"
    assert (
        format_validation_error_messages(errors=("one", "two"), format_error=lambda e: f"err:{e}")
        == "Please fix the following issues:\n• err:one\n• err:two"
    )
    with pytest.raises(ValueError, match="at least one CustomError"):
        format_validation_error_messages(errors=(), format_error=str, error_label="CustomError")
