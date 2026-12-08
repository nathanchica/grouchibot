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
    PARTY_MAX_LEADERS,
    PARTY_MAX_MEMBERS,
    EmbedColor,
    FameCardAction,
    FameSource,
    PartyAccess,
    PartyCategory,
    PartyMembershipType,
    TransactionType,
)
from db.validators import (
    coerce_id_str,
    ensure_disjoint_admin_and_blocked_roles,
    ensure_distinct_fame_emojis,
    ensure_utc_datetime,
    normalize_discord_id,
    normalize_discord_ids,
    normalize_optional_discord_id,
    normalize_role_ids,
    validate_embed_color,
    validate_fame_card_action,
    validate_fame_card_id,
    validate_fame_source,
    validate_party_access,
    validate_party_alias,
    validate_party_bio,
    validate_party_category,
    validate_party_description,
    validate_party_membership_type,
    validate_party_name,
)
from utils.emoji import normalize_optional_emoji


def _utc_now() -> datetime:
    return datetime.now(UTC)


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

    server_id: Annotated[str, BeforeValidator(coerce_id_str)]
    user_id: Annotated[str, BeforeValidator(coerce_id_str)]
    total_fame: int = 0
    last_famed_at: datetime = Field(default_factory=_utc_now)

    @field_validator("last_famed_at", mode="before")
    @classmethod
    def _default_last_famed_at(cls, value: object) -> object:
        return _utc_now() if value is None else value


class FameTransaction(_MongoModel):
    """Audit and per-source uniqueness transaction stored in the fame_transactions collection."""

    server_id: Annotated[str, BeforeValidator(coerce_id_str)]
    giver_id: Annotated[str, BeforeValidator(coerce_id_str)]
    receiver_id: Annotated[str, BeforeValidator(coerce_id_str)]
    amount: int
    transaction_type: TransactionType = "standard"
    source: Annotated[FameSource, BeforeValidator(validate_fame_source)]
    source_id: Annotated[
        str | None,
        BeforeValidator(lambda v: normalize_optional_discord_id(v, field_name="source_id")),
    ] = None
    idempotency_key: Annotated[
        str | None,
        BeforeValidator(lambda v: normalize_optional_discord_id(v, field_name="idempotency_key")),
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
    blocked_role_ids: list[str] = Field(default_factory=list)
    party_divider_role_id: Annotated[
        str | None,
        BeforeValidator(lambda v: normalize_optional_discord_id(v, field_name="party_divider_role_id")),
    ] = None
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

    @field_validator("blocked_role_ids", mode="before")
    @classmethod
    def _normalize_blocked_role_ids(cls, value: object) -> list[str]:
        if value is None:
            return []
        if not isinstance(value, Iterable):
            raise TypeError("blocked_role_ids must be an iterable of role ID strings")
        return normalize_role_ids(value)

    @model_validator(mode="after")
    def _validate_config_invariants(self) -> Self:
        ensure_distinct_fame_emojis(fame_emoji_id=self.fame_emoji_id, defame_emoji_id=self.defame_emoji_id)
        ensure_disjoint_admin_and_blocked_roles(
            admin_role_ids=self.admin_role_ids,
            blocked_role_ids=self.blocked_role_ids,
        )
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
        if normalized.get("blocked_role_ids") is None:
            normalized["blocked_role_ids"] = []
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


class PartyMember(BaseModel):
    """Member entry embedded inside a Party document's `members` list."""

    model_config = ConfigDict(
        frozen=True,
        populate_by_name=True,
    )

    user_id: Annotated[str, BeforeValidator(lambda v: normalize_discord_id(v, field_name="user_id"))]
    membership_type: Annotated[PartyMembershipType, BeforeValidator(validate_party_membership_type)] = (
        PartyMembershipType.PERMANENT
    )
    bio: Annotated[str | None, BeforeValidator(validate_party_bio)] = None
    joined_at: datetime = Field(default_factory=_utc_now)
    expires_at: datetime | None = None

    @field_validator("joined_at", mode="before")
    @classmethod
    def _default_joined_at(cls, value: object) -> object:
        return _utc_now() if value is None else value

    @field_validator("joined_at", mode="after")
    @classmethod
    def _normalize_joined_at(cls, value: datetime) -> datetime:
        return ensure_utc_datetime(value)

    @field_validator("expires_at", mode="after")
    @classmethod
    def _normalize_expires_at(cls, value: datetime | None) -> datetime | None:
        return None if value is None else ensure_utc_datetime(value)

    @model_validator(mode="after")
    def _validate_membership_expiration(self) -> Self:
        if self.membership_type == PartyMembershipType.PERMANENT and self.expires_at is not None:
            raise ValueError("Permanent party members cannot have expires_at")
        if self.membership_type == PartyMembershipType.TEMPORARY and self.expires_at is None:
            raise ValueError("Temporary party members must have expires_at")
        return self

    @field_serializer("membership_type")
    def _serialize_membership_type(self, value: PartyMembershipType) -> str:
        return value.value

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump()

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        normalized = dict(data)
        if normalized.get("membership_type") is None:
            normalized["membership_type"] = PartyMembershipType.PERMANENT
        return cls.model_validate(normalized)


class Party(_MongoModel):
    """Per-server party document stored in the `parties` collection."""

    id: ObjectId | UUID | None = Field(default=None, alias="_id")

    @property
    def _id(self) -> ObjectId | UUID | None:
        return self.id

    server_id: Annotated[str, BeforeValidator(lambda v: normalize_discord_id(v, field_name="server_id"))]
    name: Annotated[str, BeforeValidator(validate_party_name)]
    alias: Annotated[str, BeforeValidator(validate_party_alias)]
    category: Annotated[PartyCategory, BeforeValidator(validate_party_category)]
    access: Annotated[PartyAccess, BeforeValidator(validate_party_access)] = PartyAccess.PUBLIC
    description: Annotated[str | None, BeforeValidator(validate_party_description)] = None
    role_id: Annotated[
        str | None,
        BeforeValidator(lambda v: normalize_optional_discord_id(v, field_name="role_id")),
    ] = None
    leader_ids: list[str] = Field(default_factory=list)
    members: list[PartyMember] = Field(default_factory=list)
    created_by: Annotated[str, BeforeValidator(lambda v: normalize_discord_id(v, field_name="created_by"))]
    created_at: datetime = Field(default_factory=_utc_now)
    updated_at: datetime = Field(default_factory=_utc_now)

    @field_validator("leader_ids", mode="before")
    @classmethod
    def _normalize_leader_ids(cls, value: object) -> list[str]:
        if value is None:
            return []
        if isinstance(value, str | bytes) or not isinstance(value, Iterable):
            raise TypeError("leader_ids must be an iterable of user ID strings")
        normalized = normalize_discord_ids(value, field_name="leader_id", param_name="leader_ids")
        if len(normalized) > PARTY_MAX_LEADERS:
            raise ValueError(f"Party cannot exceed {PARTY_MAX_LEADERS} leaders")
        return normalized

    @field_validator("members", mode="before")
    @classmethod
    def _coerce_members_iterable(cls, value: object) -> list[Any]:
        if value is None or isinstance(value, str | bytes) or not isinstance(value, Iterable):
            raise TypeError("members must be an iterable of PartyMember entries")
        return list(value)

    @field_validator("members", mode="after")
    @classmethod
    def _validate_unique_ordered_members(cls, value: list[PartyMember]) -> list[PartyMember]:
        if len(value) > PARTY_MAX_MEMBERS:
            raise ValueError(f"Party cannot exceed {PARTY_MAX_MEMBERS} members")
        seen_ids: set[str] = set()
        for member in value:
            if member.user_id in seen_ids:
                raise ValueError(f"Duplicate member user_id {member.user_id!r} in party members")
            seen_ids.add(member.user_id)
        return sorted(value, key=lambda member: member.joined_at)

    @field_validator("created_at", "updated_at", mode="before")
    @classmethod
    def _default_timestamps(cls, value: object) -> object:
        return _utc_now() if value is None else value

    @field_validator("created_at", "updated_at", mode="after")
    @classmethod
    def _normalize_utc_datetimes(cls, value: datetime) -> datetime:
        return ensure_utc_datetime(value)

    @field_serializer("category")
    def _serialize_category(self, value: PartyCategory) -> str:
        return value.value

    @field_serializer("access")
    def _serialize_access(self, value: PartyAccess) -> str:
        return value.value

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        normalized = dict(data)
        if normalized.get("access") is None:
            normalized["access"] = PartyAccess.PUBLIC
        if normalized.get("leader_ids") is None:
            normalized["leader_ids"] = []
        if normalized.get("members") is None:
            normalized["members"] = []
        return cls.model_validate(normalized)
