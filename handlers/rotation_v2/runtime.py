"""Runtime controller wiring rotation v2 scheduler, hook worker, sticky publisher, and Discord views."""

import logging
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any
from uuid import UUID

import discord

from data.client import is_client_initialized
from data.rotation_v2.cache import get_rotation_channel_cache
from data.rotation_v2.constants import RotationWakeKind
from data.rotation_v2.protocols import RotationChannelCacheProtocol, RotationUnitOfWorkFactory
from services.rotation_hooks import clear_rotation_hook_listeners, register_rotation_hook_listeners
from services.rotation_v2.common import RotationRef
from services.rotation_v2.constants import RotationStopReason
from services.rotation_v2.effects import RotationEffectDispatcher, SchedulerWakeEffect
from services.rotation_v2.eligibility import ServerMembershipSnapshot
from services.rotation_v2.hooks.types import OfflineDepartureReconcileSummary
from services.rotation_v2.hooks.worker import RotationHookWorker
from services.rotation_v2.lifecycle import auto_stop_rotation
from services.rotation_v2.scheduler.runner import RotationWakeScheduler
from services.rotation_v2.sticky import StickyBoardStoreProtocol, get_sticky_board_store
from utils.user import is_guild_chunked
from views.rotation_v2.common import (
    RotationV2ViewRuntime,
    build_server_membership_snapshot,
    clear_rotation_v2_view_runtime,
    extract_positive_snowflake,
    get_rotation_v2_view_runtime,
    register_rotation_v2_view_runtime,
)
from views.rotation_v2.shift_views import ROTATION_V2_DYNAMIC_ITEMS

from .delivery import RotationDiscordDelivery
from .sticky_publisher import DEFAULT_STICKY_REPOST_DEBOUNCE_SECONDS, StickyBoardPublisher

logger = logging.getLogger(__name__)

_default_runtime: "RotationV2Runtime | None" = None


def get_rotation_v2_runtime() -> "RotationV2Runtime | None":
    """Returns the currently registered process-wide `RotationV2Runtime`, if any."""
    return _default_runtime


def set_rotation_v2_runtime(runtime: "RotationV2Runtime | None") -> None:
    """Sets or clears the process-wide `RotationV2Runtime` instance."""
    global _default_runtime
    _default_runtime = runtime


def clear_rotation_v2_runtime() -> None:
    """Clears the process-wide `RotationV2Runtime` reference."""
    global _default_runtime
    _default_runtime = None


class RotationV2Runtime:
    """Coordinates background workers, effect dispatching, sticky boards, and Discord delivery for v2."""

    def __init__(
        self,
        *,
        bot: discord.Client,
        channel_cache: RotationChannelCacheProtocol | None = None,
        sticky_store: StickyBoardStoreProtocol | None = None,
        uow_factory: RotationUnitOfWorkFactory | None = None,
        debounce_seconds: float = DEFAULT_STICKY_REPOST_DEBOUNCE_SECONDS,
        now_fn: Any | None = None,
    ) -> None:
        self._bot = bot
        self._uow_factory = uow_factory
        self._channel_cache = channel_cache if channel_cache is not None else get_rotation_channel_cache()
        self._sticky_store = sticky_store if sticky_store is not None else get_sticky_board_store()
        self._dynamic_items_registered = False
        self._global_hooks_registered = False
        self._closed = False
        self._registered_view_runtime: RotationV2ViewRuntime | None = None

        self.sticky_publisher = StickyBoardPublisher(
            bot=bot,
            sticky_store=self._sticky_store,
            uow_factory=uow_factory,
            debounce_seconds=debounce_seconds,
            on_channel_unreachable=self._handle_channel_unreachable,
        )
        self.delivery = RotationDiscordDelivery(
            bot=bot,
            uow_factory=uow_factory,
            on_channel_unreachable=self._handle_channel_unreachable,
        )
        # Construct dispatcher first, then bind wake_scheduler once created below.
        self.dispatcher = RotationEffectDispatcher(
            channel_cache=self._channel_cache,
            sticky_store=self._sticky_store,
            sticky_handler=self.sticky_publisher.handle_sticky_effect,
            wake_handler=self._notify_wake,
        )
        self.wake_scheduler = RotationWakeScheduler(
            membership_provider=self._build_membership_snapshot,
            wait_until_ready_fn=self._wait_until_ready,
            is_client_initialized_fn=self._is_db_initialized,
            sticky_store=self._sticky_store,
            dispatcher=self.dispatcher,
            uow_factory=uow_factory,
            now_fn=now_fn,
            on_wake_dispatched=self.delivery.handle_wake_dispatch_result,
            on_startup_recovery=self.delivery.handle_startup_recovery_result,
        )
        self.hook_worker = RotationHookWorker(
            membership_provider=self._build_membership_snapshot,
            offline_memberships_provider=self._build_offline_memberships,
            wait_until_ready_fn=self._wait_until_ready,
            is_client_initialized_fn=self._is_db_initialized,
            channel_cache=self._channel_cache,
            dispatcher=self.dispatcher,
            uow_factory=uow_factory,
            now_fn=now_fn,
            on_reconcile_summary=self.delivery.handle_hook_reconcile_summary,
            on_offline_departure_summary=self._handle_offline_departure_summary,
        )

    def _is_db_initialized(self) -> bool:
        return is_client_initialized()

    async def _wait_until_ready(self) -> None:
        wait_fn: Callable[[], Awaitable[object]] | None = getattr(self._bot, "wait_until_ready", None)
        if wait_fn is not None:
            await wait_fn()

    async def _handle_offline_departure_summary(self, summary: OfflineDepartureReconcileSummary) -> None:
        await self.delivery.handle_hook_reconcile_summary(summary.reconcile_summary)

    def _notify_wake(self, effect: Any) -> None:
        self.wake_scheduler.notify_wake(effect)

    def _build_membership_snapshot(self, server_id: int) -> ServerMembershipSnapshot | None:
        guild = self._bot.get_guild(server_id) if callable(getattr(self._bot, "get_guild", None)) else None
        return build_server_membership_snapshot(guild=guild, server_id=server_id)

    def _build_offline_memberships(self) -> tuple[ServerMembershipSnapshot, ...]:
        guilds = getattr(self._bot, "guilds", ())
        snapshots: list[ServerMembershipSnapshot] = []
        for guild in guilds:
            if not is_guild_chunked(guild=guild):
                continue
            guild_id = extract_positive_snowflake(value=getattr(guild, "id", None))
            if guild_id is None:
                continue
            snapshot = build_server_membership_snapshot(guild=guild, server_id=guild_id)
            if snapshot is not None:
                snapshots.append(snapshot)
        return tuple(snapshots)

    async def _handle_channel_unreachable(
        self,
        *,
        server_id: int,
        rotation_id: UUID,
        reason: RotationStopReason,
    ) -> None:
        """Auto-stops a rotation when Discord reports its bound channel deleted, locked, or inaccessible."""
        try:
            stopped = await auto_stop_rotation(
                server_id=server_id,
                rotation=RotationRef.by_id(rotation_id),
                reason=reason,
                dispatcher=self.dispatcher,
                uow_factory=self._uow_factory,
            )
            if stopped is not None and reason is not RotationStopReason.CHANNEL_DELETED:
                await self.delivery.delete_channel_messages(
                    server_id=server_id,
                    channel_id=stopped.rotation.channel_id,
                    message_ids=(*stopped.cancelled_checkin_message_ids, *stopped.cancelled_fill_message_ids),
                )
        except Exception:
            logger.exception(
                "Failed to auto-stop unreachable rotation %s in server %s (reason=%s)",
                rotation_id,
                server_id,
                reason,
            )

    @property
    def channel_cache(self) -> RotationChannelCacheProtocol:
        """Returns the channel-binding cache owned by this runtime."""
        return self._channel_cache

    @property
    def sticky_store(self) -> StickyBoardStoreProtocol:
        """Returns the sticky board store owned by this runtime."""
        return self._sticky_store

    def build_view_runtime(self) -> RotationV2ViewRuntime:
        """Builds the `RotationV2ViewRuntime` hooks wired to this runtime's dispatcher and delivery."""
        return RotationV2ViewRuntime(
            dispatcher=self.dispatcher,
            on_checkin_declined=self.delivery.handle_checkin_declined,
            on_cover_kept=self.delivery.handle_cover_kept,
            on_cover_dropped=self.delivery.handle_cover_dropped,
            on_slot_claimed=self.delivery.handle_slot_claimed,
        )

    def register_dynamic_items(self) -> None:
        """Idempotently registers all persistent v2 DynamicItem controls on the Discord client."""
        if self._dynamic_items_registered:
            return
        add_items = getattr(self._bot, "add_dynamic_items", None)
        if callable(add_items):
            add_items(*ROTATION_V2_DYNAMIC_ITEMS)
            self._dynamic_items_registered = True

    def start(
        self,
        *,
        register_dynamic_items: bool = True,
        register_view_runtime: bool = True,
        register_global_hooks: bool = False,
    ) -> None:
        """Starts background workers and registers Discord hooks.

        `register_global_hooks` defaults to False so v2 never overrides v1's global hook listeners
        until the final cutover enables it explicitly.
        """
        if self._closed:
            raise RuntimeError("Cannot start a closed RotationV2Runtime.")
        # Start workers before mutating global registries so startup failures leave globals untouched.
        self.wake_scheduler.start()
        self.hook_worker.start()
        if register_dynamic_items:
            self.register_dynamic_items()
        if register_view_runtime:
            view_runtime = self.build_view_runtime()
            self._registered_view_runtime = view_runtime
            register_rotation_v2_view_runtime(view_runtime)
        if register_global_hooks and not self._global_hooks_registered:
            register_rotation_hook_listeners(
                on_user_updated=self.hook_worker.enqueue_user_update,
                on_server_config_updated=self.hook_worker.enqueue_server_config_update,
            )
            self._global_hooks_registered = True

    def notify_wake_at(self, *, wake_at_utc: datetime, rotation_id: UUID | None = None) -> None:
        """Helper forwarding an external wake timestamp directly to the wake scheduler."""
        self.wake_scheduler.notify_wake(
            SchedulerWakeEffect(
                wake_kind=RotationWakeKind.PLAYTIME_BOUNDARY,
                wake_at_utc=wake_at_utc,
                rotation_id=rotation_id,
            )
        )

    async def aclose(self) -> None:
        """Stops workers, cancels pending sticky reposts, and clears hooks owned by this runtime."""
        self._closed = True
        try:
            await self.hook_worker.aclose()
        finally:
            try:
                await self.wake_scheduler.aclose()
            finally:
                try:
                    await self.sticky_publisher.aclose()
                finally:
                    if (
                        self._registered_view_runtime is not None
                        and get_rotation_v2_view_runtime() == self._registered_view_runtime
                    ):
                        clear_rotation_v2_view_runtime()
                    self._registered_view_runtime = None
                    if self._global_hooks_registered:
                        clear_rotation_hook_listeners(
                            on_user_updated=self.hook_worker.enqueue_user_update,
                            on_server_config_updated=self.hook_worker.enqueue_server_config_update,
                        )
                        self._global_hooks_registered = False
                    if get_rotation_v2_runtime() is self:
                        clear_rotation_v2_runtime()
