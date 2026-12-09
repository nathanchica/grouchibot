import logging
from dataclasses import dataclass

import discord

from data.common.errors import DuplicateRecordError
from data.fame.constants import FameSource
from data.fame.mutations import (
    decrement_users_fame,
    increment_users_fame,
    set_users_fame,
)
from services.common import authorize_server_admin, resolve_now
from services.context import GuildContext, UserTarget, resolve_user_target_id
from services.fame.common import FameActionSpec, ResolvedFameReactionEmoji, resolve_fame_join_emoji
from services.fame.errors import FameError

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class FameActionResult:
    """Outcome of a single-target raise/drop fame command."""

    new_totals: dict[int, int]
    join_emoji: ResolvedFameReactionEmoji | None = None


@dataclass(frozen=True, slots=True)
class AdminSetFameResult:
    """Outcome of an admin `/fame set` command."""

    new_total: int
    embed_color: int


async def adjust_user_fame(
    *,
    ctx: GuildContext,
    actor: UserTarget,
    target: UserTarget,
    spec: FameActionSpec,
) -> FameActionResult:
    """Applies a single-target fame adjustment and resolves join-in emoji metadata when needed."""
    actor_id = resolve_user_target_id(target=actor)
    target_id = resolve_user_target_id(target=target)
    if actor_id == target_id:
        raise FameError.self_fame(action=spec.action)

    curr_time = resolve_now(now=ctx.now)

    try:
        if spec.delta >= 0:
            new_totals = await increment_users_fame(
                server_id=ctx.guild_id,
                giver_id=actor_id,
                receiver_ids=[target_id],
                source=spec.source,
                curr_time=curr_time,
                amount=spec.delta,
            )
        else:
            new_totals = await decrement_users_fame(
                server_id=ctx.guild_id,
                giver_id=actor_id,
                receiver_ids=[target_id],
                source=spec.source,
                curr_time=curr_time,
                amount=-spec.delta,
            )
    except DuplicateRecordError as err:
        raise FameError.duplicate_action(source=spec.source, target_ids=[target_id]) from err

    join_emoji = await resolve_fame_join_emoji(ctx=ctx) if spec.include_join_in_reaction else None
    return FameActionResult(
        new_totals=new_totals,
        join_emoji=join_emoji,
    )


async def set_user_fame_as_admin(
    *,
    ctx: GuildContext,
    actor: discord.User | discord.Member,
    target: UserTarget,
    new_fame: int,
) -> AdminSetFameResult:
    """Authorizes server admin access and sets `target`'s fame level."""
    target_id = resolve_user_target_id(target=target)
    config = await authorize_server_admin(
        guild_id=ctx.guild_id,
        user=actor,
    )

    curr_time = resolve_now(now=ctx.now)
    new_totals = await set_users_fame(
        server_id=ctx.guild_id,
        giver_id=actor.id,
        fame_by_user_id={target_id: new_fame},
        source=FameSource.FAME_SET_COMMAND,
        curr_time=curr_time,
    )
    return AdminSetFameResult(
        new_total=new_totals[target_id],
        embed_color=config.embed_color.hex_value,
    )
