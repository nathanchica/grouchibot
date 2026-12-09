import asyncio
import logging
from dataclasses import dataclass
from typing import Literal

import discord
from discord.ext import commands

from data.common.errors import DuplicateRecordError
from data.fame.mutations import decrement_users_fame, increment_users_fame
from data.fame.queries import has_fame_transaction
from data.fame.types import UserFameTotalsPage
from data.fame.validators import build_mention_idempotency_key
from services.common import get_embed_color, resolve_now
from services.context import GuildContext
from services.errors import is_database_error
from services.fame.common import (
    FameActionSpec,
    FameProfileSummary,
    ResolvedFameReactionEmoji,
    get_user_fame_summary,
    load_server_fame_board_page,
    resolve_fame_join_emoji,
)
from services.fame.errors import FameError, FameErrorCode
from services.fame.parser import (
    FameMentionParseResult,
    parse_fame_check_args,
    parse_fame_mention_args,
)
from utils.lock import KeyedAsyncLock
from utils.user import resolve_display_names

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class MentionFameResult:
    """Outcome of processing a `@bot fame` or `@bot defame` mention command."""

    status: Literal["already_executed", "show_usage", "rejected", "error", "success"]
    error: FameError | None = None
    parsed: FameMentionParseResult | None = None
    join_emoji: ResolvedFameReactionEmoji | None = None


@dataclass(frozen=True, slots=True)
class MentionFameCheckResult:
    """Outcome of processing a `@bot fame check @user` mention command."""

    status: Literal["rejected", "error", "success"]
    error: FameError | None = None
    target: discord.Member | None = None
    summary: FameProfileSummary | None = None


@dataclass(frozen=True, slots=True)
class MentionFameBoardResult:
    """Outcome of processing a `@bot fame board` mention command."""

    status: Literal["rejected", "error", "success"]
    error: FameError | None = None
    page: UserFameTotalsPage | None = None
    display_names: dict[str, str] | None = None
    embed_color: int | None = None


async def execute_mention_fame(
    *,
    mention_locks: KeyedAsyncLock[tuple[int, int]],
    context: commands.Context,
    args: str | None,
    spec: FameActionSpec,
) -> MentionFameResult:
    """Runs idempotency locking, argument parsing, batch fame mutation, and emoji resolution."""
    ctx = GuildContext.from_command(context=context)
    source_message_id = context.message.id

    async with mention_locks.acquire((ctx.guild_id, source_message_id)):
        already_executed = await has_fame_transaction(
            server_id=ctx.guild_id,
            idempotency_key=build_mention_idempotency_key(message_id=source_message_id),
        )
        if already_executed:
            return MentionFameResult(status="already_executed")

        if args is None or not args.strip():
            return MentionFameResult(status="show_usage")

        parsed = await parse_fame_mention_args(context=context, args=args, action=spec.action)
        if not parsed.success:
            return MentionFameResult(status="rejected", error=parsed.error)

        actor_id = context.author.id
        receiver_ids = [member.id for member in parsed.targets]
        if actor_id in receiver_ids:
            return MentionFameResult(status="rejected", error=FameError.self_fame(action=spec.action))

        curr_time = resolve_now(now=ctx.now)
        try:
            if spec.delta >= 0:
                await increment_users_fame(
                    server_id=ctx.guild_id,
                    giver_id=actor_id,
                    receiver_ids=receiver_ids,
                    source=spec.source,
                    curr_time=curr_time,
                    amount=spec.delta,
                    source_id=source_message_id,
                )
            else:
                await decrement_users_fame(
                    server_id=ctx.guild_id,
                    giver_id=actor_id,
                    receiver_ids=receiver_ids,
                    source=spec.source,
                    curr_time=curr_time,
                    amount=-spec.delta,
                    source_id=source_message_id,
                )
        except DuplicateRecordError:
            return MentionFameResult(status="already_executed")
        except FameError as err:
            if err.code is FameErrorCode.DUPLICATE_ACTION:
                return MentionFameResult(status="already_executed")
            return MentionFameResult(status="rejected", error=err)
        except Exception as err:
            if is_database_error(exc=err):
                raise
            logger.exception("Failed to %s fame for targets %s via mention command", spec.action, receiver_ids)
            return MentionFameResult(status="error")

        join_emoji = await resolve_fame_join_emoji(ctx=ctx) if spec.include_join_in_reaction else None
        return MentionFameResult(
            status="success",
            parsed=parsed,
            join_emoji=join_emoji,
        )


async def execute_mention_fame_check(
    *,
    context: commands.Context,
    args: str | None,
) -> MentionFameCheckResult:
    """Validates target mention and loads the member's fame summary for `@bot fame check`."""
    parsed = await parse_fame_check_args(context=context, args=args)
    if not parsed.success or parsed.target is None:
        return MentionFameCheckResult(status="rejected", error=parsed.error)

    ctx = GuildContext.from_command(context=context)
    try:
        summary = await get_user_fame_summary(
            ctx=ctx,
            user=parsed.target,
        )
    except Exception as err:
        if is_database_error(exc=err):
            raise
        logger.exception("Failed to check fame for user %s via mention command", parsed.target.id)
        return MentionFameCheckResult(status="error")

    return MentionFameCheckResult(
        status="success",
        target=parsed.target,
        summary=summary,
    )


async def execute_mention_fame_board(
    *,
    context: commands.Context,
    extra: str | None = None,
    page_size: int = 25,
) -> MentionFameBoardResult:
    """Validates arguments, loads server fame board entries, and resolves page 1 display names."""
    if page_size <= 0:
        raise ValueError("page_size must be positive")

    if getattr(context, "guild", None) is None:
        return MentionFameBoardResult(status="rejected", error=FameError.guild_only())

    if extra is not None and extra.strip():
        return MentionFameBoardResult(
            status="rejected",
            error=FameError.parse(code=FameErrorCode.PARSE_INVALID_BOARD_USAGE, action="board"),
        )

    ctx = GuildContext.from_command(context=context)
    try:
        board_page, embed_color = await asyncio.gather(
            load_server_fame_board_page(
                server_id=ctx.guild_id,
                page=0,
                page_size=page_size,
                curr_time=ctx.now,
            ),
            get_embed_color(guild_id=ctx.guild_id),
        )
    except Exception as err:
        if is_database_error(exc=err):
            raise
        logger.exception("Failed to load fame board in server %s", ctx.guild_id)
        return MentionFameBoardResult(status="error")

    first_page_ids = [entry.user_id for entry in board_page.entries]
    display_names = await resolve_display_names(
        guild=ctx.guild,
        bot=ctx.bot,
        user_ids=first_page_ids,
    )
    return MentionFameBoardResult(
        status="success",
        page=board_page,
        display_names=display_names,
        embed_color=embed_color,
    )
