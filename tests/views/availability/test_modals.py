import re
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from data.availability.types import (
    AvailabilityOverride,
    OverrideAvailabilityWindow,
    UserAvailabilitySnapshot,
)
from services.availability.errors import AvailabilityError, AvailabilityParseIssue, AvailabilityParseIssueCode
from services.availability.parser import parse_availability_schedule
from services.availability.special_parser import parse_special_availability_schedule
from services.availability.types import (
    MAX_SCHEDULE_INPUT_LENGTH,
    AvailabilityOverrideMode,
    LocalAvailabilityWindow,
    PreparedSpecialAvailability,
    PreparedWeeklyAvailability,
    UserAvailabilityState,
)
from services.common import BlockedRoleRestriction, TimeoutRestriction
from services.context import GuildContext
from services.errors import DatabaseUnavailableError
from utils.constants import BOT_ACCESS_DENIED_ERROR, GENERIC_ERROR, GUILD_ONLY_ERROR
from utils.timezone import get_timezone_info
from views import common as common_views
from views.availability import modals as modals_module
from views.availability.confirm_view import AvailabilityEditConfirmView
from views.availability.modals import (
    ROTATION_CONTINUOUS_SHIFT_WARNING,
    SpecialAvailabilityModal,
    WeeklyAvailabilityModal,
    build_availability_modal,
)
from views.common import CALLER_ONLY_USER_CONTROL_ERROR, format_timeout_notice


def _make_interaction(*, guild_id: int | None = 1, user_id: int = 100) -> SimpleNamespace:
    guild = SimpleNamespace(id=guild_id) if guild_id is not None else None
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


def _make_state(
    *,
    iana: str = "America/Los_Angeles",
    weekly_windows: tuple[LocalAvailabilityWindow, ...] = (),
    active_overrides: tuple[AvailabilityOverride, ...] = (),
) -> UserAvailabilityState:
    curr_time = datetime(2026, 12, 10, 18, 0, tzinfo=UTC)
    tz_info = get_timezone_info(iana=iana, curr_time=curr_time)
    return UserAvailabilityState(
        user_id=100,
        timezone_info=tz_info,
        snapshot=UserAvailabilitySnapshot(user_id=100),
        weekly_windows=weekly_windows,
        active_overrides=active_overrides,
        total_weekly_minutes=sum(w.duration_minutes for w in weekly_windows),
    )


def test_availability_modals_prefill_and_respect_discord_limits() -> None:
    empty_state = _make_state()
    empty_weekly = WeeklyAvailabilityModal(state=empty_state)
    assert len(empty_weekly.title) <= 45
    assert empty_weekly.schedule_input.style is discord.TextStyle.paragraph
    assert empty_weekly.schedule_input.required is False
    assert empty_weekly.schedule_input.default is None
    assert empty_weekly.schedule_input.max_length == MAX_SCHEDULE_INPUT_LENGTH
    assert len(empty_weekly.schedule_label.text) <= 45
    assert empty_weekly.schedule_label.description is not None
    assert len(empty_weekly.schedule_label.description) <= 100
    assert empty_weekly.children == [empty_weekly.schedule_label, empty_weekly.examples_display]
    assert isinstance(empty_weekly.examples_display, discord.ui.TextDisplay)
    assert ROTATION_CONTINUOUS_SHIFT_WARNING in empty_weekly.examples_display.content
    assert "18 hours" in empty_weekly.examples_display.content
    assert "—" not in empty_weekly.examples_display.content
    assert len(empty_weekly.examples_display.content) <= 4000
    assert len(empty_weekly.to_components()) <= 5

    # Long IANA zone must still fit inside Discord's 100-char Label description limit.
    long_tz_state = _make_state(
        iana="America/Argentina/ComodRivadavia",
        weekly_windows=(LocalAvailabilityWindow(0, 1080, 1380),),
    )
    long_weekly = WeeklyAvailabilityModal(state=long_tz_state)
    assert long_weekly.schedule_label.description is not None
    assert len(long_weekly.schedule_label.description) <= 100
    assert long_weekly.schedule_input.default == "Mon 6:00 PM - 11:00 PM"

    # Many active overrides scaling max_length > 1000 so Discord doesn't reject prefill.
    base_date = date(2026, 12, 11)
    many_overrides = tuple(
        AvailabilityOverride(
            base_date + timedelta(days=idx),
            AvailabilityOverrideMode.REPLACE,
            (
                OverrideAvailabilityWindow(60 * ((idx % 4) + 1), 60 * ((idx % 4) + 2)),
                OverrideAvailabilityWindow(60 * ((idx % 4) + 8), 60 * ((idx % 4) + 9)),
            ),
        )
        for idx in range(55)
    )
    special_state = _make_state(active_overrides=many_overrides)
    special_modal = SpecialAvailabilityModal(state=special_state)
    assert len(special_modal.title) <= 45
    assert special_modal.schedule_input.default is not None
    assert len(special_modal.schedule_input.default) > MAX_SCHEDULE_INPUT_LENGTH
    assert special_modal.schedule_input.max_length == len(special_modal.schedule_input.default)
    assert special_modal.schedule_label.description is not None
    assert len(special_modal.schedule_label.description) <= 100
    assert special_modal.children == [special_modal.schedule_label, special_modal.examples_display]
    assert isinstance(special_modal.examples_display, discord.ui.TextDisplay)
    assert ROTATION_CONTINUOUS_SHIFT_WARNING in special_modal.examples_display.content
    assert "18 hours" in special_modal.examples_display.content
    assert "—" not in special_modal.examples_display.content
    assert len(special_modal.examples_display.content) <= 4000
    assert len(special_modal.to_components()) <= 5


def test_modal_examples_are_valid_schedule_inputs() -> None:
    weekly_modal = WeeklyAvailabilityModal(state=_make_state())
    weekly_examples = re.findall(r"`([^`]+)`", weekly_modal.examples_display.content)
    assert len(weekly_examples) >= 10
    for example in weekly_examples:
        assert parse_availability_schedule(raw_text=example)

    # Verify special-modal examples and placeholders remain valid across regular, month-end, and year-end dates.
    for curr_time in (
        datetime(2026, 12, 10, 18, 0, tzinfo=UTC),
        datetime(2026, 12, 26, 18, 0, tzinfo=UTC),
        datetime(2027, 1, 15, 18, 0, tzinfo=UTC),
    ):
        tz_info = get_timezone_info(iana="America/Los_Angeles", curr_time=curr_time)
        state = UserAvailabilityState(
            user_id=100,
            timezone_info=tz_info,
            snapshot=UserAvailabilitySnapshot(user_id=100),
            weekly_windows=(),
            active_overrides=(),
            total_weekly_minutes=0,
        )
        special_modal = SpecialAvailabilityModal(state=state)
        placeholder = special_modal.schedule_input.placeholder
        assert placeholder is not None
        if curr_time.date() == date(2026, 12, 10):
            assert placeholder == "Dec 18 + 1-3pm\nDec 24-26 off"
        elif curr_time.date() == date(2027, 1, 15):
            assert "Jan" in placeholder
        assert parse_special_availability_schedule(raw_text=placeholder, local_now=tz_info.local_time)

        special_examples = re.findall(r"`([^`]+)`", special_modal.examples_display.content)
        assert len(special_examples) >= 12
        for example in special_examples:
            assert parse_special_availability_schedule(raw_text=example, local_now=tz_info.local_time)

    built_weekly = build_availability_modal(kind="weekly", state=_make_state(), author_id=100)
    built_special = build_availability_modal(kind="special", state=_make_state(), author_id=100)
    assert isinstance(built_weekly, WeeklyAvailabilityModal)
    assert isinstance(built_special, SpecialAvailabilityModal)


async def test_modal_authorization_checks_and_deduplication(monkeypatch: pytest.MonkeyPatch) -> None:
    expires_at = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
    prepare_mock = AsyncMock()
    monkeypatch.setattr(modals_module, "prepare_replace_weekly_availability", prepare_mock)

    modal = WeeklyAvailabilityModal(state=_make_state(), author_id=100)

    # 1. DM check.
    dm_ix = _make_interaction(guild_id=None, user_id=100)
    await modal.on_submit(dm_ix)  # type: ignore[arg-type]
    dm_ix.response.defer.assert_not_awaited()
    dm_ix.response.send_message.assert_awaited_once_with(GUILD_ONLY_ERROR, ephemeral=True)

    # 2. Caller mismatch.
    other_ix = _make_interaction(guild_id=1, user_id=999)
    assert await modal.interaction_check(other_ix) is False  # type: ignore[arg-type]
    other_ix.response.defer.assert_not_awaited()
    other_ix.response.send_message.assert_awaited_once_with(CALLER_ONLY_USER_CONTROL_ERROR, ephemeral=True)

    # 3. Timeout & blocked role.
    monkeypatch.setattr(
        common_views,
        "check_user_restriction",
        AsyncMock(return_value=TimeoutRestriction(expires_at=expires_at)),
    )
    timed_out_ix = _make_interaction(guild_id=1, user_id=100)
    assert await modal.interaction_check(timed_out_ix) is False  # type: ignore[arg-type]
    timed_out_ix.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
    assert timed_out_ix.edit_original_response.await_args.kwargs["content"] == format_timeout_notice(
        expires_at=expires_at
    )

    monkeypatch.setattr(
        common_views,
        "check_user_restriction",
        AsyncMock(return_value=BlockedRoleRestriction()),
    )
    blocked_ix = _make_interaction(guild_id=1, user_id=100)
    await modal.on_submit(blocked_ix)  # type: ignore[arg-type]
    blocked_ix.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
    assert blocked_ix.edit_original_response.await_args.kwargs["content"] == BOT_ACCESS_DENIED_ERROR
    prepare_mock.assert_not_awaited()

    # 4. Deduplicate check_user_restriction between interaction_check and on_submit.
    restriction_lookup = AsyncMock(return_value=None)
    monkeypatch.setattr(common_views, "check_user_restriction", restriction_lookup)
    curr_time = datetime(2026, 12, 10, 18, 0, tzinfo=UTC)
    prepare_mock.return_value = PreparedWeeklyAvailability(
        timezone_info=get_timezone_info(iana="UTC", curr_time=curr_time),
        weekly_windows=(),
        total_weekly_minutes=0,
    )

    valid_ix = _make_interaction(guild_id=1, user_id=100)
    assert await modal.interaction_check(valid_ix) is True  # type: ignore[arg-type]
    await modal.on_submit(valid_ix)  # type: ignore[arg-type]
    restriction_lookup.assert_awaited_once()
    prepare_mock.assert_awaited_once()


async def test_modal_submission_opens_confirm_view_and_handles_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(common_views, "check_user_restriction", AsyncMock(return_value=None))
    curr_time = datetime(2026, 12, 10, 18, 0, tzinfo=UTC)
    tz_info = get_timezone_info(iana="America/Los_Angeles", curr_time=curr_time)
    prepared_weekly = PreparedWeeklyAvailability(
        timezone_info=tz_info,
        weekly_windows=(LocalAvailabilityWindow(0, 1080, 1380),),
        total_weekly_minutes=300,
    )
    weekly_mock = AsyncMock(return_value=prepared_weekly)
    monkeypatch.setattr(modals_module, "prepare_replace_weekly_availability", weekly_mock)

    on_success = AsyncMock()
    modal = WeeklyAvailabilityModal(
        state=_make_state(),
        author_id=100,
        embed_color=0x123456,
        on_success=on_success,
    )
    modal.schedule_input._value = "Mon 6-11pm"  # type: ignore[attr-defined]
    ix = _make_interaction(guild_id=42, user_id=100)
    await modal.on_submit(ix)  # type: ignore[arg-type]

    weekly_mock.assert_awaited_once_with(
        user=ix.user,
        raw_text="Mon 6-11pm",
        ctx=GuildContext(guild_id=42, guild=ix.guild, bot=ix.client),
    )
    on_success.assert_not_awaited()
    ix.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
    edit_kwargs = ix.edit_original_response.await_args.kwargs
    confirm_view = edit_kwargs["view"]
    assert isinstance(confirm_view, AvailabilityEditConfirmView)
    assert edit_kwargs["allowed_mentions"].to_dict() == {"parse": []}
    assert confirm_view.prepared is prepared_weekly
    assert confirm_view.embed_color == 0x123456
    assert confirm_view.on_confirmed is on_success
    assert confirm_view.interaction is ix
    confirm_view.stop()

    # If edit_original_response raises while sending confirmation view, view is stopped and error notice is sent.
    failing_ix = _make_interaction(guild_id=42, user_id=100)
    failing_ix.edit_original_response = AsyncMock(
        side_effect=[RuntimeError("discord send failed"), None],
    )
    created_views: list[AvailabilityEditConfirmView] = []
    orig_confirm_cls = modals_module.AvailabilityEditConfirmView

    def _capture_confirm_view(**kwargs: object) -> AvailabilityEditConfirmView:
        v = orig_confirm_cls(**kwargs)  # type: ignore[arg-type]
        created_views.append(v)
        return v

    monkeypatch.setattr(modals_module, "AvailabilityEditConfirmView", _capture_confirm_view)
    await modal.on_submit(failing_ix)  # type: ignore[arg-type]
    assert len(created_views) == 1
    assert created_views[0].is_finished() is True
    assert failing_ix.edit_original_response.await_count == 2
    assert failing_ix.edit_original_response.await_args_list[1].kwargs["content"] == GENERIC_ERROR
    monkeypatch.setattr(modals_module, "AvailabilityEditConfirmView", orig_confirm_cls)

    # Special modal prepares overrides and opens ephemeral confirmation view.
    prepared_special = PreparedSpecialAvailability(
        timezone_info=tz_info,
        overrides=(
            AvailabilityOverride(
                date(2026, 12, 18),
                AvailabilityOverrideMode.ADD,
                (OverrideAvailabilityWindow(1080, 1200),),
            ),
        ),
    )
    special_mock = AsyncMock(return_value=prepared_special)
    monkeypatch.setattr(modals_module, "prepare_replace_special_availability", special_mock)
    special_modal = SpecialAvailabilityModal(state=_make_state(), embed_color=0xABCDEF)
    special_modal.schedule_input._value = "Dec 18 + 6-8pm"  # type: ignore[attr-defined]
    special_ix = _make_interaction(guild_id=42, user_id=100)
    await special_modal.on_submit(special_ix)  # type: ignore[arg-type]
    special_mock.assert_awaited_once()
    special_view = special_ix.edit_original_response.await_args.kwargs["view"]
    assert isinstance(special_view, AvailabilityEditConfirmView)
    assert special_view.prepared is prepared_special
    assert special_view.embed_color == 0xABCDEF
    assert special_view.interaction is special_ix
    special_view.stop()

    # Domain AvailabilityError -> formatted parse issue notice.
    special_mock.side_effect = AvailabilityError.invalid_schedule(
        issues=(
            AvailabilityParseIssue(
                line_number=1,
                raw_line="bad",
                code=AvailabilityParseIssueCode.MISSING_SCHEDULE,
            ),
        )
    )
    err_ix = _make_interaction(guild_id=42, user_id=100)
    await special_modal.on_submit(err_ix)  # type: ignore[arg-type]
    assert "Line 1:" in err_ix.edit_original_response.await_args.kwargs["content"]

    # DatabaseUnavailableError -> GENERIC_ERROR.
    special_mock.side_effect = DatabaseUnavailableError("db down")
    db_ix = _make_interaction(guild_id=42, user_id=100)
    await special_modal.on_submit(db_ix)  # type: ignore[arg-type]
    assert db_ix.edit_original_response.await_args.kwargs["content"] == GENERIC_ERROR
