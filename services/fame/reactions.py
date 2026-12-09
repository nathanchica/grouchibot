import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import discord
from motor.motor_asyncio import AsyncIOMotorDatabase

from data.common.errors import DuplicateRecordError as PgDuplicateRecordError
from data.config.queries import get_server_config as pg_get_server_config
from data.fame.mutations import (
    decrement_users_fame as pg_decrement_users_fame,
)
from data.fame.mutations import (
    increment_users_fame as pg_increment_users_fame,
)
from data.fame.mutations import (
    record_fame_message_reaction as pg_record_fame_message_reaction,
)
from data.fame.queries import get_fame_message as pg_get_fame_message
from db.constants import FameSource
from db.models import ServerConfig
from services.common import check_user_restriction
from services.data_adapters import to_server_config
from services.errors import DATABASE_UNAVAILABLE_ERRORS, RestrictionVerificationError
from services.fame.errors import FameError
from utils.emoji import emoji_comparison_key

logger = logging.getLogger(__name__)

REACTION_FAME_MAX_AGE = timedelta(hours=24)


@dataclass(frozen=True, slots=True)
class FameReplyReactionCheck:
    """Result of checking whether a reaction targets a tracked fame reply and is eligible."""

    is_fame_message: bool
    ready: bool = False


@dataclass(frozen=True, slots=True)
class FameReplyReactionUpdate:
    """Data required to edit a tracked fame reply message after a join-in reaction succeeds."""

    server_id: int
    channel_id: int
    message_id: int
    actor_id: int
    display_target_ids: tuple[int, ...]
    emoji_display: str
    join_count: int


def get_reaction_fame_delta(*, config: ServerConfig, reaction_emoji: str) -> int | None:
    """Returns +1 or -1 when `reaction_emoji` matches a configured fame/defame emoji, otherwise None."""
    normalized_reaction = emoji_comparison_key(reaction_emoji)
    if config.fame_emoji_id is not None and normalized_reaction == emoji_comparison_key(config.fame_emoji_id):
        return 1
    if config.defame_emoji_id is not None and normalized_reaction == emoji_comparison_key(config.defame_emoji_id):
        return -1
    return None


async def resolve_fame_reply_reaction(
    *,
    guild_id: int,
    message_id: int,
    user_id: int,
    reaction_emoji: str,
    reactor: discord.Member | discord.User | None = None,
    guild: discord.Guild | None = None,
) -> FameReplyReactionCheck:
    """Checks whether `message_id` is a tracked fame reply and `user_id` is eligible to join in."""
    try:
        post = await pg_get_fame_message(message_id=message_id)
    except Exception:
        logger.exception(
            "Failed to load tracked fame message %s in server %s",
            message_id,
            guild_id,
        )
        return FameReplyReactionCheck(is_fame_message=False)

    if post is None:
        return FameReplyReactionCheck(is_fame_message=False)

    if post.server_id != guild_id:
        return FameReplyReactionCheck(is_fame_message=True, ready=False)

    if emoji_comparison_key(reaction_emoji) != emoji_comparison_key(post.reaction_emoji):
        return FameReplyReactionCheck(is_fame_message=True, ready=False)

    if user_id == post.actor_id or not any(target_id != user_id for target_id in post.target_ids):
        return FameReplyReactionCheck(is_fame_message=True, ready=False)

    try:
        restriction = await check_user_restriction(
            db=None,
            guild_id=guild_id,
            user=reactor if reactor is not None else user_id,
            guild=guild,
            use_postgres=True,
        )
    except (*DATABASE_UNAVAILABLE_ERRORS, RestrictionVerificationError):
        return FameReplyReactionCheck(is_fame_message=True, ready=False)
    if restriction is not None:
        return FameReplyReactionCheck(is_fame_message=True, ready=False)

    return FameReplyReactionCheck(is_fame_message=True, ready=True)


async def record_fame_reply_reaction(
    *,
    guild_id: int,
    message_id: int,
    giver_id: int,
) -> FameReplyReactionUpdate | None:
    """Persists a single join-in reaction on a tracked fame reply, ignoring duplicate/domain rejections."""
    try:
        result = await pg_record_fame_message_reaction(
            message_id=message_id,
            server_id=guild_id,
            giver_id=giver_id,
            curr_time=datetime.now(UTC),
        )
    except (PgDuplicateRecordError, FameError):
        return None
    except Exception:
        logger.exception(
            "Failed to record fame reply reaction on message %s by user %s in server %s",
            message_id,
            giver_id,
            guild_id,
        )
        return None

    if result is None or not result.applied:
        return None

    return FameReplyReactionUpdate(
        server_id=result.server_id,
        channel_id=result.channel_id,
        message_id=result.message_id,
        actor_id=result.actor_id,
        display_target_ids=result.display_target_ids,
        emoji_display=result.emoji_display,
        join_count=result.join_count,
    )


async def resolve_reaction_fame_delta(
    *,
    db: AsyncIOMotorDatabase | None = None,
    server_id: str,
    user_id: int,
    reaction_emoji: str,
    reactor: discord.Member | discord.User | None = None,
    guild: discord.Guild | None = None,
) -> int | None:
    """Loads server config, matches configured reaction emoji, and verifies no user restriction."""
    del db
    try:
        config = to_server_config(config=await pg_get_server_config(server_id=server_id))
    except Exception:
        logger.exception(
            "Failed to load server config for reaction fame in server %s",
            server_id,
        )
        return None

    delta = get_reaction_fame_delta(config=config, reaction_emoji=reaction_emoji)
    if delta is None:
        return None

    try:
        restriction = await check_user_restriction(
            db=None,
            guild_id=server_id,
            user=reactor if reactor is not None else user_id,
            config=config,
            guild=guild,
            use_postgres=True,
        )
    except (*DATABASE_UNAVAILABLE_ERRORS, RestrictionVerificationError):
        return None
    if restriction is not None:
        return None

    return delta


async def record_reaction_fame(
    *,
    db: AsyncIOMotorDatabase | None = None,
    server_id: str,
    giver_id: int,
    receiver_id: int,
    message_id: int,
    delta: int,
) -> None:
    """Persists a single reaction fame adjustment, ignoring expected duplicates/domain rejections."""
    del db
    source = FameSource.FAME_REACTION if delta > 0 else FameSource.DEFAME_REACTION
    curr_time = datetime.now(UTC)
    try:
        if delta >= 0:
            await pg_increment_users_fame(
                server_id=server_id,
                giver_id=giver_id,
                receiver_ids=[receiver_id],
                source=source.value,
                curr_time=curr_time,
                amount=delta,
                source_id=message_id,
            )
        else:
            await pg_decrement_users_fame(
                server_id=server_id,
                giver_id=giver_id,
                receiver_ids=[receiver_id],
                source=source.value,
                curr_time=curr_time,
                amount=-delta,
                source_id=message_id,
            )
    except (PgDuplicateRecordError, FameError):
        return
    except Exception:
        logger.exception(
            "Failed to apply reaction fame (delta=%s) from user %s to %s in server %s",
            delta,
            giver_id,
            receiver_id,
            server_id,
        )
