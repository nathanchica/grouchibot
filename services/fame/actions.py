import logging
from dataclasses import dataclass
from datetime import UTC, datetime

import discord

from data.common.errors import DuplicateRecordError as PgDuplicateRecordError
from data.common.validators import ensure_utc_datetime
from data.fame.constants import FameSource as PgFameSource
from data.fame.mutations import (
    decrement_users_fame as pg_decrement_users_fame,
)
from data.fame.mutations import (
    increment_users_fame as pg_increment_users_fame,
)
from data.fame.mutations import (
    set_users_fame as pg_set_users_fame,
)
from services.common import authorize_server_admin
from services.context import GuildContext, UserTarget, resolve_user_target_id
from services.fame.common import FameActionSpec, ResolvedFameReactionEmoji, resolve_fame_join_emoji
from services.fame.errors import FameError

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class FameActionResult:
    """Outcome of a single-target raise/drop fame command."""

    new_totals: dict[str, int]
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

    target_id_str = str(target_id)
    curr_time = datetime.now(UTC) if ctx.now is None else ensure_utc_datetime(ctx.now)

    try:
        if spec.delta >= 0:
            pg_totals = await pg_increment_users_fame(
                server_id=ctx.guild_id,
                giver_id=actor_id,
                receiver_ids=[target_id],
                source=spec.source.value,
                curr_time=curr_time,
                amount=spec.delta,
            )
        else:
            pg_totals = await pg_decrement_users_fame(
                server_id=ctx.guild_id,
                giver_id=actor_id,
                receiver_ids=[target_id],
                source=spec.source.value,
                curr_time=curr_time,
                amount=-spec.delta,
            )
        new_totals = {str(uid): total for uid, total in pg_totals.items()}
    except PgDuplicateRecordError as err:
        raise FameError.duplicate_action(source=spec.source, target_ids=[target_id_str]) from err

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
        db=ctx.db,
        guild_id=ctx.guild_id,
        user=actor,
        use_postgres=True,
    )

    target_id_str = str(target_id)
    curr_time = datetime.now(UTC) if ctx.now is None else ensure_utc_datetime(ctx.now)
    pg_totals = await pg_set_users_fame(
        server_id=ctx.guild_id,
        giver_id=actor.id,
        fame_by_user_id={target_id: new_fame},
        source=PgFameSource.FAME_SET_COMMAND,
        curr_time=curr_time,
    )
    new_totals = {str(uid): total for uid, total in pg_totals.items()}
    return AdminSetFameResult(
        new_total=new_totals[target_id_str],
        embed_color=config.embed_color.hex_value,
    )
