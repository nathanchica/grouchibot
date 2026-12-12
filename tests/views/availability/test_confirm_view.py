from datetime import UTC, date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

import views.availability.confirm_view as confirm_module
from data.availability.types import (
    AvailabilityOverride,
    OverrideAvailabilityWindow,
    UserAvailabilitySnapshot,
)
from services.availability.errors import AvailabilityError
from services.availability.types import (
    AvailabilityOverrideMode,
    LocalAvailabilityWindow,
    PreparedSpecialAvailability,
    PreparedWeeklyAvailability,
    SaveAvailabilityResult,
)
from services.context import GuildContext
from services.errors import DatabaseUnavailableError
from utils.constants import GENERIC_ERROR
from views.availability.confirm_view import AvailabilityEditConfirmView
from views.availability.formatting import (
    AVAILABILITY_CONFIRM_TIMEOUT_SECONDS,
    AVAILABILITY_EMBED_COLOR,
    format_availability_display_update_failed_message,
    format_availability_edit_cancelled_message,
    format_availability_edit_confirm_prompt,
    format_availability_edit_confirmed_message,
    format_availability_edit_timeout_message,
    format_availability_error_message,
)
from views.common import CALLER_ONLY_USER_CONTROL_ERROR, ViewContext


def _collect_text(item: object) -> str:
    if isinstance(item, discord.ui.TextDisplay):
        return item.content
    parts = [_collect_text(child) for child in getattr(item, "children", ())]
    return "\n".join(part for part in parts if part)


def _collect_buttons(item: object) -> list[discord.ui.Button]:
    if isinstance(item, discord.ui.Button):
        return [item]
    buttons: list[discord.ui.Button] = []
    for child in getattr(item, "children", ()):
        buttons.extend(_collect_buttons(child))
    return buttons


def _make_interaction(
    *,
    guild_id: int = 111,
    user_id: int = 222,
    message: object | None = None,
    response_done: bool = False,
) -> MagicMock:
    interaction = MagicMock(spec=discord.Interaction)
    guild = MagicMock(spec=discord.Guild)
    guild.id = guild_id
    interaction.guild = guild
    interaction.guild_id = guild_id

    user = MagicMock(spec=discord.Member)
    user.id = user_id
    interaction.user = user
    interaction.client = MagicMock(spec=discord.Client)
    interaction.message = message

    interaction.response = MagicMock()
    is_done = MagicMock(return_value=response_done)

    async def _defer(*_args: object, **_kwargs: object) -> None:
        is_done.return_value = True

    interaction.response.is_done = is_done
    interaction.response.defer = AsyncMock(side_effect=_defer)
    interaction.response.edit_message = AsyncMock()
    interaction.response.send_message = AsyncMock()
    interaction.edit_original_response = AsyncMock()
    interaction.followup = MagicMock()
    interaction.followup.send = AsyncMock()
    return interaction


async def _defer_auth_ok(*, interaction: object, **_kwargs: object) -> bool:
    await interaction.response.defer()  # type: ignore[attr-defined]
    return True


def _assert_non_pinging_view_edit(mock_edit: AsyncMock, expected_view: object) -> None:
    kwargs = mock_edit.await_args.kwargs
    assert kwargs["view"] is expected_view
    allowed = kwargs["allowed_mentions"]
    assert isinstance(allowed, discord.AllowedMentions)
    assert not allowed.everyone
    assert not allowed.users
    assert not allowed.roles


def _make_prepared_weekly(*, empty: bool = False) -> PreparedWeeklyAvailability:
    from utils.timezone import get_timezone_info

    tz = get_timezone_info(iana="America/Los_Angeles", curr_time=datetime(2026, 12, 10, 18, 0, tzinfo=UTC))
    windows = () if empty else (LocalAvailabilityWindow(0, 1080, 1380), LocalAvailabilityWindow(1, 1080, 1380))
    return PreparedWeeklyAvailability(
        timezone_info=tz,
        weekly_windows=windows,
        total_weekly_minutes=sum(w.duration_minutes for w in windows),
    )


def _make_prepared_special(*, empty: bool = False) -> PreparedSpecialAvailability:
    from utils.timezone import get_timezone_info

    tz = get_timezone_info(iana="America/Los_Angeles", curr_time=datetime(2026, 12, 10, 18, 0, tzinfo=UTC))
    overrides = (
        ()
        if empty
        else (
            AvailabilityOverride(
                date(2026, 12, 18),
                AvailabilityOverrideMode.ADD,
                (OverrideAvailabilityWindow(1080, 1200),),
            ),
            AvailabilityOverride(date(2026, 12, 24), AvailabilityOverrideMode.REPLACE, ()),
        )
    )
    return PreparedSpecialAvailability(
        timezone_info=tz,
        overrides=overrides,
    )


def test_confirm_view_initial_renders_weekly_and_special() -> None:
    # Weekly populated
    weekly_prep = _make_prepared_weekly(empty=False)
    weekly_view = AvailabilityEditConfirmView(
        view_ctx=ViewContext(author_id=222, embed_color=0xABCDEF),
        prepared=weekly_prep,
    )
    assert weekly_view.timeout == AVAILABILITY_CONFIRM_TIMEOUT_SECONDS
    assert weekly_view.embed_color == 0xABCDEF
    assert weekly_view.container.accent_color == 0xABCDEF
    assert [(b.label, b.style, b.disabled) for b in _collect_buttons(weekly_view.container)] == [
        ("Confirm", discord.ButtonStyle.success, False),
        ("Cancel", discord.ButtonStyle.secondary, False),
    ]
    weekly_text = _collect_text(weekly_view.container)
    assert "## Confirm Weekly Availability" in weekly_text
    assert "Times in `America/Los_Angeles` (`UTC-08:00`)" in weekly_text
    assert "/week" not in weekly_text
    assert "- **Mon-Tue:** 6:00 PM - 11:00 PM" in weekly_text
    assert format_availability_edit_confirm_prompt(prepared=weekly_prep) in weekly_text
    assert "previous" not in weekly_text.lower()
    assert weekly_view.content_length() < 4000

    # Weekly empty (clear)
    weekly_empty = _make_prepared_weekly(empty=True)
    weekly_empty_view = AvailabilityEditConfirmView(
        view_ctx=ViewContext(author_id=222),
        prepared=weekly_empty,
    )
    assert weekly_empty_view.embed_color == AVAILABILITY_EMBED_COLOR
    assert "clear your weekly availability" in _collect_text(weekly_empty_view.container)
    assert weekly_empty_view.content_length() < 4000

    # Special populated & empty
    special_prep = _make_prepared_special(empty=False)
    special_view = AvailabilityEditConfirmView(
        view_ctx=ViewContext(author_id=222),
        prepared=special_prep,
    )
    special_text = _collect_text(special_view.container)
    assert "## Confirm Special Hours" in special_text
    assert "- **Dec 18** (Add): 6:00 PM - 8:00 PM" in special_text
    assert "- **Dec 24** (Day off)" in special_text
    assert format_availability_edit_confirm_prompt(prepared=special_prep) in special_text
    assert "previous" not in special_text.lower()
    assert special_view.content_length() < 4000

    special_empty = _make_prepared_special(empty=True)
    special_empty_view = AvailabilityEditConfirmView(
        view_ctx=ViewContext(author_id=222),
        prepared=special_empty,
    )
    assert "clear all your special hours" in _collect_text(special_empty_view.container)
    assert special_empty_view.content_length() < 4000


async def test_confirm_view_denies_non_caller_and_handles_confirm_cancel_flows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    weekly_prep = _make_prepared_weekly(empty=False)
    weekly_empty = _make_prepared_weekly(empty=True)
    special_prep = _make_prepared_special(empty=False)
    special_empty = _make_prepared_special(empty=True)

    # Non-caller authorization denial on both Confirm and Cancel
    auth_mock = AsyncMock(return_value=False)
    monkeypatch.setattr(confirm_module, "defer_and_authorize_caller_interaction", auth_mock)
    monkeypatch.setattr(confirm_module, "authorize_caller_interaction", auth_mock)
    save_weekly_mock = AsyncMock()
    save_special_mock = AsyncMock()
    monkeypatch.setattr(confirm_module, "save_prepared_weekly_availability", save_weekly_mock)
    monkeypatch.setattr(confirm_module, "save_prepared_special_availability", save_special_mock)

    denied_view = AvailabilityEditConfirmView(view_ctx=ViewContext(author_id=222), prepared=weekly_prep)
    other_ix = _make_interaction(user_id=999)
    await denied_view.confirm_button.callback(other_ix)  # type: ignore[arg-type]
    await denied_view.cancel_button.callback(other_ix)  # type: ignore[arg-type]
    assert auth_mock.await_count == 2
    for call in auth_mock.await_args_list:
        assert call.kwargs["author_id"] == 222
        assert call.kwargs["caller_error"] == CALLER_ONLY_USER_CONTROL_ERROR
    save_weekly_mock.assert_not_awaited()
    save_special_mock.assert_not_awaited()
    other_ix.response.edit_message.assert_not_awaited()
    assert denied_view.confirm_button.disabled is False
    assert denied_view.cancel_button.disabled is False

    # Confirm success for weekly & special (populated & empty, changed & unchanged)
    monkeypatch.setattr(confirm_module, "defer_and_authorize_caller_interaction", AsyncMock(side_effect=_defer_auth_ok))
    monkeypatch.setattr(confirm_module, "authorize_caller_interaction", AsyncMock(return_value=True))
    for prepared, is_weekly, changed in (
        (weekly_prep, True, True),
        (weekly_prep, True, False),
        (weekly_empty, True, True),
        (special_prep, False, True),
        (special_prep, False, False),
        (special_empty, False, True),
    ):
        saved_result = SaveAvailabilityResult(
            availability=UserAvailabilitySnapshot(user_id=222),
            timezone_info=prepared.timezone_info,
            weekly_windows=prepared.weekly_windows if isinstance(prepared, PreparedWeeklyAvailability) else (),
            active_overrides=prepared.overrides if isinstance(prepared, PreparedSpecialAvailability) else (),
            total_weekly_minutes=prepared.total_weekly_minutes
            if isinstance(prepared, PreparedWeeklyAvailability)
            else 0,
            changed=changed,
        )
        save_weekly_mock = AsyncMock(return_value=saved_result)
        save_special_mock = AsyncMock(return_value=saved_result)
        monkeypatch.setattr(confirm_module, "save_prepared_weekly_availability", save_weekly_mock)
        monkeypatch.setattr(confirm_module, "save_prepared_special_availability", save_special_mock)
        on_confirmed = AsyncMock()

        msg = SimpleNamespace(id=501)
        view = AvailabilityEditConfirmView(
            view_ctx=ViewContext(author_id=222),
            prepared=prepared,
            is_ephemeral=False,
            on_confirmed=on_confirmed,
        )
        confirm_ix = _make_interaction(guild_id=111, user_id=222, message=msg)
        await view.confirm_button.callback(confirm_ix)  # type: ignore[arg-type]

        expected_mock = save_weekly_mock if is_weekly else save_special_mock
        other_mock = save_special_mock if is_weekly else save_weekly_mock
        expected_mock.assert_awaited_once()
        other_mock.assert_not_awaited()
        assert expected_mock.await_args.kwargs["user"] is confirm_ix.user
        assert expected_mock.await_args.kwargs["prepared"] is prepared
        assert isinstance(expected_mock.await_args.kwargs["ctx"], GuildContext)
        assert expected_mock.await_args.kwargs["ctx"].guild_id == 111

        assert view.message is msg
        assert view.saved_result is saved_result
        assert view.is_finished() is True
        assert view.confirm_button.disabled is True
        assert view.cancel_button.disabled is True
        expected_status = format_availability_edit_confirmed_message(prepared=prepared, result=saved_result)
        assert expected_status in _collect_text(view.container)
        _assert_non_pinging_view_edit(confirm_ix.edit_original_response, view)
        on_confirmed.assert_awaited_once_with(confirm_ix, saved_result)

    # Post-commit on_confirmed failure sends ephemeral fallback notice after confirmation edit
    saved_res = SaveAvailabilityResult(
        availability=UserAvailabilitySnapshot(user_id=222),
        timezone_info=weekly_prep.timezone_info,
        weekly_windows=weekly_prep.weekly_windows,
        active_overrides=(),
        total_weekly_minutes=weekly_prep.total_weekly_minutes,
        changed=True,
    )
    monkeypatch.setattr(confirm_module, "save_prepared_weekly_availability", AsyncMock(return_value=saved_res))
    failing_cb = AsyncMock(side_effect=RuntimeError("parent card gone"))
    cb_view = AvailabilityEditConfirmView(
        view_ctx=ViewContext(author_id=222),
        prepared=weekly_prep,
        on_confirmed=failing_cb,
    )
    cb_ix = _make_interaction(response_done=False)
    await cb_view.confirm_button.callback(cb_ix)  # type: ignore[arg-type]
    assert cb_view.is_finished() is True
    cb_ix.followup.send.assert_awaited_once_with(
        format_availability_display_update_failed_message(
            confirmation=format_availability_edit_confirmed_message(prepared=weekly_prep, result=saved_res),
            changed=True,
        ),
        ephemeral=True,
    )

    # Cancel flow for weekly & special
    save_weekly_mock = AsyncMock()
    save_special_mock = AsyncMock()
    monkeypatch.setattr(confirm_module, "save_prepared_weekly_availability", save_weekly_mock)
    monkeypatch.setattr(confirm_module, "save_prepared_special_availability", save_special_mock)
    for prepared in (weekly_prep, special_prep):
        view = AvailabilityEditConfirmView(view_ctx=ViewContext(author_id=222), prepared=prepared)
        cancel_ix = _make_interaction(guild_id=111, user_id=222)
        await view.cancel_button.callback(cancel_ix)  # type: ignore[arg-type]

        save_weekly_mock.assert_not_awaited()
        save_special_mock.assert_not_awaited()
        assert view.saved_result is None
        assert view.is_finished() is True
        assert view.confirm_button.disabled is True
        assert view.cancel_button.disabled is True
        assert format_availability_edit_cancelled_message(prepared=prepared) in _collect_text(view.container)
        _assert_non_pinging_view_edit(cancel_ix.response.edit_message, view)


async def test_confirm_view_handles_errors_reentry_and_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(confirm_module, "defer_and_authorize_caller_interaction", AsyncMock(side_effect=_defer_auth_ok))
    monkeypatch.setattr(confirm_module, "authorize_caller_interaction", AsyncMock(return_value=True))
    weekly_prep = _make_prepared_weekly(empty=False)
    special_prep = _make_prepared_special(empty=False)

    # Terminal AvailabilityError disables buttons, stops view, and updates card text
    for prepared, save_attr, term_err in (
        (weekly_prep, "save_prepared_weekly_availability", AvailabilityError.timezone_required(user_id=222)),
        (
            special_prep,
            "save_prepared_special_availability",
            AvailabilityError.override_capacity_reached(max_overrides=60, current_count=10, requested_count=65),
        ),
    ):
        view = AvailabilityEditConfirmView(view_ctx=ViewContext(author_id=222), prepared=prepared)
        monkeypatch.setattr(confirm_module, save_attr, AsyncMock(side_effect=term_err))
        err_ix = _make_interaction()
        await view.confirm_button.callback(err_ix)  # type: ignore[arg-type]
        assert view.is_finished() is True
        assert view.confirm_button.disabled is True
        assert view.cancel_button.disabled is True
        assert format_availability_error_message(error=term_err) in _collect_text(view.container)
        _assert_non_pinging_view_edit(err_ix.edit_original_response, view)

    # Retryable DB / unexpected error sends ephemeral notice and keeps controls active
    for err in (DatabaseUnavailableError("db down"), RuntimeError("boom")):
        view = AvailabilityEditConfirmView(view_ctx=ViewContext(author_id=222), prepared=weekly_prep)
        monkeypatch.setattr(confirm_module, "save_prepared_weekly_availability", AsyncMock(side_effect=err))
        err_ix = _make_interaction()
        await view.confirm_button.callback(err_ix)  # type: ignore[arg-type]
        assert view.is_finished() is False
        assert view._is_busy is False
        assert view._resolved is False
        assert view.confirm_button.disabled is False
        assert view.cancel_button.disabled is False
        err_ix.followup.send.assert_awaited_once_with(GENERIC_ERROR, ephemeral=True)
        err_ix.edit_original_response.assert_not_awaited()

    # Re-entry / double-click guard when _is_busy or _resolved is True
    busy_view = AvailabilityEditConfirmView(view_ctx=ViewContext(author_id=222), prepared=weekly_prep)
    busy_view._is_busy = True
    save_mock = AsyncMock()
    monkeypatch.setattr(confirm_module, "save_prepared_weekly_availability", save_mock)
    reentry_confirm_ix = _make_interaction(response_done=False)
    reentry_cancel_ix = _make_interaction(response_done=True)
    await busy_view.confirm_button.callback(reentry_confirm_ix)  # type: ignore[arg-type]
    await busy_view.cancel_button.callback(reentry_cancel_ix)  # type: ignore[arg-type]
    save_mock.assert_not_awaited()
    reentry_confirm_ix.response.defer.assert_awaited_once_with()
    reentry_cancel_ix.response.defer.assert_not_awaited()
    reentry_cancel_ix.response.edit_message.assert_not_awaited()

    # Timeout on public view (even if stop() was already called by discord.py)
    pub_msg = SimpleNamespace(id=601, edit=AsyncMock())
    pub_timeout_view = AvailabilityEditConfirmView(
        view_ctx=ViewContext(author_id=222),
        prepared=weekly_prep,
        is_ephemeral=False,
    )
    pub_timeout_view.message = pub_msg  # type: ignore[assignment]
    pub_timeout_view.stop()
    await pub_timeout_view.on_timeout()
    assert pub_timeout_view.confirm_button.disabled is True
    assert pub_timeout_view.cancel_button.disabled is True
    assert format_availability_edit_timeout_message(prepared=weekly_prep) in _collect_text(pub_timeout_view.container)
    _assert_non_pinging_view_edit(pub_msg.edit, pub_timeout_view)

    # Timeout on ephemeral view edits interaction original response and ignores NotFound
    eph_ix = _make_interaction()
    eph_timeout_view = AvailabilityEditConfirmView(
        view_ctx=ViewContext(author_id=222),
        prepared=special_prep,
        is_ephemeral=True,
        interaction=eph_ix,  # type: ignore[arg-type]
    )
    eph_timeout_view.message = SimpleNamespace(id=602, edit=AsyncMock())  # type: ignore[assignment]
    await eph_timeout_view.on_timeout()
    assert eph_timeout_view.confirm_button.disabled is True
    assert eph_timeout_view.cancel_button.disabled is True
    assert format_availability_edit_timeout_message(prepared=special_prep) in _collect_text(eph_timeout_view.container)
    eph_timeout_view.message.edit.assert_not_awaited()
    _assert_non_pinging_view_edit(eph_ix.edit_original_response, eph_timeout_view)

    gone_ix = _make_interaction()
    gone_ix.edit_original_response = AsyncMock(
        side_effect=discord.NotFound(response=SimpleNamespace(status=404, reason="Not Found"), message="gone")  # type: ignore[arg-type]
    )
    gone_view = AvailabilityEditConfirmView(
        view_ctx=ViewContext(author_id=222),
        prepared=special_prep,
        is_ephemeral=True,
        interaction=gone_ix,  # type: ignore[arg-type]
    )
    await gone_view.on_timeout()
    _assert_non_pinging_view_edit(gone_ix.edit_original_response, gone_view)

    # Timeout is a no-op if already resolved or currently busy
    resolved_msg = SimpleNamespace(id=603, edit=AsyncMock())
    resolved_view = AvailabilityEditConfirmView(
        view_ctx=ViewContext(author_id=222),
        prepared=weekly_prep,
        is_ephemeral=False,
    )
    resolved_view.message = resolved_msg  # type: ignore[assignment]
    resolved_view._resolved = True
    await resolved_view.on_timeout()
    resolved_msg.edit.assert_not_awaited()

    in_flight_view = AvailabilityEditConfirmView(
        view_ctx=ViewContext(author_id=222),
        prepared=weekly_prep,
        is_ephemeral=False,
    )
    in_flight_view.message = resolved_msg  # type: ignore[assignment]
    in_flight_view._is_busy = True
    await in_flight_view.on_timeout()
    assert in_flight_view._timeout_pending is True
    assert in_flight_view._resolved is False
    resolved_msg.edit.assert_not_awaited()


async def test_confirm_view_resolves_inflight_timeout_race(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(confirm_module, "defer_and_authorize_caller_interaction", AsyncMock(side_effect=_defer_auth_ok))
    weekly_prep = _make_prepared_weekly(empty=False)

    # Retryable failure after timeout fires in-flight applies pending timeout once callback finishes
    msg = SimpleNamespace(id=701, edit=AsyncMock())
    view = AvailabilityEditConfirmView(
        view_ctx=ViewContext(author_id=222),
        prepared=weekly_prep,
        is_ephemeral=False,
    )
    view.message = msg  # type: ignore[assignment]

    async def _fail_after_timeout(**_: object) -> SaveAvailabilityResult:
        view.stop()
        await view.on_timeout()
        assert view._timeout_pending is True
        msg.edit.assert_not_awaited()
        raise DatabaseUnavailableError("db down")

    monkeypatch.setattr(confirm_module, "save_prepared_weekly_availability", AsyncMock(side_effect=_fail_after_timeout))
    confirm_ix = _make_interaction(message=msg)
    await view.confirm_button.callback(confirm_ix)  # type: ignore[arg-type]

    confirm_ix.followup.send.assert_awaited_once_with(GENERIC_ERROR, ephemeral=True)
    confirm_ix.edit_original_response.assert_not_awaited()
    assert view._is_busy is False
    assert view._timeout_pending is False
    assert view._resolved is True
    assert view.confirm_button.disabled is True
    assert view.cancel_button.disabled is True
    assert format_availability_edit_timeout_message(prepared=weekly_prep) in _collect_text(view.container)
    msg.edit.assert_awaited_once()
    _assert_non_pinging_view_edit(msg.edit, view)

    # Confirm succeeding after timeout fires in-flight completes save without overwriting with timeout
    saved_res = SaveAvailabilityResult(
        availability=UserAvailabilitySnapshot(user_id=222),
        timezone_info=weekly_prep.timezone_info,
        weekly_windows=weekly_prep.weekly_windows,
        active_overrides=(),
        total_weekly_minutes=weekly_prep.total_weekly_minutes,
        changed=True,
    )
    success_msg = SimpleNamespace(id=702, edit=AsyncMock())
    success_view = AvailabilityEditConfirmView(
        view_ctx=ViewContext(author_id=222),
        prepared=weekly_prep,
        is_ephemeral=False,
    )
    success_view.message = success_msg  # type: ignore[assignment]

    async def _succeed_after_timeout(**_: object) -> SaveAvailabilityResult:
        success_view.stop()
        await success_view.on_timeout()
        assert success_view._timeout_pending is True
        success_msg.edit.assert_not_awaited()
        return saved_res

    monkeypatch.setattr(
        confirm_module,
        "save_prepared_weekly_availability",
        AsyncMock(side_effect=_succeed_after_timeout),
    )
    ok_ix = _make_interaction(message=success_msg)
    await success_view.confirm_button.callback(ok_ix)  # type: ignore[arg-type]

    assert success_view.saved_result is saved_res
    assert success_view._is_busy is False
    assert success_view._timeout_pending is False
    assert success_view._resolved is True
    assert success_view.confirm_button.disabled is True
    assert success_view.cancel_button.disabled is True
    rendered = _collect_text(success_view.container)
    assert format_availability_edit_confirmed_message(prepared=weekly_prep, result=saved_res) in rendered
    assert format_availability_edit_timeout_message(prepared=weekly_prep) not in rendered
    ok_ix.edit_original_response.assert_awaited_once()
    _assert_non_pinging_view_edit(ok_ix.edit_original_response, success_view)
    success_msg.edit.assert_not_awaited()
