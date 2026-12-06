import asyncio
import logging
from dataclasses import dataclass
from typing import Final, Literal, assert_never

from db.constants import FameSource
from db.fame import create_fame_card_record, get_user_fame_profile
from services.common import get_embed_color
from services.context import GuildContext, UserTarget, resolve_user_target_id
from services.fame.errors import FameError
from utils.constants import MAX_FAME_MESSAGE_LENGTH
from utils.text import InvalidUserMessageError, normalize_user_message

logger = logging.getLogger(__name__)

FameAction = Literal["raise", "drop"]


@dataclass(frozen=True, slots=True)
class FameActionSpec:
    """Immutable configuration bundling the action verb, past tense, delta, and audit source."""

    action: FameAction
    action_past: str
    delta: int
    source: FameSource
    include_join_in_button: bool = False


SLASH_RAISE_FAME: Final[FameActionSpec] = FameActionSpec(
    action="raise",
    action_past="raised",
    delta=1,
    source=FameSource.FAME_RAISE_COMMAND,
    include_join_in_button=True,
)
SLASH_DROP_FAME: Final[FameActionSpec] = FameActionSpec(
    action="drop",
    action_past="dropped",
    delta=-1,
    source=FameSource.FAME_DROP_COMMAND,
    include_join_in_button=False,
)
MENTION_RAISE_FAME: Final[FameActionSpec] = FameActionSpec(
    action="raise",
    action_past="raised",
    delta=1,
    source=FameSource.FAME_MENTION_COMMAND,
    include_join_in_button=True,
)
MENTION_DROP_FAME: Final[FameActionSpec] = FameActionSpec(
    action="drop",
    action_past="dropped",
    delta=-1,
    source=FameSource.DEFAME_MENTION_COMMAND,
    include_join_in_button=False,
)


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
    ctx: GuildContext,
    actor_id: str,
    target_ids: list[str],
) -> str | None:
    """Persists a raise FameCard, returning None without failing the command on DB errors."""
    try:
        card = await create_fame_card_record(
            db=ctx.db,
            server_id=ctx.server_id,
            actor_id=actor_id,
            target_ids=target_ids,
            action="raise",
        )
        return card.card_id
    except Exception:
        logger.exception(
            "Failed to create fame card for targets %s in server %s; posting without Give fame button",
            target_ids,
            ctx.server_id,
        )
        return None


async def get_user_fame_summary(
    *,
    ctx: GuildContext,
    user: UserTarget,
) -> FameProfileSummary:
    """Concurrently loads a member's fame profile and the server's embed color."""
    user_id = resolve_user_target_id(target=user)
    profile, embed_color = await asyncio.gather(
        get_user_fame_profile(
            db=ctx.db,
            server_id=ctx.server_id,
            user_id=str(user_id),
        ),
        get_embed_color(db=ctx.db, guild_id=ctx.guild_id),
    )
    return FameProfileSummary(
        total_fame=profile.total_fame,
        embed_color=embed_color,
    )
