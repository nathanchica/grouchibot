"""Tests for `views/rotation_v2/schedule_view.py`."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from domain.timezone import get_timezone_info
from services.rotation_v2.errors import RotationV2ServiceError
from tests.views.rotation_v2.helpers import make_schedule_result
from utils.constants import GENERIC_ERROR
from views.context import ViewContext
from views.rotation_v2.formatting.common import ROTATION_NO_LONGER_EXISTS_ERROR
from views.rotation_v2.formatting.errors import format_rotation_v2_error_message
from views.rotation_v2.schedule_view import RotationScheduleView, send_ephemeral_schedule_view


def _make_interaction(*, user_id: int = 1, guild_id: int = 100) -> MagicMock:
    interaction = MagicMock(spec=discord.Interaction)
    interaction.user = SimpleNamespace(id=user_id)
    interaction.guild = SimpleNamespace(id=guild_id)
    interaction.client = MagicMock()
    interaction.message = MagicMock()
    interaction.response = MagicMock()
    interaction.response.is_done = MagicMock(return_value=False)
    interaction.response.defer = AsyncMock()
    interaction.response.send_message = AsyncMock()
    interaction.edit_original_response = AsyncMock()
    interaction.followup = MagicMock()
    interaction.followup.send = AsyncMock(return_value=MagicMock())
    return interaction


async def test_public_and_private_controls():
    schedule = make_schedule_result(team_count=2)
    ctx = ViewContext(author_id=1)

    public_view = RotationScheduleView(view_ctx=ctx, schedule=schedule, is_public=True, timezone=None)
    assert public_view.timezone_button is not None
    assert public_view.refresh_button is not None
    assert public_view.team_select is not None
    assert len(public_view.team_select.options) == 2

    private_view = RotationScheduleView(view_ctx=ctx, schedule=schedule, is_public=False, timezone="UTC")
    assert private_view.timezone_button is None
    assert private_view.refresh_button is not None
    assert private_view.team_select is not None


async def test_view_in_my_timezone_with_tz_and_without_tz():
    schedule = make_schedule_result(team_count=1)
    view = RotationScheduleView(
        view_ctx=ViewContext(author_id=1),
        schedule=schedule,
        player_labels={10: "Alice"},
        is_public=True,
    )
    assert view.timezone_button is not None

    # User without configured timezone gets prompted to run /settings timezone on the deferred response.
    no_tz_interaction = _make_interaction(user_id=99)
    with (
        patch(
            "views.rotation_v2.schedule_view.defer_and_authorize_guild_user_interaction",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "views.rotation_v2.schedule_view.load_user_settings",
            new=AsyncMock(return_value=SimpleNamespace(timezone_info=None)),
        ),
        patch("views.rotation_v2.schedule_view.edit_ephemeral_deferred_error", new=AsyncMock()) as mock_edit_error,
    ):
        await view.timezone_button.callback(no_tz_interaction)
    mock_edit_error.assert_awaited_once()
    assert mock_edit_error.await_args is not None
    assert mock_edit_error.await_args.kwargs["interaction"] is no_tz_interaction
    assert "/settings timezone" in mock_edit_error.await_args.kwargs["message"]
    no_tz_interaction.followup.send.assert_not_awaited()

    # User with timezone replaces the deferred ephemeral response with their localized schedule.
    tz_info = get_timezone_info(iana="America/New_York", curr_time=schedule.now_utc)
    edited_message = MagicMock()
    tz_interaction = _make_interaction(user_id=42)
    tz_interaction.edit_original_response = AsyncMock(return_value=edited_message)
    with (
        patch(
            "views.rotation_v2.schedule_view.defer_and_authorize_guild_user_interaction",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "views.rotation_v2.schedule_view.load_user_settings",
            new=AsyncMock(return_value=SimpleNamespace(timezone_info=tz_info)),
        ),
        patch("views.rotation_v2.schedule_view.get_rotation_schedule", new=AsyncMock(return_value=schedule)),
        patch(
            "views.rotation_v2.schedule_view.resolve_schedule_player_labels",
            new=AsyncMock(return_value={10: "Alice"}),
        ),
    ):
        await view.timezone_button.callback(tz_interaction)
    tz_interaction.edit_original_response.assert_awaited_once()
    tz_interaction.followup.send.assert_not_awaited()
    edited_kwargs = tz_interaction.edit_original_response.await_args.kwargs
    assert edited_kwargs["embed"] is None
    assert len(edited_kwargs["attachments"]) == 1
    assert isinstance(edited_kwargs["attachments"][0], discord.File)
    personal_view = edited_kwargs["view"]
    assert personal_view.timezone == "America/New_York"
    assert personal_view.is_public is False
    assert personal_view.is_ephemeral is True
    assert personal_view.message is edited_message


async def test_view_in_my_timezone_error_and_fallback_branches():
    schedule = make_schedule_result(team_count=1)
    assert schedule.selected_team is not None
    view = RotationScheduleView(
        view_ctx=ViewContext(author_id=1),
        schedule=schedule,
        player_labels={10: "Alice"},
        is_public=True,
    )
    assert view.timezone_button is not None
    tz_info = get_timezone_info(iana="America/New_York", curr_time=schedule.now_utc)

    # load_user_settings failure replaces the deferred ephemeral response instead of sending a follow-up.
    settings_err_interaction = _make_interaction(user_id=42)
    with (
        patch(
            "views.rotation_v2.schedule_view.defer_and_authorize_guild_user_interaction",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "views.rotation_v2.schedule_view.load_user_settings",
            new=AsyncMock(side_effect=RuntimeError("boom")),
        ),
        patch("views.rotation_v2.schedule_view.edit_ephemeral_deferred_error", new=AsyncMock()) as mock_edit_error,
    ):
        await view.timezone_button.callback(settings_err_interaction)
    mock_edit_error.assert_awaited_once_with(interaction=settings_err_interaction, message=GENERIC_ERROR)
    settings_err_interaction.followup.send.assert_not_awaited()

    # Service error from get_rotation_schedule edits the deferred response with the formatted error.
    not_found_err = RotationV2ServiceError.rotation_not_found(rotation_id=schedule.rotation.id)
    service_err_interaction = _make_interaction(user_id=42)
    with (
        patch(
            "views.rotation_v2.schedule_view.defer_and_authorize_guild_user_interaction",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "views.rotation_v2.schedule_view.load_user_settings",
            new=AsyncMock(return_value=SimpleNamespace(timezone_info=tz_info)),
        ),
        patch(
            "views.rotation_v2.schedule_view.get_rotation_schedule",
            new=AsyncMock(side_effect=not_found_err),
        ),
        patch("views.rotation_v2.schedule_view.edit_ephemeral_deferred_error", new=AsyncMock()) as mock_edit_error,
    ):
        await view.timezone_button.callback(service_err_interaction)
    mock_edit_error.assert_awaited_once_with(
        interaction=service_err_interaction,
        message=format_rotation_v2_error_message(error=not_found_err),
    )
    service_err_interaction.followup.send.assert_not_awaited()

    # TEAM_NOT_FOUND retries with team=None and succeeds by editing the deferred response.
    team_missing_err = RotationV2ServiceError.team_not_found(
        team_id=schedule.selected_team.id,
        team_name=schedule.selected_team.name,
    )
    retry_ok_message = MagicMock()
    retry_ok_interaction = _make_interaction(user_id=42)
    retry_ok_interaction.edit_original_response = AsyncMock(return_value=retry_ok_message)
    get_schedule_mock = AsyncMock(side_effect=[team_missing_err, schedule])
    with (
        patch(
            "views.rotation_v2.schedule_view.defer_and_authorize_guild_user_interaction",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "views.rotation_v2.schedule_view.load_user_settings",
            new=AsyncMock(return_value=SimpleNamespace(timezone_info=tz_info)),
        ),
        patch("views.rotation_v2.schedule_view.get_rotation_schedule", new=get_schedule_mock),
        patch(
            "views.rotation_v2.schedule_view.resolve_schedule_player_labels",
            new=AsyncMock(return_value={10: "Alice"}),
        ),
    ):
        await view.timezone_button.callback(retry_ok_interaction)
    assert get_schedule_mock.await_count == 2
    assert get_schedule_mock.await_args_list[1].kwargs["team"] is None
    retry_ok_interaction.edit_original_response.assert_awaited_once()
    retry_ok_interaction.followup.send.assert_not_awaited()
    assert retry_ok_interaction.edit_original_response.await_args.kwargs["view"].message is retry_ok_message

    # TEAM_NOT_FOUND followed by a retry service error edits the deferred response with the retry error.
    retry_err_interaction = _make_interaction(user_id=42)
    with (
        patch(
            "views.rotation_v2.schedule_view.defer_and_authorize_guild_user_interaction",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "views.rotation_v2.schedule_view.load_user_settings",
            new=AsyncMock(return_value=SimpleNamespace(timezone_info=tz_info)),
        ),
        patch(
            "views.rotation_v2.schedule_view.get_rotation_schedule",
            new=AsyncMock(side_effect=[team_missing_err, not_found_err]),
        ),
        patch("views.rotation_v2.schedule_view.edit_ephemeral_deferred_error", new=AsyncMock()) as mock_edit_error,
    ):
        await view.timezone_button.callback(retry_err_interaction)
    mock_edit_error.assert_awaited_once_with(
        interaction=retry_err_interaction,
        message=format_rotation_v2_error_message(error=not_found_err),
    )
    retry_err_interaction.followup.send.assert_not_awaited()

    # Unexpected exception on the fallback retry is caught and edits the deferred response.
    retry_unexpected_interaction = _make_interaction(user_id=42)
    with (
        patch(
            "views.rotation_v2.schedule_view.defer_and_authorize_guild_user_interaction",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "views.rotation_v2.schedule_view.load_user_settings",
            new=AsyncMock(return_value=SimpleNamespace(timezone_info=tz_info)),
        ),
        patch(
            "views.rotation_v2.schedule_view.get_rotation_schedule",
            new=AsyncMock(side_effect=[team_missing_err, RuntimeError("db down")]),
        ),
        patch("views.rotation_v2.schedule_view.edit_ephemeral_deferred_error", new=AsyncMock()) as mock_edit_error,
    ):
        await view.timezone_button.callback(retry_unexpected_interaction)
    mock_edit_error.assert_awaited_once_with(interaction=retry_unexpected_interaction, message=GENERIC_ERROR)
    retry_unexpected_interaction.followup.send.assert_not_awaited()


async def test_view_in_my_timezone_stops_personal_view_when_edit_fails():
    schedule = make_schedule_result(team_count=1)
    view = RotationScheduleView(
        view_ctx=ViewContext(author_id=1),
        schedule=schedule,
        player_labels={10: "Alice"},
        is_public=True,
    )
    assert view.timezone_button is not None
    tz_info = get_timezone_info(iana="America/New_York", curr_time=schedule.now_utc)
    tz_interaction = _make_interaction(user_id=42)
    tz_interaction.edit_original_response = AsyncMock(side_effect=RuntimeError("discord failed"))

    created_views: list[RotationScheduleView] = []
    original_init = RotationScheduleView.__init__

    def _capture_init(self: RotationScheduleView, *args: object, **kwargs: object) -> None:
        original_init(self, *args, **kwargs)
        created_views.append(self)

    with (
        patch.object(RotationScheduleView, "__init__", _capture_init),
        patch(
            "views.rotation_v2.schedule_view.defer_and_authorize_guild_user_interaction",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "views.rotation_v2.schedule_view.load_user_settings",
            new=AsyncMock(return_value=SimpleNamespace(timezone_info=tz_info)),
        ),
        patch("views.rotation_v2.schedule_view.get_rotation_schedule", new=AsyncMock(return_value=schedule)),
        patch(
            "views.rotation_v2.schedule_view.resolve_schedule_player_labels",
            new=AsyncMock(return_value={10: "Alice"}),
        ),
        pytest.raises(RuntimeError, match="discord failed"),
    ):
        await view.timezone_button.callback(tz_interaction)

    assert len(created_views) == 1
    assert created_views[0].is_finished() is True
    tz_interaction.followup.send.assert_not_awaited()


async def test_refresh_reloads_increments_seq_and_handles_deleted_rotation():
    schedule = make_schedule_result(team_count=2)
    view = RotationScheduleView(
        view_ctx=ViewContext(author_id=1),
        schedule=schedule,
        player_labels={10: "Alice"},
        is_public=True,
    )
    interaction = _make_interaction(user_id=55)
    with (
        patch(
            "views.rotation_v2.schedule_view.defer_and_authorize_guild_user_interaction",
            new=AsyncMock(return_value=True),
        ),
        patch("views.rotation_v2.schedule_view.get_rotation_schedule", new=AsyncMock(return_value=schedule)),
        patch(
            "views.rotation_v2.schedule_view.resolve_schedule_player_labels",
            new=AsyncMock(return_value={10: "Alice", 20: "Bob"}),
        ),
    ):
        await view.refresh_button.callback(interaction)
    assert view._render_seq == 1
    interaction.edit_original_response.assert_awaited_once()

    # Deleted rotation disables controls and notifies caller.
    deleted_interaction = _make_interaction(user_id=55)
    with (
        patch(
            "views.rotation_v2.schedule_view.defer_and_authorize_guild_user_interaction",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "views.rotation_v2.schedule_view.get_rotation_schedule",
            new=AsyncMock(side_effect=RotationV2ServiceError.rotation_not_found(rotation_id=schedule.rotation.id)),
        ),
        patch("views.rotation_v2.schedule_view.send_ephemeral_notice", new=AsyncMock()) as mock_notice,
    ):
        await view.refresh_button.callback(deleted_interaction)
    assert view.refresh_button.disabled is True
    mock_notice.assert_awaited_once()
    assert mock_notice.await_args is not None
    assert mock_notice.await_args.kwargs["message"] == ROTATION_NO_LONGER_EXISTS_ERROR


async def test_team_select_switches_team_and_timeout_disables_controls():
    schedule = make_schedule_result(team_count=2)
    switched = make_schedule_result(team_count=2)
    switched = type(switched)(
        rotation=schedule.rotation,
        teams=schedule.teams,
        selected_team=schedule.teams[1],
        window_start_utc=schedule.window_start_utc,
        window_end_utc=schedule.window_end_utc,
        now_utc=schedule.now_utc,
        rows=schedule.rows,
    )
    view = RotationScheduleView(
        view_ctx=ViewContext(author_id=1),
        schedule=schedule,
        player_labels={10: "Alice"},
        is_public=True,
    )
    assert view.team_select is not None
    view.team_select._values = [str(schedule.teams[1].id)]

    interaction = _make_interaction(user_id=1)
    with (
        patch(
            "views.rotation_v2.schedule_view.defer_and_authorize_caller_interaction", new=AsyncMock(return_value=True)
        ),
        patch("views.rotation_v2.schedule_view.get_rotation_schedule", new=AsyncMock(return_value=switched)),
        patch(
            "views.rotation_v2.schedule_view.resolve_schedule_player_labels",
            new=AsyncMock(return_value={10: "Alice"}),
        ),
    ):
        await view.team_select.callback(interaction)
    assert view.schedule.selected_team is not None
    assert view.schedule.selected_team.id == schedule.teams[1].id
    assert any(opt.default and opt.value == str(schedule.teams[1].id) for opt in view.team_select.options)

    view.message = MagicMock()
    view.message.edit = AsyncMock()
    await view.on_timeout()
    assert view.refresh_button.disabled is True
    assert view.timezone_button is not None and view.timezone_button.disabled is True
    assert view.team_select.disabled is True
    view.message.edit.assert_awaited_once_with(view=view)


async def test_ephemeral_view_timeout_prefers_followup_message_with_original_response_fallback():
    schedule = make_schedule_result(team_count=1)
    followup_interaction = _make_interaction(user_id=42)
    followup_message = MagicMock()
    followup_message.edit = AsyncMock()

    ephemeral_view = RotationScheduleView(
        view_ctx=ViewContext(author_id=42),
        schedule=schedule,
        timezone="America/New_York",
        is_public=False,
        is_ephemeral=True,
        interaction=followup_interaction,
    )
    ephemeral_view.message = followup_message

    await ephemeral_view.on_timeout()
    assert ephemeral_view.refresh_button.disabled is True
    followup_message.edit.assert_awaited_once_with(view=ephemeral_view)
    followup_interaction.edit_original_response.assert_not_awaited()

    # When no follow-up message was captured, fall back to editing the original interaction response.
    fallback_interaction = _make_interaction(user_id=42)
    fallback_view = RotationScheduleView(
        view_ctx=ViewContext(author_id=42),
        schedule=schedule,
        timezone="America/New_York",
        is_public=False,
        is_ephemeral=True,
        interaction=fallback_interaction,
    )
    await fallback_view.on_timeout()
    assert fallback_view.refresh_button.disabled is True
    fallback_interaction.edit_original_response.assert_awaited_once_with(view=fallback_view)


async def test_send_ephemeral_schedule_view_handles_render_edit_and_cancel_failures():
    schedule = make_schedule_result(team_count=1)
    created_views: list[RotationScheduleView] = []
    original_init = RotationScheduleView.__init__

    def _capture_init(self: RotationScheduleView, *args: object, **kwargs: object) -> None:
        original_init(self, *args, **kwargs)
        created_views.append(self)

    # 1. Payload build failure stops the view, edits the deferred thinking response, and returns None.
    build_interaction = _make_interaction(user_id=42)
    build_ctx = ViewContext(author_id=42).with_interaction(interaction=build_interaction).to_guild_context()
    with (
        patch.object(RotationScheduleView, "__init__", _capture_init),
        patch(
            "views.rotation_v2.schedule_view.resolve_schedule_player_labels",
            new=AsyncMock(return_value={10: "Alice"}),
        ),
        patch(
            "views.rotation_v2.schedule_view.RotationScheduleView.build_current_payload",
            new=AsyncMock(side_effect=RuntimeError("render failed")),
        ),
        patch("views.rotation_v2.schedule_view.edit_ephemeral_deferred_error", new=AsyncMock()) as mock_build_err,
    ):
        result = await send_ephemeral_schedule_view(
            interaction=build_interaction,
            ctx=build_ctx,
            schedule=schedule,
            embed_color=0x3498DB,
            timezone="UTC",
        )
    assert result is None
    assert len(created_views) == 1
    assert created_views[0].is_finished() is True
    mock_build_err.assert_awaited_once()
    assert mock_build_err.await_args is not None
    assert mock_build_err.await_args.kwargs["interaction"] is build_interaction

    # 2. HTTP failure during edit_original_response stops the view, sends error notice, and returns None.
    created_views.clear()
    http_interaction = _make_interaction(user_id=42)
    http_response = MagicMock()
    http_response.status = 500
    http_response.reason = "Internal Server Error"
    http_interaction.edit_original_response = AsyncMock(side_effect=discord.HTTPException(http_response, "edit failed"))
    http_ctx = ViewContext(author_id=42).with_interaction(interaction=http_interaction).to_guild_context()
    with (
        patch.object(RotationScheduleView, "__init__", _capture_init),
        patch(
            "views.rotation_v2.schedule_view.resolve_schedule_player_labels",
            new=AsyncMock(return_value={10: "Alice"}),
        ),
        patch(
            "views.rotation_v2.schedule_view.RotationScheduleView.build_current_payload",
            new=AsyncMock(return_value=SimpleNamespace(embed=discord.Embed(title="S"), file=None)),
        ),
        patch("views.rotation_v2.schedule_view.edit_ephemeral_deferred_error", new=AsyncMock()) as mock_http_err,
    ):
        http_result = await send_ephemeral_schedule_view(
            interaction=http_interaction,
            ctx=http_ctx,
            schedule=schedule,
            embed_color=0x3498DB,
            timezone="UTC",
        )
    assert http_result is None
    assert len(created_views) == 1
    assert created_views[0].is_finished() is True
    mock_http_err.assert_awaited_once()

    # 3. CancelledError stops the view and propagates without replacing the deferred response.
    created_views.clear()
    cancel_interaction = _make_interaction(user_id=42)
    cancel_ctx = ViewContext(author_id=42).with_interaction(interaction=cancel_interaction).to_guild_context()
    with (
        patch.object(RotationScheduleView, "__init__", _capture_init),
        patch(
            "views.rotation_v2.schedule_view.resolve_schedule_player_labels",
            new=AsyncMock(return_value={10: "Alice"}),
        ),
        patch(
            "views.rotation_v2.schedule_view.RotationScheduleView.build_current_payload",
            new=AsyncMock(side_effect=asyncio.CancelledError()),
        ),
        patch("views.rotation_v2.schedule_view.edit_ephemeral_deferred_error", new=AsyncMock()) as mock_cancel_err,
        pytest.raises(asyncio.CancelledError),
    ):
        await send_ephemeral_schedule_view(
            interaction=cancel_interaction,
            ctx=cancel_ctx,
            schedule=schedule,
            embed_color=0x3498DB,
            timezone="UTC",
        )
    assert len(created_views) == 1
    assert created_views[0].is_finished() is True
    mock_cancel_err.assert_not_awaited()
