from collections.abc import Sequence
from datetime import date
from typing import Final, assert_never

from data.config.constants import DEFAULT_EMBED_COLOR
from services.availability.errors import (
    AvailabilityError,
    AvailabilityErrorCode,
    AvailabilityErrorContext,
    AvailabilityFindTimeReason,
    AvailabilityParseIssue,
    AvailabilityParseIssueCode,
)
from services.availability.intervals import group_consecutive_overrides, group_identical_schedule_days
from services.availability.mention_parser import AvailabilityMentionAction
from services.availability.parser import format_day_group_label, format_minute_12h, format_schedule_for_editor
from services.availability.special_parser import (
    format_override_window_12h,
    format_special_date_range_label,
    format_special_schedule_for_editor,
)
from services.availability.types import (
    AVAILABILITY_OVERRIDE_MAX_HORIZON_DAYS,
    MAX_FIND_WHEN_INPUT_LENGTH,
    MAX_SCHEDULE_INPUT_LENGTH,
    MAX_SCHEDULE_RULES,
    MAX_SPECIAL_DATE_RANGE_DAYS,
    MIN_FIND_OFFSET_SECONDS,
    MINUTES_PER_DAY,
    MONTH_ABBREVS,
    USER_MAX_AVAILABILITY_OVERRIDES,
    WEEKDAY_ABBREVS,
    AvailabilityClearScope,
    AvailabilityOverrideMode,
    ClearUserAvailabilityResult,
    EffectiveAvailabilityView,
    OverrideAvailabilityWindow,
    PreparedAvailabilityEdit,
    PreparedWeeklyAvailability,
    ProjectedDisplayDay,
    ProjectedDisplayWindow,
    SaveAvailabilityResult,
    SpecialOverrideDateFeedback,
    UpdateSpecialOverrideModesResult,
    UpsertSpecialAvailabilityResult,
    UserAvailabilityState,
    require_non_negative_int,
    require_positive_int,
)
from services.errors import CommonErrorCode, EmptyErrorContext
from utils.constants import GUILD_ONLY_ERROR
from utils.text import (
    escape_discord_text,
    format_code_preview,
    format_discord_timestamp,
    format_english_list,
    normalize_single_line,
)

AVAILABILITY_EMBED_COLOR: Final[int] = DEFAULT_EMBED_COLOR.hex_value
AVAILABILITY_VIEW_TIMEOUT_SECONDS: Final[float] = 300.0
AVAILABILITY_CONFIRM_TIMEOUT_SECONDS: Final[float] = 60.0
AVAILABILITY_MODAL_TIMEOUT_SECONDS: Final[float] = 300.0
AVAILABILITY_MAX_DISPLAY_ISSUES: Final[int] = 8
AVAILABILITY_MAX_FURTHER_SPECIAL_LINES: Final[int] = 10
AVAILABILITY_MAX_FEEDBACK_LINES: Final[int] = 12


def format_weekly_hours_total(*, total_minutes: int) -> str:
    """Formats a non-negative total minute count cleanly (e.g. `0m`, `30m`, `2h`, `25h 30m`)."""
    minutes_int = require_non_negative_int(value=total_minutes, name="total_minutes")
    hours, rem = divmod(minutes_int, 60)
    if hours == 0:
        return f"{rem}m"
    if rem == 0:
        return f"{hours}h"
    return f"{hours}h {rem}m"


def format_compact_minute_12h(*, minute: int) -> str:
    """Formats a minute-of-day (`0..1440`) compactly in 12-hour notation (`2am`, `11:30am`)."""
    return format_minute_12h(minute=minute).replace(":00", "").replace(" ", "").lower()


def format_display_window_12h(*, window: ProjectedDisplayWindow, compact: bool = False) -> str:
    """Formats a projected display window (`[start_minute, end_minute)`) in 12-hour notation."""
    if compact:
        start_label = format_compact_minute_12h(minute=window.start_minute)
        end_label = format_compact_minute_12h(minute=window.end_minute)
        return f"{start_label}-{end_label}"
    return f"{format_minute_12h(minute=window.start_minute)} - {format_minute_12h(minute=window.end_minute)}"


def format_projected_day_entry(
    *,
    day: ProjectedDisplayDay,
    reference_date: date | None = None,
) -> str:
    """Formats a two-line projected calendar date entry for `AvailabilityView`."""
    weekday = WEEKDAY_ABBREVS[day.display_date.weekday()]
    month = MONTH_ABBREVS[day.display_date.month - 1]
    label = f"{weekday}, {month} {day.display_date.day}"

    header_parts = [f"**{label}**"]
    if reference_date is not None and day.display_date == reference_date:
        header_parts.append("· Today")
    if day.is_special:
        header_parts.append("*(special)*")
    header_line = " ".join(header_parts)

    if day.is_empty:
        body_line = "Day off" if day.is_special else "Unavailable"
    elif day.is_all_day:
        body_line = "`All day`"
    else:
        body_line = "  ".join(f"**`{format_display_window_12h(window=w, compact=True)}`**" for w in day.windows)

    return f"{header_line}\n{body_line}"


def format_effective_availability_days(
    *,
    days: Sequence[ProjectedDisplayDay],
    reference_date: date | None = None,
) -> str:
    """Formats projected effective availability days as spaced two-line entries."""
    return "\n\n".join(format_projected_day_entry(day=day, reference_date=reference_date) for day in days)


def format_further_special_days(
    *,
    days: Sequence[ProjectedDisplayDay],
    max_lines: int = AVAILABILITY_MAX_FURTHER_SPECIAL_LINES,
    reference_date: date | None = None,
) -> str:
    """Formats upcoming special-date entries beyond the primary horizon, capping displayed entries."""
    cap = require_positive_int(value=max_lines, name="max_lines")
    shown = [format_projected_day_entry(day=day, reference_date=reference_date) for day in days[:cap]]
    remaining = len(days) - len(shown)
    if remaining > 0:
        noun = "date" if remaining == 1 else "dates"
        shown.append(f"-# ...and {remaining} more upcoming special {noun}.")
    return "\n\n".join(shown)


def format_availability_timezone_label(*, view: EffectiveAvailabilityView) -> str:
    """Formats the compact timezone label (`UTC` or `PST (UTC-08:00)`) without leaking target IANA zones."""
    if view.forced_utc or not view.viewer_has_timezone:
        return "UTC"
    tz = view.display_timezone
    if tz.iana == "UTC" or tz.abbreviation == "UTC":
        return "UTC"
    if tz.abbreviation and not tz.abbreviation.startswith(("+", "-")):
        return f"{tz.abbreviation} ({tz.utc_offset})"
    return tz.utc_offset


def format_availability_view_header(
    *,
    view: EffectiveAvailabilityView,
    is_ephemeral: bool,
    target_display_name: str | None = None,
    days: int | None = None,
    note: str | None = None,
) -> str:
    """Formats the card header for an `AvailabilityView` with optional horizon and transient status note."""
    horizon_suffix = ""
    if days is not None:
        days_count = require_positive_int(value=days, name="days")
        day_noun = "day" if days_count == 1 else "days"
        horizon_suffix = f" for the next {days_count} {day_noun}"
    avail_noun = "availability" if horizon_suffix else "Availability"

    if view.is_self and is_ephemeral:
        heading = f"## Your {avail_noun}{horizon_suffix}"
    else:
        cleaned = normalize_single_line(text=target_display_name) if isinstance(target_display_name, str) else None
        if cleaned is not None:
            heading = f"## {escape_discord_text(text=cleaned, escape_brackets=True)}'s {avail_noun}{horizon_suffix}"
        else:
            heading = f"## User {view.target_user_id}'s {avail_noun}{horizon_suffix}"
    if note:
        return f"{heading}\n{note}"
    return heading


def format_availability_not_set_message(*, target_user_id: int) -> str:
    """Formats the plain non-pinging notice when a user has not set any availability yet."""
    return f"<@{target_user_id}> hasn't set their availability yet."


def format_availability_view_empty_body(
    *,
    view: EffectiveAvailabilityView,
    is_ephemeral: bool,
) -> str:
    """Formats the empty-state body of an `AvailabilityView` while protecting target timezone privacy."""
    not_set_message = format_availability_not_set_message(target_user_id=view.target_user_id)
    if not view.is_self:
        return not_set_message

    if not view.target_has_timezone:
        if is_ephemeral:
            return (
                "You haven't set a timezone yet.\n"
                "Use `/settings timezone <timezone>` first, then run `/availability edit` to set your hours."
            )
        return f"{not_set_message}\nUse `/settings timezone <timezone>` and `/availability edit` to get started."

    if is_ephemeral:
        return (
            "You haven't set any availability yet.\n"
            "Use `/availability edit` for weekly hours or `/availability special add` for specific dates."
        )
    return not_set_message


def format_availability_view_footer(*, view: EffectiveAvailabilityView) -> str | None:
    """Formats the muted footer line with display timezone and optional last-updated timestamp."""
    if not view.target_has_availability:
        return None
    parts = [f"Times shown in {format_availability_timezone_label(view=view)}"]
    if view.updated_at is not None:
        parts.append(f"Updated {format_discord_timestamp(timestamp=view.updated_at, style='R')}")
    return f"-# {' · '.join(parts)}"


def format_weekly_saved_message(*, result: SaveAvailabilityResult) -> str:
    """Formats the ephemeral confirmation text after saving recurring weekly availability."""
    tz = result.timezone_info
    if not result.weekly_windows:
        if result.changed:
            if result.active_overrides:
                return "Cleared your recurring weekly availability. Your active special hours are still saved."
            return "Cleared your recurring weekly availability."
        return "Your recurring weekly availability is already empty."

    formatted = format_schedule_for_editor(windows=result.weekly_windows)
    total_label = format_weekly_hours_total(total_minutes=result.total_weekly_minutes)
    if result.changed:
        header = f"Saved your recurring weekly availability (`{tz.iana}`, `{tz.utc_offset}`, **{total_label}**/week):"
    else:
        header = (
            f"Your recurring weekly availability is unchanged (`{tz.iana}`, `{tz.utc_offset}`, **{total_label}**/week):"
        )
    return f"{header}\n```text\n{formatted}\n```"


def format_special_replaced_message(*, result: SaveAvailabilityResult) -> str:
    """Formats the ephemeral confirmation text after replacing all special-date overrides."""
    tz = result.timezone_info
    if not result.active_overrides:
        if result.changed:
            return "Cleared all your special hours."
        return "You don't have any active special hours to update."

    formatted = format_special_schedule_for_editor(
        overrides=result.active_overrides,
        reference_date=tz.local_time.date(),
    )
    lines = formatted.splitlines()
    if len(lines) > AVAILABILITY_MAX_FEEDBACK_LINES:
        remaining = len(lines) - AVAILABILITY_MAX_FEEDBACK_LINES
        noun = "entry" if remaining == 1 else "entries"
        formatted = "\n".join([*lines[:AVAILABILITY_MAX_FEEDBACK_LINES], f"...and {remaining} more {noun}."])

    header = (
        f"Saved your special hours (`{tz.iana}`, `{tz.utc_offset}`):"
        if result.changed
        else f"Your special hours are unchanged (`{tz.iana}`, `{tz.utc_offset}`):"
    )
    return f"{header}\n```text\n{formatted}\n```"


def format_availability_edit_confirm_header(*, prepared: PreparedAvailabilityEdit) -> str:
    """Formats the heading for `AvailabilityEditConfirmView`."""
    if isinstance(prepared, PreparedWeeklyAvailability):
        return "## Confirm Weekly Availability"
    return "## Confirm Special Hours"


def format_availability_edit_preview_body(
    *,
    prepared: PreparedAvailabilityEdit,
    max_lines: int = AVAILABILITY_MAX_FEEDBACK_LINES,
) -> str:
    """Formats the preview of new hours (without previous hours) for `AvailabilityEditConfirmView`."""
    tz = prepared.timezone_info
    if isinstance(prepared, PreparedWeeklyAvailability):
        if not prepared.weekly_windows:
            return (
                f"Times in `{tz.iana}` (`{tz.utc_offset}`)\n"
                "*(No recurring weekly hours — this will clear your weekly availability.)*"
            )
        lines = [f"Times in `{tz.iana}` (`{tz.utc_offset}`)"]
        for group in group_identical_schedule_days(windows=prepared.weekly_windows):
            day_label = format_day_group_label(days=group.days)
            if group.ranges == ((0, MINUTES_PER_DAY),):
                ranges_text = "All day"
            else:
                ranges_text = ", ".join(
                    f"{format_minute_12h(minute=start)} - {format_minute_12h(minute=end)}"
                    for start, end in group.ranges
                )
            lines.append(f"- **{day_label}:** {ranges_text}")
        return "\n".join(lines)

    if not prepared.overrides:
        return (
            f"Times in `{tz.iana}` (`{tz.utc_offset}`)\n*(No special hours — this will clear all your special hours.)*"
        )

    cap = require_positive_int(value=max_lines, name="max_lines")
    ref_date = tz.local_time.date()
    groups = group_consecutive_overrides(
        overrides=prepared.overrides,
        max_run_days=MAX_SPECIAL_DATE_RANGE_DAYS,
    )
    lines = [f"Times in `{tz.iana}` (`{tz.utc_offset}`)"]
    for group in groups[:cap]:
        date_label = format_special_date_range_label(
            start_date=group.start_date,
            end_date=group.end_date,
            reference_date=ref_date,
        )
        if group.is_day_off:
            lines.append(f"- **{date_label}** (Day off)")
            continue
        mode_label = "Add" if group.override_mode == AvailabilityOverrideMode.ADD else "Replace"
        if group.windows == (OverrideAvailabilityWindow(start_minute=0, end_minute=MINUTES_PER_DAY),):
            windows_text = "All day"
        else:
            windows_text = ", ".join(format_override_window_12h(window=w) for w in group.windows)
        lines.append(f"- **{date_label}** ({mode_label}): {windows_text}")

    remaining = len(groups) - min(len(groups), cap)
    if remaining > 0:
        noun = "entry" if remaining == 1 else "entries"
        lines.append(f"-# ...and {remaining} more {noun}.")
    return "\n".join(lines)


def format_availability_edit_confirm_prompt(*, prepared: PreparedAvailabilityEdit) -> str:
    """Formats the confirmation prompt shown above the Confirm/Cancel buttons."""
    if isinstance(prepared, PreparedWeeklyAvailability):
        if prepared.weekly_windows:
            return "Please confirm to replace your weekly availability with these hours."
        return "Please confirm to clear your recurring weekly availability."
    if prepared.overrides:
        return "Please confirm to replace your special hours with these entries."
    return "Please confirm to clear all your special hours."


def format_availability_edit_confirmed_message(
    *,
    prepared: PreparedAvailabilityEdit,
    result: SaveAvailabilityResult,
) -> str:
    """Formats the resolved status message after confirming a weekly or special-hours edit."""
    if isinstance(prepared, PreparedWeeklyAvailability):
        if not prepared.weekly_windows:
            if result.changed:
                if result.active_overrides:
                    return "Cleared your recurring weekly availability. Your active special hours are still saved."
                return "Cleared your recurring weekly availability."
            return "Your recurring weekly availability is already empty."
        return "Weekly availability saved." if result.changed else "Your recurring weekly availability is unchanged."

    if not prepared.overrides:
        if result.changed:
            return "Cleared all your special hours."
        return "You don't have any active special hours to update."
    return "Special hours saved." if result.changed else "Your special hours are unchanged."


def format_availability_edit_cancelled_message(*, prepared: PreparedAvailabilityEdit) -> str:
    """Formats the resolved status message after cancelling a weekly or special-hours edit."""
    if isinstance(prepared, PreparedWeeklyAvailability):
        return "Weekly availability update cancelled. No changes were made."
    return "Special hours update cancelled. No changes were made."


def format_availability_edit_timeout_message(*, prepared: PreparedAvailabilityEdit) -> str:
    """Formats the resolved status message when a weekly or special-hours edit confirmation times out."""
    if isinstance(prepared, PreparedWeeklyAvailability):
        return "Weekly availability confirmation timed out. No changes were made."
    return "Special hours confirmation timed out. No changes were made."


def _format_effective_ranges_summary(*, feedback: SpecialOverrideDateFeedback) -> str:
    if not feedback.effective_ranges:
        return "Unavailable"
    if feedback.effective_ranges == ((0, MINUTES_PER_DAY),):
        return "All day"
    return ", ".join(
        f"{format_minute_12h(minute=start)} - {format_minute_12h(minute=end)}"
        for start, end in feedback.effective_ranges
    )


def format_special_override_feedback_lines(
    *,
    feedback: Sequence[SpecialOverrideDateFeedback],
    reference_date: date | None = None,
    max_lines: int = AVAILABILITY_MAX_FEEDBACK_LINES,
) -> str:
    """Formats effective local hours per affected date with mode badges and redundant-ADD notes."""
    cap = require_positive_int(value=max_lines, name="max_lines")
    lines: list[str] = []
    for entry in feedback[:cap]:
        ov = entry.override
        date_label = format_special_date_range_label(
            start_date=ov.override_date,
            end_date=ov.override_date,
            reference_date=reference_date,
        )
        if ov.is_day_off:
            mode_label = "Day off"
        elif ov.override_mode == AvailabilityOverrideMode.ADD:
            mode_label = "Add"
        else:
            mode_label = "Replace"

        summary = _format_effective_ranges_summary(feedback=entry)
        line = f"- **{date_label}** ({mode_label}): {summary}"
        if entry.already_covered_by_weekly:
            line += (
                "\n  *(already covered by your regular weekly hours — switch to Replace if you meant to "
                "narrow that day)*"
            )
        lines.append(line)

    remaining = len(feedback) - len(lines)
    if remaining > 0:
        noun = "date" if remaining == 1 else "dates"
        lines.append(f"-# ...and {remaining} more updated {noun}.")
    return "\n".join(lines)


def format_special_feedback_header(
    *,
    result: UpsertSpecialAvailabilityResult | UpdateSpecialOverrideModesResult,
) -> str:
    """Formats the heading for `SpecialOverrideFeedbackView`."""
    if isinstance(result, UpsertSpecialAvailabilityResult):
        return "## Special Hours Saved" if result.changed else "## Special Hours Unchanged"
    return "## Special Hours Updated" if result.changed else "## Special Hours Unchanged"


def format_special_feedback_body(
    *,
    result: UpsertSpecialAvailabilityResult | UpdateSpecialOverrideModesResult,
) -> str:
    """Formats the timezone context, per-date effective feedback lines, and any missing-date notices."""
    tz = result.timezone_info
    ref_date = tz.local_time.date()
    lines_text = format_special_override_feedback_lines(
        feedback=result.date_feedback,
        reference_date=ref_date,
    )
    parts = [
        f"Effective local hours (`{tz.iana}`, `{tz.utc_offset}`):",
        lines_text,
    ]
    if isinstance(result, UpdateSpecialOverrideModesResult) and result.missing_dates:
        missing_labels = [
            format_special_date_range_label(
                start_date=missing_date,
                end_date=missing_date,
                reference_date=ref_date,
            )
            for missing_date in result.missing_dates
        ]
        parts.append(
            f"-# Note: Skipped {format_english_list(items=missing_labels)} because those overrides no longer exist."
        )
    return "\n".join(parts)


def format_availability_clear_prompt(
    *,
    scope: AvailabilityClearScope,
    state: UserAvailabilityState,
) -> tuple[str, str]:
    """Formats `(title, body)` for the `/availability clear` confirmation card."""
    weekly_total = format_weekly_hours_total(total_minutes=state.total_weekly_minutes)
    override_count = len(state.active_overrides)
    override_noun = "special date" if override_count == 1 else "special dates"

    match scope:
        case AvailabilityClearScope.ALL:
            parts: list[str] = []
            if state.has_weekly_windows:
                parts.append(f"your recurring weekly schedule (**{weekly_total}**/week)")
            if override_count > 0:
                parts.append(f"**{override_count}** active {override_noun}")
            target_desc = format_english_list(items=parts) if parts else "any saved availability data"
            return (
                "Clear All Availability?",
                f"Are you sure you want to permanently clear {target_desc}? This cannot be undone.",
            )
        case AvailabilityClearScope.WEEKLY:
            note = f" Your **{override_count}** active {override_noun} will be kept." if override_count > 0 else ""
            return (
                "Clear Weekly Availability?",
                f"Are you sure you want to clear your recurring weekly schedule (**{weekly_total}**/week)?{note}",
            )
        case AvailabilityClearScope.SPECIAL:
            note = (
                f" Your recurring weekly schedule (**{weekly_total}**/week) will be kept."
                if state.has_weekly_windows
                else ""
            )
            return (
                "Clear Special Hours?",
                f"Are you sure you want to clear **{override_count}** active {override_noun}?{note}",
            )
        case _:
            assert_never(scope)


def format_availability_nothing_to_clear_message(*, scope: AvailabilityClearScope) -> str:
    """Formats the message shown when a user has no saved availability to clear for `scope`."""
    match scope:
        case AvailabilityClearScope.ALL:
            return "You don't have any saved availability to clear."
        case AvailabilityClearScope.WEEKLY:
            return "You don't have any recurring weekly availability to clear."
        case AvailabilityClearScope.SPECIAL:
            return "You don't have any special hours to clear."
        case _:
            assert_never(scope)


def format_availability_cleared_message(*, result: ClearUserAvailabilityResult) -> str:
    """Formats the result message after clearing weekly, special, or all availability."""
    if not result.cleared_anything:
        return format_availability_nothing_to_clear_message(scope=result.scope)

    match result.scope:
        case AvailabilityClearScope.ALL:
            return "Cleared all your saved availability."
        case AvailabilityClearScope.WEEKLY:
            return "Cleared your recurring weekly availability."
        case AvailabilityClearScope.SPECIAL:
            return "Cleared all your special hours."
        case _:
            assert_never(result.scope)


def format_availability_display_update_failed_message(*, confirmation: str, changed: bool = True) -> str:
    """Appends a notice when a mutation succeeded but updating the parent card failed."""
    if changed:
        return f"{confirmation}\n(Your availability was updated, but I couldn't refresh the card above.)"
    return f"{confirmation}\n(I couldn't refresh the card above.)"


def format_mention_availability_redirect_message(*, action: AvailabilityMentionAction) -> str:
    """Formats the mention-command notice directing users to slash commands for availability edits."""
    if action == "edit":
        return "Please use `/availability edit` to edit your recurring weekly schedule."
    if action == "special":
        return "Please use `/availability special` to manage special hours and one-time dates."
    if action == "clear":
        return "Please use `/availability clear` to clear your saved availability."
    return "Please use `/availability` slash commands to manage your availability."


def _format_day_count(*, count: int) -> str:
    return f"{count} {'day' if count == 1 else 'days'}"


def _format_weekday_date_mismatch(*, token_preview: str | None, resolved_date: date | None) -> str:
    if token_preview is not None and resolved_date is not None:
        expected_day = WEEKDAY_ABBREVS[resolved_date.weekday()]
        return f"Weekday in `{token_preview}` does not match {resolved_date.isoformat()} ({expected_day})."
    if token_preview is not None:
        return f"Weekday does not match the calendar date in `{token_preview}`."
    return "Weekday does not match the calendar date."


def format_availability_parse_issue(*, issue: AvailabilityParseIssue) -> str:
    """Formats a single line-scoped `AvailabilityParseIssue` into clear user guidance."""
    prefix = f"Line {issue.line_number}: "
    token_preview = (format_code_preview(text=issue.token) or None) if issue.token else None
    raw_preview = (format_code_preview(text=issue.raw_line) or None) if issue.raw_line else None

    match issue.code:
        case AvailabilityParseIssueCode.EMPTY_RULE:
            return f"{prefix}Rule segment is empty (remove extra commas or semicolons)."
        case AvailabilityParseIssueCode.SYNTAX_ERROR:
            if token_preview is not None:
                return f"{prefix}Could not understand `{token_preview}`."
            if raw_preview is not None:
                return f"{prefix}Could not understand `{raw_preview}`."
            return f"{prefix}Could not understand this schedule rule."
        case AvailabilityParseIssueCode.MISSING_DAYS:
            return f"{prefix}Specify weekday(s) before the time range (e.g. `Mon-Fri 6-11pm`)."
        case AvailabilityParseIssueCode.MISSING_DATES:
            if token_preview is not None:
                return f"{prefix}Missing a date before `{token_preview}` (e.g. `Dec 18 6-11pm`)."
            return f"{prefix}Specify a calendar date before the time range (e.g. `Dec 18 6-11pm`)."
        case AvailabilityParseIssueCode.MISSING_SCHEDULE:
            return f"{prefix}Specify hours, `all day`, or `off` after the date(s) (e.g. `Dec 18 6-11pm`)."
        case AvailabilityParseIssueCode.INCOMPLETE_TIME_RANGE:
            if token_preview is not None:
                return f"{prefix}Incomplete time `{token_preview}` — include both a start and end time (e.g. `6-11pm`)."
            return f"{prefix}Incomplete time range — include both a start and end time."
        case AvailabilityParseIssueCode.INVALID_TIME_VALUE:
            if token_preview is not None:
                return f"{prefix}`{token_preview}` is not a valid clock time."
            return f"{prefix}Invalid clock time."
        case AvailabilityParseIssueCode.INVALID_GRANULARITY:
            if token_preview is not None:
                return f"{prefix}Time `{token_preview}` must use `:00` or `:30` minutes."
            return f"{prefix}Times must fall on `:00` or `:30` minute boundaries."
        case AvailabilityParseIssueCode.INVALID_START_2400:
            return f"{prefix}`24:00` can only be used as an end time; use `00:00` or `12am` to start at midnight."
        case AvailabilityParseIssueCode.MISSING_MERIDIEM:
            if token_preview is not None:
                return f"{prefix}Add `am`/`pm` or use `HH:MM` 24-hour time for `{token_preview}`."
            return f"{prefix}Add `am`/`pm` or use `HH:MM` 24-hour time."
        case AvailabilityParseIssueCode.AMBIGUOUS_MERIDIEM_RANGE:
            pair = (
                f"`{format_code_preview(text=issue.start_token)}-{format_code_preview(text=issue.end_token)}`"
                if issue.start_token and issue.end_token
                else "this range"
            )
            if issue.suggested_range:
                suggestion = format_code_preview(text=issue.suggested_range)
                return f"{prefix}Range {pair} is ambiguous; specify both `am`/`pm` (did you mean `{suggestion}`?)."
            return f"{prefix}Range {pair} is ambiguous; specify `am`/`pm` on both times."
        case AvailabilityParseIssueCode.ZERO_LENGTH_RANGE:
            return f"{prefix}Start and end times cannot be identical (use `12am-12am` or `all day` for 24 hours)."
        case AvailabilityParseIssueCode.UNAVAILABLE_KEYWORD_NOT_SUPPORTED:
            keyword = f"`{token_preview}`" if token_preview is not None else "unavailable keywords"
            return (
                f"{prefix}{keyword} is not supported in weekly schedules — simply omit days you are unavailable "
                "(or use `/availability special` for specific dates off)."
            )
        case AvailabilityParseIssueCode.WEEKDAY_NOT_ALLOWED_IN_SPECIAL:
            label = f"`{token_preview}`" if token_preview is not None else "recurring weekdays"
            return (
                f"{prefix}Recurring weekday expression {label} belongs in `/availability edit`; "
                "use specific calendar dates here (e.g. `Dec 18 6-11pm`)."
            )
        case AvailabilityParseIssueCode.AMBIGUOUS_NUMERIC_DATE:
            if token_preview is not None:
                return f"{prefix}Numeric date `{token_preview}` is ambiguous; use month names or `YYYY-MM-DD`."
            return f"{prefix}Numeric date is ambiguous; use month names or `YYYY-MM-DD`."
        case AvailabilityParseIssueCode.INVALID_CALENDAR_DATE:
            if token_preview is not None:
                return f"{prefix}`{token_preview}` is not a valid calendar date."
            return f"{prefix}Invalid calendar date."
        case AvailabilityParseIssueCode.PAST_DATE:
            date_note = f" (`{issue.resolved_date.isoformat()}`)" if issue.resolved_date is not None else ""
            if token_preview is not None:
                return f"{prefix}Date `{token_preview}`{date_note} is in the past in your timezone."
            return f"{prefix}Date{date_note} is in the past in your timezone."
        case AvailabilityParseIssueCode.DATE_OUT_OF_RANGE:
            horizon = issue.limit if issue.limit is not None else AVAILABILITY_OVERRIDE_MAX_HORIZON_DAYS
            day_label = _format_day_count(count=horizon)
            if token_preview is not None:
                return f"{prefix}Date `{token_preview}` is more than {day_label} ahead."
            return f"{prefix}Date is more than {day_label} ahead."
        case AvailabilityParseIssueCode.INVALID_DATE_RANGE:
            if issue.start_token and issue.end_token:
                start_prev = format_code_preview(text=issue.start_token)
                end_prev = format_code_preview(text=issue.end_token)
                return f"{prefix}Date range `{start_prev}` to `{end_prev}` ends before it starts."
            return f"{prefix}Date range ends before it starts."
        case AvailabilityParseIssueCode.DATE_RANGE_TOO_LONG:
            max_days = issue.limit if issue.limit is not None else MAX_SPECIAL_DATE_RANGE_DAYS
            actual = f" ({issue.actual_count} days)" if issue.actual_count is not None else ""
            return f"{prefix}Date range{actual} exceeds the maximum of {max_days} days per rule."
        case AvailabilityParseIssueCode.WEEKDAY_DATE_MISMATCH:
            mismatch = _format_weekday_date_mismatch(
                token_preview=token_preview,
                resolved_date=issue.resolved_date,
            )
            return f"{prefix}{mismatch}"
        case AvailabilityParseIssueCode.CONFLICTING_MODE_AND_OFF:
            return f"{prefix}Cannot combine `+` / `add` with `off` on the same date rule."
        case AvailabilityParseIssueCode.CONFLICTING_DATE_OVERRIDE:
            date_note = f" ({issue.resolved_date.isoformat()})" if issue.resolved_date is not None else ""
            return f"{prefix}Conflicting modes (`add` vs `replace`/`off`) for the same date{date_note}."
        case AvailabilityParseIssueCode.INVALID_DURATION:
            if token_preview is not None:
                return f"{prefix}Could not parse duration `{token_preview}` (e.g. `now for 2h`, `for 1h 30m`)."
            return f"{prefix}Could not parse duration."
        case AvailabilityParseIssueCode.DURATION_OUT_OF_RANGE:
            if token_preview is not None:
                return f"{prefix}Duration `{token_preview}` must be between `30m` and `24h`."
            return f"{prefix}Duration must be between `30m` and `24h`."
        case AvailabilityParseIssueCode.INVALID_DURATION_GRANULARITY:
            if token_preview is not None:
                return f"{prefix}Duration `{token_preview}` must be in 30-minute increments (e.g. `30m`, `1h 30m`)."
            return f"{prefix}Duration must be in 30-minute increments."
        case AvailabilityParseIssueCode.OVERRIDE_SPAN_EXCEEDS_24H:
            date_note = f" on `{issue.resolved_date.isoformat()}`" if issue.resolved_date is not None else ""
            return f"{prefix}Combined special hours{date_note} cannot exceed 24 hours on a single date."
        case _:
            assert_never(issue.code)


def format_availability_find_time_error(
    *,
    reason: AvailabilityFindTimeReason,
    context: AvailabilityErrorContext,
) -> str:
    """Formats a user-facing error message for `/availability find <when>` parse/validation errors."""
    token_preview = (format_code_preview(text=context.token) or None) if context.token else None

    match reason:
        case AvailabilityFindTimeReason.TOO_LONG:
            limit = context.limit if context.limit is not None else MAX_FIND_WHEN_INPUT_LENGTH
            return f"Time query is too long (maximum {limit:,} characters)."
        case AvailabilityFindTimeReason.SYNTAX_ERROR:
            head = (
                f"Could not understand `{token_preview}`."
                if token_preview is not None
                else "Could not understand that time."
            )
            return f"{head} Try `now`, `in 2hrs`, `6pm`, `tomorrow 6pm`, `Fri 6pm`, or `Dec 12 3pm`."
        case AvailabilityFindTimeReason.MISSING_TIME:
            if token_preview is not None:
                return f"Please include a time with `{token_preview}` (e.g. `tomorrow 6pm`, `Dec 12 3pm`, `Fri 6pm`)."
            return "Please include a time with that date (e.g. `tomorrow 6pm`, `Dec 12 3pm`, `Fri 6pm`)."
        case AvailabilityFindTimeReason.INVALID_TIME_VALUE:
            if token_preview is not None:
                return f"`{token_preview}` is not a valid clock time."
            return "Invalid clock time."
        case AvailabilityFindTimeReason.INVALID_TIME_2400:
            return "`24:00` is not a valid time; use `00:00` or `12am` for midnight."
        case AvailabilityFindTimeReason.MISSING_MERIDIEM:
            if token_preview is not None:
                return f"Add `am`/`pm` or use `HH:MM` 24-hour time for `{token_preview}` (e.g. `6pm` or `18:00`)."
            return "Add `am`/`pm` or use `HH:MM` 24-hour time (e.g. `6pm` or `18:00`)."
        case AvailabilityFindTimeReason.AMBIGUOUS_NUMERIC_DATE:
            if token_preview is not None:
                return (
                    f"Numeric date `{token_preview}` is ambiguous; use month names or `YYYY-MM-DD` "
                    "(e.g. `Dec 12 3pm` or `2026-12-12 3pm`)."
                )
            return "Numeric date is ambiguous; use month names or `YYYY-MM-DD` (e.g. `Dec 12 3pm` or `2026-12-12 3pm`)."
        case AvailabilityFindTimeReason.INVALID_CALENDAR_DATE:
            if token_preview is not None:
                return f"`{token_preview}` is not a valid calendar date."
            return "Invalid calendar date."
        case AvailabilityFindTimeReason.WEEKDAY_DATE_MISMATCH:
            return _format_weekday_date_mismatch(token_preview=token_preview, resolved_date=context.resolved_date)
        case AvailabilityFindTimeReason.PAST_TIME:
            if token_preview is not None:
                return f"That time (`{token_preview}`) is in the past in your timezone."
            return "That time is in the past in your timezone."
        case AvailabilityFindTimeReason.OUT_OF_RANGE:
            horizon = context.limit if context.limit is not None else AVAILABILITY_OVERRIDE_MAX_HORIZON_DAYS
            day_label = _format_day_count(count=horizon)
            if token_preview is not None:
                return f"Time `{token_preview}` is more than {day_label} ahead."
            return f"Time is more than {day_label} ahead."
        case AvailabilityFindTimeReason.MISSING_DURATION:
            return "Please specify a duration after `in` (e.g. `in 2hrs`, `in 30m`, `in 1h 30m`)."
        case AvailabilityFindTimeReason.INVALID_DURATION:
            if token_preview is not None:
                return (
                    f"Could not understand relative time `in {token_preview}` (e.g. `in 2hrs`, `in 30m`, `in 1h 30m`)."
                )
            return "Could not understand that relative time (e.g. `in 2hrs`, `in 30m`, `in 1h 30m`)."
        case AvailabilityFindTimeReason.MISSING_DURATION_UNIT:
            if token_preview is not None:
                return f"Please include a time unit with `{token_preview}` (e.g. `in 2hrs`, `in 30m`)."
            return "Please include a time unit (e.g. `in 2hrs`, `in 30m`)."
        case AvailabilityFindTimeReason.NON_POSITIVE_DURATION:
            return "Relative time offset must be greater than zero (e.g. `in 2hrs`, `in 30m`)."
        case AvailabilityFindTimeReason.DURATION_TOO_SHORT:
            min_seconds = context.limit if context.limit is not None else MIN_FIND_OFFSET_SECONDS
            if min_seconds % 60 == 0:
                mins = min_seconds // 60
                unit_label = f"{mins} {'minute' if mins == 1 else 'minutes'}"
            else:
                unit_label = f"{min_seconds} {'second' if min_seconds == 1 else 'seconds'}"
            return f"Relative time offset must be at least {unit_label} (e.g. `in 30m`, `in 2hrs`)."
        case AvailabilityFindTimeReason.DURATION_TOO_LONG:
            horizon = context.limit if context.limit is not None else AVAILABILITY_OVERRIDE_MAX_HORIZON_DAYS
            return f"Relative time offset cannot be more than {_format_day_count(count=horizon)} ahead."
        case _:
            assert_never(reason)


def format_availability_error_message(*, error: AvailabilityError) -> str:
    """Formats a user-facing error message for expected availability domain and parse errors."""
    if not isinstance(error, AvailabilityError):
        raise TypeError(f"Unsupported availability error: {type(error).__name__}")

    if error.code is CommonErrorCode.GUILD_ONLY:
        if not isinstance(error.context, EmptyErrorContext):
            raise TypeError(f"Unsupported availability error: {type(error).__name__} ({error.code!r})")
        return GUILD_ONLY_ERROR

    if not isinstance(error.code, AvailabilityErrorCode) or not isinstance(error.context, AvailabilityErrorContext):
        raise TypeError(f"Unsupported availability error: {type(error).__name__} ({error.code!r})")

    ctx = error.context
    match error.code:
        case AvailabilityErrorCode.INPUT_TOO_LONG:
            limit = ctx.limit if ctx.limit is not None else MAX_SCHEDULE_INPUT_LENGTH
            return f"Schedule input is too long (maximum {limit:,} characters)."
        case AvailabilityErrorCode.TOO_MANY_RULES:
            limit = ctx.limit if ctx.limit is not None else MAX_SCHEDULE_RULES
            return f"Too many rules in one submission (maximum {limit})."
        case AvailabilityErrorCode.TOO_MANY_OVERRIDE_DATES:
            limit = ctx.limit if ctx.limit is not None else USER_MAX_AVAILABILITY_OVERRIDES
            return f"Too many special-hour dates in one submission (maximum {limit})."
        case AvailabilityErrorCode.INVALID_SCHEDULE:
            issues = ctx.issues
            shown = [
                f"- {format_availability_parse_issue(issue=issue)}"
                for issue in issues[:AVAILABILITY_MAX_DISPLAY_ISSUES]
            ]
            remaining = len(issues) - len(shown)
            if remaining > 0:
                noun = "issue" if remaining == 1 else "issues"
                shown.append(f"...and {remaining} more {noun}.")
            body = "\n".join(shown)
            return f"Could not save availability due to schedule errors:\n{body}"
        case AvailabilityErrorCode.INVALID_FIND_TIME:
            if ctx.find_reason is None:
                raise TypeError(f"Unsupported availability error: {type(error).__name__} ({error.code!r})")
            return format_availability_find_time_error(reason=ctx.find_reason, context=ctx)
        case AvailabilityErrorCode.TIMEZONE_REQUIRED:
            if ctx.action == "find":
                return (
                    "Please set your timezone first using `/settings timezone <timezone>` "
                    "before finding available members."
                )
            return (
                "Please set your timezone first using `/settings timezone <timezone>` "
                "before managing your availability."
            )
        case AvailabilityErrorCode.BOT_TARGET:
            return "Bots don't have availability schedules."
        case AvailabilityErrorCode.MEMBER_NOT_FOUND:
            if ctx.user_id:
                return f"Could not find server member <@{ctx.user_id}>."
            return "Could not find that server member."
        case AvailabilityErrorCode.OVERRIDE_CAPACITY_REACHED:
            limit = ctx.limit if ctx.limit is not None else USER_MAX_AVAILABILITY_OVERRIDES
            return (
                f"You can keep at most {limit} active special-hour dates at a time. "
                "Remove or wait for existing dates to expire before adding more."
            )
        case AvailabilityErrorCode.OVERRIDE_NOT_FOUND:
            if ctx.missing_dates:
                labels = [format_special_date_range_label(start_date=d, end_date=d) for d in ctx.missing_dates]
                return f"Could not find active special hours for {format_english_list(items=labels)}."
            return "Those special hours no longer exist."
        case AvailabilityErrorCode.CANNOT_SWITCH_DAY_OFF_TO_ADD:
            return "A **Day off** override has no hours to add, so it cannot be switched to **Add** mode."
        case AvailabilityErrorCode.INVALID_OVERRIDE_MODE:
            if ctx.token:
                return f"Invalid override mode `{format_code_preview(text=ctx.token)}`. Choose **Add** or **Replace**."
            return "Invalid override mode. Choose **Add** or **Replace**."
        case AvailabilityErrorCode.INVALID_CLEAR_SCOPE:
            if ctx.token:
                return (
                    f"Invalid clear scope `{format_code_preview(text=ctx.token)}`. "
                    "Choose **all**, **weekly**, or **special**."
                )
            return "Invalid clear scope. Choose **all**, **weekly**, or **special**."
        case AvailabilityErrorCode.PARSE_UNEXPECTED_ARGS:
            if ctx.action == "help":
                return "Usage: `@grouchibot avail help`"
            return "Unexpected extra arguments. Run `@grouchibot avail help` for usage."
        case AvailabilityErrorCode.PARSE_UNKNOWN_ACTION:
            safe_token = format_code_preview(text=ctx.token or "")
            return f"Unknown availability subcommand `{safe_token}`. Run `@grouchibot avail help` for usage."
        case AvailabilityErrorCode.PARSE_MULTIPLE_TARGETS:
            return "Please mention only one user (Usage: `@grouchibot avail [@user]`)."
        case AvailabilityErrorCode.PARSE_ROLE_TARGET:
            return "You cannot view availability for a role. Mention a server member instead."
        case AvailabilityErrorCode.PARSE_MASS_MENTION_TARGET:
            return "You cannot view availability for `@everyone` or `@here`. Mention a server member instead."
        case AvailabilityErrorCode.PARSE_INVALID_TARGET_USAGE:
            return "Usage: `@grouchibot avail [@user]`"
        case _:
            assert_never(error.code)
