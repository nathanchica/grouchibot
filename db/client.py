import logging
import os
from typing import Final

from motor.motor_asyncio import AsyncIOMotorClient, AsyncIOMotorDatabase

from db.constants import DEFAULT_DATABASE_NAME

logger = logging.getLogger("grouchibot.db")

_client: AsyncIOMotorClient | None = None

DEFAULT_TIMEOUT_MS: Final[int] = 5000
MONGO_URI_PLACEHOLDERS: Final[frozenset[str]] = frozenset(
    {
        "your_mongodb_uri_here",
        "mongodb+srv://<username>:<password>@<cluster>.mongodb.net/?retryWrites=true&w=majority",
    }
)


def is_configured_mongo_uri(uri: str | None = None) -> bool:
    """Returns True when `uri` (or `MONGODB_URI`) is set to a non-placeholder value."""
    raw = uri if uri is not None else os.getenv("MONGODB_URI")
    mongo_uri = (raw or "").strip()
    return bool(mongo_uri and mongo_uri not in MONGO_URI_PLACEHOLDERS)


def get_mongo_client(uri: str | None = None) -> AsyncIOMotorClient:
    """Returns an existing AsyncIOMotorClient or initializes a new one.

    Reads MONGODB_URI from environment variables if not explicitly provided.
    """
    global _client

    if _client is not None:
        return _client

    raw_uri = uri if uri is not None else os.getenv("MONGODB_URI")
    mongo_uri = (raw_uri or "").strip()
    if not is_configured_mongo_uri(mongo_uri):
        raise ValueError("MONGODB_URI is not set. Please provide a MongoDB connection string in .env.")

    logger.info("Initializing MongoDB client...")
    _client = AsyncIOMotorClient(
        mongo_uri,
        serverSelectionTimeoutMS=DEFAULT_TIMEOUT_MS,
    )
    return _client


def get_database(
    db_name: str | None = None,
    client: AsyncIOMotorClient | None = None,
) -> AsyncIOMotorDatabase:
    """Returns the target AsyncIOMotorDatabase instance."""
    active_client = client if client is not None else get_mongo_client()
    target_db_name = db_name or os.getenv("MONGODB_DATABASE") or DEFAULT_DATABASE_NAME
    return active_client[target_db_name]


async def close_mongo_client() -> None:
    """Closes the active MongoDB client connection if open."""
    global _client
    if _client is not None:
        logger.info("Closing MongoDB client connection...")
        _client.close()
        _client = None


async def ping_database(database: AsyncIOMotorDatabase | None = None) -> bool:
    """Pings MongoDB to confirm that the connection and credentials are valid."""
    db = database if database is not None else get_database()
    try:
        await db.command("ping")
        logger.info("Successfully connected and pinged MongoDB database: %s", db.name)
        return True
    except Exception as e:
        logger.error("Failed to connect or ping MongoDB database: %s", e)
        raise
