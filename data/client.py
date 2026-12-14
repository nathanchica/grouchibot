import logging
import math
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, Final

from sqlalchemy import text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

logger = logging.getLogger("grouchibot.data")

_engine: AsyncEngine | None = None
_session_factory: async_sessionmaker[AsyncSession] | None = None
_client_generation: int = 0

type ClientCacheScope = tuple[bool, int]

DATABASE_URL_ENV_VAR: Final[str] = "DATABASE_URL"
MIN_POSTGRESQL_MAJOR_VERSION: Final[int] = 15
DEFAULT_POOL_SIZE: Final[int] = 5
DEFAULT_MAX_OVERFLOW: Final[int] = 5
DEFAULT_POOL_TIMEOUT_SECONDS: Final[float] = 10.0
DEFAULT_POOL_RECYCLE_SECONDS: Final[int] = 240
DEFAULT_CONNECT_TIMEOUT_SECONDS: Final[int] = 10
SUPPORTED_POSTGRES_DRIVERS: Final[frozenset[str]] = frozenset(
    {
        "postgres",
        "postgresql",
        "postgresql+psycopg",
    }
)
DATABASE_URL_PLACEHOLDERS: Final[frozenset[str]] = frozenset(
    {
        "your_database_url_here",
        "postgresql://<username>:<password>@<host>/<database>?sslmode=require",
        "postgresql://<user>:<password>@<endpoint>.neon.tech/<database>?sslmode=require",
        "postgresql://<username>:<password>@<host>:5432/<database>",
    }
)


class DatabaseNotInitializedError(RuntimeError):
    """Raised when accessing the PostgreSQL engine or session factory before `init_client()` runs."""


class UnsupportedPostgreSQLVersionError(RuntimeError):
    """Raised when the connected PostgreSQL server is older than the required minimum version."""


def validate_postgresql_server_version(
    dialect: object | None,
    *,
    minimum_major: int = MIN_POSTGRESQL_MAJOR_VERSION,
) -> None:
    """Checks that a connected PostgreSQL dialect meets the minimum required major version."""
    if dialect is None or getattr(dialect, "name", None) != "postgresql":
        return

    server_version_info = getattr(dialect, "server_version_info", None)
    # Skip offline dialects or test stubs that do not expose a live server version tuple.
    if not isinstance(server_version_info, tuple) or not server_version_info:
        return

    major = server_version_info[0]
    if not isinstance(major, int) or isinstance(major, bool):
        return

    if major < minimum_major:
        detected = ".".join(str(part) for part in server_version_info)
        raise UnsupportedPostgreSQLVersionError(
            f"PostgreSQL {minimum_major} or newer is required; connected server reports {detected}."
        )


def is_configured_database_url(url: str | None = None) -> bool:
    """Returns True when `url` (or `DATABASE_URL`) is set to a non-placeholder value."""
    raw = url if url is not None else os.getenv(DATABASE_URL_ENV_VAR)
    database_url = (raw or "").strip()
    return bool(database_url and database_url not in DATABASE_URL_PLACEHOLDERS)


def has_url_query_param(url: URL, *, key: str) -> bool:
    """Returns True when `url.query` contains a non-blank value for `key`."""
    value = url.query.get(key)
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, tuple):
        return any(item.strip() for item in value)
    return False


def normalize_database_url(url: str) -> URL:
    """Validates a PostgreSQL connection URL and normalizes its driver to `postgresql+psycopg`."""
    if not isinstance(url, str):
        raise ValueError("DATABASE_URL must be a string.")
    stripped = url.strip()
    if not stripped:
        raise ValueError("DATABASE_URL cannot be empty.")

    try:
        parsed = make_url(stripped)
    except ArgumentError as err:
        raise ValueError("DATABASE_URL is not a valid SQLAlchemy database URL.") from err

    if parsed.drivername not in SUPPORTED_POSTGRES_DRIVERS:
        supported = ", ".join(sorted(SUPPORTED_POSTGRES_DRIVERS))
        raise ValueError(f"Unsupported PostgreSQL driver {parsed.drivername!r}. Expected one of: {supported}.")

    if not parsed.database or not parsed.database.strip():
        raise ValueError("DATABASE_URL must include a database name.")

    if not (parsed.host and parsed.host.strip()) and not has_url_query_param(parsed, key="host"):
        raise ValueError("DATABASE_URL must include a host or socket host query parameter.")

    return parsed.set(drivername="postgresql+psycopg")


def is_neon_pooled_url(url: URL) -> bool:
    """Returns True when `url` points to a Neon PgBouncer `-pooler` endpoint."""
    host = (url.host or "").strip().lower()
    if not host.endswith(".neon.tech"):
        return False
    first_label = host.split(".", maxsplit=1)[0]
    return "-pooler" in first_label


def _validate_positive_int(value: int, *, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer.")
    return value


def _validate_non_negative_int(value: int, *, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer.")
    return value


def _validate_positive_number(value: float, *, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be a positive finite number.")
    return float(value)


def init_client(
    database_url: str | None = None,
    *,
    pool_size: int = DEFAULT_POOL_SIZE,
    max_overflow: int = DEFAULT_MAX_OVERFLOW,
    pool_timeout: float = DEFAULT_POOL_TIMEOUT_SECONDS,
    pool_recycle: int = DEFAULT_POOL_RECYCLE_SECONDS,
    connect_timeout: int | None = None,
    echo: bool = False,
    disable_prepared_statements: bool | None = None,
) -> AsyncEngine:
    """Initializes and caches the singleton SQLAlchemy async engine and session factory."""
    global _engine, _session_factory, _client_generation

    if _engine is not None:
        return _engine

    validated_pool_size = _validate_positive_int(pool_size, name="pool_size")
    validated_max_overflow = _validate_non_negative_int(max_overflow, name="max_overflow")
    validated_pool_timeout = _validate_positive_number(pool_timeout, name="pool_timeout")
    validated_pool_recycle = _validate_positive_int(pool_recycle, name="pool_recycle")
    validated_connect_timeout = (
        _validate_positive_int(connect_timeout, name="connect_timeout") if connect_timeout is not None else None
    )

    raw_url = database_url if database_url is not None else os.getenv(DATABASE_URL_ENV_VAR)
    if not is_configured_database_url(raw_url):
        raise ValueError("DATABASE_URL is not set. Please provide a PostgreSQL connection string in .env.")

    parsed_url = normalize_database_url(raw_url or "")

    connect_args: dict[str, Any] = {}
    if validated_connect_timeout is not None:
        connect_args["connect_timeout"] = validated_connect_timeout
    elif not has_url_query_param(parsed_url, key="connect_timeout"):
        connect_args["connect_timeout"] = DEFAULT_CONNECT_TIMEOUT_SECONDS
    disable_prepare = (
        is_neon_pooled_url(parsed_url) if disable_prepared_statements is None else disable_prepared_statements
    )
    if disable_prepare:
        connect_args["prepare_threshold"] = None

    logger.info("Initializing PostgreSQL client for %s", parsed_url.render_as_string(hide_password=True))
    engine = create_async_engine(
        parsed_url,
        pool_pre_ping=True,
        pool_size=validated_pool_size,
        max_overflow=validated_max_overflow,
        pool_timeout=validated_pool_timeout,
        pool_recycle=validated_pool_recycle,
        echo=echo,
        connect_args=connect_args,
    )
    session_factory = async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )
    _engine = engine
    _session_factory = session_factory
    _client_generation += 1
    return _engine


def get_client_generation() -> int:
    """Returns the monotonic client lifecycle generation counter for cache scoping."""
    return _client_generation


def is_client_initialized() -> bool:
    """Returns True when the singleton PostgreSQL engine and session factory are initialized."""
    return _engine is not None and _session_factory is not None


def get_client_cache_scope() -> ClientCacheScope:
    """Returns the current `(is_initialized, client_generation)` cache isolation scope."""
    return (is_client_initialized(), get_client_generation())


def get_engine() -> AsyncEngine:
    """Returns the initialized singleton `AsyncEngine` or raises `DatabaseNotInitializedError`."""
    if _engine is None:
        raise DatabaseNotInitializedError("Database client is not initialized. Call init_client() first.")
    return _engine


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    """Returns the initialized singleton `async_sessionmaker` or raises `DatabaseNotInitializedError`."""
    if _session_factory is None:
        raise DatabaseNotInitializedError("Database client is not initialized. Call init_client() first.")
    return _session_factory


@asynccontextmanager
async def get_session() -> AsyncIterator[AsyncSession]:
    """Yields an async SQLAlchemy session from the singleton session factory."""
    async with get_session_factory()() as session:
        yield session


@asynccontextmanager
async def get_transaction() -> AsyncIterator[AsyncSession]:
    """Yields an async SQLAlchemy session wrapped in a committed-on-exit transaction."""
    async with get_session_factory().begin() as session:
        yield session


async def ping_database(
    engine: AsyncEngine | None = None,
    *,
    max_attempts: int | None = None,
    initial_wait_seconds: float | None = None,
    max_wait_seconds: float | None = None,
    jitter_seconds: float | None = None,
) -> bool:
    """Executes `SELECT 1` with transient retries to confirm PostgreSQL connectivity and credentials."""
    from data.common.retry import (
        DEFAULT_PING_RETRY_INITIAL_WAIT_SECONDS,
        DEFAULT_PING_RETRY_JITTER_SECONDS,
        DEFAULT_PING_RETRY_MAX_ATTEMPTS,
        DEFAULT_PING_RETRY_MAX_WAIT_SECONDS,
        run_with_retry,
    )

    active_engine = engine if engine is not None else get_engine()

    async def _ping() -> None:
        async with active_engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
            dialect = getattr(conn, "dialect", None)
            if dialect is None:
                dialect = getattr(active_engine, "dialect", None)
            validate_postgresql_server_version(dialect)

    try:
        await run_with_retry(
            _ping,
            kind="DB ping",
            allow_connection_errors=True,
            max_attempts=DEFAULT_PING_RETRY_MAX_ATTEMPTS if max_attempts is None else max_attempts,
            initial_wait_seconds=(
                DEFAULT_PING_RETRY_INITIAL_WAIT_SECONDS if initial_wait_seconds is None else initial_wait_seconds
            ),
            max_wait_seconds=DEFAULT_PING_RETRY_MAX_WAIT_SECONDS if max_wait_seconds is None else max_wait_seconds,
            jitter_seconds=DEFAULT_PING_RETRY_JITTER_SECONDS if jitter_seconds is None else jitter_seconds,
            operation_name="data.client.ping_database",
        )
        logger.info("Successfully connected and pinged PostgreSQL database.")
        return True
    except Exception as err:
        logger.error("Failed to connect or ping PostgreSQL database: %s", err)
        raise


async def close_client() -> None:
    """Disposes the active PostgreSQL engine pool and resets singleton state."""
    global _engine, _session_factory, _client_generation
    active_engine = _engine
    _engine = None
    _session_factory = None
    _client_generation += 1
    if active_engine is None:
        return
    logger.info("Closing PostgreSQL client connection pool...")
    await active_engine.dispose()
