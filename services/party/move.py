import discord

from data.common.errors import PartyCapacityError
from data.metrics.constants import MetricName
from data.party.constants import PartyAccess
from data.party.mutations import move_party_member
from data.party.queries import get_party
from services.context import GuildContext
from services.metrics import resolve_metric_user_type
from services.party.common import (
    acquire_locked_parties,
    ensure_leader_or_admin,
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
from services.party.scheduler import invalidate_party_member_expiration
from services.party.types import (
    MovePartyMemberOutcome,
    PartyRef,
    PartyRoleWarningCode,
)
from utils.metrics import increment_metric


async def move_member_between_parties(
    *,
    ctx: GuildContext,
    actor: discord.User | discord.Member,
    from_party: PartyRef,
    to_party: PartyRef,
    target: discord.Member,
) -> MovePartyMemberOutcome:
    """Moves a guild member from `from_party` to `to_party` (or adds if absent from `from_party`)."""
    deduped_ids, targets_by_id = resolve_guild_member_targets(
        targets=(target,),
        guild_id=ctx.guild_id,
        action="move",
    )
    target_id = deduped_ids[0]

    party_ctx = to_party_ctx(ctx=ctx)
    expired_warnings: list[PartyRoleWarningCode] = []
    async with acquire_locked_parties(
        ctx=party_ctx,
        from_party=from_party,
        to_party=to_party,
        expired_warnings_out=expired_warnings,
        action="move",
    ) as (loaded_from, loaded_to, locked_now):
        await ensure_leader_or_admin(ctx=party_ctx, party=loaded_to, actor=actor, action="move")
        if loaded_from.id is None:
            raise RuntimeError(f"Party '{loaded_from.alias}' is missing id")
        if loaded_to.id is None:
            raise RuntimeError(f"Party '{loaded_to.alias}' is missing id")

        source_member = next((m for m in loaded_from.members if m.user_id == target_id), None)
        cleared_expires_at = source_member.expires_at if source_member is not None else None

        try:
            result = await move_party_member(
                from_party_id=loaded_from.id,
                to_party_id=loaded_to.id,
                server_id=party_ctx.guild_id,
                user_id=target_id,
                curr_time=locked_now,
            )
        except PartyCapacityError as err:
            raise PartyError.capacity_reached(
                alias=loaded_to.alias,
                max_members=err.max_members,
                current_count=err.current_count,
                requested_count=err.requested_count,
            ) from err

        if result is None:
            existing_from = await get_party(
                curr_time=locked_now,
                server_id=party_ctx.guild_id,
                party_id=loaded_from.id,
                include_expired=True,
            )
            if existing_from is None:
                raise PartyError.not_found(
                    alias=loaded_from.alias if from_party.alias is not None else None,
                    party_id=None if from_party.alias is not None else str(loaded_from.id),
                )
            raise PartyError.not_found(
                alias=loaded_to.alias if to_party.alias is not None else None,
                party_id=None if to_party.alias is not None else str(loaded_to.id),
            )

        from_party_model = result.from_party
        to_party_model = result.to_party
        expired_entries = result.expired_entries
        removed_from_source = result.removed_from_source
        added_to_destination = result.added_to_destination

    if removed_from_source and cleared_expires_at is not None:
        invalidate_party_member_expiration(cleared_expires_at=cleared_expires_at)

    tx_expired_warnings = (
        await unassign_expired_entries_reconciled(ctx=party_ctx, expired_entries=expired_entries)
        if expired_entries
        else ()
    )

    unassign_warnings: tuple[PartyRoleWarningCode, ...] = ()
    if (
        party_ctx.guild is not None
        and removed_from_source
        and from_party_model.role_id is not None
        and from_party_model.id is not None
    ):
        unassign_warnings = await sync_party_role_for_users(
            ctx=party_ctx,
            spec=MemberRoleSyncSpec(
                party_id=from_party_model.id,
                fallback_role_id=from_party_model.role_id,
                user_ids=(target_id,),
                expected_member=False,
                reason=f"Moved from party '{from_party_model.alias}' to '{to_party_model.alias}'",
                members_by_id=targets_by_id,
            ),
        )

    assign_warnings: tuple[PartyRoleWarningCode, ...] = ()
    if (
        party_ctx.guild is not None
        and added_to_destination
        and to_party_model.role_id is not None
        and to_party_model.id is not None
    ):
        assign_reason = (
            f"Moved from party '{from_party_model.alias}' to '{to_party_model.alias}'"
            if removed_from_source
            else f"Added to party '{to_party_model.alias}'"
        )
        assign_warnings = await sync_party_role_for_users(
            ctx=party_ctx,
            spec=MemberRoleSyncSpec(
                party_id=to_party_model.id,
                fallback_role_id=to_party_model.role_id,
                user_ids=(target_id,),
                expected_member=True,
                reason=assign_reason,
                members_by_id=targets_by_id,
            ),
        )

    if removed_from_source or added_to_destination:
        increment_metric(
            server_id=party_ctx.guild_id,
            metric_key=MetricName.PARTY_MEMBER_MOVED,
            user_type=resolve_metric_user_type(guild_id=party_ctx.guild_id, user=actor),
        )
    return MovePartyMemberOutcome(
        from_party=from_party_model,
        to_party=to_party_model,
        target_user_id=target_id,
        removed_from_source=removed_from_source,
        added_to_destination=added_to_destination,
        source_is_leaderless=(len(from_party_model.leader_ids) == 0),
        source_became_empty=(removed_from_source and len(from_party_model.members) == 0),
        source_is_private=(from_party_model.access == PartyAccess.PRIVATE),
        role_warnings=merge_role_warnings(expired_warnings, tx_expired_warnings, unassign_warnings, assign_warnings),
    )
