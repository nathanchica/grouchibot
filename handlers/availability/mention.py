from typing import assert_never

import discord
from discord.ext import commands

from command_docs.availability import AVAILABILITY_COMMAND_DOCS
from data.metrics.constants import MetricOutcome
from handlers.common import (
    mark_mention_command_succeeded,
    reply_mention_usage,
    set_command_metric_outcome,
    set_mention_metric_command,
    validate_mention_guild,
)
from services.availability.actions import load_availability_view
from services.availability.errors import AvailabilityError
from services.availability.mention_parser import (
    ParsedAvailabilityMentionCommand,
    parse_availability_mention_args,
)
from services.common import get_embed_color
from services.context import GuildContext
from utils.interactions import send_non_pinging_reply
from views.availability.availability_view import AvailabilityView
from views.availability.formatting import (
    format_availability_error_message,
    format_availability_not_set_message,
    format_availability_paused_message,
    format_mention_availability_redirect_message,
)
from views.common import ViewContext


async def _dispatch_mention_availability_action(
    *,
    bot: commands.Bot,
    context: commands.Context,
    command: ParsedAvailabilityMentionCommand,
) -> None:
    """Executes a validated `@grouchibot avail ...` action and replies in-channel."""
    action = command.action
    sent: discord.Message | None
    view: AvailabilityView | None = None

    match action:
        case "help":
            sent = await reply_mention_usage(
                bot=bot,
                context=context,
                doc=AVAILABILITY_COMMAND_DOCS,
                command_path="availability",
            )
        case "edit" | "special" | "clear" | "pause" | "unpause":
            sent = await send_non_pinging_reply(
                context=context,
                message=format_mention_availability_redirect_message(action=action),
            )
        case "view":
            target = command.target_member if command.target_member is not None else context.author
            effective_view = await load_availability_view(
                target_user=target,
                viewer_user=context.author,
                force_utc=True,
                use_cache=False,
            )
            if effective_view.target_is_paused:
                sent = await send_non_pinging_reply(
                    context=context,
                    message=format_availability_paused_message(
                        target_user_id=effective_view.target_user_id,
                        is_self=effective_view.is_self,
                        is_ephemeral=False,
                    ),
                )
            elif not effective_view.target_has_availability:
                sent = await send_non_pinging_reply(
                    context=context,
                    message=format_availability_not_set_message(target_user_id=effective_view.target_user_id),
                )
            else:
                ctx = GuildContext.from_command(context=context, bot=bot)
                embed_color = await get_embed_color(guild_id=ctx.guild_id)
                view_ctx = ViewContext.from_command(
                    context=context,
                    bot=bot,
                    embed_color=embed_color,
                )
                view = AvailabilityView(
                    view_ctx=view_ctx,
                    effective_view=effective_view,
                    target_user=target,
                    is_ephemeral=False,
                )
                sent = await send_non_pinging_reply(context=context, view=view)
        case _:
            assert_never(action)

    if sent is None:
        if view is not None:
            view.stop()
        set_command_metric_outcome(target=context, outcome=MetricOutcome.ERROR)
        return
    if view is not None:
        view.message = sent
    mark_mention_command_succeeded(context=context)


async def handle_mention_availability(
    *,
    bot: commands.Bot,
    context: commands.Context,
    args: str | None = None,
) -> None:
    """Handles `@grouchibot availability [avail] ...` mention commands."""
    if not await validate_mention_guild(context=context):
        return

    parsed = await parse_availability_mention_args(context=context, args=args)
    if parsed.resolved_action is not None:
        set_mention_metric_command(context=context, command_key=f"availability.{parsed.resolved_action}")
    if not parsed.success or parsed.command is None:
        set_command_metric_outcome(target=context, outcome=MetricOutcome.REJECTED)
        if parsed.error is not None:
            await send_non_pinging_reply(
                context=context,
                message=format_availability_error_message(error=parsed.error),
            )
        return

    try:
        await _dispatch_mention_availability_action(
            bot=bot,
            context=context,
            command=parsed.command,
        )
    except AvailabilityError as err:
        set_command_metric_outcome(target=context, outcome=MetricOutcome.REJECTED)
        await send_non_pinging_reply(
            context=context,
            message=format_availability_error_message(error=err),
        )
