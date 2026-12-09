from datetime import UTC, datetime

import discord

from data.user_settings.models import UserSettings
from services.user_settings.types import UserSettingsSnapshot
from utils.timezone import get_timezone_info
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
    la_info = get_timezone_info(iana="America/Los_Angeles", now=winter)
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
