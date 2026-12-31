from discord.ext import commands

from command_docs.timeout import TIMEOUT_COMMAND_DOCS
from data.metrics.constants import MetricOutcome
from handlers.common import (
    authorize_guild_admin_server_config,
    is_authorized_admin,
    mark_mention_command_succeeded,
    set_command_metric_outcome,
)
from services.context import GuildContext
from services.timeout.actions import (
    apply_mention_timeout,
    cancel_mention_timeout,
    list_server_timeouts,
)
from services.timeout.errors import TimeoutServiceError
from utils.documentation import build_command_usage_embed, get_bot_mention_label
from utils.interactions import send_non_pinging_reply
from views.context import ViewContext
from views.timeout.formatting import (
    TIMEOUT_LIST_PAGE_SIZE,
    build_timeout_list_embed,
    format_timeout_applied_message,
    format_timeout_canceled_message,
    format_timeout_error_message,
    format_timeout_not_active_message,
)
from views.timeout.list_view import TimeoutListView


async def handle_timeout(
    *,
    bot: commands.Bot,
    context: commands.Context,
    args: str | None = None,
) -> None:
    """Times out a member for a duration, or displays usage when called without arguments."""
    config = await authorize_guild_admin_server_config(context=context)
    if config is None:
        return

    if args is None or not args.strip():
        embed = build_command_usage_embed(
            doc=TIMEOUT_COMMAND_DOCS,
            bot_label=get_bot_mention_label(bot=bot, guild=context.guild),
            command_path="timeout",
            color=config.embed_color.hex_value,
        )
        await send_non_pinging_reply(context=context, embed=embed)
        return

    try:
        result = await apply_mention_timeout(
            context=context,
            args=args,
        )
    except TimeoutServiceError as err:
        set_command_metric_outcome(target=context, outcome=MetricOutcome.REJECTED)
        await send_non_pinging_reply(
            context=context,
            message=format_timeout_error_message(error=err),
        )
        return

    mark_mention_command_succeeded(context=context)
    await send_non_pinging_reply(
        context=context,
        message=format_timeout_applied_message(
            user_id=result.timeout.user_id,
            expires_at=result.timeout.expires_at,
        ),
    )


async def handle_cancel_timeout(
    *,
    context: commands.Context,
    target: str | None = None,
) -> None:
    """Ends a user's active timeout early."""
    if not await is_authorized_admin(context=context):
        return

    try:
        result = await cancel_mention_timeout(
            context=context,
            target=target,
        )
    except TimeoutServiceError as err:
        set_command_metric_outcome(target=context, outcome=MetricOutcome.REJECTED)
        await send_non_pinging_reply(
            context=context,
            message=format_timeout_error_message(error=err),
        )
        return

    message = (
        format_timeout_canceled_message(user_id=result.user_id)
        if result.canceled
        else format_timeout_not_active_message(user_id=result.user_id)
    )
    if result.canceled:
        mark_mention_command_succeeded(context=context)
    sent = await send_non_pinging_reply(context=context, message=message)
    if not result.canceled and sent is not None:
        mark_mention_command_succeeded(context=context)


async def handle_list_timeouts(
    *,
    context: commands.Context,
    extra: str | None = None,
) -> None:
    """Lists all currently timed-out users and when their timeouts expire."""
    config = await authorize_guild_admin_server_config(context=context)
    if config is None:
        return

    ctx = GuildContext.from_command(context=context)
    try:
        timeouts = await list_server_timeouts(
            ctx=ctx,
            extra=extra,
        )
    except TimeoutServiceError as err:
        set_command_metric_outcome(target=context, outcome=MetricOutcome.REJECTED)
        await send_non_pinging_reply(
            context=context,
            message=format_timeout_error_message(error=err),
        )
        return

    embed_color = config.embed_color.hex_value
    if len(timeouts) <= TIMEOUT_LIST_PAGE_SIZE:
        embed = build_timeout_list_embed(
            timeouts=timeouts,
            embed_color=embed_color,
        )
        sent = await send_non_pinging_reply(context=context, embed=embed)
        if sent is not None:
            mark_mention_command_succeeded(context=context)
        return

    view = TimeoutListView(
        view_ctx=ViewContext.from_command(
            context=context,
            embed_color=embed_color,
        ),
        timeouts=timeouts,
    )
    view.message = await send_non_pinging_reply(
        context=context,
        embed=view.build_current_embed(),
        view=view,
    )
    if view.message is not None:
        mark_mention_command_succeeded(context=context)
