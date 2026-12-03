from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

import pymongo
import pytest
from bson import ObjectId
from pydantic import ValidationError
from pymongo.errors import BulkWriteError, DuplicateKeyError

from db.client import (
    MONGO_URI_PLACEHOLDERS,
    get_database,
    get_mongo_client,
    is_configured_mongo_uri,
    ping_database,
)
from db.constants import (
    COLLECTION_FAME_CARDS,
    COLLECTION_FAME_TRANSACTIONS,
    COLLECTION_SERVER_CONFIGS,
    COLLECTION_USER_FAME_TOTALS,
    COLLECTION_USER_TIMEOUTS,
    DEFAULT_DATABASE_NAME,
    DEFAULT_EMBED_COLOR,
    EMBED_COLOR_VALUES,
    EmbedColor,
    FameSource,
)
from db.errors import is_duplicate_key_error
from db.models import FameCard, FameTransaction, ServerConfig, UserFameTotal, UserTimeout
from db.schemas import (
    FAME_CARDS_INDEXES,
    FAME_CARDS_VALIDATOR,
    FAME_TRANSACTIONS_INDEXES,
    FAME_TRANSACTIONS_VALIDATOR,
    SERVER_CONFIGS_INDEXES,
    SERVER_CONFIGS_VALIDATOR,
    USER_FAME_TOTALS_INDEXES,
    USER_FAME_TOTALS_VALIDATOR,
    USER_TIMEOUTS_INDEXES,
    USER_TIMEOUTS_VALIDATOR,
)
from db.setup import init_db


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
        "giver_id",
        "receiver_id",
        "amount",
        "transaction_type",
        "source",
    }
    assert set(schema["required"]) == expected_required

    props = schema["properties"]
    assert "date" not in props
    assert props["server_id"]["bsonType"] == "string"
    assert props["timestamp"]["bsonType"] == "date"
    assert props["giver_id"]["bsonType"] == "string"
    assert props["receiver_id"]["bsonType"] == "string"
    assert "int" in props["amount"]["bsonType"]
    assert set(props["transaction_type"]["enum"]) == {"standard", "admin_override"}
    assert props["source"]["bsonType"] == "string"
    assert set(props["source"]["enum"]) == {source.value for source in FameSource}
    assert props["source_id"]["bsonType"] == ["string", "null"]
    assert props["idempotency_key"]["bsonType"] == ["string", "null"]


def test_fame_transactions_indexes():
    unique_source_idx = next(
        (
            idx
            for idx in FAME_TRANSACTIONS_INDEXES
            if idx.document.get("name") == "uniq_server_source_source_id_giver_receiver"
        ),
        None,
    )
    assert unique_source_idx is not None, "Missing unique source index on fame_transactions"

    doc = unique_source_idx.document
    expected_keys = [
        ("server_id", pymongo.ASCENDING),
        ("source", pymongo.ASCENDING),
        ("source_id", pymongo.ASCENDING),
        ("giver_id", pymongo.ASCENDING),
        ("receiver_id", pymongo.ASCENDING),
    ]
    assert list(doc["key"].items()) == expected_keys
    assert doc.get("unique") is True
    assert doc.get("partialFilterExpression") == {"source_id": {"$type": "string"}}

    idempotency_idx = next(
        (
            idx
            for idx in FAME_TRANSACTIONS_INDEXES
            if idx.document.get("name") == "uniq_server_idempotency_key_giver_receiver"
        ),
        None,
    )
    assert idempotency_idx is not None, "Missing unique idempotency_key index on fame_transactions"
    idempotency_doc = idempotency_idx.document
    assert idempotency_doc.get("unique") is True
    assert list(idempotency_doc["key"].items()) == [
        ("server_id", pymongo.ASCENDING),
        ("idempotency_key", pymongo.ASCENDING),
        ("giver_id", pymongo.ASCENDING),
        ("receiver_id", pymongo.ASCENDING),
    ]
    assert idempotency_doc.get("partialFilterExpression") == {"idempotency_key": {"$type": "string"}}

    ts_idx = next(
        (idx for idx in FAME_TRANSACTIONS_INDEXES if idx.document.get("name") == "idx_server_timestamp"),
        None,
    )
    assert ts_idx is not None
    assert list(ts_idx.document["key"].items()) == [
        ("server_id", pymongo.ASCENDING),
        ("timestamp", pymongo.DESCENDING),
    ]

    type_ts_idx = next(
        (idx for idx in FAME_TRANSACTIONS_INDEXES if idx.document.get("name") == "idx_server_type_timestamp"),
        None,
    )
    assert type_ts_idx is not None
    assert list(type_ts_idx.document["key"].items()) == [
        ("server_id", pymongo.ASCENDING),
        ("transaction_type", pymongo.ASCENDING),
        ("timestamp", pymongo.DESCENDING),
    ]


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


def test_fame_transaction_model_with_source_and_source_id():
    dt = datetime(2026, 11, 8, 14, 30, 0, tzinfo=UTC)
    tx = FameTransaction(
        server_id="111",
        giver_id="222",
        receiver_id="333",
        amount=1,
        transaction_type="standard",
        source=FameSource.FAME_REACTION,
        source_id=" 999888 ",
        timestamp=dt,
    )
    assert tx.source == FameSource.FAME_REACTION
    assert tx.source_id == "999888"

    d = tx.to_dict()
    assert "date" not in d
    assert d["amount"] == 1
    assert d["transaction_type"] == "standard"
    assert d["source"] == "fame_reaction"
    assert isinstance(d["source"], str)
    assert d["source_id"] == "999888"
    assert d["timestamp"] == dt

    # from_dict roundtrip
    oid = ObjectId()
    d["_id"] = oid
    reconstructed = FameTransaction.from_dict(d)
    assert reconstructed.server_id == "111"
    assert reconstructed.giver_id == "222"
    assert reconstructed.receiver_id == "333"
    assert reconstructed.amount == 1
    assert reconstructed.transaction_type == "standard"
    assert reconstructed.source == FameSource.FAME_REACTION
    assert reconstructed.source_id == "999888"
    assert reconstructed._id == oid


@pytest.mark.parametrize("bad_uri", ["", "   ", *sorted(MONGO_URI_PLACEHOLDERS)])
def test_missing_or_placeholder_uri_raises_value_error(monkeypatch, bad_uri: str):
    monkeypatch.setenv("MONGODB_URI", bad_uri)
    assert is_configured_mongo_uri() is False
    with patch("db.client._client", None), pytest.raises(ValueError, match="MONGODB_URI is not set"):
        get_mongo_client()


def test_configured_mongo_uri_strips_whitespace(monkeypatch):
    monkeypatch.setenv("MONGODB_URI", "  mongodb+srv://user:pass@cluster.mongodb.net/  ")
    assert is_configured_mongo_uri() is True
    with (
        patch("db.client._client", None),
        patch("db.client.AsyncIOMotorClient") as mock_motor,
    ):
        get_mongo_client()
    mock_motor.assert_called_once_with(
        "mongodb+srv://user:pass@cluster.mongodb.net/",
        serverSelectionTimeoutMS=5000,
    )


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


@pytest.mark.parametrize("bad_uri", ["", "   ", *sorted(MONGO_URI_PLACEHOLDERS)])
async def test_grouchibot_setup_hook_fails_fast_when_mongo_uri_missing(monkeypatch, bad_uri: str):
    from bot import GrouchiBot

    monkeypatch.setenv("MONGODB_URI", bad_uri)
    bot = GrouchiBot(connect_db=True)
    with (
        patch("bot.get_database") as mock_get_db,
        patch.object(bot, "load_extension", new=AsyncMock()) as mock_load_ext,
        pytest.raises(ValueError, match="MONGODB_URI is missing or not set"),
    ):
        await bot.setup_hook()

    mock_get_db.assert_not_called()
    mock_load_ext.assert_not_awaited()
    assert bot.db is None


async def test_grouchibot_setup_hook_fails_fast_when_ping_fails(monkeypatch):
    from bot import GrouchiBot

    monkeypatch.setenv("MONGODB_URI", "mongodb+srv://user:pass@cluster.mongodb.net/")
    bot = GrouchiBot(connect_db=True)
    fake_db = MagicMock()
    with (
        patch("bot.get_database", return_value=fake_db),
        patch("bot.ping_database", new=AsyncMock(side_effect=RuntimeError("ping failed"))),
        patch("bot.init_db", new=AsyncMock()) as mock_init_db,
        patch.object(bot, "load_extension", new=AsyncMock()) as mock_load_ext,
        pytest.raises(RuntimeError, match="ping failed"),
    ):
        await bot.setup_hook()

    mock_init_db.assert_not_awaited()
    mock_load_ext.assert_not_awaited()
    assert bot.db is None


async def test_grouchibot_setup_hook_fails_fast_when_init_db_fails(monkeypatch):
    from bot import GrouchiBot

    monkeypatch.setenv("MONGODB_URI", "mongodb+srv://user:pass@cluster.mongodb.net/")
    bot = GrouchiBot(connect_db=True)
    fake_db = MagicMock()
    with (
        patch("bot.get_database", return_value=fake_db),
        patch("bot.ping_database", new=AsyncMock(return_value=True)),
        patch("bot.init_db", new=AsyncMock(side_effect=RuntimeError("init failed"))),
        patch.object(bot, "load_extension", new=AsyncMock()) as mock_load_ext,
        pytest.raises(RuntimeError, match="init failed"),
    ):
        await bot.setup_hook()

    mock_load_ext.assert_not_awaited()
    assert bot.db is None


async def test_grouchibot_setup_hook_and_close_manage_db_lifecycle(monkeypatch):
    from bot import GrouchiBot

    monkeypatch.setenv("MONGODB_URI", "mongodb+srv://user:pass@cluster.mongodb.net/")
    bot = GrouchiBot(connect_db=True)
    fake_db = MagicMock()
    fake_db.name = "grouchibot"
    with (
        patch("bot.get_database", return_value=fake_db),
        patch("bot.ping_database", new=AsyncMock(return_value=True)) as mock_ping,
        patch("bot.init_db", new=AsyncMock()) as mock_init_db,
        patch.object(bot, "load_extension", new=AsyncMock()),
    ):
        await bot.setup_hook()
        mock_ping.assert_awaited_once_with(fake_db)
        mock_init_db.assert_awaited_once_with(fake_db)
        assert bot.db is fake_db

    with patch("bot.close_mongo_client", new=AsyncMock()) as mock_close_mongo:
        await bot.close()

    mock_close_mongo.assert_awaited_once()
    assert bot.db is None


@pytest.mark.parametrize("bad_uri", ["", "   ", *sorted(MONGO_URI_PLACEHOLDERS)])
def test_bot_main_exits_when_mongo_uri_missing(monkeypatch, bad_uri: str):
    import bot as bot_module

    monkeypatch.setattr(bot_module, "TOKEN", "valid_discord_token")
    monkeypatch.setenv("MONGODB_URI", bad_uri)
    with (
        patch.object(bot_module.bot, "run") as mock_run,
        pytest.raises(SystemExit) as exc_info,
    ):
        bot_module.main()

    assert exc_info.value.code == 1
    mock_run.assert_not_called()


def test_embed_color_enum_and_hex_values():
    assert DEFAULT_EMBED_COLOR == EmbedColor.AQUA
    assert DEFAULT_EMBED_COLOR == "aqua"
    assert EmbedColor.AQUA.hex_value == 0x00FFFF
    assert set(EMBED_COLOR_VALUES.keys()) == set(EmbedColor)
    for color in EmbedColor:
        assert 0 <= color.hex_value <= 0xFFFFFF


def test_server_configs_schema_validator():
    schema = SERVER_CONFIGS_VALIDATOR["$jsonSchema"]
    assert schema["bsonType"] == "object"
    assert set(schema["required"]) == {"server_id", "embed_color", "admin_role_ids"}
    assert "additionalProperties" not in schema

    props = schema["properties"]
    assert props["server_id"]["bsonType"] == "string"
    assert props["embed_color"]["bsonType"] == "string"
    assert props["embed_color"]["enum"] == [color.value for color in EmbedColor]
    assert props["admin_role_ids"]["bsonType"] == "array"
    assert props["admin_role_ids"]["uniqueItems"] is True
    assert props["admin_role_ids"]["items"]["bsonType"] == "string"
    assert props["fame_emoji_id"]["bsonType"] == ["string", "null"]
    assert props["defame_emoji_id"]["bsonType"] == ["string", "null"]


def test_server_configs_indexes():
    unique_idx = next(
        (idx for idx in SERVER_CONFIGS_INDEXES if idx.document.get("unique") is True),
        None,
    )
    assert unique_idx is not None, "Missing unique index on server_configs"

    keys = list(unique_idx.document["key"].items())
    assert keys == [("server_id", pymongo.ASCENDING)]
    assert unique_idx.document["name"] == "uniq_server_id"


def test_server_config_model():
    default_config = ServerConfig(server_id="123456")
    assert default_config.embed_color == EmbedColor.AQUA
    assert default_config.embed_color.hex_value == 0x00FFFF
    assert default_config.admin_role_ids == []
    assert default_config.fame_emoji_id is None
    assert default_config.defame_emoji_id is None

    config = ServerConfig(
        server_id="123456",
        embed_color=EmbedColor.ORANGE,
        admin_role_ids=["111", "222", "111"],
        fame_emoji_id="333",
        defame_emoji_id="444",
    )
    assert config.admin_role_ids == ["111", "222"]
    assert config.fame_emoji_id == "333"
    assert config.defame_emoji_id == "444"

    d = config.to_dict()
    assert d == {
        "server_id": "123456",
        "embed_color": "orange",
        "admin_role_ids": ["111", "222"],
        "fame_emoji_id": "333",
        "defame_emoji_id": "444",
    }
    assert "_id" not in d

    # from_dict roundtrip
    oid = ObjectId()
    d["_id"] = oid
    reconstructed = ServerConfig.from_dict(d)
    assert reconstructed.server_id == "123456"
    assert reconstructed.embed_color == EmbedColor.ORANGE
    assert reconstructed.admin_role_ids == ["111", "222"]
    assert reconstructed.fame_emoji_id == "333"
    assert reconstructed.defame_emoji_id == "444"
    assert reconstructed._id == oid


def test_server_config_model_normalizes_and_validates():
    normalized = ServerConfig.from_dict(
        {
            "server_id": "123",
            "embed_color": "  BLURPLE ",
            "admin_role_ids": [],
            "fame_emoji_id": " 555 ",
            "defame_emoji_id": " 666 ",
        }
    )
    assert normalized.embed_color == EmbedColor.BLURPLE
    assert normalized.embed_color.hex_value == 0x5865F2
    assert normalized.fame_emoji_id == "555"
    assert normalized.defame_emoji_id == "666"

    partial = ServerConfig.from_dict({"server_id": "123"})
    assert partial.embed_color == DEFAULT_EMBED_COLOR
    assert partial.admin_role_ids == []
    assert partial.fame_emoji_id is None
    assert partial.defame_emoji_id is None

    for invalid_color in ("", "cyan", "#00FFFF", 0x00FFFF, True):
        with pytest.raises(ValueError, match="embed_color"):
            ServerConfig(server_id="123", embed_color=invalid_color)  # type: ignore[arg-type]

    for invalid_id in ("", "   "):
        with pytest.raises(ValueError, match="server_id"):
            ServerConfig(server_id=invalid_id)
        with pytest.raises(ValueError, match="role_id"):
            ServerConfig(server_id="123", admin_role_ids=[invalid_id])
        with pytest.raises(ValueError, match="fame_emoji_id"):
            ServerConfig(server_id="123", fame_emoji_id=invalid_id)
        with pytest.raises(ValueError, match="defame_emoji_id"):
            ServerConfig(server_id="123", defame_emoji_id=invalid_id)

    for invalid_emoji in (
        "star",
        ":star:",
        "⭐⭐",
        "⭐ ⭐",
        "<:star:abc>",
        "<:star:123",
        "★",
        "♡",
        "🏽",
        "⭐\u200d🚀",
        "⭐\ufe0f\ufe0f",
        "❤️\ufe0f",
        "1️⃣\ufe0f",
    ):
        with pytest.raises(ValueError, match="fame_emoji_id"):
            ServerConfig(server_id="123", fame_emoji_id=invalid_emoji)
        with pytest.raises(ValueError, match="defame_emoji_id"):
            ServerConfig(server_id="123", defame_emoji_id=invalid_emoji)

    with pytest.raises(ValueError, match="different"):
        ServerConfig(server_id="123", fame_emoji_id="777", defame_emoji_id=" 777 ")

    with pytest.raises(ValueError, match="different"):
        ServerConfig(server_id="123", fame_emoji_id="777", defame_emoji_id="<:star:777>")

    with pytest.raises(ValueError, match="different"):
        ServerConfig(server_id="123", fame_emoji_id="⭐", defame_emoji_id="⭐️")

    unicode_config = ServerConfig(
        server_id="123",
        fame_emoji_id=" ⭐ ",
        defame_emoji_id="<a:booing:987654321>",
    )
    assert unicode_config.fame_emoji_id == "⭐"
    assert unicode_config.defame_emoji_id == "987654321"

    for standard_emoji in ("⭐", "⭐️", "👍🏽", "❤️", "1️⃣", "🇺🇸", "👨‍👩‍👧‍👦", "🏴󠁧󠁢󠁥󠁮󠁧󠁿"):
        assert ServerConfig(server_id="123", fame_emoji_id=standard_emoji).fame_emoji_id == standard_emoji


def test_server_config_is_frozen_and_model_copy_isolates_admin_role_ids():
    oid = ObjectId()
    config = ServerConfig(
        server_id="123",
        embed_color=EmbedColor.GOLD,
        admin_role_ids=["111"],
        fame_emoji_id="777",
        defame_emoji_id="888",
        _id=oid,
    )

    with pytest.raises(ValidationError, match="frozen"):
        config.embed_color = EmbedColor.RED  # type: ignore[misc]

    with pytest.raises(ValidationError, match="frozen"):
        config.admin_role_ids = ["999"]  # type: ignore[misc]

    cloned = config.model_copy(deep=True)
    assert cloned == config
    assert cloned is not config
    assert cloned._id == oid
    assert cloned.admin_role_ids is not config.admin_role_ids

    cloned.admin_role_ids.append("999")
    assert config.admin_role_ids == ["111"]
    assert cloned.admin_role_ids == ["111", "999"]


def test_server_config_from_dict_defaults_null_optional_fields():
    config = ServerConfig.from_dict(
        {
            "server_id": "123",
            "embed_color": None,
            "admin_role_ids": None,
            "extra_legacy_field": "ignored",
        }
    )
    assert config.embed_color == DEFAULT_EMBED_COLOR
    assert config.admin_role_ids == []

    with pytest.raises(ValidationError, match="embed_color"):
        ServerConfig(server_id="123", embed_color=None)  # type: ignore[arg-type]


def test_fame_transaction_and_total_validation_and_frozen():
    dt = datetime(2026, 11, 8, 14, 30, 0, tzinfo=UTC)
    tx = FameTransaction.from_dict(
        {
            "server_id": 111,
            "giver_id": 222,
            "receiver_id": 333,
            "amount": 1,
            "timestamp": dt,
            "source": "  GIVE_FAME_BUTTON ",
            "source_id": 444,
            "transaction_type": None,
        }
    )
    assert tx.server_id == "111"
    assert tx.transaction_type == "standard"
    assert tx.source == FameSource.GIVE_FAME_BUTTON
    assert tx.source_id == "444"

    with pytest.raises(ValidationError, match="Field required"):
        FameTransaction(
            server_id="111",
            giver_id="222",
            receiver_id="333",
            amount=1,
        )  # type: ignore[call-arg]

    with pytest.raises(ValidationError, match="source"):
        FameTransaction(
            server_id="111",
            giver_id="222",
            receiver_id="333",
            amount=1,
            source=None,  # type: ignore[arg-type]
        )

    with pytest.raises(ValidationError, match="Unsupported fame source"):
        FameTransaction(
            server_id="111",
            giver_id="222",
            receiver_id="333",
            amount=1,
            source="unknown_source",  # type: ignore[arg-type]
        )

    for bad_source_id in ("", "   ", True):
        with pytest.raises(ValidationError, match="source_id"):
            FameTransaction(
                server_id="111",
                giver_id="222",
                receiver_id="333",
                amount=1,
                source=FameSource.FAME_RAISE_COMMAND,
                source_id=bad_source_id,  # type: ignore[arg-type]
            )

    for bad_idempotency_key in ("", "   ", True):
        with pytest.raises(ValidationError, match="idempotency_key"):
            FameTransaction(
                server_id="111",
                giver_id="222",
                receiver_id="333",
                amount=1,
                source=FameSource.FAME_MENTION_COMMAND,
                source_id="999",
                idempotency_key=bad_idempotency_key,  # type: ignore[arg-type]
            )

    with pytest.raises(ValidationError, match="frozen"):
        tx.amount = 2  # type: ignore[misc]

    total = UserFameTotal.from_dict({"server_id": 111, "user_id": 333, "last_famed_at": None})
    assert total.server_id == "111"
    assert total.user_id == "333"
    assert total.total_fame == 0
    assert isinstance(total.last_famed_at, datetime)

    with pytest.raises(ValidationError, match="frozen"):
        total.total_fame = 10  # type: ignore[misc]


async def test_init_db_initializes_all_collections_including_server_configs():
    mock_db = MagicMock()
    mock_db.name = "grouchibot_test"
    mock_db.list_collection_names = AsyncMock(return_value=[COLLECTION_USER_FAME_TOTALS])
    mock_db.create_collection = AsyncMock()
    mock_db.command = AsyncMock(return_value={"ok": 1})

    collections = {}
    for name, idx_name in [
        (COLLECTION_USER_FAME_TOTALS, "uniq_server_user"),
        (COLLECTION_FAME_TRANSACTIONS, "uniq_server_source_source_id_giver_receiver"),
        (COLLECTION_FAME_CARDS, "uniq_card_id"),
        (COLLECTION_SERVER_CONFIGS, "uniq_server_id"),
        (COLLECTION_USER_TIMEOUTS, "uniq_server_user"),
    ]:
        col = MagicMock()
        col.create_indexes = AsyncMock(return_value=[idx_name])
        collections[name] = col

    mock_db.__getitem__.side_effect = collections.__getitem__

    results = await init_db(mock_db)

    assert set(results.keys()) == {
        COLLECTION_USER_FAME_TOTALS,
        COLLECTION_FAME_TRANSACTIONS,
        COLLECTION_FAME_CARDS,
        COLLECTION_SERVER_CONFIGS,
        COLLECTION_USER_TIMEOUTS,
    }
    assert results[COLLECTION_FAME_CARDS] == ["uniq_card_id"]
    assert results[COLLECTION_SERVER_CONFIGS] == ["uniq_server_id"]
    assert results[COLLECTION_USER_TIMEOUTS] == ["uniq_server_user"]

    mock_db.create_collection.assert_any_call(COLLECTION_FAME_CARDS, validator=FAME_CARDS_VALIDATOR)
    collections[COLLECTION_FAME_CARDS].create_indexes.assert_awaited_once_with(FAME_CARDS_INDEXES)
    mock_db.create_collection.assert_any_call(COLLECTION_SERVER_CONFIGS, validator=SERVER_CONFIGS_VALIDATOR)
    collections[COLLECTION_SERVER_CONFIGS].create_indexes.assert_awaited_once_with(SERVER_CONFIGS_INDEXES)
    mock_db.create_collection.assert_any_call(COLLECTION_USER_TIMEOUTS, validator=USER_TIMEOUTS_VALIDATOR)
    collections[COLLECTION_USER_TIMEOUTS].create_indexes.assert_awaited_once_with(USER_TIMEOUTS_INDEXES)


def test_user_timeouts_schema_validator():
    schema = USER_TIMEOUTS_VALIDATOR["$jsonSchema"]
    assert schema["bsonType"] == "object"
    assert set(schema["required"]) == {"server_id", "user_id", "moderator_id", "created_at", "expires_at"}

    props = schema["properties"]
    assert props["server_id"]["bsonType"] == "string"
    assert props["user_id"]["bsonType"] == "string"
    assert props["moderator_id"]["bsonType"] == "string"
    assert props["created_at"]["bsonType"] == "date"
    assert props["expires_at"]["bsonType"] == "date"


def test_user_timeouts_indexes():
    unique_idx = next(
        (idx for idx in USER_TIMEOUTS_INDEXES if idx.document.get("unique") is True),
        None,
    )
    assert unique_idx is not None
    assert list(unique_idx.document["key"].items()) == [
        ("server_id", pymongo.ASCENDING),
        ("user_id", pymongo.ASCENDING),
    ]
    assert unique_idx.document["name"] == "uniq_server_user"

    expires_idx = next(
        (idx for idx in USER_TIMEOUTS_INDEXES if idx.document.get("name") == "idx_server_expires"),
        None,
    )
    assert expires_idx is not None
    assert list(expires_idx.document["key"].items()) == [
        ("server_id", pymongo.ASCENDING),
        ("expires_at", pymongo.ASCENDING),
    ]

    ttl_idx = next(
        (idx for idx in USER_TIMEOUTS_INDEXES if idx.document.get("name") == "ttl_expires_at"),
        None,
    )
    assert ttl_idx is not None
    assert list(ttl_idx.document["key"].items()) == [("expires_at", pymongo.ASCENDING)]
    assert ttl_idx.document.get("expireAfterSeconds") == 0


def test_user_timeout_model_normalizes_ids_and_naive_utc_datetimes():
    naive_created = datetime(2026, 11, 30, 12, 0, 0)
    naive_expires = datetime(2026, 11, 30, 12, 15, 0)

    timeout = UserTimeout.from_dict(
        {
            "server_id": " 111 ",
            "user_id": " 222 ",
            "moderator_id": " 333 ",
            "created_at": naive_created,
            "expires_at": naive_expires,
        }
    )
    assert timeout.server_id == "111"
    assert timeout.user_id == "222"
    assert timeout.moderator_id == "333"
    assert timeout.created_at == datetime(2026, 11, 30, 12, 0, 0, tzinfo=UTC)
    assert timeout.expires_at == datetime(2026, 11, 30, 12, 15, 0, tzinfo=UTC)

    d = timeout.to_dict()
    assert d["server_id"] == "111"
    assert d["user_id"] == "222"
    assert d["moderator_id"] == "333"
    assert "_id" not in d

    oid = ObjectId()
    d["_id"] = oid
    reconstructed = UserTimeout.from_dict(d)
    assert reconstructed._id == oid

    with pytest.raises(ValidationError, match="frozen"):
        timeout.user_id = "999"  # type: ignore[misc]

    for bad_id in ("", "   ", True):
        with pytest.raises(ValidationError, match="user_id"):
            UserTimeout(
                server_id="111",
                user_id=bad_id,  # type: ignore[arg-type]
                moderator_id="333",
                expires_at=naive_expires,
            )


def test_fame_cards_schema_validator():
    schema = FAME_CARDS_VALIDATOR["$jsonSchema"]
    assert schema["bsonType"] == "object"
    assert set(schema["required"]) == {
        "card_id",
        "server_id",
        "actor_id",
        "target_ids",
        "action",
        "created_at",
        "expires_at",
    }

    props = schema["properties"]
    assert props["card_id"]["bsonType"] == "string"
    assert props["server_id"]["bsonType"] == "string"
    assert props["actor_id"]["bsonType"] == "string"
    assert props["target_ids"]["bsonType"] == "array"
    assert props["target_ids"]["minItems"] == 1
    assert props["target_ids"]["uniqueItems"] is True
    assert props["target_ids"]["items"]["bsonType"] == "string"
    assert props["action"]["bsonType"] == "string"
    assert props["action"]["enum"] == ["raise"]
    assert props["created_at"]["bsonType"] == "date"
    assert props["expires_at"]["bsonType"] == "date"


def test_fame_cards_indexes():
    unique_idx = next(
        (idx for idx in FAME_CARDS_INDEXES if idx.document.get("unique") is True),
        None,
    )
    assert unique_idx is not None
    assert list(unique_idx.document["key"].items()) == [("card_id", pymongo.ASCENDING)]
    assert unique_idx.document["name"] == "uniq_card_id"

    ttl_idx = next(
        (idx for idx in FAME_CARDS_INDEXES if idx.document.get("name") == "ttl_expires_at"),
        None,
    )
    assert ttl_idx is not None
    assert list(ttl_idx.document["key"].items()) == [("expires_at", pymongo.ASCENDING)]
    assert ttl_idx.document.get("expireAfterSeconds") == 0


def test_fame_card_model_normalizes_and_validates():
    naive_created = datetime(2026, 12, 1, 12, 0, 0)
    naive_expires = naive_created + timedelta(hours=24)
    raw_uuid = "12345678-1234-5678-1234-567812345678"

    default_card = FameCard(
        server_id="111",
        actor_id="222",
        target_ids=["333"],
        expires_at=naive_expires,
    )
    assert len(default_card.card_id) == 32
    assert UUID(hex=default_card.card_id).hex == default_card.card_id

    card = FameCard.from_dict(
        {
            "card_id": f"  {raw_uuid.upper()} ",
            "server_id": " 111 ",
            "actor_id": " 222 ",
            "target_ids": [" 444 ", "333", "444"],
            "action": " RAISE ",
            "created_at": naive_created,
            "expires_at": naive_expires,
        }
    )
    assert card.card_id == "12345678123456781234567812345678"
    assert card.server_id == "111"
    assert card.actor_id == "222"
    assert card.target_ids == ["444", "333"]
    assert card.action == "raise"
    assert card.created_at == datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)
    assert card.expires_at == datetime(2026, 12, 2, 12, 0, 0, tzinfo=UTC)

    d = card.to_dict(include_id=False)
    assert d["card_id"] == "12345678123456781234567812345678"
    assert d["target_ids"] == ["444", "333"]
    assert d["action"] == "raise"
    assert "_id" not in d

    oid = ObjectId()
    d["_id"] = oid
    reconstructed = FameCard.from_dict(d)
    assert reconstructed._id == oid

    with pytest.raises(ValidationError, match="frozen"):
        card.actor_id = "999"  # type: ignore[misc]

    for bad_card_id in ("", "not-a-uuid", 123, True):
        with pytest.raises(ValidationError, match="card_id"):
            FameCard(
                card_id=bad_card_id,  # type: ignore[arg-type]
                server_id="111",
                actor_id="222",
                target_ids=["333"],
                expires_at=naive_expires,
            )

    for bad_action in ("drop", "set", "", 123):
        with pytest.raises(ValidationError, match="Unsupported fame card action"):
            FameCard(
                server_id="111",
                actor_id="222",
                target_ids=["333"],
                action=bad_action,  # type: ignore[arg-type]
                expires_at=naive_expires,
            )

    for bad_targets in ([], [" "], [True]):
        with pytest.raises(ValidationError):
            FameCard(
                server_id="111",
                actor_id="222",
                target_ids=bad_targets,  # type: ignore[arg-type]
                expires_at=naive_expires,
            )

    for raw_targets in ("333", b"333", None):
        with pytest.raises(TypeError, match="target_ids"):
            FameCard(
                server_id="111",
                actor_id="222",
                target_ids=raw_targets,  # type: ignore[arg-type]
                expires_at=naive_expires,
            )


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (DuplicateKeyError("E11000 duplicate key error"), True),
        (
            BulkWriteError(
                {
                    "writeErrors": [{"index": 0, "code": 11000, "errmsg": "E11000 duplicate key error"}],
                    "writeConcernErrors": [],
                }
            ),
            True,
        ),
        (
            BulkWriteError(
                {
                    "writeErrors": [{"index": 1, "code": 11001}, {"index": 2, "code": 12582}],
                    "writeConcernErrors": [],
                }
            ),
            True,
        ),
        (
            DuplicateKeyError(
                "E11000 duplicate key error",
                11000,
                {"code": 11000, "errorLabels": ["TransientTransactionError"]},
            ),
            False,
        ),
        (
            BulkWriteError(
                {
                    "writeErrors": [{"index": 0, "code": 11000}],
                    "writeConcernErrors": [],
                    "errorLabels": ["TransientTransactionError"],
                }
            ),
            False,
        ),
        (
            BulkWriteError(
                {
                    "writeErrors": [{"index": 0, "code": 11000}],
                    "writeConcernErrors": [{"code": 64, "errmsg": "wtimeout"}],
                }
            ),
            False,
        ),
        (
            BulkWriteError(
                {
                    "writeErrors": [{"index": 0, "code": 11000}, {"index": 1, "code": 121}],
                    "writeConcernErrors": [],
                }
            ),
            False,
        ),
        (BulkWriteError({"writeErrors": [], "writeConcernErrors": []}), False),
        (BulkWriteError({}), False),
        (RuntimeError("boom"), False),
    ],
)
def test_is_duplicate_key_error(exc: BaseException, expected: bool):
    assert is_duplicate_key_error(exc=exc) is expected
