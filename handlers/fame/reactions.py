from datetime import UTC, datetime

import discord
from motor.motor_asyncio import AsyncIOMotorDatabase

from services.fame.reactions import REACTION_FAME_MAX_AGE, record_reaction_fame, resolve_reaction_fame_delta
from utils.emoji import extract_reaction_emoji
from utils.user import is_bot_or_system_user, is_bot_or_unresolvable, resolve_reaction_author_id


async def handle_fame_reaction(
    *,
    bot: discord.Client,
    db: AsyncIOMotorDatabase,
    payload: discord.RawReactionActionEvent,
) -> None:
    """Silently adjusts a message author's fame when a configured fame/defame reaction is added."""
    # Fast-path guards before DB/API calls: require guild context, recent message (<= 24h), and emoji.
    if payload.guild_id is None:
        return

    if datetime.now(UTC) - discord.utils.snowflake_time(payload.message_id) > REACTION_FAME_MAX_AGE:
        return

    reaction_emoji = extract_reaction_emoji(payload=payload)
    if reaction_emoji is None:
        return

    # Ignore reactions added by the bot itself or placed on the bot's own messages.
    if bot.user is not None and (payload.user_id == bot.user.id or payload.message_author_id == bot.user.id):
        return

    # Ignore reactions from bots or Discord system accounts (when member payload is present).
    if payload.member is not None and is_bot_or_system_user(payload.member):
        return

    # Ignore self-reactions when Discord includes message_author_id in the gateway payload.
    if payload.message_author_id is not None and payload.message_author_id == payload.user_id:
        return

    server_id = str(payload.guild_id)
    guild = bot.get_guild(payload.guild_id)
    resolution = await resolve_reaction_fame_delta(
        db=db,
        server_id=server_id,
        user_id=payload.user_id,
        reaction_emoji=reaction_emoji,
        reactor=payload.member,
        guild=guild,
    )
    if resolution is None:
        return

    if (
        payload.member is None
        and not resolution.reactor_verified
        and await is_bot_or_unresolvable(
            bot=bot,
            guild=guild,
            user_id=payload.user_id,
        )
    ):
        return

    receiver_id = await resolve_reaction_author_id(
        bot=bot,
        payload=payload,
        guild=guild,
    )
    if receiver_id is None or receiver_id == payload.user_id:
        return

    await record_reaction_fame(
        db=db,
        server_id=server_id,
        giver_id=payload.user_id,
        receiver_id=receiver_id,
        message_id=payload.message_id,
        delta=resolution.delta,
    )
