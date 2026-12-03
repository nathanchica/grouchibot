from datetime import UTC, datetime, timedelta

import pytest

from db.models import UserTimeout
from services.timeout.errors import (
    BotTimeoutTargetError,
    InvalidTimeoutDurationError,
    MissingCancelTargetError,
    SelfTimeoutCancelError,
    SelfTimeoutError,
    TimeoutMemberNotFoundError,
    TimeoutQuoteError,
    TimeoutServiceError,
    TimeoutUsageError,
    TimeoutUserNotFoundError,
)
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
    assert "quote" in format_timeout_error_message(error=TimeoutQuoteError()).lower()

    assert "specify a timeout duration" in format_timeout_error_message(
        error=InvalidTimeoutDurationError(reason="missing")
    )
    missing_unit_msg = format_timeout_error_message(
        error=InvalidTimeoutDurationError(reason="missing_unit", raw_value="`15` @everyone")
    )
    assert "time unit" in missing_unit_msg
    assert "`" in missing_unit_msg
    assert "@everyone" not in missing_unit_msg or "@\u200beveryone" in missing_unit_msg

    assert "Could not understand duration" in format_timeout_error_message(
        error=InvalidTimeoutDurationError(reason="unparseable", raw_value="forever")
    )
    assert "greater than zero" in format_timeout_error_message(error=InvalidTimeoutDurationError(reason="non_positive"))
    assert "at least 1 minute" in format_timeout_error_message(error=InvalidTimeoutDurationError(reason="too_short"))
    assert "5 years" in format_timeout_error_message(error=InvalidTimeoutDurationError(reason="too_long"))

    with pytest.raises(ValueError, match="Unsupported timeout duration error reason"):
        format_timeout_error_message(error=InvalidTimeoutDurationError(reason="other"))  # type: ignore[arg-type]

    no_dur_msg = format_timeout_error_message(error=TimeoutMemberNotFoundError(token="ghost", has_duration=False))
    assert "Unknown timeout subcommand or member `ghost`" in no_dur_msg
    with_dur_msg = format_timeout_error_message(error=TimeoutMemberNotFoundError(token="ghost", has_duration=True))
    assert with_dur_msg == "Could not find server member `ghost`."

    assert "bot" in format_timeout_error_message(error=BotTimeoutTargetError()).lower()
    assert "yourself" in format_timeout_error_message(error=SelfTimeoutError()).lower()
    assert "cancel" in format_timeout_error_message(error=MissingCancelTargetError()).lower()
    assert "find that user" in format_timeout_error_message(error=TimeoutUserNotFoundError()).lower()
    assert "own timeout" in format_timeout_error_message(error=SelfTimeoutCancelError()).lower()
    assert format_timeout_error_message(error=TimeoutUsageError(subcommand="cancel")) == "Usage: `timeout cancel @user`"
    assert format_timeout_error_message(error=TimeoutUsageError(subcommand="list")) == "Usage: `timeout list`"

    class _UnknownTimeoutError(TimeoutServiceError):
        pass

    with pytest.raises(TypeError, match="Unsupported timeout error type"):
        format_timeout_error_message(error=_UnknownTimeoutError())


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
        UserTimeout(server_id="1", user_id="101", moderator_id="999", expires_at=base + timedelta(minutes=10)),
    ]
    single_embed = build_timeout_list_embed(timeouts=single, embed_color=0x112233, page=0, page_size=5)
    assert single_embed.footer.text == "1 active timeout"
    assert single_embed.description is not None
    assert "> **1.** <@101>" in single_embed.description

    many = [
        UserTimeout(server_id="1", user_id=str(100 + i), moderator_id="999", expires_at=base + timedelta(minutes=i + 1))
        for i in range(5)
    ]
    page2 = build_timeout_list_embed(timeouts=many, embed_color=0x112233, page=99, page_size=2)
    assert page2.footer.text == "Page 3 of 3 • 5 active timeouts"
    assert page2.description is not None
    assert "> **5.** <@104>" in page2.description

    clamped_low = build_timeout_list_embed(timeouts=many, embed_color=0x112233, page=-5, page_size=2)
    assert clamped_low.footer.text == "Page 1 of 3 • 5 active timeouts"
    assert clamped_low.description is not None
    assert "> **1.** <@100>" in clamped_low.description
    assert "> **2.** <@101>" in clamped_low.description
