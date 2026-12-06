import discord

from db.constants import PartyAccess
from db.errors import PartyCapacityError
from db.parties.move import move_party_member
from db.parties.queries import get_party_by_id
from services.context import GuildContext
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
from services.party.types import (
    MovePartyMemberOutcome,
    PartyRef,
    PartyRoleWarningCode,
)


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
    target_id_str = deduped_ids[0]

    party_ctx = to_party_ctx(ctx=ctx)
    expired_warnings: list[PartyRoleWarningCode] = []
    async with acquire_locked_parties(
        ctx=party_ctx,
        from_party=from_party,
        to_party=to_party,
        expired_warnings_out=expired_warnings,
    ) as (loaded_from, loaded_to, locked_now):
        await ensure_leader_or_admin(ctx=party_ctx, party=loaded_to, actor=actor, action="move")
        if loaded_from.id is None:
            raise RuntimeError(f"Party '{loaded_from.alias}' is missing _id")
        if loaded_to.id is None:
            raise RuntimeError(f"Party '{loaded_to.alias}' is missing _id")

        try:
            result = await move_party_member(
                db=party_ctx.db,
                from_party_id=loaded_from.id,
                to_party_id=loaded_to.id,
                server_id=party_ctx.server_id,
                user_id=target_id_str,
                now=locked_now,
            )
        except PartyCapacityError as err:
            raise PartyError.capacity_reached(
                alias=loaded_to.alias,
                max_members=err.max_members,
                current_count=err.current_count,
                requested_count=err.requested_count,
            ) from err

        if result is None:
            existing_from = await get_party_by_id(
                db=party_ctx.db,
                party_id=loaded_from.id,
                server_id=party_ctx.server_id,
                delete_expired=False,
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

    tx_expired_warnings = (
        await unassign_expired_entries_reconciled(ctx=party_ctx, expired_entries=result.expired_entries)
        if result.expired_entries
        else ()
    )

    unassign_warnings: tuple[PartyRoleWarningCode, ...] = ()
    if (
        party_ctx.guild is not None
        and result.removed_from_source
        and result.from_party.role_id is not None
        and result.from_party.id is not None
    ):
        unassign_warnings = await sync_party_role_for_users(
            ctx=party_ctx,
            spec=MemberRoleSyncSpec(
                party_id=result.from_party.id,
                fallback_role_id=result.from_party.role_id,
                user_ids=(target_id_str,),
                expected_member=False,
                reason=f"Moved from party '{result.from_party.alias}' to '{result.to_party.alias}'",
                members_by_id=targets_by_id,
            ),
        )

    assign_warnings: tuple[PartyRoleWarningCode, ...] = ()
    if (
        party_ctx.guild is not None
        and result.added_to_destination
        and result.to_party.role_id is not None
        and result.to_party.id is not None
    ):
        assign_reason = (
            f"Moved from party '{result.from_party.alias}' to '{result.to_party.alias}'"
            if result.removed_from_source
            else f"Added to party '{result.to_party.alias}'"
        )
        assign_warnings = await sync_party_role_for_users(
            ctx=party_ctx,
            spec=MemberRoleSyncSpec(
                party_id=result.to_party.id,
                fallback_role_id=result.to_party.role_id,
                user_ids=(target_id_str,),
                expected_member=True,
                reason=assign_reason,
                members_by_id=targets_by_id,
            ),
        )

    return MovePartyMemberOutcome(
        from_party=result.from_party,
        to_party=result.to_party,
        target_user_id=target_id_str,
        removed_from_source=result.removed_from_source,
        added_to_destination=result.added_to_destination,
        was_source_leader=result.was_source_leader,
        source_became_leaderless=result.source_became_leaderless,
        source_became_empty=(result.removed_from_source and len(result.from_party.members) == 0),
        source_is_private=(result.from_party.access == PartyAccess.PRIVATE),
        role_warnings=merge_role_warnings(expired_warnings, tx_expired_warnings, unassign_warnings, assign_warnings),
    )
