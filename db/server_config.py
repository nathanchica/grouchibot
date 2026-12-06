from collections.abc import Iterable
from typing import Any, Final, Literal

from async_lru import alru_cache
from motor.motor_asyncio import AsyncIOMotorDatabase
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from db.constants import COLLECTION_SERVER_CONFIGS, DEFAULT_EMBED_COLOR, EmbedColor
from db.errors import RoleOverlapError, is_duplicate_key_error
from db.models import ServerConfig
from db.validators import (
    ensure_disjoint_role_ids,
    normalize_discord_id,
    normalize_role_ids,
    validate_embed_color,
    validate_fame_emoji_ids,
)

SERVER_CONFIG_CACHE_MAXSIZE: Final[int] = 1024
SERVER_CONFIG_CACHE_TTL_SECONDS: Final[int] = 60


async def _upsert_server_config(
    *,
    db: AsyncIOMotorDatabase,
    server_id: str,
    update_ops: dict[str, Any],
    set_on_insert: dict[str, Any],
) -> ServerConfig:
    """Atomically upserts fields on a server's configuration document and returns the updated config."""
    server_id_str = normalize_discord_id(server_id, field_name="server_id")
    update: dict[str, Any] = {
        **update_ops,
        "$setOnInsert": {
            "server_id": server_id_str,
            **set_on_insert,
        },
    }
    doc = await db[COLLECTION_SERVER_CONFIGS].find_one_and_update(
        {"server_id": server_id_str},
        update,
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )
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
    DEFAULT_EMBED_COLOR, admin_role_ids = [], blocked_role_ids = [], and no reaction
    emojis configured.
    """
    server_id_str = normalize_discord_id(server_id, field_name="server_id")
    if not use_cache:
        return await _load_server_config(db=db, server_id=server_id_str)
    cached_config = await _get_cached_server_config(db=db, server_id=server_id_str)
    return cached_config.model_copy(deep=True)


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


async def _upsert_disjoint_role_field(
    *,
    db: AsyncIOMotorDatabase,
    server_id: str,
    target_field: Literal["admin_role_ids", "blocked_role_ids"],
    other_field: Literal["admin_role_ids", "blocked_role_ids"],
    proposed_role_ids: list[str],
    update_ops: dict[str, Any],
    max_attempts: int = 3,
) -> ServerConfig:
    """Atomically updates a role list field only if it does not overlap with `other_field`."""
    server_id_str = normalize_discord_id(server_id, field_name="server_id")
    collection = db[COLLECTION_SERVER_CONFIGS]
    for _ in range(max_attempts):
        doc = await collection.find_one_and_update(
            {"server_id": server_id_str, other_field: {"$nin": proposed_role_ids}},
            update_ops,
            return_document=ReturnDocument.AFTER,
        )
        if doc is not None:
            invalidate_server_config_cache(db=db, server_id=server_id_str)
            return ServerConfig.from_dict(doc)

        existing = await collection.find_one({"server_id": server_id_str})
        if existing is not None:
            raw_other = existing.get(other_field)
            other_role_ids = normalize_role_ids(raw_other) if raw_other is not None else []
            admin_roles = proposed_role_ids if target_field == "admin_role_ids" else other_role_ids
            blocked_roles = proposed_role_ids if target_field == "blocked_role_ids" else other_role_ids
            try:
                ensure_disjoint_role_ids(admin_role_ids=admin_roles, blocked_role_ids=blocked_roles)
            except RoleOverlapError:
                invalidate_server_config_cache(db=db, server_id=server_id_str)
                raise
            continue

        new_doc: dict[str, Any] = {
            "server_id": server_id_str,
            "embed_color": DEFAULT_EMBED_COLOR.value,
            target_field: list(proposed_role_ids),
            other_field: [],
        }
        doc_to_insert = dict(new_doc)
        try:
            result = await collection.insert_one(doc_to_insert)
        except DuplicateKeyError as err:
            if is_duplicate_key_error(exc=err):
                continue
            raise
        config_doc = {**new_doc, "_id": result.inserted_id} if result.inserted_id is not None else new_doc
        invalidate_server_config_cache(db=db, server_id=server_id_str)
        return ServerConfig.from_dict(config_doc)

    raise RuntimeError(f"Failed to update {target_field} for server '{server_id_str}' due to concurrent modifications")


async def add_admin_role(
    *,
    db: AsyncIOMotorDatabase,
    server_id: str,
    role_id: str,
) -> ServerConfig:
    """Adds a role ID to the server's admin role list without duplicates or blocked-role overlap."""
    normalized_role_id = normalize_discord_id(role_id, field_name="role_id")
    return await _upsert_disjoint_role_field(
        db=db,
        server_id=server_id,
        target_field="admin_role_ids",
        other_field="blocked_role_ids",
        proposed_role_ids=[normalized_role_id],
        update_ops={"$addToSet": {"admin_role_ids": normalized_role_id}},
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
    """Replaces the server's admin role ID list with deduplicated role IDs that do not overlap blocked roles."""
    normalized_roles = normalize_role_ids(role_ids)
    if not normalized_roles:
        return await _upsert_server_config(
            db=db,
            server_id=server_id,
            update_ops={"$set": {"admin_role_ids": []}},
            set_on_insert={"embed_color": DEFAULT_EMBED_COLOR.value, "blocked_role_ids": []},
        )
    return await _upsert_disjoint_role_field(
        db=db,
        server_id=server_id,
        target_field="admin_role_ids",
        other_field="blocked_role_ids",
        proposed_role_ids=normalized_roles,
        update_ops={"$set": {"admin_role_ids": normalized_roles}},
    )


async def set_blocked_roles(
    *,
    db: AsyncIOMotorDatabase,
    server_id: str,
    role_ids: Iterable[str],
) -> ServerConfig:
    """Replaces the server's blocked role ID list with deduplicated role IDs that do not overlap admin roles."""
    normalized_roles = normalize_role_ids(role_ids)
    if not normalized_roles:
        return await _upsert_server_config(
            db=db,
            server_id=server_id,
            update_ops={"$set": {"blocked_role_ids": []}},
            set_on_insert={"embed_color": DEFAULT_EMBED_COLOR.value, "admin_role_ids": []},
        )
    return await _upsert_disjoint_role_field(
        db=db,
        server_id=server_id,
        target_field="blocked_role_ids",
        other_field="admin_role_ids",
        proposed_role_ids=normalized_roles,
        update_ops={"$set": {"blocked_role_ids": normalized_roles}},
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
    fame_emoji_id: str | None = None,
    defame_emoji_id: str | None = None,
) -> ServerConfig:
    """Creates or updates a server's configuration, replacing all configurable fields."""
    validated_color = validate_embed_color(embed_color)
    normalized_roles = normalize_role_ids(admin_role_ids)
    normalized_blocked_roles = normalize_role_ids(blocked_role_ids)
    ensure_disjoint_role_ids(admin_role_ids=normalized_roles, blocked_role_ids=normalized_blocked_roles)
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
                "fame_emoji_id": normalized_fame,
                "defame_emoji_id": normalized_defame,
            }
        },
        set_on_insert={},
    )
