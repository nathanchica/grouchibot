from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from bson import ObjectId

from db.constants import TransactionType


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
