from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from discord.ext import commands
from motor.motor_asyncio import AsyncIOMotorDatabase

from db.models import UserTimeout
from db.timeouts import (
    cancel_user_timeout,
    fetch_active_timeout,
    list_active_timeouts,
    set_user_timeout,
)
from services.timeout.errors import (
    BotTimeoutTargetError,
    MissingCancelTargetError,
    SelfTimeoutCancelError,
    SelfTimeoutError,
    TimeoutMemberNotFoundError,
    TimeoutUsageError,
    TimeoutUserNotFoundError,
)
from services.timeout.parser import parse_timeout_duration, split_first_token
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


def get_expires_at(*, duration: timedelta, now: datetime | None = None) -> datetime:
    """Computes a whole-second UTC expiration timestamp for `duration`.

    Zeroes microseconds so the stored deadline matches second-precision Discord
    `<t:epoch:F>` tags and survives database BSON millisecond truncation unchanged.
    """
    base = datetime.now(UTC) if now is None else _to_utc(dt=now)
    return (base + duration).replace(microsecond=0)


async def apply_user_timeout(
    *,
    db: AsyncIOMotorDatabase,
    guild_id: int,
    moderator_id: int,
    target_id: int,
    target_is_bot: bool = False,
    target_is_system: bool = False,
    raw_duration: str | None,
) -> ApplyTimeoutResult:
    """Validates target and duration rules and persists a server bot timeout."""
    if target_is_bot or target_is_system:
        raise BotTimeoutTargetError(is_system=target_is_system and not target_is_bot)

    if target_id == moderator_id:
        raise SelfTimeoutError()

    duration = parse_timeout_duration(raw_duration=raw_duration)
    expires_at = get_expires_at(duration=duration)
    saved = await set_user_timeout(
        db=db,
        server_id=str(guild_id),
        user_id=str(target_id),
        moderator_id=str(moderator_id),
        expires_at=expires_at,
    )
    return ApplyTimeoutResult(timeout=saved)


async def apply_mention_timeout(
    *,
    db: AsyncIOMotorDatabase,
    context: commands.Context,
    args: str,
) -> ApplyTimeoutResult:
    """Parses `@bot timeout @user <duration>` arguments, resolves the member, and applies the timeout."""
    if context.guild is None:
        raise ValueError("context.guild is required")

    target_token, duration_str = split_first_token(raw_text=args)
    target_member = await resolve_guild_member(context=context, token=target_token)
    if target_member is None:
        raise TimeoutMemberNotFoundError(token=target_token, has_duration=bool(duration_str))

    is_bot_or_system = is_bot_or_system_user(target_member)
    is_bot = getattr(target_member, "bot", False) is True
    is_system = getattr(target_member, "system", False) is True
    return await apply_user_timeout(
        db=db,
        guild_id=context.guild.id,
        moderator_id=context.author.id,
        target_id=target_member.id,
        target_is_bot=is_bot or (is_bot_or_system and not is_system),
        target_is_system=is_system,
        raw_duration=duration_str,
    )


async def cancel_timeout_for_user(
    *,
    db: AsyncIOMotorDatabase,
    guild_id: int,
    moderator_id: int,
    target_user_id: int,
) -> CancelTimeoutResult:
    """Validates non-self cancellation and deletes any active timeout for `target_user_id`."""
    if target_user_id == moderator_id:
        raise SelfTimeoutCancelError()

    target_id_str = str(target_user_id)
    removed = await cancel_user_timeout(
        db=db,
        server_id=str(guild_id),
        user_id=target_id_str,
    )
    return CancelTimeoutResult(
        user_id=target_id_str,
        canceled=removed is not None,
        timeout=removed,
    )


async def cancel_mention_timeout(
    *,
    db: AsyncIOMotorDatabase,
    context: commands.Context,
    target: str | None,
) -> CancelTimeoutResult:
    """Parses `@bot timeout cancel <target>` arguments, resolves the user ID, and cancels any active timeout."""
    if context.guild is None:
        raise ValueError("context.guild is required")

    if target is None or not target.strip():
        raise MissingCancelTargetError()

    target_token, remainder = split_first_token(raw_text=target)
    if remainder:
        raise TimeoutUsageError(subcommand="cancel")

    resolved_user_id = await resolve_user_id(context=context, token=target_token)
    if resolved_user_id is None:
        raise TimeoutUserNotFoundError()

    return await cancel_timeout_for_user(
        db=db,
        guild_id=context.guild.id,
        moderator_id=context.author.id,
        target_user_id=resolved_user_id,
    )


async def list_server_timeouts(
    *,
    db: AsyncIOMotorDatabase,
    guild_id: int,
    extra: str | None = None,
) -> list[UserTimeout]:
    """Validates `timeout list` arguments and returns active server timeouts ordered by expiration."""
    if extra is not None and extra.strip():
        raise TimeoutUsageError(subcommand="list")

    return await list_active_timeouts(
        db=db,
        server_id=str(guild_id),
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
