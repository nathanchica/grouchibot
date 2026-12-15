from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from discord import app_commands

from data.metrics.constants import MetricOutcome
from data.server_config.constants import EmbedColor
from data.user_settings.models import UserSettings
from handlers.common import get_command_metric_outcome
from handlers.user_settings.slash import (
    CLEAR_TIMEZONE_CHOICE_NAME,
    CLEAR_TIMEZONE_KEYWORD,
    handle_slash_settings_timezone,
    handle_slash_settings_timezone_autocomplete,
    handle_slash_settings_view,
)
from services.context import GuildContext
from services.errors import DatabaseUnavailableError
from services.user_settings.errors import UserSettingsError
from services.user_settings.types import TimezoneClearImpact, UpdateTimezoneResult, UserSettingsSnapshot
from utils.constants import GENERIC_ERROR, GUILD_ONLY_ERROR
from utils.timezone import MAX_TIMEZONE_AUTOCOMPLETE_RESULTS, TimezoneErrorCode, get_timezone_info
from views.user_settings.clear_timezone_view import TimezoneClearConfirmView
from views.user_settings.formatting import (
    format_timezone_autocomplete_label,
    format_timezone_updated_message,
    format_user_settings_error_message,
)
from views.user_settings.settings_view import UserSettingsView


def _make_interaction(
    *,
    guild_id: int | None = 111,
    raw_guild_id: int | None = None,
    actor_id: int = 222,
    response_done: bool = False,
) -> MagicMock:
    interaction = MagicMock(spec=discord.Interaction)
    if guild_id is None:
        interaction.guild = None
        interaction.guild_id = raw_guild_id
    else:
        guild = MagicMock(spec=discord.Guild)
        guild.id = guild_id
        interaction.guild = guild
        interaction.guild_id = guild_id

    user = MagicMock(spec=discord.Member)
    user.id = actor_id
    interaction.user = user
    interaction.client = MagicMock(spec=discord.Client)

    interaction.response = MagicMock()
    interaction.response.is_done = MagicMock(return_value=response_done)
    interaction.response.defer = AsyncMock()
    interaction.response.send_message = AsyncMock()
    interaction.edit_original_response = AsyncMock()
    interaction.followup = MagicMock()
    interaction.followup.send = AsyncMock()
    return interaction


def _assert_allowed_mentions_none(mock_call: AsyncMock) -> dict[str, object]:
    kwargs = mock_call.await_args.kwargs
    allowed = kwargs["allowed_mentions"]
    assert isinstance(allowed, discord.AllowedMentions)
    assert not allowed.everyone
    assert not allowed.users
    assert not allowed.roles
    return kwargs


async def test_handle_slash_settings_timezone_autocomplete_guild_fallback_clear_and_errors():
    dm_interaction = _make_interaction(guild_id=None, raw_guild_id=None)
    assert await handle_slash_settings_timezone_autocomplete(interaction=dm_interaction, current="tok") == []

    curr_time = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
    tokyo = get_timezone_info(iana="Asia/Tokyo", curr_time=curr_time)
    guild_only_id_interaction = _make_interaction(guild_id=None, raw_guild_id=111)
    with patch(
        "handlers.user_settings.slash.search_timezone_candidates",
        return_value=[tokyo],
    ) as mock_search:
        choices = await handle_slash_settings_timezone_autocomplete(
            interaction=guild_only_id_interaction,
            current="tokyo",
        )

    mock_search.assert_called_once_with(query="tokyo")
    assert len(choices) == 1
    assert isinstance(choices[0], app_commands.Choice)
    assert choices[0].name == format_timezone_autocomplete_label(info=tokyo)
    assert choices[0].value == "Asia/Tokyo"

    # Single character "c" does not append the clear choice.
    with patch("handlers.user_settings.slash.search_timezone_candidates", return_value=[tokyo]):
        short_choices = await handle_slash_settings_timezone_autocomplete(
            interaction=guild_only_id_interaction,
            current="c",
        )
    assert [choice.value for choice in short_choices] == ["Asia/Tokyo"]

    # Prefix >= 2 chars matching "clear" appends Clear option while respecting the 25-choice cap.
    full_batch = [tokyo] * MAX_TIMEZONE_AUTOCOMPLETE_RESULTS
    with patch("handlers.user_settings.slash.search_timezone_candidates", return_value=full_batch):
        clear_choices = await handle_slash_settings_timezone_autocomplete(
            interaction=guild_only_id_interaction,
            current="  CL ",
        )
    assert len(clear_choices) == MAX_TIMEZONE_AUTOCOMPLETE_RESULTS
    assert clear_choices[-1].name == CLEAR_TIMEZONE_CHOICE_NAME
    assert clear_choices[-1].value == CLEAR_TIMEZONE_KEYWORD

    error_interaction = _make_interaction(guild_id=111)
    with patch(
        "handlers.user_settings.slash.search_timezone_candidates",
        side_effect=RuntimeError("boom"),
    ):
        failed = await handle_slash_settings_timezone_autocomplete(interaction=error_interaction, current="a")
    assert failed == []
    assert get_command_metric_outcome(target=error_interaction) is MetricOutcome.ERROR


async def test_handle_slash_settings_view_rejects_dm_and_renders_ephemeral_read_only_view():
    dm_interaction = _make_interaction(guild_id=None)
    await handle_slash_settings_view(interaction=dm_interaction)
    dm_interaction.response.send_message.assert_awaited_once_with(GUILD_ONLY_ERROR, ephemeral=True)
    assert get_command_metric_outcome(target=dm_interaction) is MetricOutcome.REJECTED

    interaction = _make_interaction(guild_id=111, actor_id=222)
    snapshot = UserSettingsSnapshot(
        settings=UserSettings(user_id=222, timezone="America/Los_Angeles"),
        timezone_info=get_timezone_info(iana="America/Los_Angeles", curr_time=datetime(2026, 6, 15, 12, 0, tzinfo=UTC)),
    )
    with (
        patch("handlers.user_settings.slash.load_user_settings", new=AsyncMock(return_value=snapshot)) as mock_load,
        patch(
            "handlers.user_settings.slash.get_embed_color",
            new=AsyncMock(return_value=EmbedColor.BLURPLE.hex_value),
        ) as mock_color,
    ):
        await handle_slash_settings_view(interaction=interaction)

    interaction.response.defer.assert_awaited_once_with(ephemeral=True)
    mock_load.assert_awaited_once_with(user=interaction.user, use_cache=True)
    mock_color.assert_awaited_once_with(guild_id=111)
    kwargs = _assert_allowed_mentions_none(interaction.edit_original_response)
    view = kwargs["view"]
    assert isinstance(view, UserSettingsView)
    assert view.embed_color == EmbedColor.BLURPLE.hex_value
    assert view.snapshot == snapshot
    view.stop()


async def test_handle_slash_settings_view_handles_load_errors_and_swallows_http_failure():
    db_interaction = _make_interaction(guild_id=111)
    with patch(
        "handlers.user_settings.slash.load_user_settings",
        new=AsyncMock(side_effect=DatabaseUnavailableError("db down")),
    ):
        await handle_slash_settings_view(interaction=db_interaction)

    db_interaction.response.defer.assert_awaited_once_with(ephemeral=True)
    kwargs = _assert_allowed_mentions_none(db_interaction.edit_original_response)
    assert kwargs["content"] == GENERIC_ERROR
    assert get_command_metric_outcome(target=db_interaction) is MetricOutcome.DB_ERROR

    err_interaction = _make_interaction(guild_id=111)
    err_interaction.edit_original_response = AsyncMock(side_effect=discord.HTTPException(MagicMock(status=500), "fail"))
    with patch("handlers.user_settings.slash.load_user_settings", new=AsyncMock(side_effect=RuntimeError("boom"))):
        await handle_slash_settings_view(interaction=err_interaction)

    assert get_command_metric_outcome(target=err_interaction) is MetricOutcome.ERROR


async def test_handle_slash_settings_timezone_sets_clears_and_handles_errors():
    dm_interaction = _make_interaction(guild_id=None)
    await handle_slash_settings_timezone(interaction=dm_interaction, timezone="PST")
    dm_interaction.response.send_message.assert_awaited_once_with(GUILD_ONLY_ERROR, ephemeral=True)
    assert get_command_metric_outcome(target=dm_interaction) is MetricOutcome.REJECTED

    interaction = _make_interaction(guild_id=111, actor_id=222)
    info = get_timezone_info(iana="America/Los_Angeles", curr_time=datetime(2026, 6, 15, 12, 0, tzinfo=UTC))
    result = UpdateTimezoneResult(
        settings=UserSettings(user_id=222, timezone="America/Los_Angeles"),
        previous_timezone=None,
        timezone_info=info,
        changed=True,
    )
    with patch("handlers.user_settings.slash.set_user_timezone", new=AsyncMock(return_value=result)) as mock_set:
        await handle_slash_settings_timezone(interaction=interaction, timezone="PST")

    interaction.response.defer.assert_awaited_once_with(ephemeral=True)
    assert mock_set.await_args.kwargs["user"] is interaction.user
    assert mock_set.await_args.kwargs["raw_timezone"] == "PST"
    assert mock_set.await_args.kwargs["ctx"] == GuildContext(
        guild_id=111,
        guild=interaction.guild,
        bot=interaction.client,
    )
    kwargs = _assert_allowed_mentions_none(interaction.edit_original_response)
    assert kwargs["content"] == format_timezone_updated_message(result=result)


@pytest.mark.parametrize("clear_input", ["clear", "  CLEAR  "])
async def test_handle_slash_settings_timezone_clear_keyword_clears_timezone(clear_input: str):
    interaction = _make_interaction(guild_id=111, actor_id=222)
    no_avail_impact = TimezoneClearImpact(
        user_id=222,
        current_timezone="America/Los_Angeles",
        timezone_info=get_timezone_info(iana="America/Los_Angeles", curr_time=datetime(2026, 6, 15, 12, 0, tzinfo=UTC)),
        has_weekly_windows=False,
        has_active_overrides=False,
        has_any_availability_rows=True,
    )
    cleared = UpdateTimezoneResult(
        settings=UserSettings(user_id=222, timezone=None),
        previous_timezone="America/Los_Angeles",
        timezone_info=None,
        changed=True,
        availability_cleared=True,
        active_availability_cleared=False,
    )
    with (
        patch(
            "handlers.user_settings.slash.inspect_timezone_clear_impact",
            new=AsyncMock(return_value=no_avail_impact),
        ) as mock_inspect,
        patch("handlers.user_settings.slash.clear_user_timezone", new=AsyncMock(return_value=cleared)) as mock_clear,
        patch("handlers.user_settings.slash.set_user_timezone", new=AsyncMock()) as mock_set,
    ):
        await handle_slash_settings_timezone(interaction=interaction, timezone=clear_input)

    interaction.response.defer.assert_awaited_once_with(ephemeral=True)
    mock_inspect.assert_awaited_once_with(user=interaction.user)
    mock_set.assert_not_awaited()
    mock_clear.assert_awaited_once_with(
        user=interaction.user,
        ctx=GuildContext(guild_id=111, guild=interaction.guild, bot=interaction.client),
    )
    kwargs = _assert_allowed_mentions_none(interaction.edit_original_response)
    assert kwargs["content"] == "Cleared your timezone setting."


async def test_handle_slash_settings_timezone_clear_prompts_confirmation_when_saved_availability_exists():
    interaction = _make_interaction(guild_id=111, actor_id=222)
    with_avail_impact = TimezoneClearImpact(
        user_id=222,
        current_timezone="America/Los_Angeles",
        timezone_info=get_timezone_info(iana="America/Los_Angeles", curr_time=datetime(2026, 6, 15, 12, 0, tzinfo=UTC)),
        has_weekly_windows=True,
        has_active_overrides=False,
        has_any_availability_rows=True,
    )
    with (
        patch(
            "handlers.user_settings.slash.inspect_timezone_clear_impact",
            new=AsyncMock(return_value=with_avail_impact),
        ),
        patch("handlers.user_settings.slash.clear_user_timezone", new=AsyncMock()) as mock_clear,
        patch("handlers.user_settings.slash.get_embed_color", new=AsyncMock(return_value=EmbedColor.GOLD.hex_value)),
    ):
        await handle_slash_settings_timezone(interaction=interaction, timezone="clear")

    mock_clear.assert_not_awaited()
    kwargs = _assert_allowed_mentions_none(interaction.edit_original_response)
    confirm_view = kwargs["view"]
    assert isinstance(confirm_view, TimezoneClearConfirmView)
    assert confirm_view.impact == with_avail_impact
    assert confirm_view.embed_color == EmbedColor.GOLD.hex_value
    confirm_view.stop()

    # If editing the original response with the confirmation view fails, it propagates once and stops the view.
    failing_ix = _make_interaction(guild_id=111, actor_id=222)
    failing_ix.edit_original_response = AsyncMock(
        side_effect=discord.HTTPException(MagicMock(status=500, reason="Error"), {"code": 0, "message": "Err"})
    )
    with (
        patch(
            "handlers.user_settings.slash.inspect_timezone_clear_impact",
            new=AsyncMock(return_value=with_avail_impact),
        ),
        patch("handlers.user_settings.slash.get_embed_color", new=AsyncMock(return_value=EmbedColor.GOLD.hex_value)),
        patch.object(TimezoneClearConfirmView, "stop") as mock_stop,
        pytest.raises(discord.HTTPException),
    ):
        await handle_slash_settings_timezone(interaction=failing_ix, timezone="clear")
    failing_ix.edit_original_response.assert_awaited_once()
    mock_stop.assert_called_once_with()


async def test_handle_slash_settings_timezone_reports_validation_and_unexpected_errors():
    rejected_interaction = _make_interaction(guild_id=111)
    domain_err = UserSettingsError.timezone(code=TimezoneErrorCode.NOT_FOUND, raw_value="Mars")
    with patch("handlers.user_settings.slash.set_user_timezone", new=AsyncMock(side_effect=domain_err)):
        await handle_slash_settings_timezone(interaction=rejected_interaction, timezone="Mars")

    rejected_interaction.response.defer.assert_awaited_once_with(ephemeral=True)
    rej_kwargs = _assert_allowed_mentions_none(rejected_interaction.edit_original_response)
    assert rej_kwargs["content"] == format_user_settings_error_message(error=domain_err)
    assert get_command_metric_outcome(target=rejected_interaction) is MetricOutcome.REJECTED

    err_interaction = _make_interaction(guild_id=111)
    with patch(
        "handlers.user_settings.slash.set_user_timezone",
        new=AsyncMock(side_effect=RuntimeError("unexpected")),
    ):
        await handle_slash_settings_timezone(interaction=err_interaction, timezone="PST")

    err_kwargs = _assert_allowed_mentions_none(err_interaction.edit_original_response)
    assert err_kwargs["content"] == GENERIC_ERROR
    assert get_command_metric_outcome(target=err_interaction) is MetricOutcome.ERROR

    db_interaction = _make_interaction(guild_id=111)
    with patch(
        "handlers.user_settings.slash.set_user_timezone",
        new=AsyncMock(side_effect=DatabaseUnavailableError("db down")),
    ):
        await handle_slash_settings_timezone(interaction=db_interaction, timezone="PST")

    db_kwargs = _assert_allowed_mentions_none(db_interaction.edit_original_response)
    assert db_kwargs["content"] == GENERIC_ERROR
    assert get_command_metric_outcome(target=db_interaction) is MetricOutcome.DB_ERROR
