from datetime import UTC, date, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from data.common.errors import DatabaseUnavailableError
from data.metrics.constants import MetricOutcome
from domain.errors import AdminPermissionError
from domain.server_config.constants import EmbedColor
from domain.timezone import get_timezone_info
from handlers.availability.slash import handle_slash_availability
from handlers.common import get_command_metric_outcome
from services.availability.errors import AvailabilityError
from services.availability.types import (
    EffectiveAvailabilityView,
    ProjectedDisplayDay,
    ProjectedDisplayWindow,
)
from tests.handlers.helpers import assert_allowed_mentions_none
from utils.constants import GENERIC_ERROR, GUILD_ONLY_ERROR
from views.availability.availability_view import AvailabilityView
from views.availability.formatting import format_availability_error_message


def _make_interaction(
    *,
    guild_id: int | None = 111,
    actor_id: int = 222,
    response_done: bool = False,
) -> MagicMock:
    interaction = MagicMock(spec=discord.Interaction)
    if guild_id is None:
        interaction.guild = None
        interaction.guild_id = None
    else:
        guild = MagicMock(spec=discord.Guild)
        guild.id = guild_id
        interaction.guild = guild
        interaction.guild_id = guild_id

    user = MagicMock(spec=discord.Member)
    user.id = actor_id
    user.display_name = "Alice"
    user.display_avatar = MagicMock()
    user.display_avatar.url = f"https://cdn.example/{actor_id}.png"
    interaction.user = user
    interaction.client = MagicMock(spec=discord.Client)

    interaction.response = MagicMock()
    interaction.response.is_done = MagicMock(return_value=response_done)
    interaction.response.defer = AsyncMock()
    interaction.response.send_message = AsyncMock()
    interaction.response.send_modal = AsyncMock()
    interaction.edit_original_response = AsyncMock()
    interaction.delete_original_response = AsyncMock()
    interaction.followup = MagicMock()
    interaction.followup.send = AsyncMock(return_value=MagicMock(spec=discord.Message))
    return interaction


def _make_target_member(*, user_id: int = 333, display_name: str = "Bob") -> MagicMock:
    target = MagicMock(spec=discord.Member)
    target.id = user_id
    target.display_name = display_name
    target.display_avatar = MagicMock()
    target.display_avatar.url = f"https://cdn.example/{user_id}.png"
    return target


def _make_effective_view(
    *,
    is_self: bool = True,
    forced_utc: bool = False,
    target_has_timezone: bool = True,
    target_has_availability: bool = True,
    target_is_paused: bool = False,
) -> EffectiveAvailabilityView:
    curr_time = datetime(2026, 12, 10, 18, 0, tzinfo=UTC)
    tz_info = get_timezone_info(iana="UTC" if forced_utc else "America/Los_Angeles", curr_time=curr_time)
    return EffectiveAvailabilityView(
        target_user_id=222 if is_self else 333,
        is_self=is_self,
        target_has_timezone=target_has_timezone,
        target_has_availability=target_has_availability,
        updated_at=curr_time if target_has_availability else None,
        display_timezone=tz_info,
        viewer_has_timezone=not forced_utc,
        effective_days=(
            (
                ProjectedDisplayDay(
                    display_date=date(2026, 12, 10),
                    windows=(ProjectedDisplayWindow(start_minute=1080, end_minute=1380),),
                ),
            )
            if target_has_availability
            else ()
        ),
        forced_utc=forced_utc,
        target_is_paused=target_is_paused,
    )


async def test_handle_slash_availability_self_and_empty_states() -> None:
    dm_ix = _make_interaction(guild_id=None)
    await handle_slash_availability(interaction=dm_ix)
    dm_ix.response.send_message.assert_awaited_once_with(GUILD_ONLY_ERROR, ephemeral=True)
    assert get_command_metric_outcome(target=dm_ix) is MetricOutcome.REJECTED

    # Private self view shows edit and pause controls without running admin auth.
    self_ix = _make_interaction()
    self_view = _make_effective_view(is_self=True, forced_utc=False)
    with (
        patch("handlers.availability.slash.load_availability_view", new=AsyncMock(return_value=self_view)) as mock_load,
        patch("handlers.availability.slash.get_embed_color", new=AsyncMock(return_value=EmbedColor.BLURPLE.hex_value)),
        patch("handlers.availability.slash.authorize_server_admin") as mock_auth,
    ):
        await handle_slash_availability(interaction=self_ix)

    self_ix.response.defer.assert_awaited_once_with(ephemeral=True)
    mock_load.assert_awaited_once_with(
        target_user=self_ix.user,
        viewer_user=self_ix.user,
        force_utc=False,
        use_cache=True,
    )
    mock_auth.assert_not_awaited()
    card = assert_allowed_mentions_none(self_ix.edit_original_response)["view"]
    assert isinstance(card, AvailabilityView)
    assert card.is_ephemeral is True
    assert card.show_edit_controls is True
    assert card.show_admin_pause_control is False
    assert card.edit_weekly_button.disabled is False
    assert card.pause_button.disabled is False
    assert card.pause_button.label == "Pause"
    card.stop()

    # Private paused self view still renders the full card with Unpause enabled.
    paused_self_ix = _make_interaction()
    paused_self_view = _make_effective_view(is_self=True, forced_utc=False, target_is_paused=True)
    with (
        patch("handlers.availability.slash.load_availability_view", new=AsyncMock(return_value=paused_self_view)),
        patch("handlers.availability.slash.get_embed_color", new=AsyncMock(return_value=EmbedColor.BLURPLE.hex_value)),
    ):
        await handle_slash_availability(interaction=paused_self_ix)
    paused_self_card = assert_allowed_mentions_none(paused_self_ix.edit_original_response)["view"]
    assert isinstance(paused_self_card, AvailabilityView)
    assert paused_self_card.effective_view.target_is_paused is True
    assert paused_self_card.pause_button.label == "Unpause"
    assert paused_self_card.pause_button.disabled is False
    paused_self_card.stop()

    # Empty self private view with timezone renders self controls with Pause & Clear disabled.
    empty_self_ix = _make_interaction()
    empty_self_view = _make_effective_view(is_self=True, forced_utc=False, target_has_availability=False)
    with (
        patch("handlers.availability.slash.load_availability_view", new=AsyncMock(return_value=empty_self_view)),
        patch("handlers.availability.slash.get_embed_color", new=AsyncMock(return_value=EmbedColor.BLURPLE.hex_value)),
    ):
        await handle_slash_availability(interaction=empty_self_ix)
    empty_self_card = assert_allowed_mentions_none(empty_self_ix.edit_original_response)["view"]
    assert isinstance(empty_self_card, AvailabilityView)
    assert empty_self_card.pause_button.disabled is True
    assert empty_self_card.clear_button.disabled is True
    empty_self_card.stop()

    # Empty self private view with no timezone renders card with no controls.
    no_tz_ix = _make_interaction()
    no_tz_view = _make_effective_view(
        is_self=True,
        forced_utc=False,
        target_has_timezone=False,
        target_has_availability=False,
    )
    with (
        patch("handlers.availability.slash.load_availability_view", new=AsyncMock(return_value=no_tz_view)),
        patch("handlers.availability.slash.get_embed_color", new=AsyncMock(return_value=EmbedColor.BLURPLE.hex_value)),
    ):
        await handle_slash_availability(interaction=no_tz_ix)
    no_tz_card = assert_allowed_mentions_none(no_tz_ix.edit_original_response)["view"]
    assert isinstance(no_tz_card, AvailabilityView)
    assert no_tz_card.timeout is None
    no_tz_card.stop()


async def test_handle_slash_availability_other_user_admin_non_admin_and_public() -> None:
    target = _make_target_member()

    # Private other-user view by server admin shows Pause / Unpause button.
    admin_ix = _make_interaction()
    other_view = _make_effective_view(is_self=False, forced_utc=False, target_is_paused=True)
    with (
        patch("handlers.availability.slash.load_availability_view", new=AsyncMock(return_value=other_view)),
        patch("handlers.availability.slash.get_embed_color", new=AsyncMock(return_value=EmbedColor.GOLD.hex_value)),
        patch("handlers.availability.slash.authorize_server_admin", new=AsyncMock()) as mock_auth,
    ):
        await handle_slash_availability(interaction=admin_ix, user=target)
    mock_auth.assert_awaited_once_with(guild_id=111, user=admin_ix.user)
    admin_card = assert_allowed_mentions_none(admin_ix.edit_original_response)["view"]
    assert isinstance(admin_card, AvailabilityView)
    assert admin_card.show_edit_controls is False
    assert admin_card.show_admin_pause_control is True
    assert admin_card.target_user is target
    assert admin_card.pause_button.label == "Unpause"
    admin_card.stop()

    # Private other-user view by non-admin stays read-only.
    non_admin_ix = _make_interaction()
    with (
        patch("handlers.availability.slash.load_availability_view", new=AsyncMock(return_value=other_view)),
        patch("handlers.availability.slash.get_embed_color", new=AsyncMock(return_value=EmbedColor.GOLD.hex_value)),
        patch(
            "handlers.availability.slash.authorize_server_admin",
            new=AsyncMock(side_effect=AdminPermissionError()),
        ),
    ):
        await handle_slash_availability(interaction=non_admin_ix, user=target)
    non_admin_card = assert_allowed_mentions_none(non_admin_ix.edit_original_response)["view"]
    assert isinstance(non_admin_card, AvailabilityView)
    assert non_admin_card.show_admin_pause_control is False
    assert non_admin_card.timeout is None
    non_admin_card.stop()

    # Unexpected error during admin check falls back cleanly to read-only rendering.
    auth_err_ix = _make_interaction()
    with (
        patch("handlers.availability.slash.load_availability_view", new=AsyncMock(return_value=other_view)),
        patch("handlers.availability.slash.get_embed_color", new=AsyncMock(return_value=EmbedColor.GOLD.hex_value)),
        patch(
            "handlers.availability.slash.authorize_server_admin",
            new=AsyncMock(side_effect=RuntimeError("config lookup failed")),
        ),
    ):
        await handle_slash_availability(interaction=auth_err_ix, user=target)
    auth_err_card = assert_allowed_mentions_none(auth_err_ix.edit_original_response)["view"]
    assert isinstance(auth_err_card, AvailabilityView)
    assert auth_err_card.show_admin_pause_control is False
    auth_err_card.stop()

    # Public view for another user (including paused) posts UTC card without running admin auth.
    public_ix = _make_interaction()
    pub_msg = MagicMock(spec=discord.Message)
    public_ix.followup.send = AsyncMock(return_value=pub_msg)
    pub_other_view = _make_effective_view(is_self=False, forced_utc=True, target_is_paused=True)
    with (
        patch("handlers.availability.slash.load_availability_view", new=AsyncMock(return_value=pub_other_view)),
        patch("handlers.availability.slash.get_embed_color", new=AsyncMock(return_value=EmbedColor.GOLD.hex_value)),
        patch("handlers.availability.slash.authorize_server_admin") as mock_auth,
    ):
        await handle_slash_availability(interaction=public_ix, user=target, public=True)
    mock_auth.assert_not_awaited()
    public_ix.response.defer.assert_awaited_once_with(ephemeral=False)
    pub_card = assert_allowed_mentions_none(public_ix.followup.send)["view"]
    assert isinstance(pub_card, AvailabilityView)
    assert pub_card.message is pub_msg
    assert pub_card.is_ephemeral is False
    assert pub_card.show_admin_pause_control is False
    assert pub_card.effective_view.target_is_paused is True
    pub_card.stop()


async def test_handle_slash_availability_empty_others_and_errors() -> None:
    target = _make_target_member()

    # Empty view for another user (ephemeral or public) and empty public self view send plain non-pinging text.
    empty_other_ix = _make_interaction()
    empty_other_view = _make_effective_view(is_self=False, forced_utc=False, target_has_availability=False)
    with (
        patch("handlers.availability.slash.load_availability_view", new=AsyncMock(return_value=empty_other_view)),
        patch("handlers.availability.slash.get_embed_color") as mock_color,
        patch("handlers.availability.slash.authorize_server_admin") as mock_auth,
    ):
        await handle_slash_availability(interaction=empty_other_ix, user=target)
    mock_color.assert_not_awaited()
    mock_auth.assert_not_awaited()
    other_kwargs = assert_allowed_mentions_none(empty_other_ix.edit_original_response)
    assert other_kwargs["content"] == "<@333> hasn't set their availability yet."
    assert "view" not in other_kwargs

    empty_pub_other_ix = _make_interaction()
    empty_pub_other_view = _make_effective_view(is_self=False, forced_utc=True, target_has_availability=False)
    with patch("handlers.availability.slash.load_availability_view", new=AsyncMock(return_value=empty_pub_other_view)):
        await handle_slash_availability(interaction=empty_pub_other_ix, user=target, public=True)
    pub_other_kwargs = assert_allowed_mentions_none(empty_pub_other_ix.followup.send)
    assert empty_pub_other_ix.followup.send.await_args.args == ("<@333> hasn't set their availability yet.",)
    assert "view" not in pub_other_kwargs

    empty_pub_self_ix = _make_interaction()
    empty_pub_self_view = _make_effective_view(is_self=True, forced_utc=True, target_has_availability=False)
    with patch("handlers.availability.slash.load_availability_view", new=AsyncMock(return_value=empty_pub_self_view)):
        await handle_slash_availability(interaction=empty_pub_self_ix, public=True)
    assert_allowed_mentions_none(empty_pub_self_ix.followup.send)
    assert empty_pub_self_ix.followup.send.await_args.args == ("<@222> hasn't set their availability yet.",)

    # Public error cleans up public deferred placeholder via send_ephemeral_followup_error.
    bot_ix = _make_interaction()
    bot_err = AvailabilityError.bot_target(user=target, action="view")
    with patch("handlers.availability.slash.load_availability_view", new=AsyncMock(side_effect=bot_err)):
        await handle_slash_availability(interaction=bot_ix, user=target, public=True)
    bot_ix.delete_original_response.assert_awaited_once()
    assert bot_ix.followup.send.await_args.kwargs["ephemeral"] is True
    assert bot_ix.followup.send.await_args.args == (format_availability_error_message(error=bot_err),)
    assert get_command_metric_outcome(target=bot_ix) is MetricOutcome.REJECTED

    # Ephemeral DB error edits deferred original response with GENERIC_ERROR.
    db_ix = _make_interaction()
    with patch(
        "handlers.availability.slash.load_availability_view",
        new=AsyncMock(side_effect=DatabaseUnavailableError("db down")),
    ):
        await handle_slash_availability(interaction=db_ix)
    assert assert_allowed_mentions_none(db_ix.edit_original_response)["content"] == GENERIC_ERROR
    assert get_command_metric_outcome(target=db_ix) is MetricOutcome.DB_ERROR
