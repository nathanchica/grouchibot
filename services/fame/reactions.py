import asyncio
import logging
from dataclasses import dataclass
from datetime import timedelta

import discord
from motor.motor_asyncio import AsyncIOMotorDatabase

from db.constants import FameSource
from db.errors import AccessCheckLookupError, DuplicateRecordError
from db.fame import modify_user_fame
from db.models import ServerConfig
from db.server_config import get_server_config
from db.timeouts import DEFAULT_TIMEOUT_LOOKUP_SECONDS
from services.common import get_user_access_restriction, resolve_guild_member_for_access_check
from services.fame.errors import FameError
from utils.emoji import emoji_comparison_key
from utils.perms import has_member_role_data
from utils.user import is_bot_or_system_user

logger = logging.getLogger(__name__)

REACTION_FAME_MAX_AGE = timedelta(hours=24)


@dataclass(frozen=True, slots=True)
class ReactionFameResolution:
    """Authorized reaction fame delta and whether the reactor was verified as a non-bot member."""

    delta: int
    reactor_verified: bool = False


async def _resolve_reaction_member(
    *,
    guild: discord.Guild | None,
    user_id: int,
    timeout_seconds: float | None = DEFAULT_TIMEOUT_LOOKUP_SECONDS,
) -> discord.Member | None:
    """Resolves a guild member for blocked-role checking on uncached reaction payloads."""
    if guild is None:
        return None
    try:
        return await resolve_guild_member_for_access_check(
            guild=guild,
            user_id=user_id,
            timeout_seconds=timeout_seconds,
        )
    except discord.HTTPException as err:
        logger.warning(
            "Failed to fetch member %s in server %s for reaction access check (status=%s)",
            user_id,
            guild.id,
            err.status,
        )
        return None
    except Exception:
        logger.warning(
            "Failed to fetch member %s in server %s for reaction access check",
            user_id,
            guild.id,
            exc_info=True,
        )
        return None


def get_reaction_fame_delta(*, config: ServerConfig, reaction_emoji: str) -> int | None:
    """Returns +1 or -1 when `reaction_emoji` matches a configured fame/defame emoji, otherwise None."""
    normalized_reaction = emoji_comparison_key(reaction_emoji)
    if config.fame_emoji_id is not None and normalized_reaction == emoji_comparison_key(config.fame_emoji_id):
        return 1
    if config.defame_emoji_id is not None and normalized_reaction == emoji_comparison_key(config.defame_emoji_id):
        return -1
    return None


async def resolve_reaction_fame_delta(
    *,
    db: AsyncIOMotorDatabase,
    server_id: str,
    user_id: int,
    reaction_emoji: str,
    reactor: discord.Member | None = None,
    guild: discord.Guild | None = None,
) -> ReactionFameResolution | None:
    """Loads server config, matches configured reaction emoji, and verifies no user access restriction."""
    try:
        config = await get_server_config(db=db, server_id=server_id)
    except Exception:
        logger.warning(
            "Failed to load server config for reaction fame in server %s",
            server_id,
            exc_info=True,
        )
        return None

    delta = get_reaction_fame_delta(config=config, reaction_emoji=reaction_emoji)
    if delta is None:
        return None

    effective_reactor: discord.User | discord.Member | None = reactor
    remaining_timeout: float | None = None
    needs_member_resolve = bool(config.blocked_role_ids) and not has_member_role_data(user=effective_reactor)
    if needs_member_resolve:
        timeout_budget = DEFAULT_TIMEOUT_LOOKUP_SECONDS
        deadline = asyncio.get_running_loop().time() + timeout_budget
        effective_reactor = await _resolve_reaction_member(
            guild=guild,
            user_id=user_id,
            timeout_seconds=timeout_budget,
        )
        if effective_reactor is None:
            return None
        remaining_timeout = deadline - asyncio.get_running_loop().time()
        if remaining_timeout <= 0:
            logger.warning(
                "Reaction access check timed out after resolving member %s in server %s",
                user_id,
                server_id,
            )
            return None

    if effective_reactor is not None and is_bot_or_system_user(effective_reactor):
        return None

    timeout_kwargs: dict[str, float] = {"timeout_seconds": remaining_timeout} if remaining_timeout is not None else {}
    try:
        restriction = await get_user_access_restriction(
            db=db,
            guild_id=server_id,
            guild=guild,
            user=effective_reactor,
            user_id=user_id,
            config=config,
            **timeout_kwargs,
        )
    except AccessCheckLookupError:
        return None
    if restriction is not None:
        return None

    return ReactionFameResolution(delta=delta, reactor_verified=effective_reactor is not None)


async def record_reaction_fame(
    *,
    db: AsyncIOMotorDatabase,
    server_id: str,
    giver_id: int,
    receiver_id: int,
    message_id: int,
    delta: int,
) -> None:
    """Persists a single reaction fame adjustment, ignoring expected duplicates/domain rejections."""
    source = FameSource.FAME_REACTION if delta > 0 else FameSource.DEFAME_REACTION
    try:
        await modify_user_fame(
            db=db,
            server_id=server_id,
            giver_id=str(giver_id),
            receiver_id=str(receiver_id),
            amount=delta,
            source=source,
            source_id=str(message_id),
        )
    except (DuplicateRecordError, FameError):
        return
    except Exception:
        logger.exception(
            "Failed to apply reaction fame (delta=%s) from user %s to %s in server %s",
            delta,
            giver_id,
            receiver_id,
            server_id,
        )
