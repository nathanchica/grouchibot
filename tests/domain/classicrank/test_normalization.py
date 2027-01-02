"""Unit tests for pure ClassicRank normalization and URL-path lookup guards."""

import pytest

from domain.classicrank.constants import (
    CLASSICRANK_CHARACTER_NAME_MAX_LENGTH,
    CLASSICRANK_GUILD_NAME_MAX_LENGTH,
    CLASSICRANK_TEXT_FIELD_MAX_LENGTH,
    CLASSICRANK_WORLD_MAX_LENGTH,
)
from domain.classicrank.errors import ClassicRankError, ClassicRankErrorCode
from domain.classicrank.normalization import (
    ClassicRankGuildPathNameError,
    normalize_bounded_classicrank_guild_name,
    normalize_bounded_classicrank_name,
    normalize_classicrank_character_name,
    normalize_classicrank_character_name_key,
    normalize_classicrank_guild_lookup_name,
    normalize_classicrank_guild_name,
    normalize_classicrank_guild_name_key,
    normalize_classicrank_guild_path_name,
    normalize_classicrank_lookup_name,
    normalize_classicrank_text,
    normalize_classicrank_world,
)


def test_normalize_classicrank_lookup_name_valid_and_invalid() -> None:
    assert normalize_classicrank_lookup_name(raw_name="  Asianeu  ") == "Asianeu"
    assert normalize_classicrank_lookup_name(raw_name="Cafe\u0301") == "Caf\u00e9"
    assert normalize_classicrank_lookup_name(raw_name="a" * CLASSICRANK_CHARACTER_NAME_MAX_LENGTH) == (
        "a" * CLASSICRANK_CHARACTER_NAME_MAX_LENGTH
    )

    for bad in (
        None,
        123,
        "",
        "   ",
        "two words",
        "line\nbreak",
        "tab\tchar",
        "bad/slash",
        "bad\\slash",
        "bad?query",
        "bad#frag",
        "bad,comma",
        "bad%pct",
        ".",
        "..",
        "ctrl\x00char",
        "zw\u200bchar",
        "a" * (CLASSICRANK_CHARACTER_NAME_MAX_LENGTH + 1),
    ):
        with pytest.raises(ClassicRankError) as exc_info:
            normalize_classicrank_lookup_name(raw_name=bad)
        assert exc_info.value.code is ClassicRankErrorCode.INVALID_NAME


def test_normalize_classicrank_guild_lookup_name_valid_and_invalid() -> None:
    assert normalize_classicrank_guild_lookup_name(raw_name="  ChaneI  ") == "ChaneI"
    assert normalize_classicrank_guild_lookup_name(raw_name="Dark Knights") == "Dark Knights"
    assert normalize_classicrank_guild_lookup_name(raw_name="Dark  Knights") == "Dark Knights"
    assert normalize_classicrank_guild_lookup_name(raw_name="Cafe\u0301 Guild") == "Caf\u00e9 Guild"
    assert normalize_classicrank_guild_lookup_name(raw_name="G" * CLASSICRANK_GUILD_NAME_MAX_LENGTH) == (
        "G" * CLASSICRANK_GUILD_NAME_MAX_LENGTH
    )

    for bad in (
        None,
        123,
        "",
        "   ",
        "tab\tname",
        "line\nname",
        "nbsp\u00a0name",
        "bad/slash",
        "bad\\slash",
        "bad?query",
        "bad#frag",
        "bad%pct",
        ".",
        "..",
        "ctrl\x00char",
        "zw\u200bchar",
        "zwj\u200dchar",
        "\u0301",
        "G" * (CLASSICRANK_GUILD_NAME_MAX_LENGTH + 1),
    ):
        with pytest.raises(ClassicRankError) as exc_info:
            normalize_classicrank_guild_lookup_name(raw_name=bad)
        assert exc_info.value.code is ClassicRankErrorCode.INVALID_NAME


def test_normalize_classicrank_world_valid_and_invalid() -> None:
    assert normalize_classicrank_world(world="  Windia  ") == "windia"
    assert normalize_classicrank_world(world="old_school-1") == "old_school-1"
    for bad in ("", "   ", "has space", "bad/world", "a" * (CLASSICRANK_WORLD_MAX_LENGTH + 1)):
        with pytest.raises(ValueError, match="world must match"):
            normalize_classicrank_world(world=bad)


def test_normalize_bounded_names_and_keys() -> None:
    assert normalize_classicrank_character_name(name="  Cafe\u0301  ") == "Caf\u00e9"
    assert normalize_classicrank_character_name_key(name="Cafe\u0301") == "caf\u00e9"
    assert normalize_bounded_classicrank_name(name="Hero") == "Hero"
    assert normalize_bounded_classicrank_name(name="  \u200b  ") is None
    assert normalize_bounded_classicrank_name(name="a" * (CLASSICRANK_CHARACTER_NAME_MAX_LENGTH + 1)) is None

    assert normalize_classicrank_guild_name(name="  Cafe\u0301  Guild  ") == "Caf\u00e9 Guild"
    assert normalize_classicrank_guild_name_key(name="Cafe\u0301 Guild") == "caf\u00e9 guild"
    assert normalize_bounded_classicrank_guild_name(name="Dark Knights") == "Dark Knights"
    assert normalize_bounded_classicrank_guild_name(name="  ") is None
    assert normalize_bounded_classicrank_guild_name(name="G" * (CLASSICRANK_GUILD_NAME_MAX_LENGTH + 1)) is None


def test_normalize_classicrank_text() -> None:
    assert normalize_classicrank_text(text="  Dark   Knight \n ") == "Dark Knight"
    assert normalize_classicrank_text(text="   \u200b ") is None
    assert normalize_classicrank_text(text="x" * CLASSICRANK_TEXT_FIELD_MAX_LENGTH) is not None
    assert normalize_classicrank_text(text="x" * (CLASSICRANK_TEXT_FIELD_MAX_LENGTH + 1)) is None
    assert normalize_classicrank_text(text="hello", max_length=4) is None


def test_normalize_classicrank_guild_path_name_raises_typed_error() -> None:
    assert normalize_classicrank_guild_path_name(raw_name="  Dark   Knights  ") == "Dark Knights"

    expected_reasons: list[tuple[object, str]] = [
        (42, "not_a_string"),
        ("   ", "empty"),
        ("ctrl\x00char", "unsafe_chars"),
        ("nbsp\u00a0name", "whitespace"),
        ("bad/slash", "invalid_chars"),
        ("..", "invalid_chars"),
        ("G" * (CLASSICRANK_GUILD_NAME_MAX_LENGTH + 1), "too_long"),
    ]
    for raw_name, expected_reason in expected_reasons:
        with pytest.raises(ClassicRankGuildPathNameError) as exc_info:
            normalize_classicrank_guild_path_name(raw_name=raw_name)
        assert exc_info.value.reason == expected_reason
