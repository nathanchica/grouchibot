from collections.abc import Sequence

import discord

from data.common.errors import PartyLeaderCapacityError
from data.rotation.mutations.roster import create_rotation_leaders, delete_rotation_leaders
from services.common import resolve_now
from services.context import GuildContext, UserTarget, resolve_user_target_id
from services.rotation.errors import RotationError
from services.rotation.rotations import (
    ensure_rotation_leader_or_admin,
    load_rotation,
    raise_rotation_not_found,
    to_rotation_ctx,
)
from services.rotation.types import (
    DemoteRotationLeadersOutcome,
    PromoteRotationLeadersOutcome,
    RotationRef,
)
from services.rotation.validation import resolve_rotation_guild_member_targets
from utils.user import is_bot_or_system_user


async def promote_rotation_leaders(
    *,
    ctx: GuildContext,
    actor: discord.User | discord.Member,
    rotation: RotationRef,
    targets: Sequence[discord.Member],
) -> PromoteRotationLeadersOutcome:
    """Promotes one or more guild members to rotation leader without requiring roster membership."""
    deduped_ids, _ = resolve_rotation_guild_member_targets(
        targets=targets,
        guild_id=ctx.guild_id,
        action="promote",
    )
    rotation_ctx = to_rotation_ctx(ctx=ctx)

    async with rotation_ctx.locks.acquire(rotation_ctx.guild_id):
        loaded = await load_rotation(ctx=rotation_ctx, rotation=rotation, action="promote")
        await ensure_rotation_leader_or_admin(ctx=rotation_ctx, rotation=loaded, actor=actor, action="promote")
        try:
            res = await create_rotation_leaders(
                rotation_id=loaded.id,
                server_id=rotation_ctx.guild_id,
                user_ids=deduped_ids,
                curr_time=resolve_now(curr_time=rotation_ctx.curr_time),
            )
        except PartyLeaderCapacityError as err:
            raise RotationError.leader_capacity_reached(
                max_leaders=err.max_leaders,
                current_count=err.current_count,
                requested_count=err.requested_count,
            ) from err

        if res is None:
            raise_rotation_not_found(rotation=rotation, action="promote")

    return PromoteRotationLeadersOutcome(
        rotation=res.rotation,
        promoted_user_ids=res.created_user_ids,
        skipped_leader_ids=res.skipped_user_ids,
    )


async def demote_rotation_leaders(
    *,
    ctx: GuildContext,
    actor: discord.User | discord.Member,
    rotation: RotationRef,
    targets: Sequence[UserTarget],
) -> DemoteRotationLeadersOutcome:
    """Removes rotation leader status from one or more users (supporting departed leaders)."""
    if not targets:
        raise ValueError("targets must contain at least one target")

    deduped_ids: list[int] = []
    seen_ids: set[int] = set()
    for target in targets:
        resolved_id = resolve_user_target_id(target=target)
        if not isinstance(target, int) and is_bot_or_system_user(target):
            raise RotationError.bot_target(user=target, action="demote")
        if resolved_id not in seen_ids:
            seen_ids.add(resolved_id)
            deduped_ids.append(resolved_id)

    rotation_ctx = to_rotation_ctx(ctx=ctx)
    async with rotation_ctx.locks.acquire(rotation_ctx.guild_id):
        loaded = await load_rotation(ctx=rotation_ctx, rotation=rotation, action="demote")
        await ensure_rotation_leader_or_admin(ctx=rotation_ctx, rotation=loaded, actor=actor, action="demote")
        res = await delete_rotation_leaders(
            rotation_id=loaded.id,
            server_id=rotation_ctx.guild_id,
            user_ids=deduped_ids,
            curr_time=resolve_now(curr_time=rotation_ctx.curr_time),
        )
        if res is None:
            raise_rotation_not_found(rotation=rotation, action="demote")

    became_leaderless = bool(res.deleted_user_ids) and len(res.rotation.party.leader_ids) == 0
    return DemoteRotationLeadersOutcome(
        rotation=res.rotation,
        demoted_user_ids=res.deleted_user_ids,
        skipped_non_leader_ids=res.skipped_user_ids,
        became_leaderless=became_leaderless,
    )
