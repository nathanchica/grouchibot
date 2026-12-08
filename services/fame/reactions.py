import logging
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
from db.constants import FameSource
from db.errors import DuplicateRecordError
from db.fame import modify_user_fame
from db.models import ServerConfig
from db.server_config import get_server_config
from services.common import check_user_restriction
from services.data_adapters import to_server_config
from services.errors import DATABASE_UNAVAILABLE_ERRORS, RestrictionVerificationError
from services.fame.errors import FameError
from utils.emoji import emoji_comparison_key
from utils.experimentation import FeatureFlag, is_feature_enabled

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


async def resolve_reaction_fame_delta(
    *,
    db: AsyncIOMotorDatabase | None,
    server_id: str,
    user_id: int,
    reaction_emoji: str,
    reactor: discord.Member | discord.User | None = None,
    guild: discord.Guild | None = None,
) -> int | None:
    """Loads server config, matches configured reaction emoji, and verifies no user restriction."""
    try:
        if is_feature_enabled(FeatureFlag.USE_POSTGRES):
            config = to_server_config(config=await pg_get_server_config(server_id=server_id))
        else:
            config = await get_server_config(db=db, server_id=server_id)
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
            db=db,
            guild_id=server_id,
            user=reactor if reactor is not None else user_id,
            config=config,
            guild=guild,
        )
    except (*DATABASE_UNAVAILABLE_ERRORS, RestrictionVerificationError):
        return None
    if restriction is not None:
        return None

    return delta


async def record_reaction_fame(
    *,
    db: AsyncIOMotorDatabase | None,
    server_id: str,
    giver_id: int,
    receiver_id: int,
    message_id: int,
    delta: int,
) -> None:
    """Persists a single reaction fame adjustment, ignoring expected duplicates/domain rejections."""
    source = FameSource.FAME_REACTION if delta > 0 else FameSource.DEFAME_REACTION
    try:
        if is_feature_enabled(FeatureFlag.USE_POSTGRES):
            curr_time = datetime.now(UTC)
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
        else:
            await modify_user_fame(
                db=db,
                server_id=server_id,
                giver_id=str(giver_id),
                receiver_id=str(receiver_id),
                amount=delta,
                source=source,
                source_id=str(message_id),
            )
    except (DuplicateRecordError, PgDuplicateRecordError, FameError):
        return
    except Exception:
        logger.exception(
            "Failed to apply reaction fame (delta=%s) from user %s to %s in server %s",
            delta,
            giver_id,
            receiver_id,
            server_id,
        )
