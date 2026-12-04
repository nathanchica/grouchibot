import math
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final, Literal

import pymongo
from bson import ObjectId
from motor.motor_asyncio import AsyncIOMotorDatabase
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from db.constants import (
    COLLECTION_PARTIES,
    PARTY_ALIAS_MAX_LENGTH,
    PARTY_MAX_MEMBERS,
    PartyAccess,
    PartyCategory,
    PartyMembershipType,
)
from db.errors import DuplicateRecordError, PartyCapacityError, is_duplicate_key_error
from db.models import Party, PartyMember
from db.validators import (
    ensure_utc_datetime,
    normalize_discord_id,
    normalize_discord_ids,
    validate_party_access,
    validate_party_alias,
    validate_party_bio,
    validate_party_category,
    validate_party_description,
    validate_party_membership_type,
    validate_party_name,
)

DEFAULT_PARTY_PAGE_SIZE: Final[int] = 25
MAX_PARTY_AUTOCOMPLETE_RESULTS: Final[int] = 25
DEFAULT_CAS_MAX_ATTEMPTS: Final[int] = 5

PartyAutocompleteScope = Literal["all", "member", "host"]


class _UnsetType:
    """Sentinel type distinguishing omitted optional update fields from explicit None."""


_UNSET: Final[_UnsetType] = _UnsetType()
_ALIAS_PREFIX_RE = re.compile(rf"[a-z0-9_-]{{1,{PARTY_ALIAS_MAX_LENGTH}}}")
_PARTY_LIST_PROJECTION: Final[dict[str, int]] = {
    "_id": 1,
    "server_id": 1,
    "name": 1,
    "alias": 1,
    "category": 1,
    "access": 1,
    "host_id": 1,
    "members.expires_at": 1,
}


@dataclass(frozen=True, slots=True)
class PartyListEntry:
    """Compact party summary row used for paginated server lists and autocomplete."""

    party_id: ObjectId | None
    server_id: str
    name: str
    alias: str
    category: PartyCategory
    access: PartyAccess
    member_count: int
    host_id: str | None


@dataclass(frozen=True, slots=True)
class PartyListPage:
    """Paginated slice of parties for a server sorted alphabetically by alias."""

    entries: tuple[PartyListEntry, ...]
    page: int
    page_size: int
    total_count: int
    total_pages: int


@dataclass(frozen=True, slots=True)
class PartyMembersPage:
    """Paginated party details with a 25-member roster slice and total member count."""

    party_id: ObjectId | None
    server_id: str
    name: str
    alias: str
    category: PartyCategory
    access: PartyAccess
    description: str | None
    host_id: str | None
    members: tuple[PartyMember, ...]
    page: int
    page_size: int
    total_count: int
    total_pages: int


@dataclass(frozen=True, slots=True)
class AddPartyMembersResult:
    """Outcome of adding one or more permanent members to a party."""

    party: Party
    added_user_ids: tuple[str, ...]
    skipped_user_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class DeletePartyMemberResult:
    """Outcome of deleting a member from a party."""

    party: Party
    deleted: bool
    previous_host_id: str | None
    new_host_id: str | None


@dataclass(frozen=True, slots=True)
class UpdatePartyMemberResult:
    """Outcome of updating a member's bio and/or permanent upgrade."""

    party: Party
    found: bool
    upgraded: bool


@dataclass(frozen=True, slots=True)
class UpdatePartyHostResult:
    """Outcome of manually reassigning a party's host."""

    party: Party
    target_is_member: bool
    changed: bool
    previous_host_id: str | None


@dataclass(frozen=True, slots=True)
class DeleteExpiredMembersResult:
    """Counts of parties updated and expired temporary members deleted."""

    parties_updated: int
    members_deleted: int


@dataclass(frozen=True, slots=True)
class _CasContext:
    """Pre-update party state passed to a compare-and-swap transform callback."""

    party: Party
    active_members: list[PartyMember]
    expired_count: int
    now: datetime


@dataclass(frozen=True, slots=True)
class _CasPlan[T]:
    """Fields to `$set` (or None for a no-op read) and result builder for a CAS step."""

    set_fields: dict[str, Any] | None
    build_result: Callable[[Party], T]


def _resolve_now(*, now: datetime | None = None) -> datetime:
    if now is not None:
        return ensure_utc_datetime(now)
    current = datetime.now(UTC)
    return current.replace(microsecond=(current.microsecond // 1000) * 1000)


def _normalize_party_object_id(party_id: ObjectId | str) -> ObjectId:
    if isinstance(party_id, ObjectId):
        return party_id
    if isinstance(party_id, str):
        normalized = party_id.strip()
        if ObjectId.is_valid(normalized):
            return ObjectId(normalized)
    raise ValueError(f"party_id must be a valid ObjectId, got {party_id!r}")


def _filter_active_members(*, members: Sequence[PartyMember], now: datetime) -> list[PartyMember]:
    return [member for member in members if member.expires_at is None or member.expires_at > now]


def select_next_host(
    *,
    members: Sequence[PartyMember],
    current_host_id: str | None = None,
) -> str | None:
    """Selects the party host from active members ordered by `joined_at` ascending.

    Keeps `current_host_id` when still present in `members`; otherwise prefers the
    earliest-joined permanent member and falls back to the earliest-joined temporary member.
    Returns None when `members` is empty.
    """
    if not members:
        return None
    if current_host_id is not None and any(member.user_id == current_host_id for member in members):
        return current_host_id
    ordered = sorted(members, key=lambda member: member.joined_at)
    for member in ordered:
        if member.membership_type == PartyMembershipType.PERMANENT:
            return member.user_id
    return ordered[0].user_id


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


def _doc_to_party_list_entry(*, doc: Mapping[str, Any], now: datetime) -> PartyListEntry:
    raw_id = doc.get("_id")
    party_id = raw_id if isinstance(raw_id, ObjectId) else None
    raw_host = doc.get("host_id")
    return PartyListEntry(
        party_id=party_id,
        server_id=str(doc["server_id"]),
        name=str(doc["name"]),
        alias=str(doc["alias"]),
        category=validate_party_category(doc["category"]),
        access=validate_party_access(doc.get("access") or PartyAccess.PUBLIC),
        member_count=_count_active_members(raw_members=doc.get("members"), now=now),
        host_id=str(raw_host) if raw_host is not None else None,
    )


async def _run_party_cas[T](
    *,
    db: AsyncIOMotorDatabase,
    lookup_filter: Mapping[str, Any],
    transform: Callable[[_CasContext], _CasPlan[T]],
    initial_doc: Mapping[str, Any] | None = None,
    now: datetime | None = None,
    max_attempts: int = DEFAULT_CAS_MAX_ATTEMPTS,
) -> T | None:
    """Executes an optimistic compare-and-swap read/modify/write on a single party document."""
    doc = initial_doc
    for attempt in range(max_attempts):
        if attempt > 0 or doc is None:
            doc = await db[COLLECTION_PARTIES].find_one(dict(lookup_filter))
        if doc is None:
            return None

        party = Party.from_dict(doc)
        current_now = _resolve_now(now=now)
        active_members = _filter_active_members(members=party.members, now=current_now)
        expired_count = len(party.members) - len(active_members)
        plan = transform(
            _CasContext(
                party=party,
                active_members=active_members,
                expired_count=expired_count,
                now=current_now,
            )
        )
        if plan.set_fields is None:
            return plan.build_result(party)

        cas_filter: dict[str, Any] = {
            **lookup_filter,
            "name": doc.get("name"),
            "alias": doc.get("alias"),
            "category": doc.get("category"),
            "access": doc.get("access"),
            "description": doc.get("description"),
            "host_id": doc.get("host_id"),
            "members": doc.get("members", []),
            "updated_at": doc.get("updated_at"),
        }
        updated_doc = await db[COLLECTION_PARTIES].find_one_and_update(
            cas_filter,
            {"$set": plan.set_fields},
            return_document=ReturnDocument.AFTER,
        )
        if updated_doc is not None:
            return plan.build_result(Party.from_dict(updated_doc))
        doc = None

    raise RuntimeError("Failed to update party due to concurrent modifications")


async def _delete_expired_members_in_doc(
    *,
    db: AsyncIOMotorDatabase,
    lookup_filter: Mapping[str, Any],
    initial_doc: Mapping[str, Any] | None = None,
    now: datetime | None = None,
) -> tuple[Party, int] | None:
    """Deletes expired temporary members and reassigns host via CAS if needed."""

    def _transform(ctx: _CasContext) -> _CasPlan[tuple[Party, int]]:
        if ctx.expired_count == 0:
            return _CasPlan(set_fields=None, build_result=lambda p: (p, 0))
        next_host_id = select_next_host(members=ctx.active_members, current_host_id=ctx.party.host_id)
        return _CasPlan(
            set_fields={
                "members": [member.to_dict() for member in ctx.active_members],
                "host_id": next_host_id,
                "updated_at": ctx.now,
            },
            build_result=lambda updated: (updated, ctx.expired_count),
        )

    return await _run_party_cas(
        db=db,
        lookup_filter=lookup_filter,
        transform=_transform,
        initial_doc=initial_doc,
        now=now,
    )


async def create_party(
    *,
    db: AsyncIOMotorDatabase,
    server_id: str,
    name: str,
    alias: str,
    category: PartyCategory | str,
    creator_id: str,
    access: PartyAccess | str = PartyAccess.PUBLIC,
    description: str | None = None,
    creator_bio: str | None = None,
    now: datetime | None = None,
) -> Party:
    """Creates a new server party with `creator_id` as its initial host and permanent member.

    Raises `DuplicateRecordError` if `(server_id, alias)` already exists.
    """
    current_now = _resolve_now(now=now)
    creator = PartyMember(
        user_id=creator_id,
        membership_type=PartyMembershipType.PERMANENT,
        bio=creator_bio,
        joined_at=current_now,
        expires_at=None,
    )
    party = Party(
        server_id=server_id,
        name=name,
        alias=alias,
        category=category,
        access=access,
        description=description,
        host_id=creator.user_id,
        members=[creator],
        created_by=creator.user_id,
        created_at=current_now,
        updated_at=current_now,
    )
    try:
        result = await db[COLLECTION_PARTIES].insert_one(party.to_dict(include_id=False))
    except DuplicateKeyError as err:
        if is_duplicate_key_error(exc=err):
            raise DuplicateRecordError(
                f"Party alias '{party.alias}' already exists in server '{party.server_id}'"
            ) from err
        raise
    return party.model_copy(update={"id": result.inserted_id})


async def get_party_by_id(
    *,
    db: AsyncIOMotorDatabase,
    party_id: ObjectId | str,
    server_id: str | None = None,
    delete_expired: bool = True,
    now: datetime | None = None,
) -> Party | None:
    """Fetches a party by its internal ObjectId, deleting expired temporary members by default."""
    party_oid = _normalize_party_object_id(party_id)
    query: dict[str, Any] = {"_id": party_oid}
    if server_id is not None:
        query["server_id"] = normalize_discord_id(server_id, field_name="server_id")

    doc = await db[COLLECTION_PARTIES].find_one(query)
    if doc is None:
        return None

    party = Party.from_dict(doc)
    if not delete_expired:
        return party

    current_now = _resolve_now(now=now)
    if not any(member.expires_at is not None and member.expires_at <= current_now for member in party.members):
        return party

    cleaned = await _delete_expired_members_in_doc(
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

    current_now = _resolve_now(now=now)
    if not any(member.expires_at is not None and member.expires_at <= current_now for member in party.members):
        return party

    id_filter = {"_id": party.id, "server_id": server_id_str} if party.id is not None else lookup_filter
    cleaned = await _delete_expired_members_in_doc(
        db=db,
        lookup_filter=id_filter,
        initial_doc=doc,
        now=current_now,
    )
    return None if cleaned is None else cleaned[0]


async def update_party(
    *,
    db: AsyncIOMotorDatabase,
    party_id: ObjectId | str,
    server_id: str,
    name: str | _UnsetType = _UNSET,
    alias: str | _UnsetType = _UNSET,
    category: PartyCategory | str | _UnsetType = _UNSET,
    access: PartyAccess | str | _UnsetType = _UNSET,
    description: str | _UnsetType | None = _UNSET,
    now: datetime | None = None,
) -> Party | None:
    """Atomically updates editable party metadata while deleting expired members.

    Raises `DuplicateRecordError` if renaming `alias` collides with another party in the server.
    """
    party_oid = _normalize_party_object_id(party_id)
    server_id_str = normalize_discord_id(server_id, field_name="server_id")

    validated_name = validate_party_name(name) if not isinstance(name, _UnsetType) else _UNSET
    validated_alias = validate_party_alias(alias) if not isinstance(alias, _UnsetType) else _UNSET
    validated_category = validate_party_category(category) if not isinstance(category, _UnsetType) else _UNSET
    validated_access = validate_party_access(access) if not isinstance(access, _UnsetType) else _UNSET
    validated_description = _UNSET if isinstance(description, _UnsetType) else validate_party_description(description)
    has_metadata_args = any(
        not isinstance(val, _UnsetType)
        for val in (
            validated_name,
            validated_alias,
            validated_category,
            validated_access,
            validated_description,
        )
    )

    def _transform(ctx: _CasContext) -> _CasPlan[Party]:
        if not has_metadata_args and ctx.expired_count == 0:
            return _CasPlan(set_fields=None, build_result=lambda p: p)

        next_name = ctx.party.name if isinstance(validated_name, _UnsetType) else validated_name
        next_alias = ctx.party.alias if isinstance(validated_alias, _UnsetType) else validated_alias
        next_category = ctx.party.category if isinstance(validated_category, _UnsetType) else validated_category
        next_access = ctx.party.access if isinstance(validated_access, _UnsetType) else validated_access
        next_description = (
            ctx.party.description if isinstance(validated_description, _UnsetType) else validated_description
        )
        next_host_id = select_next_host(members=ctx.active_members, current_host_id=ctx.party.host_id)
        return _CasPlan(
            set_fields={
                "name": next_name,
                "alias": next_alias,
                "category": next_category.value,
                "access": next_access.value,
                "description": next_description,
                "members": [member.to_dict() for member in ctx.active_members],
                "host_id": next_host_id,
                "updated_at": ctx.now,
            },
            build_result=lambda updated: updated,
        )

    try:
        return await _run_party_cas(
            db=db,
            lookup_filter={"_id": party_oid, "server_id": server_id_str},
            transform=_transform,
            now=now,
        )
    except DuplicateKeyError as err:
        if is_duplicate_key_error(exc=err):
            target_alias = "" if isinstance(validated_alias, _UnsetType) else validated_alias
            raise DuplicateRecordError(
                f"Party alias '{target_alias}' already exists in server '{server_id_str}'"
            ) from err
        raise


async def delete_party(
    *,
    db: AsyncIOMotorDatabase,
    party_id: ObjectId | str,
    server_id: str,
) -> Party | None:
    """Deletes a party document by `(party_id, server_id)` and returns it, or None if missing."""
    party_oid = _normalize_party_object_id(party_id)
    server_id_str = normalize_discord_id(server_id, field_name="server_id")
    doc = await db[COLLECTION_PARTIES].find_one_and_delete(
        {
            "_id": party_oid,
            "server_id": server_id_str,
        }
    )
    if doc is None:
        return None
    return Party.from_dict(doc)


async def create_party_member(
    *,
    db: AsyncIOMotorDatabase,
    party_id: ObjectId | str,
    server_id: str,
    user_id: str,
    membership_type: PartyMembershipType | str = PartyMembershipType.PERMANENT,
    bio: str | None = None,
    expires_at: datetime | None = None,
    now: datetime | None = None,
) -> Party | None:
    """Atomically creates a member entry on a party (recovering host if empty), deleting expired members first.

    Raises `DuplicateRecordError` when `user_id` is already an active member, or
    `PartyCapacityError` when the party already has `PARTY_MAX_MEMBERS` active members.
    """
    party_oid = _normalize_party_object_id(party_id)
    server_id_str = normalize_discord_id(server_id, field_name="server_id")
    user_id_str = normalize_discord_id(user_id, field_name="user_id")
    validated_type = validate_party_membership_type(membership_type)
    validated_bio = validate_party_bio(bio)

    if validated_type == PartyMembershipType.PERMANENT and expires_at is not None:
        raise ValueError("Permanent party members cannot have expires_at")
    if validated_type == PartyMembershipType.TEMPORARY and expires_at is None:
        raise ValueError("Temporary party members must have expires_at")

    normalized_expires_at = None if expires_at is None else ensure_utc_datetime(expires_at)
    if normalized_expires_at is not None and normalized_expires_at <= _resolve_now(now=now):
        raise ValueError("expires_at must be in the future")

    def _transform(ctx: _CasContext) -> _CasPlan[Party]:
        if any(member.user_id == user_id_str for member in ctx.active_members):
            raise DuplicateRecordError(f"User '{user_id_str}' is already a member of party '{ctx.party.alias}'")
        if len(ctx.active_members) >= PARTY_MAX_MEMBERS:
            raise PartyCapacityError(
                max_members=PARTY_MAX_MEMBERS,
                current_count=len(ctx.active_members),
                requested_count=1,
            )
        if normalized_expires_at is not None and normalized_expires_at <= ctx.now:
            raise ValueError("expires_at must be in the future")

        new_member = PartyMember(
            user_id=user_id_str,
            membership_type=validated_type,
            bio=validated_bio,
            joined_at=ctx.now,
            expires_at=normalized_expires_at,
        )
        next_members = [*ctx.active_members, new_member]
        next_host_id = select_next_host(members=next_members, current_host_id=ctx.party.host_id)
        return _CasPlan(
            set_fields={
                "members": [member.to_dict() for member in next_members],
                "host_id": next_host_id,
                "updated_at": ctx.now,
            },
            build_result=lambda updated: updated,
        )

    return await _run_party_cas(
        db=db,
        lookup_filter={"_id": party_oid, "server_id": server_id_str},
        transform=_transform,
        now=now,
    )


async def add_party_members(
    *,
    db: AsyncIOMotorDatabase,
    party_id: ObjectId | str,
    server_id: str,
    user_ids: Iterable[str],
    now: datetime | None = None,
) -> AddPartyMembersResult | None:
    """Atomically adds one or more permanent members, skipping users already active in the party.

    Raises `PartyCapacityError` when adding new users would exceed `PARTY_MAX_MEMBERS` active members.
    """
    party_oid = _normalize_party_object_id(party_id)
    server_id_str = normalize_discord_id(server_id, field_name="server_id")
    deduped_ids = normalize_discord_ids(user_ids, field_name="user_id", param_name="user_ids")
    if not deduped_ids:
        raise ValueError("user_ids must contain at least one user ID")

    def _transform(ctx: _CasContext) -> _CasPlan[AddPartyMembersResult]:
        active_id_set = {member.user_id for member in ctx.active_members}
        added_ids = [uid for uid in deduped_ids if uid not in active_id_set]
        skipped_ids = [uid for uid in deduped_ids if uid in active_id_set]
        if added_ids and len(ctx.active_members) + len(added_ids) > PARTY_MAX_MEMBERS:
            raise PartyCapacityError(
                max_members=PARTY_MAX_MEMBERS,
                current_count=len(ctx.active_members),
                requested_count=len(added_ids),
            )
        if not added_ids and ctx.expired_count == 0:
            return _CasPlan(
                set_fields=None,
                build_result=lambda p: AddPartyMembersResult(
                    party=p,
                    added_user_ids=(),
                    skipped_user_ids=tuple(skipped_ids),
                ),
            )

        new_members = [
            PartyMember(
                user_id=uid,
                membership_type=PartyMembershipType.PERMANENT,
                bio=None,
                joined_at=ctx.now,
                expires_at=None,
            )
            for uid in added_ids
        ]
        next_members = [*ctx.active_members, *new_members]
        next_host_id = select_next_host(members=next_members, current_host_id=ctx.party.host_id)
        return _CasPlan(
            set_fields={
                "members": [member.to_dict() for member in next_members],
                "host_id": next_host_id,
                "updated_at": ctx.now,
            },
            build_result=lambda updated: AddPartyMembersResult(
                party=updated,
                added_user_ids=tuple(added_ids),
                skipped_user_ids=tuple(skipped_ids),
            ),
        )

    return await _run_party_cas(
        db=db,
        lookup_filter={"_id": party_oid, "server_id": server_id_str},
        transform=_transform,
        now=now,
    )


async def delete_party_member(
    *,
    db: AsyncIOMotorDatabase,
    party_id: ObjectId | str,
    server_id: str,
    user_id: str,
    now: datetime | None = None,
) -> DeletePartyMemberResult | None:
    """Atomically deletes `user_id` from a party and reassigns host if needed."""
    party_oid = _normalize_party_object_id(party_id)
    server_id_str = normalize_discord_id(server_id, field_name="server_id")
    user_id_str = normalize_discord_id(user_id, field_name="user_id")

    def _transform(ctx: _CasContext) -> _CasPlan[DeletePartyMemberResult]:
        remaining = [member for member in ctx.active_members if member.user_id != user_id_str]
        deleted = len(remaining) != len(ctx.active_members)
        prev_host_id = ctx.party.host_id
        if not deleted and ctx.expired_count == 0:
            return _CasPlan(
                set_fields=None,
                build_result=lambda p: DeletePartyMemberResult(
                    party=p,
                    deleted=False,
                    previous_host_id=prev_host_id,
                    new_host_id=p.host_id,
                ),
            )

        next_host_id = select_next_host(members=remaining, current_host_id=prev_host_id)
        return _CasPlan(
            set_fields={
                "members": [member.to_dict() for member in remaining],
                "host_id": next_host_id,
                "updated_at": ctx.now,
            },
            build_result=lambda updated: DeletePartyMemberResult(
                party=updated,
                deleted=deleted,
                previous_host_id=prev_host_id,
                new_host_id=updated.host_id,
            ),
        )

    return await _run_party_cas(
        db=db,
        lookup_filter={"_id": party_oid, "server_id": server_id_str},
        transform=_transform,
        now=now,
    )


async def update_party_member(
    *,
    db: AsyncIOMotorDatabase,
    party_id: ObjectId | str,
    server_id: str,
    user_id: str,
    bio: str | _UnsetType | None = _UNSET,
    upgrade_to_permanent: bool = False,
    now: datetime | None = None,
) -> UpdatePartyMemberResult | None:
    """Atomically updates a member's bio and/or upgrades `temporary` -> `permanent`."""
    party_oid = _normalize_party_object_id(party_id)
    server_id_str = normalize_discord_id(server_id, field_name="server_id")
    user_id_str = normalize_discord_id(user_id, field_name="user_id")
    validated_bio = validate_party_bio(bio) if not isinstance(bio, _UnsetType) else _UNSET

    def _transform(ctx: _CasContext) -> _CasPlan[UpdatePartyMemberResult]:
        target_index = next(
            (idx for idx, member in enumerate(ctx.active_members) if member.user_id == user_id_str),
            None,
        )
        if target_index is None:
            if ctx.expired_count == 0:
                return _CasPlan(
                    set_fields=None,
                    build_result=lambda p: UpdatePartyMemberResult(party=p, found=False, upgraded=False),
                )
            next_host_id = select_next_host(members=ctx.active_members, current_host_id=ctx.party.host_id)
            return _CasPlan(
                set_fields={
                    "members": [member.to_dict() for member in ctx.active_members],
                    "host_id": next_host_id,
                    "updated_at": ctx.now,
                },
                build_result=lambda updated: UpdatePartyMemberResult(party=updated, found=False, upgraded=False),
            )

        existing = ctx.active_members[target_index]
        did_upgrade = upgrade_to_permanent and existing.membership_type == PartyMembershipType.TEMPORARY
        next_type = PartyMembershipType.PERMANENT if upgrade_to_permanent else existing.membership_type
        next_expires_at = None if upgrade_to_permanent else existing.expires_at
        next_bio = existing.bio if isinstance(validated_bio, _UnsetType) else validated_bio
        bio_changed = next_bio != existing.bio

        if not did_upgrade and not bio_changed and ctx.expired_count == 0:
            return _CasPlan(
                set_fields=None,
                build_result=lambda p: UpdatePartyMemberResult(party=p, found=True, upgraded=False),
            )

        updated_member = PartyMember(
            user_id=existing.user_id,
            membership_type=next_type,
            bio=next_bio,
            joined_at=existing.joined_at,
            expires_at=next_expires_at,
        )
        next_members = list(ctx.active_members)
        next_members[target_index] = updated_member
        next_host_id = select_next_host(members=next_members, current_host_id=ctx.party.host_id)
        return _CasPlan(
            set_fields={
                "members": [member.to_dict() for member in next_members],
                "host_id": next_host_id,
                "updated_at": ctx.now,
            },
            build_result=lambda updated: UpdatePartyMemberResult(
                party=updated,
                found=True,
                upgraded=did_upgrade,
            ),
        )

    return await _run_party_cas(
        db=db,
        lookup_filter={"_id": party_oid, "server_id": server_id_str},
        transform=_transform,
        now=now,
    )


async def update_party_host(
    *,
    db: AsyncIOMotorDatabase,
    party_id: ObjectId | str,
    server_id: str,
    new_host_id: str,
    now: datetime | None = None,
) -> UpdatePartyHostResult | None:
    """Atomically updates the party host to `new_host_id` if they are an active member."""
    party_oid = _normalize_party_object_id(party_id)
    server_id_str = normalize_discord_id(server_id, field_name="server_id")
    new_host_id_str = normalize_discord_id(new_host_id, field_name="new_host_id")

    def _transform(ctx: _CasContext) -> _CasPlan[UpdatePartyHostResult]:
        prev_host_id = ctx.party.host_id
        target_is_member = any(member.user_id == new_host_id_str for member in ctx.active_members)
        if not target_is_member:
            if ctx.expired_count == 0:
                return _CasPlan(
                    set_fields=None,
                    build_result=lambda p: UpdatePartyHostResult(
                        party=p,
                        target_is_member=False,
                        changed=False,
                        previous_host_id=prev_host_id,
                    ),
                )
            fallback_host = select_next_host(members=ctx.active_members, current_host_id=prev_host_id)
            return _CasPlan(
                set_fields={
                    "members": [member.to_dict() for member in ctx.active_members],
                    "host_id": fallback_host,
                    "updated_at": ctx.now,
                },
                build_result=lambda updated: UpdatePartyHostResult(
                    party=updated,
                    target_is_member=False,
                    changed=False,
                    previous_host_id=prev_host_id,
                ),
            )

        changed = prev_host_id != new_host_id_str
        if not changed and ctx.expired_count == 0:
            return _CasPlan(
                set_fields=None,
                build_result=lambda p: UpdatePartyHostResult(
                    party=p,
                    target_is_member=True,
                    changed=False,
                    previous_host_id=prev_host_id,
                ),
            )

        return _CasPlan(
            set_fields={
                "members": [member.to_dict() for member in ctx.active_members],
                "host_id": new_host_id_str,
                "updated_at": ctx.now,
            },
            build_result=lambda updated: UpdatePartyHostResult(
                party=updated,
                target_is_member=True,
                changed=changed,
                previous_host_id=prev_host_id,
            ),
        )

    return await _run_party_cas(
        db=db,
        lookup_filter={"_id": party_oid, "server_id": server_id_str},
        transform=_transform,
        now=now,
    )


async def delete_party_expired_members(
    *,
    db: AsyncIOMotorDatabase,
    party_id: ObjectId | str,
    server_id: str,
    now: datetime | None = None,
) -> Party | None:
    """Deletes expired temporary members for a single party and reassigns host if needed."""
    party_oid = _normalize_party_object_id(party_id)
    server_id_str = normalize_discord_id(server_id, field_name="server_id")
    cleaned = await _delete_expired_members_in_doc(
        db=db,
        lookup_filter={"_id": party_oid, "server_id": server_id_str},
        now=now,
    )
    return None if cleaned is None else cleaned[0]


async def delete_expired_members(
    *,
    db: AsyncIOMotorDatabase,
    now: datetime | None = None,
) -> DeleteExpiredMembersResult:
    """Deletes expired temporary members across all parties with `expires_at <= now`."""
    current_now = _resolve_now(now=now)
    cursor = db[COLLECTION_PARTIES].find(
        {
            "members.expires_at": {
                "$type": "date",
                "$lte": current_now,
            }
        }
    )
    parties_updated = 0
    members_deleted = 0
    async for doc in cursor:
        party_id = doc.get("_id")
        server_id = doc.get("server_id")
        if party_id is None or server_id is None:
            continue
        cleaned = await _delete_expired_members_in_doc(
            db=db,
            lookup_filter={"_id": party_id, "server_id": str(server_id)},
            initial_doc=doc,
            now=current_now,
        )
        if cleaned is not None and cleaned[1] > 0:
            parties_updated += 1
            members_deleted += cleaned[1]

    return DeleteExpiredMembersResult(parties_updated=parties_updated, members_deleted=members_deleted)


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
    current_now = _resolve_now(now=now)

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
        .find({"server_id": server_id_str}, projection=_PARTY_LIST_PROJECTION)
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


async def _fetch_party_members_slice_doc(
    *,
    db: AsyncIOMotorDatabase,
    party_oid: ObjectId,
    server_id: str,
    skip: int,
    limit: int,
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
                "host_id": 1,
                "members": {"$slice": ["$members", skip, limit]},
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


def _build_members_page_from_party(
    *,
    party: Party,
    page: int,
    page_size: int,
) -> PartyMembersPage:
    total_count = len(party.members)
    if total_count <= 0:
        return PartyMembersPage(
            party_id=party.id,
            server_id=party.server_id,
            name=party.name,
            alias=party.alias,
            category=party.category,
            access=party.access,
            description=party.description,
            host_id=party.host_id,
            members=(),
            page=0,
            page_size=page_size,
            total_count=0,
            total_pages=1,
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
        host_id=party.host_id,
        members=tuple(party.members[start : start + page_size]),
        page=clamped_page,
        page_size=page_size,
        total_count=total_count,
        total_pages=total_pages,
    )


def _build_members_page_from_doc(
    *,
    doc: Mapping[str, Any],
    party_oid: ObjectId,
    members: tuple[PartyMember, ...],
    page: int,
    page_size: int,
    total_count: int,
    total_pages: int,
) -> PartyMembersPage:
    raw_id = doc.get("_id")
    raw_host = doc.get("host_id")
    return PartyMembersPage(
        party_id=raw_id if isinstance(raw_id, ObjectId) else party_oid,
        server_id=str(doc["server_id"]),
        name=str(doc["name"]),
        alias=str(doc["alias"]),
        category=validate_party_category(doc["category"]),
        access=validate_party_access(doc.get("access") or PartyAccess.PUBLIC),
        description=doc.get("description"),
        host_id=str(raw_host) if raw_host is not None else None,
        members=members,
        page=page,
        page_size=page_size,
        total_count=total_count,
        total_pages=total_pages,
    )


async def get_party_members_page(
    *,
    db: AsyncIOMotorDatabase,
    party_id: ObjectId | str,
    server_id: str,
    page: int = 0,
    page_size: int = DEFAULT_PARTY_PAGE_SIZE,
    now: datetime | None = None,
) -> PartyMembersPage | None:
    """Loads one 25-member page using `$size` and `$slice` after deleting expired members."""
    if isinstance(page_size, bool) or page_size <= 0:
        raise ValueError("page_size must be positive")
    party_oid = _normalize_party_object_id(party_id)
    server_id_str = normalize_discord_id(server_id, field_name="server_id")
    current_now = _resolve_now(now=now)
    requested_page = max(0, page)

    doc = await _fetch_party_members_slice_doc(
        db=db,
        party_oid=party_oid,
        server_id=server_id_str,
        skip=requested_page * page_size,
        limit=page_size,
        now=current_now,
    )
    if doc is None:
        return None

    if doc.get("has_expired"):
        cleaned = await _delete_expired_members_in_doc(
            db=db,
            lookup_filter={"_id": party_oid, "server_id": server_id_str},
            now=current_now,
        )
        if cleaned is None:
            return None
        return _build_members_page_from_party(party=cleaned[0], page=page, page_size=page_size)

    total_count = int(doc.get("total_members", 0))
    if total_count <= 0:
        return _build_members_page_from_doc(
            doc=doc,
            party_oid=party_oid,
            members=(),
            page=0,
            page_size=page_size,
            total_count=0,
            total_pages=1,
        )

    total_pages = math.ceil(total_count / page_size)
    clamped_page = max(0, min(page, total_pages - 1))
    if clamped_page != requested_page:
        doc = await _fetch_party_members_slice_doc(
            db=db,
            party_oid=party_oid,
            server_id=server_id_str,
            skip=clamped_page * page_size,
            limit=page_size,
            now=current_now,
        )
        if doc is None:
            return None
        if doc.get("has_expired"):
            cleaned = await _delete_expired_members_in_doc(
                db=db,
                lookup_filter={"_id": party_oid, "server_id": server_id_str},
                now=current_now,
            )
            if cleaned is None:
                return None
            return _build_members_page_from_party(party=cleaned[0], page=page, page_size=page_size)
        total_count = int(doc.get("total_members", total_count))
        if total_count <= 0:
            return _build_members_page_from_doc(
                doc=doc,
                party_oid=party_oid,
                members=(),
                page=0,
                page_size=page_size,
                total_count=0,
                total_pages=1,
            )
        total_pages = math.ceil(total_count / page_size)
        clamped_page = max(0, min(clamped_page, total_pages - 1))

    members = tuple(PartyMember.from_dict(member_doc) for member_doc in doc.get("members", ()))
    return _build_members_page_from_doc(
        doc=doc,
        party_oid=party_oid,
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
    now: datetime | None = None,
) -> list[PartyListEntry]:
    """Queries up to 25 matching server parties sorted by `alias` ascending for slash autocomplete."""
    if isinstance(limit, bool) or limit <= 0:
        raise ValueError("limit must be positive")
    if scope not in {"all", "member", "host"}:
        raise ValueError(f"Unsupported autocomplete scope {scope!r}")

    server_id_str = normalize_discord_id(server_id, field_name="server_id")
    current_now = _resolve_now(now=now)
    query: dict[str, Any] = {"server_id": server_id_str}

    normalized_prefix = prefix.strip().lower()
    if normalized_prefix:
        if not _ALIAS_PREFIX_RE.fullmatch(normalized_prefix):
            return []
        query["alias"] = {"$regex": f"^{re.escape(normalized_prefix)}"}

    if scope in {"member", "host"}:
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
        if scope == "host":
            query["host_id"] = user_id_str

    capped_limit = min(limit, MAX_PARTY_AUTOCOMPLETE_RESULTS)
    cursor = (
        db[COLLECTION_PARTIES]
        .find(query, projection=_PARTY_LIST_PROJECTION)
        .sort("alias", pymongo.ASCENDING)
        .limit(capped_limit)
    )
    results: list[PartyListEntry] = []
    async for doc in cursor:
        results.append(_doc_to_party_list_entry(doc=doc, now=current_now))
    return results
