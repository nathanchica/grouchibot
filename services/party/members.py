import logging
from collections.abc import Sequence
from datetime import datetime

import discord
from bson import ObjectId
from motor.motor_asyncio import AsyncIOMotorDatabase

from db.constants import (
    PARTY_MAX_MEMBERS,
    PartyAccess,
    PartyMembershipType,
)
from db.errors import DuplicateRecordError, PartyCapacityError, PartyLeaderCapacityError
from db.models import Party, PartyMember
from db.parties.members import (
    add_party_members,
    create_party_member,
    delete_expired_members,
    delete_party_member,
    demote_party_leaders,
    promote_party_leaders,
    update_party_member,
)
from db.parties.types import UNSET, DeleteExpiredMembersResult, UnsetType
from db.validators import validate_party_membership_type
from services.context import GuildContext, UserTarget, resolve_user_target_id
from services.party.common import (
    acquire_locked_party,
    ensure_leader_or_admin,
    is_actor_server_admin,
    load_party,
    to_party_ctx,
)
from services.party.errors import PartyError
from services.party.role_sync import (
    MemberRoleSyncSpec,
    merge_role_warnings,
    sync_party_role_for_users,
    unassign_expired_entries_reconciled,
)
from services.party.types import (
    DEFAULT_JOIN_PARTY_INPUT,
    DEFAULT_PARTY_LOCKS,
    AddPartyMembersOutcome,
    DemotePartyLeadersOutcome,
    JoinPartyInput,
    JoinPartyResult,
    LeavePartyResult,
    PartyActionContext,
    PartyJoinContext,
    PartyRef,
    PartyRoleWarningCode,
    PartySelfInfoResult,
    PromotePartyLeadersOutcome,
    RemovePartyMemberResult,
    UpdatePartySelfResult,
)
from services.party.validation import (
    compute_temp_member_expires_at,
    validate_party_bio,
    validate_party_duration,
)
from utils.lock import KeyedAsyncLock
from utils.user import is_bot_or_system_user

logger = logging.getLogger(__name__)


def _find_member(*, party: Party, user_id: str) -> PartyMember | None:
    """Returns the matching `PartyMember` from `party.members`, or None if absent."""
    return next((member for member in party.members if member.user_id == user_id), None)


async def prepare_party_join(
    *,
    ctx: GuildContext,
    actor: discord.User | discord.Member,
    party: PartyRef,
) -> PartyJoinContext:
    """Validates join eligibility (`public` or admin for `private`, non-member, capacity) before opening Join modal."""
    party_ctx = to_party_ctx(ctx=ctx)
    loaded = await load_party(ctx=party_ctx, party=party)
    actor_id_str = str(actor.id)
    if _find_member(party=loaded, user_id=actor_id_str) is not None:
        raise PartyError.already_member(alias=loaded.alias, user_id=actor_id_str)
    if loaded.access == PartyAccess.PRIVATE and not await is_actor_server_admin(ctx=party_ctx, actor=actor):
        raise PartyError.private_join(alias=loaded.alias)
    if len(loaded.members) >= PARTY_MAX_MEMBERS:
        raise PartyError.capacity_reached(
            max_members=PARTY_MAX_MEMBERS,
            current_count=len(loaded.members),
            requested_count=1,
        )
    return PartyJoinContext(party=loaded)


async def join_server_party(
    *,
    ctx: GuildContext,
    actor: discord.User | discord.Member,
    party: PartyRef,
    data: JoinPartyInput = DEFAULT_JOIN_PARTY_INPUT,
) -> JoinPartyResult:
    """Validates join parameters, adds the caller to a party, and assigns the party role if present."""
    validated_type = validate_party_membership_type(data.membership_type)
    validated_bio = validate_party_bio(bio=data.bio)
    duration = (
        validate_party_duration(raw_duration=data.raw_duration)
        if validated_type == PartyMembershipType.TEMPORARY
        else None
    )

    party_ctx = to_party_ctx(ctx=ctx)
    actor_id_str = str(actor.id)
    expired_warnings: list[PartyRoleWarningCode] = []
    async with acquire_locked_party(
        ctx=party_ctx,
        party=party,
        expired_warnings_out=expired_warnings,
    ) as (party_oid, expected_alias, loaded, locked_now):
        if _find_member(party=loaded, user_id=actor_id_str) is not None:
            raise PartyError.already_member(alias=loaded.alias, user_id=actor_id_str)
        if loaded.access == PartyAccess.PRIVATE and not await is_actor_server_admin(ctx=party_ctx, actor=actor):
            raise PartyError.private_join(alias=loaded.alias)

        expires_at = compute_temp_member_expires_at(duration=duration, now=locked_now) if duration is not None else None
        try:
            updated = await create_party_member(
                db=party_ctx.db,
                party_id=party_oid,
                server_id=party_ctx.server_id,
                user_id=actor_id_str,
                membership_type=validated_type,
                bio=validated_bio,
                expires_at=expires_at,
                now=locked_now,
            )
        except DuplicateRecordError as err:
            raise PartyError.already_member(alias=loaded.alias, user_id=actor_id_str) from err
        except PartyCapacityError as err:
            raise PartyError.capacity_reached(
                max_members=err.max_members,
                current_count=err.current_count,
                requested_count=err.requested_count,
            ) from err

        if updated is None:
            raise PartyError.not_found(alias=expected_alias, party_id=str(party_oid))

    joined_member = _find_member(party=updated, user_id=actor_id_str)
    if joined_member is None:
        raise RuntimeError(f"Joined member '{actor_id_str}' missing from updated party '{updated.alias}'")

    assign_warnings: tuple[PartyRoleWarningCode, ...] = ()
    if party_ctx.guild is not None and updated.role_id is not None:
        assign_warnings = await sync_party_role_for_users(
            ctx=party_ctx,
            spec=MemberRoleSyncSpec(
                party_id=party_oid,
                fallback_role_id=updated.role_id,
                user_ids=(actor_id_str,),
                expected_member=True,
                reason=f"Joined party '{updated.alias}'",
                members_by_id={actor_id_str: actor} if isinstance(actor, discord.Member) else None,
            ),
        )

    return JoinPartyResult(
        party=updated,
        member=joined_member,
        role_warnings=merge_role_warnings(expired_warnings, assign_warnings),
    )


async def get_party_self_info(
    *,
    ctx: GuildContext,
    actor: UserTarget,
    party: PartyRef,
) -> PartySelfInfoResult:
    """Loads caller's active membership entry for `<alias>` (after lazy expiration cleanup)."""
    party_ctx = to_party_ctx(ctx=ctx)
    loaded = await load_party(ctx=party_ctx, party=party)
    actor_id_str = str(resolve_user_target_id(target=actor))
    member = _find_member(party=loaded, user_id=actor_id_str)
    if member is None:
        raise PartyError.not_member(alias=loaded.alias, user_id=actor_id_str, action="self")
    return PartySelfInfoResult(
        party=loaded,
        member=member,
        is_leader=(actor_id_str in loaded.leader_ids),
    )


async def update_party_self_info(
    *,
    ctx: GuildContext,
    actor: UserTarget,
    party_id: ObjectId | str,
    bio: str | UnsetType | None = UNSET,
    upgrade_to_permanent: bool = False,
) -> UpdatePartySelfResult:
    """Updates caller's bio and/or upgrades `temporary` membership to `permanent`."""
    validated_bio = UNSET if isinstance(bio, UnsetType) else validate_party_bio(bio=bio)
    party_ctx = to_party_ctx(ctx=ctx)
    actor_id_str = str(resolve_user_target_id(target=actor))
    expired_warnings: list[PartyRoleWarningCode] = []

    async with acquire_locked_party(
        ctx=party_ctx,
        party=PartyRef.by_id(party_id),
        expired_warnings_out=expired_warnings,
    ) as (party_oid, _, loaded, locked_now):
        existing_member = _find_member(party=loaded, user_id=actor_id_str)
        if existing_member is None:
            raise PartyError.not_member(alias=loaded.alias, user_id=actor_id_str, action="self")

        result = await update_party_member(
            db=party_ctx.db,
            party_id=party_oid,
            server_id=party_ctx.server_id,
            user_id=actor_id_str,
            bio=validated_bio,
            upgrade_to_permanent=upgrade_to_permanent,
            now=locked_now,
        )
        if result is None:
            raise PartyError.not_found(party_id=str(party_oid))
        if not result.found:
            raise PartyError.not_member(alias=result.party.alias, user_id=actor_id_str, action="self")

    updated_member = _find_member(party=result.party, user_id=actor_id_str)
    if updated_member is None:
        raise RuntimeError(f"Updated member '{actor_id_str}' missing from party '{result.party.alias}'")
    bio_changed = updated_member.bio != existing_member.bio
    return UpdatePartySelfResult(
        party=result.party,
        member=updated_member,
        upgraded=result.upgraded,
        bio_changed=bio_changed,
        changed=result.upgraded or bio_changed,
        role_warnings=tuple(dict.fromkeys(expired_warnings)),
    )


async def leave_server_party(
    *,
    ctx: GuildContext,
    actor: UserTarget,
    party: PartyRef,
) -> LeavePartyResult:
    """Removes caller from a party, updating leader status and unassigning the party role."""
    party_ctx = to_party_ctx(ctx=ctx)
    actor_id_str = str(resolve_user_target_id(target=actor))
    expired_warnings: list[PartyRoleWarningCode] = []

    async with acquire_locked_party(
        ctx=party_ctx,
        party=party,
        expired_warnings_out=expired_warnings,
    ) as (party_oid, expected_alias, loaded, locked_now):
        if _find_member(party=loaded, user_id=actor_id_str) is None:
            raise PartyError.not_member(alias=loaded.alias, user_id=actor_id_str, action="leave")

        result = await delete_party_member(
            db=party_ctx.db,
            party_id=party_oid,
            server_id=party_ctx.server_id,
            user_id=actor_id_str,
            now=locked_now,
        )
        if result is None:
            raise PartyError.not_found(alias=expected_alias, party_id=str(party_oid))
        if not result.deleted:
            raise PartyError.not_member(alias=result.party.alias, user_id=actor_id_str, action="leave")

    unassign_warnings: tuple[PartyRoleWarningCode, ...] = ()
    if party_ctx.guild is not None and result.party.role_id is not None:
        unassign_warnings = await sync_party_role_for_users(
            ctx=party_ctx,
            spec=MemberRoleSyncSpec(
                party_id=party_oid,
                fallback_role_id=result.party.role_id,
                user_ids=(actor_id_str,),
                expected_member=False,
                reason=f"Left party '{result.party.alias}'",
                members_by_id={actor_id_str: actor} if isinstance(actor, discord.Member) else None,
            ),
        )

    return LeavePartyResult(
        party=result.party,
        was_leader=result.was_leader,
        became_leaderless=result.became_leaderless,
        became_empty=len(result.party.members) == 0,
        is_private=(result.party.access == PartyAccess.PRIVATE),
        role_warnings=merge_role_warnings(expired_warnings, unassign_warnings),
    )


def _ensure_guild_member_target(*, target: object, guild_id: int) -> int:
    """Verifies `target` is a `discord.Member` belonging to `guild_id` and returns its user ID."""
    if not isinstance(target, discord.Member):
        raw_id = getattr(target, "id", None)
        if isinstance(raw_id, int) and not isinstance(raw_id, bool):
            raise PartyError.member_not_found(user_id=raw_id)
        raise TypeError("targets must contain discord.Member instances")
    target_guild_id = getattr(getattr(target, "guild", None), "id", None)
    if isinstance(target_guild_id, int) and not isinstance(target_guild_id, bool) and target_guild_id != guild_id:
        raise PartyError.member_not_found(user_id=target.id)
    return target.id


def _resolve_guild_member_targets(
    *,
    targets: Sequence[discord.Member],
    guild_id: int,
    action: str,
) -> tuple[tuple[str, ...], dict[str, discord.Member]]:
    if not targets:
        raise ValueError("targets must contain at least one target")

    deduped_ids: list[str] = []
    targets_by_id: dict[str, discord.Member] = {}
    seen_ids: set[str] = set()
    for target in targets:
        target_id = _ensure_guild_member_target(target=target, guild_id=guild_id)
        if is_bot_or_system_user(target):
            raise PartyError.bot_target(user=target, action=action)
        target_id_str = str(target_id)
        if target_id_str not in seen_ids:
            seen_ids.add(target_id_str)
            deduped_ids.append(target_id_str)
            targets_by_id[target_id_str] = target
    return tuple(deduped_ids), targets_by_id


async def add_members_to_party(
    *,
    ctx: GuildContext,
    actor: discord.User | discord.Member,
    party: PartyRef,
    targets: Sequence[discord.Member],
) -> AddPartyMembersOutcome:
    """Adds one or more guild members as permanent members and assigns the party role (leader/admin only)."""
    deduped_ids, targets_by_id = _resolve_guild_member_targets(
        targets=targets,
        guild_id=ctx.guild_id,
        action="add",
    )

    party_ctx = to_party_ctx(ctx=ctx)
    expired_warnings: list[PartyRoleWarningCode] = []
    async with acquire_locked_party(
        ctx=party_ctx,
        party=party,
        expired_warnings_out=expired_warnings,
    ) as (party_oid, expected_alias, loaded, locked_now):
        await ensure_leader_or_admin(ctx=party_ctx, party=loaded, actor=actor, action="add")
        try:
            result = await add_party_members(
                db=party_ctx.db,
                party_id=party_oid,
                server_id=party_ctx.server_id,
                user_ids=deduped_ids,
                now=locked_now,
            )
        except PartyCapacityError as err:
            raise PartyError.capacity_reached(
                max_members=err.max_members,
                current_count=err.current_count,
                requested_count=err.requested_count,
            ) from err

        if result is None:
            raise PartyError.not_found(alias=expected_alias, party_id=str(party_oid))

    assign_warnings: tuple[PartyRoleWarningCode, ...] = ()
    if party_ctx.guild is not None and result.party.role_id is not None and result.added_user_ids:
        assign_warnings = await sync_party_role_for_users(
            ctx=party_ctx,
            spec=MemberRoleSyncSpec(
                party_id=party_oid,
                fallback_role_id=result.party.role_id,
                user_ids=result.added_user_ids,
                expected_member=True,
                reason=f"Added to party '{result.party.alias}'",
                members_by_id=targets_by_id,
            ),
        )

    return AddPartyMembersOutcome(
        party=result.party,
        added_user_ids=result.added_user_ids,
        skipped_user_ids=result.skipped_user_ids,
        role_warnings=merge_role_warnings(expired_warnings, assign_warnings),
    )


async def remove_member_from_party(
    *,
    ctx: GuildContext,
    actor: discord.User | discord.Member,
    party: PartyRef,
    target: UserTarget,
) -> RemovePartyMemberResult:
    """Removes a member from a party and unassigns the party role (leader/admin only)."""
    resolved_target_id = resolve_user_target_id(target=target)
    if not isinstance(target, int) and is_bot_or_system_user(target):
        raise PartyError.bot_target(user=target, action="remove")

    party_ctx = to_party_ctx(ctx=ctx)
    target_id_str = str(resolved_target_id)
    expired_warnings: list[PartyRoleWarningCode] = []
    async with acquire_locked_party(
        ctx=party_ctx,
        party=party,
        expired_warnings_out=expired_warnings,
    ) as (party_oid, expected_alias, loaded, locked_now):
        await ensure_leader_or_admin(ctx=party_ctx, party=loaded, actor=actor, action="remove")
        if _find_member(party=loaded, user_id=target_id_str) is None:
            raise PartyError.target_not_member(
                alias=loaded.alias,
                action="remove",
                user_ids=(target_id_str,),
            )

        result = await delete_party_member(
            db=party_ctx.db,
            party_id=party_oid,
            server_id=party_ctx.server_id,
            user_id=target_id_str,
            now=locked_now,
        )
        if result is None:
            raise PartyError.not_found(alias=expected_alias, party_id=str(party_oid))
        if not result.deleted:
            raise PartyError.target_not_member(
                alias=result.party.alias,
                action="remove",
                user_ids=(target_id_str,),
            )

    unassign_warnings: tuple[PartyRoleWarningCode, ...] = ()
    if party_ctx.guild is not None and result.party.role_id is not None:
        unassign_warnings = await sync_party_role_for_users(
            ctx=party_ctx,
            spec=MemberRoleSyncSpec(
                party_id=party_oid,
                fallback_role_id=result.party.role_id,
                user_ids=(target_id_str,),
                expected_member=False,
                reason=f"Removed from party '{result.party.alias}'",
                members_by_id={target_id_str: target} if isinstance(target, discord.Member) else None,
            ),
        )

    return RemovePartyMemberResult(
        party=result.party,
        removed_user_id=target_id_str,
        self_removed=(target_id_str == str(actor.id)),
        was_leader=result.was_leader,
        became_leaderless=result.became_leaderless,
        became_empty=len(result.party.members) == 0,
        is_private=(result.party.access == PartyAccess.PRIVATE),
        role_warnings=merge_role_warnings(expired_warnings, unassign_warnings),
    )


async def promote_members_to_leaders(
    *,
    ctx: GuildContext,
    actor: discord.User | discord.Member,
    party: PartyRef,
    targets: Sequence[discord.Member],
) -> PromotePartyLeadersOutcome:
    """Promotes one or more permanent active party members to leader (leader or server admin only)."""
    deduped_ids, _ = _resolve_guild_member_targets(
        targets=targets,
        guild_id=ctx.guild_id,
        action="promote",
    )

    party_ctx = to_party_ctx(ctx=ctx)
    expired_warnings: list[PartyRoleWarningCode] = []
    async with acquire_locked_party(
        ctx=party_ctx,
        party=party,
        expired_warnings_out=expired_warnings,
    ) as (party_oid, expected_alias, loaded, locked_now):
        await ensure_leader_or_admin(ctx=party_ctx, party=loaded, actor=actor, action="promote")
        try:
            result = await promote_party_leaders(
                db=party_ctx.db,
                party_id=party_oid,
                server_id=party_ctx.server_id,
                user_ids=deduped_ids,
                now=locked_now,
            )
        except PartyLeaderCapacityError as err:
            raise PartyError.leader_capacity_reached(
                max_leaders=err.max_leaders,
                current_count=err.current_count,
                requested_count=err.requested_count,
            ) from err

        if result is None:
            raise PartyError.not_found(alias=expected_alias, party_id=str(party_oid))
        if result.not_member_user_ids:
            raise PartyError.target_not_member(
                alias=result.party.alias,
                action="promote",
                user_ids=result.not_member_user_ids,
            )
        if result.temporary_member_user_ids:
            raise PartyError.temporary_leader(
                alias=result.party.alias,
                user_ids=result.temporary_member_user_ids,
            )

    return PromotePartyLeadersOutcome(
        party=result.party,
        promoted_user_ids=result.promoted_user_ids,
        skipped_leader_ids=result.already_leader_user_ids,
        role_warnings=tuple(dict.fromkeys(expired_warnings)),
    )


async def demote_leaders_from_party(
    *,
    ctx: GuildContext,
    actor: discord.User | discord.Member,
    party: PartyRef,
    targets: Sequence[UserTarget],
) -> DemotePartyLeadersOutcome:
    """Demotes one or more party leaders back to regular members (leader or server admin only)."""
    if not targets:
        raise ValueError("targets must contain at least one target")

    deduped_ids: list[str] = []
    seen_ids: set[str] = set()
    for target in targets:
        resolved_id = resolve_user_target_id(target=target)
        if not isinstance(target, int) and is_bot_or_system_user(target):
            raise PartyError.bot_target(user=target, action="demote")
        uid_str = str(resolved_id)
        if uid_str not in seen_ids:
            seen_ids.add(uid_str)
            deduped_ids.append(uid_str)

    party_ctx = to_party_ctx(ctx=ctx)
    expired_warnings: list[PartyRoleWarningCode] = []
    async with acquire_locked_party(
        ctx=party_ctx,
        party=party,
        expired_warnings_out=expired_warnings,
    ) as (party_oid, expected_alias, loaded, locked_now):
        await ensure_leader_or_admin(ctx=party_ctx, party=loaded, actor=actor, action="demote")
        result = await demote_party_leaders(
            db=party_ctx.db,
            party_id=party_oid,
            server_id=party_ctx.server_id,
            user_ids=deduped_ids,
            now=locked_now,
        )
        if result is None:
            raise PartyError.not_found(alias=expected_alias, party_id=str(party_oid))
        if result.not_member_user_ids:
            raise PartyError.target_not_member(
                alias=result.party.alias,
                action="demote",
                user_ids=result.not_member_user_ids,
            )

    return DemotePartyLeadersOutcome(
        party=result.party,
        demoted_user_ids=result.demoted_user_ids,
        skipped_non_leader_ids=result.not_leader_user_ids,
        became_leaderless=result.became_leaderless,
        role_warnings=tuple(dict.fromkeys(expired_warnings)),
    )


async def sweep_expired_party_members(
    *,
    db: AsyncIOMotorDatabase,
    bot: discord.Client | None = None,
    party_locks: KeyedAsyncLock[tuple[str, str]] | None = None,
    now: datetime | None = None,
) -> DeleteExpiredMembersResult:
    """Silently prunes expired temporary party members across all servers and unassigns their roles."""
    locks = DEFAULT_PARTY_LOCKS if party_locks is None else party_locks
    result = await delete_expired_members(db=db, now=now, party_locks=locks)
    if result.expired_by_party and bot is not None:
        get_guild = getattr(bot, "get_guild", None)
        if callable(get_guild):
            for entry in result.expired_by_party:
                if entry.role_id is None or not entry.user_ids or not entry.server_id.isdigit():
                    continue
                guild = get_guild(int(entry.server_id))
                if guild is None:
                    continue
                entry_ctx = PartyActionContext(
                    db=db,
                    guild_id=int(entry.server_id),
                    guild=guild,
                    bot=bot,
                    now=now,
                    locks=locks,
                )
                entry_warnings = await unassign_expired_entries_reconciled(
                    ctx=entry_ctx,
                    expired_entries=(entry,),
                )
                if entry_warnings:
                    logger.warning(
                        "Failed to unassign expired party role %s for party %r in server %s: %s",
                        entry.role_id,
                        entry.alias,
                        entry.server_id,
                        ", ".join(entry_warnings),
                    )
    if result.members_deleted > 0:
        logger.info(
            "Silently pruned %s expired temporary party member(s) across %s party(s)",
            result.members_deleted,
            result.parties_updated,
        )
    return result
