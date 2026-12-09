import asyncio
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final, Literal

import discord
from motor.motor_asyncio import AsyncIOMotorDatabase

from data.common.validators import ensure_utc_datetime
from data.config.queries import get_server_config as pg_get_server_config
from data.fame.constants import DEFAULT_FAME_BOARD_LOOKBACK
from data.fame.mutations import create_fame_message as pg_create_fame_message
from data.fame.queries import get_user_fame_total as pg_get_user_fame_total
from data.fame.queries import get_user_fame_totals as pg_get_user_fame_totals
from db.constants import FameSource
from db.fame import FameBoardPage
from services.common import get_embed_color
from services.context import GuildContext, UserTarget, resolve_user_target_id
from services.data_adapters import to_fame_board_page
from services.fame.errors import FameError

logger = logging.getLogger(__name__)

DEFAULT_FAME_JOIN_EMOJI: Final[str] = "👍"

FameAction = Literal["raise", "drop"]


@dataclass(frozen=True, slots=True)
class FameActionSpec:
    """Immutable configuration bundling the action verb, past tense, delta, and audit source."""

    action: FameAction
    action_past: str
    delta: int
    source: FameSource
    include_join_in_reaction: bool = False


SLASH_RAISE_FAME: Final[FameActionSpec] = FameActionSpec(
    action="raise",
    action_past="raised",
    delta=1,
    source=FameSource.FAME_RAISE_COMMAND,
    include_join_in_reaction=True,
)
SLASH_DROP_FAME: Final[FameActionSpec] = FameActionSpec(
    action="drop",
    action_past="dropped",
    delta=-1,
    source=FameSource.FAME_DROP_COMMAND,
    include_join_in_reaction=False,
)
MENTION_RAISE_FAME: Final[FameActionSpec] = FameActionSpec(
    action="raise",
    action_past="raised",
    delta=1,
    source=FameSource.FAME_MENTION_COMMAND,
    include_join_in_reaction=True,
)
MENTION_DROP_FAME: Final[FameActionSpec] = FameActionSpec(
    action="drop",
    action_past="dropped",
    delta=-1,
    source=FameSource.DEFAME_MENTION_COMMAND,
    include_join_in_reaction=False,
)


@dataclass(frozen=True, slots=True)
class FameProfileSummary:
    """Resolved fame total and server embed color for `/fame check`."""

    total_fame: int
    embed_color: int


@dataclass(frozen=True, slots=True)
class ResolvedFameReactionEmoji:
    """Resolved emoji metadata for bot fame reply text, persistence, and `add_reaction`."""

    reaction_emoji: str
    emoji_display: str
    react_arg: discord.Emoji | str


def validate_fame_target(
    *,
    actor_id: int,
    target_id: int,
    target_is_bot: bool,
    allow_self: bool = False,
    action: str = "raise",
    target_is_system: bool = False,
) -> None:
    """Validates single-target fame rules, raising a `FameError` when disallowed."""
    if not allow_self and target_id == actor_id:
        raise FameError.self_fame(action=action)

    if target_is_bot or target_is_system:
        raise FameError.bot_target(
            action=action,
            is_system=target_is_system and not target_is_bot,
        )


def _default_join_emoji() -> ResolvedFameReactionEmoji:
    return ResolvedFameReactionEmoji(
        reaction_emoji=DEFAULT_FAME_JOIN_EMOJI,
        emoji_display=DEFAULT_FAME_JOIN_EMOJI,
        react_arg=DEFAULT_FAME_JOIN_EMOJI,
    )


async def resolve_fame_join_emoji(*, ctx: GuildContext) -> ResolvedFameReactionEmoji:
    """Resolves the configured fame emoji for `ctx.guild_id`, falling back to `👍` if unset or unavailable."""
    try:
        config = await pg_get_server_config(server_id=ctx.guild_id)
    except Exception:
        logger.warning(
            "Failed to load server config fame emoji for server %s; falling back to %s",
            ctx.guild_id,
            DEFAULT_FAME_JOIN_EMOJI,
            exc_info=True,
        )
        return _default_join_emoji()

    fame_emoji_id = config.fame_emoji_id
    if fame_emoji_id is None:
        return _default_join_emoji()

    if fame_emoji_id.isdigit():
        guild = ctx.guild
        if guild is None and ctx.bot is not None:
            guild = ctx.bot.get_guild(ctx.guild_id)
        guild_emoji = guild.get_emoji(int(fame_emoji_id)) if guild is not None else None
        if guild_emoji is not None and getattr(guild_emoji, "available", True) is not False:
            return ResolvedFameReactionEmoji(
                reaction_emoji=fame_emoji_id,
                emoji_display=str(guild_emoji),
                react_arg=guild_emoji,
            )
        return _default_join_emoji()

    return ResolvedFameReactionEmoji(
        reaction_emoji=fame_emoji_id,
        emoji_display=fame_emoji_id,
        react_arg=fame_emoji_id,
    )


async def persist_fame_message_safely(
    *,
    ctx: GuildContext,
    message_id: int,
    channel_id: int,
    actor_id: int,
    target_ids: Sequence[int],
    reaction_emoji: str,
    emoji_display: str,
) -> bool:
    """Persists a tracked `FameMessage`, logging and returning False on DB errors without failing the command."""
    curr_time = datetime.now(UTC) if ctx.now is None else ensure_utc_datetime(ctx.now)
    try:
        await pg_create_fame_message(
            message_id=message_id,
            server_id=ctx.guild_id,
            channel_id=channel_id,
            actor_id=actor_id,
            target_ids=target_ids,
            reaction_emoji=reaction_emoji,
            emoji_display=emoji_display,
            curr_time=curr_time,
        )
        return True
    except Exception:
        logger.exception(
            "Failed to persist fame message %s for targets %s in server %s",
            message_id,
            target_ids,
            ctx.server_id,
        )
        return False


async def _load_user_fame_total(*, ctx: GuildContext, user_id: int) -> int:
    pg_total = await pg_get_user_fame_total(
        server_id=ctx.guild_id,
        user_id=user_id,
    )
    return 0 if pg_total is None else pg_total.total_fame


async def get_user_fame_summary(
    *,
    ctx: GuildContext,
    user: UserTarget,
) -> FameProfileSummary:
    """Concurrently loads a member's fame profile and the server's embed color."""
    user_id = resolve_user_target_id(target=user)
    total_fame, embed_color = await asyncio.gather(
        _load_user_fame_total(ctx=ctx, user_id=user_id),
        get_embed_color(db=ctx.db, guild_id=ctx.guild_id, use_postgres=True),
    )
    return FameProfileSummary(
        total_fame=total_fame,
        embed_color=embed_color,
    )


async def load_server_fame_board_page(
    *,
    db: AsyncIOMotorDatabase | None = None,
    server_id: int | str,
    page: int = 0,
    page_size: int = 25,
    curr_time: datetime | None = None,
) -> FameBoardPage:
    """Loads one paginated server fame leaderboard page from PostgreSQL."""
    del db
    resolved_time = datetime.now(UTC) if curr_time is None else ensure_utc_datetime(curr_time)
    pg_page = await pg_get_user_fame_totals(
        server_id=server_id,
        curr_time=resolved_time,
        page=page,
        page_size=page_size,
        lookback=DEFAULT_FAME_BOARD_LOOKBACK,
    )
    return to_fame_board_page(page=pg_page)
