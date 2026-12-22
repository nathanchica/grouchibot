from datetime import UTC, date, datetime, timedelta

import pytest

from data.availability.types import (
    AvailabilityOverride,
    ClearUserAvailabilityResult,
    OverrideAvailabilityWindow,
    UserAvailabilitySnapshot,
)
from services.availability.errors import (
    AvailabilityError,
    AvailabilityErrorCode,
    AvailabilityErrorContext,
    AvailabilityFindTimeReason,
    AvailabilityParseIssue,
    AvailabilityParseIssueCode,
)
from services.availability.types import (
    MINUTES_PER_DAY,
    AvailabilityClearScope,
    AvailabilityOverrideMode,
    AvailabilityPauseOutcome,
    EffectiveAvailabilityView,
    LocalAvailabilityWindow,
    PreparedSpecialAvailability,
    PreparedWeeklyAvailability,
    ProjectedDisplayDay,
    ProjectedDisplayWindow,
    SaveAvailabilityResult,
    UpdateAvailabilityPauseResult,
    UserAvailabilityState,
)
from utils.constants import GUILD_ONLY_ERROR
from utils.timezone import get_timezone_info
from views.availability import formatting


def test_format_display_days() -> None:
    assert formatting.format_compact_minute_12h(minute=0) == "12am"
    assert formatting.format_compact_minute_12h(minute=540) == "9am"
    assert formatting.format_compact_minute_12h(minute=570) == "9:30am"
    assert formatting.format_compact_minute_12h(minute=720) == "12pm"
    assert formatting.format_compact_minute_12h(minute=1350) == "10:30pm"
    assert formatting.format_compact_minute_12h(minute=1440) == "12am"

    regular_day = ProjectedDisplayDay(
        display_date=date(2026, 12, 10),
        windows=(
            ProjectedDisplayWindow(start_minute=540, end_minute=720),
            ProjectedDisplayWindow(start_minute=1080, end_minute=1350),
        ),
        is_special=False,
    )
    unavailable_day = ProjectedDisplayDay(display_date=date(2026, 12, 11), windows=(), is_special=False)
    all_day_regular = ProjectedDisplayDay(
        display_date=date(2026, 12, 12),
        windows=(ProjectedDisplayWindow(start_minute=0, end_minute=MINUTES_PER_DAY),),
        is_special=False,
    )
    special_day_off = ProjectedDisplayDay(display_date=date(2026, 12, 13), windows=(), is_special=True)
    special_all_day = ProjectedDisplayDay(
        display_date=date(2026, 12, 14),
        windows=(ProjectedDisplayWindow(start_minute=0, end_minute=MINUTES_PER_DAY),),
        is_special=True,
    )
    special_timed = ProjectedDisplayDay(
        display_date=date(2026, 12, 15),
        windows=(ProjectedDisplayWindow(start_minute=1140, end_minute=1320),),
        is_special=True,
    )

    assert (
        formatting.format_projected_day_entry(day=regular_day) == "**Thu, Dec 10**\n**`9am-12pm`**  **`6pm-10:30pm`**"
    )
    assert (
        formatting.format_projected_day_entry(day=regular_day, reference_date=date(2026, 12, 10))
        == "**Thu, Dec 10** · Today\n**`9am-12pm`**  **`6pm-10:30pm`**"
    )
    assert formatting.format_projected_day_entry(day=unavailable_day) == "**Fri, Dec 11**\nUnavailable"
    assert formatting.format_projected_day_entry(day=all_day_regular) == "**Sat, Dec 12**\n`All day`"
    assert formatting.format_projected_day_entry(day=special_day_off) == "**Sun, Dec 13** *(special)*\nDay off"
    assert (
        formatting.format_projected_day_entry(day=special_day_off, reference_date=date(2026, 12, 13))
        == "**Sun, Dec 13** · Today *(special)*\nDay off"
    )
    assert formatting.format_projected_day_entry(day=special_all_day) == "**Mon, Dec 14** *(special)*\n`All day`"
    assert formatting.format_projected_day_entry(day=special_timed) == "**Tue, Dec 15** *(special)*\n**`7pm-10pm`**"

    effective_text = formatting.format_effective_availability_days(
        days=(regular_day, unavailable_day),
        reference_date=date(2026, 12, 10),
    )
    assert effective_text == (
        "**Thu, Dec 10** · Today\n**`9am-12pm`**  **`6pm-10:30pm`**\n\n**Fri, Dec 11**\nUnavailable"
    )

    further_days = [
        ProjectedDisplayDay(
            display_date=date(2026, 12, 20 + idx),
            windows=(),
            is_special=True,
        )
        for idx in range(4)
    ]
    truncated = formatting.format_further_special_days(days=further_days, max_lines=2)
    assert "**Sun, Dec 20** *(special)*\nDay off" in truncated
    assert "**Mon, Dec 21** *(special)*\nDay off" in truncated
    assert "\n\n-# ...and 2 more upcoming special dates." in truncated


def test_format_availability_timezone_label_header_empty_and_footer_privacy() -> None:
    now_utc = datetime(2026, 12, 10, 18, 0, tzinfo=UTC)
    utc_tz = get_timezone_info(iana="UTC", curr_time=now_utc)
    la_tz = get_timezone_info(iana="America/Los_Angeles", curr_time=now_utc)
    sg_tz = get_timezone_info(iana="Asia/Singapore", curr_time=now_utc)

    forced_utc_view = EffectiveAvailabilityView(
        target_user_id=222,
        is_self=False,
        target_has_timezone=True,
        target_has_availability=True,
        updated_at=now_utc,
        display_timezone=utc_tz,
        viewer_has_timezone=False,
        effective_days=(),
        forced_utc=True,
    )
    assert formatting.format_availability_timezone_label(view=forced_utc_view) == "UTC"
    assert "America/Los_Angeles" not in formatting.format_availability_timezone_label(view=forced_utc_view)

    unset_viewer_view = EffectiveAvailabilityView(
        target_user_id=222,
        is_self=False,
        target_has_timezone=True,
        target_has_availability=True,
        updated_at=now_utc,
        display_timezone=utc_tz,
        viewer_has_timezone=False,
        effective_days=(),
        forced_utc=False,
    )
    assert formatting.format_availability_timezone_label(view=unset_viewer_view) == "UTC"

    la_viewer_view = EffectiveAvailabilityView(
        target_user_id=222,
        is_self=False,
        target_has_timezone=True,
        target_has_availability=True,
        updated_at=now_utc,
        display_timezone=la_tz,
        viewer_has_timezone=True,
        effective_days=(),
        forced_utc=False,
    )
    assert formatting.format_availability_timezone_label(view=la_viewer_view) == "PST (UTC-08:00)"
    assert "America/Los_Angeles" not in formatting.format_availability_timezone_label(view=la_viewer_view)

    sg_viewer_view = EffectiveAvailabilityView(
        target_user_id=222,
        is_self=True,
        target_has_timezone=True,
        target_has_availability=True,
        updated_at=now_utc,
        display_timezone=sg_tz,
        viewer_has_timezone=True,
        effective_days=(),
        forced_utc=False,
    )
    assert formatting.format_availability_timezone_label(view=sg_viewer_view) == "UTC+08:00"

    utc_viewer_view = EffectiveAvailabilityView(
        target_user_id=222,
        is_self=True,
        target_has_timezone=True,
        target_has_availability=True,
        updated_at=now_utc,
        display_timezone=utc_tz,
        viewer_has_timezone=True,
        effective_days=(),
        forced_utc=False,
    )
    assert formatting.format_availability_timezone_label(view=utc_viewer_view) == "UTC"

    # Non-self empty views must never reveal whether target has configured a timezone.
    other_no_tz = EffectiveAvailabilityView(
        target_user_id=222,
        is_self=False,
        target_has_timezone=False,
        target_has_availability=False,
        updated_at=None,
        display_timezone=utc_tz,
        viewer_has_timezone=False,
        effective_days=(),
        forced_utc=True,
    )
    other_with_tz = EffectiveAvailabilityView(
        target_user_id=222,
        is_self=False,
        target_has_timezone=True,
        target_has_availability=False,
        updated_at=None,
        display_timezone=utc_tz,
        viewer_has_timezone=False,
        effective_days=(),
        forced_utc=True,
    )
    empty_no_tz = formatting.format_availability_view_empty_body(view=other_no_tz, is_ephemeral=False)
    empty_with_tz = formatting.format_availability_view_empty_body(view=other_with_tz, is_ephemeral=False)
    assert empty_no_tz == "<@222> hasn't set their availability yet."
    assert empty_no_tz == empty_with_tz
    assert formatting.format_availability_not_set_message(target_user_id=222) == empty_no_tz

    self_no_tz = EffectiveAvailabilityView(
        target_user_id=100,
        is_self=True,
        target_has_timezone=False,
        target_has_availability=False,
        updated_at=None,
        display_timezone=utc_tz,
        viewer_has_timezone=False,
        effective_days=(),
        forced_utc=False,
    )
    no_tz_body = formatting.format_availability_view_empty_body(
        view=self_no_tz,
        is_ephemeral=True,
    )
    assert "/settings timezone <timezone>" in no_tz_body
    assert "then run `/availability` to set your hours." in no_tz_body
    assert "/availability edit" not in no_tz_body

    self_with_tz = EffectiveAvailabilityView(
        target_user_id=100,
        is_self=True,
        target_has_timezone=True,
        target_has_availability=False,
        updated_at=None,
        display_timezone=la_tz,
        viewer_has_timezone=True,
        effective_days=(),
        forced_utc=False,
    )
    assert (
        formatting.format_availability_view_empty_body(view=self_with_tz, is_ephemeral=True)
        == "You haven't set any availability yet."
    )
    instructions = formatting.format_availability_view_self_instructions()
    assert not instructions.startswith("-#")
    assert instructions.splitlines() == [
        "Click **Edit Weekly** to change your recurring weekly availability",
        "**Edit Special** for specific dates or days off",
        "**Pause** / **Unpause** to temporarily pause inclusion in scheduling systems",
        "**Clear** to remove all saved hours",
    ]

    header = formatting.format_availability_view_header(
        view=forced_utc_view,
        is_ephemeral=False,
        target_display_name="[Alice] @everyone",
        days=7,
        note="Updated!",
    )
    assert header.startswith("## \\[Alice\\] @\u200beveryone's availability for the next 7 days\n")
    assert header.endswith("\nUpdated!")
    assert (
        formatting.format_availability_view_header(
            view=sg_viewer_view,
            is_ephemeral=True,
            target_display_name="Ignored",
            days=7,
        )
        == "## Your availability for the next 7 days"
    )
    assert (
        formatting.format_availability_view_header(
            view=sg_viewer_view,
            is_ephemeral=True,
            target_display_name="Ignored",
        )
        == "## Your Availability"
    )

    footer = formatting.format_availability_view_footer(view=forced_utc_view)
    assert footer is not None
    assert footer == f"-# Times shown in UTC · Updated <t:{int(now_utc.timestamp())}:R>"
    la_footer = formatting.format_availability_view_footer(view=la_viewer_view)
    assert la_footer == f"-# Times shown in PST (UTC-08:00) · Updated <t:{int(now_utc.timestamp())}:R>"
    no_updated_view = EffectiveAvailabilityView(
        target_user_id=222,
        is_self=False,
        target_has_timezone=True,
        target_has_availability=True,
        updated_at=None,
        display_timezone=la_tz,
        viewer_has_timezone=True,
        effective_days=(),
        forced_utc=False,
    )
    assert formatting.format_availability_view_footer(view=no_updated_view) == "-# Times shown in PST (UTC-08:00)"
    assert "Click View in My Timezone for your local hours" not in footer
    assert formatting.format_availability_view_footer(view=other_no_tz) is None

    # Paused views still render metadata footer and expose 3 distinct banner variants.
    paused_self_ephemeral = EffectiveAvailabilityView(
        target_user_id=100,
        is_self=True,
        target_has_timezone=True,
        target_has_availability=True,
        updated_at=now_utc,
        display_timezone=la_tz,
        viewer_has_timezone=True,
        effective_days=(),
        forced_utc=False,
        target_is_paused=True,
    )
    assert (
        formatting.format_availability_view_footer(view=paused_self_ephemeral)
        == f"-# Times shown in PST (UTC-08:00) · Updated <t:{int(now_utc.timestamp())}:R>"
    )
    assert formatting.format_availability_paused_banner(is_self=True, can_unpause=True) == (
        "> **Availabilities Paused**\n"
        "> Your schedule is hidden from party availability searches and rotations. "
        "Click **Unpause** below to resume."
    )
    assert formatting.format_availability_paused_banner(is_self=False, can_unpause=True) == (
        "> **Availabilities Paused**\n"
        "> This schedule is hidden from party availability searches and rotations. "
        "Click **Unpause** below to resume."
    )
    assert formatting.format_availability_paused_banner(is_self=False, can_unpause=False) == (
        "> **Availabilities Paused**\n> This schedule is hidden from party availability searches and rotations."
    )
    assert formatting.format_availability_paused_banner(is_self=True, can_unpause=False) == (
        "> **Availabilities Paused**\n> This schedule is hidden from party availability searches and rotations."
    )


def test_format_mutation_feedback_clear_and_redirect_messages() -> None:
    now_utc = datetime(2026, 12, 10, 18, 0, tzinfo=UTC)
    la_tz = get_timezone_info(iana="America/Los_Angeles", curr_time=now_utc)
    ov = AvailabilityOverride(
        date(2026, 12, 18),
        AvailabilityOverrideMode.ADD,
        (OverrideAvailabilityWindow(1080, 1200),),
    )

    state = UserAvailabilityState(
        user_id=100,
        timezone_info=la_tz,
        snapshot=UserAvailabilitySnapshot(user_id=100),
        weekly_windows=(LocalAvailabilityWindow(0, 1080, 1380),),
        active_overrides=(ov,),
        total_weekly_minutes=300,
    )
    title_all, body_all = formatting.format_availability_clear_prompt(scope=AvailabilityClearScope.ALL, state=state)
    assert title_all == "Clear All Availability?"
    assert "/week" not in body_all
    assert "your recurring weekly schedule" in body_all
    assert "**1** active special date" in body_all

    _, body_weekly = formatting.format_availability_clear_prompt(scope=AvailabilityClearScope.WEEKLY, state=state)
    assert "/week" not in body_weekly
    assert "active special date will be kept" in body_weekly
    _, body_special = formatting.format_availability_clear_prompt(scope=AvailabilityClearScope.SPECIAL, state=state)
    assert "/week" not in body_special
    assert "Your recurring weekly schedule will be kept." in body_special

    for scope in AvailabilityClearScope:
        cleared = ClearUserAvailabilityResult(
            availability=UserAvailabilitySnapshot(user_id=100),
            scope=scope,
            weekly_windows_deleted=1,
            overrides_deleted=1,
            profile_deleted=False,
        )
        not_cleared = ClearUserAvailabilityResult(
            availability=UserAvailabilitySnapshot(user_id=100),
            scope=scope,
            weekly_windows_deleted=0,
            overrides_deleted=0,
            profile_deleted=False,
        )
        assert formatting.format_availability_cleared_message(result=cleared)
        assert formatting.format_availability_cleared_message(result=not_cleared) == (
            formatting.format_availability_nothing_to_clear_message(scope=scope)
        )

    assert (
        formatting.format_mention_availability_redirect_message(action="edit")
        == "Please use `/availability` and click **Edit Weekly** to edit your recurring weekly schedule."
    )
    assert (
        formatting.format_mention_availability_redirect_message(action="special")
        == "Please use `/availability` and click **Edit Special** to manage special hours and one-time dates."
    )
    assert (
        formatting.format_mention_availability_redirect_message(action="clear")
        == "Please use `/availability` and click **Clear** to clear your saved availability."
    )
    assert (
        formatting.format_mention_availability_redirect_message(action="pause")
        == "Please use `/availability` and click **Pause** to pause your availabilities."
    )
    assert (
        formatting.format_mention_availability_redirect_message(action="unpause")
        == "Please use `/availability` and click **Unpause** to resume your availabilities."
    )
    assert (
        formatting.format_mention_availability_redirect_message(action="view")
        == "Please use `/availability` to view and manage your availability."
    )


def test_format_availability_pause_toggle_confirmation_and_refresh_failure() -> None:
    snap_paused = UserAvailabilitySnapshot(user_id=100, is_paused=True)
    snap_unpaused = UserAvailabilitySnapshot(user_id=100, is_paused=False)

    self_expected = {
        AvailabilityPauseOutcome.PAUSED: "Paused your availabilities.",
        AvailabilityPauseOutcome.ALREADY_PAUSED: "Your availabilities are already paused.",
        AvailabilityPauseOutcome.UNPAUSED: "Unpaused your availabilities.",
        AvailabilityPauseOutcome.NOT_PAUSED: "Your availabilities are not currently paused.",
        AvailabilityPauseOutcome.NO_AVAILABILITY: "You haven't set any availability yet.",
    }
    admin_expected = {
        AvailabilityPauseOutcome.PAUSED: "Paused <@222>'s availabilities.",
        AvailabilityPauseOutcome.ALREADY_PAUSED: "<@222>'s availabilities are already paused.",
        AvailabilityPauseOutcome.UNPAUSED: "Unpaused <@222>'s availabilities.",
        AvailabilityPauseOutcome.NOT_PAUSED: "<@222>'s availabilities are not currently paused.",
        AvailabilityPauseOutcome.NO_AVAILABILITY: "<@222> hasn't set their availability yet.",
    }

    assert set(self_expected) == set(AvailabilityPauseOutcome)
    for outcome in AvailabilityPauseOutcome:
        snap = (
            snap_paused
            if outcome in {AvailabilityPauseOutcome.PAUSED, AvailabilityPauseOutcome.ALREADY_PAUSED}
            else snap_unpaused
        )
        self_res = UpdateAvailabilityPauseResult(user_id=100, availability=snap, outcome=outcome)
        assert formatting.format_availability_pause_toggle_confirmation(result=self_res) == self_expected[outcome]

        admin_res = UpdateAvailabilityPauseResult(user_id=222, availability=snap, outcome=outcome)
        assert (
            formatting.format_availability_pause_toggle_confirmation(result=admin_res, target_user_id=222)
            == admin_expected[outcome]
        )

    assert formatting.format_availability_display_update_failed_message(
        confirmation="Paused your availabilities.",
        changed=True,
        is_self=True,
    ) == ("Paused your availabilities.\n(Your availability was updated, but I couldn't refresh the card above.)")
    assert formatting.format_availability_display_update_failed_message(
        confirmation="Paused <@222>'s availabilities.",
        changed=True,
        is_self=False,
    ) == ("Paused <@222>'s availabilities.\n(Their availability was updated, but I couldn't refresh the card above.)")
    assert formatting.format_availability_display_update_failed_message(
        confirmation="Your availabilities are already paused.",
        changed=False,
        is_self=True,
    ) == ("Your availabilities are already paused.\n(I couldn't refresh the card above.)")


def test_format_availability_edit_confirmation_helpers() -> None:
    now_utc = datetime(2026, 12, 10, 18, 0, tzinfo=UTC)
    la_tz = get_timezone_info(iana="America/Los_Angeles", curr_time=now_utc)

    # Weekly populated (grouped + all day) & empty
    weekly_windows = (
        LocalAvailabilityWindow(0, 1080, 1380),
        LocalAvailabilityWindow(1, 1080, 1380),
        LocalAvailabilityWindow(5, 0, MINUTES_PER_DAY),
    )
    prepared_weekly = PreparedWeeklyAvailability(
        timezone_info=la_tz,
        weekly_windows=weekly_windows,
        total_weekly_minutes=2040,
    )
    assert (
        formatting.format_availability_edit_confirm_header(prepared=prepared_weekly) == "## Confirm Weekly Availability"
    )
    weekly_preview = formatting.format_availability_edit_preview_body(prepared=prepared_weekly)
    assert "Times in `America/Los_Angeles` (`UTC-08:00`)" in weekly_preview
    assert "/week" not in weekly_preview
    assert "- **Mon-Tue:** 6:00 PM - 11:00 PM" in weekly_preview
    assert "- **Sat:** All day" in weekly_preview
    assert "replace your weekly availability" in formatting.format_availability_edit_confirm_prompt(
        prepared=prepared_weekly
    )
    assert "Weekly availability update cancelled" in formatting.format_availability_edit_cancelled_message(
        prepared=prepared_weekly
    )
    assert "Weekly availability confirmation timed out" in formatting.format_availability_edit_timeout_message(
        prepared=prepared_weekly
    )

    prepared_weekly_empty = PreparedWeeklyAvailability(
        timezone_info=la_tz,
        weekly_windows=(),
        total_weekly_minutes=0,
    )
    empty_weekly_preview = formatting.format_availability_edit_preview_body(prepared=prepared_weekly_empty)
    assert "clear your weekly availability" in empty_weekly_preview
    assert "\u2014" not in empty_weekly_preview
    assert "clear your recurring weekly availability" in formatting.format_availability_edit_confirm_prompt(
        prepared=prepared_weekly_empty
    )

    # Weekly confirmed messages (saved, unchanged, cleared with/without special, already empty)
    assert (
        formatting.format_availability_edit_confirmed_message(
            prepared=prepared_weekly,
            result=SaveAvailabilityResult(
                availability=UserAvailabilitySnapshot(user_id=100),
                timezone_info=la_tz,
                weekly_windows=weekly_windows,
                active_overrides=(),
                total_weekly_minutes=2040,
                changed=True,
            ),
        )
        == "Weekly availability saved."
    )
    assert formatting.format_availability_edit_confirmed_message(
        prepared=prepared_weekly,
        result=SaveAvailabilityResult(
            availability=UserAvailabilitySnapshot(user_id=100, is_paused=True),
            timezone_info=la_tz,
            weekly_windows=weekly_windows,
            active_overrides=(),
            total_weekly_minutes=2040,
            changed=True,
        ),
    ) == (
        "Weekly availability saved.\n"
        "Your availabilities are currently paused. Click **Unpause** on your availability card to resume."
    )
    assert (
        formatting.format_availability_edit_confirmed_message(
            prepared=prepared_weekly,
            result=SaveAvailabilityResult(
                availability=UserAvailabilitySnapshot(user_id=100),
                timezone_info=la_tz,
                weekly_windows=weekly_windows,
                active_overrides=(),
                total_weekly_minutes=2040,
                changed=False,
            ),
        )
        == "Your recurring weekly availability is unchanged."
    )
    ov_add = AvailabilityOverride(
        date(2026, 12, 18),
        AvailabilityOverrideMode.ADD,
        (OverrideAvailabilityWindow(1080, 1200),),
    )
    assert (
        formatting.format_availability_edit_confirmed_message(
            prepared=prepared_weekly_empty,
            result=SaveAvailabilityResult(
                availability=UserAvailabilitySnapshot(user_id=100, overrides=(ov_add,)),
                timezone_info=la_tz,
                weekly_windows=(),
                active_overrides=(ov_add,),
                total_weekly_minutes=0,
                changed=True,
            ),
        )
        == "Cleared your recurring weekly availability. Your active special hours are still saved."
    )
    assert (
        formatting.format_availability_edit_confirmed_message(
            prepared=prepared_weekly_empty,
            result=SaveAvailabilityResult(
                availability=UserAvailabilitySnapshot(user_id=100),
                timezone_info=la_tz,
                weekly_windows=(),
                active_overrides=(),
                total_weekly_minutes=0,
                changed=True,
            ),
        )
        == "Cleared your recurring weekly availability."
    )
    assert (
        formatting.format_availability_edit_confirmed_message(
            prepared=prepared_weekly_empty,
            result=SaveAvailabilityResult(
                availability=UserAvailabilitySnapshot(user_id=100),
                timezone_info=la_tz,
                weekly_windows=(),
                active_overrides=(),
                total_weekly_minutes=0,
                changed=False,
            ),
        )
        == "Your recurring weekly availability is already empty."
    )

    # Special populated (Add, Replace, Day off, All day, 24h) + truncation + empty
    special_overrides = (
        ov_add,
        AvailabilityOverride(
            date(2026, 12, 19),
            AvailabilityOverrideMode.REPLACE,
            (OverrideAvailabilityWindow(480, 480 + MINUTES_PER_DAY),),
        ),
        AvailabilityOverride(
            date(2026, 12, 20),
            AvailabilityOverrideMode.REPLACE,
            (OverrideAvailabilityWindow(0, MINUTES_PER_DAY),),
        ),
        AvailabilityOverride(date(2026, 12, 24), AvailabilityOverrideMode.REPLACE, ()),
        AvailabilityOverride(date(2026, 12, 25), AvailabilityOverrideMode.REPLACE, ()),
    )
    prepared_special = PreparedSpecialAvailability(timezone_info=la_tz, overrides=special_overrides)
    assert formatting.format_availability_edit_confirm_header(prepared=prepared_special) == "## Confirm Special Hours"
    special_preview = formatting.format_availability_edit_preview_body(prepared=prepared_special)
    assert "Times in `America/Los_Angeles` (`UTC-08:00`)" in special_preview
    assert "- **Dec 18** (Add): 6:00 PM - 8:00 PM" in special_preview
    assert "- **Dec 19** (Replace): 8:00 AM for 24h" in special_preview
    assert "- **Dec 20** (Replace): All day" in special_preview
    assert "- **Dec 24-25** (Day off)" in special_preview
    assert "replace your special hours" in formatting.format_availability_edit_confirm_prompt(prepared=prepared_special)
    assert "Special hours update cancelled" in formatting.format_availability_edit_cancelled_message(
        prepared=prepared_special
    )
    assert "Special hours confirmation timed out" in formatting.format_availability_edit_timeout_message(
        prepared=prepared_special
    )

    # Truncation over max_lines
    many_overrides = tuple(
        AvailabilityOverride(
            date(2026, 12, 11) + timedelta(days=idx * 2),
            AvailabilityOverrideMode.REPLACE,
            (),
        )
        for idx in range(formatting.AVAILABILITY_MAX_FEEDBACK_LINES + 3)
    )
    truncated_special = formatting.format_availability_edit_preview_body(
        prepared=PreparedSpecialAvailability(timezone_info=la_tz, overrides=many_overrides),
    )
    assert "-# ...and 3 more entries." in truncated_special

    prepared_special_empty = PreparedSpecialAvailability(timezone_info=la_tz, overrides=())
    empty_special_preview = formatting.format_availability_edit_preview_body(prepared=prepared_special_empty)
    assert "clear all your special hours" in empty_special_preview
    assert "\u2014" not in empty_special_preview
    assert "clear all your special hours" in formatting.format_availability_edit_confirm_prompt(
        prepared=prepared_special_empty
    )

    # Special confirmed messages
    assert (
        formatting.format_availability_edit_confirmed_message(
            prepared=prepared_special,
            result=SaveAvailabilityResult(
                availability=UserAvailabilitySnapshot(user_id=100, overrides=special_overrides),
                timezone_info=la_tz,
                weekly_windows=(),
                active_overrides=special_overrides,
                total_weekly_minutes=0,
                changed=True,
            ),
        )
        == "Special hours saved."
    )
    assert (
        formatting.format_availability_edit_confirmed_message(
            prepared=prepared_special,
            result=SaveAvailabilityResult(
                availability=UserAvailabilitySnapshot(user_id=100, overrides=special_overrides),
                timezone_info=la_tz,
                weekly_windows=(),
                active_overrides=special_overrides,
                total_weekly_minutes=0,
                changed=False,
            ),
        )
        == "Your special hours are unchanged."
    )
    assert (
        formatting.format_availability_edit_confirmed_message(
            prepared=prepared_special_empty,
            result=SaveAvailabilityResult(
                availability=UserAvailabilitySnapshot(user_id=100),
                timezone_info=la_tz,
                weekly_windows=(),
                active_overrides=(),
                total_weekly_minutes=0,
                changed=True,
            ),
        )
        == "Cleared all your special hours."
    )
    assert (
        formatting.format_availability_edit_confirmed_message(
            prepared=prepared_special_empty,
            result=SaveAvailabilityResult(
                availability=UserAvailabilitySnapshot(user_id=100),
                timezone_info=la_tz,
                weekly_windows=(),
                active_overrides=(),
                total_weekly_minutes=0,
                changed=False,
            ),
        )
        == "You don't have any active special hours to update."
    )


def test_format_availability_errors_exhaustive_and_safe() -> None:
    assert formatting.format_availability_error_message(error=AvailabilityError.guild_only()) == GUILD_ONLY_ERROR

    for issue_code in AvailabilityParseIssueCode:
        issue = AvailabilityParseIssue(
            line_number=2,
            raw_line="Dec 18 @everyone `bad`",
            code=issue_code,
            token="@everyone `bad`",
            start_token="9",
            end_token="2am",
            suggested_range="9pm-2am",
            resolved_date=date(2026, 12, 18),
            limit=90,
            actual_count=95,
        )
        msg = formatting.format_availability_parse_issue(issue=issue)
        assert msg.startswith("Line 2: ")
        assert "@everyone" not in msg
        assert "\u2014" not in msg

    many_issues = tuple(
        AvailabilityParseIssue(
            line_number=i + 1,
            raw_line=f"bad line {i}",
            code=AvailabilityParseIssueCode.SYNTAX_ERROR,
            token=f"tok{i}",
        )
        for i in range(formatting.AVAILABILITY_MAX_DISPLAY_ISSUES + 3)
    )
    many_msg = formatting.format_availability_error_message(
        error=AvailabilityError.invalid_schedule(issues=many_issues)
    )
    assert "...and 3 more issues." in many_msg

    sample_contexts: dict[AvailabilityErrorCode, AvailabilityErrorContext] = {
        AvailabilityErrorCode.INPUT_TOO_LONG: AvailabilityErrorContext(limit=1000, actual_count=1200),
        AvailabilityErrorCode.TOO_MANY_RULES: AvailabilityErrorContext(limit=50, actual_count=55),
        AvailabilityErrorCode.TOO_MANY_OVERRIDE_DATES: AvailabilityErrorContext(limit=60, actual_count=65),
        AvailabilityErrorCode.INVALID_SCHEDULE: AvailabilityErrorContext(issues=many_issues[:1]),
        AvailabilityErrorCode.INVALID_FIND_TIME: AvailabilityErrorContext(
            find_reason=AvailabilityFindTimeReason.MISSING_TIME,
            token="@everyone",
        ),
        AvailabilityErrorCode.TIMEZONE_REQUIRED: AvailabilityErrorContext(user_id="100"),
        AvailabilityErrorCode.BOT_TARGET: AvailabilityErrorContext(user_id="999", action="view"),
        AvailabilityErrorCode.MEMBER_NOT_FOUND: AvailabilityErrorContext(user_id="333", action="view"),
        AvailabilityErrorCode.OVERRIDE_CAPACITY_REACHED: AvailabilityErrorContext(
            limit=60, current_count=58, actual_count=5
        ),
        AvailabilityErrorCode.INVALID_CLEAR_SCOPE: AvailabilityErrorContext(token="@here"),
        AvailabilityErrorCode.PARSE_UNEXPECTED_ARGS: AvailabilityErrorContext(action="help"),
        AvailabilityErrorCode.PARSE_UNKNOWN_ACTION: AvailabilityErrorContext(action="foo", token="@everyone"),
        AvailabilityErrorCode.PARSE_MULTIPLE_TARGETS: AvailabilityErrorContext(action="view"),
        AvailabilityErrorCode.PARSE_ROLE_TARGET: AvailabilityErrorContext(action="view"),
        AvailabilityErrorCode.PARSE_MASS_MENTION_TARGET: AvailabilityErrorContext(action="view"),
        AvailabilityErrorCode.PARSE_INVALID_TARGET_USAGE: AvailabilityErrorContext(action="view"),
    }
    assert set(sample_contexts) == set(AvailabilityErrorCode)
    for code, context in sample_contexts.items():
        rendered = formatting.format_availability_error_message(
            error=AvailabilityError(code=code, context=context),
        )
        assert rendered
        if code is not AvailabilityErrorCode.PARSE_MASS_MENTION_TARGET:
            assert "@everyone" not in rendered
            assert "@here" not in rendered

    for reason in AvailabilityFindTimeReason:
        err = AvailabilityError.invalid_find_time(
            reason=reason,
            token="@everyone @here",
            resolved_date=date(2026, 12, 12),
            limit=90,
            actual_count=201,
        )
        rendered = formatting.format_availability_error_message(error=err)
        assert rendered
        assert "@everyone" not in rendered
        assert "@here" not in rendered
        assert "``" not in rendered

        for empty_token in (None, "   "):
            no_tok_err = AvailabilityError.invalid_find_time(
                reason=reason,
                token=empty_token,
                resolved_date=date(2026, 12, 12),
                limit=90,
                actual_count=201,
            )
            no_tok_rendered = formatting.format_availability_error_message(error=no_tok_err)
            assert no_tok_rendered
            assert "``" not in no_tok_rendered

    assert "specify a duration after `in`" in formatting.format_availability_error_message(
        error=AvailabilityError.invalid_find_time(
            reason=AvailabilityFindTimeReason.MISSING_DURATION,
            token="in",
        ),
    )
    assert "relative time `in in`" in formatting.format_availability_error_message(
        error=AvailabilityError.invalid_find_time(
            reason=AvailabilityFindTimeReason.INVALID_DURATION,
            token="in",
        ),
    )
    assert "Could not understand that relative time" in formatting.format_availability_error_message(
        error=AvailabilityError.invalid_find_time(
            reason=AvailabilityFindTimeReason.INVALID_DURATION,
            token=None,
        ),
    )

    assert "more than 1 day ahead" in formatting.format_availability_error_message(
        error=AvailabilityError.invalid_find_time(
            reason=AvailabilityFindTimeReason.OUT_OF_RANGE,
            token="Dec 12 3pm",
            limit=1,
        ),
    )
    assert "more than 90 days ahead" in formatting.format_availability_error_message(
        error=AvailabilityError.invalid_find_time(
            reason=AvailabilityFindTimeReason.OUT_OF_RANGE,
            token="Dec 12 3pm",
            limit=90,
        ),
    )
    assert "more than 1 day ahead" in formatting.format_availability_error_message(
        error=AvailabilityError.invalid_find_time(
            reason=AvailabilityFindTimeReason.DURATION_TOO_LONG,
            token="2 days",
            limit=1,
        ),
    )
    assert "more than 1 day ahead" in formatting.format_availability_parse_issue(
        issue=AvailabilityParseIssue(
            line_number=1,
            raw_line="Dec 20 off",
            code=AvailabilityParseIssueCode.DATE_OUT_OF_RANGE,
            token="Dec 20",
            limit=1,
        ),
    )

    for limit_secs, expected_phrase in (
        (60, "at least 1 minute"),
        (120, "at least 2 minutes"),
        (30, "at least 30 seconds"),
        (1, "at least 1 second"),
    ):
        assert expected_phrase in formatting.format_availability_error_message(
            error=AvailabilityError.invalid_find_time(
                reason=AvailabilityFindTimeReason.DURATION_TOO_SHORT,
                token="10s",
                limit=limit_secs,
            ),
        )

    assert "finding available members" in formatting.format_availability_error_message(
        error=AvailabilityError.timezone_required(user_id=100, action="find"),
    )
    for override_action in ("slot_assign", "slot_unassign"):
        override_tz_msg = formatting.format_availability_error_message(
            error=AvailabilityError.timezone_required(user_id=100, action=override_action),
        )
        assert "before specifying a `when` time." in override_tz_msg
        assert "\u2014" not in override_tz_msg
    assert "managing your availability" in formatting.format_availability_error_message(
        error=AvailabilityError.timezone_required(user_id=100),
    )

    with pytest.raises(TypeError):
        formatting.format_availability_error_message(
            error=AvailabilityError(
                code=AvailabilityErrorCode.INVALID_FIND_TIME,
                context=AvailabilityErrorContext(),
            )
        )
