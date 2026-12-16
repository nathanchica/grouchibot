from discord.ext import commands

from command_docs.server_config import DAILY_LEVELUP_CONFIG_COMMAND_DOCS, SERVER_CONFIG_COMMAND_DOCS
from data.metrics.constants import MetricOutcome
from handlers.common import (
    authorize_guild_admin_server_config,
    mark_mention_command_succeeded,
    reply_admin_group_usage,
    set_command_metric_outcome,
)
from services.context import GuildContext
from services.server_config.common import ensure_not_self_lockout
from services.server_config.daily_levelup import (
    get_server_daily_levelup_config,
    resolve_daily_levelup_missing_channel_permissions,
)
from services.server_config.errors import ServerConfigError
from utils.interactions import send_non_pinging_reply
from views.common import ViewContext
from views.server_config.daily_levelup_editor import DailyLevelupConfigEditView
from views.server_config.daily_levelup_formatting import (
    build_daily_levelup_config_embed,
    build_daily_levelup_reset_prompt_embed,
    format_daily_levelup_compact_status,
)
from views.server_config.editor import ServerConfigEditView
from views.server_config.formatting import (
    build_server_config_embed,
    build_server_config_reset_prompt_embed,
    format_server_config_error_message,
)
from views.server_config.reset import DailyLevelupResetConfirmView, ServerConfigResetConfirmView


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
    daily_config = await get_server_daily_levelup_config(
        ctx=GuildContext.from_command(context=context),
    )
    daily_status = format_daily_levelup_compact_status(
        config=daily_config,
    )
    embed = build_server_config_embed(
        config=config,
        guild=context.guild,
        daily_levelup_status=daily_status,
    )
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
    """Prompts for confirmation before resetting core server settings to defaults."""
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


async def handle_daily_levelup_config_usage(*, bot: commands.Bot, context: commands.Context) -> None:
    """Authorizes admin access and replies with the `@bot config dailylevelup` usage embed."""
    await reply_admin_group_usage(
        bot=bot,
        context=context,
        doc=DAILY_LEVELUP_CONFIG_COMMAND_DOCS,
        command_path="config dailylevelup",
    )


async def handle_show_daily_levelup_config(*, context: commands.Context) -> None:
    """Displays the server's current daily level-up announcement configuration."""
    server_config = await authorize_guild_admin_server_config(context=context)
    if server_config is None:
        return

    daily_config = await get_server_daily_levelup_config(
        ctx=GuildContext.from_command(context=context),
    )
    missing_permissions = await resolve_daily_levelup_missing_channel_permissions(
        guild=context.guild,
        channel_id=daily_config.channel_id if daily_config is not None else None,
    )
    embed = build_daily_levelup_config_embed(
        config=daily_config,
        guild=context.guild,
        embed_color=server_config.embed_color.hex_value,
        missing_permissions=missing_permissions,
    )
    sent = await send_non_pinging_reply(context=context, embed=embed)
    if sent is not None:
        mark_mention_command_succeeded(context=context)


async def handle_edit_daily_levelup_config(*, bot: commands.Bot, context: commands.Context) -> None:
    """Opens the interactive Components V2 editor for daily level-up announcement settings."""
    server_config = await authorize_guild_admin_server_config(context=context)
    if server_config is None:
        return

    daily_config = await get_server_daily_levelup_config(
        ctx=GuildContext.from_command(context=context),
    )
    missing_permissions = await resolve_daily_levelup_missing_channel_permissions(
        guild=context.guild,
        channel_id=daily_config.channel_id if daily_config is not None else None,
    )
    view = DailyLevelupConfigEditView(
        view_ctx=ViewContext.from_command(
            context=context,
            bot=bot,
            embed_color=server_config.embed_color.hex_value,
        ),
        config=daily_config,
        missing_permissions=missing_permissions,
    )
    view.message = await send_non_pinging_reply(
        context=context,
        view=view,
    )
    if view.message is not None:
        mark_mention_command_succeeded(context=context)


async def handle_reset_daily_levelup_config(*, context: commands.Context) -> None:
    """Prompts for confirmation before resetting only daily level-up announcement settings."""
    server_config = await authorize_guild_admin_server_config(context=context)
    if server_config is None:
        return

    daily_config = await get_server_daily_levelup_config(
        ctx=GuildContext.from_command(context=context),
    )
    embed_color = server_config.embed_color.hex_value
    view = DailyLevelupResetConfirmView(
        view_ctx=ViewContext.from_command(
            context=context,
            embed_color=embed_color,
        ),
    )
    view.message = await send_non_pinging_reply(
        context=context,
        embed=build_daily_levelup_reset_prompt_embed(
            config=daily_config,
            guild=context.guild,
            embed_color=embed_color,
        ),
        view=view,
    )
    if view.message is not None:
        mark_mention_command_succeeded(context=context)
