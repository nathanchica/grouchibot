import asyncio
import logging
from dataclasses import dataclass
from typing import assert_never

from motor.motor_asyncio import AsyncIOMotorDatabase

from db.fame import create_fame_card_record, get_user_fame_profile
from services.common import get_embed_color
from services.fame.errors import FameError
from utils.constants import MAX_FAME_MESSAGE_LENGTH
from utils.text import InvalidUserMessageError, normalize_user_message

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class FameProfileSummary:
    """Resolved fame total and server embed color for `/fame check`."""

    total_fame: int
    embed_color: int


def validate_fame_target(
    *,
    actor_id: int,
    target_id: int,
    target_is_bot: bool,
    allow_self: bool = False,
    action: str = "raise",
    target_is_system: bool = False,
) -> None:
    """Validates single-target fame rules, raising a `FameError` when disallowed."""
    if not allow_self and target_id == actor_id:
        raise FameError.self_fame(action=action)

    if target_is_bot or target_is_system:
        raise FameError.bot_target(
            action=action,
            is_system=target_is_system and not target_is_bot,
        )


def validate_fame_message(
    *,
    message: str | None,
    max_length: int = MAX_FAME_MESSAGE_LENGTH,
) -> str | None:
    """Validates and normalizes an optional fame message, raising `FameError` when invalid."""
    try:
        return normalize_user_message(message=message, max_length=max_length)
    except InvalidUserMessageError as err:
        match err.reason:
            case "too_long":
                raise FameError.message_too_long(max_length=err.max_length) from err
            case "contains_url_or_invite":
                raise FameError.message_contains_url_or_invite() from err
            case _:
                assert_never(err.reason)


async def create_fame_card_safely(
    *,
    db: AsyncIOMotorDatabase,
    server_id: str,
    actor_id: str,
    target_ids: list[str],
) -> str | None:
    """Persists a raise FameCard, returning None without failing the command on DB errors."""
    try:
        card = await create_fame_card_record(
            db=db,
            server_id=server_id,
            actor_id=actor_id,
            target_ids=target_ids,
            action="raise",
        )
        return card.card_id
    except Exception:
        logger.exception(
            "Failed to create fame card for targets %s in server %s; posting without Give fame button",
            target_ids,
            server_id,
        )
        return None


async def get_user_fame_summary(
    *,
    db: AsyncIOMotorDatabase,
    guild_id: int,
    user_id: int,
) -> FameProfileSummary:
    """Concurrently loads a member's fame profile and the server's embed color."""
    profile, embed_color = await asyncio.gather(
        get_user_fame_profile(
            db=db,
            server_id=str(guild_id),
            user_id=str(user_id),
        ),
        get_embed_color(db=db, guild_id=guild_id),
    )
    return FameProfileSummary(
        total_fame=profile.total_fame,
        embed_color=embed_color,
    )
