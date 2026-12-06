from collections.abc import Iterable
from datetime import datetime
from typing import Any

from bson import ObjectId
from motor.motor_asyncio import AsyncIOMotorDatabase

from db.constants import COLLECTION_PARTIES, PARTY_MAX_LEADERS, PARTY_MAX_MEMBERS, PartyMembershipType
from db.errors import DuplicateRecordError, PartyCapacityError, PartyLeaderCapacityError
from db.models import Party, PartyMember
from db.parties.common import (
    CasContext,
    CasPlan,
    build_expired_party_members,
    delete_expired_members_in_doc,
    filter_active_leader_ids,
    normalize_party_object_id,
    resolve_now,
    run_party_cas,
)
from db.parties.types import (
    UNSET,
    AddPartyMembersResult,
    DeleteExpiredMembersResult,
    DeletePartyMemberResult,
    DemotePartyLeadersResult,
    ExpiredPartyMembers,
    PromotePartyLeadersResult,
    UnsetType,
    UpdatePartyMemberResult,
)
from db.validators import (
    ensure_utc_datetime,
    normalize_discord_id,
    normalize_discord_ids,
    validate_party_bio,
    validate_party_membership_type,
)
from utils.lock import KeyedAsyncLock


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
    """Atomically creates a member entry on a party (preserving existing leaders), deleting expired members first.

    Raises `DuplicateRecordError` when `user_id` is already an active member, or
    `PartyCapacityError` when the party already has `PARTY_MAX_MEMBERS` active members.
    """
    party_oid = normalize_party_object_id(party_id)
    server_id_str = normalize_discord_id(server_id, field_name="server_id")
    user_id_str = normalize_discord_id(user_id, field_name="user_id")
    validated_type = validate_party_membership_type(membership_type)
    validated_bio = validate_party_bio(bio)

    if validated_type == PartyMembershipType.PERMANENT and expires_at is not None:
        raise ValueError("Permanent party members cannot have expires_at")
    if validated_type == PartyMembershipType.TEMPORARY and expires_at is None:
        raise ValueError("Temporary party members must have expires_at")

    normalized_expires_at = None if expires_at is None else ensure_utc_datetime(expires_at)
    if normalized_expires_at is not None and normalized_expires_at <= resolve_now(now=now):
        raise ValueError("expires_at must be in the future")

    def _transform(ctx: CasContext) -> CasPlan[Party]:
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
        next_leader_ids = filter_active_leader_ids(
            leader_ids=ctx.party.leader_ids,
            active_members=next_members,
        )
        return CasPlan(
            set_fields={
                "members": [member.to_dict() for member in next_members],
                "leader_ids": next_leader_ids,
                "updated_at": ctx.now,
            },
            build_result=lambda updated: updated,
        )

    return await run_party_cas(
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
    party_oid = normalize_party_object_id(party_id)
    server_id_str = normalize_discord_id(server_id, field_name="server_id")
    deduped_ids = normalize_discord_ids(user_ids, field_name="user_id", param_name="user_ids")
    if not deduped_ids:
        raise ValueError("user_ids must contain at least one user ID")

    def _transform(ctx: CasContext) -> CasPlan[AddPartyMembersResult]:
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
            return CasPlan(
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
        next_leader_ids = filter_active_leader_ids(
            leader_ids=ctx.party.leader_ids,
            active_members=next_members,
        )
        return CasPlan(
            set_fields={
                "members": [member.to_dict() for member in next_members],
                "leader_ids": next_leader_ids,
                "updated_at": ctx.now,
            },
            build_result=lambda updated: AddPartyMembersResult(
                party=updated,
                added_user_ids=tuple(added_ids),
                skipped_user_ids=tuple(skipped_ids),
            ),
        )

    return await run_party_cas(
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
    """Atomically deletes `user_id` from a party and removes them from `leader_ids` if present."""
    party_oid = normalize_party_object_id(party_id)
    server_id_str = normalize_discord_id(server_id, field_name="server_id")
    user_id_str = normalize_discord_id(user_id, field_name="user_id")

    def _transform(ctx: CasContext) -> CasPlan[DeletePartyMemberResult]:
        remaining = [member for member in ctx.active_members if member.user_id != user_id_str]
        deleted = len(remaining) != len(ctx.active_members)
        was_leader = deleted and user_id_str in ctx.party.leader_ids
        if not deleted and ctx.expired_count == 0:
            return CasPlan(
                set_fields=None,
                build_result=lambda p: DeletePartyMemberResult(
                    party=p,
                    deleted=False,
                    was_leader=False,
                    became_leaderless=False,
                ),
            )

        next_leader_ids = filter_active_leader_ids(
            leader_ids=ctx.party.leader_ids,
            active_members=remaining,
        )
        became_leaderless = bool(ctx.party.leader_ids) and len(next_leader_ids) == 0
        return CasPlan(
            set_fields={
                "members": [member.to_dict() for member in remaining],
                "leader_ids": next_leader_ids,
                "updated_at": ctx.now,
            },
            build_result=lambda updated: DeletePartyMemberResult(
                party=updated,
                deleted=deleted,
                was_leader=was_leader,
                became_leaderless=became_leaderless,
            ),
        )

    return await run_party_cas(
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
    bio: str | UnsetType | None = UNSET,
    upgrade_to_permanent: bool = False,
    now: datetime | None = None,
) -> UpdatePartyMemberResult | None:
    """Atomically updates a member's bio and/or upgrades `temporary` -> `permanent`."""
    party_oid = normalize_party_object_id(party_id)
    server_id_str = normalize_discord_id(server_id, field_name="server_id")
    user_id_str = normalize_discord_id(user_id, field_name="user_id")
    validated_bio = validate_party_bio(bio) if not isinstance(bio, UnsetType) else UNSET

    def _transform(ctx: CasContext) -> CasPlan[UpdatePartyMemberResult]:
        target_index = next(
            (idx for idx, member in enumerate(ctx.active_members) if member.user_id == user_id_str),
            None,
        )
        if target_index is None:
            if ctx.expired_count == 0:
                return CasPlan(
                    set_fields=None,
                    build_result=lambda p: UpdatePartyMemberResult(party=p, found=False, upgraded=False),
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
                build_result=lambda updated: UpdatePartyMemberResult(party=updated, found=False, upgraded=False),
            )

        existing = ctx.active_members[target_index]
        did_upgrade = upgrade_to_permanent and existing.membership_type == PartyMembershipType.TEMPORARY
        next_type = PartyMembershipType.PERMANENT if upgrade_to_permanent else existing.membership_type
        next_expires_at = None if upgrade_to_permanent else existing.expires_at
        next_bio = existing.bio if isinstance(validated_bio, UnsetType) else validated_bio
        bio_changed = next_bio != existing.bio

        if not did_upgrade and not bio_changed and ctx.expired_count == 0:
            return CasPlan(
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
        next_leader_ids = filter_active_leader_ids(
            leader_ids=ctx.party.leader_ids,
            active_members=next_members,
        )
        return CasPlan(
            set_fields={
                "members": [member.to_dict() for member in next_members],
                "leader_ids": next_leader_ids,
                "updated_at": ctx.now,
            },
            build_result=lambda updated: UpdatePartyMemberResult(
                party=updated,
                found=True,
                upgraded=did_upgrade,
            ),
        )

    return await run_party_cas(
        db=db,
        lookup_filter={"_id": party_oid, "server_id": server_id_str},
        transform=_transform,
        now=now,
    )


async def promote_party_leaders(
    *,
    db: AsyncIOMotorDatabase,
    party_id: ObjectId | str,
    server_id: str,
    user_ids: Iterable[str],
    now: datetime | None = None,
) -> PromotePartyLeadersResult | None:
    """Atomically promotes one or more permanent active party members to party leader."""
    party_oid = normalize_party_object_id(party_id)
    server_id_str = normalize_discord_id(server_id, field_name="server_id")
    deduped_ids = normalize_discord_ids(user_ids, field_name="user_id", param_name="user_ids")
    if not deduped_ids:
        raise ValueError("user_ids must contain at least one user ID")

    def _transform(ctx: CasContext) -> CasPlan[PromotePartyLeadersResult]:
        active_by_id = {member.user_id: member for member in ctx.active_members}
        active_leader_ids = filter_active_leader_ids(
            leader_ids=ctx.party.leader_ids,
            active_members=ctx.active_members,
        )
        active_leader_set = set(active_leader_ids)

        not_member_ids = [uid for uid in deduped_ids if uid not in active_by_id]
        temp_member_ids = [
            uid
            for uid in deduped_ids
            if uid in active_by_id and active_by_id[uid].membership_type == PartyMembershipType.TEMPORARY
        ]
        already_leader_ids = [uid for uid in deduped_ids if uid in active_leader_set]
        promoted_ids = [
            uid
            for uid in deduped_ids
            if uid in active_by_id
            and active_by_id[uid].membership_type == PartyMembershipType.PERMANENT
            and uid not in active_leader_set
        ]

        if not_member_ids or temp_member_ids:
            if ctx.expired_count == 0:
                return CasPlan(
                    set_fields=None,
                    build_result=lambda p: PromotePartyLeadersResult(
                        party=p,
                        promoted_user_ids=(),
                        already_leader_user_ids=tuple(already_leader_ids),
                        not_member_user_ids=tuple(not_member_ids),
                        temporary_member_user_ids=tuple(temp_member_ids),
                    ),
                )
            return CasPlan(
                set_fields={
                    "members": [member.to_dict() for member in ctx.active_members],
                    "leader_ids": active_leader_ids,
                    "updated_at": ctx.now,
                },
                build_result=lambda updated: PromotePartyLeadersResult(
                    party=updated,
                    promoted_user_ids=(),
                    already_leader_user_ids=tuple(already_leader_ids),
                    not_member_user_ids=tuple(not_member_ids),
                    temporary_member_user_ids=tuple(temp_member_ids),
                ),
            )

        if promoted_ids and len(active_leader_ids) + len(promoted_ids) > PARTY_MAX_LEADERS:
            raise PartyLeaderCapacityError(
                max_leaders=PARTY_MAX_LEADERS,
                current_count=len(active_leader_ids),
                requested_count=len(promoted_ids),
            )

        if not promoted_ids and ctx.expired_count == 0:
            return CasPlan(
                set_fields=None,
                build_result=lambda p: PromotePartyLeadersResult(
                    party=p,
                    promoted_user_ids=(),
                    already_leader_user_ids=tuple(already_leader_ids),
                    not_member_user_ids=(),
                    temporary_member_user_ids=(),
                ),
            )

        next_leader_ids = [*active_leader_ids, *promoted_ids]
        return CasPlan(
            set_fields={
                "members": [member.to_dict() for member in ctx.active_members],
                "leader_ids": next_leader_ids,
                "updated_at": ctx.now,
            },
            build_result=lambda updated: PromotePartyLeadersResult(
                party=updated,
                promoted_user_ids=tuple(promoted_ids),
                already_leader_user_ids=tuple(already_leader_ids),
                not_member_user_ids=(),
                temporary_member_user_ids=(),
            ),
        )

    return await run_party_cas(
        db=db,
        lookup_filter={"_id": party_oid, "server_id": server_id_str},
        transform=_transform,
        now=now,
    )


async def demote_party_leaders(
    *,
    db: AsyncIOMotorDatabase,
    party_id: ObjectId | str,
    server_id: str,
    user_ids: Iterable[str],
    now: datetime | None = None,
) -> DemotePartyLeadersResult | None:
    """Atomically demotes one or more party leaders back to regular members."""
    party_oid = normalize_party_object_id(party_id)
    server_id_str = normalize_discord_id(server_id, field_name="server_id")
    deduped_ids = normalize_discord_ids(user_ids, field_name="user_id", param_name="user_ids")
    if not deduped_ids:
        raise ValueError("user_ids must contain at least one user ID")

    def _transform(ctx: CasContext) -> CasPlan[DemotePartyLeadersResult]:
        active_id_set = {member.user_id for member in ctx.active_members}
        active_leader_ids = filter_active_leader_ids(
            leader_ids=ctx.party.leader_ids,
            active_members=ctx.active_members,
        )
        active_leader_set = set(active_leader_ids)

        not_member_ids = [uid for uid in deduped_ids if uid not in active_id_set]
        demoted_ids = [uid for uid in deduped_ids if uid in active_id_set and uid in active_leader_set]
        not_leader_ids = [uid for uid in deduped_ids if uid in active_id_set and uid not in active_leader_set]

        if not_member_ids:
            if ctx.expired_count == 0:
                return CasPlan(
                    set_fields=None,
                    build_result=lambda p: DemotePartyLeadersResult(
                        party=p,
                        demoted_user_ids=(),
                        not_leader_user_ids=tuple(not_leader_ids),
                        not_member_user_ids=tuple(not_member_ids),
                        became_leaderless=False,
                    ),
                )
            return CasPlan(
                set_fields={
                    "members": [member.to_dict() for member in ctx.active_members],
                    "leader_ids": active_leader_ids,
                    "updated_at": ctx.now,
                },
                build_result=lambda updated: DemotePartyLeadersResult(
                    party=updated,
                    demoted_user_ids=(),
                    not_leader_user_ids=tuple(not_leader_ids),
                    not_member_user_ids=tuple(not_member_ids),
                    became_leaderless=False,
                ),
            )

        if not demoted_ids and ctx.expired_count == 0:
            return CasPlan(
                set_fields=None,
                build_result=lambda p: DemotePartyLeadersResult(
                    party=p,
                    demoted_user_ids=(),
                    not_leader_user_ids=tuple(not_leader_ids),
                    not_member_user_ids=(),
                    became_leaderless=False,
                ),
            )

        demoted_set = set(demoted_ids)
        next_leader_ids = [uid for uid in active_leader_ids if uid not in demoted_set]
        became_leaderless = bool(ctx.party.leader_ids) and len(next_leader_ids) == 0
        return CasPlan(
            set_fields={
                "members": [member.to_dict() for member in ctx.active_members],
                "leader_ids": next_leader_ids,
                "updated_at": ctx.now,
            },
            build_result=lambda updated: DemotePartyLeadersResult(
                party=updated,
                demoted_user_ids=tuple(demoted_ids),
                not_leader_user_ids=tuple(not_leader_ids),
                not_member_user_ids=(),
                became_leaderless=became_leaderless,
            ),
        )

    return await run_party_cas(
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
    party_locks: KeyedAsyncLock[tuple[str, str]] | None = None,
    expired_out: list[ExpiredPartyMembers] | None = None,
) -> Party | None:
    """Deletes expired temporary members for a single party while preserving active leaders."""
    party_oid = normalize_party_object_id(party_id)
    server_id_str = normalize_discord_id(server_id, field_name="server_id")
    lookup_filter = {"_id": party_oid, "server_id": server_id_str}
    if party_locks is None:
        cleaned = await delete_expired_members_in_doc(
            db=db,
            lookup_filter=lookup_filter,
            now=now,
        )
    else:
        async with party_locks.acquire((server_id_str, str(party_oid))):
            cleaned = await delete_expired_members_in_doc(
                db=db,
                lookup_filter=lookup_filter,
                now=resolve_now(now=now),
            )
    if cleaned is None:
        return None
    if cleaned.expired_count > 0 and expired_out is not None:
        expired_out.append(build_expired_party_members(party=cleaned.party, expired_user_ids=cleaned.expired_user_ids))
    return cleaned.party


async def delete_expired_members(
    *,
    db: AsyncIOMotorDatabase,
    now: datetime | None = None,
    party_locks: KeyedAsyncLock[tuple[str, str]] | None = None,
) -> DeleteExpiredMembersResult:
    """Deletes expired temporary members across all parties with `expires_at <= now`."""
    current_now = resolve_now(now=now)
    query: dict[str, Any] = {
        "members.expires_at": {
            "$type": "date",
            "$lte": current_now,
        }
    }
    parties_updated = 0
    members_deleted = 0
    expired_entries: list[ExpiredPartyMembers] = []

    if party_locks is None:
        cursor = db[COLLECTION_PARTIES].find(query)
        async for doc in cursor:
            party_id = doc.get("_id")
            server_id = doc.get("server_id")
            if party_id is None or server_id is None:
                continue
            cleaned = await delete_expired_members_in_doc(
                db=db,
                lookup_filter={"_id": party_id, "server_id": str(server_id)},
                initial_doc=doc,
                now=current_now,
            )
            if cleaned is not None and cleaned.expired_count > 0:
                parties_updated += 1
                members_deleted += cleaned.expired_count
                expired_entries.append(
                    build_expired_party_members(party=cleaned.party, expired_user_ids=cleaned.expired_user_ids)
                )
        return DeleteExpiredMembersResult(
            parties_updated=parties_updated,
            members_deleted=members_deleted,
            expired_by_party=tuple(expired_entries),
        )

    cursor = db[COLLECTION_PARTIES].find(query, projection={"_id": 1, "server_id": 1})
    targets: list[tuple[Any, str]] = []
    async for doc in cursor:
        party_id = doc.get("_id")
        server_id = doc.get("server_id")
        if party_id is None or server_id is None:
            continue
        targets.append((party_id, str(server_id)))

    for party_id, server_id_str in targets:
        async with party_locks.acquire((server_id_str, str(party_id))):
            cleaned = await delete_expired_members_in_doc(
                db=db,
                lookup_filter={"_id": party_id, "server_id": server_id_str},
                initial_doc=None,
                now=resolve_now(now=now),
            )
        if cleaned is not None and cleaned.expired_count > 0:
            parties_updated += 1
            members_deleted += cleaned.expired_count
            expired_entries.append(
                build_expired_party_members(party=cleaned.party, expired_user_ids=cleaned.expired_user_ids)
            )

    return DeleteExpiredMembersResult(
        parties_updated=parties_updated,
        members_deleted=members_deleted,
        expired_by_party=tuple(expired_entries),
    )
