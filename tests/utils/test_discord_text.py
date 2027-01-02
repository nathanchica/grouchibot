from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest

from utils.discord_text import (
    DEFAULT_CODE_PREVIEW_LENGTH,
    escape_discord_mentions,
    escape_discord_text,
    format_bounded_discord_text,
    format_code_preview,
    format_discord_timestamp,
)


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


def test_format_discord_timestamp_handles_naive_aware_and_invalid_values() -> None:
    utc_ts = datetime(2025, 1, 2, 3, 4, 5, tzinfo=UTC)
    naive_ts = datetime(2025, 1, 2, 3, 4, 5)
    pst_ts = datetime(2025, 1, 1, 19, 4, 5, tzinfo=timezone(timedelta(hours=-8)))

    expected_epoch = int(utc_ts.timestamp())
    assert format_discord_timestamp(timestamp=utc_ts) == f"<t:{expected_epoch}:F>"
    assert format_discord_timestamp(timestamp=utc_ts, style="R") == f"<t:{expected_epoch}:R>"
    assert format_discord_timestamp(timestamp=naive_ts) == f"<t:{expected_epoch}:F>"
    assert format_discord_timestamp(timestamp=pst_ts) == f"<t:{expected_epoch}:F>"

    bad_value: Any = "2025-01-02T03:04:05Z"
    with pytest.raises(TypeError, match="Expected datetime"):
        format_discord_timestamp(timestamp=bad_value)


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
