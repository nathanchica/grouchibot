import math
import re
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from typing import Any

import pymongo
from bson import ObjectId
from motor.motor_asyncio import AsyncIOMotorDatabase

from db.constants import COLLECTION_PARTIES, PartyAccess, PartyCategory
from db.models import Party, PartyMember
from db.parties.common import (
    PruneExpiredPartyDocResult,
    build_expired_party_members,
    delete_expired_members_in_doc,
    normalize_party_object_id,
    resolve_now,
)
from db.parties.types import (
    ALIAS_PREFIX_RE,
    DEFAULT_PARTY_MEMBERS_PAGE_SIZE,
    DEFAULT_PARTY_PAGE_SIZE,
    MAX_PARTY_AUTOCOMPLETE_RESULTS,
    PARTY_LIST_PROJECTION,
    ExpiredPartyMembers,
    PartyAutocompleteScope,
    PartyInfoSummary,
    PartyListEntry,
    PartyListPage,
    PartyMembersPage,
    PartyRoleSyncState,
)
from db.validators import (
    ensure_utc_datetime,
    normalize_discord_id,
    normalize_role_ids,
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
    expired_out: list[ExpiredPartyMembers] | None = None,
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
    if cleaned is None:
        return None
    if cleaned.expired_count > 0 and expired_out is not None:
        expired_out.append(build_expired_party_members(party=cleaned.party, expired_user_ids=cleaned.expired_user_ids))
    return cleaned.party


async def get_party_by_alias(
    *,
    db: AsyncIOMotorDatabase,
    server_id: str,
    alias: str,
    delete_expired: bool = True,
    now: datetime | None = None,
    expired_out: list[ExpiredPartyMembers] | None = None,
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
    if cleaned is None:
        return None
    if cleaned.expired_count > 0 and expired_out is not None:
        expired_out.append(build_expired_party_members(party=cleaned.party, expired_user_ids=cleaned.expired_user_ids))
    return cleaned.party


def _build_active_member_elem_match(*, user_id: str, now: datetime) -> dict[str, Any]:
    return {
        "$elemMatch": {
            "user_id": user_id,
            "$or": [
                {"expires_at": None},
                {"expires_at": {"$gt": now}},
            ],
        }
    }


async def get_server_parties_page(
    *,
    db: AsyncIOMotorDatabase,
    server_id: str,
    page: int = 0,
    page_size: int = DEFAULT_PARTY_PAGE_SIZE,
    categories: Sequence[PartyCategory | str] | None = None,
    member_user_id: str | None = None,
    leader_user_id: str | None = None,
    now: datetime | None = None,
) -> PartyListPage:
    """Loads one alphabetical page (`alias` ascending) of parties for `server_id`.

    When both `member_user_id` and `leader_user_id` are provided, they combine via `$or`
    (union of active membership and leadership), intersected with `categories` if provided.
    """
    if isinstance(page_size, bool) or page_size <= 0:
        raise ValueError("page_size must be positive")
    server_id_str = normalize_discord_id(server_id, field_name="server_id")
    current_now = resolve_now(now=now)

    query: dict[str, Any] = {"server_id": server_id_str}
    if categories is not None:
        if isinstance(categories, str | bytes):
            raise TypeError("categories must be a sequence of PartyCategory values, not a string")
        normalized_categories = list(dict.fromkeys(validate_party_category(cat).value for cat in categories))
        if len(normalized_categories) == 1:
            query["category"] = normalized_categories[0]
        elif len(normalized_categories) > 1:
            query["category"] = {"$in": normalized_categories}

    relation_clauses: list[dict[str, Any]] = []
    if member_user_id is not None:
        member_id_str = normalize_discord_id(member_user_id, field_name="member_user_id")
        relation_clauses.append({"members": _build_active_member_elem_match(user_id=member_id_str, now=current_now)})
    if leader_user_id is not None:
        leader_id_str = normalize_discord_id(leader_user_id, field_name="leader_user_id")
        relation_clauses.append({"leader_ids": leader_id_str})
    if len(relation_clauses) == 1:
        query.update(relation_clauses[0])
    elif len(relation_clauses) > 1:
        query["$or"] = relation_clauses

    total_count = int(await db[COLLECTION_PARTIES].count_documents(query))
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
        .find(query, projection=PARTY_LIST_PROJECTION)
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


def _build_leader_members_expr() -> dict[str, Any]:
    """Builds an aggregation expression selecting current leader subdocuments from `$members`."""
    leader_ids_expr: dict[str, Any] = {"$ifNull": ["$leader_ids", []]}
    return {
        "$filter": {
            "input": "$members",
            "as": "member",
            "cond": {"$in": ["$$member.user_id", leader_ids_expr]},
        }
    }


def _build_ordered_members_expr() -> dict[str, Any]:
    """Builds an aggregation expression partitioning leaders before regular members, oldest `joined_at` first."""
    leader_ids_expr: dict[str, Any] = {"$ifNull": ["$leader_ids", []]}
    sort_by = {"joined_at": 1, "user_id": 1}
    return {
        "$concatArrays": [
            {
                "$sortArray": {
                    "input": _build_leader_members_expr(),
                    "sortBy": sort_by,
                }
            },
            {
                "$sortArray": {
                    "input": {
                        "$filter": {
                            "input": "$members",
                            "as": "member",
                            "cond": {"$not": [{"$in": ["$$member.user_id", leader_ids_expr]}]},
                        }
                    },
                    "sortBy": sort_by,
                }
            },
        ]
    }


def _member_join_sort_key(member: PartyMember) -> tuple[datetime, str]:
    return (member.joined_at, member.user_id)


def _partition_members_leaders_first(
    *,
    members: Sequence[PartyMember],
    leader_ids: Sequence[str],
) -> list[PartyMember]:
    """Partitions `members` with leaders first, sorting both groups by `joined_at` ascending (oldest first)."""
    leader_set = set(leader_ids)
    leaders = sorted((member for member in members if member.user_id in leader_set), key=_member_join_sort_key)
    regular = sorted((member for member in members if member.user_id not in leader_set), key=_member_join_sort_key)
    return [*leaders, *regular]


async def _fetch_party_projected_doc(
    *,
    db: AsyncIOMotorDatabase,
    match_filter: Mapping[str, Any],
    now: datetime,
    members_slice: tuple[int, int] | None = None,
) -> dict[str, Any] | None:
    project_stage: dict[str, Any] = {
        "server_id": 1,
        "name": 1,
        "alias": 1,
        "category": 1,
        "access": 1,
        "description": 1,
        "role_id": 1,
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
    if members_slice is not None:
        skip, limit = members_slice
        project_stage["members"] = {"$slice": [_build_ordered_members_expr(), skip, limit]}

    pipeline: list[dict[str, Any]] = [
        {"$match": dict(match_filter)},
        {"$project": project_stage},
    ]
    cursor = db[COLLECTION_PARTIES].aggregate(pipeline)
    async for doc in cursor:
        return doc
    return None


def build_party_info_summary(*, party: Party) -> PartyInfoSummary:
    """Builds a `PartyInfoSummary` from an in-memory `Party`."""
    return PartyInfoSummary(
        party_id=party.id,
        server_id=party.server_id,
        name=party.name,
        alias=party.alias,
        category=party.category,
        access=party.access,
        description=party.description,
        leader_ids=tuple(dict.fromkeys(party.leader_ids)),
        member_count=len(party.members),
        role_id=party.role_id,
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
        role_id=doc.get("role_id"),
    )


def _build_members_page_from_party(
    *,
    party: Party,
    page: int,
    page_size: int,
) -> PartyMembersPage:
    ordered_members = _partition_members_leaders_first(members=party.members, leader_ids=party.leader_ids)
    ordered_leader_ids = tuple(dict.fromkeys(party.leader_ids))
    total_count = len(ordered_members)
    if total_count <= 0:
        return PartyMembersPage(
            party_id=party.id,
            server_id=party.server_id,
            name=party.name,
            alias=party.alias,
            category=party.category,
            access=party.access,
            description=party.description,
            leader_ids=ordered_leader_ids,
            members=(),
            page=0,
            page_size=page_size,
            total_count=0,
            total_pages=1,
            role_id=party.role_id,
        )

    total_pages = math.ceil(total_count / page_size)
    clamped_page = max(0, min(page, total_pages - 1))
    start = clamped_page * page_size
    return PartyMembersPage(
        party_id=party.id,
        server_id=party.server_id,
        name=party.name,
        alias=party.alias,
        category=party.category,
        access=party.access,
        description=party.description,
        leader_ids=ordered_leader_ids,
        members=tuple(ordered_members[start : start + page_size]),
        page=clamped_page,
        page_size=page_size,
        total_count=total_count,
        total_pages=total_pages,
        role_id=party.role_id,
    )


def _build_members_page_from_doc(
    *,
    doc: Mapping[str, Any],
    party_oid: ObjectId | None,
    members: tuple[PartyMember, ...],
    page: int,
    page_size: int,
    total_count: int,
    total_pages: int,
) -> PartyMembersPage:
    raw_id = doc.get("_id")
    return PartyMembersPage(
        party_id=raw_id if isinstance(raw_id, ObjectId) else party_oid,
        server_id=str(doc["server_id"]),
        name=str(doc["name"]),
        alias=str(doc["alias"]),
        category=validate_party_category(doc["category"]),
        access=validate_party_access(doc.get("access") or PartyAccess.PUBLIC),
        description=doc.get("description"),
        leader_ids=_normalize_raw_leader_ids(doc.get("leader_ids")),
        members=members,
        page=page,
        page_size=page_size,
        total_count=total_count,
        total_pages=total_pages,
        role_id=doc.get("role_id"),
    )


async def _cleanup_expired_under_lock(
    *,
    db: AsyncIOMotorDatabase,
    party_oid: ObjectId,
    server_id: str,
    now: datetime | None,
    fallback_now: datetime,
    party_locks: KeyedAsyncLock[tuple[str, str]] | None,
) -> PruneExpiredPartyDocResult | None:
    lookup_filter = {"_id": party_oid, "server_id": server_id}
    if party_locks is None:
        return await delete_expired_members_in_doc(
            db=db,
            lookup_filter=lookup_filter,
            initial_doc=None,
            now=fallback_now,
        )
    async with party_locks.acquire((server_id, str(party_oid))):
        return await delete_expired_members_in_doc(
            db=db,
            lookup_filter=lookup_filter,
            initial_doc=None,
            now=resolve_now(now=now),
        )


def _resolve_party_match_filter(
    *,
    server_id: str,
    party_id: ObjectId | str | None,
    alias: str | None,
) -> tuple[str, ObjectId | None, str | None, dict[str, Any]]:
    server_id_str = normalize_discord_id(server_id, field_name="server_id")
    if party_id is not None:
        party_oid = normalize_party_object_id(party_id)
        return server_id_str, party_oid, None, {"_id": party_oid, "server_id": server_id_str}
    if alias is not None:
        normalized_alias = validate_party_alias(alias, allow_reserved=True)
        return server_id_str, None, normalized_alias, {"server_id": server_id_str, "alias": normalized_alias}
    raise ValueError("Either party_id or alias must be provided")


async def _cleanup_expired_party_doc(
    *,
    db: AsyncIOMotorDatabase,
    party_oid: ObjectId,
    server_id: str,
    normalized_alias: str | None,
    now: datetime | None,
    fallback_now: datetime,
    party_locks: KeyedAsyncLock[tuple[str, str]] | None,
    expired_out: list[ExpiredPartyMembers] | None = None,
) -> Party | None:
    cleaned = await _cleanup_expired_under_lock(
        db=db,
        party_oid=party_oid,
        server_id=server_id,
        now=now,
        fallback_now=fallback_now,
        party_locks=party_locks,
    )
    if cleaned is None:
        return None
    if cleaned.expired_count > 0 and expired_out is not None:
        expired_out.append(build_expired_party_members(party=cleaned.party, expired_user_ids=cleaned.expired_user_ids))
    if normalized_alias is not None and cleaned.party.alias != normalized_alias:
        return None
    return cleaned.party


async def get_party_info(
    *,
    db: AsyncIOMotorDatabase,
    server_id: str,
    party_id: ObjectId | str | None = None,
    alias: str | None = None,
    now: datetime | None = None,
    party_locks: KeyedAsyncLock[tuple[str, str]] | None = None,
    expired_out: list[ExpiredPartyMembers] | None = None,
) -> PartyInfoSummary | None:
    """Loads party metadata, leader IDs, and `$size` member count after deleting expired members."""
    server_id_str, party_oid, normalized_alias, match_filter = _resolve_party_match_filter(
        server_id=server_id,
        party_id=party_id,
        alias=alias,
    )
    current_now = resolve_now(now=now)

    doc = await _fetch_party_projected_doc(
        db=db,
        match_filter=match_filter,
        now=current_now,
    )
    if doc is None:
        return None

    resolved_oid = doc.get("_id") if isinstance(doc.get("_id"), ObjectId) else party_oid
    if resolved_oid is None:
        raise RuntimeError("Party document is missing _id")

    if doc.get("has_expired"):
        cleaned_party = await _cleanup_expired_party_doc(
            db=db,
            party_oid=resolved_oid,
            server_id=server_id_str,
            normalized_alias=normalized_alias,
            now=now,
            fallback_now=current_now,
            party_locks=party_locks,
            expired_out=expired_out,
        )
        return None if cleaned_party is None else build_party_info_summary(party=cleaned_party)

    return _build_party_info_summary_from_doc(doc=doc, party_oid=resolved_oid)


async def get_party_members_page(
    *,
    db: AsyncIOMotorDatabase,
    server_id: str,
    party_id: ObjectId | str | None = None,
    alias: str | None = None,
    page: int = 0,
    page_size: int = DEFAULT_PARTY_MEMBERS_PAGE_SIZE,
    now: datetime | None = None,
    party_locks: KeyedAsyncLock[tuple[str, str]] | None = None,
    expired_out: list[ExpiredPartyMembers] | None = None,
) -> PartyMembersPage | None:
    """Loads one member page (leaders first) using `$size` and `$slice` after cleaning expired members."""
    if isinstance(page_size, bool) or page_size <= 0:
        raise ValueError("page_size must be positive")
    server_id_str, party_oid, normalized_alias, match_filter = _resolve_party_match_filter(
        server_id=server_id,
        party_id=party_id,
        alias=alias,
    )

    current_now = resolve_now(now=now)
    target_page = max(0, page)
    doc: dict[str, Any] | None = None
    resolved_oid: ObjectId | None = party_oid
    total_count = 0
    total_pages = 1
    clamped_page = 0

    for _ in range(3):
        doc = await _fetch_party_projected_doc(
            db=db,
            match_filter=match_filter,
            now=current_now,
            members_slice=(target_page * page_size, page_size),
        )
        if doc is None:
            return None

        resolved_oid = doc.get("_id") if isinstance(doc.get("_id"), ObjectId) else party_oid
        if doc.get("has_expired"):
            if resolved_oid is None:
                raise RuntimeError("Party document is missing _id")
            cleaned_party = await _cleanup_expired_party_doc(
                db=db,
                party_oid=resolved_oid,
                server_id=server_id_str,
                normalized_alias=normalized_alias,
                now=now,
                fallback_now=current_now,
                party_locks=party_locks,
                expired_out=expired_out,
            )
            if cleaned_party is None:
                return None
            return _build_members_page_from_party(party=cleaned_party, page=page, page_size=page_size)

        total_count = int(doc.get("total_members", 0))
        if total_count <= 0:
            return _build_members_page_from_doc(
                doc=doc,
                party_oid=resolved_oid,
                members=(),
                page=0,
                page_size=page_size,
                total_count=0,
                total_pages=1,
            )

        total_pages = math.ceil(total_count / page_size)
        clamped_page = max(0, min(page, total_pages - 1))
        if clamped_page == target_page:
            break
        target_page = clamped_page

    assert doc is not None
    members = tuple(PartyMember.from_dict(member_doc) for member_doc in doc.get("members", ()))
    return _build_members_page_from_doc(
        doc=doc,
        party_oid=resolved_oid,
        members=members,
        page=clamped_page,
        page_size=page_size,
        total_count=total_count,
        total_pages=total_pages,
    )


async def get_party_autocomplete_candidates(
    *,
    db: AsyncIOMotorDatabase,
    server_id: str,
    prefix: str = "",
    scope: PartyAutocompleteScope = "all",
    user_id: str | None = None,
    limit: int = MAX_PARTY_AUTOCOMPLETE_RESULTS,
    exclude_alias: str | None = None,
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

    alias_filter: dict[str, Any] = {}
    normalized_prefix = prefix.strip().lower()
    if normalized_prefix:
        if not ALIAS_PREFIX_RE.fullmatch(normalized_prefix):
            return []
        alias_filter["$regex"] = f"^{re.escape(normalized_prefix)}"

    normalized_exclude = exclude_alias.strip().lower() if exclude_alias is not None else ""
    if normalized_exclude:
        alias_filter["$ne"] = normalized_exclude

    if alias_filter:
        query["alias"] = alias_filter

    if scope in {"member", "leader"}:
        if user_id is None:
            raise ValueError(f"user_id is required when scope is {scope!r}")
        user_id_str = normalize_discord_id(user_id, field_name="user_id")
        if scope == "member":
            query["members"] = _build_active_member_elem_match(user_id=user_id_str, now=current_now)
        else:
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


async def get_party_role_sync_state(
    *,
    db: AsyncIOMotorDatabase,
    party_id: ObjectId | str,
    server_id: str,
    user_ids: Sequence[str] | None = None,
    now: datetime | None = None,
) -> PartyRoleSyncState | None:
    """Fetches a lightweight authoritative DB snapshot for Discord role reconciliation."""
    party_oid = normalize_party_object_id(party_id)
    server_id_str = normalize_discord_id(server_id, field_name="server_id")
    projection: dict[str, int] = {"alias": 1, "role_id": 1}
    normalized_targets: set[str] | None = None
    if user_ids is not None:
        normalized_targets = {normalize_discord_id(uid, field_name="user_id") for uid in user_ids}
        projection["members.user_id"] = 1
        projection["members.expires_at"] = 1

    doc = await db[COLLECTION_PARTIES].find_one(
        {"_id": party_oid, "server_id": server_id_str},
        projection=projection,
    )
    if doc is None:
        return None

    active_member_ids: frozenset[str] = frozenset()
    if normalized_targets:
        current_now = resolve_now(now=now)
        active_ids: set[str] = set()
        for member_doc in doc.get("members", ()):
            member_uid = member_doc.get("user_id")
            if member_uid not in normalized_targets:
                continue
            expires_at = member_doc.get("expires_at")
            if expires_at is None or ensure_utc_datetime(expires_at) > current_now:
                active_ids.add(member_uid)
        active_member_ids = frozenset(active_ids)

    return PartyRoleSyncState(
        alias=doc["alias"],
        role_id=doc.get("role_id"),
        active_member_ids=active_member_ids,
    )


async def get_party_role_ids_in(
    *,
    db: AsyncIOMotorDatabase,
    server_id: str,
    role_ids: Iterable[str],
) -> list[str]:
    """Returns the subset of `role_ids` currently managed as a party role in `server_id`, preserving order."""
    server_id_str = normalize_discord_id(server_id, field_name="server_id")
    normalized_roles = normalize_role_ids(role_ids)
    if not normalized_roles:
        return []

    cursor = db[COLLECTION_PARTIES].find(
        {"server_id": server_id_str, "role_id": {"$in": normalized_roles}},
        projection={"role_id": 1},
    )
    matched: set[str] = set()
    async for doc in cursor:
        role_id = doc.get("role_id")
        if role_id is not None:
            matched.add(str(role_id))
    return [rid for rid in normalized_roles if rid in matched]
