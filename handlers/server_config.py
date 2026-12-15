from discord.ext import commands

from command_docs.server_config import SERVER_CONFIG_COMMAND_DOCS
from data.metrics.constants import MetricOutcome
from handlers.common import (
    authorize_guild_admin_server_config,
    mark_mention_command_succeeded,
    reply_admin_group_usage,
    set_command_metric_outcome,
)
from services.server_config.common import ensure_not_self_lockout
from services.server_config.errors import ServerConfigError
from utils.interactions import send_non_pinging_reply
from views.common import ViewContext
from views.server_config.editor import ServerConfigEditView
from views.server_config.formatting import (
    build_server_config_embed,
    build_server_config_reset_prompt_embed,
    format_server_config_error_message,
)
from views.server_config.reset import ServerConfigResetConfirmView


async def handle_server_config_usage(*, bot: commands.Bot, context: commands.Context) -> None:
    """Authorizes admin access and replies with the `@bot config` usage embed."""
    await reply_admin_group_usage(
        bot=bot,
        context=context,
        doc=SERVER_CONFIG_COMMAND_DOCS,
        command_path="config",
    )


async def handle_show_server_config(
    *,
    context: commands.Context,
) -> None:
    """Displays the server's current configuration."""
    config = await authorize_guild_admin_server_config(context=context)
    if config is None:
        return
    embed = build_server_config_embed(config=config, guild=context.guild)
    sent = await send_non_pinging_reply(context=context, embed=embed)
    if sent is not None:
        mark_mention_command_succeeded(context=context)


async def handle_edit_server_config(*, bot: commands.Bot, context: commands.Context) -> None:
    """Opens an interactive Discord UI panel for configuring server settings."""
    config = await authorize_guild_admin_server_config(context=context)
    if config is None:
        return
    view = ServerConfigEditView(
        view_ctx=ViewContext.from_command(
            context=context,
            bot=bot,
            embed_color=config.embed_color.hex_value,
        ),
        config=config,
    )
    view.message = await send_non_pinging_reply(
        context=context,
        view=view,
    )
    if view.message is not None:
        mark_mention_command_succeeded(context=context)


async def handle_reset_server_config(
    *,
    context: commands.Context,
) -> None:
    """Prompts for confirmation before resetting all server settings to defaults."""
    config = await authorize_guild_admin_server_config(context=context)
    if config is None:
        return

    try:
        ensure_not_self_lockout(user=context.author, proposed_role_ids=[])
    except ServerConfigError as err:
        set_command_metric_outcome(target=context, outcome=MetricOutcome.REJECTED)
        await send_non_pinging_reply(
            context=context,
            message=format_server_config_error_message(error=err),
        )
        return

    view = ServerConfigResetConfirmView(
        view_ctx=ViewContext.from_command(
            context=context,
            embed_color=config.embed_color.hex_value,
        ),
        config=config,
    )
    view.message = await send_non_pinging_reply(
        context=context,
        embed=build_server_config_reset_prompt_embed(config=config, guild=context.guild),
        view=view,
    )
    if view.message is not None:
        mark_mention_command_succeeded(context=context)
