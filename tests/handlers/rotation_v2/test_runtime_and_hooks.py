"""Unit tests for `handlers.rotation_v2.runtime` and `handlers.rotation_v2.hooks`."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from data.rotation_v2.cache import RotationChannelCache
from data.rotation_v2.constants import RotationStatus
from handlers.rotation_v2 import hooks as hooks_mod
from handlers.rotation_v2 import runtime as runtime_mod
from handlers.rotation_v2.hooks import (
    handle_rotation_v2_member_remove,
    handle_rotation_v2_member_update,
    handle_rotation_v2_message,
    handle_rotation_v2_raw_member_remove,
)
from handlers.rotation_v2.runtime import (
    RotationV2Runtime,
    get_rotation_v2_runtime,
    set_rotation_v2_runtime,
)
from services.rotation_hooks import notify_rotation_user_updated
from services.rotation_v2.constants import RotationStopReason
from tests.handlers.rotation_v2.helpers import make_binding, make_rotation
from views.rotation_v2.common import get_rotation_v2_view_runtime
from views.rotation_v2.shift_views import ROTATION_V2_DYNAMIC_ITEMS


async def test_runtime_start_and_aclose_respect_global_hook_flag() -> None:
    bot = MagicMock(spec=discord.Client)
    bot.add_dynamic_items = MagicMock()
    bot.get_guild = MagicMock(return_value=None)
    bot.guilds = []
    runtime = RotationV2Runtime(bot=bot)
    set_rotation_v2_runtime(runtime)
    assert get_rotation_v2_runtime() is runtime

    with (
        patch.object(runtime.wake_scheduler, "start") as wake_start,
        patch.object(runtime.wake_scheduler, "aclose", new=AsyncMock()) as wake_close,
        patch.object(runtime.hook_worker, "start") as hook_start,
        patch.object(runtime.hook_worker, "aclose", new=AsyncMock()) as hook_close,
        patch.object(runtime.sticky_publisher, "aclose", new=AsyncMock()) as sticky_close,
    ):
        # Default start does not hijack v1 global rotation hooks.
        runtime.start()
        bot.add_dynamic_items.assert_called_once_with(*ROTATION_V2_DYNAMIC_ITEMS)
        wake_start.assert_called_once()
        hook_start.assert_called_once()
        assert get_rotation_v2_view_runtime().dispatcher is runtime.dispatcher

        with patch.object(runtime.hook_worker, "enqueue_user_update") as enqueue_mock:
            notify_rotation_user_updated(user_id=10, server_id=100)
            enqueue_mock.assert_not_called()

        await runtime.aclose()
        hook_close.assert_awaited_once()
        wake_close.assert_awaited_once()
        sticky_close.assert_awaited_once()
        assert get_rotation_v2_view_runtime().dispatcher is None
        assert get_rotation_v2_runtime() is None

        # Starting a closed runtime fails fast without mutating global registries.
        with pytest.raises(RuntimeError, match="closed"):
            runtime.start()
        assert get_rotation_v2_view_runtime().dispatcher is None


async def test_runtime_unreachable_callback_auto_stops_and_cleans_messages() -> None:
    rot = make_rotation()
    bot = MagicMock(spec=discord.Client)
    bot.get_guild = MagicMock(return_value=None)
    runtime = RotationV2Runtime(bot=bot)
    stopped = SimpleNamespace(
        rotation=rot,
        cancelled_checkin_message_ids=(10,),
        cancelled_fill_message_ids=(20,),
    )

    with (
        patch.object(runtime_mod, "auto_stop_rotation", new=AsyncMock(return_value=stopped)) as stop_mock,
        patch.object(runtime.delivery, "delete_channel_messages", new=AsyncMock()) as delete_mock,
    ):
        await runtime._handle_channel_unreachable(
            server_id=rot.server_id,
            rotation_id=rot.id,
            reason=RotationStopReason.CHANNEL_LOCKED,
        )
        stop_mock.assert_awaited_once()
        delete_mock.assert_awaited_once_with(
            server_id=rot.server_id,
            channel_id=rot.channel_id,
            message_ids=(10, 20),
        )


async def test_hook_listeners_fast_exit_and_enqueue() -> None:
    bot = MagicMock()
    bot.connect_db = True
    runtime = MagicMock()
    runtime.hook_worker = MagicMock()
    runtime.sticky_publisher = MagicMock()

    rot = make_rotation(status=RotationStatus.RUNNING)
    cache = RotationChannelCache()
    cache.put_server_bindings(server_id=100, bindings=(make_binding(rotation=rot),))
    cache.put_server_bindings(server_id=200, bindings=())

    role_blocked = SimpleNamespace(id=77)
    before = MagicMock(spec=discord.Member, roles=[])
    after = MagicMock(spec=discord.Member, id=10, bot=False, system=False, roles=[role_blocked])
    after.guild = SimpleNamespace(id=100)

    # Disjoint blocked roles -> no enqueue.
    with patch.object(
        hooks_mod,
        "peek_cached_server_config",
        return_value=SimpleNamespace(blocked_role_ids=frozenset({99})),
    ):
        await handle_rotation_v2_member_update(
            bot=bot,
            before=before,
            after=after,
            runtime=runtime,
            channel_cache=cache,
        )
    runtime.hook_worker.enqueue_user_update.assert_not_called()

    # Matching blocked role -> enqueue user update.
    with patch.object(
        hooks_mod,
        "peek_cached_server_config",
        return_value=SimpleNamespace(blocked_role_ids=frozenset({77})),
    ):
        await handle_rotation_v2_member_update(
            bot=bot,
            before=before,
            after=after,
            runtime=runtime,
            channel_cache=cache,
        )
    runtime.hook_worker.enqueue_user_update.assert_called_once_with(user_id=10, server_id=100)

    # Matching blocked role on a STOPPED rotation still enqueues user update.
    stopped_cache = RotationChannelCache()
    stopped_cache.put_server_bindings(
        server_id=100,
        bindings=(make_binding(rotation=make_rotation(status=RotationStatus.STOPPED)),),
    )
    runtime.hook_worker.enqueue_user_update.reset_mock()
    with patch.object(
        hooks_mod,
        "peek_cached_server_config",
        return_value=SimpleNamespace(blocked_role_ids=frozenset({77})),
    ):
        await handle_rotation_v2_member_update(
            bot=bot,
            before=before,
            after=after,
            runtime=runtime,
            channel_cache=stopped_cache,
        )
    runtime.hook_worker.enqueue_user_update.assert_called_once_with(user_id=10, server_id=100)

    # Member remove skips empty server 200 and enqueues rotation server 100.
    removed_empty = MagicMock(spec=discord.Member, id=11, bot=False, system=False)
    removed_empty.guild = SimpleNamespace(id=200)
    await handle_rotation_v2_member_remove(bot=bot, member=removed_empty, runtime=runtime, channel_cache=cache)
    runtime.hook_worker.enqueue_member_departure.assert_not_called()

    removed_rot = MagicMock(spec=discord.Member, id=12, bot=False, system=False)
    removed_rot.guild = SimpleNamespace(id=100)
    await handle_rotation_v2_member_remove(bot=bot, member=removed_rot, runtime=runtime, channel_cache=cache)
    runtime.hook_worker.enqueue_member_departure.assert_called_once_with(server_id=100, user_id=12)

    # Raw member remove skips cached Member payload and enqueues uncached User payload.
    raw_member_payload = SimpleNamespace(guild_id=100, user=removed_rot)
    await handle_rotation_v2_raw_member_remove(
        bot=bot,
        payload=raw_member_payload,  # type: ignore[arg-type]
        runtime=runtime,
        channel_cache=cache,
    )
    assert runtime.hook_worker.enqueue_member_departure.call_count == 1

    raw_user_payload = SimpleNamespace(guild_id=100, user=SimpleNamespace(id=13, bot=False, system=False))
    await handle_rotation_v2_raw_member_remove(
        bot=bot,
        payload=raw_user_payload,  # type: ignore[arg-type]
        runtime=runtime,
        channel_cache=cache,
    )
    assert runtime.hook_worker.enqueue_member_departure.call_count == 2

    # Message listener forwards channel/message IDs in O(1) memory.
    msg = MagicMock(spec=discord.Message, id=999)
    msg.channel = SimpleNamespace(id=200)
    handle_rotation_v2_message(bot=bot, message=msg, runtime=runtime)
    runtime.sticky_publisher.handle_channel_message.assert_called_once_with(channel_id=200, message_id=999)
