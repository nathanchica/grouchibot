import asyncio
import logging
from collections import OrderedDict
from datetime import UTC, datetime
from enum import StrEnum

import discord
from motor.motor_asyncio import AsyncIOMotorDatabase

from handlers.fame.common import FAME_MESSAGE_LOCKS, PENDING_FAME_REPLY_SENDS, PendingFameReplyTracker
from services.fame.reactions import (
    REACTION_FAME_MAX_AGE,
    FameReplyReactionUpdate,
    record_fame_reply_reaction,
    record_reaction_fame,
    resolve_fame_reply_reaction,
    resolve_reaction_fame_delta,
)
from utils.emoji import extract_reaction_emoji
from utils.lock import KeyedAsyncLock
from utils.user import is_bot_or_system_user, is_bot_or_unresolvable, resolve_reaction_author_id
from views.fame.formatting import format_fame_reply_message

logger = logging.getLogger(__name__)

DEFAULT_FAME_EDIT_DEBOUNCE_SECONDS = 1.5
MAX_TRACKED_EDIT_COUNTS = 1024


class FameReplyEditOutcome(StrEnum):
    """Result of attempting to edit a tracked fame reply message."""

    APPLIED = "applied"
    RETRYABLE_ERROR = "retryable_error"
    TERMINAL_ERROR = "terminal_error"


async def edit_fame_reply_message(
    *,
    bot: discord.Client,
    update: FameReplyReactionUpdate,
) -> FameReplyEditOutcome:
    """Edits a tracked fame reply message to reflect its latest `join_count`."""
    channel = bot.get_channel(update.channel_id)
    if channel is None:
        channel = bot.get_partial_messageable(update.channel_id, guild_id=update.server_id)
    if not hasattr(channel, "get_partial_message"):
        return FameReplyEditOutcome.TERMINAL_ERROR

    content = format_fame_reply_message(
        actor_id=update.actor_id,
        target_ids=update.display_target_ids,
        action_past="raised",
        emoji_display=update.emoji_display,
        join_count=update.join_count,
    )
    partial_message = channel.get_partial_message(update.message_id)
    try:
        await partial_message.edit(
            content=content,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return FameReplyEditOutcome.APPLIED
    except (discord.NotFound, discord.Forbidden):
        return FameReplyEditOutcome.TERMINAL_ERROR
    except discord.HTTPException as err:
        logger.warning(
            "Failed to edit fame reply message %s in channel %s (status=%s)",
            update.message_id,
            update.channel_id,
            err.status,
        )
        return FameReplyEditOutcome.RETRYABLE_ERROR
    except (TimeoutError, OSError):
        logger.warning(
            "Network error editing fame reply message %s in channel %s",
            update.message_id,
            update.channel_id,
            exc_info=True,
        )
        return FameReplyEditOutcome.RETRYABLE_ERROR


class FameMessageEditDebouncer:
    """Coalesces rapid reaction-count message edits per message_id with monotonic max tracking."""

    def __init__(
        self,
        *,
        delay_seconds: float = DEFAULT_FAME_EDIT_DEBOUNCE_SECONDS,
        max_tracked_counts: int = MAX_TRACKED_EDIT_COUNTS,
    ) -> None:
        if delay_seconds < 0:
            raise ValueError("delay_seconds must be non-negative")
        if max_tracked_counts <= 0:
            raise ValueError("max_tracked_counts must be positive")
        self.delay_seconds = delay_seconds
        self.max_tracked_counts = max_tracked_counts
        self._pending: dict[int, FameReplyReactionUpdate] = {}
        self._tasks: dict[int, asyncio.Task[None]] = {}
        self._last_applied_counts: OrderedDict[int, int] = OrderedDict()

    def _record_applied_count(self, *, message_id: int, join_count: int) -> None:
        self._last_applied_counts[message_id] = join_count
        self._last_applied_counts.move_to_end(message_id)
        while len(self._last_applied_counts) > self.max_tracked_counts:
            self._last_applied_counts.popitem(last=False)

    def schedule(self, *, bot: discord.Client, update: FameReplyReactionUpdate) -> None:
        """Queues a debounced edit for `update.message_id`, ignoring stale/lower `join_count`s."""
        applied_count = self._last_applied_counts.get(update.message_id)
        if applied_count is not None and update.join_count <= applied_count:
            return

        existing = self._pending.get(update.message_id)
        if existing is not None and update.join_count <= existing.join_count:
            return

        self._pending[update.message_id] = update
        existing_task = self._tasks.get(update.message_id)
        if existing_task is None or existing_task.done():
            self._tasks[update.message_id] = asyncio.create_task(
                self._flush_loop(bot=bot, message_id=update.message_id)
            )

    async def _flush_loop(self, *, bot: discord.Client, message_id: int) -> None:
        retried_count: int | None = None
        try:
            while True:
                if self.delay_seconds > 0:
                    await asyncio.sleep(self.delay_seconds)
                update = self._pending.pop(message_id, None)
                if update is None:
                    break
                applied_count = self._last_applied_counts.get(message_id)
                if applied_count is not None and update.join_count <= applied_count:
                    continue
                outcome = await edit_fame_reply_message(bot=bot, update=update)
                if outcome is FameReplyEditOutcome.TERMINAL_ERROR:
                    self._pending.pop(message_id, None)
                    break
                if outcome is FameReplyEditOutcome.RETRYABLE_ERROR:
                    if message_id not in self._pending and retried_count != update.join_count:
                        retried_count = update.join_count
                        self._pending[message_id] = update
                        continue
                    if message_id in self._pending:
                        continue
                    break
                retried_count = None
                self._record_applied_count(message_id=message_id, join_count=update.join_count)
                if message_id not in self._pending:
                    break
        except asyncio.CancelledError:
            raise
        except Exception:
            self._pending.pop(message_id, None)
            logger.exception("Unexpected error in fame message edit debouncer for message %s", message_id)
        finally:
            self._tasks.pop(message_id, None)

    async def aclose(self) -> None:
        """Cancels and awaits any pending debounced edit tasks."""
        tasks = list(self._tasks.values())
        self._pending.clear()
        self._tasks.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


async def handle_fame_reaction(
    *,
    bot: discord.Client,
    db: AsyncIOMotorDatabase | None = None,
    payload: discord.RawReactionActionEvent,
    debouncer: FameMessageEditDebouncer | None = None,
    pending_sends: PendingFameReplyTracker = PENDING_FAME_REPLY_SENDS,
    message_locks: KeyedAsyncLock[int] = FAME_MESSAGE_LOCKS,
) -> None:
    """Handles join-in reactions on bot fame replies and 24h reaction fame on user messages."""
    if payload.guild_id is None:
        return

    reaction_emoji = extract_reaction_emoji(payload=payload)
    if reaction_emoji is None:
        return

    # Ignore reactions added by the bot itself.
    if bot.user is not None and payload.user_id == bot.user.id:
        return

    # Ignore reactions from bots or Discord system accounts (when member payload is present).
    if payload.member is not None and is_bot_or_system_user(payload.member):
        return

    guild = bot.get_guild(payload.guild_id)

    # Check tracked bot fame reply messages before applying the 24h general reaction-fame age limit.
    if bot.user is None or payload.message_author_id is None or payload.message_author_id == bot.user.id:
        await pending_sends.wait_for_inflight_sends(channel_id=payload.channel_id)
        if message_locks.is_locked(payload.message_id):
            async with message_locks.acquire(payload.message_id):
                pass
        reply_check = await resolve_fame_reply_reaction(
            guild_id=payload.guild_id,
            message_id=payload.message_id,
            user_id=payload.user_id,
            reaction_emoji=reaction_emoji,
            reactor=payload.member,
            guild=guild,
        )
        if reply_check.is_fame_message:
            if not reply_check.ready:
                return
            if payload.member is None and await is_bot_or_unresolvable(
                bot=bot,
                guild=guild,
                user_id=payload.user_id,
            ):
                return
            update = await record_fame_reply_reaction(
                guild_id=payload.guild_id,
                message_id=payload.message_id,
                giver_id=payload.user_id,
            )
            if update is not None:
                if debouncer is not None:
                    debouncer.schedule(bot=bot, update=update)
                else:
                    await edit_fame_reply_message(bot=bot, update=update)
            return
        if bot.user is not None and payload.message_author_id == bot.user.id:
            return

    if datetime.now(UTC) - discord.utils.snowflake_time(payload.message_id) > REACTION_FAME_MAX_AGE:
        return

    # Ignore self-reactions when Discord includes message_author_id in the gateway payload.
    if payload.message_author_id is not None and payload.message_author_id == payload.user_id:
        return

    server_id = str(payload.guild_id)
    delta = await resolve_reaction_fame_delta(
        db=db,
        server_id=server_id,
        user_id=payload.user_id,
        reaction_emoji=reaction_emoji,
        reactor=payload.member,
        guild=guild,
    )
    if delta is None:
        return

    if payload.member is None and await is_bot_or_unresolvable(
        bot=bot,
        guild=guild,
        user_id=payload.user_id,
    ):
        return

    receiver_id = await resolve_reaction_author_id(
        bot=bot,
        payload=payload,
        guild=guild,
    )
    if receiver_id is None or receiver_id == payload.user_id:
        return

    await record_reaction_fame(
        db=db,
        server_id=server_id,
        giver_id=payload.user_id,
        receiver_id=receiver_id,
        message_id=payload.message_id,
        delta=delta,
    )
