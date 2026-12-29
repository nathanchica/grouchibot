"""Unit tests for `handlers.rotation_v2.lifecycle` and `handlers.rotation_v2.shifts`."""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from data.rotation_v2.cache import RotationChannelCache
from data.rotation_v2.constants import RotationStatus
from handlers.rotation_v2 import lifecycle as lifecycle_mod
from handlers.rotation_v2 import shifts as shifts_mod
from handlers.rotation_v2.lifecycle import (
    handle_rotation_v2_channel_or_thread_deleted,
    handle_rotation_v2_channel_update,
    handle_rotation_v2_thread_update,
    handle_slash_rotation_start,
    handle_slash_rotation_stop,
)
from handlers.rotation_v2.shifts import (
    handle_slash_rotation_cover,
    handle_slash_rotation_schedule,
)
from services.rotation_v2.common import RotationActor
from services.rotation_v2.constants import RotationStopReason
from services.rotation_v2.cover import CoverRequestMode, RequestCoverResult
from services.rotation_v2.effects import EffectDispatchResult
from services.rotation_v2.lifecycle import StartRotationResult, StopRotationResult
from services.rotation_v2.queries import RotationScheduleViewResult
from services.rotation_v2.vacate import VacateBlocksResult
from tests.handlers.rotation_v2.helpers import (
    NOW,
    make_binding,
    make_interaction,
    make_opened_fill,
    make_rotation,
    make_slot,
    make_team,
)
from utils.discord import GuildChannelResolution, GuildChannelStatus
from views.rotation_v2.schedule_image import RotationSchedulePayload


async def test_start_and_stop_and_channel_safety_listeners() -> None:
    bot = MagicMock()
    bot.connect_db = True
    rot = make_rotation(status=RotationStatus.RUNNING)
    team = make_team(rotation_id=rot.id)
    slot = make_slot(rotation_id=rot.id, team_id=team.id)
    opened = make_opened_fill(rotation=rot, slot=slot, team_name=team.name)
    runtime = MagicMock()
    runtime.dispatcher = MagicMock()
    runtime.delivery = MagicMock(
        deliver_opened_fills=AsyncMock(),
        delete_channel_messages=AsyncMock(),
        send_public_view=AsyncMock(),
    )

    start_res = StartRotationResult(
        rotation=rot,
        accepted_seeds=(),
        skipped_seeds=(),
        fill_result=None,
        opened_fills=(opened,),
        has_imminent_open_gaps=True,
        effect_result=EffectDispatchResult(),
    )
    stop_res = StopRotationResult(
        rotation=rot,
        reason=RotationStopReason.MANUAL,
        closed_sessions=(),
        deleted_block_count=0,
        cancelled_checkin_ids=(),
        cancelled_fill_ids=(),
        cancelled_checkin_message_ids=(1,),
        cancelled_fill_message_ids=(2,),
        effect_result=EffectDispatchResult(),
    )

    with (
        patch(
            "handlers.rotation_v2.common.resolve_rotation_actor", new=AsyncMock(return_value=RotationActor(user_id=10))
        ),
        patch("handlers.rotation_v2.common.resolve_rotation_embed_color", new=AsyncMock(return_value=0x111111)),
        patch.object(lifecycle_mod, "run_uow_with_retry", new=AsyncMock(return_value=None)),
        patch.object(lifecycle_mod, "resolve_rotation_channel", new=AsyncMock(return_value=MagicMock())),
        patch.object(lifecycle_mod, "start_rotation", new=AsyncMock(return_value=start_res)),
        patch.object(lifecycle_mod, "stop_rotation", new=AsyncMock(return_value=stop_res)),
    ):
        await handle_slash_rotation_start(bot=bot, interaction=make_interaction(), runtime=runtime)
        await handle_slash_rotation_stop(bot=bot, interaction=make_interaction(), runtime=runtime)

    runtime.delivery.deliver_opened_fills.assert_awaited_once()
    runtime.delivery.delete_channel_messages.assert_awaited_once_with(
        server_id=rot.server_id,
        channel_id=rot.channel_id,
        message_ids=(1, 2),
    )

    # Channel safety listeners fast-exit on unbound/stopped channels and auto-stop running channels.
    cache = RotationChannelCache()
    cache.put_server_bindings(server_id=100, bindings=(make_binding(rotation=rot),))
    auto_stop_mock = AsyncMock(return_value=stop_res)

    with patch.object(lifecycle_mod, "auto_stop_rotation", new=auto_stop_mock):
        # Unbound channel -> no DB call.
        await handle_rotation_v2_channel_or_thread_deleted(
            bot=bot,
            guild_id=100,
            channel_id=999,
            runtime=runtime,
            channel_cache=cache,
        )
        auto_stop_mock.assert_not_awaited()

        # Bound running thread locked -> auto-stop with CHANNEL_LOCKED.
        before_thread = SimpleNamespace(locked=False, id=200, guild=SimpleNamespace(id=100))
        after_thread = SimpleNamespace(locked=True, id=200, guild=SimpleNamespace(id=100))
        await handle_rotation_v2_thread_update(
            bot=bot,
            before=before_thread,  # type: ignore[arg-type]
            after=after_thread,  # type: ignore[arg-type]
            runtime=runtime,
            channel_cache=cache,
        )
        assert auto_stop_mock.await_args is not None
        assert auto_stop_mock.await_args.kwargs["reason"] is RotationStopReason.CHANNEL_LOCKED

        # Bound running channel loses send_messages -> auto-stop with MISSING_PERMISSIONS.
        before_ch = SimpleNamespace(id=200, guild=SimpleNamespace(id=100, me=MagicMock()))
        after_ch = SimpleNamespace(
            id=200,
            guild=SimpleNamespace(id=100, me=MagicMock()),
            type=discord.ChannelType.text,
            permissions_for=lambda _me: discord.Permissions(view_channel=True, send_messages=False),
        )
        await handle_rotation_v2_channel_update(
            bot=bot,
            before=before_ch,  # type: ignore[arg-type]
            after=after_ch,  # type: ignore[arg-type]
            runtime=runtime,
            channel_cache=cache,
        )
        assert auto_stop_mock.await_args is not None
        assert auto_stop_mock.await_args.kwargs["reason"] is RotationStopReason.MISSING_PERMISSIONS

        # Parent channel update checks cached bound running child threads.
        thread_rot = make_rotation(channel_id=305, status=RotationStatus.RUNNING)
        thread_cache = RotationChannelCache()
        thread_cache.put_server_bindings(server_id=100, bindings=(make_binding(rotation=thread_rot),))
        auto_stop_mock.reset_mock()
        child_thread = SimpleNamespace(
            id=305,
            guild=SimpleNamespace(id=100, me=MagicMock()),
            type=discord.ChannelType.public_thread,
            permissions_for=lambda _me: discord.Permissions(view_channel=True, send_messages_in_threads=False),
        )
        parent_after = SimpleNamespace(
            id=299,
            guild=SimpleNamespace(id=100, me=MagicMock()),
            type=discord.ChannelType.text,
            threads=(child_thread,),
            permissions_for=lambda _me: discord.Permissions(view_channel=True, send_messages=True),
        )
        await handle_rotation_v2_channel_update(
            bot=bot,
            before=parent_after,  # type: ignore[arg-type]
            after=parent_after,  # type: ignore[arg-type]
            runtime=runtime,
            channel_cache=thread_cache,
        )
        auto_stop_mock.assert_awaited_once()
        assert auto_stop_mock.await_args is not None
        assert auto_stop_mock.await_args.kwargs["rotation"].rotation_id == thread_rot.id
        assert auto_stop_mock.await_args.kwargs["reason"] is RotationStopReason.MISSING_PERMISSIONS


async def test_cover_all_three_modes_and_schedule_private_vs_public() -> None:
    bot = MagicMock()
    rot = make_rotation()
    team = make_team(rotation_id=rot.id)
    slot = make_slot(rotation_id=rot.id, team_id=team.id)
    opened = make_opened_fill(rotation=rot, slot=slot, team_name=team.name, holder_user_id=10)
    runtime = MagicMock()
    runtime.dispatcher = MagicMock()
    runtime.delivery = MagicMock(
        deliver_opened_fills=AsyncMock(),
        delete_channel_messages=AsyncMock(),
        send_public_view=AsyncMock(),
    )

    active_res = RequestCoverResult(
        rotation=rot,
        slot=slot,
        team_name=team.name,
        mode=CoverRequestMode.ACTIVE_NEEDS_COVER,
        start_utc=NOW,
        end_utc=NOW + timedelta(minutes=30),
        block_count=1,
        opened_fill=opened,
        cancelled_checkin_message_ids=(50,),
    )
    imminent_vacate = VacateBlocksResult(
        rotation=rot,
        vacated_blocks=(),
        closed_sessions=(),
        cancelled_checkin_ids=(),
        cancelled_checkin_message_ids=(51,),
        cancelled_fill_ids=(),
        cancelled_fill_message_ids=(),
        opened_fills=(opened,),
    )
    imminent_res = RequestCoverResult(
        rotation=rot,
        slot=slot,
        team_name=team.name,
        mode=CoverRequestMode.IMMINENT_OPEN,
        start_utc=NOW + timedelta(minutes=10),
        end_utc=NOW + timedelta(minutes=40),
        block_count=1,
        vacate_result=imminent_vacate,
    )
    future_res = RequestCoverResult(
        rotation=rot,
        slot=slot,
        team_name=team.name,
        mode=CoverRequestMode.FUTURE_RELEASE,
        start_utc=NOW + timedelta(hours=2),
        end_utc=NOW + timedelta(hours=3),
        block_count=2,
    )

    with (
        patch(
            "handlers.rotation_v2.common.resolve_rotation_actor", new=AsyncMock(return_value=RotationActor(user_id=10))
        ),
        patch("handlers.rotation_v2.common.resolve_rotation_embed_color", new=AsyncMock(return_value=0x111111)),
        patch.object(shifts_mod, "resolve_has_multiple_teams", new=AsyncMock(return_value=False)),
        patch.object(shifts_mod, "request_cover", new=AsyncMock(side_effect=[active_res, imminent_res, future_res])),
    ):
        await handle_slash_rotation_cover(bot=bot, interaction=make_interaction(), runtime=runtime)
        await handle_slash_rotation_cover(bot=bot, interaction=make_interaction(), runtime=runtime)
        future_ix = make_interaction()
        await handle_slash_rotation_cover(bot=bot, interaction=future_ix, runtime=runtime)

    assert runtime.delivery.deliver_opened_fills.await_count == 2
    assert runtime.delivery.delete_channel_messages.await_count == 2
    runtime.delivery.send_public_view.assert_awaited_once()
    future_ix.channel.send.assert_not_awaited()

    # Schedule: private uses caller timezone and edit_original_response with no duplicate embed kwarg.
    schedule = RotationScheduleViewResult(
        rotation=rot,
        teams=(team,),
        selected_team=team,
        window_start_utc=NOW,
        window_end_utc=NOW + timedelta(hours=12),
        now_utc=NOW,
        rows=(),
    )
    payload = RotationSchedulePayload(embed=discord.Embed(title="Fallback"), file=None)
    priv_ix = make_interaction()
    pub_ix = make_interaction()

    with (
        patch.object(
            shifts_mod, "get_user_settings", new=AsyncMock(return_value=SimpleNamespace(timezone="America/Los_Angeles"))
        ),
        patch.object(shifts_mod, "get_rotation_schedule", new=AsyncMock(return_value=schedule)),
        patch.object(shifts_mod, "resolve_rotation_embed_color", new=AsyncMock(return_value=0x111111)),
        patch.object(shifts_mod, "resolve_schedule_player_labels", new=AsyncMock(return_value={})),
        patch.object(shifts_mod, "build_rotation_schedule_payload", new=AsyncMock(return_value=payload)),
    ):
        await handle_slash_rotation_schedule(bot=bot, interaction=priv_ix, public=False)
        await handle_slash_rotation_schedule(bot=bot, interaction=pub_ix, public=True)

    assert "embed" not in priv_ix.edit_original_response.await_args.kwargs
    assert priv_ix.edit_original_response.await_args.kwargs["embeds"] == [payload.embed]
    assert priv_ix.edit_original_response.await_args.kwargs["view"].message is not None
    assert "file" not in pub_ix.followup.send.await_args.kwargs
    assert pub_ix.followup.send.await_args.kwargs["embed"] is payload.embed

    # Schedule stops the view if sending fails.
    fail_ix = make_interaction()
    fail_ix.edit_original_response.side_effect = RuntimeError("send failed")
    with (
        patch.object(
            shifts_mod, "get_user_settings", new=AsyncMock(return_value=SimpleNamespace(timezone="America/Los_Angeles"))
        ),
        patch.object(shifts_mod, "get_rotation_schedule", new=AsyncMock(return_value=schedule)),
        patch.object(shifts_mod, "resolve_rotation_embed_color", new=AsyncMock(return_value=0x111111)),
        patch.object(shifts_mod, "resolve_schedule_player_labels", new=AsyncMock(return_value={})),
        patch.object(shifts_mod, "build_rotation_schedule_payload", new=AsyncMock(return_value=payload)),
        pytest.raises(RuntimeError, match="send failed"),
    ):
        await handle_slash_rotation_schedule(bot=bot, interaction=fail_ix, public=False)
    stopped_view = fail_ix.edit_original_response.await_args.kwargs["view"]
    assert stopped_view.is_finished() is True


async def test_start_precheck_skips_channel_resolution_for_non_leader_or_unbound() -> None:
    bot = MagicMock()
    runtime = MagicMock()
    runtime.dispatcher = MagicMock()
    runtime.delivery = MagicMock(deliver_opened_fills=AsyncMock(), delete_channel_messages=AsyncMock())

    # Unbound channel -> precheck raises before resolve_rotation_channel runs.
    uow_unbound = MagicMock()
    uow_unbound.rotations = SimpleNamespace(get=AsyncMock(return_value=None))
    uow_unbound.__aenter__ = AsyncMock(return_value=uow_unbound)
    uow_unbound.__aexit__ = AsyncMock(return_value=None)
    resolve_mock = AsyncMock()
    ix_unbound = make_interaction(channel_id=999)
    with (
        patch(
            "handlers.rotation_v2.common.resolve_rotation_actor",
            new=AsyncMock(return_value=RotationActor(user_id=10, is_server_admin=False)),
        ),
        patch.object(lifecycle_mod, "resolve_rotation_channel", new=resolve_mock),
        patch.object(lifecycle_mod, "start_rotation", new=AsyncMock()) as start_mock,
    ):
        await handle_slash_rotation_start(
            bot=bot,
            interaction=ix_unbound,
            runtime=runtime,
            uow_factory=lambda: uow_unbound,
        )
    resolve_mock.assert_not_awaited()
    start_mock.assert_not_awaited()

    # Bound channel but non-leader actor -> precheck rejects before resolve_rotation_channel runs.
    rot = make_rotation(status=RotationStatus.STOPPED)
    uow_non_leader = MagicMock()
    uow_non_leader.rotations = SimpleNamespace(get=AsyncMock(return_value=rot))
    uow_non_leader.roster = SimpleNamespace(list_leaders=AsyncMock(return_value=()))
    uow_non_leader.__aenter__ = AsyncMock(return_value=uow_non_leader)
    uow_non_leader.__aexit__ = AsyncMock(return_value=None)
    ix_non_leader = make_interaction(channel_id=rot.channel_id)
    with (
        patch(
            "handlers.rotation_v2.common.resolve_rotation_actor",
            new=AsyncMock(return_value=RotationActor(user_id=10, is_server_admin=False)),
        ),
        patch.object(lifecycle_mod, "resolve_rotation_channel", new=resolve_mock),
        patch.object(lifecycle_mod, "start_rotation", new=AsyncMock()) as start_mock,
    ):
        await handle_slash_rotation_start(
            bot=bot,
            interaction=ix_non_leader,
            runtime=runtime,
            uow_factory=lambda: uow_non_leader,
        )
    resolve_mock.assert_not_awaited()
    start_mock.assert_not_awaited()


async def test_cold_cache_channel_safety_warms_cache_and_checks_child_threads() -> None:
    bot = MagicMock()
    bot.connect_db = True
    runtime = MagicMock()
    runtime.dispatcher = MagicMock()
    runtime.delivery = MagicMock(delete_channel_messages=AsyncMock())

    # (a) Cold cache miss on an unbound channel warms cache once and does not call auto_stop_rotation.
    empty_cache = RotationChannelCache()
    uow_empty = MagicMock()
    uow_empty.rotations = SimpleNamespace(list_channel_bindings=AsyncMock(return_value=()))
    uow_empty.__aenter__ = AsyncMock(return_value=uow_empty)
    uow_empty.__aexit__ = AsyncMock(return_value=None)
    auto_stop_mock = AsyncMock()
    with patch.object(lifecycle_mod, "auto_stop_rotation", new=auto_stop_mock):
        await handle_rotation_v2_channel_or_thread_deleted(
            bot=bot,
            guild_id=100,
            channel_id=999,
            runtime=runtime,
            channel_cache=empty_cache,
            uow_factory=lambda: uow_empty,
        )
        await handle_rotation_v2_channel_or_thread_deleted(
            bot=bot,
            guild_id=100,
            channel_id=998,
            runtime=runtime,
            channel_cache=empty_cache,
            uow_factory=lambda: uow_empty,
        )
    uow_empty.rotations.list_channel_bindings.assert_awaited_once_with(server_id=100)
    auto_stop_mock.assert_not_awaited()

    # (b) Cold cache parent channel permission revocation warms cache and auto-stops bound running child thread.
    thread_rot = make_rotation(channel_id=305, status=RotationStatus.RUNNING)
    cold_cache = RotationChannelCache()
    uow_with_thread = MagicMock()
    uow_with_thread.rotations = SimpleNamespace(
        list_channel_bindings=AsyncMock(return_value=(make_binding(rotation=thread_rot),))
    )
    uow_with_thread.__aenter__ = AsyncMock(return_value=uow_with_thread)
    uow_with_thread.__aexit__ = AsyncMock(return_value=None)
    child_thread = SimpleNamespace(
        id=305,
        guild=SimpleNamespace(id=100, me=MagicMock()),
        type=discord.ChannelType.public_thread,
        permissions_for=lambda _me: discord.Permissions(view_channel=True, send_messages_in_threads=False),
    )
    parent_after = SimpleNamespace(
        id=299,
        guild=SimpleNamespace(id=100, me=MagicMock()),
        type=discord.ChannelType.text,
        threads=(child_thread,),
        permissions_for=lambda _me: discord.Permissions(view_channel=True, send_messages=True),
    )
    with patch.object(lifecycle_mod, "auto_stop_rotation", new=AsyncMock(return_value=None)) as stop_thread_mock:
        await handle_rotation_v2_channel_update(
            bot=bot,
            before=parent_after,  # type: ignore[arg-type]
            after=parent_after,  # type: ignore[arg-type]
            runtime=runtime,
            channel_cache=cold_cache,
            uow_factory=lambda: uow_with_thread,
        )
    uow_with_thread.rotations.list_channel_bindings.assert_awaited_once_with(server_id=100)
    stop_thread_mock.assert_awaited_once()
    assert stop_thread_mock.await_args is not None
    assert stop_thread_mock.await_args.kwargs["rotation"].rotation_id == thread_rot.id
    assert stop_thread_mock.await_args.kwargs["reason"] is RotationStopReason.MISSING_PERMISSIONS


async def test_channel_update_reconciles_archived_child_threads_warm_cache() -> None:
    bot = MagicMock()
    bot.connect_db = True
    runtime = MagicMock()
    runtime.dispatcher = MagicMock()
    runtime.delivery = MagicMock(delete_channel_messages=AsyncMock())

    archived_child_rot = make_rotation(channel_id=401, status=RotationStatus.RUNNING)
    other_parent_rot = make_rotation(channel_id=402, status=RotationStatus.RUNNING)
    cached_text_rot = make_rotation(channel_id=403, status=RotationStatus.RUNNING)
    forbidden_rot = make_rotation(channel_id=404, status=RotationStatus.RUNNING)
    deleted_rot = make_rotation(channel_id=405, status=RotationStatus.RUNNING)
    transient_rot = make_rotation(channel_id=406, status=RotationStatus.RUNNING)

    cache = RotationChannelCache()
    cache.put_server_bindings(
        server_id=100,
        bindings=(
            make_binding(rotation=archived_child_rot),
            make_binding(rotation=other_parent_rot),
            make_binding(rotation=cached_text_rot),
            make_binding(rotation=forbidden_rot),
            make_binding(rotation=deleted_rot),
            make_binding(rotation=transient_rot),
        ),
    )

    cached_text_channel = SimpleNamespace(
        id=403,
        type=discord.ChannelType.text,
        guild=SimpleNamespace(id=100),
    )
    guild = SimpleNamespace(
        id=100,
        me=MagicMock(),
        get_channel_or_thread=lambda cid: cached_text_channel if cid == 403 else None,
    )
    parent_after = SimpleNamespace(
        id=299,
        guild=guild,
        type=discord.ChannelType.text,
        threads=(),
        permissions_for=lambda _me: discord.Permissions(
            view_channel=True,
            send_messages=True,
            send_messages_in_threads=False,
        ),
    )

    resolutions = {
        401: GuildChannelResolution(
            channel_id=401,
            status=GuildChannelStatus.OK,
            channel=SimpleNamespace(
                id=401,
                type=discord.ChannelType.public_thread,
                parent_id=299,
                locked=False,
                guild=guild,
            ),
        ),
        402: GuildChannelResolution(
            channel_id=402,
            status=GuildChannelStatus.OK,
            channel=SimpleNamespace(
                id=402,
                type=discord.ChannelType.public_thread,
                parent_id=777,
                locked=False,
                guild=guild,
            ),
        ),
        404: GuildChannelResolution(channel_id=404, status=GuildChannelStatus.FORBIDDEN),
        405: GuildChannelResolution(channel_id=405, status=GuildChannelStatus.NOT_FOUND),
        406: GuildChannelResolution(channel_id=406, status=GuildChannelStatus.TRANSIENT_ERROR),
    }

    async def _fake_resolve(*, channel_id: int, **_kwargs: object) -> GuildChannelResolution:
        return resolutions[channel_id]

    resolve_mock = AsyncMock(side_effect=_fake_resolve)
    auto_stop_mock = AsyncMock(return_value=None)
    with (
        patch.object(lifecycle_mod, "resolve_guild_channel", new=resolve_mock),
        patch.object(lifecycle_mod, "auto_stop_rotation", new=auto_stop_mock),
    ):
        await handle_rotation_v2_channel_update(
            bot=bot,
            before=parent_after,  # type: ignore[arg-type]
            after=parent_after,  # type: ignore[arg-type]
            runtime=runtime,
            channel_cache=cache,
        )

    resolved_ids = [call.kwargs["channel_id"] for call in resolve_mock.await_args_list]
    assert 403 not in resolved_ids
    assert set(resolved_ids) == {401, 402, 404, 405, 406}

    stopped = {call.kwargs["rotation"].rotation_id: call.kwargs["reason"] for call in auto_stop_mock.await_args_list}
    assert stopped == {
        archived_child_rot.id: RotationStopReason.MISSING_PERMISSIONS,
        forbidden_rot.id: RotationStopReason.MISSING_PERMISSIONS,
        deleted_rot.id: RotationStopReason.CHANNEL_DELETED,
    }


async def test_channel_update_cold_cache_archived_thread_and_healthy_fast_exit() -> None:
    bot = MagicMock()
    bot.connect_db = True
    runtime = MagicMock()
    runtime.dispatcher = MagicMock()
    runtime.delivery = MagicMock(delete_channel_messages=AsyncMock())

    # (a) Cold cache: healthy text channel and voice channel with send_messages_in_threads=False skip DB and REST.
    empty_cache = RotationChannelCache()
    uow_unused = MagicMock()
    uow_unused.rotations = SimpleNamespace(list_channel_bindings=AsyncMock(return_value=()))
    uow_unused.__aenter__ = AsyncMock(return_value=uow_unused)
    uow_unused.__aexit__ = AsyncMock(return_value=None)

    healthy_guild = SimpleNamespace(id=100, me=MagicMock(), get_channel_or_thread=lambda _cid: None)
    healthy_text = SimpleNamespace(
        id=299,
        guild=healthy_guild,
        type=discord.ChannelType.text,
        threads=(),
        permissions_for=lambda _me: discord.Permissions(
            view_channel=True,
            send_messages=True,
            send_messages_in_threads=True,
        ),
    )
    voice_ch = SimpleNamespace(
        id=298,
        guild=healthy_guild,
        type=discord.ChannelType.voice,
        threads=(),
        permissions_for=lambda _me: discord.Permissions(
            view_channel=True,
            send_messages=True,
            send_messages_in_threads=False,
        ),
    )
    resolve_unused = AsyncMock()
    with patch.object(lifecycle_mod, "resolve_guild_channel", new=resolve_unused):
        await handle_rotation_v2_channel_update(
            bot=bot,
            before=healthy_text,  # type: ignore[arg-type]
            after=healthy_text,  # type: ignore[arg-type]
            runtime=runtime,
            channel_cache=empty_cache,
            uow_factory=lambda: uow_unused,
        )
        await handle_rotation_v2_channel_update(
            bot=bot,
            before=voice_ch,  # type: ignore[arg-type]
            after=voice_ch,  # type: ignore[arg-type]
            runtime=runtime,
            channel_cache=empty_cache,
            uow_factory=lambda: uow_unused,
        )
    uow_unused.rotations.list_channel_bindings.assert_not_awaited()
    resolve_unused.assert_not_awaited()

    # (b) Cold cache: losing only send_messages_in_threads warms cache once and stops archived child thread.
    archived_rot = make_rotation(channel_id=501, status=RotationStatus.RUNNING)
    cold_cache = RotationChannelCache()
    uow_with_archived = MagicMock()
    uow_with_archived.rotations = SimpleNamespace(
        list_channel_bindings=AsyncMock(return_value=(make_binding(rotation=archived_rot),))
    )
    uow_with_archived.__aenter__ = AsyncMock(return_value=uow_with_archived)
    uow_with_archived.__aexit__ = AsyncMock(return_value=None)

    parent_after = SimpleNamespace(
        id=299,
        guild=healthy_guild,
        type=discord.ChannelType.text,
        threads=(),
        permissions_for=lambda _me: discord.Permissions(
            view_channel=True,
            send_messages=True,
            send_messages_in_threads=False,
        ),
    )
    resolve_mock = AsyncMock(
        return_value=GuildChannelResolution(
            channel_id=501,
            status=GuildChannelStatus.OK,
            channel=SimpleNamespace(
                id=501,
                type=discord.ChannelType.public_thread,
                parent_id=299,
                locked=False,
                guild=healthy_guild,
            ),
        )
    )
    auto_stop_mock = AsyncMock(return_value=None)
    with (
        patch.object(lifecycle_mod, "resolve_guild_channel", new=resolve_mock),
        patch.object(lifecycle_mod, "auto_stop_rotation", new=auto_stop_mock),
    ):
        await handle_rotation_v2_channel_update(
            bot=bot,
            before=parent_after,  # type: ignore[arg-type]
            after=parent_after,  # type: ignore[arg-type]
            runtime=runtime,
            channel_cache=cold_cache,
            uow_factory=lambda: uow_with_archived,
        )

    uow_with_archived.rotations.list_channel_bindings.assert_awaited_once_with(server_id=100)
    resolve_mock.assert_awaited_once()
    auto_stop_mock.assert_awaited_once()
    assert auto_stop_mock.await_args is not None
    assert auto_stop_mock.await_args.kwargs["rotation"].rotation_id == archived_rot.id
    assert auto_stop_mock.await_args.kwargs["reason"] is RotationStopReason.MISSING_PERMISSIONS
