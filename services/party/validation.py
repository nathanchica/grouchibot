import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Final

import discord

from data.common.validators import MAX_BIGINT, ensure_utc_datetime
from data.party.constants import (
    DEFAULT_TEMP_PARTY_DURATION,
    MAX_TEMP_PARTY_SECONDS,
    MIN_TEMP_PARTY_SECONDS,
    PARTY_ALIAS_MAX_LENGTH,
    PARTY_ALIAS_PATTERN,
    PARTY_BIO_MAX_LENGTH,
    PARTY_DESCRIPTION_MAX_LENGTH,
    PARTY_NAME_MAX_LENGTH,
    PARTY_RESERVED_ALIASES,
    PartyAccess,
    PartyCategory,
    PartyMembershipType,
)
from services.party.errors import PartyError
from services.party.types import ALLOWED_PARTY_CHANNEL_TYPES
from utils.duration import InvalidDurationError, parse_duration
from utils.text import normalize_single_line

_PARTY_ALIAS_RE: Final[re.Pattern[str]] = re.compile(PARTY_ALIAS_PATTERN)


def _validate_party_enum[EnumT: (PartyCategory, PartyAccess, PartyMembershipType)](
    *,
    value: object,
    enum_cls: type[EnumT],
    label: str,
) -> EnumT:
    if isinstance(value, enum_cls):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        try:
            return enum_cls(normalized)
        except ValueError as err:
            valid = ", ".join(member.value for member in enum_cls)
            raise ValueError(f"Unsupported party {label} {value!r}. Must be one of: {valid}") from err
    raise ValueError(f"Party {label} must be a valid string or {enum_cls.__name__}")


def validate_party_category(*, category: object) -> PartyCategory:
    """Validates and normalizes a party category string or enum."""
    return _validate_party_enum(value=category, enum_cls=PartyCategory, label="category")


def validate_party_access(*, access: object) -> PartyAccess:
    """Validates and normalizes a party access mode string or enum."""
    return _validate_party_enum(value=access, enum_cls=PartyAccess, label="access")


def validate_party_membership_type(*, membership_type: object) -> PartyMembershipType:
    """Validates and normalizes a party membership type string or enum."""
    return _validate_party_enum(
        value=membership_type,
        enum_cls=PartyMembershipType,
        label="membership_type",
    )


def validate_party_name(*, name: object) -> str:
    """Validates and single-line normalizes a required party display name (1-50 chars)."""
    if not isinstance(name, str):
        raise PartyError.name_missing()
    normalized = normalize_single_line(text=name)
    if normalized is None:
        raise PartyError.name_missing()
    if len(normalized) > PARTY_NAME_MAX_LENGTH:
        raise PartyError.name_too_long(max_length=PARTY_NAME_MAX_LENGTH)
    return normalized


def validate_party_alias(*, alias: object, allow_reserved: bool = False) -> str:
    """Validates and lowercases a party alias (`^[a-z0-9_-]{1,8}$`), rejecting reserved keywords by default."""
    if not isinstance(alias, str):
        raise PartyError.alias_missing(max_length=PARTY_ALIAS_MAX_LENGTH)
    normalized = alias.strip().lower()
    if not normalized:
        raise PartyError.alias_missing(max_length=PARTY_ALIAS_MAX_LENGTH)
    if not _PARTY_ALIAS_RE.fullmatch(normalized):
        raise PartyError.alias_invalid_format(alias=normalized, max_length=PARTY_ALIAS_MAX_LENGTH)
    if not allow_reserved and normalized in PARTY_RESERVED_ALIASES:
        raise PartyError.alias_reserved(alias=normalized)
    return normalized


def _validate_optional_party_text(
    *,
    value: object,
    field_name: str,
    max_length: int,
    error_factory: Callable[[int], PartyError],
) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string or None")
    normalized = normalize_single_line(text=value)
    if normalized is None:
        return None
    if len(normalized) > max_length:
        raise error_factory(max_length)
    return normalized


def validate_party_description(*, description: object) -> str | None:
    """Validates and single-line normalizes an optional party description (max 50 chars)."""
    return _validate_optional_party_text(
        value=description,
        field_name="description",
        max_length=PARTY_DESCRIPTION_MAX_LENGTH,
        error_factory=lambda limit: PartyError.description_too_long(max_length=limit),
    )


def validate_party_bio(*, bio: object) -> str | None:
    """Validates and single-line normalizes an optional party member bio (max 50 chars)."""
    return _validate_optional_party_text(
        value=bio,
        field_name="bio",
        max_length=PARTY_BIO_MAX_LENGTH,
        error_factory=lambda limit: PartyError.bio_too_long(max_length=limit),
    )


def validate_party_duration(*, raw_duration: str | None) -> timedelta:
    """Validates a temporary membership duration (1m-5y), defaulting to 30 minutes when omitted."""
    if raw_duration is None or not raw_duration.strip():
        return DEFAULT_TEMP_PARTY_DURATION

    try:
        return parse_duration(
            raw_duration=raw_duration,
            min_seconds=MIN_TEMP_PARTY_SECONDS,
            max_seconds=MAX_TEMP_PARTY_SECONDS,
        )
    except InvalidDurationError as err:
        raise PartyError.duration(
            code=err.code,
            raw_value=err.context.raw_value,
            min_seconds=err.context.min_seconds,
            max_seconds=err.context.max_seconds,
        ) from err


def compute_temp_member_expires_at(
    *,
    duration: timedelta,
    curr_time: datetime | None = None,
) -> datetime:
    """Computes a whole-second UTC expiration timestamp for a temporary party member."""
    base = datetime.now(UTC) if curr_time is None else ensure_utc_datetime(curr_time)
    return base.replace(microsecond=0) + duration


def _extract_channel_guild_ids(*, channel: object) -> tuple[int, ...]:
    """Reads available integer guild IDs from `channel.guild_id` and `channel.guild.id`."""
    guild_ids: list[int] = []
    raw_guild_id = getattr(channel, "guild_id", None)
    if isinstance(raw_guild_id, int) and not isinstance(raw_guild_id, bool):
        guild_ids.append(raw_guild_id)
    guild_obj = getattr(channel, "guild", None)
    guild_obj_id = getattr(guild_obj, "id", None) if guild_obj is not None else None
    if isinstance(guild_obj_id, int) and not isinstance(guild_obj_id, bool):
        guild_ids.append(guild_obj_id)
    return tuple(guild_ids)


def validate_party_channel(*, channel: object | None, guild_id: int) -> int | None:
    """Validates a Discord channel or thread for a party and returns its ID, or `None` when clearing.

    Inspects the resolved channel object directly rather than looking up the guild cache,
    because private or archived threads from `ChannelSelect` may not be cached on the bot.
    """
    if isinstance(guild_id, bool) or not isinstance(guild_id, int) or guild_id <= 0 or guild_id > MAX_BIGINT:
        raise ValueError(f"guild_id must be a positive Discord snowflake, got {guild_id!r}")
    if channel is None:
        return None

    channel_id = getattr(channel, "id", None)
    if isinstance(channel_id, bool) or not isinstance(channel_id, int) or channel_id <= 0 or channel_id > MAX_BIGINT:
        raise PartyError.channel_invalid_type()

    # Interaction payloads give `guild_id` even when `guild` is uncached; live channel objects give `guild.id`.
    channel_guild_ids = _extract_channel_guild_ids(channel=channel)
    if not channel_guild_ids or any(gid != guild_id for gid in channel_guild_ids):
        raise PartyError.channel_invalid_type(channel_id=channel_id)

    channel_type = getattr(channel, "type", None)
    if not isinstance(channel_type, discord.ChannelType) or channel_type not in ALLOWED_PARTY_CHANNEL_TYPES:
        raise PartyError.channel_invalid_type(channel_id=channel_id)

    return channel_id
