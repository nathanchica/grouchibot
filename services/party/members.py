import logging
from collections.abc import Sequence
from datetime import datetime

import discord

from data.common.errors import (
    DuplicateRecordError,
    PartyCapacityError,
    PartyLeaderCapacityError,
)
from data.common.types import UNSET, UnsetType
from data.metrics.constants import MetricName, MetricUserType
from data.party.constants import (
    PARTY_MAX_MEMBERS,
    PartyAccess,
    PartyMembershipType,
)
from data.party.models import Party, PartyMember
from data.party.mutations import (
    create_party_leaders,
    create_party_members,
    delete_expired_party_members,
    delete_party_leaders,
    delete_party_member,
    update_party_member,
)
from data.party.types import (
    CreatePartyMemberInput,
    DeleteExpiredPartyMembersResult,
    ExpiredPartyMembers,
    PermanentMembership,
)
from services.common import resolve_now
from services.context import GuildContext, UserTarget, resolve_user_target_id
from services.metrics import resolve_metric_user_type
from services.party.common import (
    acquire_locked_party,
    ensure_leader_or_admin,
    is_actor_server_admin,
    load_party,
    resolve_guild_member_targets,
    to_party_ctx,
)
from services.party.errors import PartyError
from services.party.role_sync import (
    MemberRoleSyncSpec,
    merge_role_warnings,
    sync_party_role_for_users,
    unassign_expired_entries_reconciled,
)
from services.party.scheduler import invalidate_party_member_expiration, notify_party_member_expiration
from services.party.types import (
    DEFAULT_ADD_PARTY_MEMBERS_INPUT,
    DEFAULT_JOIN_PARTY_INPUT,
    DEFAULT_PARTY_LOCKS,
    AddPartyMembersInput,
    AddPartyMembersOutcome,
    DemotePartyLeadersOutcome,
    JoinPartyInput,
    JoinPartyResult,
    LeavePartyResult,
    PartyActionContext,
    PartyAddContext,
    PartyId,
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
    validate_party_membership_type,
)
from utils.lock import KeyedAsyncLock
from utils.metrics import increment_metric
from utils.user import is_bot_or_system_user

logger = logging.getLogger(__name__)


def _find_member(*, party: Party, user_id: int) -> PartyMember | None:
    """Returns the matching `PartyMember` from `party.members`, or None if absent."""
    return next((member for member in party.members if member.user_id == user_id), None)


async def prepare_party_join(
    *,
    ctx: GuildContext,
    actor: discord.User | discord.Member,
    party: PartyRef,
) -> PartyJoinContext:
    """Validates join eligibility (`public` or leader/admin for `private`, non-member, capacity)."""
    party_ctx = to_party_ctx(ctx=ctx)
    loaded = await load_party(ctx=party_ctx, party=party, action="join")
    if _find_member(party=loaded, user_id=actor.id) is not None:
        raise PartyError.already_member(alias=loaded.alias, user_id=actor.id)
    if (
        loaded.access == PartyAccess.PRIVATE
        and actor.id not in loaded.leader_ids
        and not await is_actor_server_admin(ctx=party_ctx, actor=actor)
    ):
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
    validated_type = validate_party_membership_type(membership_type=data.membership_type)
    validated_bio = validate_party_bio(bio=data.bio)
    duration = (
        validate_party_duration(raw_duration=data.raw_duration)
        if validated_type == PartyMembershipType.TEMPORARY
        else None
    )

    party_ctx = to_party_ctx(ctx=ctx)
    actor_id = actor.id
    expired_warnings: list[PartyRoleWarningCode] = []
    tx_expired_entries: tuple[ExpiredPartyMembers, ...] = ()
    async with acquire_locked_party(
        ctx=party_ctx,
        party=party,
        expired_warnings_out=expired_warnings,
        action="join",
    ) as (party_oid, expected_alias, loaded, locked_now):
        if _find_member(party=loaded, user_id=actor_id) is not None:
            raise PartyError.already_member(alias=loaded.alias, user_id=actor_id)
        if (
            loaded.access == PartyAccess.PRIVATE
            and actor_id not in loaded.leader_ids
            and not await is_actor_server_admin(ctx=party_ctx, actor=actor)
        ):
            raise PartyError.private_join(alias=loaded.alias)

        expires_at = (
            compute_temp_member_expires_at(duration=duration, curr_time=locked_now) if duration is not None else None
        )
        try:
            res = await create_party_members(
                party_id=party_oid,
                server_id=party_ctx.guild_id,
                members=[
                    CreatePartyMemberInput(
                        user_id=actor_id,
                        membership_type=validated_type,
                        bio=validated_bio,
                        expires_at=expires_at,
                    )
                ],
                curr_time=locked_now,
            )
            if res is None:
                updated = None
            elif not res.created_user_ids:
                raise PartyError.already_member(alias=loaded.alias, user_id=actor_id)
            else:
                updated = res.party
                tx_expired_entries = res.expired_entries
        except DuplicateRecordError as err:
            raise PartyError.already_member(alias=loaded.alias, user_id=actor_id) from err
        except PartyCapacityError as err:
            raise PartyError.capacity_reached(
                max_members=err.max_members,
                current_count=err.current_count,
                requested_count=err.requested_count,
            ) from err

        if updated is None:
            raise PartyError.not_found(alias=expected_alias, party_id=str(party_oid))

    if expires_at is not None:
        notify_party_member_expiration(expires_at=expires_at)

    tx_expired_warnings = (
        await unassign_expired_entries_reconciled(ctx=party_ctx, expired_entries=tx_expired_entries)
        if tx_expired_entries
        else ()
    )

    joined_member = _find_member(party=updated, user_id=actor_id)
    if joined_member is None:
        raise RuntimeError(f"Joined member '{actor_id}' missing from updated party '{updated.alias}'")

    assign_warnings: tuple[PartyRoleWarningCode, ...] = ()
    if party_ctx.guild is not None and updated.role_id is not None:
        assign_warnings = await sync_party_role_for_users(
            ctx=party_ctx,
            spec=MemberRoleSyncSpec(
                party_id=party_oid,
                fallback_role_id=updated.role_id,
                user_ids=(actor_id,),
                expected_member=True,
                reason=f"Joined party '{updated.alias}'",
                members_by_id={actor_id: actor} if isinstance(actor, discord.Member) else None,
            ),
        )

    actor_user_type = resolve_metric_user_type(guild_id=party_ctx.guild_id, user=actor)
    increment_metric(
        server_id=party_ctx.guild_id,
        metric_key=MetricName.PARTY_MEMBER_JOINED,
        user_type=actor_user_type,
    )
    increment_metric(
        server_id=party_ctx.guild_id,
        metric_key=(
            MetricName.PARTY_MEMBER_JOINED_TEMPORARY
            if validated_type == PartyMembershipType.TEMPORARY
            else MetricName.PARTY_MEMBER_JOINED_PERMANENT
        ),
        user_type=actor_user_type,
    )
    return JoinPartyResult(
        party=updated,
        member=joined_member,
        role_warnings=merge_role_warnings(expired_warnings, tx_expired_warnings, assign_warnings),
    )


async def get_party_self_info(
    *,
    ctx: GuildContext,
    actor: UserTarget,
    party: PartyRef,
) -> PartySelfInfoResult:
    """Loads caller's active membership entry for `<alias>` (after lazy expiration cleanup)."""
    party_ctx = to_party_ctx(ctx=ctx)
    loaded = await load_party(ctx=party_ctx, party=party, action="self")
    actor_id = resolve_user_target_id(target=actor)
    member = _find_member(party=loaded, user_id=actor_id)
    if member is None:
        raise PartyError.not_member(alias=loaded.alias, user_id=actor_id, action="self")
    return PartySelfInfoResult(
        party=loaded,
        member=member,
        is_leader=(actor_id in loaded.leader_ids),
    )


async def update_party_self_info(
    *,
    ctx: GuildContext,
    actor: UserTarget,
    party_id: PartyId | str,
    bio: str | UnsetType | None = UNSET,
    upgrade_to_permanent: bool = False,
) -> UpdatePartySelfResult:
    """Updates caller's bio and/or upgrades `temporary` membership to `permanent`."""
    validated_bio = UNSET if isinstance(bio, UnsetType) else validate_party_bio(bio=bio)
    party_ctx = to_party_ctx(ctx=ctx)
    actor_id = resolve_user_target_id(target=actor)
    expired_warnings: list[PartyRoleWarningCode] = []
    tx_expired_entries: tuple[ExpiredPartyMembers, ...] = ()

    async with acquire_locked_party(
        ctx=party_ctx,
        party=PartyRef.by_id(party_id),
        expired_warnings_out=expired_warnings,
        action="self",
    ) as (party_oid, _, loaded, locked_now):
        existing_member = _find_member(party=loaded, user_id=actor_id)
        if existing_member is None:
            raise PartyError.not_member(alias=loaded.alias, user_id=actor_id, action="self")

        res = await update_party_member(
            party_id=party_oid,
            server_id=party_ctx.guild_id,
            user_id=actor_id,
            curr_time=locked_now,
            membership=PermanentMembership() if upgrade_to_permanent else UNSET,
            bio=validated_bio,
        )
        if res is None:
            raise PartyError.not_found(party_id=str(party_oid))
        updated_party = res.party
        if not res.found:
            raise PartyError.not_member(alias=updated_party.alias, user_id=actor_id, action="self")
        tx_expired_entries = res.expired_entries

    if upgrade_to_permanent and existing_member.expires_at is not None:
        invalidate_party_member_expiration(cleared_expires_at=existing_member.expires_at)

    tx_expired_warnings = (
        await unassign_expired_entries_reconciled(ctx=party_ctx, expired_entries=tx_expired_entries)
        if tx_expired_entries
        else ()
    )

    updated_member = _find_member(party=updated_party, user_id=actor_id)
    if updated_member is None:
        raise RuntimeError(f"Updated member '{actor_id}' missing from party '{updated_party.alias}'")
    upgraded = (
        existing_member.membership_type == PartyMembershipType.TEMPORARY
        and updated_member.membership_type == PartyMembershipType.PERMANENT
    )
    bio_changed = updated_member.bio != existing_member.bio
    return UpdatePartySelfResult(
        party=updated_party,
        member=updated_member,
        upgraded=upgraded,
        bio_changed=bio_changed,
        changed=upgraded or bio_changed,
        role_warnings=merge_role_warnings(expired_warnings, tx_expired_warnings),
    )


async def leave_server_party(
    *,
    ctx: GuildContext,
    actor: UserTarget,
    party: PartyRef,
) -> LeavePartyResult:
    """Removes caller from a party and unassigns the party role (preserving leader status)."""
    party_ctx = to_party_ctx(ctx=ctx)
    actor_id = resolve_user_target_id(target=actor)
    expired_warnings: list[PartyRoleWarningCode] = []
    tx_expired_entries: tuple[ExpiredPartyMembers, ...] = ()

    async with acquire_locked_party(
        ctx=party_ctx,
        party=party,
        expired_warnings_out=expired_warnings,
        action="leave",
    ) as (party_oid, expected_alias, loaded, locked_now):
        existing_member = _find_member(party=loaded, user_id=actor_id)
        if existing_member is None:
            raise PartyError.not_member(alias=loaded.alias, user_id=actor_id, action="leave")

        res = await delete_party_member(
            party_id=party_oid,
            server_id=party_ctx.guild_id,
            user_id=actor_id,
            curr_time=locked_now,
        )
        if res is None:
            raise PartyError.not_found(alias=expected_alias, party_id=str(party_oid))
        updated_party = res.party
        if not res.deleted:
            raise PartyError.not_member(alias=updated_party.alias, user_id=actor_id, action="leave")
        tx_expired_entries = res.expired_entries

    if existing_member.expires_at is not None:
        invalidate_party_member_expiration(cleared_expires_at=existing_member.expires_at)

    tx_expired_warnings = (
        await unassign_expired_entries_reconciled(ctx=party_ctx, expired_entries=tx_expired_entries)
        if tx_expired_entries
        else ()
    )

    unassign_warnings: tuple[PartyRoleWarningCode, ...] = ()
    if party_ctx.guild is not None and updated_party.role_id is not None:
        unassign_warnings = await sync_party_role_for_users(
            ctx=party_ctx,
            spec=MemberRoleSyncSpec(
                party_id=party_oid,
                fallback_role_id=updated_party.role_id,
                user_ids=(actor_id,),
                expected_member=False,
                reason=f"Left party '{updated_party.alias}'",
                members_by_id={actor_id: actor} if isinstance(actor, discord.Member) else None,
            ),
        )

    increment_metric(
        server_id=party_ctx.guild_id,
        metric_key=MetricName.PARTY_MEMBER_LEFT,
        user_type=resolve_metric_user_type(guild_id=party_ctx.guild_id, user=actor),
    )
    return LeavePartyResult(
        party=updated_party,
        is_leaderless=(len(updated_party.leader_ids) == 0),
        became_empty=len(updated_party.members) == 0,
        is_private=(updated_party.access == PartyAccess.PRIVATE),
        role_warnings=merge_role_warnings(expired_warnings, tx_expired_warnings, unassign_warnings),
    )


async def prepare_party_add(
    *,
    ctx: GuildContext,
    actor: discord.User | discord.Member,
    party: PartyRef,
) -> PartyAddContext:
    """Validates party existence, leader/admin permission, and remaining member capacity before opening add form."""
    party_ctx = to_party_ctx(ctx=ctx)
    loaded = await load_party(ctx=party_ctx, party=party, action="add")
    await ensure_leader_or_admin(ctx=party_ctx, party=loaded, actor=actor, action="add")
    if len(loaded.members) >= PARTY_MAX_MEMBERS:
        raise PartyError.capacity_reached(
            max_members=PARTY_MAX_MEMBERS,
            current_count=len(loaded.members),
            requested_count=1,
        )
    return PartyAddContext(party=loaded)


async def add_members_to_party(
    *,
    ctx: GuildContext,
    actor: discord.User | discord.Member,
    party: PartyRef,
    targets: Sequence[discord.Member],
    data: AddPartyMembersInput = DEFAULT_ADD_PARTY_MEMBERS_INPUT,
) -> AddPartyMembersOutcome:
    """Adds one or more guild members as permanent or temporary members and assigns the party role (leader/admin)."""
    deduped_ids, targets_by_id = resolve_guild_member_targets(
        targets=targets,
        guild_id=ctx.guild_id,
        action="add",
    )
    validated_type = validate_party_membership_type(membership_type=data.membership_type)
    duration = (
        validate_party_duration(raw_duration=data.raw_duration)
        if validated_type == PartyMembershipType.TEMPORARY
        else None
    )

    party_ctx = to_party_ctx(ctx=ctx)
    expired_warnings: list[PartyRoleWarningCode] = []
    tx_expired_entries: tuple[ExpiredPartyMembers, ...] = ()
    async with acquire_locked_party(
        ctx=party_ctx,
        party=party,
        expired_warnings_out=expired_warnings,
        action="add",
    ) as (party_oid, expected_alias, loaded, locked_now):
        await ensure_leader_or_admin(ctx=party_ctx, party=loaded, actor=actor, action="add")
        expires_at = (
            compute_temp_member_expires_at(duration=duration, curr_time=locked_now) if duration is not None else None
        )
        try:
            res = await create_party_members(
                party_id=party_oid,
                server_id=party_ctx.guild_id,
                members=[
                    CreatePartyMemberInput(
                        user_id=uid,
                        membership_type=validated_type,
                        expires_at=expires_at,
                    )
                    for uid in deduped_ids
                ],
                curr_time=locked_now,
            )
            if res is None:
                raise PartyError.not_found(alias=expected_alias, party_id=str(party_oid))
            updated_party = res.party
            added_user_ids = res.created_user_ids
            skipped_user_ids = res.skipped_user_ids
            tx_expired_entries = res.expired_entries
        except PartyCapacityError as err:
            raise PartyError.capacity_reached(
                max_members=err.max_members,
                current_count=err.current_count,
                requested_count=err.requested_count,
            ) from err

    if expires_at is not None and added_user_ids:
        notify_party_member_expiration(expires_at=expires_at)

    tx_expired_warnings = (
        await unassign_expired_entries_reconciled(ctx=party_ctx, expired_entries=tx_expired_entries)
        if tx_expired_entries
        else ()
    )

    assign_warnings: tuple[PartyRoleWarningCode, ...] = ()
    if party_ctx.guild is not None and updated_party.role_id is not None and added_user_ids:
        assign_warnings = await sync_party_role_for_users(
            ctx=party_ctx,
            spec=MemberRoleSyncSpec(
                party_id=party_oid,
                fallback_role_id=updated_party.role_id,
                user_ids=added_user_ids,
                expected_member=True,
                reason=f"Added to party '{updated_party.alias}'",
                members_by_id=targets_by_id,
            ),
        )

    if added_user_ids:
        increment_metric(
            server_id=party_ctx.guild_id,
            metric_key=MetricName.PARTY_MEMBER_ADDED,
            user_type=resolve_metric_user_type(guild_id=party_ctx.guild_id, user=actor),
            delta=len(added_user_ids),
        )
    return AddPartyMembersOutcome(
        party=updated_party,
        added_user_ids=added_user_ids,
        skipped_user_ids=skipped_user_ids,
        membership_type=validated_type,
        expires_at=expires_at,
        role_warnings=merge_role_warnings(expired_warnings, tx_expired_warnings, assign_warnings),
    )


async def remove_member_from_party(
    *,
    ctx: GuildContext,
    actor: discord.User | discord.Member,
    party: PartyRef,
    target: UserTarget,
) -> RemovePartyMemberResult:
    """Removes a member from a party and unassigns the party role while preserving leadership."""
    resolved_target_id = resolve_user_target_id(target=target)
    if not isinstance(target, int) and is_bot_or_system_user(target):
        raise PartyError.bot_target(user=target, action="remove")

    party_ctx = to_party_ctx(ctx=ctx)
    expired_warnings: list[PartyRoleWarningCode] = []
    tx_expired_entries: tuple[ExpiredPartyMembers, ...] = ()
    async with acquire_locked_party(
        ctx=party_ctx,
        party=party,
        expired_warnings_out=expired_warnings,
        action="remove",
    ) as (party_oid, expected_alias, loaded, locked_now):
        await ensure_leader_or_admin(ctx=party_ctx, party=loaded, actor=actor, action="remove")
        existing_member = _find_member(party=loaded, user_id=resolved_target_id)
        if existing_member is None:
            raise PartyError.target_not_member(
                alias=loaded.alias,
                action="remove",
                user_ids=(resolved_target_id,),
            )

        res = await delete_party_member(
            party_id=party_oid,
            server_id=party_ctx.guild_id,
            user_id=resolved_target_id,
            curr_time=locked_now,
        )
        if res is None:
            raise PartyError.not_found(alias=expected_alias, party_id=str(party_oid))
        updated_party = res.party
        if not res.deleted:
            raise PartyError.target_not_member(
                alias=updated_party.alias,
                action="remove",
                user_ids=(resolved_target_id,),
            )
        tx_expired_entries = res.expired_entries

    if existing_member.expires_at is not None:
        invalidate_party_member_expiration(cleared_expires_at=existing_member.expires_at)

    tx_expired_warnings = (
        await unassign_expired_entries_reconciled(ctx=party_ctx, expired_entries=tx_expired_entries)
        if tx_expired_entries
        else ()
    )

    unassign_warnings: tuple[PartyRoleWarningCode, ...] = ()
    if party_ctx.guild is not None and updated_party.role_id is not None:
        unassign_warnings = await sync_party_role_for_users(
            ctx=party_ctx,
            spec=MemberRoleSyncSpec(
                party_id=party_oid,
                fallback_role_id=updated_party.role_id,
                user_ids=(resolved_target_id,),
                expected_member=False,
                reason=f"Removed from party '{updated_party.alias}'",
                members_by_id={resolved_target_id: target} if isinstance(target, discord.Member) else None,
            ),
        )

    increment_metric(
        server_id=party_ctx.guild_id,
        metric_key=MetricName.PARTY_MEMBER_REMOVED,
        user_type=resolve_metric_user_type(guild_id=party_ctx.guild_id, user=actor),
    )
    return RemovePartyMemberResult(
        party=updated_party,
        removed_user_id=resolved_target_id,
        self_removed=(resolved_target_id == actor.id),
        is_leaderless=(len(updated_party.leader_ids) == 0),
        became_empty=len(updated_party.members) == 0,
        is_private=(updated_party.access == PartyAccess.PRIVATE),
        role_warnings=merge_role_warnings(expired_warnings, tx_expired_warnings, unassign_warnings),
    )


async def promote_members_to_leaders(
    *,
    ctx: GuildContext,
    actor: discord.User | discord.Member,
    party: PartyRef,
    targets: Sequence[discord.Member],
) -> PromotePartyLeadersOutcome:
    """Promotes one or more guild members to party leader (leader or server admin only)."""
    deduped_ids, _ = resolve_guild_member_targets(
        targets=targets,
        guild_id=ctx.guild_id,
        action="promote",
    )

    party_ctx = to_party_ctx(ctx=ctx)
    expired_warnings: list[PartyRoleWarningCode] = []
    tx_expired_entries: tuple[ExpiredPartyMembers, ...] = ()
    async with acquire_locked_party(
        ctx=party_ctx,
        party=party,
        expired_warnings_out=expired_warnings,
        action="promote",
    ) as (party_oid, expected_alias, loaded, locked_now):
        await ensure_leader_or_admin(ctx=party_ctx, party=loaded, actor=actor, action="promote")
        try:
            res = await create_party_leaders(
                party_id=party_oid,
                server_id=party_ctx.guild_id,
                user_ids=deduped_ids,
                curr_time=locked_now,
            )
            if res is None:
                raise PartyError.not_found(alias=expected_alias, party_id=str(party_oid))
            updated_party = res.party
            promoted_user_ids = res.created_user_ids
            skipped_leader_ids = res.skipped_user_ids
            tx_expired_entries = res.expired_entries
        except PartyLeaderCapacityError as err:
            raise PartyError.leader_capacity_reached(
                max_leaders=err.max_leaders,
                current_count=err.current_count,
                requested_count=err.requested_count,
            ) from err

    tx_expired_warnings = (
        await unassign_expired_entries_reconciled(ctx=party_ctx, expired_entries=tx_expired_entries)
        if tx_expired_entries
        else ()
    )

    return PromotePartyLeadersOutcome(
        party=updated_party,
        promoted_user_ids=promoted_user_ids,
        skipped_leader_ids=skipped_leader_ids,
        role_warnings=merge_role_warnings(expired_warnings, tx_expired_warnings),
    )


async def demote_leaders_from_party(
    *,
    ctx: GuildContext,
    actor: discord.User | discord.Member,
    party: PartyRef,
    targets: Sequence[UserTarget],
) -> DemotePartyLeadersOutcome:
    """Removes party leader status from one or more users (leader or server admin only)."""
    if not targets:
        raise ValueError("targets must contain at least one target")

    deduped_ids: list[int] = []
    seen_ids: set[int] = set()
    for target in targets:
        resolved_id = resolve_user_target_id(target=target)
        if not isinstance(target, int) and is_bot_or_system_user(target):
            raise PartyError.bot_target(user=target, action="demote")
        if resolved_id not in seen_ids:
            seen_ids.add(resolved_id)
            deduped_ids.append(resolved_id)

    party_ctx = to_party_ctx(ctx=ctx)
    expired_warnings: list[PartyRoleWarningCode] = []
    tx_expired_entries: tuple[ExpiredPartyMembers, ...] = ()
    async with acquire_locked_party(
        ctx=party_ctx,
        party=party,
        expired_warnings_out=expired_warnings,
        action="demote",
    ) as (party_oid, expected_alias, loaded, locked_now):
        await ensure_leader_or_admin(ctx=party_ctx, party=loaded, actor=actor, action="demote")
        res = await delete_party_leaders(
            party_id=party_oid,
            server_id=party_ctx.guild_id,
            user_ids=deduped_ids,
            curr_time=locked_now,
        )
        if res is None:
            raise PartyError.not_found(alias=expected_alias, party_id=str(party_oid))
        updated_party = res.party
        demoted_user_ids = res.deleted_user_ids
        skipped_non_leader_ids = res.skipped_user_ids
        became_leaderless = bool(demoted_user_ids) and len(updated_party.leader_ids) == 0
        tx_expired_entries = res.expired_entries

    tx_expired_warnings = (
        await unassign_expired_entries_reconciled(ctx=party_ctx, expired_entries=tx_expired_entries)
        if tx_expired_entries
        else ()
    )

    return DemotePartyLeadersOutcome(
        party=updated_party,
        demoted_user_ids=demoted_user_ids,
        skipped_non_leader_ids=skipped_non_leader_ids,
        became_leaderless=became_leaderless,
        role_warnings=merge_role_warnings(expired_warnings, tx_expired_warnings),
    )


async def sweep_expired_party_members(
    *,
    bot: discord.Client | None = None,
    party_locks: KeyedAsyncLock[tuple[int, str]] | None = None,
    curr_time: datetime | None = None,
) -> DeleteExpiredPartyMembersResult:
    """Silently prunes expired temporary party members across all servers and unassigns their roles."""
    locks = DEFAULT_PARTY_LOCKS if party_locks is None else party_locks
    result = await delete_expired_party_members(curr_time=resolve_now(curr_time=curr_time))
    if result.expired_by_party:
        for entry in result.expired_by_party:
            if entry.user_ids:
                increment_metric(
                    server_id=entry.server_id,
                    metric_key=MetricName.PARTY_TEMP_EXPIRED_SWEPT,
                    user_type=MetricUserType.SYSTEM,
                    delta=len(entry.user_ids),
                )
    if result.expired_by_party and bot is not None:
        get_guild = getattr(bot, "get_guild", None)
        if callable(get_guild):
            for entry in result.expired_by_party:
                if entry.role_id is None or not entry.user_ids:
                    continue
                guild = get_guild(entry.server_id)
                if guild is None:
                    continue
                entry_ctx = PartyActionContext(
                    guild_id=entry.server_id,
                    guild=guild,
                    bot=bot,
                    curr_time=curr_time,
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
