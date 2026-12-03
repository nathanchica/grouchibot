from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import db.client as db_client
from db.client import (
    DEFAULT_TIMEOUT_MS,
    MONGO_URI_PLACEHOLDERS,
    close_mongo_client,
    get_database,
    get_mongo_client,
    is_configured_mongo_uri,
    ping_database,
)
from db.constants import DEFAULT_DATABASE_NAME


@pytest.fixture(autouse=True)
def _reset_mongo_client_singleton(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(db_client, "_client", None)
    yield
    monkeypatch.setattr(db_client, "_client", None)


@pytest.mark.parametrize("bad_uri", ["", "   ", *sorted(MONGO_URI_PLACEHOLDERS)])
def test_is_configured_mongo_uri_rejects_empty_and_placeholders(monkeypatch: pytest.MonkeyPatch, bad_uri: str):
    monkeypatch.setenv("MONGODB_URI", bad_uri)
    assert is_configured_mongo_uri() is False

    monkeypatch.setenv("MONGODB_URI", "mongodb://localhost:27017")
    assert is_configured_mongo_uri(bad_uri) is False


def test_is_configured_mongo_uri_checks_env_and_explicit_uri(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("MONGODB_URI", raising=False)
    assert is_configured_mongo_uri() is False
    assert is_configured_mongo_uri("  mongodb://localhost:27017  ") is True

    monkeypatch.setenv("MONGODB_URI", "  mongodb+srv://user:pass@cluster.mongodb.net/  ")
    assert is_configured_mongo_uri() is True


@pytest.mark.parametrize("bad_uri", ["", "   ", *sorted(MONGO_URI_PLACEHOLDERS)])
def test_get_mongo_client_raises_when_unconfigured(monkeypatch: pytest.MonkeyPatch, bad_uri: str):
    monkeypatch.setenv("MONGODB_URI", bad_uri)

    with pytest.raises(ValueError, match="MONGODB_URI is not set"):
        get_mongo_client()


def test_get_mongo_client_strips_uri_and_caches_singleton(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("MONGODB_URI", "  mongodb+srv://user:pass@cluster.mongodb.net/  ")
    mock_instance = MagicMock()

    with patch("db.client.AsyncIOMotorClient", return_value=mock_instance) as mock_motor:
        first = get_mongo_client()
        second = get_mongo_client("mongodb://other-host:27017")

    assert first is mock_instance
    assert second is mock_instance
    mock_motor.assert_called_once_with(
        "mongodb+srv://user:pass@cluster.mongodb.net/",
        serverSelectionTimeoutMS=DEFAULT_TIMEOUT_MS,
    )


def test_get_mongo_client_prefers_explicit_uri(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("MONGODB_URI", "mongodb://env-host:27017")
    mock_instance = MagicMock()

    with patch("db.client.AsyncIOMotorClient", return_value=mock_instance) as mock_motor:
        client = get_mongo_client("  mongodb://explicit-host:27017  ")

    assert client is mock_instance
    mock_motor.assert_called_once_with(
        "mongodb://explicit-host:27017",
        serverSelectionTimeoutMS=DEFAULT_TIMEOUT_MS,
    )


def test_get_database_name_priority_and_client_fallback(monkeypatch: pytest.MonkeyPatch):
    mock_client = MagicMock()

    monkeypatch.delenv("MONGODB_DATABASE", raising=False)
    get_database(client=mock_client)
    mock_client.__getitem__.assert_called_with(DEFAULT_DATABASE_NAME)

    monkeypatch.setenv("MONGODB_DATABASE", "env_db")
    get_database(client=mock_client)
    mock_client.__getitem__.assert_called_with("env_db")

    get_database(db_name="explicit_db", client=mock_client)
    mock_client.__getitem__.assert_called_with("explicit_db")

    with patch("db.client.get_mongo_client", return_value=mock_client) as mock_get_client:
        get_database()

    mock_get_client.assert_called_once_with()


async def test_close_mongo_client_closes_and_resets_singleton():
    await close_mongo_client()

    mock_client = MagicMock()
    db_client._client = mock_client

    await close_mongo_client()

    mock_client.close.assert_called_once_with()
    assert db_client._client is None


async def test_ping_database_success_failure_and_no_bool_evaluation():
    class FakeMongoDb:
        name = "fake_db"
        command = AsyncMock(return_value={"ok": 1})

        def __bool__(self):
            raise NotImplementedError("Database objects do not implement truth value testing or bool()")

    class FakeMongoClient:
        def __bool__(self):
            raise NotImplementedError("Client objects do not implement truth value testing or bool()")

        def __getitem__(self, name: str) -> FakeMongoDb:
            return FakeMongoDb()

    fake_db = get_database(client=FakeMongoClient())  # type: ignore[arg-type]
    assert await ping_database(fake_db) is True  # type: ignore[arg-type]
    fake_db.command.assert_awaited_once_with("ping")

    default_db = MagicMock()
    default_db.name = "default_db"
    default_db.command = AsyncMock(return_value={"ok": 1})
    with patch("db.client.get_database", return_value=default_db):
        assert await ping_database() is True
    default_db.command.assert_awaited_once_with("ping")

    failing_db = MagicMock()
    failing_db.name = "failing_db"
    failing_db.command = AsyncMock(side_effect=RuntimeError("auth failed"))
    with pytest.raises(RuntimeError, match="auth failed"):
        await ping_database(failing_db)
