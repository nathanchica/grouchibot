"""Shared channel-resolution, message-cleanup, and unreachable-callback helpers for rotation v2 delivery."""

import asyncio
import inspect
import logging
from collections.abc import Awaitable
from typing import Any, Protocol
from uuid import UUID

import discord

from data.rotation_v2.protocols import RotationUnitOfWork, RotationUnitOfWorkFactory
from data.rotation_v2.uow import run_uow_with_retry
from services.rotation_v2.constants import RotationStopReason
from utils.discord import GuildChannelStatus, resolve_guild_channel

from .validation import classify_channel_stop_reason

logger = logging.getLogger(__name__)


class ChannelUnreachableCallback(Protocol):
    """Callback notified when a rotation's bound channel becomes deleted, locked, or inaccessible."""

    def __call__(
        self,
        *,
        server_id: int,
        rotation_id: UUID,
        reason: RotationStopReason,
    ) -> Awaitable[object] | None: ...


def classify_channel_resolution_status(*, status: GuildChannelStatus) -> RotationStopReason | None:
    """Maps a failed guild channel lookup status to its rotation auto-stop reason, if any."""
    if status is GuildChannelStatus.NOT_FOUND:
        return RotationStopReason.CHANNEL_DELETED
    if status is GuildChannelStatus.FORBIDDEN:
        return RotationStopReason.MISSING_PERMISSIONS
    return None


async def resolve_sendable_rotation_channel(
    *,
    bot: discord.Client,
    server_id: int,
    channel_id: int,
    rotation_id: UUID | None = None,
) -> tuple[Any | None, RotationStopReason | None]:
    """Resolves a messageable guild channel and classifies unreachable failures without side effects.

    Callers decide when to invoke unreachable-channel callbacks so lock-holding paths (such as
    `StickyBoardPublisher`) can release their per-rotation lock before auto-stopping.
    """
    guild = bot.get_guild(server_id) if callable(getattr(bot, "get_guild", None)) else None
    resolution = await resolve_guild_channel(
        guild=guild,
        channel_id=channel_id,
        bot=bot,
        guild_id=server_id,
        require_messageable=True,
        require_guild_id=True,
    )
    if resolution.status is GuildChannelStatus.OK and resolution.channel is not None:
        return resolution.channel, None

    stop_reason: RotationStopReason | None = None
    if rotation_id is not None:
        stop_reason = classify_channel_resolution_status(status=resolution.status)
        if stop_reason is None and isinstance(resolution.error, discord.HTTPException):
            stop_reason = classify_channel_stop_reason(error=resolution.error)
    return None, stop_reason


async def resolve_has_multiple_teams(
    *,
    rotation_id: UUID,
    uow_factory: RotationUnitOfWorkFactory | None = None,
    log: logging.Logger | None = None,
) -> bool:
    """Returns True when a rotation currently has more than one configured team."""
    active_log = log or logger

    async def _count(uow: RotationUnitOfWork) -> int:
        return await uow.structure.count_teams(rotation_id=rotation_id)

    try:
        count = await run_uow_with_retry(
            _count,
            uow_factory=uow_factory,
            idempotent=True,
            operation_name="rotation_v2.handlers.count_teams",
        )
    except Exception:
        active_log.debug("Could not count teams for rotation %s", rotation_id, exc_info=True)
        return False
    return count > 1


async def invoke_unreachable_callback(
    *,
    callback: ChannelUnreachableCallback | None,
    server_id: int,
    rotation_id: UUID,
    reason: RotationStopReason,
    log: logging.Logger | None = None,
) -> None:
    """Invokes `callback` while isolating non-cancellation errors so delivery paths keep progressing."""
    if callback is None:
        return
    active_log = log or logger
    try:
        outcome = callback(server_id=server_id, rotation_id=rotation_id, reason=reason)
        if inspect.isawaitable(outcome):
            await outcome
    except asyncio.CancelledError:
        raise
    except Exception:
        active_log.exception(
            "Unreachable-channel callback failed for rotation %s in server %s",
            rotation_id,
            server_id,
        )


async def safe_delete_message(
    *,
    channel: Any,
    message_id: int,
    log: logging.Logger | None = None,
) -> None:
    """Deletes a Discord message by ID, ignoring already-deleted messages and HTTP failures."""
    active_log = log or logger
    try:
        await channel.get_partial_message(message_id).delete()
    except discord.NotFound:
        return
    except discord.HTTPException:
        active_log.debug("Could not delete rotation v2 message %s", message_id, exc_info=True)
