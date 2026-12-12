from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from data.user_settings.models import UserSettings
from services.errors import DatabaseUnavailableError
from services.user_settings.types import TimezoneClearImpact, UpdateTimezoneResult, UserSettingsSnapshot
from utils.constants import GENERIC_ERROR
from utils.timezone import get_timezone_info
from views.common import ViewContext
from views.user_settings import clear_timezone_view as clear_tz_module
from views.user_settings.clear_timezone_view import TimezoneClearConfirmView
from views.user_settings.settings_view import UserSettingsView


def _collect_text(item: object) -> str:
    if isinstance(item, discord.ui.TextDisplay):
        return item.content
    parts = [_collect_text(child) for child in getattr(item, "children", ())]
    return "\n".join(part for part in parts if part)


def _has_button(item: object) -> bool:
    if isinstance(item, discord.ui.Button):
        return True
    return any(_has_button(child) for child in getattr(item, "children", ()))


def test_user_settings_view_renders_unset_and_configured_read_only_states() -> None:
    unset_snapshot = UserSettingsSnapshot(settings=UserSettings(user_id=100, timezone=None), timezone_info=None)
    unset_view = UserSettingsView(snapshot=unset_snapshot)
    assert unset_view.timeout is None
    assert _has_button(unset_view.container) is False
    unset_text = _collect_text(unset_view.container)
    assert "## Your Settings" in unset_text
    assert "Not set" in unset_text
    assert "Use `/settings timezone <timezone>` to set your timezone." in unset_text
    assert unset_view.content_length() < 4000

    winter = datetime(2026, 1, 15, 18, 0, tzinfo=UTC)
    la_info = get_timezone_info(iana="America/Los_Angeles", curr_time=winter)
    configured_snapshot = UserSettingsSnapshot(
        settings=UserSettings(user_id=100, timezone="America/Los_Angeles"),
        timezone_info=la_info,
    )
    configured_view = UserSettingsView(snapshot=configured_snapshot, embed_color=0xABCDEF)
    assert configured_view.timeout is None
    assert configured_view.embed_color == 0xABCDEF
    assert configured_view.container.accent_color == 0xABCDEF
    assert _has_button(configured_view.container) is False
    configured_text = _collect_text(configured_view.container)
    assert "`America/Los_Angeles` — Pacific Standard Time (`UTC-08:00`)" in configured_text
    assert "Current local time: **Thu, Jan 15, 10:00 AM PST**" in configured_text
    assert "Use `/settings timezone <timezone>` to edit, or `/settings timezone clear` to unset." in configured_text
    assert configured_view.content_length() < 4000


def _make_interaction(*, guild_id: int = 1, user_id: int = 100) -> SimpleNamespace:
    guild = SimpleNamespace(id=guild_id)
    user = SimpleNamespace(id=user_id, display_name="Alice")
    is_done = MagicMock(return_value=False)

    async def _defer(*_args: object, **_kwargs: object) -> None:
        is_done.return_value = True

    response = SimpleNamespace(
        is_done=is_done,
        defer=AsyncMock(side_effect=_defer),
        send_message=AsyncMock(),
        edit_message=AsyncMock(),
    )
    followup = SimpleNamespace(send=AsyncMock())
    return SimpleNamespace(
        guild=guild,
        user=user,
        client=SimpleNamespace(),
        response=response,
        followup=followup,
        edit_original_response=AsyncMock(),
    )


async def _defer_auth_ok(*, interaction: object, **_kwargs: object) -> bool:
    await interaction.response.defer()  # type: ignore[attr-defined]
    return True


async def test_timezone_clear_confirm_view_lifecycle(monkeypatch: pytest.MonkeyPatch) -> None:
    la_info = get_timezone_info(iana="America/Los_Angeles", curr_time=datetime(2026, 1, 15, 18, 0, tzinfo=UTC))
    impact = TimezoneClearImpact(
        user_id=100,
        current_timezone="America/Los_Angeles",
        timezone_info=la_info,
        has_weekly_windows=True,
        has_active_overrides=True,
        has_any_availability_rows=True,
    )
    parent_ix = _make_interaction(guild_id=1, user_id=100)
    on_confirmed = AsyncMock()
    view = TimezoneClearConfirmView(
        view_ctx=ViewContext(author_id=100),
        impact=impact,
        interaction=parent_ix,
        on_confirmed=on_confirmed,
    )
    prompt_text = _collect_text(view.container)
    assert "Clear Timezone?" in prompt_text
    assert "recurring weekly schedule and your upcoming special hours" in prompt_text

    # Non-caller blocked.
    monkeypatch.setattr(clear_tz_module, "defer_and_authorize_caller_interaction", AsyncMock(return_value=False))
    denied_ix = _make_interaction(guild_id=1, user_id=999)
    await view.confirm_button.callback(denied_ix)  # type: ignore[arg-type]
    assert view.confirm_button.disabled is False

    # DB error keeps controls enabled and sends followup after defer.
    monkeypatch.setattr(
        clear_tz_module, "defer_and_authorize_caller_interaction", AsyncMock(side_effect=_defer_auth_ok)
    )
    clear_mock = AsyncMock(side_effect=DatabaseUnavailableError("db down"))
    monkeypatch.setattr(clear_tz_module, "clear_user_timezone", clear_mock)
    db_ix = _make_interaction(guild_id=1, user_id=100)
    await view.confirm_button.callback(db_ix)  # type: ignore[arg-type]
    db_ix.followup.send.assert_awaited_once_with(GENERIC_ERROR, ephemeral=True)
    assert view.confirm_button.disabled is False

    # Confirm succeeds, updates message cleanly, stops view, and calls on_confirmed.
    clear_res = UpdateTimezoneResult(
        settings=UserSettings(user_id=100, timezone=None),
        previous_timezone="America/Los_Angeles",
        timezone_info=None,
        changed=True,
        availability_cleared=True,
        active_availability_cleared=True,
    )
    clear_mock.side_effect = None
    clear_mock.return_value = clear_res
    ok_ix = _make_interaction(guild_id=1, user_id=100)
    await view.confirm_button.callback(ok_ix)  # type: ignore[arg-type]
    assert view.confirm_button.disabled is True
    assert view.cancel_button.disabled is True
    assert view.is_finished() is True
    confirmed_text = _collect_text(view.container)
    assert "Timezone Cleared" in confirmed_text
    assert "Cleared your timezone setting and deleted your saved availability." in confirmed_text
    ok_ix.edit_original_response.assert_awaited_once()
    on_confirmed.assert_awaited_once_with(ok_ix, clear_res)

    # Cancel button stops view without modifying settings.
    monkeypatch.setattr(clear_tz_module, "authorize_caller_interaction", AsyncMock(return_value=True))
    cancel_view = TimezoneClearConfirmView(view_ctx=ViewContext(author_id=100), impact=impact)
    cancel_ix = _make_interaction(guild_id=1, user_id=100)
    await cancel_view.cancel_button.callback(cancel_ix)  # type: ignore[arg-type]
    assert cancel_view.confirm_button.disabled is True
    assert cancel_view.cancel_button.disabled is True
    assert "Clear Cancelled" in _collect_text(cancel_view.container)

    # Timeout disables controls and edits ephemeral response.
    timeout_ix = _make_interaction(guild_id=1, user_id=100)
    timeout_view = TimezoneClearConfirmView(
        view_ctx=ViewContext(author_id=100),
        impact=impact,
        interaction=timeout_ix,
    )
    await timeout_view.on_timeout()
    assert timeout_view.confirm_button.disabled is True
    assert timeout_view.cancel_button.disabled is True
    assert "Clear Timed Out" in _collect_text(timeout_view.container)
    timeout_ix.edit_original_response.assert_awaited_once()
