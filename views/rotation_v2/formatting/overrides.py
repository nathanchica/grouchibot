"""Formatting helpers for rotation v2 pre-start seeds and live/future slot override cards."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Final

from data.rotation_v2.constants import ROTATION_SLOT_NAME_MAX_LENGTH, ROTATION_TEAM_NAME_MAX_LENGTH
from services.rotation_v2.overrides.assign import AssignSlotResult
from services.rotation_v2.overrides.common import DisplacedShiftSpan
from services.rotation_v2.overrides.seeds import ClearSlotSeedResult, SetSlotSeedResult
from services.rotation_v2.overrides.swap import SwapSlotsResult
from services.rotation_v2.overrides.unassign import SlotUnassignContext, UnassignSlotResult
from utils.text import format_discord_timestamp
from views.rotation_v2.formatting.common import (
    MAX_LAYOUT_VIEW_TEXT_CHARS,
    format_bounded_bullet_section,
    format_rotation_block_duration,
    format_rotation_card_heading,
    format_rotation_slot_label,
    format_rotation_time_range,
    pluralize,
    sum_section_chars,
    truncate_section_to_budget,
)

_MAX_ASSIGN_REPLACED_MENTIONS: Final[int] = 10
_DISPLACED_CAP_STEPS: Final[tuple[tuple[int, int], ...]] = (
    (36, 24),
    (24, 18),
    (16, 12),
    (10, 8),
    (8, 6),
)
_DISPLACED_PACKED_CAP_STEPS: Final[tuple[tuple[int, int], ...]] = (
    (16, 12),
    (8, 6),
)


@dataclass(frozen=True, slots=True)
class RotationSwapSections:
    """Pre-budgeted TextDisplay sections for the public `/rotation slot swap` card."""

    summary_text: str
    displaced_text: str | None


def _format_slot_label(
    *,
    has_multiple_teams: bool,
    team_name: str,
    slot_name: str,
    max_team_len: int = ROTATION_TEAM_NAME_MAX_LENGTH,
    max_slot_len: int = ROTATION_SLOT_NAME_MAX_LENGTH,
) -> str:
    """Formats `**Slot**` for single-team rotations or `**[Team] Slot**` for multi-team rotations."""
    return format_rotation_slot_label(
        slot_name=slot_name,
        team_name=team_name if has_multiple_teams else None,
        max_team_len=max_team_len,
        max_slot_len=max_slot_len,
    )


def _format_until_suffix(*, end_utc: datetime | None) -> str:
    """Formats an optional ` (until <t:epoch:t>)` suffix for moved shift end times."""
    if end_utc is None:
        return ""
    return f" (until {format_discord_timestamp(timestamp=end_utc, style='t')})"


def _format_assign_replaced_note(
    *,
    assigned_user_id: int,
    displaced_spans: Sequence[DisplacedShiftSpan],
) -> str | None:
    """Formats a compact subtext note naming any other users displaced by a manual assignment."""
    other_spans = [span for span in displaced_spans if span.user_id != assigned_user_id]
    if not other_spans:
        return None

    other_user_ids = tuple(dict.fromkeys(span.user_id for span in other_spans))
    included = other_user_ids[:_MAX_ASSIGN_REPLACED_MENTIONS]
    omitted = len(other_user_ids) - len(included)
    mentions_text = ", ".join(f"<@{uid}>" for uid in included)
    suffix = f" (+{omitted} more)" if omitted > 0 else ""
    noun = pluralize(count=len(other_spans), singular="assignment")
    return f"-# Replaced previous {noun} for {mentions_text}{suffix}."


def _format_displaced_span_line(
    *,
    has_multiple_teams: bool,
    span: DisplacedShiftSpan,
    max_team_len: int,
    max_slot_len: int,
) -> str:
    """Formats one bullet line for a displaced or affected shift span."""
    slot_label = _format_slot_label(
        has_multiple_teams=has_multiple_teams,
        team_name=span.team_name,
        slot_name=span.slot_name,
        max_team_len=max_team_len,
        max_slot_len=max_slot_len,
    )
    window = format_rotation_time_range(start_utc=span.start_utc, end_utc=span.end_utc)
    return f"• {slot_label} - <@{span.user_id}> ({window})"


def _format_displaced_spans_section(
    *,
    heading: str,
    has_multiple_teams: bool,
    spans: Sequence[DisplacedShiftSpan],
    max_chars: int | None,
    max_team_len: int = ROTATION_TEAM_NAME_MAX_LENGTH,
    max_slot_len: int = ROTATION_SLOT_NAME_MAX_LENGTH,
) -> str | None:
    """Formats a bounded bullet section of shift spans with a summary tail on overflow."""
    if not spans:
        return None
    if max_chars is not None and max_chars <= 0:
        return None

    lines = [
        _format_displaced_span_line(
            has_multiple_teams=has_multiple_teams,
            span=span,
            max_team_len=max_team_len,
            max_slot_len=max_slot_len,
        )
        for span in spans
    ]
    return format_bounded_bullet_section(
        heading=heading,
        lines=lines,
        max_chars=max_chars,
        item_singular="shift",
    )


def _format_swap_summary(
    *,
    result: SwapSlotsResult,
    has_multiple_teams: bool,
    max_team_len: int = ROTATION_TEAM_NAME_MAX_LENGTH,
    max_slot_len: int = ROTATION_SLOT_NAME_MAX_LENGTH,
) -> str:
    """Formats the main summary section for a two-way swap or single-holder move into `OPEN`."""
    if result.moved_from_a_user_id is None and result.moved_from_b_user_id is None:
        raise ValueError("SwapSlotsResult must include at least one moved user")

    label_a = _format_slot_label(
        has_multiple_teams=has_multiple_teams,
        team_name=result.team_a.name,
        slot_name=result.slot_a.name,
        max_team_len=max_team_len,
        max_slot_len=max_slot_len,
    )
    label_b = _format_slot_label(
        has_multiple_teams=has_multiple_teams,
        team_name=result.team_b.name,
        slot_name=result.slot_b.name,
        max_team_len=max_team_len,
        max_slot_len=max_slot_len,
    )

    lines: list[str]
    if result.moved_from_a_user_id is not None and result.moved_from_b_user_id is not None:
        heading = format_rotation_card_heading(
            title="Slots Swapped",
            alias=result.rotation.alias,
            name=result.rotation.name,
        )
        end_a_suffix = _format_until_suffix(end_utc=result.moved_from_a_end_utc)
        end_b_suffix = _format_until_suffix(end_utc=result.moved_from_b_end_utc)
        lines = [
            heading,
            "",
            f"• <@{result.moved_from_a_user_id}> moved to {label_b}{end_a_suffix}",
            f"• <@{result.moved_from_b_user_id}> moved to {label_a}{end_b_suffix}",
        ]
    else:
        heading = format_rotation_card_heading(
            title="Slot Moved",
            alias=result.rotation.alias,
            name=result.rotation.name,
        )
        if result.moved_from_a_user_id is not None:
            mover_id = result.moved_from_a_user_id
            mover_end_utc = result.moved_from_a_end_utc
            source_label = label_a
            dest_label = label_b
        else:
            assert result.moved_from_b_user_id is not None
            mover_id = result.moved_from_b_user_id
            mover_end_utc = result.moved_from_b_end_utc
            source_label = label_b
            dest_label = label_a
        lines = [
            heading,
            "",
            f"• <@{mover_id}> moved from {source_label} to {dest_label}{_format_until_suffix(end_utc=mover_end_utc)}",
            f"• {source_label} is now **OPEN**.",
        ]

    if result.migrated_fills:
        fill_noun = pluralize(count=len(result.migrated_fills), singular="cover search", plural="cover searches")
        lines.append(f"-# Moved {len(result.migrated_fills)} active {fill_noun} to the destination slot.")
    return "\n".join(lines)


def format_rotation_slot_seeded_message(
    *,
    result: SetSlotSeedResult,
    has_multiple_teams: bool = False,
) -> str:
    """Formats ephemeral confirmation text after pre-seeding a stopped rotation slot."""
    slot_label = _format_slot_label(
        has_multiple_teams=has_multiple_teams,
        team_name=result.team.name,
        slot_name=result.slot.name,
    )
    user_id = result.slot.seeded_user_id
    block_count = result.slot.seeded_block_count
    duration_suffix = (
        f" for **{format_rotation_block_duration(block_count=block_count)}**"
        if block_count is not None and block_count > 0
        else ""
    )
    if result.previous_seeded_user_id == user_id:
        lead = f"Updated pre-start assignment on {slot_label} for <@{user_id}>{duration_suffix}."
    elif result.previous_seeded_user_id is not None:
        lead = (
            f"Assigned <@{user_id}> to {slot_label}{duration_suffix}. "
            f"Replaced previous pre-start assignment for <@{result.previous_seeded_user_id}>."
        )
    else:
        lead = f"Assigned <@{user_id}> to {slot_label}{duration_suffix}."
    return f"{lead} This assignment will take effect when `/rotation start` runs."


def format_rotation_slot_seed_cleared_message(
    *,
    result: ClearSlotSeedResult,
    has_multiple_teams: bool = False,
) -> str:
    """Formats ephemeral confirmation text after clearing a pre-start seed from a stopped slot."""
    slot_label = _format_slot_label(
        has_multiple_teams=has_multiple_teams,
        team_name=result.team.name,
        slot_name=result.slot.name,
    )
    if not result.cleared:
        return f"Slot {slot_label} does not have a pre-start assignment."
    if result.previous_seeded_user_id is not None:
        return f"Cleared pre-start assignment for <@{result.previous_seeded_user_id}> on {slot_label}."
    return f"Cleared pre-start assignment on {slot_label}."


def format_rotation_slot_assigned_card(
    *,
    result: AssignSlotResult,
    has_multiple_teams: bool = False,
) -> str:
    """Formats the public Components V2 card text for a live or future `/rotation slot assign`."""
    heading = format_rotation_card_heading(
        title="Slot Assigned",
        alias=result.rotation.alias,
        name=result.rotation.name,
    )
    slot_label = _format_slot_label(
        has_multiple_teams=has_multiple_teams,
        team_name=result.team.name,
        slot_name=result.slot.name,
    )
    window = format_rotation_time_range(start_utc=result.start_utc, end_utc=result.end_utc)
    duration_label = format_rotation_block_duration(block_count=result.block_count)

    if result.is_immediate or result.is_imminent:
        detail = f"({window}, {duration_label})"
    else:
        start_rel = format_discord_timestamp(timestamp=result.start_utc, style="R")
        detail = f"({window}, {duration_label}, starts {start_rel})"

    lines = [
        heading,
        f"• {slot_label} - <@{result.assigned_user_id}> {detail}",
    ]
    replaced_note = _format_assign_replaced_note(
        assigned_user_id=result.assigned_user_id,
        displaced_spans=result.displaced_spans,
    )
    if replaced_note is not None:
        lines.append(replaced_note)
    if not result.is_immediate and not result.is_imminent:
        lines.append("-# A check-in prompt will be sent 15 minutes before the shift starts.")

    rendered = "\n".join(lines)
    if len(rendered) >= MAX_LAYOUT_VIEW_TEXT_CHARS:
        return truncate_section_to_budget(text=rendered, max_chars=MAX_LAYOUT_VIEW_TEXT_CHARS - 1)
    return rendered


def format_rotation_slot_unassign_confirm_card(
    *,
    context: SlotUnassignContext,
    has_multiple_teams: bool = False,
) -> str:
    """Formats the leader confirmation card before vacating blocks via `/rotation slot unassign`."""
    slot_label = _format_slot_label(
        has_multiple_teams=has_multiple_teams,
        team_name=context.team.name,
        slot_name=context.slot.name,
    )
    window = format_rotation_time_range(start_utc=context.start_utc, end_utc=context.end_utc)
    block_noun = pluralize(count=context.affected_block_count, singular="block")
    lines: list[str] = [
        f"### Confirm Unassign - {slot_label}",
        f"Window: {window} ({context.affected_block_count} {block_noun})",
    ]
    spans_section = _format_displaced_spans_section(
        heading="**Affected Shifts**",
        has_multiple_teams=has_multiple_teams,
        spans=context.affected_spans,
        max_chars=1500,
    )
    if spans_section is not None:
        lines.append(spans_section)
    if context.has_active_or_imminent_blocks:
        lines.append(
            "**Warning:** This opens immediate or imminent blocks. "
            "Fill pings will be sent to eligible teammates and the sticky claim board will update."
        )
    if context.has_future_blocks:
        lines.append("-# Future blocks more than 15 minutes away will be auto-scheduled for teammates.")
    lines.append("-# Affected players will be opted out of only the removed blocks.")

    rendered = "\n".join(lines)
    if len(rendered) >= MAX_LAYOUT_VIEW_TEXT_CHARS:
        return truncate_section_to_budget(text=rendered, max_chars=MAX_LAYOUT_VIEW_TEXT_CHARS - 1)
    return rendered


def format_rotation_slot_unassigned_card(
    *,
    result: UnassignSlotResult,
    has_multiple_teams: bool = False,
) -> str:
    """Formats the non-pinging public Components V2 card text for `/rotation slot unassign`."""
    heading = format_rotation_card_heading(
        title="Slot Unassigned",
        alias=result.rotation.alias,
        name=result.rotation.name,
    )
    slot_label = _format_slot_label(
        has_multiple_teams=has_multiple_teams,
        team_name=result.team.name,
        slot_name=result.slot.name,
    )
    window = format_rotation_time_range(start_utc=result.start_utc, end_utc=result.end_utc)
    lines: list[str] = [
        heading,
        f"• {slot_label} - Vacated {window}",
    ]
    budget = MAX_LAYOUT_VIEW_TEXT_CHARS - 1
    fixed_text = "\n".join(lines)
    remaining = max(0, budget - len(fixed_text) - 100)
    spans_section = _format_displaced_spans_section(
        heading="### Removed Shifts",
        has_multiple_teams=has_multiple_teams,
        spans=result.affected_spans,
        max_chars=remaining,
    )
    if spans_section is not None:
        lines.append(spans_section)

    if result.vacate_result.has_imminent_open_gaps:
        lines.append("-# Immediate/imminent openings are now on the claim board.")
    else:
        lines.append("-# Upcoming blocks more than 15 minutes away were auto-scheduled.")

    rendered = "\n".join(lines)
    if len(rendered) >= MAX_LAYOUT_VIEW_TEXT_CHARS:
        return truncate_section_to_budget(text=rendered, max_chars=budget)
    return rendered


def build_rotation_slots_swapped_sections(
    *,
    result: SwapSlotsResult,
    has_multiple_teams: bool = False,
) -> RotationSwapSections:
    """Builds `(summary_text, displaced_text)` sections guaranteed strictly under 4,000 characters."""
    budget = MAX_LAYOUT_VIEW_TEXT_CHARS - 1

    # Step 1: Fast path with full team/slot names and every displaced shift listed.
    summary_text = _format_swap_summary(result=result, has_multiple_teams=has_multiple_teams)
    displaced_text = _format_displaced_spans_section(
        heading="### Displaced Upcoming Shifts",
        has_multiple_teams=has_multiple_teams,
        spans=result.displaced_spans,
        max_chars=None,
    )
    if sum_section_chars(sections=(summary_text, displaced_text)) < MAX_LAYOUT_VIEW_TEXT_CHARS:
        return RotationSwapSections(summary_text=summary_text, displaced_text=displaced_text)

    # Step 2: Progressively tighten team/slot caps to keep every displaced shift row if possible.
    for team_cap, slot_cap in _DISPLACED_CAP_STEPS:
        summary_text = _format_swap_summary(
            result=result,
            has_multiple_teams=has_multiple_teams,
            max_team_len=team_cap,
            max_slot_len=slot_cap,
        )
        displaced_text = _format_displaced_spans_section(
            heading="### Displaced Upcoming Shifts",
            has_multiple_teams=has_multiple_teams,
            spans=result.displaced_spans,
            max_chars=None,
            max_team_len=team_cap,
            max_slot_len=slot_cap,
        )
        if sum_section_chars(sections=(summary_text, displaced_text)) < MAX_LAYOUT_VIEW_TEXT_CHARS:
            return RotationSwapSections(summary_text=summary_text, displaced_text=displaced_text)

    # Step 3: Pack as many displaced rows as fit with a `(+N more shifts)` tail.
    if result.displaced_spans:
        for team_cap, slot_cap in _DISPLACED_PACKED_CAP_STEPS:
            summary_text = _format_swap_summary(
                result=result,
                has_multiple_teams=has_multiple_teams,
                max_team_len=team_cap,
                max_slot_len=slot_cap,
            )
            remaining = max(0, budget - len(summary_text))
            displaced_text = _format_displaced_spans_section(
                heading="### Displaced Upcoming Shifts",
                has_multiple_teams=has_multiple_teams,
                spans=result.displaced_spans,
                max_chars=remaining,
                max_team_len=team_cap,
                max_slot_len=slot_cap,
            )
            if (
                displaced_text is not None
                and sum_section_chars(sections=(summary_text, displaced_text)) < MAX_LAYOUT_VIEW_TEXT_CHARS
                and ("\n• " in displaced_text or (team_cap, slot_cap) == _DISPLACED_PACKED_CAP_STEPS[-1])
            ):
                return RotationSwapSections(summary_text=summary_text, displaced_text=displaced_text)

    # Step 4: Final safety clamp for adversarial inputs.
    if len(summary_text) > budget:
        summary_text = truncate_section_to_budget(text=summary_text, max_chars=budget)
        displaced_text = None
    elif displaced_text is not None:
        remaining = max(0, budget - len(summary_text))
        if len(displaced_text) > remaining:
            displaced_text = truncate_section_to_budget(text=displaced_text, max_chars=remaining) or None

    return RotationSwapSections(summary_text=summary_text, displaced_text=displaced_text)
