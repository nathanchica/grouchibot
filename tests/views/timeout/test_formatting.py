from datetime import UTC, datetime, timedelta

import pytest

from services.errors import EMPTY_ERROR_CONTEXT, AdminPermissionError
from services.timeout.errors import TimeoutCode, TimeoutErrorCode, TimeoutErrorContext, TimeoutServiceError
from tests.factories import make_user_timeout
from utils.duration import DurationErrorCode, DurationErrorContext
from views.timeout.formatting import (
    build_timeout_list_embed,
    format_timeout_applied_message,
    format_timeout_canceled_message,
    format_timeout_error_message,
    format_timeout_not_active_message,
)


def test_timeout_status_messages() -> None:
    expires_at = datetime(2025, 7, 1, 8, 30, tzinfo=UTC)
    expected_ts = f"<t:{int(expires_at.timestamp())}:F>"

    assert format_timeout_applied_message(user_id=42, expires_at=expires_at) == (
        f"<@42> has been timed out until {expected_ts}."
    )
    assert format_timeout_canceled_message(user_id="42") == "<@42>'s timeout has been canceled."
    assert format_timeout_not_active_message(user_id=42) == "<@42> is not currently timed out."


def test_format_timeout_error_message_covers_all_supported_errors() -> None:
    seen_codes: set[TimeoutCode] = set()

    def _format(error: TimeoutServiceError) -> str:
        seen_codes.add(error.code)
        return format_timeout_error_message(error=error)

    assert "quote" in _format(TimeoutServiceError.invalid_quotes()).lower()

    assert "specify a timeout duration" in _format(TimeoutServiceError.duration(code=DurationErrorCode.MISSING))
    missing_unit_msg = _format(
        TimeoutServiceError.duration(code=DurationErrorCode.MISSING_UNIT, raw_value="`15` @everyone")
    )
    assert missing_unit_msg == ("Please include a time unit with `'15' @\u200beveryone` (e.g. `15mins` or `3 days`).")
    assert "@everyone" not in missing_unit_msg

    assert "Could not understand duration" in _format(
        TimeoutServiceError.duration(code=DurationErrorCode.UNPARSEABLE, raw_value="forever")
    )
    assert "greater than zero" in _format(TimeoutServiceError.duration(code=DurationErrorCode.NON_POSITIVE))
    assert "at least 1 minute" in _format(TimeoutServiceError.duration(code=DurationErrorCode.TOO_SHORT))
    assert "5 years" in _format(TimeoutServiceError.duration(code=DurationErrorCode.TOO_LONG))

    with pytest.raises(TypeError, match="Unsupported timeout error"):
        format_timeout_error_message(
            error=TimeoutServiceError(code=DurationErrorCode.MISSING, context=EMPTY_ERROR_CONTEXT)  # type: ignore[arg-type]
        )

    no_dur_msg = _format(TimeoutServiceError.member_not_found(token="ghost", has_duration=False))
    assert "Unknown timeout subcommand or member `ghost`" in no_dur_msg
    with_dur_msg = _format(TimeoutServiceError.member_not_found(token="ghost", has_duration=True))
    assert with_dur_msg == "Could not find server member `ghost`."

    assert _format(TimeoutServiceError.bot_target()) == "You cannot time out a bot."
    assert _format(TimeoutServiceError.bot_target(is_system=True)) == "You cannot time out a system account."
    assert "yourself" in _format(TimeoutServiceError.self_timeout()).lower()
    assert "cancel" in _format(TimeoutServiceError.missing_cancel_target()).lower()
    assert "find that user" in _format(TimeoutServiceError.user_not_found()).lower()
    assert "own timeout" in _format(TimeoutServiceError.self_cancel()).lower()
    assert _format(TimeoutServiceError.invalid_usage(subcommand="cancel")) == "Usage: `timeout cancel @user`"
    assert _format(TimeoutServiceError.invalid_usage(subcommand="list")) == "Usage: `timeout list`"
    assert seen_codes == set(TimeoutErrorCode) | set(DurationErrorCode)

    with pytest.raises(ValueError, match="Unsupported timeout usage subcommand"):
        format_timeout_error_message(
            error=TimeoutServiceError(code=TimeoutErrorCode.INVALID_USAGE, context=TimeoutErrorContext())
        )

    with pytest.raises(TypeError, match="Unsupported timeout error"):
        format_timeout_error_message(error=AdminPermissionError())  # type: ignore[arg-type]

    with pytest.raises(TypeError, match="Unsupported timeout error"):
        format_timeout_error_message(
            error=TimeoutServiceError(code=TimeoutErrorCode.INVALID_QUOTES, context=DurationErrorContext())
        )


def test_build_timeout_list_embed_empty_singular_and_paginated() -> None:
    with pytest.raises(ValueError, match="page_size must be positive"):
        build_timeout_list_embed(timeouts=[], embed_color=0x123456, page_size=0)

    empty = build_timeout_list_embed(timeouts=[], embed_color=0xABCDEF)
    assert empty.title == "Active Timeouts"
    assert empty.description == "No users are currently timed out."
    assert empty.color is not None
    assert empty.color.value == 0xABCDEF

    base = datetime(2025, 1, 1, 0, 0, tzinfo=UTC)
    single = [
        make_user_timeout(server_id=1, user_id=101, moderator_id=999, expires_at=base + timedelta(minutes=10)),
    ]
    single_embed = build_timeout_list_embed(timeouts=single, embed_color=0x112233, page=0, page_size=5)
    assert single_embed.footer.text == "1 active timeout"
    assert single_embed.description is not None
    assert "> **1.** <@101> (until " in single_embed.description
    assert "\u2014" not in single_embed.description

    many = [
        make_user_timeout(server_id=1, user_id=100 + i, moderator_id=999, expires_at=base + timedelta(minutes=i + 1))
        for i in range(5)
    ]
    page2 = build_timeout_list_embed(timeouts=many, embed_color=0x112233, page=99, page_size=2)
    assert page2.footer.text == "Page 3 of 3 • 5 active timeouts"
    assert page2.description is not None
    assert "> **5.** <@104> (until " in page2.description
    assert "\u2014" not in page2.description

    clamped_low = build_timeout_list_embed(timeouts=many, embed_color=0x112233, page=-5, page_size=2)
    assert clamped_low.footer.text == "Page 1 of 3 • 5 active timeouts"
    assert clamped_low.description is not None
    assert "> **1.** <@100>" in clamped_low.description
    assert "> **2.** <@101>" in clamped_low.description
