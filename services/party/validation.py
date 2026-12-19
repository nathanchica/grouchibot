from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Final, assert_never

from pydantic import TypeAdapter, ValidationError

from data.common.validators import ensure_utc_datetime
from data.party.constants import (
    MAX_TEMP_PARTY_SECONDS,
    MIN_TEMP_PARTY_SECONDS,
    PARTY_ALIAS_MAX_LENGTH,
    PARTY_BIO_MAX_LENGTH,
    PARTY_DESCRIPTION_MAX_LENGTH,
    PARTY_NAME_MAX_LENGTH,
    PartyAccess,
    PartyCategory,
    PartyMembershipType,
)
from data.party.validators import (
    PartyAccessField,
    PartyAlias,
    PartyBio,
    PartyCategoryField,
    PartyDescription,
    PartyFieldErrorType,
    PartyLookupAlias,
    PartyMembershipTypeField,
    PartyName,
    PartyTempDuration,
)
from services.common import (
    extract_int_ctx,
    extract_optional_int_ctx,
    extract_optional_str_ctx,
    extract_str_ctx,
    map_pydantic_validation_error,
    validate_field_with_adapter,
)
from services.party.errors import PartyError
from services.party.types import ALLOWED_PARTY_CHANNEL_TYPES
from utils.discord import validate_guild_channel_selection
from utils.duration import DurationErrorCode

_PARTY_CATEGORY_ADAPTER: Final[TypeAdapter[PartyCategory]] = TypeAdapter(PartyCategoryField)
_PARTY_ACCESS_ADAPTER: Final[TypeAdapter[PartyAccess]] = TypeAdapter(PartyAccessField)
_PARTY_MEMBERSHIP_TYPE_ADAPTER: Final[TypeAdapter[PartyMembershipType]] = TypeAdapter(PartyMembershipTypeField)
_PARTY_NAME_ADAPTER: Final[TypeAdapter[str]] = TypeAdapter(PartyName)
_PARTY_ALIAS_ADAPTER: Final[TypeAdapter[str]] = TypeAdapter(PartyAlias)
_PARTY_LOOKUP_ALIAS_ADAPTER: Final[TypeAdapter[str]] = TypeAdapter(PartyLookupAlias)
_PARTY_DESCRIPTION_ADAPTER: Final[TypeAdapter[str | None]] = TypeAdapter(PartyDescription)
_PARTY_BIO_ADAPTER: Final[TypeAdapter[str | None]] = TypeAdapter(PartyBio)
_PARTY_TEMP_DURATION_ADAPTER: Final[TypeAdapter[timedelta]] = TypeAdapter(PartyTempDuration)


def _map_party_field_error(
    *,
    error_type: PartyFieldErrorType,
    ctx: Mapping[str, object],
) -> PartyError | None:
    """Maps one structured data-layer party field error type into a `PartyError`, or `None` if invalid."""
    match error_type:
        case PartyFieldErrorType.NAME_MISSING:
            return PartyError.name_missing()
        case PartyFieldErrorType.NAME_TOO_LONG:
            return PartyError.name_too_long(
                max_length=extract_int_ctx(ctx=ctx, key="max_length", default=PARTY_NAME_MAX_LENGTH)
            )
        case PartyFieldErrorType.ALIAS_MISSING:
            return PartyError.alias_missing(
                max_length=extract_int_ctx(ctx=ctx, key="max_length", default=PARTY_ALIAS_MAX_LENGTH)
            )
        case PartyFieldErrorType.ALIAS_INVALID_FORMAT:
            return PartyError.alias_invalid_format(
                alias=extract_str_ctx(ctx=ctx, key="alias"),
                max_length=extract_int_ctx(ctx=ctx, key="max_length", default=PARTY_ALIAS_MAX_LENGTH),
            )
        case PartyFieldErrorType.ALIAS_RESERVED:
            return PartyError.alias_reserved(alias=extract_str_ctx(ctx=ctx, key="alias"))
        case PartyFieldErrorType.DESCRIPTION_TOO_LONG:
            return PartyError.description_too_long(
                max_length=extract_int_ctx(ctx=ctx, key="max_length", default=PARTY_DESCRIPTION_MAX_LENGTH)
            )
        case PartyFieldErrorType.BIO_TOO_LONG:
            return PartyError.bio_too_long(
                max_length=extract_int_ctx(ctx=ctx, key="max_length", default=PARTY_BIO_MAX_LENGTH)
            )
        case PartyFieldErrorType.DURATION_INVALID:
            raw_code = ctx.get("code")
            try:
                duration_code = DurationErrorCode(raw_code)
            except ValueError:
                return None
            return PartyError.duration(
                code=duration_code,
                raw_value=extract_optional_str_ctx(ctx=ctx, key="raw_value"),
                min_seconds=extract_optional_int_ctx(
                    ctx=ctx,
                    key="min_seconds",
                    default=MIN_TEMP_PARTY_SECONDS,
                ),
                max_seconds=extract_optional_int_ctx(
                    ctx=ctx,
                    key="max_seconds",
                    default=MAX_TEMP_PARTY_SECONDS,
                ),
            )
        case _:
            assert_never(error_type)


def _map_party_error_entry(raw_type: str, ctx: Mapping[str, object]) -> PartyError | None:
    try:
        field_error_type = PartyFieldErrorType(raw_type)
    except ValueError:
        return None
    return _map_party_field_error(error_type=field_error_type, ctx=ctx)


def _validate_party_field[T](*, adapter: TypeAdapter[T], value: object) -> T:
    """Validates a single field with `adapter`, translating user-input failures to `PartyError`."""
    return validate_field_with_adapter(
        adapter=adapter,
        value=value,
        map_error=lambda err: map_party_validation_error(error=err),
    )


def map_party_validation_error(*, error: ValidationError) -> tuple[PartyError, ...] | None:
    """Translates user-facing `ValidationError` entries into `PartyError`s, or returns `None` on caller bugs."""
    return map_pydantic_validation_error(error=error, map_entry=_map_party_error_entry)


def validate_party_category(*, category: object) -> PartyCategory:
    """Validates and normalizes a party category string or enum."""
    return _validate_party_field(adapter=_PARTY_CATEGORY_ADAPTER, value=category)


def validate_party_access(*, access: object) -> PartyAccess:
    """Validates and normalizes a party access mode string or enum."""
    return _validate_party_field(adapter=_PARTY_ACCESS_ADAPTER, value=access)


def validate_party_membership_type(*, membership_type: object) -> PartyMembershipType:
    """Validates and normalizes a party membership type string or enum."""
    return _validate_party_field(adapter=_PARTY_MEMBERSHIP_TYPE_ADAPTER, value=membership_type)


def validate_party_name(*, name: object) -> str:
    """Validates and single-line normalizes a required party display name (1-50 chars)."""
    return _validate_party_field(adapter=_PARTY_NAME_ADAPTER, value=name)


def validate_party_alias(*, alias: object, allow_reserved: bool = False) -> str:
    """Validates and lowercases a party alias (`^[a-z0-9_-]{1,8}$`), rejecting reserved keywords by default."""
    adapter = _PARTY_LOOKUP_ALIAS_ADAPTER if allow_reserved else _PARTY_ALIAS_ADAPTER
    return _validate_party_field(adapter=adapter, value=alias)


def validate_party_description(*, description: object) -> str | None:
    """Validates and single-line normalizes an optional party description (max 50 chars)."""
    return _validate_party_field(adapter=_PARTY_DESCRIPTION_ADAPTER, value=description)


def validate_party_bio(*, bio: object) -> str | None:
    """Validates and single-line normalizes an optional party member bio (max 50 chars)."""
    return _validate_party_field(adapter=_PARTY_BIO_ADAPTER, value=bio)


def validate_party_duration(*, raw_duration: str | None) -> timedelta:
    """Validates a temporary membership duration (1m-5y), defaulting to 30 minutes when omitted."""
    return _validate_party_field(adapter=_PARTY_TEMP_DURATION_ADAPTER, value=raw_duration)


def compute_temp_member_expires_at(
    *,
    duration: timedelta,
    curr_time: datetime | None = None,
) -> datetime:
    """Computes a whole-second UTC expiration timestamp for a temporary party member."""
    base = datetime.now(UTC) if curr_time is None else ensure_utc_datetime(curr_time)
    return base.replace(microsecond=0) + duration


def validate_party_channel(*, channel: object | None, guild_id: int) -> int | None:
    """Validates a Discord channel or thread for a party and returns its ID, or `None` when clearing.

    Inspects the resolved channel object directly rather than looking up the guild cache,
    because private or archived threads from `ChannelSelect` may not be cached on the bot.
    """
    result = validate_guild_channel_selection(
        channel=channel,
        guild_id=guild_id,
        allowed_types=ALLOWED_PARTY_CHANNEL_TYPES,
    )
    if not result.is_valid:
        raise PartyError.channel_invalid_type(channel_id=result.channel_id)
    return result.channel_id
