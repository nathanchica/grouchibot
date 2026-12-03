import logging
from datetime import UTC, datetime, timedelta

import discord
from motor.motor_asyncio import AsyncIOMotorDatabase

from db.constants import FameSource
from db.errors import DuplicateRecordError, TimeoutLookupError
from db.fame import modify_user_fame
from db.models import ServerConfig
from db.server_config import get_server_config
from db.timeouts import fetch_active_timeout
from services.fame.errors import FameError
from utils.emoji import emoji_comparison_key, extract_reaction_emoji
from utils.user import is_bot_or_system_user, is_bot_or_unresolvable, resolve_reaction_author_id

logger = logging.getLogger(__name__)

REACTION_FAME_MAX_AGE = timedelta(hours=24)


def get_reaction_fame_delta(*, config: ServerConfig, reaction_emoji: str) -> int | None:
    """Returns +1 or -1 when `reaction_emoji` matches a configured fame/defame emoji, otherwise None."""
    normalized_reaction = emoji_comparison_key(reaction_emoji)
    if config.fame_emoji_id is not None and normalized_reaction == emoji_comparison_key(config.fame_emoji_id):
        return 1
    if config.defame_emoji_id is not None and normalized_reaction == emoji_comparison_key(config.defame_emoji_id):
        return -1
    return None


async def process_reaction_fame(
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
    try:
        config = await get_server_config(db=db, server_id=server_id)
    except Exception:
        logger.warning(
            "Failed to load server config for reaction fame in server %s",
            payload.guild_id,
            exc_info=True,
        )
        return

    delta = get_reaction_fame_delta(config=config, reaction_emoji=reaction_emoji)
    if delta is None:
        return

    try:
        active_timeout = await fetch_active_timeout(
            db=db,
            guild_id=server_id,
            user_id=str(payload.user_id),
        )
    except TimeoutLookupError:
        return
    if active_timeout is not None:
        return

    guild = bot.get_guild(payload.guild_id)
    if payload.member is None and await is_bot_or_unresolvable(
        bot=bot,
        guild=guild,
        user_id=payload.user_id,
    ):
        return

    receiver_id = await resolve_reaction_author_id(
        bot=bot,
        payload=payload,
        guild=guild,
    )
    if receiver_id is None or receiver_id == payload.user_id:
        return

    source = FameSource.FAME_REACTION if delta > 0 else FameSource.DEFAME_REACTION
    try:
        await modify_user_fame(
            db=db,
            server_id=server_id,
            giver_id=str(payload.user_id),
            receiver_id=str(receiver_id),
            amount=delta,
            source=source,
            source_id=str(payload.message_id),
        )
    except (DuplicateRecordError, FameError):
        return
    except Exception:
        logger.exception(
            "Failed to apply reaction fame (delta=%s) from user %s to %s in server %s",
            delta,
            payload.user_id,
            receiver_id,
            payload.guild_id,
        )
