from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pymongo
import pytest
from bson import ObjectId

from db.client import get_database, get_mongo_client, ping_database
from db.constants import DEFAULT_DATABASE_NAME
from db.models import FameTransaction, UserFameTotal
from db.schemas import (
    FAME_TRANSACTIONS_INDEXES,
    FAME_TRANSACTIONS_VALIDATOR,
    USER_FAME_TOTALS_INDEXES,
    USER_FAME_TOTALS_VALIDATOR,
)


def test_user_fame_totals_schema_validator():
    schema = USER_FAME_TOTALS_VALIDATOR["$jsonSchema"]
    assert schema["bsonType"] == "object"
    assert set(schema["required"]) == {"server_id", "user_id", "total_fame", "last_famed_at"}

    props = schema["properties"]
    assert props["server_id"]["bsonType"] == "string"
    assert props["user_id"]["bsonType"] == "string"
    assert "int" in props["total_fame"]["bsonType"]
    assert props["last_famed_at"]["bsonType"] == "date"


def test_user_fame_totals_indexes():
    unique_idx = next(
        (idx for idx in USER_FAME_TOTALS_INDEXES if idx.document.get("unique") is True),
        None,
    )
    assert unique_idx is not None, "Missing unique index on user_fame_totals"

    keys = list(unique_idx.document["key"].items())
    assert keys == [("server_id", pymongo.ASCENDING), ("user_id", pymongo.ASCENDING)]


def test_fame_transactions_schema_validator():
    schema = FAME_TRANSACTIONS_VALIDATOR["$jsonSchema"]
    assert schema["bsonType"] == "object"
    expected_required = {
        "server_id",
        "timestamp",
        "date",
        "giver_id",
        "receiver_id",
        "amount",
        "transaction_type",
    }
    assert set(schema["required"]) == expected_required

    props = schema["properties"]
    assert props["server_id"]["bsonType"] == "string"
    assert props["timestamp"]["bsonType"] == "date"
    assert props["date"]["bsonType"] == "string"
    assert props["giver_id"]["bsonType"] == "string"
    assert props["receiver_id"]["bsonType"] == "string"
    assert "int" in props["amount"]["bsonType"]
    assert set(props["transaction_type"]["enum"]) == {"standard", "admin_override"}


def test_fame_transactions_unique_partial_index():
    unique_standard_idx = next(
        (idx for idx in FAME_TRANSACTIONS_INDEXES if idx.document.get("unique") is True),
        None,
    )
    assert unique_standard_idx is not None, "Missing unique index on fame_transactions"

    doc = unique_standard_idx.document
    expected_keys = [
        ("server_id", pymongo.ASCENDING),
        ("giver_id", pymongo.ASCENDING),
        ("receiver_id", pymongo.ASCENDING),
        ("date", pymongo.ASCENDING),
    ]
    assert list(doc["key"].items()) == expected_keys
    assert doc.get("partialFilterExpression") == {"transaction_type": "standard"}


def test_user_fame_total_model():
    now = datetime.now(UTC)
    total = UserFameTotal(
        server_id="123456",
        user_id="789012",
        total_fame=15,
        last_famed_at=now,
    )
    d = total.to_dict()
    assert d["server_id"] == "123456"
    assert d["user_id"] == "789012"
    assert d["total_fame"] == 15
    assert d["last_famed_at"] == now
    assert "_id" not in d

    # from_dict roundtrip
    oid = ObjectId()
    d["_id"] = oid
    reconstructed = UserFameTotal.from_dict(d)
    assert reconstructed.server_id == "123456"
    assert reconstructed.user_id == "789012"
    assert reconstructed.total_fame == 15
    assert reconstructed._id == oid


def test_fame_transaction_model_auto_date():
    dt = datetime(2026, 11, 8, 14, 30, 0, tzinfo=UTC)
    tx = FameTransaction(
        server_id="111",
        giver_id="222",
        receiver_id="333",
        amount=1,
        transaction_type="standard",
        timestamp=dt,
    )
    assert tx.date == "2026-11-08"

    d = tx.to_dict()
    assert d["date"] == "2026-11-08"
    assert d["amount"] == 1
    assert d["transaction_type"] == "standard"

    # from_dict roundtrip
    oid = ObjectId()
    d["_id"] = oid
    reconstructed = FameTransaction.from_dict(d)
    assert reconstructed.server_id == "111"
    assert reconstructed.giver_id == "222"
    assert reconstructed.receiver_id == "333"
    assert reconstructed.amount == 1
    assert reconstructed.transaction_type == "standard"
    assert reconstructed.date == "2026-11-08"
    assert reconstructed._id == oid


def test_missing_uri_raises_value_error(monkeypatch):
    monkeypatch.setenv("MONGODB_URI", "")
    with patch("db.client._client", None), pytest.raises(ValueError, match="MONGODB_URI is not set"):
        get_mongo_client()


def test_default_database_name(monkeypatch):
    monkeypatch.delenv("MONGODB_DATABASE", raising=False)
    mock_client = MagicMock()
    get_database(client=mock_client)
    mock_client.__getitem__.assert_called_with(DEFAULT_DATABASE_NAME)


async def test_database_no_bool_evaluation():
    """Ensures get_database and ping_database do not evaluate bool(database) or bool(client)."""

    class FakeMongoDb:
        def __bool__(self):
            raise NotImplementedError("Database objects do not implement truth value testing or bool()")

        command = AsyncMock(return_value={"ok": 1})
        name = "fake_db"

    class FakeMongoClient:
        def __bool__(self):
            raise NotImplementedError("Client objects do not implement truth value testing or bool()")

        def __getitem__(self, name):
            return FakeMongoDb()

    get_database(client=FakeMongoClient())
    await ping_database(FakeMongoDb())


async def test_grouchibot_connect_db_false_skips_mongo():
    from bot import GrouchiBot

    bot = GrouchiBot(connect_db=False)
    with (
        patch("bot.get_database") as mock_get_db,
        patch("bot.ping_database") as mock_ping,
        patch.object(bot, "load_extension", new=AsyncMock()),
    ):
        await bot.setup_hook()
        mock_get_db.assert_not_called()
        mock_ping.assert_not_called()
        assert bot.db is None
