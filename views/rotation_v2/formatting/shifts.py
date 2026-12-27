"""Formatting helpers for rotation v2 check-ins, cover/fill cards, claims, sticky board, and schedule fallback."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import assert_never

import discord

from data.rotation_v2.constants import (
    RotationBlockState,
    RotationFillReason,
    RotationStatus,
)
from data.rotation_v2.types import (
    RotationCheckinRecord,
    RotationFillRequestRecord,
    RotationRecord,
)
from services.rotation_v2.checkins import (
    ConfirmCheckinResult,
    DeclineCheckinResult,
    OpenedCheckin,
)
from services.rotation_v2.claims import ClaimableGapOption, ClaimSlotResult
from services.rotation_v2.constants import MAX_STICKY_DISPLAY_GAPS
from services.rotation_v2.cover import (
    CoverRequestMode,
    DropCoverResult,
    KeepCoverResult,
    RequestCoverResult,
)
from services.rotation_v2.queries import RotationScheduleViewResult
from services.rotation_v2.sticky import ClaimableGapDescriptor
from utils.text import escape_discord_text, format_bounded_discord_text, format_discord_timestamp
from utils.timezone import InvalidTimezoneError, get_timezone_info, try_parse_zoneinfo
from views.common import (
    DISCORD_SELECT_OPTION_TEXT_MAX_LENGTH,
    MAX_DISCORD_ALLOWED_USER_MENTIONS,
    format_select_option_text,
)
from views.rotation_v2.formatting.common import (
    MAX_LAYOUT_VIEW_TEXT_CHARS,
    ROTATION_EMBED_COLOR,
    format_bounded_bullet_section,
    format_rotation_block_duration,
    format_rotation_slot_label,
    format_rotation_status_label,
    format_rotation_time_range,
    pluralize,
    truncate_section_to_budget,
)


@dataclass(frozen=True, slots=True)
class FillPromptCardContent:
    """Rendered fill/cover card text paired with the exact pingable Discord user IDs."""

    text: str
    mention_user_ids: tuple[int, ...]


def _format_fill_reason_label(*, reason: RotationFillReason) -> str:
    """Returns a short user-facing description for why a fill search was opened."""
    match reason:
        case RotationFillReason.COVER_REQUESTED:
            return "Cover requested"
        case RotationFillReason.CHECKIN_DECLINED:
            return "Check-in declined"
        case RotationFillReason.CHECKIN_EXPIRED:
            return "Missed check-in"
        case RotationFillReason.SHIFT_DROPPED:
            return "Shift dropped"
        case RotationFillReason.SLOT_UNASSIGNED:
            return "Slot unassigned"
        case RotationFillReason.MEMBER_REMOVED:
            return "Player left roster"
        case RotationFillReason.RESTRICTED:
            return "Player restricted"
        case RotationFillReason.ROTATION_STARTED:
            return "Open at start"
        case _ as unreachable:
            assert_never(unreachable)


def _format_compact_local_time(*, dt_utc: datetime, tz_name: str | None) -> str:
    """Formats a UTC datetime as compact 12-hour clock text in `tz_name` (or UTC fallback)."""
    zone = try_parse_zoneinfo(timezone=tz_name) if tz_name else None
    local_dt = dt_utc.astimezone(zone) if zone is not None else dt_utc
    hour_12 = local_dt.hour % 12 or 12
    suffix = "am" if local_dt.hour < 12 else "pm"
    if local_dt.minute == 0:
        return f"{hour_12}{suffix}"
    return f"{hour_12}:{local_dt.minute:02d}{suffix}"


def format_checkin_prompt_card(
    *,
    rotation: RotationRecord,
    opened: OpenedCheckin,
    has_multiple_teams: bool = False,
) -> str:
    """Formats the 2-stage shift check-in prompt card pinging the assigned player."""
    checkin = opened.checkin
    slot_label = format_rotation_slot_label(
        slot_name=opened.slot.name,
        team_name=opened.team_name if has_multiple_teams else None,
    )
    window = format_rotation_time_range(start_utc=checkin.shift_start_utc, end_utc=checkin.shift_end_utc)
    start_rel = format_discord_timestamp(timestamp=checkin.shift_start_utc, style="R")
    deadline_ts = format_discord_timestamp(timestamp=checkin.deadline_at, style="t")
    escaped_alias = escape_discord_text(text=rotation.alias, escape_brackets=True)
    return "\n".join(
        (
            f"### Check-In - [{escaped_alias}] {slot_label}",
            f"<@{checkin.user_id}>, your shift ({window}) starts {start_rel}.",
            f"-# Please respond by {deadline_ts} or the shift will be released for cover.",
        )
    )


def format_checkin_confirmed_card(
    *,
    result: ConfirmCheckinResult,
    has_multiple_teams: bool = False,
) -> str:
    """Formats the resolved check-in card after the player confirms their shift."""
    checkin = result.checkin
    slot_label = format_rotation_slot_label(
        slot_name=result.slot.name,
        team_name=result.team_name if has_multiple_teams else None,
    )
    window = format_rotation_time_range(start_utc=checkin.shift_start_utc, end_utc=checkin.shift_end_utc)
    return f"### Check-In Confirmed - {slot_label}\n<@{checkin.user_id}> confirmed their shift ({window})."


def format_checkin_declined_card(
    *,
    result: DeclineCheckinResult,
    has_multiple_teams: bool = False,
) -> str:
    """Formats the resolved check-in card after the player clicks Can't Make It."""
    checkin = result.checkin
    slot_label = format_rotation_slot_label(
        slot_name=result.slot.name,
        team_name=result.team_name if has_multiple_teams else None,
    )
    window = format_rotation_time_range(start_utc=checkin.shift_start_utc, end_utc=checkin.shift_end_utc)
    suffix = (
        "Immediate/imminent blocks are open for claims."
        if result.vacate_result.has_imminent_open_gaps
        else "Upcoming blocks were offered to the auto-scheduler."
    )
    return f"### Check-In Declined - {slot_label}\n<@{checkin.user_id}> released {window}.\n-# {suffix}"


def format_checkin_expired_card(
    *,
    rotation: RotationRecord,
    checkin: RotationCheckinRecord,
    slot_name: str,
    team_name: str | None = None,
) -> str:
    """Formats the resolved check-in card after the 5-minute-before-start deadline expires."""
    slot_label = format_rotation_slot_label(slot_name=slot_name, team_name=team_name)
    window = format_rotation_time_range(start_utc=checkin.shift_start_utc, end_utc=checkin.shift_end_utc)
    escaped_alias = escape_discord_text(text=rotation.alias, escape_brackets=True)
    return (
        f"### Check-In Expired - [{escaped_alias}] {slot_label}\n"
        f"No response received from <@{checkin.user_id}> for {window}. "
        "The shift was released for teammates."
    )


def format_cover_request_ephemeral_notice(
    *,
    result: RequestCoverResult,
    has_multiple_teams: bool = False,
) -> str:
    """Formats the ephemeral confirmation returned to the caller after `/rotation cover`."""
    slot_label = format_rotation_slot_label(
        slot_name=result.slot.name,
        team_name=result.team_name if has_multiple_teams else None,
    )
    window = format_rotation_time_range(start_utc=result.start_utc, end_utc=result.end_utc)
    duration_label = format_rotation_block_duration(block_count=result.block_count)

    match result.mode:
        case CoverRequestMode.ACTIVE_NEEDS_COVER:
            return (
                f"Marked {slot_label} ({window}, {duration_label}) as **Needs Cover**. "
                "You remain on the slot until someone claims it or you click **Drop**."
            )
        case CoverRequestMode.IMMINENT_OPEN:
            return (
                f"Released {slot_label} ({window}, {duration_label}) as **OPEN**. "
                "Teammates are being notified and the opening is on the claim board."
            )
        case CoverRequestMode.FUTURE_RELEASE:
            return (
                f"Released future blocks on {slot_label} ({window}, {duration_label}). "
                "The auto-scheduler has updated the schedule."
            )
        case _ as unreachable:
            assert_never(unreachable)


def format_cover_future_released_notice(
    *,
    result: RequestCoverResult,
    requester_user_id: int,
    has_multiple_teams: bool = False,
) -> str:
    """Formats the quiet non-pinging public notice posted for future `/rotation cover` releases."""
    slot_label = format_rotation_slot_label(
        slot_name=result.slot.name,
        team_name=result.team_name if has_multiple_teams else None,
    )
    window = format_rotation_time_range(start_utc=result.start_utc, end_utc=result.end_utc)
    return f"-# <@{requester_user_id}> released {slot_label} ({window}). Auto-scheduling has updated upcoming blocks."


def format_cover_kept_card(
    *,
    result: KeepCoverResult,
    has_multiple_teams: bool = False,
) -> str:
    """Formats the resolved card after the holder clicks Keep on an active cover search."""
    fill = result.fill_request
    slot_label = format_rotation_slot_label(
        slot_name=result.slot.name,
        team_name=result.team_name if has_multiple_teams else None,
    )
    window = format_rotation_time_range(start_utc=fill.gap_start_utc, end_utc=fill.gap_end_utc)
    return f"### Cover Cancelled - {slot_label}\n<@{fill.holder_user_id}> is keeping their shift ({window})."


def format_cover_dropped_card(
    *,
    result: DropCoverResult,
    dropped_by_user_id: int,
    has_multiple_teams: bool = False,
) -> str:
    """Formats the resolved card after a holder, leader, or admin confirms dropping a cover shift."""
    fill = result.fill_request
    slot_label = format_rotation_slot_label(
        slot_name=result.slot.name,
        team_name=result.team_name if has_multiple_teams else None,
    )
    window = format_rotation_time_range(start_utc=fill.gap_start_utc, end_utc=fill.gap_end_utc)
    actor_note = (
        f"<@{fill.holder_user_id}> dropped {window}."
        if dropped_by_user_id == fill.holder_user_id
        else f"<@{dropped_by_user_id}> dropped <@{fill.holder_user_id}>'s shift ({window})."
    )
    tail = (
        "Remaining immediate/imminent blocks are now OPEN for claims."
        if result.vacate_result.has_imminent_open_gaps
        else "Upcoming blocks were offered to the auto-scheduler."
    )
    return f"### Shift Dropped - {slot_label}\n{actor_note}\n-# {tail}"


def format_cover_drop_confirm_text(
    *,
    fill_request: RotationFillRequestRecord,
    slot_name: str,
    team_name: str | None = None,
) -> str:
    """Formats the ephemeral confirmation prompt shown before dropping a cover shift."""
    slot_label = format_rotation_slot_label(slot_name=slot_name, team_name=team_name)
    window = format_rotation_time_range(start_utc=fill_request.gap_start_utc, end_utc=fill_request.gap_end_utc)
    return (
        f"Drop {slot_label} ({window})? Active playtime ends immediately, "
        "blocks are freed, and teammates may be pinged to fill the gap."
    )


def format_fill_request_card(
    *,
    rotation: RotationRecord,
    fill_request: RotationFillRequestRecord,
    slot_name: str,
    team_name: str,
    ping_user_ids: Sequence[int],
    remaining_candidate_count: int = 0,
    has_multiple_teams: bool = False,
) -> FillPromptCardContent:
    """Formats a `Needs Cover` or `OPEN` gap fill ping card bounded strictly under 4,000 characters."""
    slot_label = format_rotation_slot_label(
        slot_name=slot_name,
        team_name=team_name if has_multiple_teams else None,
    )
    window = format_rotation_time_range(start_utc=fill_request.gap_start_utc, end_utc=fill_request.gap_end_utc)
    reason_label = _format_fill_reason_label(reason=fill_request.reason)
    escaped_alias = escape_discord_text(text=rotation.alias, escape_brackets=True)

    if fill_request.holder_user_id is not None:
        heading = f"### Needs Cover - [{escaped_alias}] {slot_label}"
        status_line = f"Holder: <@{fill_request.holder_user_id}> • Window: {window}"
    else:
        heading = f"### Open Slot - [{escaped_alias}] {slot_label}"
        status_line = f"Window: {window} • Click **Claim** below to take over."

    deduped_pings = tuple(dict.fromkeys(ping_user_ids))[:MAX_DISCORD_ALLOWED_USER_MENTIONS]
    header_lines = [heading, status_line, f"-# Reason: {reason_label}"]
    header_block = "\n".join(header_lines)

    if not deduped_pings:
        return FillPromptCardContent(
            text=truncate_section_to_budget(
                text=f"{header_block}\n-# No additional eligible candidates waiting to be pinged.",
                max_chars=MAX_LAYOUT_VIEW_TEXT_CHARS - 1,
            ),
            mention_user_ids=(),
        )

    ping_prefix = "Pinging: "
    budget = MAX_LAYOUT_VIEW_TEXT_CHARS - 1
    footer = (
        f"\n-# ({remaining_candidate_count} more eligible "
        f"{pluralize(count=remaining_candidate_count, singular='candidate')} queued)"
        if remaining_candidate_count > 0
        else ""
    )
    # Greedily add `<@uid>` mentions so the rendered message always fits under Discord's limit.
    available_for_pings = max(0, budget - len(header_block) - 1 - len(footer) - len(ping_prefix))
    included_pings: list[int] = []
    used = 0
    for idx, uid in enumerate(deduped_pings):
        token = f"<@{uid}>" if idx == 0 else f" <@{uid}>"
        if used + len(token) <= available_for_pings:
            included_pings.append(uid)
            used += len(token)
        else:
            break

    if included_pings:
        pings_text = " ".join(f"<@{uid}>" for uid in included_pings)
        full_text = f"{header_block}\n{ping_prefix}{pings_text}{footer}"
    else:
        full_text = truncate_section_to_budget(text=f"{header_block}{footer}", max_chars=budget)

    return FillPromptCardContent(
        text=full_text,
        mention_user_ids=tuple(included_pings),
    )


def format_fill_expired_card(
    *,
    rotation: RotationRecord,
    fill_request: RotationFillRequestRecord,
    slot_name: str,
    team_name: str | None = None,
) -> str:
    """Formats the resolved card after an active fill/cover window expires unfilled."""
    slot_label = format_rotation_slot_label(slot_name=slot_name, team_name=team_name)
    window = format_rotation_time_range(start_utc=fill_request.gap_start_utc, end_utc=fill_request.gap_end_utc)
    escaped_alias = escape_discord_text(text=rotation.alias, escape_brackets=True)
    return f"### Opening Ended - [{escaped_alias}] {slot_label}\nThe window ({window}) has ended."


def format_claim_completed_card(
    *,
    result: ClaimSlotResult,
    has_multiple_teams: bool = False,
) -> str:
    """Formats the public confirmation card after a player claims an OPEN or Needs Cover gap."""
    slot_label = format_rotation_slot_label(
        slot_name=result.slot.name,
        team_name=result.team_name if has_multiple_teams else None,
    )
    window = format_rotation_time_range(start_utc=result.claim_start_utc, end_utc=result.claim_end_utc)
    duration_label = format_rotation_block_duration(block_count=result.block_count)

    if result.was_needs_cover and result.outgoing_holder_user_id is not None:
        detail = (
            f"<@{result.claimer_user_id}> took over {slot_label} from "
            f"<@{result.outgoing_holder_user_id}> ({window}, {duration_label})."
        )
    else:
        detail = f"<@{result.claimer_user_id}> claimed {slot_label} ({window}, {duration_label})."

    lines = [f"### Slot Claimed - {slot_label}", detail]
    if result.opened_remainder_fills:
        lines.append("-# Part of the opening remains available on the claim board.")
    return "\n".join(lines)


def format_claim_gap_option_text(
    *,
    option: ClaimableGapOption,
    has_multiple_teams: bool = False,
) -> tuple[str, str]:
    """Builds `(label, description)` capped at Discord's 100-char SelectOption limit."""
    gap = option.gap
    raw_label = f"[{gap.team_name}] {gap.slot_name}" if has_multiple_teams else gap.slot_name
    label = format_select_option_text(
        text=raw_label,
        fallback=gap.slot_name,
        max_length=DISCORD_SELECT_OPTION_TEXT_MAX_LENGTH,
    )
    state_tag = "Needs Cover" if gap.is_needs_cover else "OPEN"
    max_duration = format_rotation_block_duration(block_count=option.max_claimable_blocks)
    start_hm = gap.gap_start_utc.strftime("%H:%M")
    end_hm = gap.gap_end_utc.strftime("%H:%M")
    raw_desc = f"{state_tag} • {start_hm}-{end_hm} UTC (up to {max_duration})"
    description = format_select_option_text(
        text=raw_desc,
        fallback=state_tag,
        max_length=DISCORD_SELECT_OPTION_TEXT_MAX_LENGTH,
    )
    return label, description


def format_sticky_board_card(
    *,
    rotation: RotationRecord,
    claimable_gaps: Sequence[ClaimableGapDescriptor],
    has_multiple_teams: bool = False,
) -> str:
    """Formats the channel sticky claim board summarizing up to 25 active/imminent openings."""
    escaped_alias = escape_discord_text(text=rotation.alias, escape_brackets=True)
    escaped_name = escape_discord_text(text=rotation.name, escape_brackets=True)
    heading = f"## Open Slots - [{escaped_alias}] {escaped_name}"
    if not claimable_gaps:
        return f"{heading}\n-# All immediate and imminent slots are currently covered."

    visible = claimable_gaps[:MAX_STICKY_DISPLAY_GAPS]
    overflow = max(0, len(claimable_gaps) - len(visible))

    lines: list[str] = []
    for gap in visible:
        slot_label = format_rotation_slot_label(
            slot_name=gap.slot_name,
            team_name=gap.team_name if has_multiple_teams else None,
        )
        window = format_rotation_time_range(start_utc=gap.gap_start_utc, end_utc=gap.gap_end_utc)
        badge = "`[Needs Cover]`" if gap.is_needs_cover else "`OPEN`"
        lines.append(f"• {slot_label} {badge} • {window}")

    overflow_line = (
        f"\n-# (+{overflow} more open {pluralize(count=overflow, singular='slot')} not shown)" if overflow > 0 else ""
    )
    footer = "\n-# Click **Claim** below to pick up an opening."
    budget = MAX_LAYOUT_VIEW_TEXT_CHARS - 1
    reserved = len(overflow_line) + len(footer)
    body = format_bounded_bullet_section(
        heading=heading,
        lines=lines,
        max_chars=max(0, budget - reserved),
        item_singular="open slot",
    )
    if body is None:
        return truncate_section_to_budget(text=f"{heading}{overflow_line}{footer}", max_chars=budget)
    rendered = f"{body}{overflow_line}{footer}"
    if len(rendered) >= MAX_LAYOUT_VIEW_TEXT_CHARS:
        return truncate_section_to_budget(text=rendered, max_chars=budget)
    return rendered


def format_schedule_timezone_label(*, timezone: str | None, now_utc: datetime) -> str:
    """Formats a readable timezone label with UTC offset for schedule headers."""
    if not timezone:
        return "UTC"
    try:
        info = get_timezone_info(iana=timezone, curr_time=now_utc)
    except InvalidTimezoneError:
        return "UTC"
    return f"{info.iana} ({info.utc_offset})"


def format_schedule_fallback_embed(
    *,
    result: RotationScheduleViewResult,
    player_labels: Mapping[int, str],
    timezone: str | None = None,
    embed_color: int = ROTATION_EMBED_COLOR,
) -> discord.Embed:
    """Builds a text timeline fallback embed when there are no slots/teams or PNG rendering fails."""
    rotation = result.rotation
    status_label = format_rotation_status_label(status=rotation.status)
    tz_label = format_schedule_timezone_label(timezone=timezone, now_utc=result.now_utc)
    escaped_alias = escape_discord_text(text=rotation.alias, escape_brackets=True)
    escaped_name = escape_discord_text(text=rotation.name, escape_brackets=True)
    title = f"[{escaped_alias}] {escaped_name} - Schedule ({status_label})"

    if result.selected_team is None:
        return discord.Embed(
            title=title,
            description=f"No teams are configured yet.\nTimezone: `{tz_label}`",
            color=embed_color,
        )

    team_name = escape_discord_text(text=result.selected_team.name, escape_brackets=True)
    header = f"**Team:** {team_name} • **Timezone:** `{tz_label}`"
    if not result.rows:
        return discord.Embed(
            title=title,
            description=f"{header}\n*No slots configured on this team yet.*",
            color=embed_color,
        )

    lines: list[str] = [header, ""]
    for row in result.rows:
        slot_name = format_bounded_discord_text(text=row.slot.name, max_length=30, escape_brackets=True)
        if rotation.status is RotationStatus.STOPPED:
            if row.slot.seeded_user_id is not None and row.slot.seeded_block_count is not None:
                holder = escape_discord_text(
                    text=player_labels.get(row.slot.seeded_user_id, f"User {row.slot.seeded_user_id}"),
                    escape_brackets=True,
                )
                duration = format_rotation_block_duration(block_count=row.slot.seeded_block_count)
                lines.append(f"• **{slot_name}**: Assigned `{holder}` ({duration})")
            else:
                lines.append(f"• **{slot_name}**: `OPEN`")
            continue

        if not row.runs:
            lines.append(f"• **{slot_name}**: `OPEN`")
            continue

        # Merge assigned runs and open gaps chronologically so the text fallback matches the visual timeline.
        timeline_segments: list[tuple[datetime, datetime, str]] = []
        for run in row.runs:
            label = escape_discord_text(
                text=player_labels.get(run.user_id, f"User {run.user_id}"),
                escape_brackets=True,
            )
            start_str = _format_compact_local_time(dt_utc=run.start_utc, tz_name=timezone)
            end_str = _format_compact_local_time(dt_utc=run.end_utc, tz_name=timezone)
            if run.state is RotationBlockState.NEEDS_COVER:
                segment = f"{start_str}-{end_str} **{label}** [Needs Cover]"
            elif run.state is RotationBlockState.UNCONFIRMED:
                segment = f"{start_str}-{end_str} {label}?"
            else:
                segment = f"{start_str}-{end_str} **{label}**"
            timeline_segments.append((run.start_utc, run.end_utc, segment))

        for gap in row.open_gaps:
            start_str = _format_compact_local_time(dt_utc=gap.start_utc, tz_name=timezone)
            end_str = _format_compact_local_time(dt_utc=gap.end_utc, tz_name=timezone)
            timeline_segments.append((gap.start_utc, gap.end_utc, f"{start_str}-{end_str} `OPEN`"))

        timeline_segments.sort(key=lambda item: (item[0], item[1]))
        lines.append(f"• **{slot_name}**: " + " | ".join(segment for _, _, segment in timeline_segments))

    description = truncate_section_to_budget(text="\n".join(lines), max_chars=MAX_LAYOUT_VIEW_TEXT_CHARS - 1)
    return discord.Embed(
        title=title,
        description=description,
        color=embed_color,
    )
