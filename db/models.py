from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from bson import ObjectId

from db.constants import DEFAULT_EMBED_COLOR, EmbedColor, TransactionType


def normalize_discord_id(value: str, *, field_name: str = "id") -> str:
    """Validates and normalizes a Discord snowflake ID to a non-empty string."""
    if value is None or isinstance(value, bool):
        raise ValueError(f"{field_name} must be a non-empty string")
    normalized = str(value).strip()
    if not normalized:
        raise ValueError(f"{field_name} must be a non-empty string")
    return normalized


def normalize_optional_discord_id(value: str | None, *, field_name: str = "id") -> str | None:
    """Validates and normalizes an optional Discord snowflake ID, returning None if unset."""
    if value is None:
        return None
    return normalize_discord_id(value, field_name=field_name)


def validate_fame_emoji_ids(
    *,
    fame_emoji_id: str | None = None,
    defame_emoji_id: str | None = None,
) -> tuple[str | None, str | None]:
    """Normalizes optional fame/defame emoji IDs and ensures they do not collide."""
    normalized_fame = normalize_optional_discord_id(fame_emoji_id, field_name="fame_emoji_id")
    normalized_defame = normalize_optional_discord_id(defame_emoji_id, field_name="defame_emoji_id")
    if normalized_fame is not None and normalized_fame == normalized_defame:
        raise ValueError("fame_emoji_id and defame_emoji_id must be different")
    return normalized_fame, normalized_defame


def validate_embed_color(embed_color: EmbedColor | str) -> EmbedColor:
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


@dataclass
class UserFameTotal:
    server_id: str
    user_id: str
    total_fame: int = 0
    last_famed_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    _id: ObjectId | None = None

    def to_dict(self, include_id: bool = True) -> dict[str, Any]:
        doc: dict[str, Any] = {
            "server_id": str(self.server_id),
            "user_id": str(self.user_id),
            "total_fame": int(self.total_fame),
            "last_famed_at": self.last_famed_at,
        }
        if include_id and self._id is not None:
            doc["_id"] = self._id
        return doc

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "UserFameTotal":
        return cls(
            server_id=str(data["server_id"]),
            user_id=str(data["user_id"]),
            total_fame=int(data.get("total_fame", 0)),
            last_famed_at=data.get("last_famed_at") or datetime.now(UTC),
            _id=data.get("_id"),
        )


@dataclass
class FameTransaction:
    server_id: str
    giver_id: str
    receiver_id: str
    amount: int
    transaction_type: TransactionType = "standard"
    timestamp: datetime = field(default_factory=lambda: datetime.now(UTC))
    date: str = ""
    _id: ObjectId | None = None

    def __post_init__(self) -> None:
        if not self.date:
            self.date = self.timestamp.strftime("%Y-%m-%d")

    def to_dict(self, include_id: bool = True) -> dict[str, Any]:
        doc: dict[str, Any] = {
            "server_id": str(self.server_id),
            "timestamp": self.timestamp,
            "date": self.date,
            "giver_id": str(self.giver_id),
            "receiver_id": str(self.receiver_id),
            "amount": int(self.amount),
            "transaction_type": self.transaction_type,
        }
        if include_id and self._id is not None:
            doc["_id"] = self._id
        return doc

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "FameTransaction":
        return cls(
            server_id=str(data["server_id"]),
            giver_id=str(data["giver_id"]),
            receiver_id=str(data["receiver_id"]),
            amount=int(data["amount"]),
            transaction_type=data.get("transaction_type", "standard"),
            timestamp=data.get("timestamp") or datetime.now(UTC),
            date=data.get("date") or "",
            _id=data.get("_id"),
        )


@dataclass
class ServerConfig:
    """Per-server configuration stored in the server_configs collection."""

    server_id: str
    embed_color: EmbedColor = DEFAULT_EMBED_COLOR
    admin_role_ids: list[str] = field(default_factory=list)
    fame_emoji_id: str | None = None
    defame_emoji_id: str | None = None
    _id: ObjectId | None = None

    def __post_init__(self) -> None:
        self.server_id = normalize_discord_id(self.server_id, field_name="server_id")
        self.embed_color = validate_embed_color(self.embed_color)
        self.admin_role_ids = list(
            dict.fromkeys(normalize_discord_id(role_id, field_name="role_id") for role_id in self.admin_role_ids)
        )
        self.fame_emoji_id, self.defame_emoji_id = validate_fame_emoji_ids(
            fame_emoji_id=self.fame_emoji_id,
            defame_emoji_id=self.defame_emoji_id,
        )

    def to_dict(self, include_id: bool = True) -> dict[str, Any]:
        doc: dict[str, Any] = {
            "server_id": self.server_id,
            "embed_color": self.embed_color.value,
            "admin_role_ids": list(self.admin_role_ids),
            "fame_emoji_id": self.fame_emoji_id,
            "defame_emoji_id": self.defame_emoji_id,
        }
        if include_id and self._id is not None:
            doc["_id"] = self._id
        return doc

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ServerConfig":
        raw_color = data.get("embed_color")
        embed_color = DEFAULT_EMBED_COLOR if raw_color is None else validate_embed_color(raw_color)
        raw_roles = data.get("admin_role_ids")
        admin_role_ids = list(raw_roles) if raw_roles is not None else []
        return cls(
            server_id=data["server_id"],
            embed_color=embed_color,
            admin_role_ids=admin_role_ids,
            fame_emoji_id=data.get("fame_emoji_id"),
            defame_emoji_id=data.get("defame_emoji_id"),
            _id=data.get("_id"),
        )
