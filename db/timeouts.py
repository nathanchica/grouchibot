import asyncio
import logging
from datetime import UTC, datetime
from typing import Final

import pymongo
from async_lru import alru_cache
from motor.motor_asyncio import AsyncIOMotorDatabase
from pymongo import ReturnDocument

from db.constants import COLLECTION_USER_TIMEOUTS
from db.errors import TimeoutLookupError
from db.models import UserTimeout, ensure_utc_datetime, normalize_discord_id

logger = logging.getLogger(__name__)

TIMEOUT_CACHE_MAXSIZE: Final[int] = 1024
TIMEOUT_CACHE_TTL_SECONDS: Final[int] = 60
DEFAULT_TIMEOUT_LOOKUP_SECONDS: Final[float] = 2.0


async def _load_server_timeouts(*, db: AsyncIOMotorDatabase, server_id: str) -> dict[str, UserTimeout]:
    """Fetches all active timeouts for a server directly from MongoDB."""
    now = datetime.now(UTC)
    cursor = db[COLLECTION_USER_TIMEOUTS].find(
        {
            "server_id": server_id,
            "expires_at": {"$gt": now},
        }
    )
    timeouts: dict[str, UserTimeout] = {}
    async for doc in cursor:
        timeout = UserTimeout.from_dict(doc)
        if timeout.expires_at > now:
            timeouts[timeout.user_id] = timeout
    return timeouts


@alru_cache(maxsize=TIMEOUT_CACHE_MAXSIZE, ttl=TIMEOUT_CACHE_TTL_SECONDS)
async def _get_cached_server_timeouts(*, db: AsyncIOMotorDatabase, server_id: str) -> dict[str, UserTimeout]:
    """Returns a TTL-cached `{user_id: UserTimeout}` map for `(db, server_id)`."""
    return await _load_server_timeouts(db=db, server_id=server_id)


def invalidate_server_timeouts_cache(*, db: AsyncIOMotorDatabase, server_id: str) -> bool:
    """Invalidates the cached timeout map for `(db, server_id)` if present."""
    server_id_str = normalize_discord_id(server_id, field_name="server_id")
    return _get_cached_server_timeouts.cache_invalidate(db=db, server_id=server_id_str)


def clear_timeouts_cache() -> None:
    """Clears all cached server timeout entries."""
    _get_cached_server_timeouts.cache_clear()


async def get_active_user_timeout(
    *,
    db: AsyncIOMotorDatabase,
    server_id: str,
    user_id: str,
    use_cache: bool = True,
) -> UserTimeout | None:
    """Returns the user's active timeout in the server if unexpired, otherwise None."""
    server_id_str = normalize_discord_id(server_id, field_name="server_id")
    user_id_str = normalize_discord_id(user_id, field_name="user_id")
    now = datetime.now(UTC)

    if not use_cache:
        doc = await db[COLLECTION_USER_TIMEOUTS].find_one(
            {
                "server_id": server_id_str,
                "user_id": user_id_str,
                "expires_at": {"$gt": now},
            }
        )
        if doc is None:
            return None
        timeout = UserTimeout.from_dict(doc)
        return timeout if timeout.expires_at > now else None

    server_timeouts = await _get_cached_server_timeouts(db=db, server_id=server_id_str)
    timeout = server_timeouts.get(user_id_str)
    if timeout is None or timeout.expires_at <= now:
        return None
    return timeout


async def fetch_active_timeout(
    *,
    db: AsyncIOMotorDatabase | None,
    guild_id: int | str | None,
    user_id: int | str,
    timeout_seconds: float | None = DEFAULT_TIMEOUT_LOOKUP_SECONDS,
) -> UserTimeout | None:
    """Fetches an active timeout for a guild member.

    Returns None outside a guild or when `db` is unconfigured (`None`).
    Raises TimeoutLookupError if the lookup fails or exceeds `timeout_seconds`.
    """
    if timeout_seconds is not None and timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be positive")
    if db is None or guild_id is None:
        return None
    try:
        lookup = get_active_user_timeout(
            db=db,
            server_id=str(guild_id),
            user_id=str(user_id),
        )
        if timeout_seconds is not None:
            return await asyncio.wait_for(lookup, timeout=timeout_seconds)
        return await lookup
    except Exception as err:
        logger.warning(
            "Failed to check active timeout for user %s in server %s",
            user_id,
            guild_id,
            exc_info=True,
        )
        raise TimeoutLookupError("Failed to verify active timeout status.") from err


async def list_active_timeouts(
    *,
    db: AsyncIOMotorDatabase,
    server_id: str,
) -> list[UserTimeout]:
    """Returns all currently active timeouts for a server sorted by soonest expiration."""
    server_id_str = normalize_discord_id(server_id, field_name="server_id")
    now = datetime.now(UTC)
    cursor = (
        db[COLLECTION_USER_TIMEOUTS]
        .find(
            {
                "server_id": server_id_str,
                "expires_at": {"$gt": now},
            }
        )
        .sort("expires_at", pymongo.ASCENDING)
    )
    active: list[UserTimeout] = []
    async for doc in cursor:
        timeout = UserTimeout.from_dict(doc)
        if timeout.expires_at > now:
            active.append(timeout)
    return active


async def set_user_timeout(
    *,
    db: AsyncIOMotorDatabase,
    server_id: str,
    user_id: str,
    moderator_id: str,
    expires_at: datetime,
) -> UserTimeout:
    """Creates or overwrites a user's timeout in a server and invalidates the server cache."""
    now = datetime.now(UTC)
    timeout = UserTimeout(
        server_id=server_id,
        user_id=user_id,
        moderator_id=moderator_id,
        created_at=now,
        expires_at=ensure_utc_datetime(expires_at),
    )
    doc = await db[COLLECTION_USER_TIMEOUTS].find_one_and_update(
        {
            "server_id": timeout.server_id,
            "user_id": timeout.user_id,
        },
        {
            "$set": {
                "server_id": timeout.server_id,
                "user_id": timeout.user_id,
                "moderator_id": timeout.moderator_id,
                "created_at": timeout.created_at,
                "expires_at": timeout.expires_at,
            }
        },
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )
    if doc is None:
        raise RuntimeError(f"Failed to upsert timeout for user '{timeout.user_id}' in server '{timeout.server_id}'")
    invalidate_server_timeouts_cache(db=db, server_id=timeout.server_id)
    return UserTimeout.from_dict(doc)


async def cancel_user_timeout(
    *,
    db: AsyncIOMotorDatabase,
    server_id: str,
    user_id: str,
) -> UserTimeout | None:
    """Deletes an active user timeout if present and returns the removed timeout, or None."""
    server_id_str = normalize_discord_id(server_id, field_name="server_id")
    user_id_str = normalize_discord_id(user_id, field_name="user_id")
    now = datetime.now(UTC)

    doc = await db[COLLECTION_USER_TIMEOUTS].find_one_and_delete(
        {
            "server_id": server_id_str,
            "user_id": user_id_str,
            "expires_at": {"$gt": now},
        }
    )
    invalidate_server_timeouts_cache(db=db, server_id=server_id_str)
    if doc is None:
        return None
    return UserTimeout.from_dict(doc)
