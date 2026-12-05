from datetime import UTC, datetime, timedelta, timezone
from unittest.mock import MagicMock

import discord
import pytest

from db.constants import (
    DEFAULT_TEMP_PARTY_DURATION,
    MAX_TEMP_PARTY_SECONDS,
    MIN_TEMP_PARTY_SECONDS,
    PARTY_ALIAS_MAX_LENGTH,
    PARTY_BIO_MAX_LENGTH,
    PARTY_DESCRIPTION_MAX_LENGTH,
    PARTY_NAME_MAX_LENGTH,
    PARTY_RESERVED_ALIASES,
)
from services.party.errors import (
    PARTY_ANNOUNCE_MAX_LENGTH,
    InvalidPartyAliasError,
    InvalidPartyAnnouncementError,
    InvalidPartyBioError,
    InvalidPartyDescriptionError,
    InvalidPartyDurationError,
    InvalidPartyNameError,
    PartyServiceError,
)
from services.party.validation import (
    compute_temp_member_expires_at,
    validate_party_alias,
    validate_party_announcement,
    validate_party_bio,
    validate_party_description,
    validate_party_duration,
    validate_party_name,
)


def test_validate_party_name():
    assert validate_party_name(name="  Hard   Lucid\nRun  ") == "Hard Lucid Run"
    assert validate_party_name(name="a" * PARTY_NAME_MAX_LENGTH) == "a" * PARTY_NAME_MAX_LENGTH

    for missing in (None, 123, True, "", "   \n\t ", "\u200b"):
        with pytest.raises(InvalidPartyNameError) as exc_info:
            validate_party_name(name=missing)
        assert isinstance(exc_info.value, PartyServiceError)
        assert exc_info.value.reason == "missing"

    with pytest.raises(InvalidPartyNameError) as long_exc:
        validate_party_name(name="a" * (PARTY_NAME_MAX_LENGTH + 1))
    assert long_exc.value.reason == "too_long"
    assert long_exc.value.max_length == PARTY_NAME_MAX_LENGTH


def test_validate_party_alias():
    assert validate_party_alias(alias="  Lucid_1- ") == "lucid_1-"
    assert validate_party_alias(alias="A") == "a"
    assert validate_party_alias(alias="12345678") == "12345678"

    for missing in (None, 123, True, "", "   \t\n "):
        with pytest.raises(InvalidPartyAliasError) as exc_info:
            validate_party_alias(alias=missing)
        assert exc_info.value.reason == "missing"

    for bad_format in ("too_long9", "has space", "boss!", "café", "a.b"):
        with pytest.raises(InvalidPartyAliasError) as exc_info:
            validate_party_alias(alias=bad_format)
        assert exc_info.value.reason == "invalid_format"
        assert exc_info.value.max_length == PARTY_ALIAS_MAX_LENGTH

    assert len(PARTY_RESERVED_ALIASES) == 15
    assert {"promote", "demote"} <= PARTY_RESERVED_ALIASES
    assert "host" not in PARTY_RESERVED_ALIASES
    for reserved in PARTY_RESERVED_ALIASES:
        with pytest.raises(InvalidPartyAliasError) as exc_info:
            validate_party_alias(alias=f" {reserved.upper()} ")
        assert exc_info.value.reason == "reserved"
        assert exc_info.value.alias == reserved
        assert validate_party_alias(alias=f" {reserved.upper()} ", allow_reserved=True) == reserved


def test_validate_party_description_and_bio():
    assert validate_party_description(description=None) is None
    assert validate_party_description(description="   \n\t ") is None
    assert validate_party_description(description="\u200b") is None
    assert validate_party_description(description="  Bring   pots\nand buffs ") == "Bring pots and buffs"
    assert (
        validate_party_description(description="d" * PARTY_DESCRIPTION_MAX_LENGTH) == "d" * PARTY_DESCRIPTION_MAX_LENGTH
    )

    with pytest.raises(ValueError, match="description must be a string"):
        validate_party_description(description=123)

    with pytest.raises(InvalidPartyDescriptionError) as desc_exc:
        validate_party_description(description="d" * (PARTY_DESCRIPTION_MAX_LENGTH + 1))
    assert desc_exc.value.reason == "too_long"
    assert desc_exc.value.max_length == PARTY_DESCRIPTION_MAX_LENGTH

    assert validate_party_bio(bio=None) is None
    assert validate_party_bio(bio="  ") is None
    assert validate_party_bio(bio="  Bishop\nLv 265 ") == "Bishop Lv 265"
    assert validate_party_bio(bio="b" * PARTY_BIO_MAX_LENGTH) == "b" * PARTY_BIO_MAX_LENGTH

    with pytest.raises(ValueError, match="bio must be a string"):
        validate_party_bio(bio=True)

    with pytest.raises(InvalidPartyBioError) as bio_exc:
        validate_party_bio(bio="b" * (PARTY_BIO_MAX_LENGTH + 1))
    assert bio_exc.value.reason == "too_long"
    assert bio_exc.value.max_length == PARTY_BIO_MAX_LENGTH


def test_validate_party_duration_and_compute_expires_at():
    assert validate_party_duration(raw_duration=None) == DEFAULT_TEMP_PARTY_DURATION
    assert validate_party_duration(raw_duration="") == DEFAULT_TEMP_PARTY_DURATION
    assert validate_party_duration(raw_duration="   ") == DEFAULT_TEMP_PARTY_DURATION
    assert validate_party_duration(raw_duration="1m") == timedelta(minutes=1)
    assert validate_party_duration(raw_duration="1h 30m") == timedelta(hours=1, minutes=30)
    assert validate_party_duration(raw_duration="5y") == timedelta(days=5 * 365)

    for bad_input, expected_reason in (
        ("59s", "too_short"),
        ("0s", "non_positive"),
        ("-5m", "non_positive"),
        ("5 years 1s", "too_long"),
        ("30", "missing_unit"),
        ("nonsense", "unparseable"),
    ):
        with pytest.raises(InvalidPartyDurationError) as exc_info:
            validate_party_duration(raw_duration=bad_input)
        assert exc_info.value.reason == expected_reason
        assert exc_info.value.min_seconds == MIN_TEMP_PARTY_SECONDS
        assert exc_info.value.max_seconds == MAX_TEMP_PARTY_SECONDS

    pst = timezone(timedelta(hours=-8))
    now_pst = datetime(2026, 12, 4, 2, 30, 15, 789000, tzinfo=pst)
    assert compute_temp_member_expires_at(duration=timedelta(minutes=30), now=now_pst) == datetime(
        2026, 12, 4, 11, 0, 15, tzinfo=UTC
    )


def test_validate_party_announcement_and_sanitization():
    for missing in (None, 123, "", "   \n\t ", "\u200b"):
        with pytest.raises(InvalidPartyAnnouncementError) as exc_info:
            validate_party_announcement(message=missing)
        assert exc_info.value.reason == "missing"

    with pytest.raises(InvalidPartyAnnouncementError) as long_exc:
        validate_party_announcement(message="x" * (PARTY_ANNOUNCE_MAX_LENGTH + 1))
    assert long_exc.value.reason == "too_long"
    assert long_exc.value.max_length == PARTY_ANNOUNCE_MAX_LENGTH

    assert validate_party_announcement(message="x" * PARTY_ANNOUNCE_MAX_LENGTH) == "x" * PARTY_ANNOUNCE_MAX_LENGTH
    assert validate_party_announcement(message="  Line 1\r\nLine 2  ") == "Line 1\nLine 2"

    role_id = 400000000000000001
    everyone_role_id = 400000000000000002
    missing_role_id = 400000000000000099

    raiders_role = MagicMock(spec=discord.Role, name="Raiders")
    raiders_role.id = role_id
    raiders_role.name = "Raiders"

    sneaky_role = MagicMock(spec=discord.Role)
    sneaky_role.id = everyone_role_id
    sneaky_role.name = "everyone"

    guild = MagicMock(spec=discord.Guild)
    guild.get_role = MagicMock(side_effect=lambda rid: raiders_role if rid == role_id else None)

    sanitized = validate_party_announcement(
        message=(
            f"Ping @everyone @HERE \u200b@everyone <@&{role_id}> <@&{everyone_role_id}> "
            f"<@&{missing_role_id}> and <@123456789012345678>"
        ),
        guild=guild,
        role_mentions=[sneaky_role],
    )
    assert "@everyone" not in sanitized
    assert "@HERE" not in sanitized
    assert f"<@&{missing_role_id}>" not in sanitized
    assert "@Raiders" in sanitized
    assert "@\u200beveryone" in sanitized
    assert "@\u200bHERE" in sanitized
    assert f"<@\u200b&{missing_role_id}>" in sanitized
    assert "<@123456789012345678>" in sanitized

    # Length limit is enforced after sanitization (mass mentions, unresolvable roles, and long role names).
    with pytest.raises(InvalidPartyAnnouncementError) as mass_over:
        validate_party_announcement(message=("x" * (PARTY_ANNOUNCE_MAX_LENGTH - 9)) + "@everyone")
    assert mass_over.value.reason == "too_long"

    with pytest.raises(InvalidPartyAnnouncementError) as role_escape_over:
        validate_party_announcement(
            message=("x" * (PARTY_ANNOUNCE_MAX_LENGTH - len(f"<@&{missing_role_id}>"))) + f"<@&{missing_role_id}>",
            guild=guild,
        )
    assert role_escape_over.value.reason == "too_long"

    long_role_id = 400000000000000003
    long_role = MagicMock(spec=discord.Role)
    long_role.id = long_role_id
    long_role.name = "A" * 50
    with pytest.raises(InvalidPartyAnnouncementError) as long_role_over:
        validate_party_announcement(
            message=("x" * (PARTY_ANNOUNCE_MAX_LENGTH - len(f"<@&{long_role_id}>"))) + f"<@&{long_role_id}>",
            role_mentions=[long_role],
        )
    assert long_role_over.value.reason == "too_long"

    shrunk = validate_party_announcement(
        message=("x" * (PARTY_ANNOUNCE_MAX_LENGTH - len("@Raiders"))) + f"<@&{role_id}>",
        guild=guild,
    )
    assert len(shrunk) == PARTY_ANNOUNCE_MAX_LENGTH
    assert shrunk.endswith("@Raiders")

    nested_mention_role_id = 400000000000000004
    nested_mention_role = MagicMock(spec=discord.Role)
    nested_mention_role.id = nested_mention_role_id
    nested_mention_role.name = "Ops <@&123456789012345678> <@987654321098765432> @everyone"
    nested_sanitized = validate_party_announcement(
        message=f"Ping <@&{nested_mention_role_id}> now",
        role_mentions=[nested_mention_role],
    )
    assert "<@&123456789012345678>" not in nested_sanitized
    assert "<@987654321098765432>" not in nested_sanitized
    assert "@everyone" not in nested_sanitized
    assert "<@\u200b&123456789012345678>" in nested_sanitized
    assert "<@\u200b987654321098765432>" in nested_sanitized
    assert "@\u200beveryone" in nested_sanitized
