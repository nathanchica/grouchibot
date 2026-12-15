import asyncio
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Final, Literal

import discord

from data.fame.constants import DEFAULT_FAME_BOARD_LOOKBACK, DEFAULT_FAME_BOARD_PAGE_SIZE, FameSource
from data.fame.mutations import create_fame_message
from data.fame.queries import get_user_fame_total, get_user_fame_totals
from data.fame.types import UserFameTotalsPage
from data.server_config.queries import get_server_config
from services.common import get_embed_color, resolve_now
from services.context import GuildContext, UserTarget, resolve_user_target_id
from services.fame.errors import FameError
from utils.user import ResolvedUserProfile, resolve_user_profiles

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
    include_join_in_reaction=False,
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
class FameBoardLoadResult:
    """Loaded fame board page, resolved user profiles, and server embed color."""

    page: UserFameTotalsPage
    profiles: dict[str, ResolvedUserProfile]
    embed_color: int


@dataclass(frozen=True, slots=True)
class ResolvedFameReactionEmoji:
    """Resolved emoji metadata for fame reply prompt text, persistence, and author-message `add_reaction`."""

    reaction_emoji: str
    emoji_display: str
    react_arg: discord.Emoji | str


def get_available_guild_emoji(
    *,
    guild: discord.Guild | None,
    emoji_id: str,
) -> discord.Emoji | None:
    """Returns the guild's custom emoji for numeric `emoji_id` when cached and available."""
    if guild is None or not emoji_id.isdigit():
        return None
    guild_emoji = guild.get_emoji(int(emoji_id))
    if guild_emoji is not None and getattr(guild_emoji, "available", True) is not False:
        return guild_emoji
    return None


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
        config = await get_server_config(server_id=ctx.guild_id)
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
        guild_emoji = get_available_guild_emoji(guild=guild, emoji_id=fame_emoji_id)
        if guild_emoji is not None:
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
    reply_message_id: int | None = None,
) -> bool:
    """Persists a tracked `FameMessage`, logging and returning False on DB errors without failing the command."""
    curr_time = resolve_now(curr_time=ctx.curr_time)
    try:
        await create_fame_message(
            message_id=message_id,
            server_id=ctx.guild_id,
            channel_id=channel_id,
            actor_id=actor_id,
            target_ids=target_ids,
            reaction_emoji=reaction_emoji,
            emoji_display=emoji_display,
            curr_time=curr_time,
            reply_message_id=reply_message_id,
        )
        return True
    except Exception:
        logger.exception(
            "Failed to persist fame message %s for targets %s in server %s",
            message_id,
            target_ids,
            ctx.guild_id,
        )
        return False


async def _load_user_fame_total(*, ctx: GuildContext, user_id: int) -> int:
    total = await get_user_fame_total(
        server_id=ctx.guild_id,
        user_id=user_id,
    )
    return 0 if total is None else total.total_fame


async def get_user_fame_summary(
    *,
    ctx: GuildContext,
    user: UserTarget,
) -> FameProfileSummary:
    """Concurrently loads a member's fame profile and the server's embed color."""
    user_id = resolve_user_target_id(target=user)
    total_fame, embed_color = await asyncio.gather(
        _load_user_fame_total(ctx=ctx, user_id=user_id),
        get_embed_color(guild_id=ctx.guild_id),
    )
    return FameProfileSummary(
        total_fame=total_fame,
        embed_color=embed_color,
    )


async def load_server_fame_board_page(
    *,
    server_id: int | str,
    page: int = 0,
    page_size: int = DEFAULT_FAME_BOARD_PAGE_SIZE,
    curr_time: datetime | None = None,
) -> UserFameTotalsPage:
    """Loads one paginated server fame leaderboard page from PostgreSQL."""
    return await get_user_fame_totals(
        server_id=server_id,
        curr_time=resolve_now(curr_time=curr_time),
        page=page,
        page_size=page_size,
        lookback=DEFAULT_FAME_BOARD_LOOKBACK,
    )


async def load_server_fame_board(
    *,
    ctx: GuildContext,
    page: int = 0,
    page_size: int = DEFAULT_FAME_BOARD_PAGE_SIZE,
) -> FameBoardLoadResult:
    """Concurrently loads a server fame board page and embed color, then resolves page user profiles."""
    if page_size <= 0:
        raise ValueError("page_size must be positive")

    board_page, embed_color = await asyncio.gather(
        load_server_fame_board_page(
            server_id=ctx.guild_id,
            page=page,
            page_size=page_size,
            curr_time=ctx.curr_time,
        ),
        get_embed_color(guild_id=ctx.guild_id),
    )
    profiles = await resolve_user_profiles(
        guild=ctx.guild,
        bot=ctx.bot,
        user_ids=[entry.user_id for entry in board_page.entries],
    )
    return FameBoardLoadResult(
        page=board_page,
        profiles=profiles,
        embed_color=embed_color,
    )
