import logging
import os
from typing import Any, Final

from sqlalchemy.engine import URL

from data.client import (
    DATABASE_URL_ENV_VAR,
    DEFAULT_CONNECT_TIMEOUT_SECONDS,
    has_url_query_param,
    is_configured_database_url,
    is_neon_pooled_url,
    normalize_database_url,
)

logger = logging.getLogger("grouchibot.data.migrations")

DIRECT_DATABASE_URL_ENV_VAR: Final[str] = "DIRECT_DATABASE_URL"


def resolve_migration_database_url(
    *,
    config_url: str | None = None,
    allow_missing: bool = False,
) -> URL | None:
    """Resolves the PostgreSQL URL for Alembic migrations, preferring `DIRECT_DATABASE_URL` over `DATABASE_URL`."""
    candidates = (
        os.getenv(DIRECT_DATABASE_URL_ENV_VAR),
        os.getenv(DATABASE_URL_ENV_VAR),
        config_url,
    )
    for raw_url in candidates:
        if raw_url is not None and is_configured_database_url(raw_url):
            return normalize_database_url(raw_url)

    if allow_missing:
        return None

    raise ValueError(
        "Neither DIRECT_DATABASE_URL nor DATABASE_URL is configured. Provide a PostgreSQL connection string in .env."
    )


def build_migration_connect_args(url: URL) -> dict[str, Any]:
    """Builds psycopg connect_args for Alembic migrations, disabling prepared statements on Neon -pooler hosts."""
    connect_args: dict[str, Any] = {}
    if not has_url_query_param(url, key="connect_timeout"):
        connect_args["connect_timeout"] = DEFAULT_CONNECT_TIMEOUT_SECONDS
    if is_neon_pooled_url(url):
        connect_args["prepare_threshold"] = None
        logger.warning(
            "Running Alembic migrations against a Neon -pooler endpoint; "
            "prefer DIRECT_DATABASE_URL (direct unpooled host) for DDL migrations."
        )
    return connect_args
