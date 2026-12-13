from datetime import UTC, date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from data.availability.types import (
    AvailabilityOverride,
    ClearUserAvailabilityResult,
    OverrideAvailabilityWindow,
    UserAvailabilitySnapshot,
)
from services.availability.types import (
    AvailabilityClearScope,
    AvailabilityOverrideMode,
    EffectiveAvailabilityView,
    LocalAvailabilityWindow,
    ProjectedDisplayDay,
    ProjectedDisplayWindow,
    SaveAvailabilityResult,
    UserAvailabilityState,
)
from services.errors import DatabaseUnavailableError
from utils.constants import GENERIC_ERROR
from utils.interactions import DeferredNoticeMode
from utils.timezone import get_timezone_info
from views.availability import availability_view as avail_view_module
from views.availability import clear_view as clear_view_module
from views.availability import launcher_view as launcher_view_module
from views.availability.availability_view import AvailabilityView
from views.availability.clear_view import AvailabilityClearConfirmView
from views.availability.launcher_view import AvailabilityEditLauncherView
from views.availability.modals import SpecialAvailabilityModal, WeeklyAvailabilityModal
from views.common import ViewContext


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


def _make_interaction(
    *,
    guild_id: int = 1,
    user_id: int = 100,
    message: object | None = None,
) -> SimpleNamespace:
    guild = SimpleNamespace(id=guild_id)
    user = SimpleNamespace(
        id=user_id,
        display_name=f"User{user_id}",
        display_avatar=SimpleNamespace(url=f"https://cdn.example/{user_id}.png"),
    )
    is_done = MagicMock(return_value=False)

    async def _defer(*_args: object, **_kwargs: object) -> None:
        is_done.return_value = True

    response = SimpleNamespace(
        is_done=is_done,
        defer=AsyncMock(side_effect=_defer),
        send_message=AsyncMock(),
        edit_message=AsyncMock(),
        send_modal=AsyncMock(),
    )
    followup = SimpleNamespace(send=AsyncMock())
    return SimpleNamespace(
        guild=guild,
        guild_id=guild_id,
        user=user,
        client=SimpleNamespace(),
        message=message,
        response=response,
        followup=followup,
        edit_original_response=AsyncMock(),
    )


async def _defer_auth_ok(
    *,
    interaction: object,
    deferred_mode: DeferredNoticeMode = DeferredNoticeMode.MESSAGE_UPDATE,
    **_kwargs: object,
) -> bool:
    if deferred_mode is DeferredNoticeMode.EPHEMERAL_THINKING:
        await interaction.response.defer(ephemeral=True, thinking=True)  # type: ignore[attr-defined]
    elif deferred_mode is DeferredNoticeMode.PUBLIC_THINKING:
        await interaction.response.defer(thinking=True)  # type: ignore[attr-defined]
    elif deferred_mode is DeferredNoticeMode.MESSAGE_UPDATE:
        await interaction.response.defer()  # type: ignore[attr-defined]
    return True


def _assert_non_pinging_view_edit(mock_edit: AsyncMock, expected_view: object) -> None:
    mock_edit.assert_awaited_once()
    kwargs = mock_edit.await_args.kwargs
    assert kwargs["view"] is expected_view
    assert kwargs["allowed_mentions"].to_dict() == {"parse": []}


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
        effective_days=days if (target_has_availability and not target_is_paused) else (),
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

    target_user = SimpleNamespace(
        id=222,
        display_name="Bob",
        display_avatar=SimpleNamespace(url="https://cdn.example/bob.png"),
    )
    public_view = AvailabilityView(
        view_ctx=ViewContext(author_id=100, embed_color=0x123456),
        effective_view=_make_effective_view(forced_utc=True, with_further_special=True),
        target_user=target_user,  # type: ignore[arg-type]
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
        AsyncMock(side_effect=_defer_auth_ok),
    )
    localized_eff = _make_effective_view(
        forced_utc=False,
        display_iana="America/New_York",
        viewer_has_timezone=True,
    )
    load_mock = AsyncMock(return_value=localized_eff)
    monkeypatch.setattr(avail_view_module, "load_availability_view", load_mock)

    public_msg = SimpleNamespace(id=777, edit=AsyncMock())
    viewer_ix = _make_interaction(guild_id=1, user_id=999, message=public_msg)
    await public_view.timezone_button.callback(viewer_ix)  # type: ignore[arg-type]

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

    # If target paused availability before the viewer clicked View in My Timezone, show paused notice.
    load_mock.return_value = _make_effective_view(
        target_has_availability=True,
        target_is_paused=True,
        forced_utc=False,
        display_iana="America/New_York",
        viewer_has_timezone=True,
    )
    paused_ix = _make_interaction(guild_id=1, user_id=999, message=public_msg)
    await public_view.timezone_button.callback(paused_ix)  # type: ignore[arg-type]
    paused_kwargs = paused_ix.edit_original_response.await_args.kwargs
    assert paused_kwargs["content"] == "<@222> has paused their availabilities."
    assert "view" not in paused_kwargs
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
    cleared_ix = _make_interaction(guild_id=1, user_id=999, message=public_msg)
    await public_view.timezone_button.callback(cleared_ix)  # type: ignore[arg-type]
    cleared_kwargs = cleared_ix.edit_original_response.await_args.kwargs
    assert cleared_kwargs["content"] == "<@222> hasn't set their availability yet."
    assert "view" not in cleared_kwargs
    allowed = cleared_kwargs["allowed_mentions"]
    assert isinstance(allowed, discord.AllowedMentions)
    assert not allowed.everyone and not allowed.users and not allowed.roles

    # Errors while loading localized view edit the deferred ephemeral response safely.
    load_mock.side_effect = DatabaseUnavailableError("db down")
    err_ix = _make_interaction(guild_id=1, user_id=999)
    await public_view.timezone_button.callback(err_ix)  # type: ignore[arg-type]
    err_ix.edit_original_response.assert_awaited_once()
    assert err_ix.edit_original_response.await_args.kwargs["content"] == GENERIC_ERROR

    # AvailabilityView with target_is_paused=True renders paused body without footer or timezone button.
    paused_public_view = AvailabilityView(
        view_ctx=ViewContext(author_id=100),
        effective_view=_make_effective_view(target_has_availability=True, target_is_paused=True, forced_utc=True),
    )
    assert paused_public_view.timeout is None
    assert _collect_buttons(paused_public_view.container) == []
    paused_rendered = _collect_text(paused_public_view.container)
    assert "<@222> has paused their availabilities." in paused_rendered
    assert "Times shown in" not in paused_rendered

    # Timeout disables the button and edits the public message.
    await public_view.on_timeout()
    assert public_view.timezone_button.disabled is True
    _assert_non_pinging_view_edit(public_msg.edit, public_view)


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

    # Empty self view with timezone set has Edit Weekly/Special enabled and Clear disabled.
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
    assert empty_self.edit_weekly_button.disabled is False
    assert empty_self.edit_special_button.disabled is False
    assert empty_self.clear_button.disabled is True

    # Populated self view with owner_state enables Clear and opens modals with 0 DB calls.
    parent_ix = _make_interaction(guild_id=1, user_id=100)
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
    denied_ix = _make_interaction(guild_id=1, user_id=999)
    await self_view.edit_weekly_button.callback(denied_ix)  # type: ignore[arg-type]
    denied_ix.response.send_modal.assert_not_awaited()

    monkeypatch.setattr(avail_view_module, "authorize_caller_interaction", AsyncMock(return_value=True))
    load_state_mock = AsyncMock(return_value=preloaded_state)
    monkeypatch.setattr(avail_view_module, "load_user_availability", load_state_mock)

    # Fast path: Edit Weekly & Edit Special open pre-filled modals directly without calling load_user_availability.
    weekly_ix = _make_interaction(guild_id=1, user_id=100)
    await self_view.edit_weekly_button.callback(weekly_ix)  # type: ignore[arg-type]
    load_state_mock.assert_not_awaited()
    opened_weekly = weekly_ix.response.send_modal.await_args.args[0]
    assert isinstance(opened_weekly, WeeklyAvailabilityModal)
    assert opened_weekly.author_id == 100
    assert opened_weekly.embed_color == self_view.embed_color
    assert opened_weekly.on_success == self_view.handle_schedule_saved

    special_ix = _make_interaction(guild_id=1, user_id=100)
    await self_view.edit_special_button.callback(special_ix)  # type: ignore[arg-type]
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
    no_tz_ix = _make_interaction(guild_id=1, user_id=100)
    await no_tz_state_view.edit_weekly_button.callback(no_tz_ix)  # type: ignore[arg-type]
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
    fallback_denied_ix = _make_interaction(guild_id=1, user_id=999)
    await fallback_view.edit_weekly_button.callback(fallback_denied_ix)  # type: ignore[arg-type]
    load_state_mock.assert_not_awaited()

    monkeypatch.setattr(
        avail_view_module,
        "defer_and_authorize_caller_interaction",
        AsyncMock(side_effect=_defer_auth_ok),
    )
    fallback_ix = _make_interaction(guild_id=1, user_id=100)
    await fallback_view.edit_weekly_button.callback(fallback_ix)  # type: ignore[arg-type]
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
    fallback_no_tz_ix = _make_interaction(guild_id=1, user_id=100)
    await fallback_view.edit_special_button.callback(fallback_no_tz_ix)  # type: ignore[arg-type]
    fallback_no_tz_ix.response.send_modal.assert_not_awaited()
    assert "/settings timezone" in fallback_no_tz_ix.edit_original_response.await_args.kwargs["content"]

    load_state_mock.side_effect = DatabaseUnavailableError("db down")
    fallback_err_ix = _make_interaction(guild_id=1, user_id=100)
    await fallback_view.edit_weekly_button.callback(fallback_err_ix)  # type: ignore[arg-type]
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
    confirm_ix = _make_interaction(guild_id=1, user_id=100)
    save_res = SaveAvailabilityResult(
        availability=UserAvailabilitySnapshot(user_id=100),
        timezone_info=tz_info,
        weekly_windows=(LocalAvailabilityWindow(0, 1080, 1380),),
        active_overrides=(),
        total_weekly_minutes=300,
        changed=True,
    )
    await self_view.handle_schedule_saved(confirm_ix, save_res)  # type: ignore[arg-type]
    load_eff_mock.assert_awaited_once_with(
        target_user=100,
        viewer_user=confirm_ix.user,
        force_utc=False,
        days=7,
        use_cache=True,
    )
    assert "Updated your availability." in _collect_text(self_view.container)
    confirm_ix.response.edit_message.assert_not_awaited()
    _assert_non_pinging_view_edit(parent_ix.edit_original_response, self_view)
    parent_ix.edit_original_response.reset_mock()

    # Clear button opens AvailabilityClearConfirmView and handle_availability_cleared updates parent.
    monkeypatch.setattr(
        avail_view_module,
        "defer_and_authorize_caller_interaction",
        AsyncMock(side_effect=_defer_auth_ok),
    )
    load_state_mock.return_value = _make_user_state(with_data=True, with_tz=True)
    clear_click_ix = _make_interaction(guild_id=1, user_id=100)
    await self_view.clear_button.callback(clear_click_ix)  # type: ignore[arg-type]
    load_state_mock.assert_awaited_with(user=clear_click_ix.user, use_cache=True)
    clear_click_ix.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
    confirm_card = clear_click_ix.edit_original_response.await_args.kwargs["view"]
    assert isinstance(confirm_card, AvailabilityClearConfirmView)
    assert confirm_card.interaction is clear_click_ix

    # If user cleared elsewhere before clicking Clear, parent card still refreshes and deferred ephemeral shows notice.
    load_state_mock.return_value = _make_user_state(with_data=False, with_tz=True)
    load_eff_mock.side_effect = DatabaseUnavailableError("parent refresh failed")
    empty_clear_ix = _make_interaction(guild_id=1, user_id=100)
    await self_view.clear_button.callback(empty_clear_ix)  # type: ignore[arg-type]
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
    await self_view.handle_availability_cleared(clear_click_ix, clear_res)  # type: ignore[arg-type]
    assert self_view.clear_button.disabled is True
    assert "Cleared all your saved availability." in _collect_text(self_view.container)
    _assert_non_pinging_view_edit(parent_ix.edit_original_response, self_view)


async def test_availability_clear_confirm_view_lifecycle(monkeypatch: pytest.MonkeyPatch) -> None:
    state = _make_user_state(with_data=True, with_tz=True)
    parent_ix = _make_interaction(guild_id=1, user_id=100)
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
    denied_ix = _make_interaction(guild_id=1, user_id=999)
    await view.confirm_button.callback(denied_ix)  # type: ignore[arg-type]
    assert view.confirm_button.disabled is False

    # DB error keeps controls active.
    monkeypatch.setattr(
        clear_view_module, "defer_and_authorize_caller_interaction", AsyncMock(side_effect=_defer_auth_ok)
    )
    clear_mock = AsyncMock(side_effect=DatabaseUnavailableError("db down"))
    monkeypatch.setattr(clear_view_module, "clear_user_availability", clear_mock)
    db_ix = _make_interaction(guild_id=1, user_id=100)
    await view.confirm_button.callback(db_ix)  # type: ignore[arg-type]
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
    ok_ix = _make_interaction(guild_id=1, user_id=100)
    await view.confirm_button.callback(ok_ix)  # type: ignore[arg-type]
    assert view.confirm_button.disabled is True
    assert view.cancel_button.disabled is True
    assert view.is_finished() is True
    assert "Availability Cleared" in _collect_text(view.container)
    _assert_non_pinging_view_edit(ok_ix.edit_original_response, view)
    on_confirmed.assert_awaited_once_with(ok_ix, result)

    # Cancel button stops view without calling service.
    monkeypatch.setattr(clear_view_module, "authorize_caller_interaction", AsyncMock(return_value=True))
    cancel_view = AvailabilityClearConfirmView(
        view_ctx=ViewContext(author_id=100),
        scope=AvailabilityClearScope.SPECIAL,
        state=state,
    )
    cancel_ix = _make_interaction(guild_id=1, user_id=100)
    await cancel_view.cancel_button.callback(cancel_ix)  # type: ignore[arg-type]
    assert cancel_view.confirm_button.disabled is True
    assert cancel_view.cancel_button.disabled is True
    assert "Clear Cancelled" in _collect_text(cancel_view.container)

    # Timeout disables controls and edits ephemeral interaction.
    timeout_ix = _make_interaction(guild_id=1, user_id=100)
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
    _assert_non_pinging_view_edit(timeout_ix.edit_original_response, timeout_view)


async def test_availability_edit_launcher_view_lifecycle(monkeypatch: pytest.MonkeyPatch) -> None:
    state = _make_user_state(with_data=True, with_tz=True)
    assert state.timezone_info is not None

    with pytest.raises(ValueError, match="Unsupported availability launcher kind"):
        AvailabilityEditLauncherView(
            view_ctx=ViewContext(author_id=100),
            kind="bogus",  # type: ignore[arg-type]
            state=state,
        )

    parent_ix = _make_interaction(guild_id=1, user_id=100)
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
    denied_ix = _make_interaction(guild_id=1, user_id=999)
    await weekly_view.open_button.callback(denied_ix)  # type: ignore[arg-type]
    denied_ix.response.send_modal.assert_not_awaited()

    # Caller opens WeeklyAvailabilityModal with 0 DB calls.
    monkeypatch.setattr(launcher_view_module, "authorize_caller_interaction", AsyncMock(return_value=True))
    open_ix = _make_interaction(guild_id=1, user_id=100)
    await weekly_view.open_button.callback(open_ix)  # type: ignore[arg-type]
    opened_modal = open_ix.response.send_modal.await_args.args[0]
    assert isinstance(opened_modal, WeeklyAvailabilityModal)
    assert opened_modal.author_id == 100
    assert opened_modal.embed_color == 0x112233
    assert opened_modal.on_success == weekly_view.handle_schedule_saved

    # Saving schedule disables/stops launcher, edits original launcher interaction, and forwards to on_saved.
    confirm_ix = _make_interaction(guild_id=1, user_id=100)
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
    _assert_non_pinging_view_edit(parent_ix.edit_original_response, weekly_view)
    on_saved.assert_awaited_once_with(confirm_ix, changed_result)

    # No-op save renders "No Changes Made" and still invokes on_saved.
    noop_parent_ix = _make_interaction(guild_id=1, user_id=100)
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

    special_open_ix = _make_interaction(guild_id=1, user_id=100)
    await special_view.open_button.callback(special_open_ix)  # type: ignore[arg-type]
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
    _assert_non_pinging_view_edit(noop_parent_ix.edit_original_response, special_view)
    noop_on_saved.assert_awaited_once_with(confirm_ix, unchanged_result)

    # Cancel disables/stops launcher and edits via edit_view_from_interaction.
    no_tz_state = _make_user_state(with_data=False, with_tz=False)
    cancel_view = AvailabilityEditLauncherView(
        view_ctx=ViewContext(author_id=100),
        kind="weekly",
        state=no_tz_state,
    )
    assert "Times in" not in _collect_text(cancel_view.container)
    cancel_ix = _make_interaction(guild_id=1, user_id=100)
    await cancel_view.cancel_button.callback(cancel_ix)  # type: ignore[arg-type]
    assert cancel_view.open_button.disabled is True
    assert cancel_view.cancel_button.disabled is True
    assert cancel_view.is_finished() is True
    assert "Edit Cancelled" in _collect_text(cancel_view.container)
    _assert_non_pinging_view_edit(cancel_ix.response.edit_message, cancel_view)

    # Timeout disables controls and edits ephemeral interaction.
    timeout_ix = _make_interaction(guild_id=1, user_id=100)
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
    _assert_non_pinging_view_edit(timeout_ix.edit_original_response, timeout_view)
