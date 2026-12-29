"""Unit tests for `handlers.rotation_v2.sticky_publisher`."""

import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from data.rotation_v2.constants import RotationStatus
from handlers.rotation_v2 import delivery_helpers as delivery_helpers_mod
from handlers.rotation_v2 import sticky_publisher as sticky_mod
from handlers.rotation_v2.sticky_publisher import StickyBoardPublisher
from services.rotation_v2.constants import RotationStopReason
from services.rotation_v2.effects import StickyBoardEffect
from services.rotation_v2.scheduler.types import StickyBoardSnapshot
from services.rotation_v2.sticky import StickyBoardStore, StickyChannelState
from tests.handlers.rotation_v2.helpers import make_channel, make_gap, make_http_exception, make_rotation
from utils.discord import GuildChannelResolution, GuildChannelStatus


def _bot_for_channel(channel: MagicMock) -> MagicMock:
    bot = MagicMock(spec=discord.Client)
    guild = MagicMock(spec=discord.Guild)
    guild.id = 100
    guild.get_channel = MagicMock(return_value=channel)
    guild.get_channel_or_thread = MagicMock(return_value=channel)
    bot.get_guild = MagicMock(return_value=guild)
    bot.get_channel = MagicMock(return_value=channel)
    return bot


async def test_refresh_edits_in_place_when_unburied_and_reposts_on_not_found() -> None:
    rot = make_rotation(sticky_message_id=500)
    channel = make_channel(channel_id=rot.channel_id)
    store = StickyBoardStore()
    gap = make_gap()
    store.put(
        StickyChannelState(
            server_id=rot.server_id,
            channel_id=rot.channel_id,
            rotation_id=rot.id,
            sticky_message_id=500,
            last_seen_message_id=500,
            claimable_gaps=(gap,),
        )
    )
    publisher = StickyBoardPublisher(bot=_bot_for_channel(channel), sticky_store=store)
    snapshot = StickyBoardSnapshot(rotation=rot, claimable_gaps=(gap,), has_multiple_teams=False)

    with (
        patch.object(sticky_mod, "load_sticky_board_snapshot", new=AsyncMock(return_value=snapshot)),
        patch.object(sticky_mod, "resolve_rotation_embed_color", new=AsyncMock(return_value=0x123456)),
        patch.object(
            sticky_mod,
            "set_sticky_board_message_id",
            new=AsyncMock(return_value=replace(rot, sticky_message_id=601)),
        ) as persist_mock,
    ):
        await publisher.handle_sticky_effect(
            StickyBoardEffect(server_id=rot.server_id, channel_id=rot.channel_id, rotation_id=rot.id)
        )
        channel.partial_msgs[500].edit.assert_awaited_once()
        channel.send.assert_not_awaited()
        persist_mock.assert_not_awaited()

        # Simulate user deleting the sticky message -> falls through to fresh send.
        channel.partial_msgs[500].edit.side_effect = make_http_exception(code=10008, status=404, cls=discord.NotFound)
        channel.send = AsyncMock(return_value=MagicMock(id=601))
        await publisher.handle_sticky_effect(
            StickyBoardEffect(server_id=rot.server_id, channel_id=rot.channel_id, rotation_id=rot.id)
        )
        channel.send.assert_awaited_once()
        persist_mock.assert_awaited_once()
        assert store.peek_by_rotation(rotation_id=rot.id).sticky_message_id == 601  # type: ignore[union-attr]


async def test_refresh_deletes_orphan_when_persist_returns_none() -> None:
    rot = make_rotation(sticky_message_id=None)
    channel = make_channel(channel_id=rot.channel_id)
    store = StickyBoardStore()
    gap = make_gap()
    publisher = StickyBoardPublisher(bot=_bot_for_channel(channel), sticky_store=store)
    snapshot = StickyBoardSnapshot(rotation=rot, claimable_gaps=(gap,), has_multiple_teams=False)
    channel.send = AsyncMock(return_value=MagicMock(id=777))

    with (
        patch.object(sticky_mod, "load_sticky_board_snapshot", new=AsyncMock(return_value=snapshot)),
        patch.object(sticky_mod, "resolve_rotation_embed_color", new=AsyncMock(return_value=0x123456)),
        patch.object(sticky_mod, "set_sticky_board_message_id", new=AsyncMock(return_value=None)),
    ):
        await publisher.handle_sticky_effect(
            StickyBoardEffect(server_id=rot.server_id, channel_id=rot.channel_id, rotation_id=rot.id)
        )

    channel.send.assert_awaited_once()
    channel.partial_msgs[777].delete.assert_awaited_once()
    assert store.peek_by_rotation(rotation_id=rot.id) is None


async def test_remove_and_empty_snapshot_clear_store_and_db() -> None:
    rot = make_rotation(status=RotationStatus.RUNNING, sticky_message_id=500)
    channel = make_channel(channel_id=rot.channel_id)
    store = StickyBoardStore()
    store.put(
        StickyChannelState(
            server_id=rot.server_id,
            channel_id=rot.channel_id,
            rotation_id=rot.id,
            sticky_message_id=500,
            last_seen_message_id=500,
            claimable_gaps=(make_gap(),),
        )
    )
    publisher = StickyBoardPublisher(bot=_bot_for_channel(channel), sticky_store=store)
    persist_mock = AsyncMock(return_value=rot)

    with patch.object(sticky_mod, "set_sticky_board_message_id", new=persist_mock):
        await publisher.handle_sticky_effect(
            StickyBoardEffect(
                server_id=rot.server_id,
                channel_id=rot.channel_id,
                rotation_id=rot.id,
                remove=True,
                sticky_message_id=500,
            )
        )

    channel.partial_msgs[500].delete.assert_awaited_once()
    assert store.peek_by_rotation(rotation_id=rot.id) is None
    persist_mock.assert_awaited_once()


async def test_debounce_reposts_after_quiet_delay_and_cancels_on_aclose() -> None:
    rot = make_rotation(sticky_message_id=500)
    channel = make_channel(channel_id=rot.channel_id)
    channel.send = AsyncMock(return_value=MagicMock(id=555))
    store = StickyBoardStore()
    gap = make_gap()
    store.put(
        StickyChannelState(
            server_id=rot.server_id,
            channel_id=rot.channel_id,
            rotation_id=rot.id,
            sticky_message_id=500,
            last_seen_message_id=500,
            claimable_gaps=(gap,),
        )
    )
    publisher = StickyBoardPublisher(
        bot=_bot_for_channel(channel),
        sticky_store=store,
        debounce_seconds=0.05,
    )
    snapshot = StickyBoardSnapshot(rotation=rot, claimable_gaps=(gap,), has_multiple_teams=False)

    with (
        patch.object(sticky_mod, "load_sticky_board_snapshot", new=AsyncMock(return_value=snapshot)),
        patch.object(sticky_mod, "resolve_rotation_embed_color", new=AsyncMock(return_value=0x123456)),
        patch.object(
            sticky_mod,
            "set_sticky_board_message_id",
            new=AsyncMock(return_value=replace(rot, sticky_message_id=555)),
        ),
    ):
        # Multiple chat messages coalesce into a single repost.
        publisher.handle_channel_message(channel_id=rot.channel_id, message_id=501)
        publisher.handle_channel_message(channel_id=rot.channel_id, message_id=502)
        await asyncio.sleep(0.12)
        channel.send.assert_awaited_once()
        channel.partial_msgs[500].delete.assert_awaited_once()

        # Schedule one more repost and cancel via aclose().
        publisher.handle_channel_message(channel_id=rot.channel_id, message_id=600)
        await publisher.aclose()
        assert channel.send.await_count == 1


async def test_unreachable_channel_invokes_callback() -> None:
    rot = make_rotation(sticky_message_id=500)
    store = StickyBoardStore()
    on_unreachable = AsyncMock()
    publisher = StickyBoardPublisher(
        bot=MagicMock(spec=discord.Client, get_guild=MagicMock(return_value=None)),
        sticky_store=store,
        on_channel_unreachable=on_unreachable,
    )
    snapshot = StickyBoardSnapshot(rotation=rot, claimable_gaps=(make_gap(),), has_multiple_teams=False)

    with (
        patch.object(sticky_mod, "load_sticky_board_snapshot", new=AsyncMock(return_value=snapshot)),
        patch.object(sticky_mod, "resolve_rotation_embed_color", new=AsyncMock(return_value=0x123456)),
        patch.object(
            delivery_helpers_mod,
            "resolve_guild_channel",
            new=AsyncMock(
                return_value=GuildChannelResolution(
                    channel_id=rot.channel_id, status=GuildChannelStatus.FORBIDDEN, channel=None
                )
            ),
        ),
    ):
        await publisher.handle_sticky_effect(
            StickyBoardEffect(server_id=rot.server_id, channel_id=rot.channel_id, rotation_id=rot.id)
        )

    on_unreachable.assert_awaited_once_with(
        server_id=rot.server_id,
        rotation_id=rot.id,
        reason=RotationStopReason.MISSING_PERMISSIONS,
    )


async def test_refresh_deletes_orphan_on_stop_move_or_superseded_persist() -> None:
    rot = make_rotation(channel_id=200, status=RotationStatus.RUNNING, sticky_message_id=None)
    gap = make_gap()
    snapshot = StickyBoardSnapshot(rotation=rot, claimable_gaps=(gap,), has_multiple_teams=False)

    # Case 1: Rotation stopped while send was in flight -> delete orphan and clear store.
    channel_stop = make_channel(channel_id=200)
    channel_stop.send = AsyncMock(return_value=MagicMock(id=701))
    store_stop = StickyBoardStore()
    store_stop.put(
        StickyChannelState(
            server_id=rot.server_id,
            channel_id=200,
            rotation_id=rot.id,
            sticky_message_id=500,
            last_seen_message_id=501,
            claimable_gaps=(gap,),
        )
    )
    pub_stop = StickyBoardPublisher(bot=_bot_for_channel(channel_stop), sticky_store=store_stop)
    with (
        patch.object(sticky_mod, "load_sticky_board_snapshot", new=AsyncMock(return_value=snapshot)),
        patch.object(sticky_mod, "resolve_rotation_embed_color", new=AsyncMock(return_value=0x123456)),
        patch.object(
            sticky_mod,
            "set_sticky_board_message_id",
            new=AsyncMock(return_value=replace(rot, status=RotationStatus.STOPPED, sticky_message_id=None)),
        ),
    ):
        await pub_stop.handle_sticky_effect(
            StickyBoardEffect(server_id=rot.server_id, channel_id=200, rotation_id=rot.id)
        )
    channel_stop.partial_msgs[701].delete.assert_awaited_once()
    assert store_stop.peek_by_rotation(rotation_id=rot.id) is None

    # Case 2: Rotation moved channels while send was in flight -> delete orphan and clear stale old-channel state.
    channel_move = make_channel(channel_id=200)
    channel_move.send = AsyncMock(return_value=MagicMock(id=702))
    store_move = StickyBoardStore()
    store_move.put(
        StickyChannelState(
            server_id=rot.server_id,
            channel_id=200,
            rotation_id=rot.id,
            sticky_message_id=500,
            last_seen_message_id=501,
            claimable_gaps=(gap,),
        )
    )
    pub_move = StickyBoardPublisher(bot=_bot_for_channel(channel_move), sticky_store=store_move)
    with (
        patch.object(sticky_mod, "load_sticky_board_snapshot", new=AsyncMock(return_value=snapshot)),
        patch.object(sticky_mod, "resolve_rotation_embed_color", new=AsyncMock(return_value=0x123456)),
        patch.object(
            sticky_mod,
            "set_sticky_board_message_id",
            new=AsyncMock(return_value=replace(rot, channel_id=299, sticky_message_id=999)),
        ),
    ):
        await pub_move.handle_sticky_effect(
            StickyBoardEffect(server_id=rot.server_id, channel_id=200, rotation_id=rot.id)
        )
    channel_move.partial_msgs[702].delete.assert_awaited_once()
    assert store_move.peek_by_rotation(rotation_id=rot.id) is None

    # Case 3: Newer board persisted on same channel while send was in flight -> delete orphan, keep newer store state.
    channel_newer = make_channel(channel_id=200)
    channel_newer.send = AsyncMock(return_value=MagicMock(id=703))
    store_newer = StickyBoardStore()
    store_newer.put(
        StickyChannelState(
            server_id=rot.server_id,
            channel_id=200,
            rotation_id=rot.id,
            sticky_message_id=888,
            last_seen_message_id=889,
            claimable_gaps=(gap,),
        )
    )
    pub_newer = StickyBoardPublisher(bot=_bot_for_channel(channel_newer), sticky_store=store_newer)
    with (
        patch.object(sticky_mod, "load_sticky_board_snapshot", new=AsyncMock(return_value=snapshot)),
        patch.object(sticky_mod, "resolve_rotation_embed_color", new=AsyncMock(return_value=0x123456)),
        patch.object(
            sticky_mod,
            "set_sticky_board_message_id",
            new=AsyncMock(return_value=replace(rot, channel_id=200, sticky_message_id=888)),
        ),
    ):
        await pub_newer.handle_sticky_effect(
            StickyBoardEffect(server_id=rot.server_id, channel_id=200, rotation_id=rot.id)
        )
    channel_newer.partial_msgs[703].delete.assert_awaited_once()
    assert store_newer.peek_by_rotation(rotation_id=rot.id).sticky_message_id == 888  # type: ignore[union-attr]


async def test_remove_old_channel_does_not_auto_stop_or_clear_new_channel_state() -> None:
    rot = make_rotation(channel_id=299, status=RotationStatus.RUNNING, sticky_message_id=900)
    gap = make_gap()
    store = StickyBoardStore()
    store.put(
        StickyChannelState(
            server_id=rot.server_id,
            channel_id=299,
            rotation_id=rot.id,
            sticky_message_id=900,
            last_seen_message_id=900,
            claimable_gaps=(gap,),
        )
    )
    on_unreachable = AsyncMock()
    publisher = StickyBoardPublisher(
        bot=MagicMock(spec=discord.Client, get_guild=MagicMock(return_value=None)),
        sticky_store=store,
        on_channel_unreachable=on_unreachable,
    )
    with (
        patch.object(
            delivery_helpers_mod,
            "resolve_guild_channel",
            new=AsyncMock(
                return_value=GuildChannelResolution(channel_id=200, status=GuildChannelStatus.NOT_FOUND, channel=None)
            ),
        ),
        patch.object(sticky_mod, "set_sticky_board_message_id", new=AsyncMock(return_value=rot)),
    ):
        await publisher.handle_sticky_effect(
            StickyBoardEffect(
                server_id=rot.server_id,
                channel_id=200,
                rotation_id=rot.id,
                remove=True,
                sticky_message_id=500,
            )
        )

    on_unreachable.assert_not_awaited()
    assert store.peek_by_rotation(rotation_id=rot.id) is not None
    assert store.peek_by_rotation(rotation_id=rot.id).channel_id == 299  # type: ignore[union-attr]


async def test_unreachable_callback_can_reenter_remove_without_deadlock() -> None:
    rot = make_rotation(sticky_message_id=500)
    channel = make_channel(channel_id=rot.channel_id)
    store = StickyBoardStore()
    gap = make_gap()
    store.put(
        StickyChannelState(
            server_id=rot.server_id,
            channel_id=rot.channel_id,
            rotation_id=rot.id,
            sticky_message_id=500,
            last_seen_message_id=500,
            claimable_gaps=(gap,),
        )
    )
    snapshot = StickyBoardSnapshot(rotation=rot, claimable_gaps=(gap,), has_multiple_teams=False)
    reentered = False

    async def _on_unreachable(*, server_id: int, rotation_id, reason: RotationStopReason) -> None:
        nonlocal reentered
        reentered = True
        assert reason is RotationStopReason.MISSING_PERMISSIONS
        await publisher.handle_sticky_effect(
            StickyBoardEffect(
                server_id=server_id,
                channel_id=rot.channel_id,
                rotation_id=rotation_id,
                remove=True,
                sticky_message_id=500,
            )
        )

    publisher = StickyBoardPublisher(
        bot=_bot_for_channel(channel),
        sticky_store=store,
        on_channel_unreachable=_on_unreachable,
    )
    # Trigger unreachable on the edit path, which previously held the non-reentrant per-rotation lock.
    channel.get_partial_message(500).edit.side_effect = make_http_exception(
        code=50013, status=403, cls=discord.Forbidden
    )

    with (
        patch.object(sticky_mod, "load_sticky_board_snapshot", new=AsyncMock(return_value=snapshot)),
        patch.object(sticky_mod, "resolve_rotation_embed_color", new=AsyncMock(return_value=0x123456)),
        patch.object(sticky_mod, "set_sticky_board_message_id", new=AsyncMock(return_value=None)),
    ):
        await asyncio.wait_for(
            publisher.handle_sticky_effect(
                StickyBoardEffect(server_id=rot.server_id, channel_id=rot.channel_id, rotation_id=rot.id)
            ),
            timeout=1.0,
        )

    assert reentered is True
    assert store.peek_by_rotation(rotation_id=rot.id) is None


async def test_repost_cancels_self_message_debounce_and_preserves_newer_chat() -> None:
    rot = make_rotation(sticky_message_id=500)
    channel = make_channel(channel_id=rot.channel_id)
    store = StickyBoardStore()
    gap = make_gap()
    store.put(
        StickyChannelState(
            server_id=rot.server_id,
            channel_id=rot.channel_id,
            rotation_id=rot.id,
            sticky_message_id=500,
            last_seen_message_id=505,
            claimable_gaps=(gap,),
        )
    )
    snapshot = StickyBoardSnapshot(rotation=rot, claimable_gaps=(gap,), has_multiple_teams=False)
    publisher = StickyBoardPublisher(
        bot=_bot_for_channel(channel),
        sticky_store=store,
        debounce_seconds=10.0,
    )

    # Case A: Self-message on_message(sent.id) arrives during send -> pending debounce is cancelled.
    async def _send_self(*_args, **_kwargs):
        publisher.handle_channel_message(channel_id=rot.channel_id, message_id=600)
        return MagicMock(id=600)

    channel.send = AsyncMock(side_effect=_send_self)
    with (
        patch.object(sticky_mod, "load_sticky_board_snapshot", new=AsyncMock(return_value=snapshot)),
        patch.object(sticky_mod, "resolve_rotation_embed_color", new=AsyncMock(return_value=0x123456)),
        patch.object(
            sticky_mod,
            "set_sticky_board_message_id",
            new=AsyncMock(return_value=replace(rot, sticky_message_id=600)),
        ),
    ):
        await publisher.handle_sticky_effect(
            StickyBoardEffect(server_id=rot.server_id, channel_id=rot.channel_id, rotation_id=rot.id)
        )
    state = store.peek_by_rotation(rotation_id=rot.id)
    assert state is not None
    assert state.sticky_message_id == 600
    assert state.last_seen_message_id == 600
    assert state.is_buried is False
    assert rot.id not in publisher._pending_reposts

    # Case B: Newer chat message (701) arrives while edit() is awaiting -> bury signal preserved & repost scheduled.
    async def _edit_with_concurrent_chat(*_args, **_kwargs):
        publisher.handle_channel_message(channel_id=rot.channel_id, message_id=701)

    channel.get_partial_message(600).edit = AsyncMock(side_effect=_edit_with_concurrent_chat)
    with (
        patch.object(
            sticky_mod,
            "load_sticky_board_snapshot",
            new=AsyncMock(return_value=replace(snapshot, rotation=replace(rot, sticky_message_id=600))),
        ),
        patch.object(sticky_mod, "resolve_rotation_embed_color", new=AsyncMock(return_value=0x123456)),
    ):
        await publisher.handle_sticky_effect(
            StickyBoardEffect(server_id=rot.server_id, channel_id=rot.channel_id, rotation_id=rot.id)
        )
    state_after_edit = store.peek_by_rotation(rotation_id=rot.id)
    assert state_after_edit is not None
    assert state_after_edit.last_seen_message_id == 701
    assert state_after_edit.is_buried is True
    assert rot.id in publisher._pending_reposts

    # Case C: Newer chat message (805) arrives while set_sticky_board_message_id awaits -> bury signal preserved.
    store.put(
        StickyChannelState(
            server_id=rot.server_id,
            channel_id=rot.channel_id,
            rotation_id=rot.id,
            sticky_message_id=600,
            last_seen_message_id=701,
            claimable_gaps=(gap,),
        )
    )
    channel.send = AsyncMock(return_value=MagicMock(id=800))

    async def _persist_with_concurrent_chat(**_kwargs):
        publisher.handle_channel_message(channel_id=rot.channel_id, message_id=805)
        return replace(rot, sticky_message_id=800)

    with (
        patch.object(sticky_mod, "load_sticky_board_snapshot", new=AsyncMock(return_value=snapshot)),
        patch.object(sticky_mod, "resolve_rotation_embed_color", new=AsyncMock(return_value=0x123456)),
        patch.object(
            sticky_mod, "set_sticky_board_message_id", new=AsyncMock(side_effect=_persist_with_concurrent_chat)
        ),
    ):
        await publisher.handle_sticky_effect(
            StickyBoardEffect(server_id=rot.server_id, channel_id=rot.channel_id, rotation_id=rot.id)
        )
    state_after_repost = store.peek_by_rotation(rotation_id=rot.id)
    assert state_after_repost is not None
    assert state_after_repost.sticky_message_id == 800
    assert state_after_repost.last_seen_message_id == 805
    assert state_after_repost.is_buried is True
    assert rot.id in publisher._pending_reposts
    await publisher.aclose()
