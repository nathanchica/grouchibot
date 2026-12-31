from datetime import UTC, datetime

import pytest

from utils.text import (
    DEFAULT_CODE_PREVIEW_LENGTH,
    InvalidUserMessageError,
    clean_multiline,
    contains_url_or_invite,
    escape_discord_mentions,
    escape_discord_text,
    format_bounded_discord_text,
    format_code_preview,
    format_discord_timestamp,
    format_english_list,
    has_visible_chars,
    normalize_multiline,
    normalize_single_line,
    normalize_user_message,
    strip_unsafe_chars,
)


def test_strip_unsafe_chars_drops_control_and_format_chars_but_keeps_zwj_and_whitespace() -> None:
    text = "hi\u200b\u202e\x00\x07\t\nthere\u200d!"

    assert strip_unsafe_chars(text=text) == "hi\t\nthere\u200d!"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("  hello   world \n\t !  ", "hello world !"),
        ("\u200b\x00   \t\n ", None),
        ("\u0301\u0302", None),
        ("", None),
    ],
)
def test_normalize_single_line(raw: str, expected: str | None) -> None:
    assert normalize_single_line(text=raw) == expected


def test_normalize_multiline_preserves_internal_newlines_and_rejects_invisible_text() -> None:
    assert normalize_multiline(text=" \r\n line 1 \r\n\r line 2 \x00\u200b ") == "line 1 \n\n line 2"
    assert normalize_multiline(text="\n \u200b \r\n ") is None
    assert normalize_multiline(text="\u0301") is None


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("hello", True),
        ("👍", True),
        ("", False),
        ("   \t\n ", False),
        ("\u200b\u200d\x00", False),
        ("\u0301\u0302", False),
    ],
)
def test_has_visible_chars(text: str, expected: bool) -> None:
    assert has_visible_chars(text=text) is expected


def test_clean_multiline_normalizes_line_endings_and_preserves_outer_whitespace() -> None:
    assert clean_multiline(text="  line 1\r\nline 2\rline 3\x00\u200b\u200d  ") == "  line 1\nline 2\nline 3\u200d  "
    assert clean_multiline(text="\r\n \u200b \r") == "\n  \n"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("visit https://example.com", True),
        ("check HTTP://example.org/path", True),
        ("join discord.gg/abc123", True),
        ("invite https://discord.com/invite/xyz", True),
        ("legacy DISCORDAPP.COM/INVITE/xyz", True),
        ("plain message without links", False),
        ("discord.com/channels/1/2/3 is not matched without scheme", False),
    ],
)
def test_contains_url_or_invite(text: str, expected: bool) -> None:
    assert contains_url_or_invite(text=text) is expected


def test_normalize_user_message_accepts_valid_and_blank_inputs() -> None:
    assert normalize_user_message(message=None, max_length=50) is None
    assert normalize_user_message(message="   \u200b\n ", max_length=50) is None
    assert normalize_user_message(message="  hello\u200b\nworld  ", max_length=50) == "hello world"


def test_normalize_user_message_raises_for_too_long_and_urls() -> None:
    with pytest.raises(InvalidUserMessageError) as long_exc:
        normalize_user_message(message="abcdef", max_length=5)

    assert long_exc.value.reason == "too_long"
    assert long_exc.value.max_length == 5

    with pytest.raises(InvalidUserMessageError) as url_exc:
        normalize_user_message(message="join discord.gg/grouch", max_length=100)

    assert url_exc.value.reason == "contains_url_or_invite"
    assert url_exc.value.max_length == 100


def test_escape_discord_text_escapes_mentions_markdown_brackets_and_keeps_custom_emojis() -> None:
    raw = (
        "@everyone @here <@123456789012345678> <@!123456789012345678> <@&123456789012345678> "
        "<:wave_1:12345678901234567> *bold* [link](url) <a:dance:123456789012345678>"
    )

    default_escaped = escape_discord_text(text=raw)
    assert default_escaped == (
        "@\u200beveryone @\u200bhere "
        "<@\u200b123456789012345678> <@\u200b!123456789012345678> <@\u200b&123456789012345678> "
        "<:wave_1:12345678901234567> \\*bold\\* \\[link](url) <a:dance:123456789012345678>"
    )

    bracket_escaped = escape_discord_text(text=raw, escape_brackets=True)
    assert bracket_escaped == (
        "@\u200beveryone @\u200bhere "
        "<@\u200b123456789012345678> <@\u200b!123456789012345678> <@\u200b&123456789012345678> "
        "<:wave_1:12345678901234567> \\*bold\\* \\[link\\](url) <a:dance:123456789012345678>"
    )


def test_escape_discord_text_preserves_single_pipes_and_breaks_consecutive_pipes() -> None:
    assert escape_discord_text(text="Alice | Bob") == "Alice | Bob"
    assert escape_discord_text(text="Alice | Bob", escape_brackets=True) == "Alice | Bob"

    assert escape_discord_text(text="||secret||") == "|\u200b|secret|\u200b|"
    assert escape_discord_text(text="||secret||", escape_brackets=True) == "|\u200b|secret|\u200b|"
    assert escape_discord_text(text="|||triple||||") == "|\u200b|\u200b|triple|\u200b|\u200b|\u200b|"
    assert escape_discord_text(text=r"\||x||", escape_brackets=True) == "\\\\|\u200b|x|\u200b|"
    assert escape_discord_text(text="[||click||](url)") == "\\[|\u200b|click|\u200b|](url)"
    assert escape_discord_text(text="[||click||](url)", escape_brackets=True) == "\\[|\u200b|click|\u200b|\\](url)"
    assert escape_discord_text(text="|\u200b|secret|\u200b|", escape_brackets=True) == "|\u200b|secret|\u200b|"

    # Ensure non-bracket mode still escapes block-level Discord markdown without touching single pipes.
    assert escape_discord_text(text="## heading | one\n> quote\n- item") == "\\## heading | one\n\\> quote\n\\- item"


def test_escape_discord_text_preserves_single_intraword_underscores_and_escapes_others() -> None:
    for escape_brackets in (False, True):
        assert escape_discord_text(text="Alice_Smith", escape_brackets=escape_brackets) == "Alice_Smith"
        assert escape_discord_text(text="zak_1 café_latte", escape_brackets=escape_brackets) == "zak_1 café_latte"
        # Decomposed Unicode combining marks attached to a word base stay intraword, even without an NFC form.
        assert escape_discord_text(text="cafe\u0301_latte", escape_brackets=escape_brackets) == "cafe\u0301_latte"
        assert escape_discord_text(text="g\u0301_latte", escape_brackets=escape_brackets) == "g\u0301_latte"
        assert escape_discord_text(text="e\u0301\u0327_x", escape_brackets=escape_brackets) == "e\u0301\u0327_x"
        # Standalone or underscore-attached combining marks are not treated as word characters.
        assert escape_discord_text(text="\u0301_latte", escape_brackets=escape_brackets) == "\u0301\\_latte"
        assert escape_discord_text(text=" \u0301_latte", escape_brackets=escape_brackets) == " \u0301\\_latte"
        assert escape_discord_text(text="a_\u0301b", escape_brackets=escape_brackets) == "a\\_\u0301b"
        assert escape_discord_text(text="_italic_", escape_brackets=escape_brackets) == "\\_italic\\_"
        assert escape_discord_text(text="__underline__", escape_brackets=escape_brackets) == "\\_\\_underline\\_\\_"
        assert escape_discord_text(text="a__b__c", escape_brackets=escape_brackets) == "a\\_\\_b\\_\\_c"
        assert escape_discord_text(text="_a_b_", escape_brackets=escape_brackets) == "\\_a_b\\_"
        assert escape_discord_text(text="foo_~bar", escape_brackets=escape_brackets) == "foo\\_\\~bar"
        assert escape_discord_text(text="prefix_", escape_brackets=escape_brackets) == "prefix\\_"
        assert escape_discord_text(text="_suffix", escape_brackets=escape_brackets) == "\\_suffix"
        assert escape_discord_text(text=r"a\_b", escape_brackets=escape_brackets) == "a\\\\\\_b"


def test_escape_discord_text_neutralizes_multiple_and_nested_markdown_links() -> None:
    assert (
        escape_discord_text(text="[one](https://a.example) [two](https://b.example)")
        == "\\[one](https://a.example) \\[two](https://b.example)"
    )
    assert (
        escape_discord_text(text="[one](https://a.example) *bold* [two](https://b.example)")
        == "\\[one](https://a.example) \\*bold\\* \\[two](https://b.example)"
    )
    assert escape_discord_text(text="[*bold*](https://a.example)") == "\\[\\*bold\\*](https://a.example)"
    assert (
        escape_discord_text(text="[a [nested](https://x.example)](https://y.example)")
        == "\\[a \\[nested](https://x.example)](https://y.example)"
    )
    assert escape_discord_text(text="[a [b] c](https://y.example)") == "\\[a [b] c](https://y.example)"
    assert (
        escape_discord_text(text="[not a link] and [real](https://a.example)")
        == "[not a link] and \\[real](https://a.example)"
    )


def test_escape_discord_mentions() -> None:
    raw = "@EVERYONE @Here <@&123456789012345> <@123456789012345> <@!123456789012345678>"
    all_escaped = escape_discord_mentions(text=raw)
    assert all_escaped == (
        "@\u200bEVERYONE @\u200bHere <@\u200b&123456789012345> <@\u200b123456789012345> <@\u200b!123456789012345678>"
    )
    assert escape_discord_mentions(text=all_escaped) == all_escaped

    non_user_only = escape_discord_mentions(text=raw, include_user_mentions=False)
    assert non_user_only == (
        "@\u200bEVERYONE @\u200bHere <@\u200b&123456789012345> <@123456789012345> <@!123456789012345678>"
    )


def test_format_code_preview_replaces_backticks_escapes_mentions_truncates_and_validates_max_length() -> None:
    assert (
        format_code_preview(text="say `hi` @everyone <@123456789012345678>")
        == "say 'hi' @\u200beveryone <@\u200b123456789012345678>"
    )

    long_text = "x" * (DEFAULT_CODE_PREVIEW_LENGTH + 10)
    preview = format_code_preview(text=long_text)
    assert preview == ("x" * DEFAULT_CODE_PREVIEW_LENGTH) + "..."

    assert format_code_preview(text="abcdef", max_length=5) == "abcde..."
    assert format_code_preview(text="abcdef", max_length=2) == "ab..."

    with pytest.raises(ValueError, match="max_length must be positive"):
        format_code_preview(text="abc", max_length=0)


def test_format_english_list() -> None:
    assert format_english_list(items=["one"]) == "one"
    assert format_english_list(items=["one", "two"]) == "one and two"
    assert format_english_list(items=["one", "two", "three"]) == "one, two, and three"

    with pytest.raises(ValueError, match="at least one item"):
        format_english_list(items=[])


def test_format_discord_timestamp() -> None:
    ts = datetime(2025, 1, 2, 3, 4, 5, tzinfo=UTC)

    assert format_discord_timestamp(timestamp=ts) == f"<t:{int(ts.timestamp())}:F>"
    assert format_discord_timestamp(timestamp=ts, style="R") == f"<t:{int(ts.timestamp())}:R>"


def test_format_bounded_discord_text() -> None:
    assert format_bounded_discord_text(text="Team Alpha", max_length=50) == "Team Alpha"
    assert format_bounded_discord_text(text="Team Alpha", max_length=0) == ""
    assert format_bounded_discord_text(text="     ", max_length=20) == ""
    assert format_bounded_discord_text(text="Alice", max_length=1) == "…"

    bounded_stars = format_bounded_discord_text(text="*" * 50, max_length=16)
    assert len(bounded_stars) <= 16
    assert bounded_stars.endswith("…")

    bounded_pipes = format_bounded_discord_text(text="|" * 30, max_length=16)
    assert len(bounded_pipes) <= 16
    assert "||" not in bounded_pipes
    assert bounded_pipes.endswith("…")
