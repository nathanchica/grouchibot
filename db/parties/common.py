from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from bson import ObjectId
from motor.motor_asyncio import AsyncIOMotorDatabase
from pymongo import ReturnDocument

from db.constants import COLLECTION_PARTIES, PartyMembershipType
from db.models import Party, PartyMember
from db.parties.types import DEFAULT_CAS_MAX_ATTEMPTS, ExpiredPartyMembers
from db.validators import ensure_utc_datetime


@dataclass(frozen=True, slots=True)
class CasContext:
    """Pre-update party state passed to a compare-and-swap transform callback."""

    party: Party
    active_members: list[PartyMember]
    expired_count: int
    now: datetime
    expired_user_ids: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class PruneExpiredPartyDocResult:
    """Updated party and pruned expired member IDs returned by `delete_expired_members_in_doc`."""

    party: Party
    expired_user_ids: tuple[str, ...]

    @property
    def expired_count(self) -> int:
        """Number of expired members deleted from the party."""
        return len(self.expired_user_ids)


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


def build_expired_party_members(
    *,
    party: Party,
    expired_user_ids: Sequence[str],
) -> ExpiredPartyMembers:
    """Builds an `ExpiredPartyMembers` record from a cleaned party and its pruned user IDs."""
    return ExpiredPartyMembers(
        server_id=party.server_id,
        party_id=party.id,
        alias=party.alias,
        role_id=party.role_id,
        user_ids=tuple(expired_user_ids),
    )


def partition_party_members(
    *,
    members: Sequence[PartyMember],
    now: datetime,
) -> tuple[list[PartyMember], tuple[str, ...]]:
    """Splits `members` into `(active_members, expired_user_ids)` at `now`."""
    active_members: list[PartyMember] = []
    expired_user_ids: list[str] = []
    for member in members:
        if member.expires_at is not None and member.expires_at <= now:
            expired_user_ids.append(member.user_id)
        else:
            active_members.append(member)
    return active_members, tuple(expired_user_ids)


def filter_active_leader_ids(
    *,
    leader_ids: Sequence[str],
    active_members: Sequence[PartyMember],
) -> list[str]:
    """Retains leader IDs that correspond to active permanent members, preserving order."""
    permanent_ids = {
        member.user_id for member in active_members if member.membership_type == PartyMembershipType.PERMANENT
    }
    seen: set[str] = set()
    filtered: list[str] = []
    for leader_id in leader_ids:
        if leader_id in permanent_ids and leader_id not in seen:
            seen.add(leader_id)
            filtered.append(leader_id)
    return filtered


def build_party_cas_filter(*, lookup_filter: Mapping[str, Any], doc: Mapping[str, Any]) -> dict[str, Any]:
    """Builds a compare-and-swap filter matching the snapshot fields of `doc`."""
    return {
        **lookup_filter,
        "name": doc.get("name"),
        "alias": doc.get("alias"),
        "category": doc.get("category"),
        "access": doc.get("access"),
        "description": doc.get("description"),
        "role_id": doc.get("role_id"),
        "leader_ids": doc.get("leader_ids", []),
        "members": doc.get("members", []),
        "updated_at": doc.get("updated_at"),
    }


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
        active_members, expired_user_ids = partition_party_members(members=party.members, now=current_now)
        expired_count = len(expired_user_ids)
        plan = transform(
            CasContext(
                party=party,
                active_members=active_members,
                expired_count=expired_count,
                now=current_now,
                expired_user_ids=expired_user_ids,
            )
        )
        if plan.set_fields is None:
            return plan.build_result(party)

        cas_filter = build_party_cas_filter(lookup_filter=lookup_filter, doc=doc)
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
) -> PruneExpiredPartyDocResult | None:
    """Deletes expired temporary members via CAS while preserving active permanent leaders."""

    def _transform(ctx: CasContext) -> CasPlan[PruneExpiredPartyDocResult]:
        if ctx.expired_count == 0:
            return CasPlan(
                set_fields=None,
                build_result=lambda p: PruneExpiredPartyDocResult(party=p, expired_user_ids=()),
            )
        next_leader_ids = filter_active_leader_ids(
            leader_ids=ctx.party.leader_ids,
            active_members=ctx.active_members,
        )
        return CasPlan(
            set_fields={
                "members": [member.to_dict() for member in ctx.active_members],
                "leader_ids": next_leader_ids,
                "updated_at": ctx.now,
            },
            build_result=lambda updated: PruneExpiredPartyDocResult(
                party=updated,
                expired_user_ids=ctx.expired_user_ids,
            ),
        )

    return await run_party_cas(
        db=db,
        lookup_filter=lookup_filter,
        transform=_transform,
        initial_doc=initial_doc,
        now=now,
    )
