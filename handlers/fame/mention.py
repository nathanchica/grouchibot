import logging
from collections.abc import Sequence
from contextlib import nullcontext

import discord
from discord.ext import commands

from data.metrics.constants import MetricOutcome
from domain.fame.errors import FameError
from domain.fame.models import FameActionSpec
from handlers.common import (
    mark_mention_command_succeeded,
    reply_mention_usage,
    set_command_metric_outcome,
    validate_mention_guild,
)
from services.context import GuildContext
from services.fame.common import persist_fame_message_safely
from services.fame.mentions import (
    MentionFameResult,
    execute_mention_fame,
    execute_mention_fame_board,
    execute_mention_fame_check,
)
from utils.constants import GENERIC_ERROR
from utils.documentation import CommandDoc
from utils.interactions import send_non_pinging_reply
from utils.lock import KeyedAsyncLock
from views.context import ViewContext
from views.fame.board_image import build_fame_board_payload
from views.fame.board_view import FameBoardView
from views.fame.formatting import (
    FAME_BOARD_PAGE_SIZE,
    build_fame_check_embed,
    format_fame_error_message,
    format_fame_reply_message,
)

logger = logging.getLogger(__name__)


async def _send_fame_mention_failure(
    *,
    context: commands.Context,
    status: str,
    error: FameError | None,
) -> None:
    """Replies with a formatted fame error or generic fallback for rejected/failed mention outcomes."""
    set_command_metric_outcome(
        target=context,
        outcome=MetricOutcome.REJECTED if status == "rejected" else MetricOutcome.ERROR,
    )
    message = format_fame_error_message(error=error) if status == "rejected" and error is not None else GENERIC_ERROR
    await send_non_pinging_reply(context=context, message=message)


async def _run_mention_fame_and_reply(
    *,
    mention_locks: KeyedAsyncLock[tuple[int, int]],
    context: commands.Context,
    args: str | None,
    spec: FameActionSpec,
) -> tuple[MentionFameResult, discord.Message | None, bool]:
    """Executes the fame mention command, sends the reply, and persists join-in tracking when enabled."""
    outcome = await execute_mention_fame(
        mention_locks=mention_locks,
        context=context,
        args=args,
        spec=spec,
    )
    if outcome.status != "success" or outcome.parsed is None:
        return outcome, None, False

    mark_mention_command_succeeded(context=context)
    reply_text = format_fame_reply_message(
        actor_id=context.author.id,
        target_ids=[member.id for member in outcome.parsed.targets],
        action_past=spec.action_past,
        emoji_display=outcome.join_emoji.emoji_display if outcome.join_emoji is not None else None,
        join_count=0,
    )
    sent = await send_non_pinging_reply(context=context, message=reply_text)
    if outcome.join_emoji is None:
        return outcome, sent, False

    persisted = await persist_fame_message_safely(
        ctx=GuildContext.from_command(context=context),
        message_id=context.message.id,
        reply_message_id=sent.id if sent is not None else None,
        channel_id=context.channel.id,
        actor_id=context.author.id,
        target_ids=[member.id for member in outcome.parsed.all_targets],
        reaction_emoji=outcome.join_emoji.reaction_emoji,
        emoji_display=outcome.join_emoji.emoji_display,
    )
    return outcome, sent, persisted


async def _seed_fame_join_reaction(
    *,
    message: discord.Message,
    guild_id: int,
    react_arg: discord.Emoji | str,
) -> None:
    """Best-effort seeds the initial join-in reaction on the author's `@bot fame` message."""
    try:
        await message.add_reaction(react_arg)
    except discord.HTTPException as err:
        logger.warning(
            "Failed to add initial fame reaction on message %s in server %s (status=%s)",
            message.id,
            guild_id,
            err.status,
        )


async def _strip_unpersisted_join_prompt(
    *,
    sent: discord.Message | None,
    guild_id: int,
    actor_id: int,
    target_ids: Sequence[int],
    action_past: str,
) -> None:
    """Best-effort strips the join-in prompt from the bot reply when DB persistence failed."""
    if sent is None:
        return
    fallback_content = format_fame_reply_message(
        actor_id=actor_id,
        target_ids=target_ids,
        action_past=action_past,
        emoji_display=None,
        join_count=0,
    )
    try:
        await sent.edit(
            content=fallback_content,
            allowed_mentions=discord.AllowedMentions.none(),
        )
    except discord.HTTPException as err:
        logger.warning(
            "Failed to strip unpersisted fame reaction prompt on message %s in server %s (status=%s)",
            sent.id,
            guild_id,
            err.status,
        )


async def handle_mention_fame(
    *,
    bot: commands.Bot,
    mention_locks: KeyedAsyncLock[tuple[int, int]],
    context: commands.Context,
    args: str | None,
    spec: FameActionSpec,
    doc: CommandDoc,
    command_path: str,
    message_locks: KeyedAsyncLock[int] | None = None,
) -> None:
    """Handles `@bot fame` and `@bot defame` mention commands for 1-50 targets."""
    if not await validate_mention_guild(context=context):
        return
    ctx = GuildContext.from_command(context=context)

    lock_cm = (
        message_locks.acquire(context.message.id)
        if spec.include_join_in_reaction and message_locks is not None
        else nullcontext()
    )
    async with lock_cm:
        outcome, sent, persisted = await _run_mention_fame_and_reply(
            mention_locks=mention_locks,
            context=context,
            args=args,
            spec=spec,
        )

    if outcome.status == "already_executed":
        mark_mention_command_succeeded(context=context)
        return
    if outcome.status == "show_usage":
        await reply_mention_usage(bot=bot, context=context, doc=doc, command_path=command_path)
        return
    if outcome.status != "success" or outcome.parsed is None:
        await _send_fame_mention_failure(context=context, status=outcome.status, error=outcome.error)
        return

    if outcome.join_emoji is None:
        return

    if persisted:
        await _seed_fame_join_reaction(
            message=context.message,
            guild_id=ctx.guild_id,
            react_arg=outcome.join_emoji.react_arg,
        )
        return

    await _strip_unpersisted_join_prompt(
        sent=sent,
        guild_id=ctx.guild_id,
        actor_id=context.author.id,
        target_ids=[member.id for member in outcome.parsed.targets],
        action_past=spec.action_past,
    )


async def handle_mention_fame_check(
    *,
    context: commands.Context,
    args: str | None,
) -> None:
    """Handles `@bot fame check @user` mention commands."""
    if not await validate_mention_guild(context=context):
        return

    outcome = await execute_mention_fame_check(
        context=context,
        args=args,
    )
    if outcome.status != "success" or outcome.target is None or outcome.summary is None:
        await _send_fame_mention_failure(context=context, status=outcome.status, error=outcome.error)
        return

    embed = build_fame_check_embed(
        target=outcome.target,
        total_fame=outcome.summary.total_fame,
        embed_color=outcome.summary.embed_color,
    )
    sent = await send_non_pinging_reply(context=context, embed=embed)
    if sent is not None:
        mark_mention_command_succeeded(context=context)


async def handle_mention_fame_board(
    *,
    bot: commands.Bot,
    context: commands.Context,
    extra: str | None = None,
) -> None:
    """Handles `@bot fame board` mention commands with paginated or single-page graphic output."""
    if not await validate_mention_guild(context=context):
        return

    outcome = await execute_mention_fame_board(
        context=context,
        extra=extra,
        page_size=FAME_BOARD_PAGE_SIZE,
    )
    if outcome.status != "success" or outcome.page is None or outcome.embed_color is None:
        await _send_fame_mention_failure(context=context, status=outcome.status, error=outcome.error)
        return

    payload = await build_fame_board_payload(
        board_page=outcome.page,
        profiles=outcome.profiles,
        embed_color=outcome.embed_color,
        guild=context.guild,
    )
    if outcome.page.total_pages <= 1:
        sent = await send_non_pinging_reply(
            context=context,
            embed=payload.embed,
            file=payload.file,
        )
        if sent is not None:
            mark_mention_command_succeeded(context=context)
        return

    view = FameBoardView(
        view_ctx=ViewContext.from_command(
            context=context,
            bot=bot,
            embed_color=outcome.embed_color,
        ),
        board_page=outcome.page,
        profiles=outcome.profiles,
    )
    sent = await send_non_pinging_reply(
        context=context,
        embed=payload.embed,
        file=payload.file,
        view=view,
    )
    if sent is None:
        view.stop()
        return
    view.message = sent
    mark_mention_command_succeeded(context=context)
