import math
import re
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

import pymongo
from bson import ObjectId
from motor.motor_asyncio import AsyncIOMotorDatabase

from db.constants import COLLECTION_PARTIES, PartyAccess
from db.models import Party
from db.parties.common import delete_expired_members_in_doc, normalize_party_object_id, resolve_now
from db.parties.types import (
    ALIAS_PREFIX_RE,
    DEFAULT_PARTY_PAGE_SIZE,
    MAX_PARTY_AUTOCOMPLETE_RESULTS,
    PARTY_LIST_PROJECTION,
    PartyAutocompleteScope,
    PartyInfoSummary,
    PartyListEntry,
    PartyListPage,
)
from db.validators import (
    ensure_utc_datetime,
    normalize_discord_id,
    validate_party_access,
    validate_party_alias,
    validate_party_category,
)
from utils.lock import KeyedAsyncLock


def _count_active_members(*, raw_members: object, now: datetime) -> int:
    if not isinstance(raw_members, Sequence) or isinstance(raw_members, str | bytes):
        return 0
    count = 0
    for item in raw_members:
        if not isinstance(item, Mapping):
            continue
        expires_at = item.get("expires_at")
        if expires_at is None or ensure_utc_datetime(expires_at) > now:
            count += 1
    return count


def _normalize_raw_leader_ids(raw_leaders: object) -> tuple[str, ...]:
    if not isinstance(raw_leaders, Sequence) or isinstance(raw_leaders, str | bytes):
        return ()
    return tuple(dict.fromkeys(str(uid) for uid in raw_leaders if uid is not None))


def _doc_to_party_list_entry(*, doc: Mapping[str, Any], now: datetime) -> PartyListEntry:
    raw_id = doc.get("_id")
    party_id = raw_id if isinstance(raw_id, ObjectId) else None
    return PartyListEntry(
        party_id=party_id,
        server_id=str(doc["server_id"]),
        name=str(doc["name"]),
        alias=str(doc["alias"]),
        category=validate_party_category(doc["category"]),
        access=validate_party_access(doc.get("access") or PartyAccess.PUBLIC),
        member_count=_count_active_members(raw_members=doc.get("members"), now=now),
        leader_ids=_normalize_raw_leader_ids(doc.get("leader_ids")),
    )


async def get_party_by_id(
    *,
    db: AsyncIOMotorDatabase,
    party_id: ObjectId | str,
    server_id: str | None = None,
    delete_expired: bool = True,
    now: datetime | None = None,
) -> Party | None:
    """Fetches a party by its internal ObjectId, deleting expired temporary members by default."""
    party_oid = normalize_party_object_id(party_id)
    query: dict[str, Any] = {"_id": party_oid}
    if server_id is not None:
        query["server_id"] = normalize_discord_id(server_id, field_name="server_id")

    doc = await db[COLLECTION_PARTIES].find_one(query)
    if doc is None:
        return None

    party = Party.from_dict(doc)
    if not delete_expired:
        return party

    current_now = resolve_now(now=now)
    if not any(member.expires_at is not None and member.expires_at <= current_now for member in party.members):
        return party

    cleaned = await delete_expired_members_in_doc(
        db=db,
        lookup_filter={"_id": party_oid, "server_id": party.server_id},
        initial_doc=doc,
        now=current_now,
    )
    return None if cleaned is None else cleaned[0]


async def get_party_by_alias(
    *,
    db: AsyncIOMotorDatabase,
    server_id: str,
    alias: str,
    delete_expired: bool = True,
    now: datetime | None = None,
) -> Party | None:
    """Fetches a party by `(server_id, alias)`, deleting expired temporary members by default."""
    server_id_str = normalize_discord_id(server_id, field_name="server_id")
    normalized_alias = validate_party_alias(alias, allow_reserved=True)
    lookup_filter = {"server_id": server_id_str, "alias": normalized_alias}
    doc = await db[COLLECTION_PARTIES].find_one(lookup_filter)
    if doc is None:
        return None

    party = Party.from_dict(doc)
    if not delete_expired:
        return party

    current_now = resolve_now(now=now)
    if not any(member.expires_at is not None and member.expires_at <= current_now for member in party.members):
        return party

    id_filter = {"_id": party.id, "server_id": server_id_str} if party.id is not None else lookup_filter
    cleaned = await delete_expired_members_in_doc(
        db=db,
        lookup_filter=id_filter,
        initial_doc=doc,
        now=current_now,
    )
    return None if cleaned is None else cleaned[0]


async def get_server_parties_page(
    *,
    db: AsyncIOMotorDatabase,
    server_id: str,
    page: int = 0,
    page_size: int = DEFAULT_PARTY_PAGE_SIZE,
    now: datetime | None = None,
) -> PartyListPage:
    """Loads one alphabetical page (`alias` ascending) of parties for `server_id`."""
    if isinstance(page_size, bool) or page_size <= 0:
        raise ValueError("page_size must be positive")
    server_id_str = normalize_discord_id(server_id, field_name="server_id")
    current_now = resolve_now(now=now)

    total_count = int(await db[COLLECTION_PARTIES].count_documents({"server_id": server_id_str}))
    if total_count <= 0:
        return PartyListPage(
            entries=(),
            page=0,
            page_size=page_size,
            total_count=0,
            total_pages=1,
        )

    total_pages = math.ceil(total_count / page_size)
    clamped_page = max(0, min(page, total_pages - 1))
    cursor = (
        db[COLLECTION_PARTIES]
        .find({"server_id": server_id_str}, projection=PARTY_LIST_PROJECTION)
        .sort("alias", pymongo.ASCENDING)
        .skip(clamped_page * page_size)
        .limit(page_size)
    )
    entries: list[PartyListEntry] = []
    async for doc in cursor:
        entries.append(_doc_to_party_list_entry(doc=doc, now=current_now))

    return PartyListPage(
        entries=tuple(entries),
        page=clamped_page,
        page_size=page_size,
        total_count=total_count,
        total_pages=total_pages,
    )


async def _fetch_party_info_doc(
    *,
    db: AsyncIOMotorDatabase,
    party_oid: ObjectId,
    server_id: str,
    now: datetime,
) -> dict[str, Any] | None:
    pipeline: list[dict[str, Any]] = [
        {"$match": {"_id": party_oid, "server_id": server_id}},
        {
            "$project": {
                "server_id": 1,
                "name": 1,
                "alias": 1,
                "category": 1,
                "access": 1,
                "description": 1,
                "leader_ids": 1,
                "total_members": {"$size": "$members"},
                "has_expired": {
                    "$gt": [
                        {
                            "$size": {
                                "$filter": {
                                    "input": "$members",
                                    "as": "member",
                                    "cond": {
                                        "$and": [
                                            {"$ne": ["$$member.expires_at", None]},
                                            {"$lte": ["$$member.expires_at", now]},
                                        ]
                                    },
                                }
                            }
                        },
                        0,
                    ]
                },
            }
        },
    ]
    cursor = db[COLLECTION_PARTIES].aggregate(pipeline)
    async for doc in cursor:
        return doc
    return None


def _build_party_info_summary_from_party(*, party: Party) -> PartyInfoSummary:
    return PartyInfoSummary(
        party_id=party.id,
        server_id=party.server_id,
        name=party.name,
        alias=party.alias,
        category=party.category,
        access=party.access,
        description=party.description,
        leader_ids=tuple(party.leader_ids),
        member_count=len(party.members),
    )


def _build_party_info_summary_from_doc(*, doc: Mapping[str, Any], party_oid: ObjectId) -> PartyInfoSummary:
    raw_id = doc.get("_id")
    return PartyInfoSummary(
        party_id=raw_id if isinstance(raw_id, ObjectId) else party_oid,
        server_id=str(doc["server_id"]),
        name=str(doc["name"]),
        alias=str(doc["alias"]),
        category=validate_party_category(doc["category"]),
        access=validate_party_access(doc.get("access") or PartyAccess.PUBLIC),
        description=doc.get("description"),
        leader_ids=_normalize_raw_leader_ids(doc.get("leader_ids")),
        member_count=int(doc.get("total_members", 0)),
    )


async def _cleanup_expired_under_lock(
    *,
    db: AsyncIOMotorDatabase,
    party_oid: ObjectId,
    server_id: str,
    now: datetime | None,
    fallback_now: datetime,
    party_locks: KeyedAsyncLock[tuple[str, str]] | None,
) -> tuple[Party, int] | None:
    lookup_filter = {"_id": party_oid, "server_id": server_id}
    if party_locks is None:
        return await delete_expired_members_in_doc(
            db=db,
            lookup_filter=lookup_filter,
            now=fallback_now,
        )
    async with party_locks.acquire((server_id, str(party_oid))):
        return await delete_expired_members_in_doc(
            db=db,
            lookup_filter=lookup_filter,
            now=resolve_now(now=now),
        )


async def get_party_info(
    *,
    db: AsyncIOMotorDatabase,
    party_id: ObjectId | str,
    server_id: str,
    now: datetime | None = None,
    party_locks: KeyedAsyncLock[tuple[str, str]] | None = None,
) -> PartyInfoSummary | None:
    """Loads party metadata, leader IDs, and `$size` member count after deleting expired members."""
    party_oid = normalize_party_object_id(party_id)
    server_id_str = normalize_discord_id(server_id, field_name="server_id")
    current_now = resolve_now(now=now)

    doc = await _fetch_party_info_doc(
        db=db,
        party_oid=party_oid,
        server_id=server_id_str,
        now=current_now,
    )
    if doc is None:
        return None

    if doc.get("has_expired"):
        cleaned = await _cleanup_expired_under_lock(
            db=db,
            party_oid=party_oid,
            server_id=server_id_str,
            now=now,
            fallback_now=current_now,
            party_locks=party_locks,
        )
        if cleaned is None:
            return None
        return _build_party_info_summary_from_party(party=cleaned[0])

    return _build_party_info_summary_from_doc(doc=doc, party_oid=party_oid)


async def get_party_autocomplete_candidates(
    *,
    db: AsyncIOMotorDatabase,
    server_id: str,
    prefix: str = "",
    scope: PartyAutocompleteScope = "all",
    user_id: str | None = None,
    limit: int = MAX_PARTY_AUTOCOMPLETE_RESULTS,
    now: datetime | None = None,
) -> list[PartyListEntry]:
    """Queries up to 25 matching server parties sorted by `alias` ascending for slash autocomplete."""
    if isinstance(limit, bool) or limit <= 0:
        raise ValueError("limit must be positive")
    if scope not in {"all", "member", "leader"}:
        raise ValueError(f"Unsupported autocomplete scope {scope!r}")

    server_id_str = normalize_discord_id(server_id, field_name="server_id")
    current_now = resolve_now(now=now)
    query: dict[str, Any] = {"server_id": server_id_str}

    normalized_prefix = prefix.strip().lower()
    if normalized_prefix:
        if not ALIAS_PREFIX_RE.fullmatch(normalized_prefix):
            return []
        query["alias"] = {"$regex": f"^{re.escape(normalized_prefix)}"}

    if scope in {"member", "leader"}:
        if user_id is None:
            raise ValueError(f"user_id is required when scope is {scope!r}")
        user_id_str = normalize_discord_id(user_id, field_name="user_id")
        active_member_match: dict[str, Any] = {
            "user_id": user_id_str,
            "$or": [
                {"expires_at": None},
                {"expires_at": {"$gt": current_now}},
            ],
        }
        query["members"] = {"$elemMatch": active_member_match}
        if scope == "leader":
            query["leader_ids"] = user_id_str

    capped_limit = min(limit, MAX_PARTY_AUTOCOMPLETE_RESULTS)
    cursor = (
        db[COLLECTION_PARTIES]
        .find(query, projection=PARTY_LIST_PROJECTION)
        .sort("alias", pymongo.ASCENDING)
        .limit(capped_limit)
    )
    results: list[PartyListEntry] = []
    async for doc in cursor:
        results.append(_doc_to_party_list_entry(doc=doc, now=current_now))
    return results
