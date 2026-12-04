from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from bson import ObjectId
from motor.motor_asyncio import AsyncIOMotorDatabase
from pymongo import ReturnDocument

from db.constants import COLLECTION_PARTIES, PartyMembershipType
from db.models import Party, PartyMember
from db.parties.types import DEFAULT_CAS_MAX_ATTEMPTS
from db.validators import ensure_utc_datetime


@dataclass(frozen=True, slots=True)
class CasContext:
    """Pre-update party state passed to a compare-and-swap transform callback."""

    party: Party
    active_members: list[PartyMember]
    expired_count: int
    now: datetime


@dataclass(frozen=True, slots=True)
class CasPlan[T]:
    """Fields to `$set` (or None for a no-op read) and result builder for a CAS step."""

    set_fields: dict[str, Any] | None
    build_result: Callable[[Party], T]


def resolve_now(*, now: datetime | None = None) -> datetime:
    """Returns UTC `now` (truncating newly sampled timestamps to MongoDB millisecond precision)."""
    if now is not None:
        return ensure_utc_datetime(now)
    current = datetime.now(UTC)
    return current.replace(microsecond=(current.microsecond // 1000) * 1000)


def normalize_party_object_id(party_id: ObjectId | str) -> ObjectId:
    """Validates and normalizes a party ID to a BSON ObjectId."""
    if isinstance(party_id, ObjectId):
        return party_id
    if isinstance(party_id, str):
        normalized = party_id.strip()
        if ObjectId.is_valid(normalized):
            return ObjectId(normalized)
    raise ValueError(f"party_id must be a valid ObjectId, got {party_id!r}")


def filter_active_members(*, members: Sequence[PartyMember], now: datetime) -> list[PartyMember]:
    """Returns members whose expiration timestamp is None or strictly after `now`."""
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


async def run_party_cas[T](
    *,
    db: AsyncIOMotorDatabase,
    lookup_filter: Mapping[str, Any],
    transform: Callable[[CasContext], CasPlan[T]],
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
        current_now = resolve_now(now=now)
        active_members = filter_active_members(members=party.members, now=current_now)
        expired_count = len(party.members) - len(active_members)
        plan = transform(
            CasContext(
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


async def delete_expired_members_in_doc(
    *,
    db: AsyncIOMotorDatabase,
    lookup_filter: Mapping[str, Any],
    initial_doc: Mapping[str, Any] | None = None,
    now: datetime | None = None,
) -> tuple[Party, int] | None:
    """Deletes expired temporary members and reassigns host via CAS if needed."""

    def _transform(ctx: CasContext) -> CasPlan[tuple[Party, int]]:
        if ctx.expired_count == 0:
            return CasPlan(set_fields=None, build_result=lambda p: (p, 0))
        next_host_id = select_next_host(members=ctx.active_members, current_host_id=ctx.party.host_id)
        return CasPlan(
            set_fields={
                "members": [member.to_dict() for member in ctx.active_members],
                "host_id": next_host_id,
                "updated_at": ctx.now,
            },
            build_result=lambda updated: (updated, ctx.expired_count),
        )

    return await run_party_cas(
        db=db,
        lookup_filter=lookup_filter,
        transform=_transform,
        initial_doc=initial_doc,
        now=now,
    )
