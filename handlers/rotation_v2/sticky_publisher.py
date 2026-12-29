"""Debounced sticky claim board publisher and bury tracker for rotation v2 channels."""

import asyncio
import contextlib
import logging
from typing import Final
from uuid import UUID

import discord

from data.common.validators import validate_positive_float
from data.rotation_v2.constants import RotationStatus
from data.rotation_v2.protocols import RotationUnitOfWorkFactory
from data.rotation_v2.types import RotationRecord
from services.rotation_v2.constants import RotationStopReason
from services.rotation_v2.effects import StickyBoardEffect
from services.rotation_v2.scheduler.maintenance import (
    load_sticky_board_snapshot,
    set_sticky_board_message_id,
)
from services.rotation_v2.scheduler.types import StickyBoardSnapshot
from services.rotation_v2.sticky import (
    StickyBoardStoreProtocol,
    StickyChannelState,
    get_sticky_board_store,
)
from utils.lock import KeyedAsyncLock
from utils.types import UNSET
from utils.validation import is_strict_int
from views.rotation_v2.common import resolve_rotation_embed_color
from views.rotation_v2.shift_views import build_sticky_board_view

from .delivery_helpers import (
    ChannelUnreachableCallback,
    invoke_unreachable_callback,
    resolve_sendable_rotation_channel,
    safe_delete_message,
)
from .validation import classify_channel_stop_reason

logger = logging.getLogger(__name__)

DEFAULT_STICKY_REPOST_DEBOUNCE_SECONDS: Final[float] = 5.0


class StickyBoardPublisher:
    """Publishes, edits in place, debounces reposts, and removes rotation v2 sticky claim boards."""

    def __init__(
        self,
        *,
        bot: discord.Client,
        sticky_store: StickyBoardStoreProtocol | None = None,
        uow_factory: RotationUnitOfWorkFactory | None = None,
        debounce_seconds: float = DEFAULT_STICKY_REPOST_DEBOUNCE_SECONDS,
        on_channel_unreachable: ChannelUnreachableCallback | None = None,
    ) -> None:
        self._bot = bot
        self._sticky_store = sticky_store if sticky_store is not None else get_sticky_board_store()
        self._uow_factory = uow_factory
        self._debounce_seconds = validate_positive_float(value=debounce_seconds, name="debounce_seconds")
        self._on_channel_unreachable = on_channel_unreachable
        self._locks: KeyedAsyncLock[UUID] = KeyedAsyncLock()
        self._pending_reposts: dict[UUID, asyncio.Task[None]] = {}
        self._closed = False

    def _cancel_pending_repost(self, *, rotation_id: UUID) -> None:
        task = self._pending_reposts.pop(rotation_id, None)
        current_task = asyncio.current_task()
        if task is not None and task is not current_task and not task.done():
            task.cancel()

    def _schedule_debounced_repost(
        self,
        *,
        server_id: int,
        channel_id: int,
        rotation_id: UUID,
        reset_existing: bool,
    ) -> None:
        """Schedules a debounced repost task, optionally resetting an already queued timer."""
        if self._closed:
            return
        existing = self._pending_reposts.get(rotation_id)
        if not reset_existing and existing is not None and not existing.done():
            return
        if reset_existing:
            # Reset the quiet timer so active chat only triggers one repost after messages settle.
            self._cancel_pending_repost(rotation_id=rotation_id)
        effect = StickyBoardEffect(
            server_id=server_id,
            channel_id=channel_id,
            rotation_id=rotation_id,
        )
        loop = asyncio.get_running_loop()
        task = loop.create_task(
            self._run_debounced_repost(effect=effect),
            name=f"grouchibot-rotation-v2-sticky-{rotation_id}",
        )
        self._pending_reposts[rotation_id] = task

    def _sync_sticky_store_after_publish(
        self,
        *,
        rotation: RotationRecord,
        sticky_message_id: int,
        snapshot: StickyBoardSnapshot,
    ) -> None:
        """Stores the published sticky board ID while preserving any concurrent newer chat message.

        Discord may emit `on_message` for our own newly sent board while the previous sticky ID is
        still cached, scheduling a spurious debounce. Re-peeking `last_seen_message_id` right before
        writing lets us cancel that self-triggered timer or keep/schedule a repost if real chat
        arrived while `edit()`/`send()`/cleanup was awaiting.
        """
        latest = self._sticky_store.peek(channel_id=rotation.channel_id)
        last_seen = sticky_message_id
        if latest is not None and latest.rotation_id == rotation.id:
            last_seen = max(sticky_message_id, latest.last_seen_message_id)
        self._sticky_store.put(
            StickyChannelState(
                server_id=rotation.server_id,
                channel_id=rotation.channel_id,
                rotation_id=rotation.id,
                sticky_message_id=sticky_message_id,
                last_seen_message_id=last_seen,
                claimable_gaps=snapshot.claimable_gaps,
                has_multiple_teams=snapshot.has_multiple_teams,
            )
        )
        if last_seen == sticky_message_id:
            self._cancel_pending_repost(rotation_id=rotation.id)
        else:
            self._schedule_debounced_repost(
                server_id=rotation.server_id,
                channel_id=rotation.channel_id,
                rotation_id=rotation.id,
                reset_existing=False,
            )

    async def _delete_candidate_messages(
        self,
        *,
        server_id: int,
        candidates: tuple[tuple[int, int | None], ...],
        exclude_message_id: int | None = None,
    ) -> None:
        """Best-effort deletes unique `(channel_id, message_id)` sticky message pairs."""
        seen: set[tuple[int, int]] = set()
        for channel_id, message_id in candidates:
            if not is_strict_int(message_id) or message_id <= 0:
                continue
            if exclude_message_id is not None and message_id == exclude_message_id:
                continue
            pair = (channel_id, message_id)
            if pair in seen:
                continue
            seen.add(pair)
            # Omit rotation_id so deleting stale messages from an old channel after a move
            # never auto-stops the running rotation on its healthy new channel.
            channel, _stop_reason = await resolve_sendable_rotation_channel(
                bot=self._bot,
                server_id=server_id,
                channel_id=channel_id,
            )
            if channel is not None:
                await safe_delete_message(channel=channel, message_id=message_id, log=logger)

    async def _remove_sticky_board_locked(self, *, effect: StickyBoardEffect) -> None:
        """Deletes any tracked sticky message, clears the runtime store, and clears DB state."""
        cached_state = self._sticky_store.peek_by_rotation(rotation_id=effect.rotation_id)
        candidates: list[tuple[int, int | None]] = [(effect.channel_id, effect.sticky_message_id)]
        matches_cached_channel = cached_state is not None and cached_state.channel_id == effect.channel_id
        if matches_cached_channel:
            assert cached_state is not None
            candidates.append((cached_state.channel_id, cached_state.sticky_message_id))

        await self._delete_candidate_messages(
            server_id=effect.server_id,
            candidates=tuple(candidates),
        )
        if cached_state is None or matches_cached_channel:
            self._sticky_store.delete(rotation_id=effect.rotation_id)
        await set_sticky_board_message_id(
            server_id=effect.server_id,
            rotation_id=effect.rotation_id,
            sticky_message_id=None,
            expected_channel_id=effect.channel_id,
            expected_sticky_message_id=effect.sticky_message_id if effect.sticky_message_id is not None else UNSET,
            uow_factory=self._uow_factory,
        )

    async def _refresh_sticky_board_locked(self, *, effect: StickyBoardEffect) -> RotationStopReason | None:
        """Refreshes a rotation's sticky board via in-place edit or fresh repost.

        Returns a `RotationStopReason` instead of invoking `self._on_channel_unreachable` directly
        so `handle_sticky_effect` can release the per-rotation lock before auto-stop runs.
        """
        snapshot = await load_sticky_board_snapshot(
            server_id=effect.server_id,
            rotation_id=effect.rotation_id,
            uow_factory=self._uow_factory,
        )
        cached_state = self._sticky_store.peek_by_rotation(rotation_id=effect.rotation_id)

        # Remove any existing sticky message when the rotation stopped or has no claimable gaps left.
        if snapshot is None or not snapshot.should_display:
            candidates: list[tuple[int, int | None]] = [(effect.channel_id, effect.sticky_message_id)]
            if snapshot is not None:
                candidates.append((snapshot.rotation.channel_id, snapshot.rotation.sticky_message_id))
            if cached_state is not None:
                candidates.append((cached_state.channel_id, cached_state.sticky_message_id))
            await self._delete_candidate_messages(
                server_id=effect.server_id,
                candidates=tuple(candidates),
            )
            self._sticky_store.delete(rotation_id=effect.rotation_id)
            if snapshot is not None and snapshot.rotation.sticky_message_id is not None:
                await set_sticky_board_message_id(
                    server_id=snapshot.rotation.server_id,
                    rotation_id=snapshot.rotation.id,
                    sticky_message_id=None,
                    expected_channel_id=snapshot.rotation.channel_id,
                    expected_sticky_message_id=snapshot.rotation.sticky_message_id,
                    uow_factory=self._uow_factory,
                )
            return None

        rotation = snapshot.rotation
        embed_color = await resolve_rotation_embed_color(server_id=rotation.server_id)
        view = build_sticky_board_view(
            rotation=rotation,
            claimable_gaps=snapshot.claimable_gaps,
            has_multiple_teams=snapshot.has_multiple_teams,
            embed_color=embed_color,
        )

        is_same_channel = cached_state is None or cached_state.channel_id == rotation.channel_id
        existing_msg_id = rotation.sticky_message_id
        if existing_msg_id is None and cached_state is not None and cached_state.channel_id == rotation.channel_id:
            existing_msg_id = cached_state.sticky_message_id
        is_buried = (
            cached_state is not None and cached_state.channel_id == rotation.channel_id and cached_state.is_buried
        )

        channel, stop_reason = await resolve_sendable_rotation_channel(
            bot=self._bot,
            server_id=rotation.server_id,
            channel_id=rotation.channel_id,
            rotation_id=rotation.id,
        )
        if channel is None:
            return stop_reason

        # Fast path: edit the existing board in place when it is still on the same channel and not buried.
        if existing_msg_id is not None and is_same_channel and not is_buried:
            try:
                await channel.get_partial_message(existing_msg_id).edit(
                    view=view,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except discord.NotFound:
                # Message was manually deleted; fall through to post a replacement board.
                pass
            except discord.HTTPException as err:
                stop_reason = classify_channel_stop_reason(error=err)
                if stop_reason is not None:
                    return stop_reason
                raise
            else:
                self._sync_sticky_store_after_publish(
                    rotation=rotation,
                    sticky_message_id=existing_msg_id,
                    snapshot=snapshot,
                )
                return None

        # Repost path: post a new board at the bottom, persist its ID, and clean up superseded messages.
        try:
            sent = await channel.send(
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException as err:
            stop_reason = classify_channel_stop_reason(error=err)
            if stop_reason is not None:
                return stop_reason
            raise

        persisted = await set_sticky_board_message_id(
            server_id=rotation.server_id,
            rotation_id=rotation.id,
            sticky_message_id=sent.id,
            expected_channel_id=rotation.channel_id,
            uow_factory=self._uow_factory,
        )
        # If the rotation was deleted, stopped, moved channels, or already persisted a newer
        # board while sending, delete the newly posted orphan message without caching it.
        if (
            persisted is None
            or persisted.status is not RotationStatus.RUNNING
            or persisted.channel_id != rotation.channel_id
            or persisted.sticky_message_id != sent.id
        ):
            await safe_delete_message(channel=channel, message_id=sent.id, log=logger)
            if (
                persisted is None
                or persisted.status is not RotationStatus.RUNNING
                or (
                    persisted.channel_id != rotation.channel_id
                    and cached_state is not None
                    and cached_state.channel_id == rotation.channel_id
                )
            ):
                self._sticky_store.delete(rotation_id=rotation.id)
            return None

        old_candidates: list[tuple[int, int | None]] = [
            (rotation.channel_id, existing_msg_id),
            (effect.channel_id, effect.sticky_message_id),
        ]
        if cached_state is not None:
            old_candidates.append((cached_state.channel_id, cached_state.sticky_message_id))
        await self._delete_candidate_messages(
            server_id=rotation.server_id,
            candidates=tuple(old_candidates),
            exclude_message_id=sent.id,
        )
        self._sync_sticky_store_after_publish(
            rotation=rotation,
            sticky_message_id=sent.id,
            snapshot=snapshot,
        )
        return None

    async def _run_debounced_repost(self, *, effect: StickyBoardEffect) -> None:
        current_task = asyncio.current_task()
        try:
            await asyncio.sleep(self._debounce_seconds)
            if self._closed:
                return
            await self.handle_sticky_effect(effect)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception(
                "Debounced sticky board repost failed for rotation %s in server %s",
                effect.rotation_id,
                effect.server_id,
            )
        finally:
            if self._pending_reposts.get(effect.rotation_id) is current_task:
                self._pending_reposts.pop(effect.rotation_id, None)

    async def handle_sticky_effect(self, effect: StickyBoardEffect) -> None:
        """Applies one sticky board refresh or remove effect serialized per rotation."""
        if self._closed:
            return
        self._cancel_pending_repost(rotation_id=effect.rotation_id)
        stop_reason: RotationStopReason | None = None
        async with self._locks.acquire(effect.rotation_id):
            if self._closed:
                return
            if effect.remove:
                await self._remove_sticky_board_locked(effect=effect)
            else:
                stop_reason = await self._refresh_sticky_board_locked(effect=effect)
        # Invoke the unreachable callback outside the per-rotation lock so auto-stop can emit
        # a remove effect for this same rotation without deadlocking on the non-reentrant lock.
        if stop_reason is not None:
            await invoke_unreachable_callback(
                callback=self._on_channel_unreachable,
                server_id=effect.server_id,
                rotation_id=effect.rotation_id,
                reason=stop_reason,
                log=logger,
            )

    def handle_channel_message(self, *, channel_id: int, message_id: int) -> None:
        """Tracks newer chat messages on sticky channels and schedules a debounced repost."""
        if self._closed:
            return
        state = self._sticky_store.peek(channel_id=channel_id)
        if state is None or message_id <= state.sticky_message_id:
            return
        updated = self._sticky_store.record_message_seen(channel_id=channel_id, message_id=message_id)
        if updated is None or not updated.is_buried:
            return

        self._schedule_debounced_repost(
            server_id=updated.server_id,
            channel_id=updated.channel_id,
            rotation_id=updated.rotation_id,
            reset_existing=True,
        )

    async def aclose(self) -> None:
        """Prevents new sticky updates and cancels all pending debounced repost tasks."""
        self._closed = True
        tasks = list(self._pending_reposts.values())
        self._pending_reposts.clear()
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task
