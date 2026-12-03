from datetime import UTC, datetime, timedelta, timezone

import pytest

from utils import InvalidUserMessageError as pkg_invalid_user_message_error
from utils import UserMessageErrorCode
from utils import format_code_preview as pkg_format_code_preview
from utils import format_discord_timestamp as pkg_format_discord_timestamp
from utils import format_english_list as pkg_format_english_list
from utils.text import (
    DEFAULT_CODE_PREVIEW_LENGTH,
    InvalidUserMessageError,
    contains_url_or_invite,
    escape_discord_text,
    format_code_preview,
    format_discord_timestamp,
    format_english_list,
    normalize_multiline,
    normalize_single_line,
    normalize_user_message,
    strip_unsafe_chars,
)


def test_strip_unsafe_chars_removes_control_and_cf_format_chars():
    dirty = "hello\x00\x07\u061c\u200b\u202e\u206a\U000e0001\U000e0061world\ufeff\u2066!"
    assert strip_unsafe_chars(text=dirty) == "helloworld!"


def test_strip_unsafe_chars_preserves_emoji_zwj_and_standard_whitespace():
    text = "great job \n\t 👨‍👩‍👧"
    assert strip_unsafe_chars(text=text) == text


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("  hello   world  ", "hello world"),
        ("line one\n\nline\ttwo", "line one line two"),
        ("   \t\n  ", None),
        ("\u200b\u200d\ufeff  ", None),
        ("\u061c\u206a\U000e0020\U000e007f", None),
        ("\ufe0f", None),
        ("\u0301\u20e3", None),
        ("family 👨‍👩‍👧", "family 👨‍👩‍👧"),
        ("heart ❤️ cafe\u0301 1\ufe0f\u20e3", "heart ❤️ cafe\u0301 1\ufe0f\u20e3"),
    ],
)
def test_normalize_single_line(raw: str, expected: str | None):
    assert normalize_single_line(text=raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("  line one\r\nline two  ", "line one\nline two"),
        ("\n\nhello\x00\u200b\n\nworld\n", "hello\n\nworld"),
        ("   \t\n  ", None),
        ("\u200b\u200d\n\ufeff", None),
        ("\ufe0f\n\u20e3", None),
        ("family 👨‍👩‍👧\nnext line", "family 👨‍👩‍👧\nnext line"),
    ],
)
def test_normalize_multiline(raw: str, expected: str | None):
    assert normalize_multiline(text=raw) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("https://example.com", True),
        ("HTTP://example.com/path", True),
        ("check www.example.com now", True),
        ("join discord.gg/abc123", True),
        ("join discord.com/invite/abc123", True),
        ("join discordapp.com/invite/abc123", True),
        ("ftp://files.example.com", True),
        ("great carry in raid!", False),
        ("gg wp!", False),
        ("2.5x xp coupon", False),
        ("wait... what?!", False),
    ],
)
def test_contains_url_or_invite(text: str, expected: bool):
    assert contains_url_or_invite(text=text) is expected


def test_normalize_user_message_allows_clean_message_within_limit():
    assert normalize_user_message(message="  hello\nworld  ", max_length=140) == "hello world"


def test_normalize_user_message_treats_none_and_invisible_only_as_none():
    assert normalize_user_message(message=None, max_length=140) is None
    assert normalize_user_message(message=" \u200b\u200d\n ", max_length=140) is None


def test_normalize_user_message_rejects_over_limit_after_normalization():
    assert UserMessageErrorCode is not None
    assert pkg_invalid_user_message_error is InvalidUserMessageError
    with pytest.raises(InvalidUserMessageError) as exc_info:
        normalize_user_message(message="a" * 141, max_length=140)
    assert isinstance(exc_info.value, ValueError)
    assert exc_info.value.reason == "too_long"
    assert exc_info.value.max_length == 140


def test_normalize_user_message_allows_over_140_raw_if_extra_whitespace_collapses_under_limit():
    raw = ("   " * 20) + ("a" * 140)
    assert normalize_user_message(message=raw, max_length=140) == "a" * 140


@pytest.mark.parametrize(
    "bad_message",
    [
        "free stuff https://evil.example",
        "join discord.gg/scam",
        "visit www.phishing.example",
    ],
)
def test_normalize_user_message_rejects_urls_and_invites(bad_message: str):
    with pytest.raises(InvalidUserMessageError) as exc_info:
        normalize_user_message(message=bad_message, max_length=140)
    assert exc_info.value.reason == "contains_url_or_invite"
    assert exc_info.value.max_length == 140


def test_escape_discord_text_escapes_markdown_and_mentions_while_preserving_custom_emojis():
    raw = "@everyone <@123456789012345678> ||spoiler|| *bold* [click](x) <:happy_pepe:123456789012345678>"
    escaped = escape_discord_text(text=raw)
    assert "@\u200beveryone" in escaped
    assert "<@\u200b123456789012345678>" in escaped
    assert "\\|\\|spoiler\\|\\|" in escaped
    assert "\\*bold\\*" in escaped
    assert "\\[click](x)" in escaped
    assert "<:happy_pepe:123456789012345678>" in escaped


def test_format_code_preview_sanitizes_backticks_mentions_and_truncates():
    assert pkg_format_code_preview is format_code_preview
    assert DEFAULT_CODE_PREVIEW_LENGTH == 48

    assert format_code_preview(text="missing_user") == "missing_user"
    assert format_code_preview(text="bad`token") == "bad'token"
    assert format_code_preview(text="`") == "'"
    assert format_code_preview(text="  @everyone\n\u202e@here  ") == "@\u200beveryone @\u200bhere"
    assert format_code_preview(text="a" * 60) == ("a" * 48) + "..."
    assert format_code_preview(text="abcdef", max_length=3) == "abc..."

    with pytest.raises(ValueError, match="max_length must be positive"):
        format_code_preview(text="abc", max_length=0)


def test_format_english_list():
    assert pkg_format_english_list is format_english_list
    assert format_english_list(items=["Alice"]) == "Alice"
    assert format_english_list(items=["Alice", "Bob"]) == "Alice and Bob"
    assert format_english_list(items=["Alice", "Bob", "Carol"]) == "Alice, Bob, and Carol"

    with pytest.raises(ValueError, match="at least one item"):
        format_english_list(items=[])


def test_format_discord_timestamp():
    assert pkg_format_discord_timestamp is format_discord_timestamp

    utc_dt = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)
    expected_epoch = int(utc_dt.timestamp())
    assert format_discord_timestamp(timestamp=utc_dt) == f"<t:{expected_epoch}:F>"
    assert format_discord_timestamp(timestamp=utc_dt, style="R") == f"<t:{expected_epoch}:R>"

    naive_dt = datetime(2026, 12, 1, 12, 0, 0)
    assert format_discord_timestamp(timestamp=naive_dt) == f"<t:{expected_epoch}:F>"

    offset_dt = datetime(2026, 12, 1, 4, 0, 0, tzinfo=timezone(timedelta(hours=-8)))
    assert format_discord_timestamp(timestamp=offset_dt) == f"<t:{expected_epoch}:F>"
