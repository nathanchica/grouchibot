from discord.ext import commands
from motor.motor_asyncio import AsyncIOMotorDatabase

from command_docs.config import CONFIG_COMMAND_DOCS
from handlers.common import (
    authorize_guild_admin_config,
    mark_mention_command_succeeded,
    reply_admin_group_usage,
)
from services.config.common import ensure_not_self_lockout
from services.config.errors import ConfigError
from utils.interactions import send_non_pinging_reply
from views.config.editor import ConfigEditView
from views.config.formatting import (
    build_config_embed,
    build_reset_prompt_embed,
    format_config_error_message,
)
from views.config.reset import ConfigResetConfirmView


async def handle_config_usage(*, bot: commands.Bot, context: commands.Context) -> None:
    """Authorizes admin access and replies with the `@bot config` usage embed."""
    await reply_admin_group_usage(
        bot=bot,
        context=context,
        doc=CONFIG_COMMAND_DOCS,
        command_path="config",
    )


async def handle_show_config(
    *,
    db: AsyncIOMotorDatabase,
    context: commands.Context,
) -> None:
    """Displays the server's current configuration."""
    config = await authorize_guild_admin_config(db=db, context=context)
    if config is None:
        return
    embed = build_config_embed(config=config, guild=context.guild)
    sent = await send_non_pinging_reply(context=context, embed=embed)
    if sent is not None:
        mark_mention_command_succeeded(context=context)


async def handle_edit_config(*, bot: commands.Bot, context: commands.Context) -> None:
    """Opens an interactive Discord UI panel for configuring server settings."""
    config = await authorize_guild_admin_config(db=bot.db, context=context)
    if config is None:
        return
    view = ConfigEditView(
        db=bot.db,
        author_id=context.author.id,
        config=config,
        guild=context.guild,
        bot=bot,
    )
    view.message = await send_non_pinging_reply(
        context=context,
        view=view,
    )
    if view.message is not None:
        mark_mention_command_succeeded(context=context)


async def handle_reset_config(
    *,
    db: AsyncIOMotorDatabase,
    context: commands.Context,
) -> None:
    """Prompts for confirmation before resetting all server settings to defaults."""
    config = await authorize_guild_admin_config(db=db, context=context)
    if config is None:
        return

    try:
        ensure_not_self_lockout(user=context.author, proposed_role_ids=[])
    except ConfigError as err:
        await send_non_pinging_reply(
            context=context,
            message=format_config_error_message(error=err, guild=context.guild),
        )
        return

    view = ConfigResetConfirmView(
        db=db,
        author_id=context.author.id,
        config=config,
        guild=context.guild,
    )
    view.message = await send_non_pinging_reply(
        context=context,
        embed=build_reset_prompt_embed(config=config, guild=context.guild),
        view=view,
    )
    if view.message is not None:
        mark_mention_command_succeeded(context=context)
