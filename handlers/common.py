import logging
from typing import Final

import discord
from discord.ext import commands
from motor.motor_asyncio import AsyncIOMotorDatabase

from db.errors import is_database_error
from db.models import ServerConfig
from services.common import authorize_server_admin, get_embed_color
from services.errors import AdminPermissionError
from utils.constants import ADMIN_PERMISSION_ERROR, CONFIG_LOAD_ERROR, GUILD_ONLY_ERROR
from utils.documentation import CommandDoc, build_command_usage_embed, get_bot_mention_label
from utils.interactions import send_non_pinging_reply

logger = logging.getLogger(__name__)

_MENTION_COMMAND_SUCCEEDED_ATTR: Final[str] = "_grouchibot_mention_succeeded"


def mark_mention_command_succeeded(*, context: commands.Context) -> None:
    """Marks `context` as having completed a mention command successfully."""
    setattr(context, _MENTION_COMMAND_SUCCEEDED_ATTR, True)


def is_mention_command_succeeded(*, context: commands.Context) -> bool:
    """Returns True when a mention command handler marked `context` as succeeded."""
    return getattr(context, _MENTION_COMMAND_SUCCEEDED_ATTR, False) is True


async def validate_interaction_guild(*, interaction: discord.Interaction) -> bool:
    """Validates that a slash interaction occurred within a server."""
    if interaction.guild is None:
        await interaction.response.send_message(GUILD_ONLY_ERROR, ephemeral=True)
        return False
    return True


async def validate_mention_guild(*, context: commands.Context) -> bool:
    """Validates that a mention command occurred within a server."""
    if context.guild is None:
        await send_non_pinging_reply(context=context, message=GUILD_ONLY_ERROR)
        return False
    return True


async def authorize_guild_admin_config(
    *,
    db: AsyncIOMotorDatabase | None,
    context: commands.Context,
) -> ServerConfig | None:
    """Validates guild context and server admin access, returning the ServerConfig or None."""
    if not await validate_mention_guild(context=context):
        return None

    try:
        return await authorize_server_admin(
            db=db,
            guild_id=context.guild.id,
            user=context.author,
        )
    except AdminPermissionError:
        await send_non_pinging_reply(context=context, message=ADMIN_PERMISSION_ERROR)
        return None
    except Exception as err:
        if is_database_error(exc=err):
            raise
        logger.exception("Failed to load server config for server %s", context.guild.id)
        await send_non_pinging_reply(context=context, message=CONFIG_LOAD_ERROR)
        return None


async def is_authorized_admin(
    *,
    db: AsyncIOMotorDatabase | None,
    context: commands.Context,
) -> bool:
    """Validates guild context and server admin authorization."""
    return await authorize_guild_admin_config(db=db, context=context) is not None


async def reply_mention_usage(
    *,
    bot: commands.Bot,
    context: commands.Context,
    doc: CommandDoc,
    command_path: str | None = None,
) -> discord.Message | None:
    """Replies with the tree-formatted usage embed for a mention command, group, or top-level help."""
    color = await get_embed_color(
        db=bot.db,
        guild_id=context.guild.id if context.guild is not None else None,
    )
    embed = build_command_usage_embed(
        doc=doc,
        bot_label=get_bot_mention_label(bot=bot, guild=context.guild),
        command_path=command_path,
        color=color,
    )
    return await send_non_pinging_reply(context=context, embed=embed)


async def reply_admin_group_usage(
    *,
    bot: commands.Bot,
    context: commands.Context,
    doc: CommandDoc,
    command_path: str,
) -> None:
    """Authorizes server admin access and replies with a tree-formatted usage embed."""
    config = await authorize_guild_admin_config(db=bot.db, context=context)
    if config is None:
        return
    embed = build_command_usage_embed(
        doc=doc,
        bot_label=get_bot_mention_label(bot=bot, guild=context.guild),
        command_path=command_path,
        color=config.embed_color.hex_value,
    )
    await send_non_pinging_reply(context=context, embed=embed)
