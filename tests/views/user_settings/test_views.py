from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from data.user_settings.models import UserSettings
from services.errors import DatabaseUnavailableError
from services.user_settings.types import UpdateTimezoneResult, UserSettingsSnapshot
from utils.constants import GENERIC_ERROR
from utils.timezone import get_timezone_info
from views.common import ViewContext
from views.user_settings import launcher_view as launcher_module
from views.user_settings import settings_view as settings_module
from views.user_settings.launcher_view import UserSettingsLauncherView
from views.user_settings.modals import SetTimezoneModal
from views.user_settings.settings_view import UserSettingsView


def _collect_text(item: object) -> str:
    if isinstance(item, discord.ui.TextDisplay):
        return item.content
    parts = [_collect_text(child) for child in getattr(item, "children", ())]
    return "\n".join(part for part in parts if part)


def _make_interaction(
    *,
    guild_id: int = 1,
    user_id: int = 100,
    message: object | None = None,
) -> SimpleNamespace:
    guild = SimpleNamespace(id=guild_id)
    user = SimpleNamespace(id=user_id, display_name="Alice")
    response = SimpleNamespace(
        is_done=MagicMock(return_value=False),
        send_message=AsyncMock(),
        edit_message=AsyncMock(),
        send_modal=AsyncMock(),
    )
    followup = SimpleNamespace(send=AsyncMock())
    return SimpleNamespace(
        guild=guild,
        user=user,
        client=SimpleNamespace(),
        message=message,
        response=response,
        followup=followup,
        edit_original_response=AsyncMock(),
    )


def _assert_non_pinging_view_edit(mock_edit: AsyncMock, expected_view: object) -> None:
    mock_edit.assert_awaited_once()
    kwargs = mock_edit.await_args.kwargs
    assert kwargs["view"] is expected_view
    assert kwargs["allowed_mentions"].to_dict() == {"parse": []}


async def test_user_settings_view_renders_opens_fresh_modals_refreshes_and_times_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    t0 = datetime(2026, 1, 15, 18, 0, tzinfo=UTC)
    unset_snapshot = UserSettingsSnapshot(settings=UserSettings(user_id=100, timezone=None), timezone_info=None)
    view = UserSettingsView(
        view_ctx=ViewContext(author_id=100, embed_color=0xABCDEF),
        snapshot=unset_snapshot,
        is_ephemeral=True,
    )
    assert view.timezone_button.label == "Set Timezone"
    rendered = _collect_text(view.container)
    assert "## Your Settings" in rendered
    assert "Not set" in rendered
    assert view.content_length() < 4000

    # Non-caller blocked.
    monkeypatch.setattr(settings_module, "authorize_caller_interaction", AsyncMock(return_value=False))
    denied_ix = _make_interaction(user_id=999)
    await view.timezone_button.callback(denied_ix)  # type: ignore[arg-type]
    denied_ix.response.send_modal.assert_not_awaited()

    # Load failure sends sanitized ephemeral notice.
    monkeypatch.setattr(settings_module, "authorize_caller_interaction", AsyncMock(return_value=True))
    monkeypatch.setattr(
        settings_module,
        "load_user_settings",
        AsyncMock(side_effect=DatabaseUnavailableError("pg down")),
    )
    load_err_ix = _make_interaction(user_id=100)
    await view.timezone_button.callback(load_err_ix)  # type: ignore[arg-type]
    load_err_ix.response.send_message.assert_awaited_once_with(GENERIC_ERROR, ephemeral=True)
    load_err_ix.response.send_modal.assert_not_awaited()

    # Clicking opens fresh pre-populated SetTimezoneModal each time using uncached load,
    # syncing the button label & rendered layout when settings changed elsewhere.
    la_info = get_timezone_info(iana="America/Los_Angeles", now=t0)
    fresh_snapshot = UserSettingsSnapshot(
        settings=UserSettings(user_id=100, timezone="America/Los_Angeles"),
        timezone_info=la_info,
    )
    load_mock = AsyncMock(return_value=fresh_snapshot)
    monkeypatch.setattr(settings_module, "load_user_settings", load_mock)

    panel_ix = _make_interaction(user_id=100)
    view.interaction = panel_ix  # type: ignore[assignment]
    ix1 = _make_interaction(user_id=100)
    ix2 = _make_interaction(user_id=100)
    await view.timezone_button.callback(ix1)  # type: ignore[arg-type]
    assert view.timezone_button.label == "Edit Timezone"
    assert "`America/Los_Angeles`" in _collect_text(view.container)
    _assert_non_pinging_view_edit(panel_ix.edit_original_response, view)

    await view.timezone_button.callback(ix2)  # type: ignore[arg-type]
    assert panel_ix.edit_original_response.await_count == 1
    assert load_mock.await_count == 2
    assert load_mock.await_args.kwargs["use_cache"] is False
    modal1 = ix1.response.send_modal.call_args.args[0]
    modal2 = ix2.response.send_modal.call_args.args[0]
    assert isinstance(modal1, SetTimezoneModal)
    assert isinstance(modal2, SetTimezoneModal)
    assert modal1 is not modal2
    assert modal1.timezone_input.default == "America/Los_Angeles"

    # Public panel also refreshes its message when fresh snapshot differs on click.
    pub_sync_msg = SimpleNamespace(id=444, edit=AsyncMock())
    pub_sync_view = UserSettingsView(
        view_ctx=ViewContext(author_id=100),
        snapshot=unset_snapshot,
        is_ephemeral=False,
    )
    pub_sync_ix = _make_interaction(user_id=100, message=pub_sync_msg)
    await pub_sync_view.timezone_button.callback(pub_sync_ix)  # type: ignore[arg-type]
    assert pub_sync_view.timezone_button.label == "Edit Timezone"
    assert "`America/Los_Angeles`" in _collect_text(pub_sync_view.container)
    _assert_non_pinging_view_edit(pub_sync_msg.edit, pub_sync_view)

    # Same timezone string with a newer clock / DST transition also re-renders and refreshes.
    summer = datetime(2026, 7, 15, 18, 0, tzinfo=UTC)
    la_summer_info = get_timezone_info(iana="America/Los_Angeles", now=summer)
    summer_snapshot = UserSettingsSnapshot(
        settings=UserSettings(user_id=100, timezone="America/Los_Angeles"),
        timezone_info=la_summer_info,
    )
    load_mock.return_value = summer_snapshot
    await pub_sync_view.timezone_button.callback(_make_interaction(user_id=100, message=pub_sync_msg))  # type: ignore[arg-type]
    assert pub_sync_msg.edit.await_count == 2
    assert "Pacific Daylight Time (`UTC-07:00`)" in _collect_text(pub_sync_view.container)
    assert "Current local time: **Wed, Jul 15, 11:00 AM PDT**" in _collect_text(pub_sync_view.container)

    # Clicking again within the same minute does not trigger a redundant edit.
    await pub_sync_view.timezone_button.callback(_make_interaction(user_id=100, message=pub_sync_msg))  # type: ignore[arg-type]
    assert pub_sync_msg.edit.await_count == 2

    # Submitting updates view in-place, toggles button label, and displays live local time.
    submit_ix = _make_interaction(user_id=100)
    await view.handle_timezone_submitted(
        submit_ix,  # type: ignore[arg-type]
        UpdateTimezoneResult(
            settings=fresh_snapshot.settings,
            previous_timezone=None,
            timezone_info=la_info,
            changed=True,
        ),
    )
    assert view.timezone_button.label == "Edit Timezone"
    updated_text = _collect_text(view.container)
    assert "Updated your timezone to `America/Los_Angeles`" in updated_text
    assert "Current local time: **Thu, Jan 15, 10:00 AM PST**" in updated_text
    _assert_non_pinging_view_edit(submit_ix.response.edit_message, view)

    # Clearing toggles button label back to "Set Timezone".
    clear_ix = _make_interaction(user_id=100)
    await view.handle_timezone_submitted(
        clear_ix,  # type: ignore[arg-type]
        UpdateTimezoneResult(
            settings=UserSettings(user_id=100, timezone=None),
            previous_timezone="America/Los_Angeles",
            timezone_info=None,
            changed=True,
        ),
    )
    assert view.timezone_button.label == "Set Timezone"
    assert "Cleared your timezone setting." in _collect_text(view.container)

    # Ephemeral timeout edits retained interaction original response and tolerates NotFound.
    eph_ix = _make_interaction(user_id=100)
    eph_view = UserSettingsView(
        view_ctx=ViewContext(author_id=100),
        snapshot=fresh_snapshot,
        is_ephemeral=True,
        interaction=eph_ix,  # type: ignore[arg-type]
    )
    await eph_view.on_timeout()
    assert eph_view.timezone_button.disabled is True
    assert "Your Settings (Timed Out)" in _collect_text(eph_view.container)
    _assert_non_pinging_view_edit(eph_ix.edit_original_response, eph_view)

    gone_ix = _make_interaction(user_id=100)
    gone_ix.edit_original_response = AsyncMock(
        side_effect=discord.NotFound(response=SimpleNamespace(status=404, reason="Not Found"), message="gone")  # type: ignore[arg-type]
    )
    gone_view = UserSettingsView(
        view_ctx=ViewContext(author_id=100),
        snapshot=fresh_snapshot,
        is_ephemeral=True,
        interaction=gone_ix,  # type: ignore[arg-type]
    )
    await gone_view.on_timeout()
    _assert_non_pinging_view_edit(gone_ix.edit_original_response, gone_view)

    # Public timeout edits message.
    pub_msg = SimpleNamespace(id=555, edit=AsyncMock())
    pub_view = UserSettingsView(
        view_ctx=ViewContext(author_id=100),
        snapshot=fresh_snapshot,
        is_ephemeral=False,
    )
    pub_view.message = pub_msg  # type: ignore[assignment]
    await pub_view.on_timeout()
    assert pub_view.timezone_button.disabled is True
    _assert_non_pinging_view_edit(pub_msg.edit, pub_view)


async def test_user_settings_launcher_view_is_privacy_first_opens_ephemeral_view_and_times_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    t0 = datetime(2026, 1, 15, 18, 0, tzinfo=UTC)
    launcher = UserSettingsLauncherView(view_ctx=ViewContext(author_id=100, embed_color=0x00FFFF))
    launcher_text = _collect_text(launcher.container)
    assert "## User Settings" in launcher_text
    assert "Open Settings" in launcher_text
    assert "America/" not in launcher_text
    assert "Timezone" not in launcher_text
    assert launcher.open_button.label == "Open Settings"

    # Non-caller blocked.
    monkeypatch.setattr(launcher_module, "authorize_caller_interaction", AsyncMock(return_value=False))
    denied_ix = _make_interaction(user_id=999)
    await launcher.open_button.callback(denied_ix)  # type: ignore[arg-type]
    denied_ix.response.send_message.assert_not_awaited()

    # Load failure sends sanitized ephemeral notice.
    monkeypatch.setattr(launcher_module, "authorize_caller_interaction", AsyncMock(return_value=True))
    monkeypatch.setattr(
        launcher_module,
        "load_user_settings",
        AsyncMock(side_effect=DatabaseUnavailableError("pg down")),
    )
    err_ix = _make_interaction(user_id=100)
    await launcher.open_button.callback(err_ix)  # type: ignore[arg-type]
    err_ix.response.send_message.assert_awaited_once_with(GENERIC_ERROR, ephemeral=True)

    # Clicking Open Settings loads fresh settings and sends ephemeral UserSettingsView.
    tokyo_info = get_timezone_info(iana="Asia/Tokyo", now=t0)
    snapshot = UserSettingsSnapshot(
        settings=UserSettings(user_id=100, timezone="Asia/Tokyo"),
        timezone_info=tokyo_info,
    )
    load_mock = AsyncMock(return_value=snapshot)
    monkeypatch.setattr(launcher_module, "load_user_settings", load_mock)

    launcher_msg = SimpleNamespace(id=777, edit=AsyncMock())
    open_ix = _make_interaction(user_id=100, message=launcher_msg)
    await launcher.open_button.callback(open_ix)  # type: ignore[arg-type]
    assert launcher.message is launcher_msg
    load_mock.assert_awaited_once_with(user=open_ix.user, use_cache=False)

    open_ix.response.send_message.assert_awaited_once()
    send_kwargs = open_ix.response.send_message.call_args.kwargs
    assert send_kwargs["ephemeral"] is True
    assert send_kwargs["allowed_mentions"].to_dict() == {"parse": []}
    opened_view = send_kwargs["view"]
    assert isinstance(opened_view, UserSettingsView)
    assert opened_view.is_ephemeral is True
    assert opened_view.interaction is open_ix
    assert opened_view.author_id == 100
    assert opened_view.timezone_button.label == "Edit Timezone"
    assert "`Asia/Tokyo`" in _collect_text(opened_view.container)

    # Timeout disables button and updates public launcher message.
    await launcher.on_timeout()
    assert launcher.open_button.disabled is True
    assert "User Settings (Timed Out)" in _collect_text(launcher.container)
    _assert_non_pinging_view_edit(launcher_msg.edit, launcher)
