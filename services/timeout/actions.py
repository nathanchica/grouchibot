from dataclasses import dataclass
from datetime import datetime, timedelta

from discord.ext import commands

from data.metrics.constants import MetricName
from data.timeout.models import UserTimeout
from data.timeout.mutations import delete_user_timeout, update_user_timeout
from data.timeout.queries import get_user_timeouts
from domain.timeout.errors import TimeoutDomainError
from domain.timeout.parser import parse_timeout_duration
from services.common import resolve_now
from services.context import GuildContext, UserTarget, resolve_user_target_id
from services.metrics import resolve_metric_user_type
from services.rotation_hooks import notify_rotation_user_updated
from services.timeout.parser import split_first_token
from utils.metrics import increment_metric
from utils.user import is_bot_or_system_user, resolve_guild_member, resolve_user_id


@dataclass(frozen=True, slots=True)
class ApplyTimeoutResult:
    """Outcome of creating or overwriting a member's active bot timeout."""

    timeout: UserTimeout


@dataclass(frozen=True, slots=True)
class CancelTimeoutResult:
    """Outcome of canceling a user's active bot timeout."""

    user_id: int
    canceled: bool
    timeout: UserTimeout | None = None


def get_expires_at(*, duration: timedelta, curr_time: datetime | None = None) -> datetime:
    """Computes a whole-second UTC expiration timestamp for `duration`.

    Zeroes microseconds so the stored deadline matches second-precision Discord
    `<t:epoch:F>` tags.
    """
    base = resolve_now(curr_time=curr_time)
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
        raise TimeoutDomainError.bot_target(is_system=resolved_is_system and not resolved_is_bot)

    if target_id == moderator_id:
        raise TimeoutDomainError.self_timeout()

    duration = parse_timeout_duration(raw_duration=raw_duration)
    expires_at = get_expires_at(duration=duration, curr_time=ctx.curr_time)
    saved = await update_user_timeout(
        server_id=ctx.guild_id,
        user_id=target_id,
        moderator_id=moderator_id,
        expires_at=expires_at,
        curr_time=resolve_now(curr_time=ctx.curr_time),
    )
    increment_metric(
        server_id=ctx.guild_id,
        metric_key=MetricName.TIMEOUT_CREATED,
        user_type=resolve_metric_user_type(guild_id=ctx.guild_id, user=moderator),
    )
    notify_rotation_user_updated(user_id=target_id, server_id=ctx.guild_id)
    return ApplyTimeoutResult(timeout=saved)


async def apply_mention_timeout(
    *,
    context: commands.Context,
    args: str,
) -> ApplyTimeoutResult:
    """Parses `@bot timeout @user <duration>` arguments, resolves the member, and applies the timeout."""
    if context.guild is None:
        raise ValueError("context.guild is required")

    target_token, duration_str = split_first_token(raw_text=args)
    target_member = await resolve_guild_member(context=context, token=target_token)
    if target_member is None:
        raise TimeoutDomainError.member_not_found(token=target_token, has_duration=bool(duration_str))

    ctx = GuildContext.from_command(context=context)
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
        raise TimeoutDomainError.self_cancel()

    removed = await delete_user_timeout(
        server_id=ctx.guild_id,
        user_id=target_user_id,
        curr_time=resolve_now(curr_time=ctx.curr_time),
    )
    if removed is not None:
        increment_metric(
            server_id=ctx.guild_id,
            metric_key=MetricName.TIMEOUT_CANCELLED,
            user_type=resolve_metric_user_type(guild_id=ctx.guild_id, user=moderator),
        )
        notify_rotation_user_updated(user_id=target_user_id, server_id=ctx.guild_id)
    return CancelTimeoutResult(
        user_id=target_user_id,
        canceled=removed is not None,
        timeout=removed,
    )


async def cancel_mention_timeout(
    *,
    context: commands.Context,
    target: str | None,
) -> CancelTimeoutResult:
    """Parses `@bot timeout cancel <target>` arguments, resolves the user ID, and cancels any active timeout."""
    if context.guild is None:
        raise ValueError("context.guild is required")

    if target is None or not target.strip():
        raise TimeoutDomainError.missing_cancel_target()

    target_token, remainder = split_first_token(raw_text=target)
    if remainder:
        raise TimeoutDomainError.invalid_usage(subcommand="cancel")

    resolved_user_id = await resolve_user_id(context=context, token=target_token)
    if resolved_user_id is None:
        raise TimeoutDomainError.user_not_found()

    ctx = GuildContext.from_command(context=context)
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
        raise TimeoutDomainError.invalid_usage(subcommand="list")

    return await get_user_timeouts(
        server_id=ctx.guild_id,
        curr_time=resolve_now(curr_time=ctx.curr_time),
    )


__all__ = [
    "ApplyTimeoutResult",
    "CancelTimeoutResult",
    "apply_mention_timeout",
    "apply_user_timeout",
    "cancel_mention_timeout",
    "cancel_timeout_for_user",
    "get_expires_at",
    "list_server_timeouts",
]
