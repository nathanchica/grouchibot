from unittest.mock import MagicMock

import discord
import pytest

from utils.emoji import (
    emoji_comparison_key,
    extract_reaction_emoji,
    is_single_unicode_emoji,
    normalize_emoji,
    normalize_optional_emoji,
)


@pytest.mark.parametrize(
    "value",
    ["⭐", "⭐️", "👍🏽", "❤️", "❤", "1️⃣", "🇺🇸", "👨‍👩‍👧‍👦", "🏳️‍🌈", "🏴󠁧󠁢󠁥󠁮󠁧󠁿"],
)
def test_is_single_unicode_emoji_accepts_standard_emojis(value: str):
    assert is_single_unicode_emoji(value) is True


@pytest.mark.parametrize(
    "value",
    [
        "",
        "   ",
        "star",
        ":star:",
        "⭐⭐",
        "⭐ ⭐",
        "★",
        "♡",
        "🏽",
        "\ufe0f",
        "⭐\u200d🚀",
        "⭐\ufe0f\ufe0f",
        "❤️\ufe0f",
        "❤\ufe0e\ufe0f",
        "❤️\ufe0e",
        "1️⃣\ufe0f",
    ],
)
def test_is_single_unicode_emoji_rejects_non_emojis_and_invalid_sequences(value: str):
    assert is_single_unicode_emoji(value) is False


def test_emoji_comparison_key_strips_variation_selectors():
    assert emoji_comparison_key("⭐") == emoji_comparison_key("⭐️")
    assert emoji_comparison_key("❤️") == emoji_comparison_key("❤")
    assert emoji_comparison_key("⭐\ufe0e") == "⭐"
    assert emoji_comparison_key("123456789") == "123456789"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (" 444555666777 ", "444555666777"),
        (777, "777"),
        (0, "0"),
        ("<:star:123456789012345678>", "123456789012345678"),
        ("<a:party_star:987654321>", "987654321"),
        (" ⭐ ", "⭐"),
        ("⭐️", "⭐️"),
    ],
)
def test_normalize_emoji_accepts_valid_inputs(raw: object, expected: str):
    assert normalize_emoji(raw) == expected
    assert normalize_optional_emoji(raw) == expected


def test_normalize_optional_emoji_returns_none_for_none():
    assert normalize_optional_emoji(None) is None


@pytest.mark.parametrize("bad_value", ["", "   ", "star", ":star:", "<:star:abc>", -1, True, False, None, 1.5])
def test_normalize_emoji_rejects_invalid_inputs(bad_value: object):
    with pytest.raises(ValueError, match="custom_field"):
        normalize_emoji(bad_value, field_name="custom_field")


@pytest.mark.parametrize(
    ("emoji", "expected"),
    [
        (discord.PartialEmoji(name="⭐"), "⭐"),
        (discord.PartialEmoji(name="⭐️"), "⭐️"),
        (discord.PartialEmoji(name="plusfame", id=123456789012345678), "123456789012345678"),
        (discord.PartialEmoji(name="party", id=987654321, animated=True), "987654321"),
        (" ⭐ ", "⭐"),
        ("   ", None),
        (None, None),
    ],
)
def test_extract_reaction_emoji_handles_partial_emoji_and_edge_cases(
    emoji: discord.PartialEmoji | str | None,
    expected: str | None,
):
    payload = MagicMock()
    payload.emoji = emoji
    assert extract_reaction_emoji(payload=payload) == expected


def test_extract_reaction_emoji_handles_missing_attr_and_blank_or_non_string_name():
    assert extract_reaction_emoji(payload=MagicMock(spec=[])) is None

    blank_name = MagicMock()
    blank_name.emoji = MagicMock(id=None)
    blank_name.emoji.name = "   "
    assert extract_reaction_emoji(payload=blank_name) is None

    non_str_name = MagicMock()
    non_str_name.emoji = MagicMock(id=None)
    non_str_name.emoji.name = None
    assert extract_reaction_emoji(payload=non_str_name) is None
