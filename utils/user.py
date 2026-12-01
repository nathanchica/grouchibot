import logging
import re
from collections.abc import Sequence
from typing import Final

import discord
from async_lru import alru_cache
from discord.ext import commands

logger = logging.getLogger(__name__)

USER_BOT_CACHE_MAXSIZE: Final[int] = 4096
USER_BOT_CACHE_TTL_SECONDS: Final[int] = 3600
_USER_MENTION_OR_ID_RE: Final[re.Pattern[str]] = re.compile(r"^(?:<@!?([0-9]{15,22})>|([0-9]{15,22}))$")


def extract_user_id(*, token: str) -> int | None:
    """Extracts a numeric Discord user ID from a raw snowflake ID or `<@id>` / `<@!id>` mention token."""
    match = _USER_MENTION_OR_ID_RE.fullmatch(token.strip())
    if match is None:
        return None
    raw_id = match.group(1) or match.group(2)
    return int(raw_id)


async def _resolve_member_by_id(
    *,
    context: commands.Context,
    guild: discord.Guild,
    user_id: int,
) -> discord.Member | None:
    member = guild.get_member(user_id)
    if isinstance(member, discord.Member):
        return member

    mentions = getattr(getattr(context, "message", None), "mentions", ()) or ()
    mentioned = discord.utils.get(mentions, id=user_id)
    if isinstance(mentioned, discord.Member):
        return mentioned

    try:
        return await guild.fetch_member(user_id)
    except discord.NotFound:
        return None
    except discord.HTTPException:
        logger.warning("Failed to fetch member %s in server %s", user_id, guild.id, exc_info=True)
        return None


async def _resolve_member_by_name(
    *,
    context: commands.Context,
    guild: discord.Guild,
    name: str,
) -> discord.Member | None:
    named_member = guild.get_member_named(name)
    if isinstance(named_member, discord.Member):
        return named_member

    bot = getattr(context, "bot", None)
    if getattr(getattr(bot, "intents", None), "members", False) is not True:
        return None

    try:
        return await commands.MemberConverter().convert(context, name)
    except (commands.BadArgument, TimeoutError):
        return None


async def resolve_guild_member(*, context: commands.Context, token: str) -> discord.Member | None:
    """Resolves a guild member from a command token without hanging on gateway queries when `intents.members` is off."""
    guild = getattr(context, "guild", None)
    if guild is None or not token.strip():
        return None

    user_id = extract_user_id(token=token)
    if user_id is not None:
        return await _resolve_member_by_id(context=context, guild=guild, user_id=user_id)
    return await _resolve_member_by_name(context=context, guild=guild, name=token)


async def resolve_user_id(*, context: commands.Context, token: str) -> int | None:
    """Resolves a Discord user ID from a mention, raw ID, guild member name, or cached user name."""
    if not token.strip():
        return None

    user_id = extract_user_id(token=token)
    if user_id is not None:
        return user_id

    guild = getattr(context, "guild", None)
    if guild is not None:
        member = await _resolve_member_by_name(context=context, guild=guild, name=token)
        if member is not None:
            return member.id

    try:
        user = await commands.UserConverter().convert(context, token)
        return user.id
    except commands.BadArgument:
        return None


def is_bot_or_system_user(user: object) -> bool:
    """Returns True when a Discord user/member object is marked as a bot or official system account."""
    return getattr(user, "bot", False) is True or getattr(user, "system", False) is True


@alru_cache(maxsize=USER_BOT_CACHE_MAXSIZE, ttl=USER_BOT_CACHE_TTL_SECONDS)
async def _fetch_is_bot_or_not_found(*, bot: discord.Client, user_id: int) -> bool:
    """Fetches a Discord user and returns True for bots, system accounts, or unknown/webhook IDs (404).

    Transient HTTPException errors are intentionally left uncached so subsequent checks can retry.
    """
    try:
        user = await bot.fetch_user(user_id)
    except discord.NotFound:
        return True
    return is_bot_or_system_user(user)


def clear_user_bot_cache() -> None:
    """Clears all cached Discord user bot-check entries."""
    _fetch_is_bot_or_not_found.cache_clear()


def _get_cached_message(*, bot: discord.Client, message_id: int) -> discord.Message | None:
    """Returns a message from the bot's local message cache if available."""
    cached_messages = getattr(bot, "cached_messages", None)
    if not isinstance(cached_messages, Sequence) or isinstance(cached_messages, str | bytes):
        return None
    return next((msg for msg in reversed(cached_messages) if msg.id == message_id), None)


def _extract_eligible_author_id(*, message: discord.Message, reactor_user_id: int) -> int | None:
    """Returns the message author's ID when the message is from an eligible non-self, non-bot, non-webhook user."""
    if message.webhook_id is not None or is_bot_or_system_user(message.author) or message.author.id == reactor_user_id:
        return None
    return message.author.id


async def is_bot_or_unresolvable(
    *,
    bot: discord.Client,
    user_id: int,
    guild: discord.Guild | None = None,
) -> bool:
    """Returns True when the user is a bot, system account, or cannot be verified as a regular Discord user."""
    user: discord.User | discord.Member | None = guild.get_member(user_id) if guild is not None else None
    if user is None:
        user = bot.get_user(user_id)
    if user is not None:
        return is_bot_or_system_user(user)

    try:
        return await _fetch_is_bot_or_not_found(bot=bot, user_id=user_id)
    except discord.HTTPException as err:
        logger.warning(
            "Failed to fetch user %s for bot check (status=%s)",
            user_id,
            err.status,
        )
        return True


async def resolve_reaction_author_id(
    *,
    bot: discord.Client,
    payload: discord.RawReactionActionEvent,
    guild: discord.Guild | None = None,
) -> int | None:
    """Resolves the reacted message author's user ID if they are an eligible non-self, non-bot user."""
    cached_message = _get_cached_message(bot=bot, message_id=payload.message_id)
    if cached_message is not None:
        return _extract_eligible_author_id(message=cached_message, reactor_user_id=payload.user_id)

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

    return _extract_eligible_author_id(message=message, reactor_user_id=payload.user_id)
