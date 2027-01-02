import logging
from datetime import UTC, datetime

import discord

from data.common.errors import DatabaseUnavailableError, DuplicateRecordError
from data.fame.mutations import (
    decrement_users_fame,
    increment_users_fame,
    record_fame_message_reaction,
)
from data.fame.queries import get_fame_message
from data.metrics.constants import MetricName, MetricUserType
from data.server_config.models import ServerConfig
from data.server_config.queries import get_server_config
from domain.fame.constants import FameSource
from domain.fame.errors import FameError
from domain.fame.models import FameJoinReactionCheck, FameReplyReactionUpdate
from domain.fame.rules import (
    is_fame_join_reaction_eligible,
    matches_fame_join_emoji_rule,
    resolve_reaction_fame_delta_for_emojis,
)
from services.common import COLD_START_RESTRICTION_LOOKUP_SECONDS, check_user_restriction
from services.errors import RestrictionVerificationError
from services.fame.common import get_available_guild_emoji
from utils.metrics import increment_metric

logger = logging.getLogger(__name__)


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
    fame_emoji_id = config.fame_emoji_id
    custom_emoji_available = (
        fame_emoji_id is not None
        and fame_emoji_id.isdigit()
        and guild is not None
        and get_available_guild_emoji(guild=guild, emoji_id=fame_emoji_id) is not None
    )
    return matches_fame_join_emoji_rule(
        fame_emoji_id=fame_emoji_id,
        reaction_emoji=reaction_emoji,
        has_guild_context=guild is not None,
        custom_emoji_available=custom_emoji_available,
    )


def get_reaction_fame_delta(*, config: ServerConfig, reaction_emoji: str) -> int | None:
    """Returns +1 or -1 when `reaction_emoji` matches a configured fame/defame emoji, otherwise None."""
    return resolve_reaction_fame_delta_for_emojis(
        fame_emoji_id=config.fame_emoji_id,
        defame_emoji_id=config.defame_emoji_id,
        reaction_emoji=reaction_emoji,
    )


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

    if not is_fame_join_reaction_eligible(
        post_server_id=post.server_id,
        guild_id=guild_id,
        post_reaction_emoji=post.reaction_emoji,
        reaction_emoji=reaction_emoji,
        post_actor_id=post.actor_id,
        post_target_ids=post.target_ids,
        user_id=user_id,
    ):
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
