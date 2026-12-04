import re
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Final

import discord

from db.constants import (
    DEFAULT_TEMP_PARTY_DURATION,
    MAX_TEMP_PARTY_SECONDS,
    MIN_TEMP_PARTY_SECONDS,
    PARTY_ALIAS_MAX_LENGTH,
    PARTY_ALIAS_PATTERN,
    PARTY_BIO_MAX_LENGTH,
    PARTY_DESCRIPTION_MAX_LENGTH,
    PARTY_NAME_MAX_LENGTH,
    PARTY_RESERVED_ALIASES,
)
from db.validators import ensure_utc_datetime
from services.party.errors import (
    PARTY_ANNOUNCE_MAX_LENGTH,
    InvalidPartyAliasError,
    InvalidPartyAnnouncementError,
    InvalidPartyBioError,
    InvalidPartyDescriptionError,
    InvalidPartyDurationError,
    InvalidPartyNameError,
)
from utils.duration import InvalidDurationError, parse_duration
from utils.text import escape_non_user_mentions, normalize_multiline, normalize_single_line

_PARTY_ALIAS_RE: Final[re.Pattern[str]] = re.compile(PARTY_ALIAS_PATTERN)


def validate_party_name(*, name: object) -> str:
    """Validates and single-line normalizes a required party display name (1-50 chars)."""
    if not isinstance(name, str):
        raise InvalidPartyNameError(reason="missing")
    normalized = normalize_single_line(text=name)
    if normalized is None:
        raise InvalidPartyNameError(reason="missing")
    if len(normalized) > PARTY_NAME_MAX_LENGTH:
        raise InvalidPartyNameError(reason="too_long", max_length=PARTY_NAME_MAX_LENGTH)
    return normalized


def validate_party_alias(*, alias: object, allow_reserved: bool = False) -> str:
    """Validates and lowercases a party alias (`^[a-z0-9_-]{1,8}$`), rejecting reserved keywords by default."""
    if not isinstance(alias, str):
        raise InvalidPartyAliasError(reason="missing", max_length=PARTY_ALIAS_MAX_LENGTH)
    normalized = alias.strip().lower()
    if not normalized:
        raise InvalidPartyAliasError(reason="missing", max_length=PARTY_ALIAS_MAX_LENGTH)
    if not _PARTY_ALIAS_RE.fullmatch(normalized):
        raise InvalidPartyAliasError(
            reason="invalid_format",
            alias=normalized,
            max_length=PARTY_ALIAS_MAX_LENGTH,
        )
    if not allow_reserved and normalized in PARTY_RESERVED_ALIASES:
        raise InvalidPartyAliasError(
            reason="reserved",
            alias=normalized,
            max_length=PARTY_ALIAS_MAX_LENGTH,
        )
    return normalized


def _validate_optional_party_text(
    *,
    value: object,
    field_name: str,
    max_length: int,
    error_cls: type[InvalidPartyDescriptionError] | type[InvalidPartyBioError],
) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string or None")
    normalized = normalize_single_line(text=value)
    if normalized is None:
        return None
    if len(normalized) > max_length:
        raise error_cls(reason="too_long", max_length=max_length)
    return normalized


def validate_party_description(*, description: object) -> str | None:
    """Validates and single-line normalizes an optional party description (max 50 chars)."""
    return _validate_optional_party_text(
        value=description,
        field_name="description",
        max_length=PARTY_DESCRIPTION_MAX_LENGTH,
        error_cls=InvalidPartyDescriptionError,
    )


def validate_party_bio(*, bio: object) -> str | None:
    """Validates and single-line normalizes an optional party member bio (max 50 chars)."""
    return _validate_optional_party_text(
        value=bio,
        field_name="bio",
        max_length=PARTY_BIO_MAX_LENGTH,
        error_cls=InvalidPartyBioError,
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
        raise InvalidPartyDurationError(
            reason=err.reason,
            raw_value=err.raw_value,
            min_seconds=MIN_TEMP_PARTY_SECONDS,
            max_seconds=MAX_TEMP_PARTY_SECONDS,
        ) from err


def compute_temp_member_expires_at(
    *,
    duration: timedelta,
    now: datetime | None = None,
) -> datetime:
    """Computes a whole-second UTC expiration timestamp for a temporary party member."""
    base = datetime.now(UTC) if now is None else ensure_utc_datetime(now)
    return base.replace(microsecond=0) + duration


def validate_party_announcement(
    *,
    message: object,
    guild: discord.Guild | None = None,
    role_mentions: Sequence[discord.Role] = (),
) -> str:
    """Validates, normalizes, and sanitizes mass/role mentions in an announcement message (1-1000 chars)."""
    if not isinstance(message, str):
        raise InvalidPartyAnnouncementError(reason="missing", max_length=PARTY_ANNOUNCE_MAX_LENGTH)
    normalized = normalize_multiline(text=message)
    if normalized is None:
        raise InvalidPartyAnnouncementError(reason="missing", max_length=PARTY_ANNOUNCE_MAX_LENGTH)
    sanitized = escape_non_user_mentions(
        text=normalized,
        guild=guild,
        role_mentions=role_mentions,
    )
    if len(sanitized) > PARTY_ANNOUNCE_MAX_LENGTH:
        raise InvalidPartyAnnouncementError(reason="too_long", max_length=PARTY_ANNOUNCE_MAX_LENGTH)
    return sanitized
