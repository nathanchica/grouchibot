from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import discord
import pytest

from data.common.validators import MAX_BIGINT
from data.party.constants import (
    DEFAULT_TEMP_PARTY_DURATION,
    MAX_TEMP_PARTY_SECONDS,
    MIN_TEMP_PARTY_SECONDS,
    PARTY_ALIAS_MAX_LENGTH,
    PARTY_BIO_MAX_LENGTH,
    PARTY_DESCRIPTION_MAX_LENGTH,
    PARTY_NAME_MAX_LENGTH,
    PARTY_RESERVED_ALIASES,
)
from services.errors import ServiceError
from services.party.errors import PartyError, PartyErrorCode, PartyErrorContext
from services.party.validation import (
    compute_temp_member_expires_at,
    validate_party_alias,
    validate_party_bio,
    validate_party_channel,
    validate_party_description,
    validate_party_duration,
    validate_party_name,
)
from utils.duration import DurationErrorCode, DurationErrorContext


def test_validate_party_name():
    assert validate_party_name(name="  Hard   Lucid\nRun  ") == "Hard Lucid Run"
    assert validate_party_name(name="a" * PARTY_NAME_MAX_LENGTH) == "a" * PARTY_NAME_MAX_LENGTH

    for missing in (None, 123, True, "", "   \n\t ", "\u200b"):
        with pytest.raises(PartyError) as exc_info:
            validate_party_name(name=missing)
        assert isinstance(exc_info.value, ServiceError)
        assert exc_info.value.code is PartyErrorCode.NAME_MISSING

    with pytest.raises(PartyError) as long_exc:
        validate_party_name(name="a" * (PARTY_NAME_MAX_LENGTH + 1))
    assert long_exc.value.code is PartyErrorCode.NAME_TOO_LONG
    assert long_exc.value.context == PartyErrorContext(limit=PARTY_NAME_MAX_LENGTH)


def test_validate_party_alias():
    assert validate_party_alias(alias="  Lucid_1- ") == "lucid_1-"
    assert validate_party_alias(alias="A") == "a"
    assert validate_party_alias(alias="12345678") == "12345678"

    for missing in (None, 123, True, "", "   \t\n "):
        with pytest.raises(PartyError) as exc_info:
            validate_party_alias(alias=missing)
        assert exc_info.value.code is PartyErrorCode.ALIAS_MISSING

    for bad_format in ("too_long9", "has space", "boss!", "café", "a.b"):
        with pytest.raises(PartyError) as exc_info:
            validate_party_alias(alias=bad_format)
        assert exc_info.value.code is PartyErrorCode.ALIAS_INVALID_FORMAT
        assert exc_info.value.context.limit == PARTY_ALIAS_MAX_LENGTH

    assert len(PARTY_RESERVED_ALIASES) == 17
    assert {"avail", "promote", "demote", "move", "mv"} <= PARTY_RESERVED_ALIASES
    assert "host" not in PARTY_RESERVED_ALIASES
    assert "announce" not in PARTY_RESERVED_ALIASES
    assert validate_party_alias(alias=" Announce ") == "announce"
    for reserved in PARTY_RESERVED_ALIASES:
        with pytest.raises(PartyError) as exc_info:
            validate_party_alias(alias=f" {reserved.upper()} ")
        assert exc_info.value.code is PartyErrorCode.ALIAS_RESERVED
        assert exc_info.value.context.alias == reserved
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

    with pytest.raises(PartyError) as desc_exc:
        validate_party_description(description="d" * (PARTY_DESCRIPTION_MAX_LENGTH + 1))
    assert desc_exc.value.code is PartyErrorCode.DESCRIPTION_TOO_LONG
    assert desc_exc.value.context == PartyErrorContext(limit=PARTY_DESCRIPTION_MAX_LENGTH)

    assert validate_party_bio(bio=None) is None
    assert validate_party_bio(bio="  ") is None
    assert validate_party_bio(bio="  Bishop\nLv 265 ") == "Bishop Lv 265"
    assert validate_party_bio(bio="b" * PARTY_BIO_MAX_LENGTH) == "b" * PARTY_BIO_MAX_LENGTH

    with pytest.raises(ValueError, match="bio must be a string"):
        validate_party_bio(bio=True)

    with pytest.raises(PartyError) as bio_exc:
        validate_party_bio(bio="b" * (PARTY_BIO_MAX_LENGTH + 1))
    assert bio_exc.value.code is PartyErrorCode.BIO_TOO_LONG
    assert bio_exc.value.context == PartyErrorContext(limit=PARTY_BIO_MAX_LENGTH)


def test_validate_party_duration_and_compute_expires_at():
    assert validate_party_duration(raw_duration=None) == DEFAULT_TEMP_PARTY_DURATION
    assert validate_party_duration(raw_duration="") == DEFAULT_TEMP_PARTY_DURATION
    assert validate_party_duration(raw_duration="   ") == DEFAULT_TEMP_PARTY_DURATION
    assert validate_party_duration(raw_duration="1m") == timedelta(minutes=1)
    assert validate_party_duration(raw_duration="1h 30m") == timedelta(hours=1, minutes=30)
    assert validate_party_duration(raw_duration="5y") == timedelta(days=5 * 365)

    for bad_input, expected_code in (
        ("59s", DurationErrorCode.TOO_SHORT),
        ("0s", DurationErrorCode.NON_POSITIVE),
        ("-5m", DurationErrorCode.NON_POSITIVE),
        ("5 years 1s", DurationErrorCode.TOO_LONG),
        ("30", DurationErrorCode.MISSING_UNIT),
        ("nonsense", DurationErrorCode.UNPARSEABLE),
    ):
        with pytest.raises(PartyError) as exc_info:
            validate_party_duration(raw_duration=bad_input)
        assert exc_info.value.code is expected_code
        assert isinstance(exc_info.value.context, DurationErrorContext)
        assert exc_info.value.context.min_seconds == MIN_TEMP_PARTY_SECONDS
        assert exc_info.value.context.max_seconds == MAX_TEMP_PARTY_SECONDS

    pst = timezone(timedelta(hours=-8))
    now_pst = datetime(2026, 12, 4, 2, 30, 15, 789000, tzinfo=pst)
    assert compute_temp_member_expires_at(duration=timedelta(minutes=30), curr_time=now_pst) == datetime(
        2026, 12, 4, 11, 0, 15, tzinfo=UTC
    )


def test_validate_party_channel():
    guild_id = 111000000000000001
    other_guild_id = 111000000000000002

    assert validate_party_channel(channel=None, guild_id=guild_id) is None

    for bad_guild_id in (0, -1, True, "111", MAX_BIGINT + 1):
        with pytest.raises(ValueError, match="guild_id"):
            validate_party_channel(channel=None, guild_id=bad_guild_id)  # type: ignore[arg-type]

    # Accepts AppCommandChannel / AppCommandThread-like objects even when guild is uncached (None).
    for channel_type in (
        discord.ChannelType.text,
        discord.ChannelType.public_thread,
        discord.ChannelType.private_thread,
    ):
        app_cmd_obj = SimpleNamespace(id=555001, guild_id=guild_id, guild=None, type=channel_type)
        assert validate_party_channel(channel=app_cmd_obj, guild_id=guild_id) == 555001

    # Accepts live discord.TextChannel / discord.Thread objects exposing guild.id without guild_id.
    text_chan = MagicMock(spec=discord.TextChannel)
    text_chan.id = 555002
    text_chan.guild = MagicMock(spec=discord.Guild, id=guild_id)
    text_chan.type = discord.ChannelType.text
    assert validate_party_channel(channel=text_chan, guild_id=guild_id) == 555002

    thread_chan = MagicMock(spec=discord.Thread)
    thread_chan.id = 555003
    thread_chan.guild = MagicMock(spec=discord.Guild, id=guild_id)
    thread_chan.type = discord.ChannelType.private_thread
    assert validate_party_channel(channel=thread_chan, guild_id=guild_id) == 555003

    # Rejects missing or invalid channel IDs.
    for bad_obj in (
        "555",
        12345,
        object(),
        SimpleNamespace(id=None, guild_id=guild_id, type=discord.ChannelType.text),
        SimpleNamespace(id=0, guild_id=guild_id, type=discord.ChannelType.text),
        SimpleNamespace(id=-5, guild_id=guild_id, type=discord.ChannelType.text),
        SimpleNamespace(id=True, guild_id=guild_id, type=discord.ChannelType.text),
        SimpleNamespace(id=MAX_BIGINT + 1, guild_id=guild_id, type=discord.ChannelType.text),
    ):
        with pytest.raises(PartyError) as id_exc:
            validate_party_channel(channel=bad_obj, guild_id=guild_id)
        assert id_exc.value.code is PartyErrorCode.CHANNEL_INVALID_TYPE
        assert id_exc.value.context.channel_id is None

    # Rejects channels missing guild ownership or belonging to another guild.
    for bad_guild_channel in (
        SimpleNamespace(id=555010, type=discord.ChannelType.text),
        SimpleNamespace(id=555011, guild_id=None, guild=None, type=discord.ChannelType.text),
        SimpleNamespace(id=555012, guild_id=other_guild_id, guild=None, type=discord.ChannelType.text),
        SimpleNamespace(
            id=555013,
            guild=SimpleNamespace(id=other_guild_id),
            type=discord.ChannelType.public_thread,
        ),
        SimpleNamespace(
            id=555014,
            guild_id=guild_id,
            guild=SimpleNamespace(id=other_guild_id),
            type=discord.ChannelType.text,
        ),
    ):
        with pytest.raises(PartyError) as guild_exc:
            validate_party_channel(channel=bad_guild_channel, guild_id=guild_id)
        assert guild_exc.value.code is PartyErrorCode.CHANNEL_INVALID_TYPE
        assert guild_exc.value.context.channel_id == str(bad_guild_channel.id)

    # Rejects disallowed channel types and non-ChannelType type values.
    for bad_type in (
        discord.ChannelType.voice,
        discord.ChannelType.category,
        discord.ChannelType.forum,
        discord.ChannelType.media,
        discord.ChannelType.news,
        discord.ChannelType.news_thread,
        discord.ChannelType.stage_voice,
        discord.ChannelType.private,
        discord.ChannelType.group,
        0,
        "text",
        None,
    ):
        bad_type_channel = SimpleNamespace(id=555020, guild_id=guild_id, type=bad_type)
        with pytest.raises(PartyError) as type_exc:
            validate_party_channel(channel=bad_type_channel, guild_id=guild_id)
        assert type_exc.value.code is PartyErrorCode.CHANNEL_INVALID_TYPE
        assert type_exc.value.context.channel_id == "555020"
