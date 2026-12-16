from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import discord

from data.metrics.constants import MetricOutcome
from data.party.constants import PartyKind
from data.rotation.constants import RotationStatus
from data.rotation.types import CachedChannelBinding
from handlers.common import get_command_metric_outcome
from handlers.rotation.lifecycle import (
    handle_rotation_channel_or_thread_deleted,
    handle_slash_rotation_start,
    handle_slash_rotation_stop,
)
from services.errors import AdminPermissionError, DatabaseUnavailableError
from services.rotation.errors import RotationError
from services.rotation.types import (
    AutoStopRotationOutcome,
    InitialSlotAssignment,
    RotationRef,
    StartRotationOutcome,
    StopRotationOutcome,
)
from tests.handlers.rotation.helpers import (
    assert_allowed_mentions_none,
    make_bot,
    make_interaction,
    make_test_rotation,
)
from utils.constants import ADMIN_PERMISSION_ERROR, GENERIC_ERROR, GUILD_ONLY_ERROR
from utils.interactions import DeferredNoticeMode, set_interaction_deferred_mode
from views.rotation.lifecycle_views import RotationStartedView, RotationStoppedView


def _make_start_outcome(*, mention_user_ids: tuple[int, ...] = (222, 333)) -> StartRotationOutcome:
    rotation = make_test_rotation()
    started_at = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
    horizon_end_utc = started_at + timedelta(hours=24)
    team_id = uuid4()
    slot_1_id = uuid4()
    slot_2_id = uuid4()
    assignments = (
        InitialSlotAssignment(
            team_id=team_id,
            team_name="ch19",
            team_sort_order=0,
            slot_id=slot_1_id,
            slot_name="Top",
            slot_sort_order=0,
            user_id=mention_user_ids[0] if len(mention_user_ids) >= 1 else None,
            start_utc=started_at if len(mention_user_ids) >= 1 else None,
            end_utc=started_at + timedelta(hours=4) if len(mention_user_ids) >= 1 else None,
        ),
        InitialSlotAssignment(
            team_id=team_id,
            team_name="ch19",
            team_sort_order=0,
            slot_id=slot_2_id,
            slot_name="Bottom",
            slot_sort_order=1,
            user_id=mention_user_ids[1] if len(mention_user_ids) >= 2 else None,
            start_utc=started_at + timedelta(minutes=5) if len(mention_user_ids) >= 2 else None,
            end_utc=started_at + timedelta(hours=4) if len(mention_user_ids) >= 2 else None,
            is_imminent=len(mention_user_ids) >= 2,
        ),
    )
    return StartRotationOutcome(
        rotation=rotation,
        started_at=started_at,
        horizon_end_utc=horizon_end_utc,
        initial_assignments=assignments,
        mention_user_ids=mention_user_ids,
        skipped_seeds=(),
        display_names={str(uid): f"User{uid}" for uid in mention_user_ids},
    )


def _make_stop_outcome() -> StopRotationOutcome:
    rotation = make_test_rotation()
    return StopRotationOutcome(
        rotation=rotation,
        stopped_at=datetime(2026, 12, 16, 14, 0, tzinfo=UTC),
        truncated_shift_count=1,
        deleted_future_shift_count=4,
        cancelled_fill_request_count=1,
        deleted_opt_out_count=2,
        previous_sticky_message_id=None,
    )


async def test_handle_slash_rotation_start_happy_paths_and_cold_cache_fallback():
    bot = make_bot()

    # DM rejected ephemerally.
    dm_ix = make_interaction(guild_id=None)
    await handle_slash_rotation_start(bot=bot, interaction=dm_ix)
    dm_ix.response.send_message.assert_awaited_once_with(GUILD_ONLY_ERROR, ephemeral=True)

    # Warm-cache public defer posts RotationStartedView with explicit user-only AllowedMentions.
    ix = make_interaction()
    outcome = _make_start_outcome(mention_user_ids=(222, 333))
    with (
        patch("handlers.rotation.lifecycle.start_server_rotation", new=AsyncMock(return_value=outcome)) as mock_start,
        patch("handlers.rotation.common.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_slash_rotation_start(bot=bot, interaction=ix)

    assert mock_start.await_args.kwargs["ctx"].bot is bot
    assert mock_start.await_args.kwargs["actor"] is ix.user
    assert mock_start.await_args.kwargs["rotation"] == RotationRef.by_channel(555)
    ix.response.defer.assert_awaited_once_with(ephemeral=False)
    edit_kwargs = ix.edit_original_response.await_args.kwargs
    assert isinstance(edit_kwargs["view"], RotationStartedView)
    allowed = edit_kwargs["allowed_mentions"]
    assert isinstance(allowed, discord.AllowedMentions)
    assert [user.id for user in allowed.users] == [222, 333]
    assert allowed.roles is False
    assert allowed.everyone is False

    # All-OPEN initial assignments use AllowedMentions.none().
    open_ix = make_interaction()
    open_outcome = _make_start_outcome(mention_user_ids=())
    with (
        patch("handlers.rotation.lifecycle.start_server_rotation", new=AsyncMock(return_value=open_outcome)),
        patch("handlers.rotation.common.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_slash_rotation_start(bot=bot, interaction=open_ix)
    assert_allowed_mentions_none(open_ix.edit_original_response)

    # Cold-cache ephemeral defer posts publicly via channel.send and resolves ephemeral placeholder.
    cold_ix = make_interaction(response_done=True)
    cold_ix.channel.send = AsyncMock()
    set_interaction_deferred_mode(interaction=cold_ix, mode=DeferredNoticeMode.EPHEMERAL_THINKING)
    with (
        patch("handlers.rotation.lifecycle.start_server_rotation", new=AsyncMock(return_value=outcome)),
        patch("handlers.rotation.common.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_slash_rotation_start(bot=bot, interaction=cold_ix)
    send_kwargs = cold_ix.channel.send.await_args.kwargs
    assert isinstance(send_kwargs["view"], RotationStartedView)
    assert [user.id for user in send_kwargs["allowed_mentions"].users] == [222, 333]
    placeholder_kwargs = assert_allowed_mentions_none(cold_ix.edit_original_response)
    assert placeholder_kwargs["content"] == "Rotation started."

    # Placeholder HTTPException after public channel.send is swallowed cleanly.
    placeholder_err_ix = make_interaction(response_done=True)
    placeholder_err_ix.channel.send = AsyncMock()
    placeholder_err_ix.edit_original_response = AsyncMock(
        side_effect=discord.HTTPException(MagicMock(status=404, reason="Not Found"), {"code": 10015, "message": "Gone"})
    )
    set_interaction_deferred_mode(interaction=placeholder_err_ix, mode=DeferredNoticeMode.EPHEMERAL_THINKING)
    with (
        patch("handlers.rotation.lifecycle.start_server_rotation", new=AsyncMock(return_value=outcome)),
        patch("handlers.rotation.common.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_slash_rotation_start(bot=bot, interaction=placeholder_err_ix)
    placeholder_err_ix.channel.send.assert_awaited_once()
    placeholder_err_ix.edit_original_response.assert_awaited_once()

    # If channel.send raises HTTPException on cold cache, falls back to edit_original_response without pinging.
    fallback_ix = make_interaction(response_done=True)
    fallback_ix.channel.send = AsyncMock(
        side_effect=discord.HTTPException(MagicMock(status=403, reason="Forbidden"), {"code": 50013, "message": "No"})
    )
    set_interaction_deferred_mode(interaction=fallback_ix, mode=DeferredNoticeMode.EPHEMERAL_THINKING)
    with (
        patch("handlers.rotation.lifecycle.start_server_rotation", new=AsyncMock(return_value=outcome)),
        patch("handlers.rotation.common.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_slash_rotation_start(bot=bot, interaction=fallback_ix)
    fb_kwargs = assert_allowed_mentions_none(fallback_ix.edit_original_response)
    assert isinstance(fb_kwargs["view"], RotationStartedView)

    # If no sendable channel is attached on cold cache, falls back to edit_original_response without pinging.
    no_send_ix = make_interaction(channel_id=None, raw_channel_id=555, response_done=True)
    set_interaction_deferred_mode(interaction=no_send_ix, mode=DeferredNoticeMode.EPHEMERAL_THINKING)
    with (
        patch("handlers.rotation.lifecycle.start_server_rotation", new=AsyncMock(return_value=outcome)),
        patch("handlers.rotation.common.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_slash_rotation_start(bot=bot, interaction=no_send_ix)
    no_send_kwargs = assert_allowed_mentions_none(no_send_ix.edit_original_response)
    assert isinstance(no_send_kwargs["view"], RotationStartedView)


async def test_handle_slash_rotation_start_errors():
    bot = make_bot()

    # Unbound channel with ephemeral defer edits ephemeral placeholder without deleting or sending followup.
    unbound_ix = make_interaction(channel_id=None, response_done=True)
    set_interaction_deferred_mode(interaction=unbound_ix, mode=DeferredNoticeMode.EPHEMERAL_THINKING)
    await handle_slash_rotation_start(bot=bot, interaction=unbound_ix)
    assert get_command_metric_outcome(target=unbound_ix) is MetricOutcome.REJECTED
    assert "not bound to a rotation" in unbound_ix.edit_original_response.await_args.kwargs["content"]
    unbound_ix.delete_original_response.assert_not_awaited()
    unbound_ix.followup.send.assert_not_awaited()

    # Public-deferred RotationError deletes placeholder and sends ephemeral followup.
    for err, expected_fragment in (
        (RotationError.already_running(alias="hene"), "already running"),
        (RotationError.no_slots_configured(alias="hene"), "no slots configured"),
        (RotationError.permission_denied(action="start"), "rotation leader or a server admin"),
    ):
        err_ix = make_interaction(response_done=True)
        set_interaction_deferred_mode(interaction=err_ix, mode=DeferredNoticeMode.PUBLIC_THINKING)
        with patch("handlers.rotation.lifecycle.start_server_rotation", new=AsyncMock(side_effect=err)):
            await handle_slash_rotation_start(bot=bot, interaction=err_ix)
        assert get_command_metric_outcome(target=err_ix) is MetricOutcome.REJECTED
        err_ix.delete_original_response.assert_awaited_once()
        assert err_ix.followup.send.await_args.kwargs["ephemeral"] is True
        assert expected_fragment in err_ix.followup.send.await_args.args[0].lower()

    # AdminPermissionError -> REJECTED + ADMIN_PERMISSION_ERROR.
    perm_ix = make_interaction(response_done=True)
    set_interaction_deferred_mode(interaction=perm_ix, mode=DeferredNoticeMode.PUBLIC_THINKING)
    with patch(
        "handlers.rotation.lifecycle.start_server_rotation",
        new=AsyncMock(side_effect=AdminPermissionError()),
    ):
        await handle_slash_rotation_start(bot=bot, interaction=perm_ix)
    assert get_command_metric_outcome(target=perm_ix) is MetricOutcome.REJECTED
    assert perm_ix.followup.send.await_args.args[0] == ADMIN_PERMISSION_ERROR

    # DatabaseUnavailableError -> DB_ERROR + GENERIC_ERROR; generic RuntimeError -> ERROR + GENERIC_ERROR.
    db_ix = make_interaction(response_done=True)
    set_interaction_deferred_mode(interaction=db_ix, mode=DeferredNoticeMode.PUBLIC_THINKING)
    with patch(
        "handlers.rotation.lifecycle.start_server_rotation",
        new=AsyncMock(side_effect=DatabaseUnavailableError("db down")),
    ):
        await handle_slash_rotation_start(bot=bot, interaction=db_ix)
    assert get_command_metric_outcome(target=db_ix) is MetricOutcome.DB_ERROR
    assert db_ix.followup.send.await_args.args[0] == GENERIC_ERROR

    boom_ix = make_interaction(response_done=True)
    set_interaction_deferred_mode(interaction=boom_ix, mode=DeferredNoticeMode.PUBLIC_THINKING)
    with patch(
        "handlers.rotation.lifecycle.start_server_rotation",
        new=AsyncMock(side_effect=RuntimeError("unexpected")),
    ):
        await handle_slash_rotation_start(bot=bot, interaction=boom_ix)
    assert get_command_metric_outcome(target=boom_ix) is MetricOutcome.ERROR
    assert boom_ix.followup.send.await_args.args[0] == GENERIC_ERROR


async def test_handle_slash_rotation_stop_happy_paths_and_errors():
    bot = make_bot()

    # DM rejected.
    dm_ix = make_interaction(guild_id=None)
    await handle_slash_rotation_stop(bot=bot, interaction=dm_ix)
    dm_ix.response.send_message.assert_awaited_once_with(GUILD_ONLY_ERROR, ephemeral=True)

    # Public defer posts non-pinging RotationStoppedView.
    ix = make_interaction()
    outcome = _make_stop_outcome()
    with (
        patch("handlers.rotation.lifecycle.stop_server_rotation", new=AsyncMock(return_value=outcome)) as mock_stop,
        patch("handlers.rotation.common.get_embed_color", new=AsyncMock(return_value=0x445566)),
    ):
        await handle_slash_rotation_stop(bot=bot, interaction=ix)
    assert mock_stop.await_args.kwargs["ctx"].bot is bot
    assert mock_stop.await_args.kwargs["rotation"] == RotationRef.by_channel(555)
    ix.response.defer.assert_awaited_once_with(ephemeral=False)
    edit_kwargs = assert_allowed_mentions_none(ix.edit_original_response)
    assert isinstance(edit_kwargs["view"], RotationStoppedView)

    # Cold-cache ephemeral defer posts publicly via channel.send and updates ephemeral placeholder.
    cold_ix = make_interaction(response_done=True)
    cold_ix.channel.send = AsyncMock()
    set_interaction_deferred_mode(interaction=cold_ix, mode=DeferredNoticeMode.EPHEMERAL_THINKING)
    with (
        patch("handlers.rotation.lifecycle.stop_server_rotation", new=AsyncMock(return_value=outcome)),
        patch("handlers.rotation.common.get_embed_color", new=AsyncMock(return_value=0x445566)),
    ):
        await handle_slash_rotation_stop(bot=bot, interaction=cold_ix)
    send_kwargs = assert_allowed_mentions_none(cold_ix.channel.send)
    assert isinstance(send_kwargs["view"], RotationStoppedView)
    placeholder_kwargs = assert_allowed_mentions_none(cold_ix.edit_original_response)
    assert placeholder_kwargs["content"] == "Rotation stopped."

    # Unbound channel (ephemeral defer) edits placeholder.
    unbound_ix = make_interaction(channel_id=None, response_done=True)
    set_interaction_deferred_mode(interaction=unbound_ix, mode=DeferredNoticeMode.EPHEMERAL_THINKING)
    await handle_slash_rotation_stop(bot=bot, interaction=unbound_ix)
    assert get_command_metric_outcome(target=unbound_ix) is MetricOutcome.REJECTED
    assert "not bound to a rotation" in unbound_ix.edit_original_response.await_args.kwargs["content"]

    # Public-deferred ALREADY_STOPPED and AdminPermissionError delete placeholder and send ephemeral followup.
    stop_err_ix = make_interaction(response_done=True)
    set_interaction_deferred_mode(interaction=stop_err_ix, mode=DeferredNoticeMode.PUBLIC_THINKING)
    with patch(
        "handlers.rotation.lifecycle.stop_server_rotation",
        new=AsyncMock(side_effect=RotationError.already_stopped(alias="hene")),
    ):
        await handle_slash_rotation_stop(bot=bot, interaction=stop_err_ix)
    assert get_command_metric_outcome(target=stop_err_ix) is MetricOutcome.REJECTED
    stop_err_ix.delete_original_response.assert_awaited_once()
    assert "already stopped" in stop_err_ix.followup.send.await_args.args[0].lower()

    perm_ix = make_interaction(response_done=True)
    set_interaction_deferred_mode(interaction=perm_ix, mode=DeferredNoticeMode.PUBLIC_THINKING)
    with patch(
        "handlers.rotation.lifecycle.stop_server_rotation",
        new=AsyncMock(side_effect=AdminPermissionError()),
    ):
        await handle_slash_rotation_stop(bot=bot, interaction=perm_ix)
    assert get_command_metric_outcome(target=perm_ix) is MetricOutcome.REJECTED
    assert perm_ix.followup.send.await_args.args[0] == ADMIN_PERMISSION_ERROR

    # Unexpected error -> ERROR + GENERIC_ERROR.
    err_ix = make_interaction(response_done=True)
    set_interaction_deferred_mode(interaction=err_ix, mode=DeferredNoticeMode.PUBLIC_THINKING)
    with patch(
        "handlers.rotation.lifecycle.stop_server_rotation",
        new=AsyncMock(side_effect=RuntimeError("boom")),
    ):
        await handle_slash_rotation_stop(bot=bot, interaction=err_ix)
    assert get_command_metric_outcome(target=err_ix) is MetricOutcome.ERROR
    assert err_ix.followup.send.await_args.args[0] == GENERIC_ERROR


async def test_handle_rotation_channel_or_thread_deleted_fast_exit_and_auto_stop():
    bot = make_bot()
    bot.connect_db = True

    # Invalid IDs or connect_db=False exit before any cache or service call.
    with (
        patch("handlers.rotation.lifecycle.lookup_cached_channel_binding") as mock_lookup,
        patch("handlers.rotation.lifecycle.get_cached_channel_binding", new=AsyncMock()) as mock_get_binding,
        patch("handlers.rotation.lifecycle.auto_stop_unreachable_rotation", new=AsyncMock()) as mock_auto_stop,
    ):
        await handle_rotation_channel_or_thread_deleted(
            bot=bot,
            guild_id=None,
            channel_id=555,
            reason="channel_deleted",
        )
        await handle_rotation_channel_or_thread_deleted(
            bot=bot,
            guild_id=111,
            channel_id=0,
            reason="channel_deleted",
        )
        await handle_rotation_channel_or_thread_deleted(
            bot=bot,
            guild_id=True,
            channel_id=555,
            reason="channel_deleted",
        )
        bot.connect_db = False
        await handle_rotation_channel_or_thread_deleted(
            bot=bot,
            guild_id=111,
            channel_id=555,
            reason="channel_deleted",
        )
    mock_lookup.assert_not_called()
    mock_get_binding.assert_not_awaited()
    mock_auto_stop.assert_not_awaited()

    bot.connect_db = True
    party_id = uuid4()
    standard_binding = CachedChannelBinding(
        server_id=111,
        channel_id=555,
        party_id=party_id,
        party_kind=PartyKind.STANDARD,
        alias="p1",
        rotation_status=None,
    )
    stopped_binding = CachedChannelBinding(
        server_id=111,
        channel_id=555,
        party_id=party_id,
        party_kind=PartyKind.ROTATION,
        alias="hene",
        rotation_status=RotationStatus.STOPPED,
    )
    running_binding = CachedChannelBinding(
        server_id=111,
        channel_id=555,
        party_id=party_id,
        party_kind=PartyKind.ROTATION,
        alias="hene",
        rotation_status=RotationStatus.RUNNING,
    )

    # Cached unbound, standard party, and stopped rotation exit in O(1) memory with zero DB calls.
    for cached_result in ((True, None), (True, standard_binding), (True, stopped_binding)):
        with (
            patch("handlers.rotation.lifecycle.lookup_cached_channel_binding", return_value=cached_result),
            patch("handlers.rotation.lifecycle.get_cached_channel_binding", new=AsyncMock()) as mock_get_binding,
            patch("handlers.rotation.lifecycle.auto_stop_unreachable_rotation", new=AsyncMock()) as mock_auto_stop,
        ):
            await handle_rotation_channel_or_thread_deleted(
                bot=bot,
                guild_id=111,
                channel_id=555,
                reason="channel_deleted",
            )
        mock_get_binding.assert_not_awaited()
        mock_auto_stop.assert_not_awaited()

    # Cached running rotation invokes auto_stop_unreachable_rotation directly without get_cached_channel_binding.
    mock_guild = MagicMock(spec=discord.Guild)
    mock_guild.id = 111
    bot.get_guild.return_value = mock_guild
    with (
        patch("handlers.rotation.lifecycle.lookup_cached_channel_binding", return_value=(True, running_binding)),
        patch("handlers.rotation.lifecycle.get_cached_channel_binding", new=AsyncMock()) as mock_get_binding,
        patch(
            "handlers.rotation.lifecycle.auto_stop_unreachable_rotation",
            new=AsyncMock(return_value=AutoStopRotationOutcome(stopped=True, rotation_id=party_id)),
        ) as mock_auto_stop,
    ):
        await handle_rotation_channel_or_thread_deleted(
            bot=bot,
            guild_id=111,
            channel_id=555,
            reason="thread_deleted",
        )
    mock_get_binding.assert_not_awaited()
    mock_auto_stop.assert_awaited_once()
    assert mock_auto_stop.await_args.kwargs["rotation_id"] == party_id
    assert mock_auto_stop.await_args.kwargs["reason"] == "thread_deleted"
    assert mock_auto_stop.await_args.kwargs["ctx"].guild is mock_guild
    assert mock_auto_stop.await_args.kwargs["ctx"].bot is bot

    # Cache miss falls back to get_cached_channel_binding and auto-stops only when running.
    for fallback_binding in (None, standard_binding, stopped_binding):
        with (
            patch("handlers.rotation.lifecycle.lookup_cached_channel_binding", return_value=(False, None)),
            patch(
                "handlers.rotation.lifecycle.get_cached_channel_binding",
                new=AsyncMock(return_value=fallback_binding),
            ) as mock_get_binding,
            patch("handlers.rotation.lifecycle.auto_stop_unreachable_rotation", new=AsyncMock()) as mock_auto_stop,
        ):
            await handle_rotation_channel_or_thread_deleted(
                bot=bot,
                guild_id=111,
                channel_id=555,
                reason="channel_deleted",
            )
        mock_get_binding.assert_awaited_once_with(server_id=111, channel_id=555)
        mock_auto_stop.assert_not_awaited()

    with (
        patch("handlers.rotation.lifecycle.lookup_cached_channel_binding", return_value=(False, None)),
        patch(
            "handlers.rotation.lifecycle.get_cached_channel_binding",
            new=AsyncMock(return_value=running_binding),
        ) as mock_get_binding,
        patch(
            "handlers.rotation.lifecycle.auto_stop_unreachable_rotation",
            new=AsyncMock(return_value=AutoStopRotationOutcome(stopped=True, rotation_id=party_id)),
        ) as mock_auto_stop,
    ):
        await handle_rotation_channel_or_thread_deleted(
            bot=bot,
            guild_id=111,
            channel_id=555,
            reason="channel_deleted",
        )
    mock_get_binding.assert_awaited_once_with(server_id=111, channel_id=555)
    mock_auto_stop.assert_awaited_once()

    # Exceptions from cache lookup or auto-stop are caught cleanly so gateway listeners never crash.
    with (
        patch("handlers.rotation.lifecycle.lookup_cached_channel_binding", return_value=(False, None)),
        patch(
            "handlers.rotation.lifecycle.get_cached_channel_binding",
            new=AsyncMock(side_effect=RuntimeError("cache db failure")),
        ),
    ):
        await handle_rotation_channel_or_thread_deleted(
            bot=bot,
            guild_id=111,
            channel_id=555,
            reason="channel_deleted",
        )

    with (
        patch("handlers.rotation.lifecycle.lookup_cached_channel_binding", return_value=(True, running_binding)),
        patch(
            "handlers.rotation.lifecycle.auto_stop_unreachable_rotation",
            new=AsyncMock(side_effect=RuntimeError("stop failure")),
        ),
    ):
        await handle_rotation_channel_or_thread_deleted(
            bot=bot,
            guild_id=111,
            channel_id=555,
            reason="channel_deleted",
        )
