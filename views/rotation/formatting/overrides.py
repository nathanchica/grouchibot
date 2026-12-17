"""Formatting helpers for pre-start slot seeds and public live/future slot override cards."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Final

from data.rotation.constants import (
    ROTATION_SLOT_NAME_MAX_LENGTH,
    ROTATION_TEAM_NAME_MAX_LENGTH,
)
from data.rotation.models import Rotation
from services.rotation.types import (
    AssignRotationSlotOutcome,
    DisplacedShiftSummary,
    SwapRotationSlotsOutcome,
    UnassignRotationSlotOutcome,
)
from utils.text import format_discord_timestamp
from views.rotation.formatting.common import (
    MAX_LAYOUT_VIEW_TEXT_CHARS,
    format_bounded_bullet_section,
    format_rotation_card_heading,
    format_rotation_slot_duration,
    format_rotation_slot_label,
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
    rotation: Rotation,
    team_name: str,
    slot_name: str,
    max_team_len: int = ROTATION_TEAM_NAME_MAX_LENGTH,
    max_slot_len: int = ROTATION_SLOT_NAME_MAX_LENGTH,
) -> str:
    """Formats `**Slot**` for single-team rotations or `**[Team] Slot**` for multi-team rotations."""
    return format_rotation_slot_label(
        slot_name=slot_name,
        team_name=team_name if len(rotation.teams) > 1 else None,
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
    target_user_id: int,
    displaced_shifts: Sequence[DisplacedShiftSummary],
) -> str | None:
    """Formats a compact subtext note naming any other users displaced by a manual assignment."""
    other_shifts = [shift for shift in displaced_shifts if shift.user_id != target_user_id]
    if not other_shifts:
        return None

    other_user_ids = tuple(dict.fromkeys(shift.user_id for shift in other_shifts))
    included = other_user_ids[:_MAX_ASSIGN_REPLACED_MENTIONS]
    omitted = len(other_user_ids) - len(included)
    mentions_text = ", ".join(f"<@{uid}>" for uid in included)
    suffix = f" (+{omitted} more)" if omitted > 0 else ""
    noun = pluralize(count=len(other_shifts), singular="assignment")
    return f"-# Replaced previous {noun} for {mentions_text}{suffix}."


def _format_displaced_shift_line(
    *,
    rotation: Rotation,
    shift: DisplacedShiftSummary,
    max_team_len: int,
    max_slot_len: int,
) -> str:
    """Formats one bullet line for a displaced upcoming shift on a swap announcement."""
    slot_label = _format_slot_label(
        rotation=rotation,
        team_name=shift.team_name,
        slot_name=shift.slot_name,
        max_team_len=max_team_len,
        max_slot_len=max_slot_len,
    )
    start_ts = format_discord_timestamp(timestamp=shift.start_utc, style="t")
    end_ts = format_discord_timestamp(timestamp=shift.end_utc, style="t")
    return f"• {slot_label} - <@{shift.user_id}> ({start_ts} - {end_ts})"


def _format_displaced_shifts_section(
    *,
    rotation: Rotation,
    displaced_shifts: Sequence[DisplacedShiftSummary],
    max_chars: int | None,
    max_team_len: int = ROTATION_TEAM_NAME_MAX_LENGTH,
    max_slot_len: int = ROTATION_SLOT_NAME_MAX_LENGTH,
) -> str | None:
    """Formats `### Displaced Upcoming Shifts` bounded to `max_chars` with a summary tail."""
    if not displaced_shifts:
        return None
    if max_chars is not None and max_chars <= 0:
        return None

    lines = [
        _format_displaced_shift_line(
            rotation=rotation,
            shift=shift,
            max_team_len=max_team_len,
            max_slot_len=max_slot_len,
        )
        for shift in displaced_shifts
    ]
    return format_bounded_bullet_section(
        heading="### Displaced Upcoming Shifts",
        lines=lines,
        max_chars=max_chars,
        item_singular="displaced shift",
    )


def _format_swap_summary(
    *,
    outcome: SwapRotationSlotsOutcome,
    max_team_len: int = ROTATION_TEAM_NAME_MAX_LENGTH,
    max_slot_len: int = ROTATION_SLOT_NAME_MAX_LENGTH,
) -> str:
    """Formats the main summary section for a two-way swap or single-holder move into `OPEN`."""
    if outcome.moved_from_a_user_id is None and outcome.moved_from_b_user_id is None:
        raise ValueError("SwapRotationSlotsOutcome must include at least one moved user")

    label_a = _format_slot_label(
        rotation=outcome.rotation,
        team_name=outcome.team_a.name,
        slot_name=outcome.slot_a.name,
        max_team_len=max_team_len,
        max_slot_len=max_slot_len,
    )
    label_b = _format_slot_label(
        rotation=outcome.rotation,
        team_name=outcome.team_b.name,
        slot_name=outcome.slot_b.name,
        max_team_len=max_team_len,
        max_slot_len=max_slot_len,
    )
    swapped_ts = format_discord_timestamp(timestamp=outcome.swapped_at, style="t")

    if outcome.moved_from_a_user_id is not None and outcome.moved_from_b_user_id is not None:
        heading = format_rotation_card_heading(
            title="Slots Swapped",
            alias=outcome.rotation.party.alias,
            name=outcome.rotation.party.name,
        )
        end_a_suffix = _format_until_suffix(end_utc=outcome.moved_from_a_end_utc)
        end_b_suffix = _format_until_suffix(end_utc=outcome.moved_from_b_end_utc)
        return "\n".join(
            (
                heading,
                f"-# Effective {swapped_ts}",
                "",
                f"• <@{outcome.moved_from_a_user_id}> moved to {label_b}{end_a_suffix}",
                f"• <@{outcome.moved_from_b_user_id}> moved to {label_a}{end_b_suffix}",
            )
        )

    # Single-holder move: the non-None holder moves into the opposite OPEN slot, leaving their source slot OPEN.
    heading = format_rotation_card_heading(
        title="Slot Moved",
        alias=outcome.rotation.party.alias,
        name=outcome.rotation.party.name,
    )
    if outcome.moved_from_a_user_id is not None:
        mover_id = outcome.moved_from_a_user_id
        mover_end_utc = outcome.moved_from_a_end_utc
        source_label = label_a
        dest_label = label_b
    else:
        assert outcome.moved_from_b_user_id is not None
        mover_id = outcome.moved_from_b_user_id
        mover_end_utc = outcome.moved_from_b_end_utc
        source_label = label_b
        dest_label = label_a

    end_suffix = _format_until_suffix(end_utc=mover_end_utc)
    return "\n".join(
        (
            heading,
            f"-# Effective {swapped_ts}",
            "",
            f"• <@{mover_id}> moved from {source_label} to {dest_label}{end_suffix}",
            f"• {source_label} is now **OPEN**.",
        )
    )


def format_rotation_slot_seeded_message(*, outcome: AssignRotationSlotOutcome) -> str:
    """Formats ephemeral confirmation text after pre-seeding a stopped rotation slot."""
    if outcome.mode != "seeded":
        raise ValueError("format_rotation_slot_seeded_message requires mode='seeded'")
    slot_label = _format_slot_label(
        rotation=outcome.rotation,
        team_name=outcome.team.name,
        slot_name=outcome.slot.name,
    )
    duration_suffix = ""
    if outcome.seeded_duration_seconds is not None and outcome.seeded_duration_seconds > 0:
        duration_label = format_rotation_slot_duration(seconds=outcome.seeded_duration_seconds)
        duration_suffix = f" for **{duration_label}**"

    if outcome.previous_seeded_user_id == outcome.target_user_id:
        lead = f"Updated pre-start seed on {slot_label} for <@{outcome.target_user_id}>{duration_suffix}."
    elif outcome.previous_seeded_user_id is not None:
        lead = (
            f"Pre-start seed set on {slot_label} for <@{outcome.target_user_id}>{duration_suffix}. "
            f"Replaced previous seed <@{outcome.previous_seeded_user_id}>."
        )
    else:
        lead = f"Pre-start seed set on {slot_label} for <@{outcome.target_user_id}>{duration_suffix}."
    return f"{lead} This seed will apply when `/rotation start` runs."


def format_rotation_slot_seed_cleared_message(*, outcome: UnassignRotationSlotOutcome) -> str:
    """Formats ephemeral confirmation text after clearing a pre-start seed from a stopped slot."""
    if outcome.mode != "seed_cleared":
        raise ValueError("format_rotation_slot_seed_cleared_message requires mode='seed_cleared'")
    slot_label = _format_slot_label(
        rotation=outcome.rotation,
        team_name=outcome.team.name,
        slot_name=outcome.slot.name,
    )
    if not outcome.cleared_seed:
        return f"Slot {slot_label} did not have a pre-start seed set."
    if outcome.previous_seeded_user_id is not None:
        return f"Cleared pre-start seed (<@{outcome.previous_seeded_user_id}>) from {slot_label}."
    return f"Cleared pre-start seed from {slot_label}."


def format_rotation_slot_assigned_card(*, outcome: AssignRotationSlotOutcome) -> str:
    """Formats the public Components V2 card text for a live or future `/rotation slot assign`."""
    if outcome.mode != "assigned":
        raise ValueError("format_rotation_slot_assigned_card requires mode='assigned'")
    if outcome.start_utc is None or outcome.end_utc is None:
        raise ValueError("Assigned outcome must include start_utc and end_utc")

    heading = format_rotation_card_heading(
        title="Slot Assigned",
        alias=outcome.rotation.party.alias,
        name=outcome.rotation.party.name,
    )
    slot_label = _format_slot_label(
        rotation=outcome.rotation,
        team_name=outcome.team.name,
        slot_name=outcome.slot.name,
    )
    start_ts = format_discord_timestamp(timestamp=outcome.start_utc, style="t")
    end_ts = format_discord_timestamp(timestamp=outcome.end_utc, style="t")
    if outcome.should_ping_target:
        window_text = f"({start_ts} - {end_ts})"
    else:
        start_rel = format_discord_timestamp(timestamp=outcome.start_utc, style="R")
        window_text = f"({start_ts} - {end_ts}, starts {start_rel})"

    lines = [
        heading,
        f"• {slot_label} - <@{outcome.target_user_id}> {window_text}",
    ]
    replaced_note = _format_assign_replaced_note(
        target_user_id=outcome.target_user_id,
        displaced_shifts=outcome.displaced_shifts,
    )
    if replaced_note is not None:
        lines.append(replaced_note)

    rendered = "\n".join(lines)
    if len(rendered) >= MAX_LAYOUT_VIEW_TEXT_CHARS:
        return truncate_section_to_budget(text=rendered, max_chars=MAX_LAYOUT_VIEW_TEXT_CHARS - 1)
    return rendered


def format_rotation_slot_unassigned_card(*, outcome: UnassignRotationSlotOutcome) -> str:
    """Formats the non-pinging public Components V2 card text for `/rotation slot unassign`."""
    if outcome.mode != "unassigned":
        raise ValueError("format_rotation_slot_unassigned_card requires mode='unassigned'")
    if outcome.removed_user_id is None or outcome.vacated_start_utc is None or outcome.vacated_end_utc is None:
        raise ValueError("Unassigned outcome must include removed_user_id, vacated_start_utc, and vacated_end_utc")

    heading = format_rotation_card_heading(
        title="Slot Unassigned",
        alias=outcome.rotation.party.alias,
        name=outcome.rotation.party.name,
    )
    slot_label = _format_slot_label(
        rotation=outcome.rotation,
        team_name=outcome.team.name,
        slot_name=outcome.slot.name,
    )
    start_ts = format_discord_timestamp(timestamp=outcome.vacated_start_utc, style="t")
    end_ts = format_discord_timestamp(timestamp=outcome.vacated_end_utc, style="t")

    rendered = "\n".join(
        (
            heading,
            f"• {slot_label} - Removed <@{outcome.removed_user_id}> ({start_ts} - {end_ts})",
            "-# Unlocked upcoming blocks (at least 15m ahead) were recomputed.",
        )
    )
    if len(rendered) >= MAX_LAYOUT_VIEW_TEXT_CHARS:
        return truncate_section_to_budget(text=rendered, max_chars=MAX_LAYOUT_VIEW_TEXT_CHARS - 1)
    return rendered


def build_rotation_slots_swapped_sections(*, outcome: SwapRotationSlotsOutcome) -> RotationSwapSections:
    """Builds `(summary_text, displaced_text)` sections guaranteed to fit strictly under 4,000 chars."""
    budget = MAX_LAYOUT_VIEW_TEXT_CHARS - 1

    # Step 1: Fast path with full team/slot names and every displaced upcoming shift listed.
    summary_text = _format_swap_summary(outcome=outcome)
    displaced_text = _format_displaced_shifts_section(
        rotation=outcome.rotation,
        displaced_shifts=outcome.displaced_shifts,
        max_chars=None,
    )
    if sum_section_chars(sections=(summary_text, displaced_text)) < MAX_LAYOUT_VIEW_TEXT_CHARS:
        return RotationSwapSections(summary_text=summary_text, displaced_text=displaced_text)

    # Step 2: Progressively tighten team/slot caps to keep every displaced shift row if possible.
    for team_cap, slot_cap in _DISPLACED_CAP_STEPS:
        summary_text = _format_swap_summary(
            outcome=outcome,
            max_team_len=team_cap,
            max_slot_len=slot_cap,
        )
        displaced_text = _format_displaced_shifts_section(
            rotation=outcome.rotation,
            displaced_shifts=outcome.displaced_shifts,
            max_chars=None,
            max_team_len=team_cap,
            max_slot_len=slot_cap,
        )
        if sum_section_chars(sections=(summary_text, displaced_text)) < MAX_LAYOUT_VIEW_TEXT_CHARS:
            return RotationSwapSections(summary_text=summary_text, displaced_text=displaced_text)

    # Step 3: Pack as many displaced shift rows as fit with a `(+N more displaced shifts)` tail.
    if outcome.displaced_shifts:
        for team_cap, slot_cap in _DISPLACED_PACKED_CAP_STEPS:
            summary_text = _format_swap_summary(
                outcome=outcome,
                max_team_len=team_cap,
                max_slot_len=slot_cap,
            )
            remaining_for_displaced = max(0, budget - len(summary_text))
            displaced_text = _format_displaced_shifts_section(
                rotation=outcome.rotation,
                displaced_shifts=outcome.displaced_shifts,
                max_chars=remaining_for_displaced,
                max_team_len=team_cap,
                max_slot_len=slot_cap,
            )
            if (
                displaced_text is not None
                and sum_section_chars(sections=(summary_text, displaced_text)) < MAX_LAYOUT_VIEW_TEXT_CHARS
                and ("\n• " in displaced_text or (team_cap, slot_cap) == _DISPLACED_PACKED_CAP_STEPS[-1])
            ):
                return RotationSwapSections(summary_text=summary_text, displaced_text=displaced_text)

    # Step 4: Final safety clamp for adversarial inputs so total TextDisplay content stays < 4,000 chars.
    if len(summary_text) > budget:
        summary_text = truncate_section_to_budget(text=summary_text, max_chars=budget)
        displaced_text = None
    elif displaced_text is not None:
        remaining_for_displaced = max(0, budget - len(summary_text))
        if len(displaced_text) > remaining_for_displaced:
            displaced_text = truncate_section_to_budget(text=displaced_text, max_chars=remaining_for_displaced) or None

    return RotationSwapSections(summary_text=summary_text, displaced_text=displaced_text)
