import logging
import re
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from psycopg import errors as psycopg_errors
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError

import data.client as data_client
from data.client import (
    DATABASE_URL_ENV_VAR,
    DATABASE_URL_PLACEHOLDERS,
    DEFAULT_CONNECT_TIMEOUT_SECONDS,
    DEFAULT_MAX_OVERFLOW,
    DEFAULT_POOL_RECYCLE_SECONDS,
    DEFAULT_POOL_SIZE,
    DEFAULT_POOL_TIMEOUT_SECONDS,
    MIN_POSTGRESQL_MAJOR_VERSION,
    DatabaseNotInitializedError,
    UnsupportedPostgreSQLVersionError,
    close_client,
    get_client_generation,
    get_engine,
    get_session,
    get_session_factory,
    get_transaction,
    has_url_query_param,
    init_client,
    is_client_initialized,
    is_configured_database_url,
    is_neon_pooled_url,
    normalize_database_url,
    ping_database,
    validate_postgresql_server_version,
)
from data.common import retry as data_retry


@pytest.fixture(autouse=True)
def _reset_data_client_singletons(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(data_client, "_engine", None)
    monkeypatch.setattr(data_client, "_session_factory", None)
    yield
    monkeypatch.setattr(data_client, "_engine", None)
    monkeypatch.setattr(data_client, "_session_factory", None)


@pytest.mark.parametrize("bad_url", ["", "   ", *sorted(DATABASE_URL_PLACEHOLDERS)])
def test_is_configured_database_url_rejects_empty_and_placeholders(monkeypatch: pytest.MonkeyPatch, bad_url: str):
    monkeypatch.setenv(DATABASE_URL_ENV_VAR, bad_url)
    assert is_configured_database_url() is False

    monkeypatch.setenv(DATABASE_URL_ENV_VAR, "postgresql://user:pass@localhost:5432/grouchibot")
    assert is_configured_database_url(bad_url) is False


def test_is_configured_database_url_rejects_env_example_placeholder(monkeypatch: pytest.MonkeyPatch):
    env_example_path = Path(__file__).resolve().parents[2] / ".env.example"
    database_url_line = next(
        line for line in env_example_path.read_text(encoding="utf-8").splitlines() if line.startswith("DATABASE_URL=")
    )
    env_example_placeholder = database_url_line.split("=", maxsplit=1)[1].strip()

    assert env_example_placeholder
    assert env_example_placeholder in DATABASE_URL_PLACEHOLDERS
    assert is_configured_database_url(env_example_placeholder) is False

    monkeypatch.setenv(DATABASE_URL_ENV_VAR, env_example_placeholder)
    assert is_configured_database_url() is False
    with pytest.raises(ValueError, match="DATABASE_URL is not set"):
        init_client()
    assert is_client_initialized() is False


def test_is_configured_database_url_checks_env_and_explicit_url(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv(DATABASE_URL_ENV_VAR, raising=False)
    assert is_configured_database_url() is False
    assert is_configured_database_url("  postgresql://user:pass@localhost/grouchibot  ") is True

    monkeypatch.setenv(
        DATABASE_URL_ENV_VAR,
        "  postgresql://user:pass@ep-cool-rain-123456-pooler.us-east-2.aws.neon.tech/neondb?sslmode=require  ",
    )
    assert is_configured_database_url() is True


@pytest.mark.parametrize(
    "raw_url",
    [
        "postgres://user:pass@localhost:5432/grouchibot",
        (
            "  postgresql://user:pass@ep-cool-rain-123456-pooler.us-east-2.aws.neon.tech"
            "/neondb?sslmode=require&channel_binding=require  "
        ),
        "postgresql+psycopg://user:pass@db.example.com:5432/grouchibot",
    ],
)
def test_normalize_database_url_sets_psycopg_driver_and_preserves_params(raw_url: str):
    normalized = normalize_database_url(raw_url)
    assert normalized.drivername == "postgresql+psycopg"
    assert normalized.database in {"grouchibot", "neondb"}
    if "neon.tech" in raw_url:
        assert normalized.query["sslmode"] == "require"
        assert normalized.query["channel_binding"] == "require"


def test_normalize_database_url_supports_unix_socket_query_host():
    normalized = normalize_database_url("postgresql:///grouchibot?host=/var/run/postgresql")
    assert normalized.drivername == "postgresql+psycopg"
    assert normalized.database == "grouchibot"
    assert normalized.query["host"] == "/var/run/postgresql"


@pytest.mark.parametrize(
    "bad_url",
    [
        123,
        "",
        "   ",
        "not a url :::",
        "mongodb+srv://user:pass@cluster.mongodb.net/grouchibot",
        "mysql://user:pass@localhost/grouchibot",
        "sqlite+aiosqlite:///test.db",
        "postgresql://user:pass@localhost",
        "postgresql://user:pass@localhost/",
        "postgresql:///grouchibot",
        "postgresql:///grouchibot?host=   ",
    ],
)
def test_normalize_database_url_rejects_invalid_and_non_postgres_urls(bad_url: object):
    with pytest.raises(ValueError):
        normalize_database_url(bad_url)  # type: ignore[arg-type]


def test_has_url_query_param():
    url = make_url("postgresql://user:pass@localhost:5432/grouchibot?connect_timeout=30&host=   ")
    assert has_url_query_param(url, key="connect_timeout") is True
    assert has_url_query_param(url, key="host") is False
    assert has_url_query_param(url, key="sslmode") is False

    multi = make_url("postgresql:///grouchibot?host=&host=/var/run/postgresql")
    assert has_url_query_param(multi, key="host") is True


@pytest.mark.parametrize(
    ("raw_url", "expected"),
    [
        (
            "postgresql://u:p@ep-cool-rain-123456-pooler.us-east-2.aws.neon.tech/neondb?sslmode=require",
            True,
        ),
        (
            "postgresql://u:p@EP-COOL-RAIN-123456-POOLER.US-EAST-2.AWS.NEON.TECH/neondb",
            True,
        ),
        (
            "postgresql://u:p@ep-cool-rain-123456.us-east-2.aws.neon.tech/neondb?sslmode=require",
            False,
        ),
        (
            "postgresql://u:p@localhost:5432/grouchibot",
            False,
        ),
        (
            "postgresql://u:p@pg-pooler.internal.example.com:5432/grouchibot",
            False,
        ),
    ],
)
def test_is_neon_pooled_url_detection(raw_url: str, expected: bool):
    assert is_neon_pooled_url(make_url(raw_url)) is expected


@pytest.mark.parametrize("bad_url", ["", "   ", *sorted(DATABASE_URL_PLACEHOLDERS)])
def test_init_client_raises_when_unconfigured(monkeypatch: pytest.MonkeyPatch, bad_url: str):
    monkeypatch.setenv(DATABASE_URL_ENV_VAR, bad_url)
    with pytest.raises(ValueError, match="DATABASE_URL is not set"):
        init_client()
    assert is_client_initialized() is False


@pytest.mark.parametrize(
    "kwargs",
    [
        {"pool_size": 0},
        {"pool_size": -1},
        {"pool_size": True},
        {"max_overflow": -1},
        {"max_overflow": False},
        {"pool_timeout": 0},
        {"pool_timeout": -2.5},
        {"pool_timeout": True},
        {"pool_timeout": float("nan")},
        {"pool_timeout": float("inf")},
        {"pool_recycle": 0},
        {"pool_recycle": False},
        {"connect_timeout": 0},
        {"connect_timeout": True},
    ],
)
def test_init_client_validates_pool_and_timeout_options(kwargs: dict[str, object]):
    with pytest.raises(ValueError):
        init_client("postgresql://user:pass@localhost:5432/grouchibot", **kwargs)  # type: ignore[arg-type]


def test_init_client_neon_pooler_sets_prepare_threshold_caches_singleton_and_masks_password(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    secret = "super_secret_neon_pw"
    neon_url = (
        f"  postgres://neondb_owner:{secret}@ep-cool-rain-123-pooler.us-east-2.aws.neon.tech"
        "/neondb?sslmode=require&channel_binding=require  "
    )
    monkeypatch.setenv(DATABASE_URL_ENV_VAR, neon_url)

    mock_engine = MagicMock()
    mock_session_factory = MagicMock()

    with (
        caplog.at_level(logging.INFO, logger="grouchibot.data"),
        patch("data.client.create_async_engine", return_value=mock_engine) as mock_create_engine,
        patch("data.client.async_sessionmaker", return_value=mock_session_factory) as mock_maker,
    ):
        first = init_client()
        second = init_client("postgresql://other:pw@localhost:5432/other")

    assert first is mock_engine
    assert second is mock_engine
    assert is_client_initialized() is True
    assert get_engine() is mock_engine
    assert get_session_factory() is mock_session_factory

    mock_create_engine.assert_called_once()
    called_url = mock_create_engine.call_args.args[0]
    called_kwargs = mock_create_engine.call_args.kwargs
    assert called_url.drivername == "postgresql+psycopg"
    assert called_url.query["sslmode"] == "require"
    assert called_url.query["channel_binding"] == "require"
    assert called_kwargs == {
        "pool_pre_ping": True,
        "pool_size": DEFAULT_POOL_SIZE,
        "max_overflow": DEFAULT_MAX_OVERFLOW,
        "pool_timeout": DEFAULT_POOL_TIMEOUT_SECONDS,
        "pool_recycle": DEFAULT_POOL_RECYCLE_SECONDS,
        "echo": False,
        "connect_args": {
            "connect_timeout": DEFAULT_CONNECT_TIMEOUT_SECONDS,
            "prepare_threshold": None,
        },
    }
    mock_maker.assert_called_once_with(
        bind=mock_engine,
        class_=data_client.AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )
    assert secret not in caplog.text
    assert "***" in caplog.text


def test_init_client_direct_url_and_explicit_disable_prepared_statements_override():
    direct_url = "postgresql://user:pass@ep-cool-rain-123.us-east-2.aws.neon.tech/neondb?sslmode=require"
    mock_engine = MagicMock()

    with (
        patch("data.client.create_async_engine", return_value=mock_engine) as mock_create_engine,
        patch("data.client.async_sessionmaker", return_value=MagicMock()),
    ):
        init_client(direct_url)

    assert mock_create_engine.call_args.kwargs["connect_args"] == {
        "connect_timeout": DEFAULT_CONNECT_TIMEOUT_SECONDS,
    }

    data_client._engine = None
    data_client._session_factory = None
    with (
        patch("data.client.create_async_engine", return_value=mock_engine) as mock_create_engine,
        patch("data.client.async_sessionmaker", return_value=MagicMock()),
    ):
        init_client(direct_url, disable_prepared_statements=True)

    assert mock_create_engine.call_args.kwargs["connect_args"] == {
        "connect_timeout": DEFAULT_CONNECT_TIMEOUT_SECONDS,
        "prepare_threshold": None,
    }

    data_client._engine = None
    data_client._session_factory = None
    pooled_url = "postgresql://user:pass@ep-cool-rain-123-pooler.us-east-2.aws.neon.tech/neondb?sslmode=require"
    with (
        patch("data.client.create_async_engine", return_value=mock_engine) as mock_create_engine,
        patch("data.client.async_sessionmaker", return_value=MagicMock()),
    ):
        init_client(pooled_url, disable_prepared_statements=False)

    assert mock_create_engine.call_args.kwargs["connect_args"] == {
        "connect_timeout": DEFAULT_CONNECT_TIMEOUT_SECONDS,
    }


def test_init_client_respects_url_connect_timeout_unless_explicitly_overridden():
    mock_engine = MagicMock()
    url_with_timeout = "postgresql://user:pass@localhost:5432/grouchibot?connect_timeout=30"

    with (
        patch("data.client.create_async_engine", return_value=mock_engine) as mock_create_engine,
        patch("data.client.async_sessionmaker", return_value=MagicMock()),
    ):
        init_client(url_with_timeout)

    called_url = mock_create_engine.call_args.args[0]
    assert called_url.query["connect_timeout"] == "30"
    assert mock_create_engine.call_args.kwargs["connect_args"] == {}

    data_client._engine = None
    data_client._session_factory = None
    with (
        patch("data.client.create_async_engine", return_value=mock_engine) as mock_create_engine,
        patch("data.client.async_sessionmaker", return_value=MagicMock()),
    ):
        init_client(url_with_timeout, connect_timeout=15)

    assert mock_create_engine.call_args.kwargs["connect_args"] == {"connect_timeout": 15}

    data_client._engine = None
    data_client._session_factory = None
    url_with_blank_timeout = "postgresql://user:pass@localhost:5432/grouchibot?connect_timeout=%20%20"
    with (
        patch("data.client.create_async_engine", return_value=mock_engine) as mock_create_engine,
        patch("data.client.async_sessionmaker", return_value=MagicMock()),
    ):
        init_client(url_with_blank_timeout)

    assert mock_create_engine.call_args.kwargs["connect_args"] == {
        "connect_timeout": DEFAULT_CONNECT_TIMEOUT_SECONDS,
    }


async def test_accessors_raise_before_init_and_yield_sessions_when_initialized():
    assert is_client_initialized() is False
    with pytest.raises(DatabaseNotInitializedError, match="init_client"):
        get_engine()
    with pytest.raises(DatabaseNotInitializedError, match="init_client"):
        get_session_factory()
    with pytest.raises(DatabaseNotInitializedError, match="init_client"):
        async with get_session():
            pass
    with pytest.raises(DatabaseNotInitializedError, match="init_client"):
        async with get_transaction():
            pass

    session_obj = object()
    tx_session_obj = object()
    events: list[str] = []

    @asynccontextmanager
    async def fake_session_cm():
        events.append("session_enter")
        try:
            yield session_obj
        finally:
            events.append("session_exit")

    @asynccontextmanager
    async def fake_begin_cm():
        events.append("tx_enter")
        try:
            yield tx_session_obj
        finally:
            events.append("tx_exit")

    fake_factory = MagicMock(side_effect=fake_session_cm)
    fake_factory.begin = MagicMock(side_effect=fake_begin_cm)

    data_client._engine = MagicMock()
    data_client._session_factory = fake_factory

    assert is_client_initialized() is True
    async with get_session() as s:
        assert s is session_obj
    async with get_transaction() as tx:
        assert tx is tx_session_obj

    assert events == ["session_enter", "session_exit", "tx_enter", "tx_exit"]


async def test_ping_database_success_failure_and_no_bool_evaluation():
    class FakeConn:
        def __init__(self) -> None:
            self.execute = AsyncMock()

    class FakeEngine:
        def __init__(self) -> None:
            self.conn = FakeConn()

        def __bool__(self) -> bool:
            raise NotImplementedError("Engine objects should not be truth-tested")

        @asynccontextmanager
        async def connect(self):
            yield self.conn

    fake_engine = FakeEngine()
    assert await ping_database(fake_engine) is True  # type: ignore[arg-type]
    fake_engine.conn.execute.assert_awaited_once()
    executed_stmt = fake_engine.conn.execute.call_args.args[0]
    assert str(executed_stmt) == "SELECT 1"

    singleton_engine = FakeEngine()
    data_client._engine = singleton_engine  # type: ignore[assignment]
    data_client._session_factory = MagicMock()
    assert await ping_database() is True
    singleton_engine.conn.execute.assert_awaited_once()

    failing_conn = FakeConn()
    failing_conn.execute = AsyncMock(side_effect=RuntimeError("connection refused"))

    class FailingEngine:
        @asynccontextmanager
        async def connect(self):
            yield failing_conn

    with pytest.raises(RuntimeError, match="connection refused"):
        await ping_database(FailingEngine())  # type: ignore[arg-type]


async def test_ping_database_retries_transient_errors_and_skips_non_retryable(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    monkeypatch.setattr(data_retry, "DEFAULT_PING_RETRY_INITIAL_WAIT_SECONDS", 0.0)
    monkeypatch.setattr(data_retry, "DEFAULT_PING_RETRY_MAX_WAIT_SECONDS", 0.0)
    monkeypatch.setattr(data_retry, "DEFAULT_PING_RETRY_JITTER_SECONDS", 0.0)

    class FlakyEngine:
        def __init__(self) -> None:
            self.connect_calls = 0
            self.execute_calls = 0

        @asynccontextmanager
        async def connect(self):
            self.connect_calls += 1
            if self.connect_calls == 1:
                raise OperationalError("connect", {}, SimpleNamespace(sqlstate="57P03"))  # type: ignore[arg-type]
            yield self

        async def execute(self, _stmt):
            self.execute_calls += 1
            if self.execute_calls == 1:
                raise ConnectionResetError("socket reset")

    flaky = FlakyEngine()
    with caplog.at_level(logging.WARNING, logger="grouchibot.data.retry"):
        assert await ping_database(flaky) is True  # type: ignore[arg-type]
    assert flaky.connect_calls == 3
    assert flaky.execute_calls == 2
    retry_logs = [r.getMessage() for r in caplog.records if r.name == "grouchibot.data.retry"]
    assert len(retry_logs) == 2
    assert all("data.client.ping_database" in msg for msg in retry_logs)

    # Exhausts default ping attempts (5) on persistent transient errors
    class AlwaysTransientEngine:
        def __init__(self) -> None:
            self.attempts = 0

        @asynccontextmanager
        async def connect(self):
            self.attempts += 1
            raise OperationalError("connect", {}, SimpleNamespace(sqlstate="57P03"))  # type: ignore[arg-type]
            yield  # pragma: no cover

    always_transient = AlwaysTransientEngine()
    with pytest.raises(OperationalError):
        await ping_database(always_transient)  # type: ignore[arg-type]
    assert always_transient.attempts == data_retry.DEFAULT_PING_RETRY_MAX_ATTEMPTS == 5

    # Does not retry non-retryable auth/timeout failures or uninitialized client
    for non_retryable in (
        OperationalError("connect", {}, SimpleNamespace(sqlstate="28P01")),  # type: ignore[arg-type]
        OperationalError("connect", {}, psycopg_errors.ConnectionTimeout("connect timeout")),
    ):

        class NonRetryableEngine:
            def __init__(self, err: BaseException) -> None:
                self.err = err
                self.attempts = 0

            @asynccontextmanager
            async def connect(self):
                self.attempts += 1
                raise self.err
                yield  # pragma: no cover

        failing = NonRetryableEngine(non_retryable)
        with pytest.raises(OperationalError):
            await ping_database(failing)  # type: ignore[arg-type]
        assert failing.attempts == 1

    with pytest.raises(DatabaseNotInitializedError):
        await ping_database()


async def test_close_client_noop_disposes_and_resets_even_on_error():
    await close_client()
    assert is_client_initialized() is False

    mock_engine = MagicMock()
    observed_initialized_during_dispose: list[bool] = []

    async def fake_dispose() -> None:
        observed_initialized_during_dispose.append(is_client_initialized())

    mock_engine.dispose = AsyncMock(side_effect=fake_dispose)
    data_client._engine = mock_engine
    data_client._session_factory = MagicMock()

    await close_client()
    mock_engine.dispose.assert_awaited_once_with()
    assert observed_initialized_during_dispose == [False]
    assert data_client._engine is None
    assert data_client._session_factory is None
    assert is_client_initialized() is False

    failing_engine = MagicMock()
    failing_engine.dispose = AsyncMock(side_effect=RuntimeError("dispose failed"))
    data_client._engine = failing_engine
    data_client._session_factory = MagicMock()

    with pytest.raises(RuntimeError, match="dispose failed"):
        await close_client()
    assert data_client._engine is None
    assert data_client._session_factory is None
    assert is_client_initialized() is False


async def test_client_generation_increments_on_init_and_close():
    start_gen = get_client_generation()
    mock_engine = MagicMock()
    mock_engine.dispose = AsyncMock()

    with (
        patch("data.client.create_async_engine", return_value=mock_engine),
        patch("data.client.async_sessionmaker", return_value=MagicMock()),
    ):
        init_client("postgresql://user:pass@localhost:5432/grouchibot")
        after_init = get_client_generation()
        assert after_init == start_gen + 1

        # Subsequent init_client while initialized is a no-op
        init_client("postgresql://user:pass@localhost:5432/grouchibot")
        assert get_client_generation() == after_init

    await close_client()
    assert get_client_generation() == after_init + 1
    assert data_client._engine is None


def test_validate_postgresql_server_version():
    assert MIN_POSTGRESQL_MAJOR_VERSION == 15

    # Ignores non-PostgreSQL dialects, missing dialects, and unconnected dialects.
    validate_postgresql_server_version(None)
    validate_postgresql_server_version(SimpleNamespace(name="sqlite", server_version_info=(3, 45, 1)))
    validate_postgresql_server_version(SimpleNamespace(name="postgresql", server_version_info=None))
    validate_postgresql_server_version(SimpleNamespace(name="postgresql", server_version_info=()))
    validate_postgresql_server_version(MagicMock())

    # Accepts PostgreSQL 15 and newer (including 1-tuple major-only server_version_info).
    validate_postgresql_server_version(SimpleNamespace(name="postgresql", server_version_info=(15,)))
    validate_postgresql_server_version(SimpleNamespace(name="postgresql", server_version_info=(15, 0)))
    validate_postgresql_server_version(SimpleNamespace(name="postgresql", server_version_info=(18, 1)))

    # Rejects PostgreSQL 14 and older with a clear message.
    with pytest.raises(
        UnsupportedPostgreSQLVersionError,
        match=re.escape("PostgreSQL 15 or newer is required; connected server reports 14.12."),
    ):
        validate_postgresql_server_version(SimpleNamespace(name="postgresql", server_version_info=(14, 12)))

    with pytest.raises(
        UnsupportedPostgreSQLVersionError,
        match=re.escape("PostgreSQL 15 or newer is required; connected server reports 13."),
    ):
        validate_postgresql_server_version(SimpleNamespace(name="postgresql", server_version_info=(13,)))


async def test_ping_database_enforces_minimum_postgresql_version():
    class VersionedConn:
        def __init__(self, *, server_version_info: tuple[int, ...] | None) -> None:
            self.dialect = SimpleNamespace(name="postgresql", server_version_info=server_version_info)
            self.execute = AsyncMock()

    class VersionedEngine:
        def __init__(
            self,
            *,
            conn_version: tuple[int, ...] | None,
            engine_version: tuple[int, ...] | None = None,
        ) -> None:
            self.connect_calls = 0
            self.conn = VersionedConn(server_version_info=conn_version)
            if conn_version is None and engine_version is not None:
                self.conn.dialect = None  # type: ignore[assignment]
            self.dialect = SimpleNamespace(name="postgresql", server_version_info=engine_version)

        @asynccontextmanager
        async def connect(self):
            self.connect_calls += 1
            yield self.conn

    ok_engine = VersionedEngine(conn_version=(18, 1))
    assert await ping_database(ok_engine) is True  # type: ignore[arg-type]
    assert ok_engine.connect_calls == 1

    # Unsupported version fails fast without retrying.
    old_conn_engine = VersionedEngine(conn_version=(14, 12))
    with pytest.raises(UnsupportedPostgreSQLVersionError, match="PostgreSQL 15 or newer is required"):
        await ping_database(old_conn_engine)  # type: ignore[arg-type]
    assert old_conn_engine.connect_calls == 1

    old_engine_fallback = VersionedEngine(conn_version=None, engine_version=(14, 9))
    with pytest.raises(UnsupportedPostgreSQLVersionError, match=re.escape("connected server reports 14.9")):
        await ping_database(old_engine_fallback)  # type: ignore[arg-type]
    assert old_engine_fallback.connect_calls == 1
