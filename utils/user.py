import logging

import discord

logger = logging.getLogger(__name__)


async def is_bot_or_unresolvable(
    *,
    bot: discord.Client,
    user_id: int,
    guild: discord.Guild | None = None,
) -> bool:
    """Returns True when the user is a bot or cannot be verified as a non-bot Discord user."""
    user: discord.User | discord.Member | None = guild.get_member(user_id) if guild is not None else None
    if user is None:
        user = bot.get_user(user_id)
    if user is None:
        try:
            user = await bot.fetch_user(user_id)
        except discord.NotFound:
            return True
        except discord.HTTPException as err:
            logger.warning(
                "Failed to fetch user %s for bot check (status=%s)",
                user_id,
                err.status,
            )
            return True
    return getattr(user, "bot", False) is True


async def resolve_reaction_author_id(
    *,
    bot: discord.Client,
    payload: discord.RawReactionActionEvent,
    guild: discord.Guild | None = None,
) -> int | None:
    """Resolves the reacted message author's user ID if they are an eligible non-self, non-bot user."""
    resolved_guild = (
        guild if guild is not None else (bot.get_guild(payload.guild_id) if payload.guild_id is not None else None)
    )

    if payload.message_author_id is not None:
        if payload.message_author_id == payload.user_id:
            return None
        if await is_bot_or_unresolvable(bot=bot, guild=resolved_guild, user_id=payload.message_author_id):
            return None
        return payload.message_author_id

    channel = bot.get_channel(payload.channel_id)
    if channel is None:
        channel = bot.get_partial_messageable(payload.channel_id, guild_id=payload.guild_id)
    if not hasattr(channel, "fetch_message"):
        return None

    try:
        message = await channel.fetch_message(payload.message_id)
    except (discord.NotFound, discord.Forbidden):
        return None
    except discord.HTTPException as err:
        logger.warning(
            "Failed to fetch message %s for reaction author check (status=%s)",
            payload.message_id,
            err.status,
        )
        return None

    if (
        message.webhook_id is not None
        or getattr(message.author, "bot", False) is True
        or message.author.id == payload.user_id
    ):
        return None
    return message.author.id
