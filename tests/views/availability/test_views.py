from datetime import UTC, date, datetime
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from data.availability.types import (
    AvailabilityOverride,
    ClearUserAvailabilityResult,
    OverrideAvailabilityWindow,
    UserAvailabilitySnapshot,
)
from data.common.errors import DatabaseUnavailableError
from domain.errors import AdminPermissionError
from domain.timezone import get_timezone_info
from services.availability.errors import AvailabilityError
from services.availability.types import (
    AvailabilityClearScope,
    AvailabilityOverrideMode,
    AvailabilityPauseOutcome,
    EffectiveAvailabilityView,
    LocalAvailabilityWindow,
    ProjectedDisplayDay,
    ProjectedDisplayWindow,
    SaveAvailabilityResult,
    UpdateAvailabilityPauseResult,
    UserAvailabilityState,
)
from tests.views.helpers import (
    assert_non_pinging_view_edit,
    defer_auth_ok,
    make_mock_message,
    make_view_interaction,
)
from utils.constants import ADMIN_PERMISSION_ERROR, GENERIC_ERROR
from utils.interactions import DeferredNoticeMode
from views.availability import availability_view as avail_view_module
from views.availability import clear_view as clear_view_module
from views.availability import launcher_view as launcher_view_module
from views.availability.availability_view import AvailabilityView
from views.availability.clear_view import AvailabilityClearConfirmView
from views.availability.launcher_view import AvailabilityEditLauncherView
from views.availability.modals import SpecialAvailabilityModal, WeeklyAvailabilityModal
from views.context import ViewContext


def _collect_text(item: object) -> str:
    if isinstance(item, discord.ui.TextDisplay):
        return item.content
    parts = [_collect_text(child) for child in getattr(item, "children", ())]
    return "\n".join(part for part in parts if part)


def _collect_buttons(container: discord.ui.Container) -> list[discord.ui.Button]:
    buttons: list[discord.ui.Button] = []
    for child in container.children:
        if isinstance(child, discord.ui.ActionRow):
            for btn in child.children:
                if isinstance(btn, discord.ui.Button):
                    buttons.append(btn)
    return buttons


def _make_effective_view(
    *,
    target_user_id: int = 222,
    is_self: bool = False,
    target_has_timezone: bool = True,
    target_has_availability: bool = True,
    target_is_paused: bool = False,
    forced_utc: bool = True,
    display_iana: str = "UTC",
    viewer_has_timezone: bool = False,
    with_further_special: bool = False,
    owner_state: UserAvailabilityState | None = None,
) -> EffectiveAvailabilityView:
    curr_time = datetime(2026, 12, 10, 18, 0, tzinfo=UTC)
    tz_info = get_timezone_info(iana=display_iana, curr_time=curr_time)
    days = (
        ProjectedDisplayDay(
            display_date=date(2026, 12, 10),
            windows=(ProjectedDisplayWindow(start_minute=1080, end_minute=1380),),
            is_special=False,
        ),
        ProjectedDisplayDay(
            display_date=date(2026, 12, 11),
            windows=(),
            is_special=False,
        ),
    )
    further = (
        (
            ProjectedDisplayDay(
                display_date=date(2026, 12, 24),
                windows=(),
                is_special=True,
            ),
        )
        if with_further_special
        else ()
    )
    return EffectiveAvailabilityView(
        target_user_id=target_user_id,
        is_self=is_self,
        target_has_timezone=target_has_timezone,
        target_has_availability=target_has_availability,
        updated_at=curr_time if target_has_availability else None,
        display_timezone=tz_info,
        viewer_has_timezone=viewer_has_timezone,
        effective_days=days if target_has_availability else (),
        further_special_days=further,
        forced_utc=forced_utc,
        target_is_paused=target_is_paused,
        owner_state=owner_state,
    )


def _make_user_state(*, with_data: bool = True, with_tz: bool = True) -> UserAvailabilityState:
    curr_time = datetime(2026, 12, 10, 18, 0, tzinfo=UTC)
    tz_info = get_timezone_info(iana="America/Los_Angeles", curr_time=curr_time) if with_tz else None
    weekly = (LocalAvailabilityWindow(0, 1080, 1380),) if with_data else ()
    ov = (
        AvailabilityOverride(
            date(2026, 12, 18),
            AvailabilityOverrideMode.ADD,
            (OverrideAvailabilityWindow(780, 900),),
        ),
    )
    overrides = ov if with_data else ()
    return UserAvailabilityState(
        user_id=100,
        timezone_info=tz_info,
        snapshot=UserAvailabilitySnapshot(user_id=100, overrides=overrides),
        weekly_windows=weekly,
        active_overrides=overrides,
        total_weekly_minutes=300 if with_data else 0,
    )


async def test_public_availability_view_privacy_localized_button_and_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    empty_public = AvailabilityView(
        view_ctx=ViewContext(author_id=100),
        effective_view=_make_effective_view(target_has_availability=False, forced_utc=True),
    )
    assert empty_public.timeout is None
    assert _collect_buttons(empty_public.container) == []

    target_user = MagicMock(spec=discord.Member)
    target_user.id = 222
    target_user.display_name = "Bob"
    target_avatar = MagicMock(spec=discord.Asset)
    target_avatar.url = "https://cdn.example/bob.png"
    target_user.display_avatar = target_avatar
    public_view = AvailabilityView(
        view_ctx=ViewContext(author_id=100, embed_color=0x123456),
        effective_view=_make_effective_view(forced_utc=True, with_further_special=True),
        target_user=target_user,
    )
    assert public_view.timeout is not None
    assert public_view.container.accent_color == 0x123456
    assert public_view.content_length() < 4000
    rendered_text = _collect_text(public_view.container)
    assert "## Bob's availability for the next 7 days" in rendered_text
    assert "Next 7 Days" not in rendered_text
    assert "**Thu, Dec 10** · Today\n**`6pm-11pm`**" in rendered_text
    assert "**Fri, Dec 11**\nUnavailable" in rendered_text
    assert "-# Times shown in UTC · Updated <t:" in rendered_text
    assert "Click View in My Timezone" not in rendered_text
    assert "### Upcoming Special Hours" in rendered_text
    assert "America/" not in rendered_text
    assert isinstance(public_view.container.children[0], discord.ui.TextDisplay)
    assert isinstance(public_view.container.children[1], discord.ui.Separator)
    assert isinstance(public_view.container.children[2], discord.ui.TextDisplay)
    assert isinstance(public_view.container.children[3], discord.ui.Separator)
    assert isinstance(public_view.container.children[4], discord.ui.TextDisplay)
    footer_spacer = public_view.container.children[5]
    assert isinstance(footer_spacer, discord.ui.Separator)
    assert footer_spacer.visible is False
    assert footer_spacer.spacing is discord.SeparatorSpacing.small
    assert isinstance(public_view.container.children[6], discord.ui.TextDisplay)
    assert not any(isinstance(child, discord.ui.Section) for child in public_view.container.children)
    assert len(_collect_buttons(public_view.container)) == 1
    assert public_view.timezone_button.label == "View in My Timezone"

    # Any non-restricted guild member (user_id=999 != author_id=100) can click View in My Timezone.
    monkeypatch.setattr(
        avail_view_module,
        "defer_and_authorize_guild_user_interaction",
        AsyncMock(side_effect=defer_auth_ok),
    )
    localized_eff = _make_effective_view(
        forced_utc=False,
        display_iana="America/New_York",
        viewer_has_timezone=True,
    )
    load_mock = AsyncMock(return_value=localized_eff)
    monkeypatch.setattr(avail_view_module, "load_availability_view", load_mock)

    public_msg = make_mock_message(message_id=777)
    viewer_ix = make_view_interaction(guild_id=1, user_id=999, message=public_msg)
    await public_view.timezone_button.callback(viewer_ix)

    assert public_view.message is public_msg
    viewer_ix.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
    load_mock.assert_awaited_once_with(
        target_user=222,
        viewer_user=viewer_ix.user,
        force_utc=False,
        days=7,
        use_cache=True,
    )
    edit_kwargs = viewer_ix.edit_original_response.await_args.kwargs
    localized_card = edit_kwargs["view"]
    assert isinstance(localized_card, AvailabilityView)
    assert localized_card.timeout is None
    assert _collect_buttons(localized_card.container) == []
    localized_text = _collect_text(localized_card.container)
    assert "## Bob's availability for the next 7 days" in localized_text
    assert "-# Times shown in EST (UTC-05:00) · Updated <t:" in localized_text
    assert "America/New_York" not in localized_text

    # If target paused availability before the viewer clicked View in My Timezone,
    # render the localized card with the read-only paused banner, schedule, footer, and no buttons.
    load_mock.return_value = _make_effective_view(
        target_has_availability=True,
        target_is_paused=True,
        forced_utc=False,
        display_iana="America/New_York",
        viewer_has_timezone=True,
    )
    paused_ix = make_view_interaction(guild_id=1, user_id=999, message=public_msg)
    await public_view.timezone_button.callback(paused_ix)
    paused_kwargs = paused_ix.edit_original_response.await_args.kwargs
    localized_paused_card = paused_kwargs["view"]
    assert isinstance(localized_paused_card, AvailabilityView)
    assert localized_paused_card.timeout is None
    assert _collect_buttons(localized_paused_card.container) == []
    localized_paused_text = _collect_text(localized_paused_card.container)
    assert "> **Availability Paused**" in localized_paused_text
    assert "Click **Unpause** below to resume." not in localized_paused_text
    assert "**Thu, Dec 10** · Today\n**`6pm-11pm`**" in localized_paused_text
    assert "-# Times shown in EST (UTC-05:00) · Updated <t:" in localized_paused_text
    paused_allowed = paused_kwargs["allowed_mentions"]
    assert isinstance(paused_allowed, discord.AllowedMentions)
    assert not paused_allowed.everyone and not paused_allowed.users and not paused_allowed.roles

    # If target cleared availability before the viewer clicked View in My Timezone, show plain non-pinging text.
    load_mock.return_value = _make_effective_view(
        target_has_availability=False,
        forced_utc=False,
        display_iana="America/New_York",
        viewer_has_timezone=True,
    )
    cleared_ix = make_view_interaction(guild_id=1, user_id=999, message=public_msg)
    await public_view.timezone_button.callback(cleared_ix)
    cleared_kwargs = cleared_ix.edit_original_response.await_args.kwargs
    assert cleared_kwargs["content"] == "<@222> hasn't set their availability yet."
    assert "view" not in cleared_kwargs
    allowed = cleared_kwargs["allowed_mentions"]
    assert isinstance(allowed, discord.AllowedMentions)
    assert not allowed.everyone and not allowed.users and not allowed.roles

    # Errors while loading localized view edit the deferred ephemeral response safely.
    load_mock.side_effect = DatabaseUnavailableError("db down")
    err_ix = make_view_interaction(guild_id=1, user_id=999)
    await public_view.timezone_button.callback(err_ix)
    err_ix.edit_original_response.assert_awaited_once()
    assert err_ix.edit_original_response.await_args.kwargs["content"] == GENERIC_ERROR

    # Public paused card still renders schedule, read-only banner, footer, and View in My Timezone button.
    paused_public_view = AvailabilityView(
        view_ctx=ViewContext(author_id=100),
        effective_view=_make_effective_view(target_has_availability=True, target_is_paused=True, forced_utc=True),
    )
    assert paused_public_view.timeout is not None
    assert [b.label for b in _collect_buttons(paused_public_view.container)] == ["View in My Timezone"]
    paused_rendered = _collect_text(paused_public_view.container)
    assert "> **Availability Paused**" in paused_rendered
    assert "Click **Unpause** below to resume." not in paused_rendered
    assert "**Thu, Dec 10** · Today\n**`6pm-11pm`**" in paused_rendered
    assert "-# Times shown in UTC · Updated <t:" in paused_rendered

    # Timeout disables the button and edits the public message.
    await public_view.on_timeout()
    assert public_view.timezone_button.disabled is True
    assert_non_pinging_view_edit(public_msg.edit, public_view)


async def test_self_availability_view_modals_clear_and_permissions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    no_tz_self = AvailabilityView(
        view_ctx=ViewContext(author_id=100),
        effective_view=_make_effective_view(
            target_user_id=100,
            is_self=True,
            target_has_timezone=False,
            target_has_availability=False,
            forced_utc=False,
        ),
        is_ephemeral=True,
        show_edit_controls=True,
    )
    assert no_tz_self.timeout is None
    assert _collect_buttons(no_tz_self.container) == []

    # Empty self view with timezone set has Edit Weekly/Special enabled, Pause/Clear disabled, and instruction text.
    empty_self = AvailabilityView(
        view_ctx=ViewContext(author_id=100),
        effective_view=_make_effective_view(
            target_user_id=100,
            is_self=True,
            target_has_timezone=True,
            target_has_availability=False,
            forced_utc=False,
        ),
        is_ephemeral=True,
        show_edit_controls=True,
    )
    assert empty_self.timeout is not None
    assert [b.label for b in _collect_buttons(empty_self.container)] == [
        "Edit Weekly",
        "Edit Special",
        "Pause",
        "Clear",
    ]
    assert empty_self.edit_weekly_button.disabled is False
    assert empty_self.edit_special_button.disabled is False
    assert empty_self.pause_button.disabled is True
    assert empty_self.pause_button.style is discord.ButtonStyle.secondary
    assert empty_self.clear_button.disabled is True
    empty_self_children = list(empty_self.container.children)
    assert isinstance(empty_self_children[0], discord.ui.TextDisplay)
    assert isinstance(empty_self_children[1], discord.ui.Separator)
    assert empty_self_children[1].visible is True
    assert isinstance(empty_self_children[2], discord.ui.TextDisplay)
    assert empty_self_children[2].content == "You haven't set any availability yet."
    assert isinstance(empty_self_children[3], discord.ui.Separator)
    assert empty_self_children[3].visible is False
    assert isinstance(empty_self_children[4], discord.ui.TextDisplay)
    assert "Click **Edit Weekly**" in empty_self_children[4].content
    assert not empty_self_children[4].content.startswith("-#")
    assert isinstance(empty_self_children[5], discord.ui.Separator)
    assert empty_self_children[5].visible is True
    assert isinstance(empty_self_children[6], discord.ui.ActionRow)

    # Populated self view with owner_state enables Clear and opens modals with 0 DB calls.
    parent_ix = make_view_interaction(guild_id=1, user_id=100)
    preloaded_state = _make_user_state(with_data=True, with_tz=True)
    self_view = AvailabilityView(
        view_ctx=ViewContext(author_id=100, embed_color=0x654321),
        effective_view=_make_effective_view(
            target_user_id=100,
            is_self=True,
            target_has_timezone=True,
            target_has_availability=True,
            forced_utc=False,
            display_iana="America/Los_Angeles",
            viewer_has_timezone=True,
            owner_state=preloaded_state,
        ),
        is_ephemeral=True,
        show_edit_controls=True,
        interaction=parent_ix,
    )
    assert self_view.clear_button.disabled is False

    # Non-caller blocked.
    monkeypatch.setattr(avail_view_module, "authorize_caller_interaction", AsyncMock(return_value=False))
    denied_ix = make_view_interaction(guild_id=1, user_id=999)
    await self_view.edit_weekly_button.callback(denied_ix)
    denied_ix.response.send_modal.assert_not_awaited()

    monkeypatch.setattr(avail_view_module, "authorize_caller_interaction", AsyncMock(return_value=True))
    load_state_mock = AsyncMock(return_value=preloaded_state)
    monkeypatch.setattr(avail_view_module, "load_user_availability", load_state_mock)

    # Fast path: Edit Weekly & Edit Special open pre-filled modals directly without calling load_user_availability.
    weekly_ix = make_view_interaction(guild_id=1, user_id=100)
    await self_view.edit_weekly_button.callback(weekly_ix)
    load_state_mock.assert_not_awaited()
    opened_weekly = weekly_ix.response.send_modal.await_args.args[0]
    assert isinstance(opened_weekly, WeeklyAvailabilityModal)
    assert opened_weekly.author_id == 100
    assert opened_weekly.embed_color == self_view.embed_color
    assert opened_weekly.on_success == self_view.handle_schedule_saved

    special_ix = make_view_interaction(guild_id=1, user_id=100)
    await self_view.edit_special_button.callback(special_ix)
    load_state_mock.assert_not_awaited()
    opened_special = special_ix.response.send_modal.await_args.args[0]
    assert isinstance(opened_special, SpecialAvailabilityModal)
    assert opened_special.embed_color == self_view.embed_color

    # Fast path with missing timezone sends TIMEZONE_REQUIRED notice with 0 DB calls.
    no_tz_state_view = AvailabilityView(
        view_ctx=ViewContext(author_id=100),
        effective_view=_make_effective_view(
            target_user_id=100,
            is_self=True,
            target_has_timezone=True,
            target_has_availability=False,
            forced_utc=False,
            owner_state=_make_user_state(with_data=False, with_tz=False),
        ),
        is_ephemeral=True,
        show_edit_controls=True,
    )
    no_tz_ix = make_view_interaction(guild_id=1, user_id=100)
    await no_tz_state_view.edit_weekly_button.callback(no_tz_ix)
    load_state_mock.assert_not_awaited()
    no_tz_ix.response.send_modal.assert_not_awaited()
    assert "/settings timezone" in no_tz_ix.response.send_message.await_args.args[0]
    no_tz_state_view.stop()

    # Fallback path (owner_state=None): defers ephemerally, loads state, and renders AvailabilityEditLauncherView.
    fallback_view = AvailabilityView(
        view_ctx=ViewContext(author_id=100, embed_color=0x654321),
        effective_view=_make_effective_view(
            target_user_id=100,
            is_self=True,
            target_has_timezone=True,
            target_has_availability=True,
            forced_utc=False,
            display_iana="America/Los_Angeles",
            viewer_has_timezone=True,
            owner_state=None,
        ),
        is_ephemeral=True,
        show_edit_controls=True,
        interaction=parent_ix,
    )
    monkeypatch.setattr(
        avail_view_module,
        "defer_and_authorize_caller_interaction",
        AsyncMock(return_value=False),
    )
    fallback_denied_ix = make_view_interaction(guild_id=1, user_id=999)
    await fallback_view.edit_weekly_button.callback(fallback_denied_ix)
    load_state_mock.assert_not_awaited()

    monkeypatch.setattr(
        avail_view_module,
        "defer_and_authorize_caller_interaction",
        AsyncMock(side_effect=defer_auth_ok),
    )
    fallback_ix = make_view_interaction(guild_id=1, user_id=100)
    await fallback_view.edit_weekly_button.callback(fallback_ix)
    fallback_ix.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
    load_state_mock.assert_awaited_with(user=fallback_ix.user, use_cache=True)
    fallback_ix.response.send_modal.assert_not_awaited()
    launcher_card = fallback_ix.edit_original_response.await_args.kwargs["view"]
    assert isinstance(launcher_card, AvailabilityEditLauncherView)
    assert launcher_card.kind == "weekly"
    assert launcher_card.is_ephemeral is True
    assert launcher_card.interaction is fallback_ix
    assert launcher_card.on_saved == fallback_view.handle_schedule_saved
    launcher_card.stop()

    # Fallback path with missing timezone or DB error edits deferred ephemeral response safely.
    load_state_mock.return_value = _make_user_state(with_data=False, with_tz=False)
    fallback_no_tz_ix = make_view_interaction(guild_id=1, user_id=100)
    await fallback_view.edit_special_button.callback(fallback_no_tz_ix)
    fallback_no_tz_ix.response.send_modal.assert_not_awaited()
    assert "/settings timezone" in fallback_no_tz_ix.edit_original_response.await_args.kwargs["content"]

    load_state_mock.side_effect = DatabaseUnavailableError("db down")
    fallback_err_ix = make_view_interaction(guild_id=1, user_id=100)
    await fallback_view.edit_weekly_button.callback(fallback_err_ix)
    assert fallback_err_ix.edit_original_response.await_args.kwargs["content"] == GENERIC_ERROR
    load_state_mock.side_effect = None
    load_state_mock.return_value = preloaded_state
    fallback_view.stop()

    # handle_schedule_saved reloads fresh view and updates parent card rather than the confirm interaction.
    curr_time = datetime(2026, 12, 10, 18, 0, tzinfo=UTC)
    tz_info = get_timezone_info(iana="America/Los_Angeles", curr_time=curr_time)
    load_eff_mock = AsyncMock(
        return_value=_make_effective_view(
            target_user_id=100,
            is_self=True,
            target_has_timezone=True,
            target_has_availability=True,
            forced_utc=False,
            display_iana="America/Los_Angeles",
            viewer_has_timezone=True,
        )
    )
    monkeypatch.setattr(avail_view_module, "load_availability_view", load_eff_mock)
    confirm_ix = make_view_interaction(guild_id=1, user_id=100)
    save_res = SaveAvailabilityResult(
        availability=UserAvailabilitySnapshot(user_id=100),
        timezone_info=tz_info,
        weekly_windows=(LocalAvailabilityWindow(0, 1080, 1380),),
        active_overrides=(),
        total_weekly_minutes=300,
        changed=True,
    )
    await self_view.handle_schedule_saved(confirm_ix, save_res)
    load_eff_mock.assert_awaited_once_with(
        target_user=100,
        viewer_user=confirm_ix.user,
        force_utc=False,
        days=7,
        use_cache=True,
    )
    assert "Updated your availability." in _collect_text(self_view.container)
    confirm_ix.response.edit_message.assert_not_awaited()
    assert_non_pinging_view_edit(parent_ix.edit_original_response, self_view)
    parent_ix.edit_original_response.reset_mock()

    # Clear button opens AvailabilityClearConfirmView and handle_availability_cleared updates parent.
    monkeypatch.setattr(
        avail_view_module,
        "defer_and_authorize_caller_interaction",
        AsyncMock(side_effect=defer_auth_ok),
    )
    load_state_mock.return_value = _make_user_state(with_data=True, with_tz=True)
    clear_click_ix = make_view_interaction(guild_id=1, user_id=100)
    await self_view.clear_button.callback(clear_click_ix)
    load_state_mock.assert_awaited_with(user=clear_click_ix.user, use_cache=True)
    clear_click_ix.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
    confirm_card = clear_click_ix.edit_original_response.await_args.kwargs["view"]
    assert isinstance(confirm_card, AvailabilityClearConfirmView)
    assert confirm_card.interaction is clear_click_ix

    # If user cleared elsewhere before clicking Clear, parent card still refreshes and deferred ephemeral shows notice.
    load_state_mock.return_value = _make_user_state(with_data=False, with_tz=True)
    load_eff_mock.side_effect = DatabaseUnavailableError("parent refresh failed")
    empty_clear_ix = make_view_interaction(guild_id=1, user_id=100)
    await self_view.clear_button.callback(empty_clear_ix)
    empty_clear_ix.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
    assert "any saved availability to clear" in empty_clear_ix.edit_original_response.await_args.kwargs["content"]
    load_eff_mock.side_effect = None

    load_eff_mock.return_value = _make_effective_view(
        target_user_id=100,
        is_self=True,
        target_has_timezone=True,
        target_has_availability=False,
        forced_utc=False,
        display_iana="America/Los_Angeles",
        viewer_has_timezone=True,
    )
    clear_res = ClearUserAvailabilityResult(
        availability=UserAvailabilitySnapshot(user_id=100),
        scope=AvailabilityClearScope.ALL,
        weekly_windows_deleted=1,
        overrides_deleted=1,
        profile_deleted=True,
    )
    await self_view.handle_availability_cleared(clear_click_ix, clear_res)
    assert self_view.clear_button.disabled is True
    assert self_view.pause_button.disabled is True
    assert "Cleared all your saved availability." in _collect_text(self_view.container)
    assert_non_pinging_view_edit(parent_ix.edit_original_response, self_view)


async def test_availability_view_pause_toggle_layout_and_admin_controls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Self paused card exact container ordering: header, sep, banner, schedule, special, spacer+footer,
    # spacer+instructions, bottom sep+action row.
    paused_self_view = AvailabilityView(
        view_ctx=ViewContext(author_id=100),
        effective_view=_make_effective_view(
            target_user_id=100,
            is_self=True,
            target_has_timezone=True,
            target_has_availability=True,
            target_is_paused=True,
            forced_utc=False,
            display_iana="America/Los_Angeles",
            viewer_has_timezone=True,
            with_further_special=True,
        ),
        is_ephemeral=True,
        show_edit_controls=True,
    )
    assert [b.label for b in _collect_buttons(paused_self_view.container)] == [
        "Edit Weekly",
        "Edit Special",
        "Unpause",
        "Clear",
    ]
    assert paused_self_view.pause_button.style is discord.ButtonStyle.success
    assert paused_self_view.pause_button.disabled is False
    children = list(paused_self_view.container.children)
    assert len(children) == 12
    assert isinstance(children[0], discord.ui.TextDisplay)
    assert isinstance(children[1], discord.ui.Separator) and children[1].visible is True
    assert isinstance(children[2], discord.ui.TextDisplay)
    assert "> **Availability Paused**" in children[2].content
    assert "Your schedule is hidden" in children[2].content
    assert "Click **Unpause** below to resume." in children[2].content
    assert isinstance(children[3], discord.ui.TextDisplay)
    assert "**Thu, Dec 10** · Today" in children[3].content
    assert isinstance(children[4], discord.ui.Separator) and children[4].visible is True
    assert isinstance(children[5], discord.ui.TextDisplay)
    assert "### Upcoming Special Hours" in children[5].content
    assert isinstance(children[6], discord.ui.Separator) and children[6].visible is False
    assert isinstance(children[7], discord.ui.TextDisplay)
    assert "-# Times shown in PST (UTC-08:00)" in children[7].content
    assert isinstance(children[8], discord.ui.Separator) and children[8].visible is False
    assert isinstance(children[9], discord.ui.TextDisplay)
    assert "Click **Edit Weekly**" in children[9].content
    assert isinstance(children[10], discord.ui.Separator) and children[10].visible is True
    assert isinstance(children[11], discord.ui.ActionRow)

    # Self Pause -> Unpause in-place toggle calls unpause_user_availability and updates card without extra notice.
    monkeypatch.setattr(
        avail_view_module,
        "defer_and_authorize_caller_interaction",
        AsyncMock(side_effect=defer_auth_ok),
    )
    unpause_mock = AsyncMock(
        return_value=UpdateAvailabilityPauseResult(
            user_id=100,
            availability=UserAvailabilitySnapshot(user_id=100, is_paused=False),
            outcome=AvailabilityPauseOutcome.UNPAUSED,
        )
    )
    monkeypatch.setattr(avail_view_module, "unpause_user_availability", unpause_mock)
    load_mock = AsyncMock(
        return_value=_make_effective_view(
            target_user_id=100,
            is_self=True,
            target_has_timezone=True,
            target_has_availability=True,
            target_is_paused=False,
            forced_utc=False,
            display_iana="America/Los_Angeles",
            viewer_has_timezone=True,
        )
    )
    monkeypatch.setattr(avail_view_module, "load_availability_view", load_mock)
    toggle_ix = make_view_interaction(guild_id=1, user_id=100)
    await paused_self_view.pause_button.callback(toggle_ix)
    toggle_ix.response.defer.assert_awaited_once_with()
    unpause_mock.assert_awaited_once()
    assert unpause_mock.await_args is not None
    assert unpause_mock.await_args.kwargs["user"] is toggle_ix.user
    assert unpause_mock.await_args.kwargs["actor"] is toggle_ix.user
    assert paused_self_view.pause_button.label == "Pause"
    assert paused_self_view.pause_button.style is discord.ButtonStyle.secondary
    assert "Availability Paused" not in _collect_text(paused_self_view.container)
    assert_non_pinging_view_edit(toggle_ix.edit_original_response, paused_self_view)
    toggle_ix.followup.send.assert_not_awaited()

    # Timeout disables Pause button too.
    await paused_self_view.on_timeout()
    assert paused_self_view.pause_button.disabled is True

    # Admin other-user card: shows only Pause / Unpause button and passes target_user Member to service.
    target_member = MagicMock(spec=discord.Member)
    target_member.id = 222
    target_member.display_name = "Bob"
    admin_view = AvailabilityView(
        view_ctx=ViewContext(author_id=100),
        effective_view=_make_effective_view(
            target_user_id=222,
            is_self=False,
            target_has_timezone=True,
            target_has_availability=True,
            target_is_paused=True,
            forced_utc=False,
            display_iana="America/Los_Angeles",
            viewer_has_timezone=True,
        ),
        target_user=target_member,
        is_ephemeral=True,
        show_edit_controls=False,
        show_admin_pause_control=True,
    )
    assert [b.label for b in _collect_buttons(admin_view.container)] == ["Unpause"]
    admin_text = _collect_text(admin_view.container)
    assert "This schedule is hidden from party availability searches and rotations." in admin_text
    assert "Click **Unpause** below to resume." in admin_text

    # Revoked admin permission stops before calling service.
    admin_auth_mock = AsyncMock(return_value=False)
    monkeypatch.setattr(avail_view_module, "defer_and_authorize_admin_interaction", admin_auth_mock)
    unpause_mock.reset_mock()
    revoked_ix = make_view_interaction(guild_id=1, user_id=100)
    await admin_view.pause_button.callback(revoked_ix)
    admin_auth_mock.assert_awaited_once_with(
        interaction=revoked_ix,
        author_id=100,
        deferred_mode=DeferredNoticeMode.MESSAGE_UPDATE,
    )
    unpause_mock.assert_not_awaited()

    # Authorized admin toggle when target already cleared availability refreshes card to empty and hides button.
    monkeypatch.setattr(
        avail_view_module,
        "defer_and_authorize_admin_interaction",
        AsyncMock(side_effect=defer_auth_ok),
    )
    unpause_mock.return_value = UpdateAvailabilityPauseResult(
        user_id=222,
        availability=UserAvailabilitySnapshot(user_id=222, is_paused=False),
        outcome=AvailabilityPauseOutcome.NO_AVAILABILITY,
    )
    load_mock.return_value = _make_effective_view(
        target_user_id=222,
        is_self=False,
        target_has_timezone=True,
        target_has_availability=False,
        target_is_paused=False,
        forced_utc=False,
        display_iana="America/Los_Angeles",
        viewer_has_timezone=True,
    )
    stale_admin_ix = make_view_interaction(guild_id=1, user_id=100)
    await admin_view.pause_button.callback(stale_admin_ix)
    assert unpause_mock.await_args is not None
    assert unpause_mock.await_args.kwargs["user"] is target_member
    assert _collect_buttons(admin_view.container) == []
    assert admin_view.is_finished() is True
    assert "<@222> hasn't set their availability yet." in _collect_text(admin_view.container)
    stale_admin_ix.followup.send.assert_not_awaited()

    # Non-admin other-user private view has no buttons and no instruction text.
    non_admin_view = AvailabilityView(
        view_ctx=ViewContext(author_id=100),
        effective_view=_make_effective_view(
            target_user_id=222,
            is_self=False,
            target_has_timezone=True,
            target_has_availability=True,
            target_is_paused=True,
            forced_utc=False,
            display_iana="America/Los_Angeles",
            viewer_has_timezone=True,
        ),
        is_ephemeral=True,
        show_edit_controls=False,
        show_admin_pause_control=False,
    )
    assert non_admin_view.timeout is None
    assert _collect_buttons(non_admin_view.container) == []
    assert "Click **Edit Weekly**" not in _collect_text(non_admin_view.container)
    assert "Click **Unpause** below to resume." not in _collect_text(non_admin_view.container)


async def test_availability_view_pause_edge_cases_errors_and_cleared_paused_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Active self card -> Pause calls pause_user_availability (without REST target verification).
    active_self = AvailabilityView(
        view_ctx=ViewContext(author_id=100),
        effective_view=_make_effective_view(
            target_user_id=100,
            is_self=True,
            target_has_timezone=True,
            target_has_availability=True,
            target_is_paused=False,
            forced_utc=False,
            display_iana="America/Los_Angeles",
            viewer_has_timezone=True,
        ),
        is_ephemeral=True,
        show_edit_controls=True,
    )
    assert active_self.pause_button.label == "Pause"
    assert active_self.pause_button.style is discord.ButtonStyle.secondary

    # Non-caller denial on self pause stops before calling service.
    monkeypatch.setattr(avail_view_module, "defer_and_authorize_caller_interaction", AsyncMock(return_value=False))
    pause_mock = AsyncMock()
    monkeypatch.setattr(avail_view_module, "pause_user_availability", pause_mock)
    other_caller_ix = make_view_interaction(guild_id=1, user_id=999)
    await active_self.pause_button.callback(other_caller_ix)
    pause_mock.assert_not_awaited()

    # Overlapping click guard skips duplicate service calls while _is_toggling_pause is True.
    monkeypatch.setattr(
        avail_view_module,
        "defer_and_authorize_caller_interaction",
        AsyncMock(side_effect=defer_auth_ok),
    )
    active_self._is_toggling_pause = True
    overlap_ix = make_view_interaction(guild_id=1, user_id=100)
    await active_self.pause_button.callback(overlap_ix)
    pause_mock.assert_not_awaited()
    active_self._is_toggling_pause = False

    # Active -> paused happy path.
    paused_result = UpdateAvailabilityPauseResult(
        user_id=100,
        availability=UserAvailabilitySnapshot(user_id=100, is_paused=True),
        outcome=AvailabilityPauseOutcome.PAUSED,
    )
    pause_mock.return_value = paused_result
    load_mock = AsyncMock(
        return_value=_make_effective_view(
            target_user_id=100,
            is_self=True,
            target_has_timezone=True,
            target_has_availability=True,
            target_is_paused=True,
            forced_utc=False,
            display_iana="America/Los_Angeles",
            viewer_has_timezone=True,
        )
    )
    monkeypatch.setattr(avail_view_module, "load_availability_view", load_mock)
    pause_ix = make_view_interaction(guild_id=1, user_id=100)
    await active_self.pause_button.callback(pause_ix)
    assert pause_mock.await_args is not None
    assert pause_mock.await_args.kwargs["verify_target_member"] is False
    assert active_self.pause_button.label == "Unpause"
    assert active_self.pause_button.style is discord.ButtonStyle.success
    assert "> **Availability Paused**" in _collect_text(active_self.container)

    # Stale self-card cleared elsewhere keeps view active with Edit enabled and Pause/Clear disabled.
    unpause_mock = AsyncMock(
        return_value=UpdateAvailabilityPauseResult(
            user_id=100,
            availability=UserAvailabilitySnapshot(user_id=100, is_paused=False),
            outcome=AvailabilityPauseOutcome.NO_AVAILABILITY,
        )
    )
    monkeypatch.setattr(avail_view_module, "unpause_user_availability", unpause_mock)
    load_mock.return_value = _make_effective_view(
        target_user_id=100,
        is_self=True,
        target_has_timezone=True,
        target_has_availability=False,
        target_is_paused=False,
        forced_utc=False,
        display_iana="America/Los_Angeles",
        viewer_has_timezone=True,
    )
    stale_self_ix = make_view_interaction(guild_id=1, user_id=100)
    await active_self.pause_button.callback(stale_self_ix)
    assert active_self.is_finished() is False
    assert active_self.edit_weekly_button.disabled is False
    assert active_self.edit_special_button.disabled is False
    assert active_self.pause_button.disabled is True
    assert active_self.clear_button.disabled is True

    # Phase 2 errors (AdminPermissionError, AvailabilityError, DB error) report ephemeral notices without redrawing.
    monkeypatch.setattr(
        avail_view_module,
        "defer_and_authorize_admin_interaction",
        AsyncMock(side_effect=defer_auth_ok),
    )
    target_member = MagicMock(spec=discord.Member)
    target_member.id = 222
    target_member.display_name = "Bob"
    admin_view = AvailabilityView(
        view_ctx=ViewContext(author_id=100),
        effective_view=_make_effective_view(
            target_user_id=222,
            is_self=False,
            target_has_timezone=True,
            target_has_availability=True,
            target_is_paused=False,
            forced_utc=False,
            display_iana="America/Los_Angeles",
            viewer_has_timezone=True,
        ),
        target_user=target_member,
        is_ephemeral=True,
        show_admin_pause_control=True,
    )

    for err, expected_substr in (
        (AdminPermissionError(), ADMIN_PERMISSION_ERROR),
        (AvailabilityError.member_not_found(user_id=222, action="admin_pause"), "<@222>"),
        (DatabaseUnavailableError("db down"), GENERIC_ERROR),
    ):
        pause_mock.side_effect = err
        err_ix = make_view_interaction(guild_id=1, user_id=100)
        await admin_view.pause_button.callback(err_ix)
        sent_msg = err_ix.followup.send.await_args.args[0]
        assert expected_substr in sent_msg
        err_ix.edit_original_response.assert_not_awaited()

    # Admin happy-path toggle passes verify_target_member=True and stays interactive.
    pause_mock.side_effect = None
    pause_mock.return_value = UpdateAvailabilityPauseResult(
        user_id=222,
        availability=UserAvailabilitySnapshot(user_id=222, is_paused=True),
        outcome=AvailabilityPauseOutcome.PAUSED,
    )
    load_mock.return_value = _make_effective_view(
        target_user_id=222,
        is_self=False,
        target_has_timezone=True,
        target_has_availability=True,
        target_is_paused=True,
        forced_utc=False,
        display_iana="America/Los_Angeles",
        viewer_has_timezone=True,
    )
    admin_ok_ix = make_view_interaction(guild_id=1, user_id=100)
    await admin_view.pause_button.callback(admin_ok_ix)
    assert pause_mock.await_args is not None
    assert pause_mock.await_args.kwargs["verify_target_member"] is True
    assert admin_view.is_finished() is False
    assert admin_view.pause_button.label == "Unpause"
    assert admin_view.pause_button.style is discord.ButtonStyle.success
    assert_non_pinging_view_edit(admin_ok_ix.edit_original_response, admin_view)

    # Phase 3 reload failure after commit reports the real toggle outcome instead of a misleading failure.
    unpause_mock.return_value = UpdateAvailabilityPauseResult(
        user_id=222,
        availability=UserAvailabilitySnapshot(user_id=222, is_paused=False),
        outcome=AvailabilityPauseOutcome.UNPAUSED,
    )
    load_mock.side_effect = DatabaseUnavailableError("reload failed")
    reload_fail_ix = make_view_interaction(guild_id=1, user_id=100)
    await admin_view.pause_button.callback(reload_fail_ix)
    reload_msg = reload_fail_ix.followup.send.await_args.args[0]
    assert "Unpaused <@222>'s availability." in reload_msg
    assert "Their availability was updated, but I couldn't refresh the card above." in reload_msg
    reload_fail_ix.edit_original_response.assert_not_awaited()

    unpause_mock.return_value = UpdateAvailabilityPauseResult(
        user_id=222,
        availability=UserAvailabilitySnapshot(user_id=222, is_paused=False),
        outcome=AvailabilityPauseOutcome.NOT_PAUSED,
    )
    load_mock.side_effect = AvailabilityError.bot_target(user=target_member, action="view")
    unchanged_reload_ix = make_view_interaction(guild_id=1, user_id=100)
    await admin_view.pause_button.callback(unchanged_reload_ix)
    unchanged_msg = unchanged_reload_ix.followup.send.await_args.args[0]
    assert "<@222>'s availability isn't paused." in unchanged_msg
    assert "couldn't refresh the card above" in unchanged_msg
    load_mock.side_effect = None

    # Clearing a paused self card removes the paused banner, resets Pause label/style, and disables Pause & Clear.
    parent_ix = make_view_interaction(guild_id=1, user_id=100)
    paused_clear_view = AvailabilityView(
        view_ctx=ViewContext(author_id=100),
        effective_view=_make_effective_view(
            target_user_id=100,
            is_self=True,
            target_has_timezone=True,
            target_has_availability=True,
            target_is_paused=True,
            forced_utc=False,
            display_iana="America/Los_Angeles",
            viewer_has_timezone=True,
        ),
        is_ephemeral=True,
        show_edit_controls=True,
        interaction=parent_ix,
    )
    load_mock.return_value = _make_effective_view(
        target_user_id=100,
        is_self=True,
        target_has_timezone=True,
        target_has_availability=False,
        target_is_paused=False,
        forced_utc=False,
        display_iana="America/Los_Angeles",
        viewer_has_timezone=True,
    )
    clear_res = ClearUserAvailabilityResult(
        availability=UserAvailabilitySnapshot(user_id=100),
        scope=AvailabilityClearScope.ALL,
        weekly_windows_deleted=1,
        overrides_deleted=0,
        profile_deleted=True,
    )
    await paused_clear_view.handle_availability_cleared(make_view_interaction(guild_id=1, user_id=100), clear_res)
    assert paused_clear_view.is_finished() is False
    assert paused_clear_view.pause_button.label == "Pause"
    assert paused_clear_view.pause_button.style is discord.ButtonStyle.secondary
    assert paused_clear_view.pause_button.disabled is True
    assert paused_clear_view.clear_button.disabled is True
    assert "Availabilities Paused" not in _collect_text(paused_clear_view.container)

    # _reload_and_edit_parent stops the view when timezone was removed elsewhere and no controls remain.
    load_mock.return_value = _make_effective_view(
        target_user_id=100,
        is_self=True,
        target_has_timezone=False,
        target_has_availability=False,
        target_is_paused=False,
        forced_utc=False,
        display_iana="UTC",
        viewer_has_timezone=False,
    )
    await paused_clear_view.handle_availability_cleared(make_view_interaction(guild_id=1, user_id=100), clear_res)
    assert paused_clear_view.is_finished() is True
    assert _collect_buttons(paused_clear_view.container) == []

    # Conflicting show_timezone_button=True keeps instruction text and Unpause banner hint consistent with buttons.
    tz_priority_view = AvailabilityView(
        view_ctx=ViewContext(author_id=100),
        effective_view=_make_effective_view(
            target_user_id=100,
            is_self=True,
            target_has_timezone=True,
            target_has_availability=True,
            target_is_paused=True,
            forced_utc=True,
        ),
        is_ephemeral=True,
        show_edit_controls=True,
        show_timezone_button=True,
    )
    assert [b.label for b in _collect_buttons(tz_priority_view.container)] == ["View in My Timezone"]
    tz_priority_text = _collect_text(tz_priority_view.container)
    assert "Click **Edit Weekly**" not in tz_priority_text
    assert "Click **Unpause** below to resume." not in tz_priority_text
    tz_priority_view.stop()


async def test_availability_clear_confirm_view_lifecycle(monkeypatch: pytest.MonkeyPatch) -> None:
    state = _make_user_state(with_data=True, with_tz=True)
    parent_ix = make_view_interaction(guild_id=1, user_id=100)
    on_confirmed = AsyncMock()
    view = AvailabilityClearConfirmView(
        view_ctx=ViewContext(author_id=100),
        scope=AvailabilityClearScope.WEEKLY,
        state=state,
        interaction=parent_ix,
        on_confirmed=on_confirmed,
    )
    assert "Clear Weekly Availability?" in _collect_text(view.container)
    assert "active special date will be kept" in _collect_text(view.container)

    # Non-caller blocked.
    monkeypatch.setattr(clear_view_module, "defer_and_authorize_caller_interaction", AsyncMock(return_value=False))
    denied_ix = make_view_interaction(guild_id=1, user_id=999)
    await view.confirm_button.callback(denied_ix)
    assert view.confirm_button.disabled is False

    # DB error keeps controls active.
    monkeypatch.setattr(
        clear_view_module, "defer_and_authorize_caller_interaction", AsyncMock(side_effect=defer_auth_ok)
    )
    clear_mock = AsyncMock(side_effect=DatabaseUnavailableError("db down"))
    monkeypatch.setattr(clear_view_module, "clear_user_availability", clear_mock)
    db_ix = make_view_interaction(guild_id=1, user_id=100)
    await view.confirm_button.callback(db_ix)
    db_ix.followup.send.assert_awaited_once_with(GENERIC_ERROR, ephemeral=True)
    assert view.confirm_button.disabled is False

    # Confirm succeeds, disables buttons, stops view, and triggers on_confirmed.
    result = ClearUserAvailabilityResult(
        availability=UserAvailabilitySnapshot(user_id=100),
        scope=AvailabilityClearScope.WEEKLY,
        weekly_windows_deleted=1,
        overrides_deleted=0,
        profile_deleted=False,
    )
    clear_mock.side_effect = None
    clear_mock.return_value = result
    ok_ix = make_view_interaction(guild_id=1, user_id=100)
    await view.confirm_button.callback(ok_ix)
    assert view.confirm_button.disabled is True
    assert view.cancel_button.disabled is True
    assert view.is_finished() is True
    assert "Availability Cleared" in _collect_text(view.container)
    assert_non_pinging_view_edit(ok_ix.edit_original_response, view)
    on_confirmed.assert_awaited_once_with(ok_ix, result)

    # Cancel button stops view without calling service.
    monkeypatch.setattr(clear_view_module, "authorize_caller_interaction", AsyncMock(return_value=True))
    cancel_view = AvailabilityClearConfirmView(
        view_ctx=ViewContext(author_id=100),
        scope=AvailabilityClearScope.SPECIAL,
        state=state,
    )
    cancel_ix = make_view_interaction(guild_id=1, user_id=100)
    await cancel_view.cancel_button.callback(cancel_ix)
    assert cancel_view.confirm_button.disabled is True
    assert cancel_view.cancel_button.disabled is True
    assert "Clear Cancelled" in _collect_text(cancel_view.container)

    # Timeout disables controls and edits ephemeral interaction.
    timeout_ix = make_view_interaction(guild_id=1, user_id=100)
    timeout_view = AvailabilityClearConfirmView(
        view_ctx=ViewContext(author_id=100),
        scope=AvailabilityClearScope.ALL,
        state=state,
        interaction=timeout_ix,
    )
    await timeout_view.on_timeout()
    assert timeout_view.confirm_button.disabled is True
    assert timeout_view.cancel_button.disabled is True
    assert "Clear Timed Out" in _collect_text(timeout_view.container)
    assert_non_pinging_view_edit(timeout_ix.edit_original_response, timeout_view)


async def test_availability_edit_launcher_view_lifecycle(monkeypatch: pytest.MonkeyPatch) -> None:
    state = _make_user_state(with_data=True, with_tz=True)
    assert state.timezone_info is not None

    with pytest.raises(ValueError, match="Unsupported availability launcher kind"):
        AvailabilityEditLauncherView(
            view_ctx=ViewContext(author_id=100),
            kind="bogus",  # type: ignore[arg-type]
            state=state,
        )

    parent_ix = make_view_interaction(guild_id=1, user_id=100)
    on_saved = AsyncMock()
    weekly_view = AvailabilityEditLauncherView(
        view_ctx=ViewContext(author_id=100, embed_color=0x112233),
        kind="weekly",
        state=state,
        is_ephemeral=True,
        interaction=parent_ix,
        on_saved=on_saved,
    )
    assert weekly_view.open_button.label == "Edit Weekly"
    assert weekly_view.cancel_button.label == "Cancel"
    weekly_text = _collect_text(weekly_view.container)
    assert "## Edit Weekly Availability" in weekly_text
    assert f"-# Times in `{state.timezone_info.iana}` (`{state.timezone_info.utc_offset}`)" in weekly_text

    # Non-caller blocked from opening modal.
    monkeypatch.setattr(launcher_view_module, "authorize_caller_interaction", AsyncMock(return_value=False))
    denied_ix = make_view_interaction(guild_id=1, user_id=999)
    await weekly_view.open_button.callback(denied_ix)
    denied_ix.response.send_modal.assert_not_awaited()

    # Caller opens WeeklyAvailabilityModal with 0 DB calls.
    monkeypatch.setattr(launcher_view_module, "authorize_caller_interaction", AsyncMock(return_value=True))
    open_ix = make_view_interaction(guild_id=1, user_id=100)
    await weekly_view.open_button.callback(open_ix)
    opened_modal = open_ix.response.send_modal.await_args.args[0]
    assert isinstance(opened_modal, WeeklyAvailabilityModal)
    assert opened_modal.author_id == 100
    assert opened_modal.embed_color == 0x112233
    assert opened_modal.on_success == weekly_view.handle_schedule_saved

    # Saving schedule disables/stops launcher, edits original launcher interaction, and forwards to on_saved.
    confirm_ix = make_view_interaction(guild_id=1, user_id=100)
    changed_result = SaveAvailabilityResult(
        availability=UserAvailabilitySnapshot(user_id=100),
        timezone_info=state.timezone_info,
        weekly_windows=state.weekly_windows,
        active_overrides=state.active_overrides,
        total_weekly_minutes=state.total_weekly_minutes,
        changed=True,
    )
    await weekly_view.handle_schedule_saved(confirm_ix, changed_result)
    assert weekly_view.open_button.disabled is True
    assert weekly_view.cancel_button.disabled is True
    assert weekly_view.is_finished() is True
    assert "Availability Updated" in _collect_text(weekly_view.container)
    assert_non_pinging_view_edit(parent_ix.edit_original_response, weekly_view)
    on_saved.assert_awaited_once_with(confirm_ix, changed_result)

    # No-op save renders "No Changes Made" and still invokes on_saved.
    noop_parent_ix = make_view_interaction(guild_id=1, user_id=100)
    noop_on_saved = AsyncMock()
    special_view = AvailabilityEditLauncherView(
        view_ctx=ViewContext(author_id=100),
        kind="special",
        state=state,
        is_ephemeral=True,
        interaction=noop_parent_ix,
        on_saved=noop_on_saved,
    )
    assert special_view.open_button.label == "Edit Special Hours"
    assert "## Edit Special Hours" in _collect_text(special_view.container)

    special_open_ix = make_view_interaction(guild_id=1, user_id=100)
    await special_view.open_button.callback(special_open_ix)
    assert isinstance(special_open_ix.response.send_modal.await_args.args[0], SpecialAvailabilityModal)

    unchanged_result = SaveAvailabilityResult(
        availability=UserAvailabilitySnapshot(user_id=100),
        timezone_info=state.timezone_info,
        weekly_windows=state.weekly_windows,
        active_overrides=state.active_overrides,
        total_weekly_minutes=state.total_weekly_minutes,
        changed=False,
    )
    await special_view.handle_schedule_saved(confirm_ix, unchanged_result)
    assert "No Changes Made" in _collect_text(special_view.container)
    assert_non_pinging_view_edit(noop_parent_ix.edit_original_response, special_view)
    noop_on_saved.assert_awaited_once_with(confirm_ix, unchanged_result)

    # Cancel disables/stops launcher and edits via edit_view_from_interaction.
    no_tz_state = _make_user_state(with_data=False, with_tz=False)
    cancel_view = AvailabilityEditLauncherView(
        view_ctx=ViewContext(author_id=100),
        kind="weekly",
        state=no_tz_state,
    )
    assert "Times in" not in _collect_text(cancel_view.container)
    cancel_ix = make_view_interaction(guild_id=1, user_id=100)
    await cancel_view.cancel_button.callback(cancel_ix)
    assert cancel_view.open_button.disabled is True
    assert cancel_view.cancel_button.disabled is True
    assert cancel_view.is_finished() is True
    assert "Edit Cancelled" in _collect_text(cancel_view.container)
    assert_non_pinging_view_edit(cancel_ix.response.edit_message, cancel_view)

    # Timeout disables controls and edits ephemeral interaction.
    timeout_ix = make_view_interaction(guild_id=1, user_id=100)
    timeout_view = AvailabilityEditLauncherView(
        view_ctx=ViewContext(author_id=100),
        kind="special",
        state=state,
        is_ephemeral=True,
        interaction=timeout_ix,
    )
    await timeout_view.on_timeout()
    assert timeout_view.open_button.disabled is True
    assert timeout_view.cancel_button.disabled is True
    assert "Edit Timed Out" in _collect_text(timeout_view.container)
    assert_non_pinging_view_edit(timeout_ix.edit_original_response, timeout_view)
