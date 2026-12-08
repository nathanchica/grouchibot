import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final, Literal

import discord
from motor.motor_asyncio import AsyncIOMotorDatabase

from data.common.errors import DuplicateRecordError as PgDuplicateRecordError
from data.fame.constants import FameSource as PgFameSource
from data.fame.mutations import (
    decrement_users_fame as pg_decrement_users_fame,
)
from data.fame.mutations import (
    increment_users_fame as pg_increment_users_fame,
)
from data.fame.mutations import (
    set_users_fame as pg_set_users_fame,
)
from data.fame.queries import get_fame_card as pg_get_fame_card
from db.constants import DEFAULT_FAME_CARD_TTL, FameSource
from db.errors import DuplicateRecordError
from db.fame import (
    get_fame_card_record,
    modify_user_fame,
    modify_users_fame,
)
from db.fame import (
    set_user_fame_as_admin as execute_set_user_fame_as_admin,
)
from db.validators import ensure_utc_datetime
from services.common import UserRestriction, authorize_server_admin, check_user_restriction, get_embed_color
from services.context import GuildContext, UserTarget, resolve_user_target_id
from services.data_adapters import to_fame_card
from services.errors import DATABASE_UNAVAILABLE_ERRORS, RestrictionVerificationError
from services.fame.common import FameActionSpec, create_fame_card_safely
from services.fame.errors import FameError
from utils.experimentation import FeatureFlag, is_feature_enabled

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
    restriction: UserRestriction | None = None
    context: GiveFameClickContext | None = None


@dataclass(frozen=True, slots=True)
class GiveFameButtonResult:
    """Outcome of executing a Give fame button mutation."""

    eligible_target_ids: tuple[str, ...]
    action_past: str


async def adjust_user_fame(
    *,
    ctx: GuildContext,
    actor: UserTarget,
    target: UserTarget,
    spec: FameActionSpec,
) -> FameActionResult:
    """Applies a single-target fame adjustment and prepares reply presentation assets."""
    actor_id = resolve_user_target_id(target=actor)
    target_id = resolve_user_target_id(target=target)
    if actor_id == target_id:
        raise FameError.self_fame(action=spec.action)

    actor_id_str = str(actor_id)
    target_id_str = str(target_id)

    try:
        if is_feature_enabled(FeatureFlag.USE_POSTGRES):
            curr_time = datetime.now(UTC) if ctx.now is None else ensure_utc_datetime(ctx.now)
            if spec.delta >= 0:
                pg_totals = await pg_increment_users_fame(
                    server_id=ctx.server_id,
                    giver_id=actor_id_str,
                    receiver_ids=[target_id_str],
                    source=spec.source.value,
                    curr_time=curr_time,
                    amount=spec.delta,
                )
            else:
                pg_totals = await pg_decrement_users_fame(
                    server_id=ctx.server_id,
                    giver_id=actor_id_str,
                    receiver_ids=[target_id_str],
                    source=spec.source.value,
                    curr_time=curr_time,
                    amount=-spec.delta,
                )
            new_totals = {str(uid): total for uid, total in pg_totals.items()}
        else:
            new_totals = await modify_user_fame(
                db=ctx.db,
                server_id=ctx.server_id,
                giver_id=actor_id_str,
                receiver_id=target_id_str,
                amount=spec.delta,
                source=spec.source,
            )
    except (DuplicateRecordError, PgDuplicateRecordError) as err:
        raise FameError.duplicate_action(source=spec.source, target_ids=[target_id_str]) from err

    embed_color = await get_embed_color(db=ctx.db, guild_id=ctx.guild_id)
    card_id = (
        await create_fame_card_safely(
            ctx=ctx,
            actor_id=actor_id_str,
            target_ids=[target_id_str],
        )
        if spec.include_join_in_button
        else None
    )
    return FameActionResult(
        new_totals=new_totals,
        embed_color=embed_color,
        card_id=card_id,
    )


async def set_user_fame_as_admin(
    *,
    ctx: GuildContext,
    actor: discord.User | discord.Member,
    target: UserTarget,
    new_fame: int,
) -> AdminSetFameResult:
    """Authorizes server admin access and sets `target`'s fame level."""
    target_id = resolve_user_target_id(target=target)
    config = await authorize_server_admin(
        db=ctx.db,
        guild_id=ctx.guild_id,
        user=actor,
    )

    target_id_str = str(target_id)
    if is_feature_enabled(FeatureFlag.USE_POSTGRES):
        curr_time = datetime.now(UTC) if ctx.now is None else ensure_utc_datetime(ctx.now)
        pg_totals = await pg_set_users_fame(
            server_id=ctx.server_id,
            giver_id=actor.id,
            fame_by_user_id={target_id: new_fame},
            source=PgFameSource.FAME_SET_COMMAND,
            curr_time=curr_time,
        )
        new_totals = {str(uid): total for uid, total in pg_totals.items()}
    else:
        new_totals = await execute_set_user_fame_as_admin(
            db=ctx.db,
            server_id=ctx.server_id,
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
    ctx: GuildContext,
    card_id: str,
    user: UserTarget,
    message_id: int,
    message_created_at: datetime | None,
    ttl: timedelta = DEFAULT_FAME_CARD_TTL,
) -> GiveFameButtonPreparation:
    """Performs pre-defer restriction, TTL, card validity, and target eligibility checks for Give fame clicks."""
    user_id = resolve_user_target_id(target=user)
    try:
        restriction = await check_user_restriction(
            db=ctx.db,
            guild_id=ctx.guild_id,
            user=user,
            guild=ctx.guild,
        )
    except (*DATABASE_UNAVAILABLE_ERRORS, RestrictionVerificationError):
        return GiveFameButtonPreparation(status="error")
    if restriction is not None:
        return GiveFameButtonPreparation(status="restricted", restriction=restriction)

    current_now = datetime.now(UTC) if ctx.now is None else ensure_utc_datetime(ctx.now)
    if message_created_at is not None and current_now - ensure_utc_datetime(message_created_at) >= ttl:
        return GiveFameButtonPreparation(status="expired")

    try:
        if is_feature_enabled(FeatureFlag.USE_POSTGRES):
            pg_card = await pg_get_fame_card(card_id=card_id, curr_time=current_now)
            card = None if pg_card is None else to_fame_card(card=pg_card)
        else:
            card = await get_fame_card_record(db=ctx.db, card_id=card_id)
    except Exception:
        logger.exception("Failed to load fame card %s", card_id)
        return GiveFameButtonPreparation(status="error")

    if card is None:
        return GiveFameButtonPreparation(status="expired")

    if card.server_id != ctx.server_id:
        logger.warning(
            "Fame card %s server mismatch (expected=%s, got=%s)",
            card_id,
            card.server_id,
            ctx.guild_id,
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
            error=FameError.already_gave_button(),
        )

    user_id_str = str(user_id)
    eligible_target_ids = tuple(str(target_id) for target_id in card.target_ids if str(target_id) != user_id_str)
    if not eligible_target_ids:
        return GiveFameButtonPreparation(
            status="rejected",
            error=FameError.self_fame(action=card.action),
        )

    delta, source = button_spec
    return GiveFameButtonPreparation(
        status="ready",
        context=GiveFameClickContext(
            server_id=ctx.server_id,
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
    db: AsyncIOMotorDatabase | None,
    click: GiveFameClickContext,
) -> GiveFameButtonResult:
    """Persists the fame adjustment for a validated Give fame button click."""
    if click.giver_id in click.eligible_target_ids:
        raise FameError.self_fame(action=click.action)

    try:
        if is_feature_enabled(FeatureFlag.USE_POSTGRES):
            curr_time = datetime.now(UTC)
            if click.delta >= 0:
                await pg_increment_users_fame(
                    server_id=click.server_id,
                    giver_id=click.giver_id,
                    receiver_ids=list(click.eligible_target_ids),
                    source=click.source.value,
                    curr_time=curr_time,
                    amount=click.delta,
                    source_id=click.source_id,
                )
            else:
                await pg_decrement_users_fame(
                    server_id=click.server_id,
                    giver_id=click.giver_id,
                    receiver_ids=list(click.eligible_target_ids),
                    source=click.source.value,
                    curr_time=curr_time,
                    amount=-click.delta,
                    source_id=click.source_id,
                )
        else:
            await modify_users_fame(
                db=db,
                server_id=click.server_id,
                giver_id=click.giver_id,
                receiver_ids=list(click.eligible_target_ids),
                amount=click.delta,
                source=click.source,
                source_id=click.source_id,
            )
    except (DuplicateRecordError, PgDuplicateRecordError) as err:
        raise FameError.duplicate_action(
            source=click.source,
            target_ids=click.eligible_target_ids,
        ) from err

    action_past = "raised" if click.delta >= 0 else "dropped"
    return GiveFameButtonResult(
        eligible_target_ids=click.eligible_target_ids,
        action_past=action_past,
    )
