import asyncio
import logging
from collections.abc import Iterable, Mapping
from typing import Any, Final

from async_lru import alru_cache
from motor.motor_asyncio import AsyncIOMotorDatabase
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from db.constants import COLLECTION_SERVER_CONFIGS, DEFAULT_EMBED_COLOR, EmbedColor
from db.errors import RoleOverlapError, ServerConfigLookupError
from db.models import ServerConfig
from db.validators import (
    ensure_disjoint_admin_and_blocked_roles,
    normalize_discord_id,
    normalize_optional_discord_id,
    normalize_role_ids,
    validate_embed_color,
    validate_fame_emoji_ids,
)

logger = logging.getLogger(__name__)

SERVER_CONFIG_CACHE_MAXSIZE: Final[int] = 1024
SERVER_CONFIG_CACHE_TTL_SECONDS: Final[int] = 60
DEFAULT_SERVER_CONFIG_LOOKUP_SECONDS: Final[float] = 2.0
_OVERLAP_ERROR_MESSAGE: Final[str] = "admin_role_ids and blocked_role_ids cannot overlap"


async def _upsert_server_config(
    *,
    db: AsyncIOMotorDatabase,
    server_id: str,
    update_ops: dict[str, Any],
    set_on_insert: dict[str, Any],
    extra_filter: Mapping[str, Any] | None = None,
    overlap_error_message: str | None = None,
) -> ServerConfig:
    """Atomically upserts fields on a server's configuration document and returns the updated config."""
    server_id_str = normalize_discord_id(server_id, field_name="server_id")
    query_filter: dict[str, Any] = {"server_id": server_id_str}
    if extra_filter:
        query_filter.update(extra_filter)
    update: dict[str, Any] = {
        **update_ops,
        "$setOnInsert": {
            "server_id": server_id_str,
            **set_on_insert,
        },
    }
    collection = db[COLLECTION_SERVER_CONFIGS]
    try:
        doc = await collection.find_one_and_update(
            query_filter,
            update,
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
    except DuplicateKeyError as err:
        invalidate_server_config_cache(db=db, server_id=server_id_str)
        doc = await collection.find_one_and_update(
            query_filter,
            dict(update_ops),
            upsert=False,
            return_document=ReturnDocument.AFTER,
        )
        if doc is None:
            if extra_filter and overlap_error_message is not None:
                raise RoleOverlapError(overlap_error_message) from err
            raise
    if doc is None:
        raise RuntimeError(f"Failed to upsert server config for server '{server_id_str}'")
    invalidate_server_config_cache(db=db, server_id=server_id_str)
    return ServerConfig.from_dict(doc)


async def _load_server_config(*, db: AsyncIOMotorDatabase, server_id: str) -> ServerConfig:
    """Fetches a server's configuration directly from MongoDB without caching."""
    doc = await db[COLLECTION_SERVER_CONFIGS].find_one({"server_id": server_id})
    if doc is None:
        return ServerConfig(server_id=server_id)
    return ServerConfig.from_dict(doc)


@alru_cache(maxsize=SERVER_CONFIG_CACHE_MAXSIZE, ttl=SERVER_CONFIG_CACHE_TTL_SECONDS)
async def _get_cached_server_config(*, db: AsyncIOMotorDatabase, server_id: str) -> ServerConfig:
    """Returns a TTL-cached ServerConfig for `(db, server_id)`."""
    return await _load_server_config(db=db, server_id=server_id)


def invalidate_server_config_cache(*, db: AsyncIOMotorDatabase, server_id: str) -> bool:
    """Invalidates the cached configuration entry for `(db, server_id)` if present."""
    server_id_str = normalize_discord_id(server_id, field_name="server_id")
    return _get_cached_server_config.cache_invalidate(db=db, server_id=server_id_str)


def clear_server_config_cache() -> None:
    """Clears all cached server configuration entries."""
    _get_cached_server_config.cache_clear()


async def get_server_config(
    *,
    db: AsyncIOMotorDatabase,
    server_id: str,
    use_cache: bool = True,
) -> ServerConfig:
    """Returns the configuration for a server without modifying the database.

    Uses an in-memory TTL cache by default (`use_cache=True`). If the server has no
    record in server_configs, returns a default ServerConfig with embed_color =
    DEFAULT_EMBED_COLOR, admin_role_ids = [], blocked_role_ids = [], and no reaction emojis configured.
    """
    server_id_str = normalize_discord_id(server_id, field_name="server_id")
    if not use_cache:
        return await _load_server_config(db=db, server_id=server_id_str)
    cached_config = await _get_cached_server_config(db=db, server_id=server_id_str)
    return cached_config.model_copy(deep=True)


async def fetch_server_config(
    *,
    db: AsyncIOMotorDatabase,
    guild_id: int | str | None,
    timeout_seconds: float | None = DEFAULT_SERVER_CONFIG_LOOKUP_SECONDS,
) -> ServerConfig | None:
    """Fetches a guild's ServerConfig with a bounded lookup timeout.

    Returns None outside a guild.
    Raises ServerConfigLookupError if the lookup fails or exceeds `timeout_seconds`.
    """
    if timeout_seconds is not None and timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be positive")
    if guild_id is None:
        return None
    try:
        lookup = get_server_config(db=db, server_id=str(guild_id))
        if timeout_seconds is not None:
            return await asyncio.wait_for(lookup, timeout=timeout_seconds)
        return await lookup
    except Exception as err:
        logger.exception("Failed to load server config for server %s", guild_id)
        raise ServerConfigLookupError("Failed to load server configuration.") from err


async def set_embed_color(
    *,
    db: AsyncIOMotorDatabase,
    server_id: str,
    embed_color: EmbedColor | str,
) -> ServerConfig:
    """Sets the default embed color for a server (upserting the config document if needed)."""
    validated_color = validate_embed_color(embed_color)
    return await _upsert_server_config(
        db=db,
        server_id=server_id,
        update_ops={"$set": {"embed_color": validated_color.value}},
        set_on_insert={"admin_role_ids": [], "blocked_role_ids": []},
    )


async def add_admin_role(
    *,
    db: AsyncIOMotorDatabase,
    server_id: str,
    role_id: str,
) -> ServerConfig:
    """Adds a role ID to the server's admin role list without duplicates or blocklist overlap."""
    normalized_role_id = normalize_discord_id(role_id, field_name="role_id")
    return await _upsert_server_config(
        db=db,
        server_id=server_id,
        update_ops={"$addToSet": {"admin_role_ids": normalized_role_id}},
        set_on_insert={"embed_color": DEFAULT_EMBED_COLOR.value, "blocked_role_ids": []},
        extra_filter={"blocked_role_ids": {"$nin": [normalized_role_id]}},
        overlap_error_message=_OVERLAP_ERROR_MESSAGE,
    )


async def remove_admin_role(
    *,
    db: AsyncIOMotorDatabase,
    server_id: str,
    role_id: str,
) -> ServerConfig:
    """Removes a role ID from the server's admin role list if the config exists."""
    server_id_str = normalize_discord_id(server_id, field_name="server_id")
    normalized_role_id = normalize_discord_id(role_id, field_name="role_id")
    doc = await db[COLLECTION_SERVER_CONFIGS].find_one_and_update(
        {"server_id": server_id_str},
        {"$pull": {"admin_role_ids": normalized_role_id}},
        return_document=ReturnDocument.AFTER,
    )
    invalidate_server_config_cache(db=db, server_id=server_id_str)
    if doc is None:
        return ServerConfig(server_id=server_id_str)
    return ServerConfig.from_dict(doc)


async def set_admin_roles(
    *,
    db: AsyncIOMotorDatabase,
    server_id: str,
    role_ids: Iterable[str],
) -> ServerConfig:
    """Replaces the server's admin role ID list with deduplicated role IDs disjoint from blocked roles."""
    normalized_roles = normalize_role_ids(role_ids)
    extra_filter = {"blocked_role_ids": {"$nin": normalized_roles}} if normalized_roles else None
    return await _upsert_server_config(
        db=db,
        server_id=server_id,
        update_ops={"$set": {"admin_role_ids": normalized_roles}},
        set_on_insert={"embed_color": DEFAULT_EMBED_COLOR.value, "blocked_role_ids": []},
        extra_filter=extra_filter,
        overlap_error_message=_OVERLAP_ERROR_MESSAGE if extra_filter else None,
    )


async def add_blocked_role(
    *,
    db: AsyncIOMotorDatabase,
    server_id: str,
    role_id: str,
) -> ServerConfig:
    """Adds a role ID to the server's blocked role list without duplicates or admin overlap."""
    normalized_role_id = normalize_discord_id(role_id, field_name="role_id")
    return await _upsert_server_config(
        db=db,
        server_id=server_id,
        update_ops={"$addToSet": {"blocked_role_ids": normalized_role_id}},
        set_on_insert={"embed_color": DEFAULT_EMBED_COLOR.value, "admin_role_ids": []},
        extra_filter={"admin_role_ids": {"$nin": [normalized_role_id]}},
        overlap_error_message=_OVERLAP_ERROR_MESSAGE,
    )


async def remove_blocked_role(
    *,
    db: AsyncIOMotorDatabase,
    server_id: str,
    role_id: str,
) -> ServerConfig:
    """Removes a role ID from the server's blocked role list if the config exists."""
    server_id_str = normalize_discord_id(server_id, field_name="server_id")
    normalized_role_id = normalize_discord_id(role_id, field_name="role_id")
    doc = await db[COLLECTION_SERVER_CONFIGS].find_one_and_update(
        {"server_id": server_id_str},
        {"$pull": {"blocked_role_ids": normalized_role_id}},
        return_document=ReturnDocument.AFTER,
    )
    invalidate_server_config_cache(db=db, server_id=server_id_str)
    if doc is None:
        return ServerConfig(server_id=server_id_str)
    return ServerConfig.from_dict(doc)


async def set_blocked_roles(
    *,
    db: AsyncIOMotorDatabase,
    server_id: str,
    role_ids: Iterable[str],
) -> ServerConfig:
    """Replaces the server's blocked role ID list with deduplicated role IDs disjoint from admin roles."""
    normalized_roles = normalize_role_ids(role_ids)
    extra_filter = {"admin_role_ids": {"$nin": normalized_roles}} if normalized_roles else None
    return await _upsert_server_config(
        db=db,
        server_id=server_id,
        update_ops={"$set": {"blocked_role_ids": normalized_roles}},
        set_on_insert={"embed_color": DEFAULT_EMBED_COLOR.value, "admin_role_ids": []},
        extra_filter=extra_filter,
        overlap_error_message=_OVERLAP_ERROR_MESSAGE if extra_filter else None,
    )


async def set_party_divider_role(
    *,
    db: AsyncIOMotorDatabase,
    server_id: str,
    role_id: str | None,
) -> ServerConfig:
    """Sets or clears the divider role ID under which newly created party roles are placed."""
    normalized_role_id = normalize_optional_discord_id(role_id, field_name="party_divider_role_id")
    return await _upsert_server_config(
        db=db,
        server_id=server_id,
        update_ops={"$set": {"party_divider_role_id": normalized_role_id}},
        set_on_insert={
            "embed_color": DEFAULT_EMBED_COLOR.value,
            "admin_role_ids": [],
            "blocked_role_ids": [],
        },
    )


async def set_fame_emojis(
    *,
    db: AsyncIOMotorDatabase,
    server_id: str,
    fame_emoji_id: str | None = None,
    defame_emoji_id: str | None = None,
) -> ServerConfig:
    """Sets the fame and defame reaction emojis (custom emoji ID or Unicode emoji) for a server."""
    normalized_fame, normalized_defame = validate_fame_emoji_ids(
        fame_emoji_id=fame_emoji_id,
        defame_emoji_id=defame_emoji_id,
    )
    return await _upsert_server_config(
        db=db,
        server_id=server_id,
        update_ops={
            "$set": {
                "fame_emoji_id": normalized_fame,
                "defame_emoji_id": normalized_defame,
            }
        },
        set_on_insert={
            "embed_color": DEFAULT_EMBED_COLOR.value,
            "admin_role_ids": [],
            "blocked_role_ids": [],
        },
    )


async def upsert_server_config(
    *,
    db: AsyncIOMotorDatabase,
    server_id: str,
    embed_color: EmbedColor | str = DEFAULT_EMBED_COLOR,
    admin_role_ids: Iterable[str] = (),
    blocked_role_ids: Iterable[str] = (),
    party_divider_role_id: str | None = None,
    fame_emoji_id: str | None = None,
    defame_emoji_id: str | None = None,
) -> ServerConfig:
    """Creates or updates a server's configuration, replacing all configurable fields."""
    validated_color = validate_embed_color(embed_color)
    normalized_roles = normalize_role_ids(admin_role_ids)
    normalized_blocked_roles = normalize_role_ids(blocked_role_ids)
    ensure_disjoint_admin_and_blocked_roles(
        admin_role_ids=normalized_roles,
        blocked_role_ids=normalized_blocked_roles,
    )
    normalized_divider = normalize_optional_discord_id(party_divider_role_id, field_name="party_divider_role_id")
    normalized_fame, normalized_defame = validate_fame_emoji_ids(
        fame_emoji_id=fame_emoji_id,
        defame_emoji_id=defame_emoji_id,
    )
    return await _upsert_server_config(
        db=db,
        server_id=server_id,
        update_ops={
            "$set": {
                "embed_color": validated_color.value,
                "admin_role_ids": normalized_roles,
                "blocked_role_ids": normalized_blocked_roles,
                "party_divider_role_id": normalized_divider,
                "fame_emoji_id": normalized_fame,
                "defame_emoji_id": normalized_defame,
            }
        },
        set_on_insert={},
    )
