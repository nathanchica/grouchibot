from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from typing import Annotated, Any, Self
from uuid import UUID, uuid4

from bson import ObjectId
from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    field_serializer,
    field_validator,
    model_validator,
)

from db.constants import (
    DEFAULT_EMBED_COLOR,
    EmbedColor,
    FameCardAction,
    FameSource,
    TransactionType,
)
from utils.emoji import emoji_comparison_key, normalize_optional_emoji


def _utc_now() -> datetime:
    return datetime.now(UTC)


def ensure_utc_datetime(value: datetime) -> datetime:
    """Normalizes a datetime to timezone-aware UTC (treating naive datetimes as UTC)."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _coerce_id_str(value: object) -> str:
    if value is None or isinstance(value, bool):
        raise ValueError("ID must be a non-empty string")
    return str(value)


def _coerce_optional_id_str(value: object, *, field_name: str = "source_id") -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"{field_name} must be a non-empty string")
    normalized = str(value).strip()
    if not normalized:
        raise ValueError(f"{field_name} must be a non-empty string")
    return normalized


def validate_fame_source(value: object) -> FameSource:
    """Validates and normalizes a fame transaction source name to a FameSource enum member."""
    if isinstance(value, FameSource):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        try:
            return FameSource(normalized)
        except ValueError as err:
            valid = ", ".join(source.value for source in FameSource)
            raise ValueError(f"Unsupported fame source {value!r}. Must be one of: {valid}") from err
    valid = ", ".join(source.value for source in FameSource)
    raise ValueError(f"source must be a source name string ({valid}), got {value!r}")


def normalize_discord_id(value: object, *, field_name: str = "id") -> str:
    """Validates and normalizes a Discord snowflake ID to a non-empty string."""
    if value is None or isinstance(value, bool):
        raise ValueError(f"{field_name} must be a non-empty string")
    normalized = str(value).strip()
    if not normalized:
        raise ValueError(f"{field_name} must be a non-empty string")
    return normalized


def normalize_optional_discord_id(value: object, *, field_name: str = "id") -> str | None:
    """Validates and normalizes an optional Discord snowflake ID, returning None if unset."""
    if value is None:
        return None
    return normalize_discord_id(value, field_name=field_name)


def normalize_discord_ids(
    user_ids: Iterable[str],
    *,
    field_name: str = "id",
    param_name: str = "ids",
) -> list[str]:
    """Validates and deduplicates an iterable of Discord snowflake ID strings, preserving order."""
    if isinstance(user_ids, str | bytes):
        raise TypeError(f"{param_name} must be an iterable of ID strings, not a single string or bytes")
    return list(dict.fromkeys(normalize_discord_id(item_id, field_name=field_name) for item_id in user_ids))


def normalize_role_ids(role_ids: Iterable[str]) -> list[str]:
    """Validates and deduplicates an iterable of Discord role ID strings."""
    return normalize_discord_ids(role_ids, field_name="role_id", param_name="role_ids")


def validate_fame_card_id(value: object) -> str:
    """Validates and normalizes a fame card identifier to a 32-character lowercase UUID hex string."""
    if isinstance(value, UUID):
        return value.hex
    if not isinstance(value, str):
        raise ValueError("card_id must be a valid UUID string")
    normalized = value.strip()
    try:
        return UUID(normalized).hex
    except ValueError as err:
        raise ValueError(f"card_id must be a valid UUID string, got {value!r}") from err


def validate_fame_card_action(value: object) -> FameCardAction:
    """Validates and normalizes a fame card action name."""
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized == "raise":
            return "raise"
    raise ValueError(f"Unsupported fame card action {value!r}. Must be 'raise'")


def validate_fame_emoji_ids(
    *,
    fame_emoji_id: str | None = None,
    defame_emoji_id: str | None = None,
) -> tuple[str | None, str | None]:
    """Normalizes optional fame/defame emojis (custom ID or Unicode) and ensures they do not collide."""
    normalized_fame = normalize_optional_emoji(fame_emoji_id, field_name="fame_emoji_id")
    normalized_defame = normalize_optional_emoji(defame_emoji_id, field_name="defame_emoji_id")
    if (
        normalized_fame is not None
        and normalized_defame is not None
        and emoji_comparison_key(normalized_fame) == emoji_comparison_key(normalized_defame)
    ):
        raise ValueError("fame_emoji_id and defame_emoji_id must be different")
    return normalized_fame, normalized_defame


def validate_embed_color(embed_color: object) -> EmbedColor:
    """Validates and normalizes an embed color preset name to an EmbedColor enum member."""
    if isinstance(embed_color, EmbedColor):
        return embed_color
    if isinstance(embed_color, str):
        normalized = embed_color.strip().lower()
        try:
            return EmbedColor(normalized)
        except ValueError as err:
            valid = ", ".join(color.value for color in EmbedColor)
            raise ValueError(f"Unsupported embed_color {embed_color!r}. Must be one of: {valid}") from err
    valid = ", ".join(color.value for color in EmbedColor)
    raise ValueError(f"embed_color must be a color name string ({valid}), got {embed_color!r}")


class _MongoModel(BaseModel):
    """Shared frozen Pydantic base model with MongoDB `_id` serialization support."""

    model_config = ConfigDict(
        frozen=True,
        arbitrary_types_allowed=True,
        populate_by_name=True,
    )

    id: ObjectId | None = Field(default=None, alias="_id")

    @property
    def _id(self) -> ObjectId | None:
        return self.id

    def to_dict(self, include_id: bool = True) -> dict[str, Any]:
        exclude = None if (include_id and self.id is not None) else {"id"}
        return self.model_dump(by_alias=True, exclude=exclude)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        return cls.model_validate(data)


class UserFameTotal(_MongoModel):
    """Running fame total document stored in the user_fame_totals collection."""

    server_id: Annotated[str, BeforeValidator(_coerce_id_str)]
    user_id: Annotated[str, BeforeValidator(_coerce_id_str)]
    total_fame: int = 0
    last_famed_at: datetime = Field(default_factory=_utc_now)

    @field_validator("last_famed_at", mode="before")
    @classmethod
    def _default_last_famed_at(cls, value: object) -> object:
        return _utc_now() if value is None else value


class FameTransaction(_MongoModel):
    """Audit and per-source uniqueness transaction stored in the fame_transactions collection."""

    server_id: Annotated[str, BeforeValidator(_coerce_id_str)]
    giver_id: Annotated[str, BeforeValidator(_coerce_id_str)]
    receiver_id: Annotated[str, BeforeValidator(_coerce_id_str)]
    amount: int
    transaction_type: TransactionType = "standard"
    source: Annotated[FameSource, BeforeValidator(validate_fame_source)]
    source_id: Annotated[str | None, BeforeValidator(_coerce_optional_id_str)] = None
    idempotency_key: Annotated[
        str | None,
        BeforeValidator(lambda v: _coerce_optional_id_str(v, field_name="idempotency_key")),
    ] = None
    timestamp: datetime = Field(default_factory=_utc_now)

    @field_validator("transaction_type", mode="before")
    @classmethod
    def _default_transaction_type(cls, value: object) -> object:
        return "standard" if value is None else value

    @field_validator("timestamp", mode="before")
    @classmethod
    def _default_timestamp(cls, value: object) -> object:
        return _utc_now() if value is None else value

    @field_serializer("source")
    def _serialize_source(self, value: FameSource) -> str:
        return value.value


class ServerConfig(_MongoModel):
    """Per-server configuration stored in the server_configs collection."""

    server_id: Annotated[str, BeforeValidator(lambda v: normalize_discord_id(v, field_name="server_id"))]
    embed_color: Annotated[EmbedColor, BeforeValidator(validate_embed_color)] = DEFAULT_EMBED_COLOR
    admin_role_ids: list[str] = Field(default_factory=list)
    fame_emoji_id: Annotated[
        str | None,
        BeforeValidator(lambda v: normalize_optional_emoji(v, field_name="fame_emoji_id")),
    ] = None
    defame_emoji_id: Annotated[
        str | None,
        BeforeValidator(lambda v: normalize_optional_emoji(v, field_name="defame_emoji_id")),
    ] = None

    @field_validator("admin_role_ids", mode="before")
    @classmethod
    def _normalize_admin_role_ids(cls, value: object) -> list[str]:
        if value is None:
            return []
        if not isinstance(value, Iterable):
            raise TypeError("admin_role_ids must be an iterable of role ID strings")
        return normalize_role_ids(value)

    @model_validator(mode="after")
    def _validate_distinct_emojis(self) -> Self:
        if (
            self.fame_emoji_id is not None
            and self.defame_emoji_id is not None
            and emoji_comparison_key(self.fame_emoji_id) == emoji_comparison_key(self.defame_emoji_id)
        ):
            raise ValueError("fame_emoji_id and defame_emoji_id must be different")
        return self

    @field_serializer("embed_color")
    def _serialize_embed_color(self, value: EmbedColor) -> str:
        return value.value

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        normalized = dict(data)
        if normalized.get("embed_color") is None:
            normalized["embed_color"] = DEFAULT_EMBED_COLOR
        if normalized.get("admin_role_ids") is None:
            normalized["admin_role_ids"] = []
        return cls.model_validate(normalized)


class UserTimeout(_MongoModel):
    """Per-server active bot command timeout stored in the user_timeouts collection."""

    server_id: Annotated[str, BeforeValidator(lambda v: normalize_discord_id(v, field_name="server_id"))]
    user_id: Annotated[str, BeforeValidator(lambda v: normalize_discord_id(v, field_name="user_id"))]
    moderator_id: Annotated[str, BeforeValidator(lambda v: normalize_discord_id(v, field_name="moderator_id"))]
    created_at: datetime = Field(default_factory=_utc_now)
    expires_at: datetime

    @field_validator("created_at", mode="before")
    @classmethod
    def _default_created_at(cls, value: object) -> object:
        return _utc_now() if value is None else value

    @field_validator("created_at", "expires_at", mode="after")
    @classmethod
    def _normalize_utc_datetimes(cls, value: datetime) -> datetime:
        return ensure_utc_datetime(value)


class FameCard(_MongoModel):
    """Persisted interactive fame card metadata stored in the fame_cards collection."""

    card_id: Annotated[str, BeforeValidator(validate_fame_card_id)] = Field(default_factory=lambda: uuid4().hex)
    server_id: Annotated[str, BeforeValidator(lambda v: normalize_discord_id(v, field_name="server_id"))]
    actor_id: Annotated[str, BeforeValidator(lambda v: normalize_discord_id(v, field_name="actor_id"))]
    target_ids: list[str]
    action: Annotated[FameCardAction, BeforeValidator(validate_fame_card_action)] = "raise"
    created_at: datetime = Field(default_factory=_utc_now)
    expires_at: datetime

    @field_validator("target_ids", mode="before")
    @classmethod
    def _normalize_target_ids(cls, value: object) -> list[str]:
        if value is None or isinstance(value, str | bytes) or not isinstance(value, Iterable):
            raise TypeError("target_ids must be a non-empty iterable of user ID strings")
        normalized = normalize_discord_ids(value, field_name="target_id", param_name="target_ids")
        if not normalized:
            raise ValueError("target_ids must contain at least one target ID")
        return normalized

    @field_validator("created_at", mode="before")
    @classmethod
    def _default_created_at(cls, value: object) -> object:
        return _utc_now() if value is None else value

    @field_validator("created_at", "expires_at", mode="after")
    @classmethod
    def _normalize_utc_datetimes(cls, value: datetime) -> datetime:
        return ensure_utc_datetime(value)
