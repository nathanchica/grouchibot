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
from services.availability.errors import AvailabilityError
from services.availability.types import (
    AvailabilityClearScope,
    AvailabilityOverrideMode,
    EffectiveAvailabilityView,
    LocalAvailabilityWindow,
    ProjectedDisplayDay,
    ProjectedDisplayWindow,
    SaveAvailabilityResult,
    SpecialOverrideDateFeedback,
    UpdateSpecialOverrideModesResult,
    UpsertSpecialAvailabilityResult,
    UserAvailabilityState,
)
from services.errors import DatabaseUnavailableError
from utils.constants import GENERIC_ERROR
from utils.timezone import get_timezone_info
from views.availability import availability_view as avail_view_module
from views.availability import clear_view as clear_view_module
from views.availability import special_feedback_view as feedback_view_module
from views.availability.availability_view import AvailabilityView
from views.availability.clear_view import AvailabilityClearConfirmView
from views.availability.modals import SpecialAvailabilityModal, WeeklyAvailabilityModal
from views.availability.special_feedback_view import SpecialOverrideFeedbackView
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
    response = SimpleNamespace(
        is_done=MagicMock(return_value=False),
        defer=AsyncMock(),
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
    forced_utc: bool = True,
    display_iana: str = "UTC",
    viewer_has_timezone: bool = False,
    with_further_special: bool = False,
) -> EffectiveAvailabilityView:
    now = datetime(2026, 12, 10, 18, 0, tzinfo=UTC)
    tz_info = get_timezone_info(iana=display_iana, now=now)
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
        updated_at=now if target_has_availability else None,
        display_timezone=tz_info,
        viewer_has_timezone=viewer_has_timezone,
        effective_days=days if target_has_availability else (),
        further_special_days=further,
        forced_utc=forced_utc,
    )


def _make_user_state(*, with_data: bool = True, with_tz: bool = True) -> UserAvailabilityState:
    now = datetime(2026, 12, 10, 18, 0, tzinfo=UTC)
    tz_info = get_timezone_info(iana="America/Los_Angeles", now=now) if with_tz else None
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
    monkeypatch.setattr(avail_view_module, "authorize_guild_user_interaction", AsyncMock(return_value=True))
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
        use_cache=False,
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

    # Populated self view enables Clear and wires all three actions.
    parent_ix = _make_interaction(guild_id=1, user_id=100)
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
    load_state_mock = AsyncMock(return_value=_make_user_state(with_data=True, with_tz=True))
    monkeypatch.setattr(avail_view_module, "load_user_availability", load_state_mock)

    # Edit Weekly & Edit Special open pre-filled modals with matching embed color.
    weekly_ix = _make_interaction(guild_id=1, user_id=100)
    await self_view.edit_weekly_button.callback(weekly_ix)  # type: ignore[arg-type]
    opened_weekly = weekly_ix.response.send_modal.await_args.args[0]
    assert isinstance(opened_weekly, WeeklyAvailabilityModal)
    assert opened_weekly.author_id == 100
    assert opened_weekly.embed_color == self_view.embed_color

    special_ix = _make_interaction(guild_id=1, user_id=100)
    await self_view.edit_special_button.callback(special_ix)  # type: ignore[arg-type]
    opened_special = special_ix.response.send_modal.await_args.args[0]
    assert isinstance(opened_special, SpecialAvailabilityModal)
    assert opened_special.embed_color == self_view.embed_color

    # If user cleared timezone externally before clicking edit, send TIMEZONE_REQUIRED notice.
    load_state_mock.return_value = _make_user_state(with_data=False, with_tz=False)
    no_tz_ix = _make_interaction(guild_id=1, user_id=100)
    await self_view.edit_weekly_button.callback(no_tz_ix)  # type: ignore[arg-type]
    no_tz_ix.response.send_modal.assert_not_awaited()
    assert "/settings timezone" in no_tz_ix.response.send_message.await_args.args[0]

    # handle_schedule_saved reloads fresh view and updates parent card rather than the confirm interaction.
    now = datetime(2026, 12, 10, 18, 0, tzinfo=UTC)
    tz_info = get_timezone_info(iana="America/Los_Angeles", now=now)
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
    assert "Updated your availability." in _collect_text(self_view.container)
    confirm_ix.response.edit_message.assert_not_awaited()
    _assert_non_pinging_view_edit(parent_ix.edit_original_response, self_view)
    parent_ix.edit_original_response.reset_mock()

    # Clear button opens AvailabilityClearConfirmView and handle_availability_cleared updates parent.
    load_state_mock.return_value = _make_user_state(with_data=True, with_tz=True)
    clear_click_ix = _make_interaction(guild_id=1, user_id=100)
    await self_view.clear_button.callback(clear_click_ix)  # type: ignore[arg-type]
    confirm_card = clear_click_ix.response.send_message.await_args.kwargs["view"]
    assert isinstance(confirm_card, AvailabilityClearConfirmView)
    assert confirm_card.interaction is clear_click_ix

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


async def test_special_override_feedback_view_toggle_readonly_and_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 12, 10, 18, 0, tzinfo=UTC)
    tz_info = get_timezone_info(iana="America/Los_Angeles", now=now)

    day_off_ov = AvailabilityOverride(date(2026, 12, 25), AvailabilityOverrideMode.REPLACE, ())
    day_off_result = UpsertSpecialAvailabilityResult(
        availability=UserAvailabilitySnapshot(user_id=100, overrides=(day_off_ov,)),
        timezone_info=tz_info,
        affected_overrides=(day_off_ov,),
        date_feedback=(
            SpecialOverrideDateFeedback(
                override=day_off_ov,
                effective_ranges=(),
                already_covered_by_weekly=False,
            ),
        ),
        changed=True,
    )
    readonly_view = SpecialOverrideFeedbackView(
        view_ctx=ViewContext(author_id=100),
        result=day_off_result,
    )
    assert readonly_view.timeout is None
    assert _collect_buttons(readonly_view.container) == []

    # Toggleable redundant ADD override highlights primary Switch to Replace button.
    add_ov = AvailabilityOverride(
        date(2026, 12, 18),
        AvailabilityOverrideMode.ADD,
        (OverrideAvailabilityWindow(1080, 1200),),
    )
    upsert_result = UpsertSpecialAvailabilityResult(
        availability=UserAvailabilitySnapshot(user_id=100, overrides=(add_ov,)),
        timezone_info=tz_info,
        affected_overrides=(add_ov,),
        date_feedback=(
            SpecialOverrideDateFeedback(
                override=add_ov,
                effective_ranges=((1080, 1380),),
                already_covered_by_weekly=True,
            ),
        ),
        changed=True,
    )
    parent_ix = _make_interaction(guild_id=1, user_id=100)
    view = SpecialOverrideFeedbackView(
        view_ctx=ViewContext(author_id=100),
        result=upsert_result,
        interaction=parent_ix,
    )
    assert view.toggle_button is not None
    assert view.toggle_button.label == "Switch to Replace"
    assert view.toggle_button.style is discord.ButtonStyle.primary

    monkeypatch.setattr(feedback_view_module, "authorize_caller_interaction", AsyncMock(return_value=True))
    replace_ov = AvailabilityOverride(
        date(2026, 12, 18),
        AvailabilityOverrideMode.REPLACE,
        (OverrideAvailabilityWindow(1080, 1200),),
    )
    toggled_result = UpdateSpecialOverrideModesResult(
        availability=UserAvailabilitySnapshot(user_id=100, overrides=(replace_ov,)),
        timezone_info=tz_info,
        updated_overrides=(replace_ov,),
        date_feedback=(
            SpecialOverrideDateFeedback(
                override=replace_ov,
                effective_ranges=((1080, 1200),),
                already_covered_by_weekly=False,
            ),
        ),
        missing_dates=(date(2026, 12, 19),),
        changed=True,
    )
    toggle_mock = AsyncMock(return_value=toggled_result)
    monkeypatch.setattr(feedback_view_module, "update_special_override_modes", toggle_mock)

    click_ix = _make_interaction(guild_id=1, user_id=100)
    await view.toggle_button.callback(click_ix)  # type: ignore[arg-type]
    toggle_mock.assert_awaited_once()
    assert view.toggle_button.label == "Switch to Add"
    assert view.toggle_button.style is discord.ButtonStyle.secondary
    assert "Skipped Dec 19" in _collect_text(view.container)
    _assert_non_pinging_view_edit(click_ix.response.edit_message, view)

    # Transient DB error leaves toggle enabled.
    toggle_mock.side_effect = DatabaseUnavailableError("db down")
    db_ix = _make_interaction(guild_id=1, user_id=100)
    await view.toggle_button.callback(db_ix)  # type: ignore[arg-type]
    assert view.toggle_button.disabled is False
    db_ix.response.send_message.assert_awaited_once_with(GENERIC_ERROR, ephemeral=True)

    # Terminal OVERRIDE_NOT_FOUND disables and stops view cleanly.
    toggle_mock.side_effect = AvailabilityError.override_not_found(missing_dates=(date(2026, 12, 18),))
    missing_ix = _make_interaction(guild_id=1, user_id=100)
    await view.toggle_button.callback(missing_ix)  # type: ignore[arg-type]
    assert view.toggle_button.disabled is True
    assert view.is_finished() is True
    assert "Could not find active special hours for Dec 18, 2026." in _collect_text(view.container)
    _assert_non_pinging_view_edit(missing_ix.response.edit_message, view)

    # Timeout disables button and edits original response.
    view_timeout = SpecialOverrideFeedbackView(
        view_ctx=ViewContext(author_id=100),
        result=upsert_result,
        interaction=parent_ix,
    )
    await view_timeout.on_timeout()
    assert view_timeout.toggle_button is not None
    assert view_timeout.toggle_button.disabled is True
    _assert_non_pinging_view_edit(parent_ix.edit_original_response, view_timeout)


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
    monkeypatch.setattr(clear_view_module, "authorize_caller_interaction", AsyncMock(return_value=False))
    denied_ix = _make_interaction(guild_id=1, user_id=999)
    await view.confirm_button.callback(denied_ix)  # type: ignore[arg-type]
    assert view.confirm_button.disabled is False

    # DB error keeps controls active.
    monkeypatch.setattr(clear_view_module, "authorize_caller_interaction", AsyncMock(return_value=True))
    clear_mock = AsyncMock(side_effect=DatabaseUnavailableError("db down"))
    monkeypatch.setattr(clear_view_module, "clear_user_availability", clear_mock)
    db_ix = _make_interaction(guild_id=1, user_id=100)
    await view.confirm_button.callback(db_ix)  # type: ignore[arg-type]
    db_ix.response.send_message.assert_awaited_once_with(GENERIC_ERROR, ephemeral=True)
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
    _assert_non_pinging_view_edit(ok_ix.response.edit_message, view)
    on_confirmed.assert_awaited_once_with(ok_ix, result)

    # Cancel button stops view without calling service.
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
