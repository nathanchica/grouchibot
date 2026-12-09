import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from typing import Final

import discord

from services.context import GuildContext
from services.fame.common import ResolvedFameReactionEmoji, persist_fame_message_safely
from utils.lock import KeyedAsyncLock
from views.fame.formatting import format_fame_reply_message

logger = logging.getLogger(__name__)

DEFAULT_PENDING_SEND_WAIT_TIMEOUT_SECONDS: Final[float] = 10.0

FAME_MESSAGE_LOCKS: Final[KeyedAsyncLock[int]] = KeyedAsyncLock()


class PendingFameReplyTracker:
    """Tracks in-flight fame reply Discord sends per channel until `FAME_MESSAGE_LOCKS` is acquired."""

    def __init__(self, *, wait_timeout_seconds: float = DEFAULT_PENDING_SEND_WAIT_TIMEOUT_SECONDS) -> None:
        if wait_timeout_seconds <= 0:
            raise ValueError("wait_timeout_seconds must be positive")
        self.wait_timeout_seconds = wait_timeout_seconds
        self._channels: dict[int, set[asyncio.Event]] = {}

    def __len__(self) -> int:
        return len(self._channels)

    def start_send(self, *, channel_id: int | None) -> Callable[[], None]:
        """Registers an in-flight fame reply send for `channel_id` and returns an idempotent finish callback."""
        if channel_id is None:
            return lambda: None

        event = asyncio.Event()
        self._channels.setdefault(channel_id, set()).add(event)
        finished = False

        def _finish() -> None:
            nonlocal finished
            if finished:
                return
            finished = True
            channel_events = self._channels.get(channel_id)
            if channel_events is not None:
                channel_events.discard(event)
                if not channel_events:
                    self._channels.pop(channel_id, None)
            event.set()

        return _finish

    async def wait_for_inflight_sends(self, *, channel_id: int) -> None:
        """Waits until any currently in-flight fame reply sends in `channel_id` hand over to `FAME_MESSAGE_LOCKS`."""
        events = self._channels.get(channel_id)
        if not events:
            return
        snapshot = tuple(events)
        try:
            await asyncio.wait_for(
                asyncio.gather(*(event.wait() for event in snapshot)),
                timeout=self.wait_timeout_seconds,
            )
        except TimeoutError:
            logger.warning("Timed out waiting for in-flight fame reply sends in channel %s", channel_id)


PENDING_FAME_REPLY_SENDS: Final[PendingFameReplyTracker] = PendingFameReplyTracker()


async def finalize_fame_reply_message(
    *,
    ctx: GuildContext,
    sent_message: discord.Message,
    channel_id: int,
    actor_id: int,
    target_ids: Sequence[int],
    join_emoji: ResolvedFameReactionEmoji,
    message_locks: KeyedAsyncLock[int] = FAME_MESSAGE_LOCKS,
    on_lock_acquired: Callable[[], None] | None = None,
) -> None:
    """Persists tracked fame reply metadata and seeds the bot's initial join-in reaction."""
    async with message_locks.acquire(sent_message.id):
        if on_lock_acquired is not None:
            on_lock_acquired()
        persisted = await persist_fame_message_safely(
            ctx=ctx,
            message_id=sent_message.id,
            channel_id=channel_id,
            actor_id=actor_id,
            target_ids=target_ids,
            reaction_emoji=join_emoji.reaction_emoji,
            emoji_display=join_emoji.emoji_display,
        )
    if not persisted:
        display_target_ids = [target_id for target_id in target_ids if target_id != actor_id]
        if display_target_ids and hasattr(sent_message, "edit"):
            fallback_content = format_fame_reply_message(
                actor_id=actor_id,
                target_ids=display_target_ids,
                action_past="raised",
                emoji_display=None,
                join_count=0,
            )
            try:
                await sent_message.edit(
                    content=fallback_content,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except discord.HTTPException as err:
                logger.warning(
                    "Failed to strip unpersisted fame reaction prompt on message %s in server %s (status=%s)",
                    sent_message.id,
                    ctx.guild_id,
                    err.status,
                )
        return

    try:
        await sent_message.add_reaction(join_emoji.react_arg)
    except discord.HTTPException as err:
        logger.warning(
            "Failed to add initial fame reaction on message %s in server %s (status=%s)",
            sent_message.id,
            ctx.guild_id,
            err.status,
        )


async def send_fame_reply_message(
    *,
    ctx: GuildContext,
    channel_id: int | None,
    actor_id: int,
    target_ids: Sequence[int],
    send_reply: Callable[[], Awaitable[discord.Message | None]],
    join_emoji: ResolvedFameReactionEmoji | None = None,
    pending_sends: PendingFameReplyTracker = PENDING_FAME_REPLY_SENDS,
    message_locks: KeyedAsyncLock[int] = FAME_MESSAGE_LOCKS,
) -> discord.Message | None:
    """Sends a fame reply while guarding against reactions arriving before `fame_messages` is persisted."""
    if join_emoji is None:
        return await send_reply()

    finish_pending_send = pending_sends.start_send(channel_id=channel_id)
    try:
        sent = await send_reply()
        if sent is not None:
            resolved_channel_id = sent.channel.id if getattr(sent, "channel", None) is not None else channel_id
            if resolved_channel_id is not None:
                await finalize_fame_reply_message(
                    ctx=ctx,
                    sent_message=sent,
                    channel_id=resolved_channel_id,
                    actor_id=actor_id,
                    target_ids=target_ids,
                    join_emoji=join_emoji,
                    message_locks=message_locks,
                    on_lock_acquired=finish_pending_send,
                )
        return sent
    finally:
        finish_pending_send()
