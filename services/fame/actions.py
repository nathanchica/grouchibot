import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final, Literal

import discord
from motor.motor_asyncio import AsyncIOMotorDatabase

from db.constants import DEFAULT_FAME_CARD_TTL, FameSource
from db.errors import AccessCheckLookupError, DuplicateRecordError
from db.fame import (
    get_fame_card_record,
    modify_user_fame,
    modify_users_fame,
)
from db.fame import (
    set_user_fame_as_admin as execute_set_user_fame_as_admin,
)
from services.common import (
    UserAccessRestriction,
    authorize_server_admin,
    get_embed_color,
    get_user_access_restriction,
)
from services.fame.common import create_fame_card_safely
from services.fame.errors import (
    AlreadyGaveFameButtonError,
    DuplicateFameActionError,
    FameError,
    SelfFameError,
)

logger = logging.getLogger(__name__)

FAME_BUTTON_ACTION_SPECS: Final[dict[str, tuple[int, FameSource]]] = {
    "raise": (1, FameSource.GIVE_FAME_BUTTON),
}


@dataclass(frozen=True, slots=True)
class FameActionResult:
    """Outcome of a single-target raise/drop fame command."""

    new_totals: dict[str, int]
    embed_color: int
    card_id: str | None = None


@dataclass(frozen=True, slots=True)
class AdminSetFameResult:
    """Outcome of an admin `/fame set` command."""

    new_total: int
    embed_color: int


@dataclass(frozen=True, slots=True)
class GiveFameClickContext:
    """Validated context needed to apply a persistent Give fame button click after deferring."""

    server_id: str
    giver_id: str
    eligible_target_ids: tuple[str, ...]
    action: str
    delta: int
    source: FameSource
    source_id: str


@dataclass(frozen=True, slots=True)
class GiveFameButtonPreparation:
    """Pre-defer validation outcome for a Give fame button click."""

    status: Literal["ready", "expired", "rejected", "restricted", "error"]
    error: FameError | None = None
    restriction: UserAccessRestriction | None = None
    context: GiveFameClickContext | None = None


@dataclass(frozen=True, slots=True)
class GiveFameButtonResult:
    """Outcome of executing a Give fame button mutation."""

    eligible_target_ids: tuple[str, ...]
    action_past: str


async def adjust_user_fame(
    *,
    db: AsyncIOMotorDatabase,
    guild_id: int,
    actor_id: int,
    target_id: int,
    delta: int,
    action: str,
    source: FameSource,
) -> FameActionResult:
    """Applies a single-target fame adjustment and prepares reply presentation assets."""
    if actor_id == target_id:
        raise SelfFameError(action=action)

    server_id = str(guild_id)
    actor_id_str = str(actor_id)
    target_id_str = str(target_id)

    try:
        new_totals = await modify_user_fame(
            db=db,
            server_id=server_id,
            giver_id=actor_id_str,
            receiver_id=target_id_str,
            amount=delta,
            source=source,
        )
    except DuplicateRecordError as err:
        raise DuplicateFameActionError(source=source, target_ids=[target_id_str]) from err

    embed_color = await get_embed_color(db=db, guild_id=guild_id)
    card_id = (
        await create_fame_card_safely(
            db=db,
            server_id=server_id,
            actor_id=actor_id_str,
            target_ids=[target_id_str],
        )
        if action == "raise"
        else None
    )
    return FameActionResult(
        new_totals=new_totals,
        embed_color=embed_color,
        card_id=card_id,
    )


async def set_user_fame_as_admin(
    *,
    db: AsyncIOMotorDatabase,
    guild_id: int,
    actor: discord.User | discord.Member,
    target_id: int,
    new_fame: int,
) -> AdminSetFameResult:
    """Authorizes server admin access and sets `target_id`'s fame level."""
    config = await authorize_server_admin(
        db=db,
        guild_id=guild_id,
        user=actor,
    )

    target_id_str = str(target_id)
    new_totals = await execute_set_user_fame_as_admin(
        db=db,
        server_id=str(guild_id),
        setter_id=str(actor.id),
        target_id=target_id_str,
        new_fame=new_fame,
    )
    return AdminSetFameResult(
        new_total=new_totals[target_id_str],
        embed_color=config.embed_color.hex_value,
    )


async def prepare_give_fame_button_click(
    *,
    db: AsyncIOMotorDatabase,
    card_id: str,
    guild_id: int,
    guild: discord.Guild | None = None,
    user: discord.User | discord.Member,
    message_id: int,
    message_created_at: datetime | None,
    ttl: timedelta = DEFAULT_FAME_CARD_TTL,
) -> GiveFameButtonPreparation:
    """Performs pre-defer access, TTL, card validity, and target eligibility checks for Give fame clicks."""
    try:
        restriction = await get_user_access_restriction(
            db=db,
            guild_id=guild_id,
            guild=guild,
            user=user,
        )
    except AccessCheckLookupError:
        return GiveFameButtonPreparation(status="error")
    if restriction is not None:
        return GiveFameButtonPreparation(status="restricted", restriction=restriction)

    user_id = user.id

    if message_created_at is not None and datetime.now(UTC) - message_created_at >= ttl:
        return GiveFameButtonPreparation(status="expired")

    try:
        card = await get_fame_card_record(db=db, card_id=card_id)
    except Exception:
        logger.exception("Failed to load fame card %s", card_id)
        return GiveFameButtonPreparation(status="error")

    if card is None:
        return GiveFameButtonPreparation(status="expired")

    if card.server_id != str(guild_id):
        logger.warning(
            "Fame card %s server mismatch (expected=%s, got=%s)",
            card_id,
            card.server_id,
            guild_id,
        )
        return GiveFameButtonPreparation(status="error")

    button_spec = FAME_BUTTON_ACTION_SPECS.get(card.action)
    if button_spec is None:
        logger.warning("Unsupported action %r on fame card %s", card.action, card_id)
        return GiveFameButtonPreparation(status="error")

    actor_id = int(card.actor_id)
    if user_id == actor_id:
        return GiveFameButtonPreparation(
            status="rejected",
            error=AlreadyGaveFameButtonError(),
        )

    user_id_str = str(user_id)
    eligible_target_ids = tuple(str(target_id) for target_id in card.target_ids if str(target_id) != user_id_str)
    if not eligible_target_ids:
        return GiveFameButtonPreparation(
            status="rejected",
            error=SelfFameError(action=card.action),
        )

    delta, source = button_spec
    return GiveFameButtonPreparation(
        status="ready",
        context=GiveFameClickContext(
            server_id=str(guild_id),
            giver_id=user_id_str,
            eligible_target_ids=eligible_target_ids,
            action=card.action,
            delta=delta,
            source=source,
            source_id=str(message_id),
        ),
    )


async def execute_give_fame_button_click(
    *,
    db: AsyncIOMotorDatabase,
    click: GiveFameClickContext,
) -> GiveFameButtonResult:
    """Persists the fame adjustment for a validated Give fame button click."""
    if click.giver_id in click.eligible_target_ids:
        raise SelfFameError(action=click.action)

    try:
        await modify_users_fame(
            db=db,
            server_id=click.server_id,
            giver_id=click.giver_id,
            receiver_ids=list(click.eligible_target_ids),
            amount=click.delta,
            source=click.source,
            source_id=click.source_id,
        )
    except DuplicateRecordError as err:
        raise DuplicateFameActionError(
            source=click.source,
            target_ids=click.eligible_target_ids,
        ) from err

    action_past = "raised" if click.delta >= 0 else "dropped"
    return GiveFameButtonResult(
        eligible_target_ids=click.eligible_target_ids,
        action_past=action_past,
    )
