from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from discord.ext import commands
from motor.motor_asyncio import AsyncIOMotorDatabase

from data.timeout.mutations import delete_user_timeout as pg_delete_user_timeout
from data.timeout.mutations import update_user_timeout as pg_update_user_timeout
from data.timeout.queries import get_user_timeouts as pg_get_user_timeouts
from db.models import UserTimeout
from db.timeouts import (
    cancel_user_timeout,
    fetch_active_timeout,
    list_active_timeouts,
    set_user_timeout,
)
from services.context import GuildContext, UserTarget, resolve_user_target_id
from services.data_adapters import to_user_timeout
from services.timeout.errors import TimeoutServiceError
from services.timeout.parser import parse_timeout_duration, split_first_token
from utils.experimentation import FeatureFlag, is_feature_enabled
from utils.user import is_bot_or_system_user, resolve_guild_member, resolve_user_id


@dataclass(frozen=True, slots=True)
class ApplyTimeoutResult:
    """Outcome of creating or overwriting a member's active bot timeout."""

    timeout: UserTimeout


@dataclass(frozen=True, slots=True)
class CancelTimeoutResult:
    """Outcome of canceling a user's active bot timeout."""

    user_id: str
    canceled: bool
    timeout: UserTimeout | None = None


def _to_utc(*, dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _resolve_curr_time(*, ctx: GuildContext) -> datetime:
    return datetime.now(UTC) if ctx.now is None else _to_utc(dt=ctx.now)


def get_expires_at(*, duration: timedelta, now: datetime | None = None) -> datetime:
    """Computes a whole-second UTC expiration timestamp for `duration`.

    Zeroes microseconds so the stored deadline matches second-precision Discord
    `<t:epoch:F>` tags and survives database BSON millisecond truncation unchanged.
    """
    base = datetime.now(UTC) if now is None else _to_utc(dt=now)
    return (base + duration).replace(microsecond=0)


async def apply_user_timeout(
    *,
    ctx: GuildContext,
    moderator: UserTarget,
    target: UserTarget,
    target_is_bot: bool = False,
    target_is_system: bool = False,
    raw_duration: str | None,
) -> ApplyTimeoutResult:
    """Validates target and duration rules and persists a server bot timeout."""
    moderator_id = resolve_user_target_id(target=moderator)
    target_id = resolve_user_target_id(target=target)
    if not isinstance(target, int) and is_bot_or_system_user(target):
        resolved_is_system = target_is_system or getattr(target, "system", False) is True
        resolved_is_bot = target_is_bot or getattr(target, "bot", False) is True or not resolved_is_system
    else:
        resolved_is_bot = target_is_bot
        resolved_is_system = target_is_system
    if resolved_is_bot or resolved_is_system:
        raise TimeoutServiceError.bot_target(is_system=resolved_is_system and not resolved_is_bot)

    if target_id == moderator_id:
        raise TimeoutServiceError.self_timeout()

    duration = parse_timeout_duration(raw_duration=raw_duration)
    expires_at = get_expires_at(duration=duration, now=ctx.now)
    if is_feature_enabled(FeatureFlag.USE_POSTGRES):
        pg_saved = await pg_update_user_timeout(
            server_id=ctx.server_id,
            user_id=target_id,
            moderator_id=moderator_id,
            expires_at=expires_at,
            curr_time=_resolve_curr_time(ctx=ctx),
        )
        saved = to_user_timeout(timeout=pg_saved)
    else:
        saved = await set_user_timeout(
            db=ctx.db,
            server_id=ctx.server_id,
            user_id=str(target_id),
            moderator_id=str(moderator_id),
            expires_at=expires_at,
        )
    return ApplyTimeoutResult(timeout=saved)


async def apply_mention_timeout(
    *,
    db: AsyncIOMotorDatabase | None,
    context: commands.Context,
    args: str,
) -> ApplyTimeoutResult:
    """Parses `@bot timeout @user <duration>` arguments, resolves the member, and applies the timeout."""
    if context.guild is None:
        raise ValueError("context.guild is required")

    target_token, duration_str = split_first_token(raw_text=args)
    target_member = await resolve_guild_member(context=context, token=target_token)
    if target_member is None:
        raise TimeoutServiceError.member_not_found(token=target_token, has_duration=bool(duration_str))

    ctx = GuildContext.from_command(context=context, db=db)
    return await apply_user_timeout(
        ctx=ctx,
        moderator=context.author,
        target=target_member,
        raw_duration=duration_str,
    )


async def cancel_timeout_for_user(
    *,
    ctx: GuildContext,
    moderator: UserTarget,
    target: UserTarget,
) -> CancelTimeoutResult:
    """Validates non-self cancellation and deletes any active timeout for `target`."""
    moderator_id = resolve_user_target_id(target=moderator)
    target_user_id = resolve_user_target_id(target=target)
    if target_user_id == moderator_id:
        raise TimeoutServiceError.self_cancel()

    target_id_str = str(target_user_id)
    if is_feature_enabled(FeatureFlag.USE_POSTGRES):
        pg_removed = await pg_delete_user_timeout(
            server_id=ctx.server_id,
            user_id=target_id_str,
            curr_time=_resolve_curr_time(ctx=ctx),
        )
        removed = None if pg_removed is None else to_user_timeout(timeout=pg_removed)
    else:
        removed = await cancel_user_timeout(
            db=ctx.db,
            server_id=ctx.server_id,
            user_id=target_id_str,
        )
    return CancelTimeoutResult(
        user_id=target_id_str,
        canceled=removed is not None,
        timeout=removed,
    )


async def cancel_mention_timeout(
    *,
    db: AsyncIOMotorDatabase | None,
    context: commands.Context,
    target: str | None,
) -> CancelTimeoutResult:
    """Parses `@bot timeout cancel <target>` arguments, resolves the user ID, and cancels any active timeout."""
    if context.guild is None:
        raise ValueError("context.guild is required")

    if target is None or not target.strip():
        raise TimeoutServiceError.missing_cancel_target()

    target_token, remainder = split_first_token(raw_text=target)
    if remainder:
        raise TimeoutServiceError.invalid_usage(subcommand="cancel")

    resolved_user_id = await resolve_user_id(context=context, token=target_token)
    if resolved_user_id is None:
        raise TimeoutServiceError.user_not_found()

    ctx = GuildContext.from_command(context=context, db=db)
    return await cancel_timeout_for_user(
        ctx=ctx,
        moderator=context.author,
        target=resolved_user_id,
    )


async def list_server_timeouts(
    *,
    ctx: GuildContext,
    extra: str | None = None,
) -> list[UserTimeout]:
    """Validates `timeout list` arguments and returns active server timeouts ordered by expiration."""
    if extra is not None and extra.strip():
        raise TimeoutServiceError.invalid_usage(subcommand="list")

    if is_feature_enabled(FeatureFlag.USE_POSTGRES):
        pg_timeouts = await pg_get_user_timeouts(
            server_id=ctx.server_id,
            curr_time=_resolve_curr_time(ctx=ctx),
        )
        return [to_user_timeout(timeout=timeout) for timeout in pg_timeouts]
    return await list_active_timeouts(
        db=ctx.db,
        server_id=ctx.server_id,
    )


__all__ = [
    "ApplyTimeoutResult",
    "CancelTimeoutResult",
    "apply_mention_timeout",
    "apply_user_timeout",
    "cancel_mention_timeout",
    "cancel_timeout_for_user",
    "fetch_active_timeout",
    "get_expires_at",
    "list_server_timeouts",
]
