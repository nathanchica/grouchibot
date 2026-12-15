import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

import discord

from data.common.errors import DuplicateRecordError
from data.fame.constants import FameSource
from data.fame.mutations import (
    decrement_users_fame,
    increment_users_fame,
    record_fame_message_reaction,
)
from data.fame.queries import get_fame_message
from data.metrics.constants import MetricName, MetricUserType
from data.server_config.models import ServerConfig
from data.server_config.queries import get_server_config
from services.common import COLD_START_RESTRICTION_LOOKUP_SECONDS, check_user_restriction
from services.errors import DatabaseUnavailableError, RestrictionVerificationError
from services.fame.common import DEFAULT_FAME_JOIN_EMOJI, get_available_guild_emoji
from services.fame.errors import FameError
from utils.emoji import emoji_comparison_key
from utils.metrics import increment_metric

logger = logging.getLogger(__name__)

REACTION_FAME_MAX_AGE = timedelta(hours=24)

FameJoinReactionStatus = Literal["not_found", "ineligible", "ready", "error"]


@dataclass(frozen=True, slots=True)
class FameJoinReactionCheck:
    """Result of checking whether a reaction targets a tracked fame message and is eligible."""

    status: FameJoinReactionStatus


@dataclass(frozen=True, slots=True)
class FameReplyReactionUpdate:
    """Data required to edit a tracked fame reply message after a join-in reaction succeeds."""

    server_id: int
    channel_id: int
    reply_message_id: int
    actor_id: int
    display_target_ids: tuple[int, ...]
    emoji_display: str
    join_count: int


async def load_reaction_server_config(*, server_id: int) -> ServerConfig | None:
    """Loads server config for reaction fame, logging and returning None on failure."""
    try:
        return await get_server_config(server_id=server_id)
    except Exception:
        logger.exception(
            "Failed to load server config for reaction fame in server %s",
            server_id,
        )
        return None


def matches_fame_join_emoji(
    *,
    config: ServerConfig,
    reaction_emoji: str,
    guild: discord.Guild | None = None,
) -> bool:
    """Returns True when `reaction_emoji` matches the server's active fame join-in emoji (or `👍` fallback)."""
    normalized_reaction = emoji_comparison_key(reaction_emoji)
    default_key = emoji_comparison_key(DEFAULT_FAME_JOIN_EMOJI)
    fame_emoji_id = config.fame_emoji_id
    if fame_emoji_id is None:
        return normalized_reaction == default_key

    if fame_emoji_id.isdigit():
        if guild is None:
            return normalized_reaction in {emoji_comparison_key(fame_emoji_id), default_key}
        if get_available_guild_emoji(guild=guild, emoji_id=fame_emoji_id) is not None:
            return normalized_reaction == emoji_comparison_key(fame_emoji_id)
        return normalized_reaction == default_key

    return normalized_reaction == emoji_comparison_key(fame_emoji_id)


def get_reaction_fame_delta(*, config: ServerConfig, reaction_emoji: str) -> int | None:
    """Returns +1 or -1 when `reaction_emoji` matches a configured fame/defame emoji, otherwise None."""
    normalized_reaction = emoji_comparison_key(reaction_emoji)
    if config.fame_emoji_id is not None and normalized_reaction == emoji_comparison_key(config.fame_emoji_id):
        return 1
    if config.defame_emoji_id is not None and normalized_reaction == emoji_comparison_key(config.defame_emoji_id):
        return -1
    return None


async def _is_reactor_allowed(
    *,
    guild_id: int,
    user_id: int,
    reactor: discord.Member | discord.User | None,
    guild: discord.Guild | None,
    config: ServerConfig | None,
) -> bool:
    """Returns True when `reactor` (or `user_id`) passes server restriction checks without errors."""
    try:
        restriction = await check_user_restriction(
            guild_id=guild_id,
            user=reactor if reactor is not None else user_id,
            config=config,
            guild=guild,
            timeout=COLD_START_RESTRICTION_LOOKUP_SECONDS,
        )
    except (DatabaseUnavailableError, RestrictionVerificationError):
        return False
    return restriction is None


async def resolve_fame_join_reaction(
    *,
    guild_id: int,
    message_id: int,
    user_id: int,
    reaction_emoji: str,
    reactor: discord.Member | discord.User | None = None,
    guild: discord.Guild | None = None,
    config: ServerConfig | None = None,
) -> FameJoinReactionCheck:
    """Checks whether `message_id` is a tracked fame message and `user_id` is eligible to join in."""
    try:
        post = await get_fame_message(message_id=message_id)
    except Exception:
        logger.exception(
            "Failed to load tracked fame message %s in server %s",
            message_id,
            guild_id,
        )
        return FameJoinReactionCheck(status="error")

    if post is None:
        return FameJoinReactionCheck(status="not_found")

    if post.server_id != guild_id:
        return FameJoinReactionCheck(status="ineligible")

    if emoji_comparison_key(reaction_emoji) != emoji_comparison_key(post.reaction_emoji):
        return FameJoinReactionCheck(status="ineligible")

    if user_id == post.actor_id or not any(target_id != user_id for target_id in post.target_ids):
        return FameJoinReactionCheck(status="ineligible")

    if not await _is_reactor_allowed(
        guild_id=guild_id,
        user_id=user_id,
        reactor=reactor,
        guild=guild,
        config=config,
    ):
        return FameJoinReactionCheck(status="ineligible")

    return FameJoinReactionCheck(status="ready")


async def record_fame_join_reaction(
    *,
    guild_id: int,
    message_id: int,
    giver_id: int,
) -> FameReplyReactionUpdate | None:
    """Persists a single join-in reaction on a tracked fame message, ignoring duplicate/domain rejections."""
    try:
        result = await record_fame_message_reaction(
            message_id=message_id,
            server_id=guild_id,
            giver_id=giver_id,
            curr_time=datetime.now(UTC),
        )
    except DuplicateRecordError:
        increment_metric(
            server_id=guild_id,
            metric_key=MetricName.SAFETY_FAME_REACTION_DUPLICATE_BLOCKED,
            user_type=MetricUserType.SYSTEM,
        )
        return None
    except FameError:
        return None
    except Exception:
        logger.exception(
            "Failed to record fame join-in reaction on message %s by user %s in server %s",
            message_id,
            giver_id,
            guild_id,
        )
        return None

    if result is None or not result.applied or result.reply_message_id is None:
        return None

    return FameReplyReactionUpdate(
        server_id=result.server_id,
        channel_id=result.channel_id,
        reply_message_id=result.reply_message_id,
        actor_id=result.actor_id,
        display_target_ids=result.display_target_ids,
        emoji_display=result.emoji_display,
        join_count=result.join_count,
    )


async def resolve_reaction_fame_delta(
    *,
    server_id: int,
    user_id: int,
    reaction_emoji: str,
    reactor: discord.Member | discord.User | None = None,
    guild: discord.Guild | None = None,
    config: ServerConfig | None = None,
) -> int | None:
    """Loads server config, matches configured reaction emoji, and verifies no user restriction."""
    resolved_config = config if config is not None else await load_reaction_server_config(server_id=server_id)
    if resolved_config is None:
        return None

    delta = get_reaction_fame_delta(config=resolved_config, reaction_emoji=reaction_emoji)
    if delta is None:
        return None

    if not await _is_reactor_allowed(
        guild_id=server_id,
        user_id=user_id,
        reactor=reactor,
        guild=guild,
        config=resolved_config,
    ):
        return None

    return delta


async def record_reaction_fame(
    *,
    server_id: int,
    giver_id: int,
    receiver_id: int,
    message_id: int,
    delta: int,
) -> bool:
    """Persists a single reaction fame adjustment, returning True when applied."""
    source = FameSource.FAME_REACTION if delta > 0 else FameSource.DEFAME_REACTION
    curr_time = datetime.now(UTC)
    try:
        if delta >= 0:
            await increment_users_fame(
                server_id=server_id,
                giver_id=giver_id,
                receiver_ids=[receiver_id],
                source=source,
                curr_time=curr_time,
                amount=delta,
                source_id=message_id,
            )
        else:
            await decrement_users_fame(
                server_id=server_id,
                giver_id=giver_id,
                receiver_ids=[receiver_id],
                source=source,
                curr_time=curr_time,
                amount=-delta,
                source_id=message_id,
            )
        return True
    except DuplicateRecordError:
        increment_metric(
            server_id=server_id,
            metric_key=MetricName.SAFETY_FAME_REACTION_DUPLICATE_BLOCKED,
            user_type=MetricUserType.SYSTEM,
        )
        return False
    except FameError:
        return False
    except Exception:
        logger.exception(
            "Failed to apply reaction fame (delta=%s) from user %s to %s in server %s",
            delta,
            giver_id,
            receiver_id,
            server_id,
        )
        return False
