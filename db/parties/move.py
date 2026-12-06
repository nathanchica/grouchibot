from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from bson import ObjectId
from motor.motor_asyncio import AsyncIOMotorDatabase
from pymongo import ReturnDocument

from db.constants import COLLECTION_PARTIES, PARTY_MAX_MEMBERS, PartyMembershipType
from db.errors import PartyCapacityError
from db.models import Party, PartyMember
from db.parties.common import (
    build_expired_party_members,
    build_party_cas_filter,
    filter_active_leader_ids,
    normalize_party_object_id,
    partition_party_members,
    resolve_now,
)
from db.parties.types import DEFAULT_CAS_MAX_ATTEMPTS, ExpiredPartyMembers, MovePartyMemberResult
from db.validators import normalize_discord_id


class _MoveCasConflictError(Exception):
    """Raised internally when a transactional CAS write misses due to concurrent modification."""


@dataclass(frozen=True, slots=True)
class _SourceMovePlan:
    removed: bool
    was_leader: bool
    became_leaderless: bool
    expired_ids: tuple[str, ...]
    set_fields: dict[str, Any] | None


@dataclass(frozen=True, slots=True)
class _DestinationMovePlan:
    added: bool
    expired_ids: tuple[str, ...]
    set_fields: dict[str, Any] | None


def _build_membership_set_fields(
    *,
    members: Sequence[PartyMember],
    leader_ids: list[str],
    now: datetime,
) -> dict[str, Any]:
    return {
        "members": [member.to_dict() for member in members],
        "leader_ids": leader_ids,
        "updated_at": now,
    }


def _plan_source_move(*, party: Party, user_id: str, now: datetime) -> _SourceMovePlan:
    active, expired_ids = partition_party_members(members=party.members, now=now)
    remaining = [member for member in active if member.user_id != user_id]
    removed = len(remaining) != len(active)
    was_leader = removed and user_id in party.leader_ids
    next_leaders = filter_active_leader_ids(leader_ids=party.leader_ids, active_members=remaining)
    became_leaderless = removed and bool(party.leader_ids) and len(next_leaders) == 0
    set_fields = (
        _build_membership_set_fields(members=remaining, leader_ids=next_leaders, now=now)
        if removed or expired_ids
        else None
    )
    return _SourceMovePlan(
        removed=removed,
        was_leader=was_leader,
        became_leaderless=became_leaderless,
        expired_ids=expired_ids,
        set_fields=set_fields,
    )


def _plan_destination_move(*, party: Party, user_id: str, now: datetime) -> _DestinationMovePlan:
    active, expired_ids = partition_party_members(members=party.members, now=now)
    already_member = any(member.user_id == user_id for member in active)
    added = not already_member
    if added:
        if len(active) >= PARTY_MAX_MEMBERS:
            raise PartyCapacityError(
                max_members=PARTY_MAX_MEMBERS,
                current_count=len(active),
                requested_count=1,
            )
        next_members = [
            *active,
            PartyMember(
                user_id=user_id,
                membership_type=PartyMembershipType.PERMANENT,
                bio=None,
                joined_at=now,
                expires_at=None,
            ),
        ]
    else:
        next_members = active

    next_leaders = filter_active_leader_ids(leader_ids=party.leader_ids, active_members=next_members)
    set_fields = (
        _build_membership_set_fields(members=next_members, leader_ids=next_leaders, now=now)
        if added or expired_ids
        else None
    )
    return _DestinationMovePlan(added=added, expired_ids=expired_ids, set_fields=set_fields)


async def _apply_transactional_party_writes(
    *,
    db: AsyncIOMotorDatabase,
    session: Any,
    server_id: str,
    writes: Sequence[tuple[ObjectId, Mapping[str, Any], dict[str, Any]]],
) -> dict[ObjectId, Party]:
    updated_by_id: dict[ObjectId, Party] = {}
    for party_oid, snapshot_doc, set_fields in sorted(writes, key=lambda item: str(item[0])):
        cas_filter = build_party_cas_filter(
            lookup_filter={"_id": party_oid, "server_id": server_id},
            doc=snapshot_doc,
        )
        updated_doc = await db[COLLECTION_PARTIES].find_one_and_update(
            cas_filter,
            {"$set": set_fields},
            return_document=ReturnDocument.AFTER,
            session=session,
        )
        if updated_doc is None:
            raise _MoveCasConflictError()
        updated_by_id[party_oid] = Party.from_dict(updated_doc)
    return updated_by_id


async def move_party_member(
    *,
    db: AsyncIOMotorDatabase,
    from_party_id: ObjectId | str,
    to_party_id: ObjectId | str,
    server_id: str,
    user_id: str,
    now: datetime | None = None,
    max_attempts: int = DEFAULT_CAS_MAX_ATTEMPTS,
) -> MovePartyMemberResult | None:
    """Atomically moves `user_id` from `from_party_id` to `to_party_id` inside a MongoDB ACID transaction."""
    if isinstance(max_attempts, bool) or max_attempts <= 0:
        raise ValueError("max_attempts must be positive")
    from_oid = normalize_party_object_id(from_party_id)
    to_oid = normalize_party_object_id(to_party_id)
    server_id_str = normalize_discord_id(server_id, field_name="server_id")
    user_id_str = normalize_discord_id(user_id, field_name="user_id")
    if from_oid == to_oid:
        raise ValueError("from_party_id and to_party_id must be different")

    async def _execute_move(session: Any) -> MovePartyMemberResult | None:
        current_now = resolve_now(now=now)
        from_doc = await db[COLLECTION_PARTIES].find_one({"_id": from_oid, "server_id": server_id_str}, session=session)
        if from_doc is None:
            return None
        to_doc = await db[COLLECTION_PARTIES].find_one({"_id": to_oid, "server_id": server_id_str}, session=session)
        if to_doc is None:
            return None

        from_party = Party.from_dict(from_doc)
        to_party = Party.from_dict(to_doc)
        source_plan = _plan_source_move(party=from_party, user_id=user_id_str, now=current_now)
        dest_plan = _plan_destination_move(party=to_party, user_id=user_id_str, now=current_now)

        writes: list[tuple[ObjectId, Mapping[str, Any], dict[str, Any]]] = []
        if source_plan.set_fields is not None:
            writes.append((from_oid, from_doc, source_plan.set_fields))
        if dest_plan.set_fields is not None:
            writes.append((to_oid, to_doc, dest_plan.set_fields))

        updated_by_id = await _apply_transactional_party_writes(
            db=db,
            session=session,
            server_id=server_id_str,
            writes=writes,
        )
        updated_from = updated_by_id.get(from_oid, from_party)
        updated_to = updated_by_id.get(to_oid, to_party)

        expired_entries: list[ExpiredPartyMembers] = []
        if source_plan.expired_ids:
            expired_entries.append(
                build_expired_party_members(party=updated_from, expired_user_ids=source_plan.expired_ids)
            )
        to_expired_to_report = tuple(
            uid for uid in dest_plan.expired_ids if not (dest_plan.added and uid == user_id_str)
        )
        if to_expired_to_report:
            expired_entries.append(build_expired_party_members(party=updated_to, expired_user_ids=to_expired_to_report))

        return MovePartyMemberResult(
            from_party=updated_from,
            to_party=updated_to,
            removed_from_source=source_plan.removed,
            added_to_destination=dest_plan.added,
            was_source_leader=source_plan.was_leader,
            source_became_leaderless=source_plan.became_leaderless,
            expired_entries=tuple(expired_entries),
        )

    async with await db.client.start_session() as session:
        for _ in range(max_attempts):
            try:
                return await session.with_transaction(_execute_move)
            except _MoveCasConflictError:
                continue

    raise RuntimeError("Failed to move party member due to concurrent modifications")
