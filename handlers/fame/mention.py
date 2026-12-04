from discord.ext import commands
from motor.motor_asyncio import AsyncIOMotorDatabase

from db.constants import FameSource
from handlers.common import mark_mention_command_succeeded, reply_mention_usage, validate_mention_guild
from services.fame.errors import FameError
from services.fame.mentions import (
    execute_mention_fame,
    execute_mention_fame_board,
    execute_mention_fame_check,
)
from services.fame.parser import FameAction
from utils.constants import GENERIC_ERROR
from utils.documentation import CommandDoc
from utils.interactions import send_non_pinging_reply
from utils.lock import KeyedAsyncLock
from views.fame.board_view import FameBoardView
from views.fame.card import FameActionView
from views.fame.formatting import (
    FAME_BOARD_PAGE_SIZE,
    build_fame_board_table_embed,
    build_fame_check_embed,
    format_fame_error_message,
)


async def _send_fame_mention_failure(
    *,
    context: commands.Context,
    status: str,
    error: FameError | None,
) -> None:
    """Replies with a formatted fame error or generic fallback for rejected/failed mention outcomes."""
    message = format_fame_error_message(error=error) if status == "rejected" and error is not None else GENERIC_ERROR
    await send_non_pinging_reply(context=context, message=message)


async def handle_mention_fame(
    *,
    bot: commands.Bot,
    mention_locks: KeyedAsyncLock[tuple[str, str]],
    context: commands.Context,
    args: str | None,
    action: FameAction,
    action_past: str,
    delta: int,
    source: FameSource,
    doc: CommandDoc,
    command_path: str,
) -> None:
    """Handles `@bot fame` and `@bot defame` mention commands for 1-50 targets."""
    if not await validate_mention_guild(context=context):
        return

    outcome = await execute_mention_fame(
        db=bot.db,
        mention_locks=mention_locks,
        context=context,
        args=args,
        action=action,
        delta=delta,
        source=source,
    )

    if outcome.status == "already_executed":
        mark_mention_command_succeeded(context=context)
        return
    if outcome.status == "show_usage":
        await reply_mention_usage(bot=bot, context=context, doc=doc, command_path=command_path)
        return
    if outcome.status != "success" or outcome.parsed is None or outcome.embed_color is None:
        await _send_fame_mention_failure(context=context, status=outcome.status, error=outcome.error)
        return

    mark_mention_command_succeeded(context=context)

    view = FameActionView(
        db=bot.db,
        actor=context.author,
        targets=outcome.parsed.targets,
        action=action,
        action_past=action_past,
        delta=delta,
        include_actor=outcome.parsed.include_actor,
        card_id=outcome.card_id,
        avatar_filename=outcome.avatar_file.filename if outcome.avatar_file is not None else None,
        message=outcome.parsed.message,
        embed_color=outcome.embed_color,
    )
    view.message = await send_non_pinging_reply(
        context=context,
        view=view,
        file=outcome.avatar_file,
    )


async def handle_mention_fame_check(
    *,
    db: AsyncIOMotorDatabase | None,
    context: commands.Context,
    args: str | None,
) -> None:
    """Handles `@bot fame check @user` mention commands."""
    if not await validate_mention_guild(context=context):
        return

    outcome = await execute_mention_fame_check(
        db=db,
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
    """Handles `@bot fame board` mention commands with paginated or single-page embed output."""
    if not await validate_mention_guild(context=context):
        return

    outcome = await execute_mention_fame_board(
        db=bot.db,
        context=context,
        extra=extra,
        page_size=FAME_BOARD_PAGE_SIZE,
    )
    if outcome.status != "success" or outcome.page is None or outcome.embed_color is None:
        await _send_fame_mention_failure(context=context, status=outcome.status, error=outcome.error)
        return

    if outcome.page.total_pages <= 1:
        embed = build_fame_board_table_embed(
            entries=outcome.page.entries,
            display_names=outcome.display_names,
            embed_color=outcome.embed_color,
            guild=context.guild,
            page=outcome.page.page,
            page_size=outcome.page.page_size,
            total_count=outcome.page.total_count,
        )
        sent = await send_non_pinging_reply(context=context, embed=embed)
        if sent is not None:
            mark_mention_command_succeeded(context=context)
        return

    view = FameBoardView(
        db=bot.db,
        author_id=context.author.id,
        board_page=outcome.page,
        display_names=outcome.display_names,
        embed_color=outcome.embed_color,
        guild=context.guild,
        bot=bot,
    )
    view.message = await send_non_pinging_reply(
        context=context,
        embed=view.build_current_embed(),
        view=view,
    )
    if view.message is not None:
        mark_mention_command_succeeded(context=context)
