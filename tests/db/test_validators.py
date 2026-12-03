from datetime import UTC, datetime, timedelta, timezone
from uuid import UUID

import pytest

from db.constants import EmbedColor, FameSource
from db.validators import (
    coerce_id_str,
    ensure_distinct_fame_emojis,
    ensure_utc_datetime,
    normalize_discord_id,
    normalize_discord_ids,
    normalize_optional_discord_id,
    normalize_role_ids,
    validate_embed_color,
    validate_fame_card_action,
    validate_fame_card_id,
    validate_fame_emoji_ids,
    validate_fame_source,
)


def test_ensure_utc_datetime_handles_naive_utc_and_offset_aware():
    naive = datetime(2026, 12, 1, 15, 30, 0)
    assert ensure_utc_datetime(naive) == datetime(2026, 12, 1, 15, 30, 0, tzinfo=UTC)

    already_utc = datetime(2026, 12, 1, 15, 30, 0, tzinfo=UTC)
    assert ensure_utc_datetime(already_utc) == already_utc

    pst = timezone(timedelta(hours=-8))
    aware_pst = datetime(2026, 12, 1, 7, 30, 0, tzinfo=pst)
    converted = ensure_utc_datetime(aware_pst)
    assert converted.tzinfo == UTC
    assert converted == datetime(2026, 12, 1, 15, 30, 0, tzinfo=UTC)


@pytest.mark.parametrize(("value", "expected"), [("12345", "12345"), (12345, "12345"), (" 99 ", " 99 ")])
def test_coerce_id_str_accepts_strings_and_ints(value: object, expected: str):
    assert coerce_id_str(value) == expected


@pytest.mark.parametrize("bad_value", [None, True, False])
def test_coerce_id_str_rejects_none_and_booleans(bad_value: object):
    with pytest.raises(ValueError, match="ID must be a non-empty string"):
        coerce_id_str(bad_value)


@pytest.mark.parametrize(("value", "expected"), [("123", "123"), ("  456  ", "456"), (789, "789"), (0, "0")])
def test_normalize_discord_id_strips_and_coerces(value: object, expected: str):
    assert normalize_discord_id(value) == expected


@pytest.mark.parametrize("bad_value", [None, True, False, "", "   "])
def test_normalize_discord_id_rejects_invalid_values(bad_value: object):
    with pytest.raises(ValueError, match="server_id must be a non-empty string"):
        normalize_discord_id(bad_value, field_name="server_id")


def test_normalize_optional_discord_id():
    assert normalize_optional_discord_id(None) is None
    assert normalize_optional_discord_id("  123  ", field_name="source_id") == "123"
    assert normalize_optional_discord_id(456, field_name="source_id") == "456"

    for bad_value in (True, "", "   "):
        with pytest.raises(ValueError, match="source_id must be a non-empty string"):
            normalize_optional_discord_id(bad_value, field_name="source_id")


def test_normalize_discord_ids_deduplicates_preserving_order():
    raw = (item for item in [" 222 ", "111", "222", 333, "333"])
    assert normalize_discord_ids(raw) == ["222", "111", "333"]
    assert normalize_discord_ids([]) == []


@pytest.mark.parametrize("bad_container", ["123", b"123"])
def test_normalize_discord_ids_rejects_single_string_or_bytes(bad_container: object):
    with pytest.raises(TypeError, match="target_ids must be an iterable of ID strings"):
        normalize_discord_ids(bad_container, param_name="target_ids")  # type: ignore[arg-type]


@pytest.mark.parametrize("bad_item", [None, True, "", "   "])
def test_normalize_discord_ids_rejects_invalid_element(bad_item: object):
    with pytest.raises(ValueError, match="receiver_id must be a non-empty string"):
        normalize_discord_ids(["111", bad_item], field_name="receiver_id")  # type: ignore[list-item]


def test_normalize_role_ids():
    assert normalize_role_ids([" 10 ", "20", "10"]) == ["10", "20"]

    with pytest.raises(TypeError, match="role_ids"):
        normalize_role_ids("10")

    with pytest.raises(ValueError, match="role_id"):
        normalize_role_ids(["10", "   "])


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (FameSource.FAME_REACTION, FameSource.FAME_REACTION),
        ("fame_raise_command", FameSource.FAME_RAISE_COMMAND),
        ("  GIVE_FAME_BUTTON ", FameSource.GIVE_FAME_BUTTON),
    ],
)
def test_validate_fame_source_accepts_enum_and_normalized_strings(value: object, expected: FameSource):
    assert validate_fame_source(value) is expected


def test_validate_fame_source_rejects_unknown_or_non_string():
    with pytest.raises(ValueError, match="Unsupported fame source"):
        validate_fame_source("unknown_source")

    for bad_value in (None, 123, True):
        with pytest.raises(ValueError, match="source must be a source name string"):
            validate_fame_source(bad_value)


def test_validate_fame_card_id():
    raw_uuid = "12345678-1234-5678-1234-567812345678"
    expected_hex = "12345678123456781234567812345678"

    assert validate_fame_card_id(UUID(raw_uuid)) == expected_hex
    assert validate_fame_card_id(f"  {raw_uuid.upper()} ") == expected_hex
    assert validate_fame_card_id(expected_hex.upper()) == expected_hex

    for bad_type in (None, 123, True):
        with pytest.raises(ValueError, match="card_id must be a valid UUID string"):
            validate_fame_card_id(bad_type)

    for bad_str in ("", "   ", "not-a-uuid"):
        with pytest.raises(ValueError, match="card_id must be a valid UUID string"):
            validate_fame_card_id(bad_str)


def test_validate_fame_card_action():
    assert validate_fame_card_action("raise") == "raise"
    assert validate_fame_card_action("  RAISE ") == "raise"

    for bad_action in ("drop", "set", "", 123, None):
        with pytest.raises(ValueError, match="Unsupported fame card action"):
            validate_fame_card_action(bad_action)


def test_ensure_distinct_fame_emojis():
    ensure_distinct_fame_emojis(fame_emoji_id=None, defame_emoji_id=None)
    ensure_distinct_fame_emojis(fame_emoji_id="123", defame_emoji_id=None)
    ensure_distinct_fame_emojis(fame_emoji_id=None, defame_emoji_id="123")
    ensure_distinct_fame_emojis(fame_emoji_id="⭐", defame_emoji_id="👎")

    with pytest.raises(ValueError, match="fame_emoji_id and defame_emoji_id must be different"):
        ensure_distinct_fame_emojis(fame_emoji_id="⭐", defame_emoji_id="⭐️")

    with pytest.raises(ValueError, match="fame_emoji_id and defame_emoji_id must be different"):
        ensure_distinct_fame_emojis(fame_emoji_id="777", defame_emoji_id="777")


def test_validate_fame_emoji_ids():
    assert validate_fame_emoji_ids() == (None, None)
    assert validate_fame_emoji_ids(fame_emoji_id=" 123 ", defame_emoji_id=None) == ("123", None)
    assert validate_fame_emoji_ids(fame_emoji_id=" ⭐ ", defame_emoji_id="<a:boo:987654321>") == (
        "⭐",
        "987654321",
    )

    with pytest.raises(ValueError, match="fame_emoji_id"):
        validate_fame_emoji_ids(fame_emoji_id="invalid")

    with pytest.raises(ValueError, match="defame_emoji_id"):
        validate_fame_emoji_ids(defame_emoji_id="")

    for fame, defame in (("777", " 777 "), ("777", "<:star:777>"), ("⭐", "⭐️")):
        with pytest.raises(ValueError, match="must be different"):
            validate_fame_emoji_ids(fame_emoji_id=fame, defame_emoji_id=defame)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (EmbedColor.GOLD, EmbedColor.GOLD),
        ("aqua", EmbedColor.AQUA),
        ("  BLURPLE ", EmbedColor.BLURPLE),
    ],
)
def test_validate_embed_color_accepts_enum_and_normalized_strings(value: object, expected: EmbedColor):
    assert validate_embed_color(value) is expected


@pytest.mark.parametrize("bad_color", ["", "cyan", "#00FFFF", 0x00FFFF, True, None])
def test_validate_embed_color_rejects_invalid_values(bad_color: object):
    with pytest.raises(ValueError, match="embed_color"):
        validate_embed_color(bad_color)
