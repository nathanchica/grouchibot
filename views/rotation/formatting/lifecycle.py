"""Formatting helpers for `/rotation start` and `/rotation stop` public announcement cards."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from data.rotation.constants import (
    ROTATION_SLOT_NAME_MAX_LENGTH,
    ROTATION_TEAM_NAME_MAX_LENGTH,
    RotationStatus,
)
from data.rotation.models import Rotation
from services.rotation.types import (
    InitialSlotAssignment,
    StartRotationOutcome,
    StopRotationOutcome,
)
from utils.text import escape_discord_text, format_bounded_discord_text, format_discord_timestamp
from views.rotation.formatting.common import (
    MAX_COMPACT_START_MENTIONS_CHARS,
    MAX_DISCORD_ALLOWED_USER_MENTIONS,
    MAX_LAYOUT_VIEW_TEXT_CHARS,
    MAX_ROTATION_INLINE_SLOTS,
    format_rotation_status_label,
    pluralize,
    sum_section_chars,
    truncate_section_to_budget,
)
from views.rotation.formatting.notices import format_rotation_skipped_seed_warnings


@dataclass(frozen=True, slots=True)
class RotationStartedSections:
    """Pre-budgeted TextDisplay sections and pingable user IDs for the public start card."""

    header_text: str
    assignments_text: str
    warnings_text: str | None
    mention_user_ids: tuple[int, ...]


def _format_lifecycle_heading(
    *,
    verb: str,
    rotation: Rotation,
    status: RotationStatus,
) -> str:
    """Formats the shared `## Rotation <Verb> - [alias] Name` heading for lifecycle cards."""
    escaped_alias = escape_discord_text(text=rotation.party.alias, escape_brackets=True)
    escaped_name = escape_discord_text(text=rotation.party.name, escape_brackets=True)
    status_label = format_rotation_status_label(status=status)
    return f"## Rotation {verb} - [{escaped_alias}] {escaped_name} `{status_label}`"


def _group_initial_assignments_by_team(
    *,
    assignments: Sequence[InitialSlotAssignment],
) -> list[tuple[str, list[InitialSlotAssignment]]]:
    """Groups initial slot assignments by team in deterministic `(team_sort_order, slot_sort_order)` order."""
    ordered = sorted(
        assignments,
        key=lambda item: (item.team_sort_order, item.team_id, item.slot_sort_order, item.slot_id),
    )
    groups: dict[UUID, tuple[str, list[InitialSlotAssignment]]] = {}
    for assignment in ordered:
        if assignment.team_id not in groups:
            groups[assignment.team_id] = (assignment.team_name, [])
        groups[assignment.team_id][1].append(assignment)
    return list(groups.values())


def _format_inline_initial_slot(
    *,
    assignment: InitialSlotAssignment,
    max_slot_name_length: int,
) -> str:
    """Formats one slot line for inline initial-start rendering (`<= 25` slots)."""
    escaped_slot = format_bounded_discord_text(
        text=assignment.slot_name,
        max_length=max_slot_name_length,
        escape_brackets=True,
    )
    if assignment.user_id is None:
        return f"• **{escaped_slot}** - OPEN"

    if assignment.is_imminent:
        if assignment.start_utc is not None and assignment.end_utc is not None:
            start_rel = format_discord_timestamp(timestamp=assignment.start_utc, style="R")
            end_time = format_discord_timestamp(timestamp=assignment.end_utc, style="t")
            return f"• **{escaped_slot}** - <@{assignment.user_id}> (starts {start_rel}, until {end_time})"
        if assignment.start_utc is not None:
            start_rel = format_discord_timestamp(timestamp=assignment.start_utc, style="R")
            return f"• **{escaped_slot}** - <@{assignment.user_id}> (starts {start_rel})"
        if assignment.end_utc is not None:
            end_time = format_discord_timestamp(timestamp=assignment.end_utc, style="t")
            return f"• **{escaped_slot}** - <@{assignment.user_id}> (until {end_time})"
        return f"• **{escaped_slot}** - <@{assignment.user_id}> (starting soon)"

    seeded_suffix = " (seeded)" if assignment.was_seeded else ""
    if assignment.end_utc is not None:
        end_time = format_discord_timestamp(timestamp=assignment.end_utc, style="t")
        return f"• **{escaped_slot}** - <@{assignment.user_id}> (until {end_time}){seeded_suffix}"
    return f"• **{escaped_slot}** - <@{assignment.user_id}>{seeded_suffix}"


def _format_bounded_initial_holders(
    *,
    mention_user_ids: Sequence[int],
    max_chars: int | None,
    max_mentions: int = MAX_DISCORD_ALLOWED_USER_MENTIONS,
) -> tuple[str, tuple[int, ...]]:
    """Formats the compact `Initial Holders` mention line and returns the exact user IDs rendered."""
    deduped = tuple(dict.fromkeys(mention_user_ids))
    if not deduped:
        empty_line = "-# No initial holders assigned (all slots OPEN)."
        if max_chars is not None and len(empty_line) > max_chars:
            return "", ()
        return empty_line, ()

    prefix = "**Initial Holders:** "
    total_count = len(deduped)
    eligible = deduped[:max_mentions]

    if max_chars is None:
        mentions_text = ", ".join(f"<@{uid}>" for uid in eligible)
        omitted = total_count - len(eligible)
        suffix = f" (+{omitted} more)" if omitted > 0 else ""
        return f"{prefix}{mentions_text}{suffix}", eligible

    if max_chars <= len(prefix):
        return "", ()

    # Greedily add `<@uid>` tokens while keeping space for a `(+N more)` tail if any remain.
    included: list[int] = []
    used_len = len(prefix)
    for idx, uid in enumerate(eligible):
        token = f"<@{uid}>" if idx == 0 else f", <@{uid}>"
        remaining = total_count - (idx + 1)
        tail = f" (+{remaining} more)" if remaining > 0 else ""
        if used_len + len(token) + len(tail) <= max_chars:
            included.append(uid)
            used_len += len(token)
        else:
            break

    if not included:
        holder_noun = pluralize(count=total_count, singular="holder")
        fallback = f"{prefix}{total_count} initial {holder_noun}"
        if len(fallback) <= max_chars:
            return fallback, ()
        return "", ()

    mentions_text = ", ".join(f"<@{uid}>" for uid in included)
    omitted = total_count - len(included)
    suffix = f" (+{omitted} more)" if omitted > 0 else ""
    return f"{prefix}{mentions_text}{suffix}", tuple(included)


def _format_start_assignments_with_mentions(
    *,
    outcome: StartRotationOutcome,
    max_team_name_length: int = ROTATION_TEAM_NAME_MAX_LENGTH,
    max_slot_name_length: int = ROTATION_SLOT_NAME_MAX_LENGTH,
    max_mentions_chars: int | None = MAX_COMPACT_START_MENTIONS_CHARS,
    max_total_chars: int | None = None,
) -> tuple[str, tuple[int, ...]]:
    """Formats initial assignments in inline or compact mode and returns the rendered mention IDs."""
    if not outcome.initial_assignments:
        return "### Initial Schedule\n*No slots configured.*", ()

    grouped = _group_initial_assignments_by_team(assignments=outcome.initial_assignments)
    if len(outcome.initial_assignments) <= MAX_ROTATION_INLINE_SLOTS:
        # Inline mode (<= 25 slots): show every team and slot with individual holder/OPEN state.
        lines: list[str] = ["### Initial Schedule"]
        for team_name, team_slots in grouped:
            escaped_team = format_bounded_discord_text(
                text=team_name,
                max_length=max_team_name_length,
                escape_brackets=True,
            )
            lines.append(f"**{escaped_team}**")
            for slot in team_slots:
                lines.append(
                    _format_inline_initial_slot(
                        assignment=slot,
                        max_slot_name_length=max_slot_name_length,
                    )
                )
        rendered_mentions = tuple(dict.fromkeys(outcome.mention_user_ids))[:MAX_DISCORD_ALLOWED_USER_MENTIONS]
        return "\n".join(lines), rendered_mentions

    # Compact mode (> 25 slots): show per-team active counts plus a bounded initial-holders mention list.
    team_lines: list[str] = ["### Initial Schedule"]
    for team_name, team_slots in grouped:
        escaped_team = format_bounded_discord_text(
            text=team_name,
            max_length=max_team_name_length,
            escape_brackets=True,
        )
        active_count = sum(1 for item in team_slots if item.user_id is not None and not item.is_imminent)
        imminent_count = sum(1 for item in team_slots if item.user_id is not None and item.is_imminent)
        imminent_suffix = f" ({imminent_count} starting soon)" if imminent_count > 0 else ""
        team_lines.append(f"• **{escaped_team}** - {active_count}/{len(team_slots)} active{imminent_suffix}")

    team_section = "\n".join(team_lines)
    if max_total_chars is not None:
        mention_budget: int | None = max(0, max_total_chars - len(team_section) - 1)
    else:
        mention_budget = max_mentions_chars

    holders_line, rendered_mentions = _format_bounded_initial_holders(
        mention_user_ids=outcome.mention_user_ids,
        max_chars=mention_budget,
    )
    if not holders_line:
        return team_section, rendered_mentions
    return f"{team_section}\n{holders_line}", rendered_mentions


def format_rotation_started_header(
    *,
    rotation: Rotation,
    started_at: datetime,
    horizon_end_utc: datetime,
) -> str:
    """Formats the title and start/horizon timestamp metadata for the public start announcement."""
    heading = _format_lifecycle_heading(verb="Started", rotation=rotation, status=RotationStatus.RUNNING)
    started_ts = format_discord_timestamp(timestamp=started_at, style="t")
    started_rel = format_discord_timestamp(timestamp=started_at, style="R")
    horizon_ts = format_discord_timestamp(timestamp=horizon_end_utc, style="f")
    return f"{heading}\n-# Started {started_ts} ({started_rel}) • Schedule through {horizon_ts}"


def format_rotation_started_assignments(
    *,
    outcome: StartRotationOutcome,
    max_team_name_length: int = ROTATION_TEAM_NAME_MAX_LENGTH,
    max_slot_name_length: int = ROTATION_SLOT_NAME_MAX_LENGTH,
    max_mentions_chars: int | None = MAX_COMPACT_START_MENTIONS_CHARS,
) -> str:
    """Formats initial slot assignments inline (`<= 25` slots) or compactly (`> 25` slots)."""
    text, _ = _format_start_assignments_with_mentions(
        outcome=outcome,
        max_team_name_length=max_team_name_length,
        max_slot_name_length=max_slot_name_length,
        max_mentions_chars=max_mentions_chars,
    )
    return text


def build_rotation_started_sections(*, outcome: StartRotationOutcome) -> RotationStartedSections:
    """Builds `(header, assignments, warnings)` sections guaranteed to fit strictly under 4,000 chars."""
    budget = MAX_LAYOUT_VIEW_TEXT_CHARS - 1
    header_text = format_rotation_started_header(
        rotation=outcome.rotation,
        started_at=outcome.started_at,
        horizon_end_utc=outcome.horizon_end_utc,
    )

    # Step 1: Fast path with full unbounded names, mentions, and skipped-seed details.
    assignments_text, rendered_mentions = _format_start_assignments_with_mentions(
        outcome=outcome,
        max_mentions_chars=None,
    )
    warnings_text = format_rotation_skipped_seed_warnings(
        warnings=outcome.skipped_seeds,
        max_chars=None,
    )
    if sum_section_chars(sections=(header_text, assignments_text, warnings_text)) < MAX_LAYOUT_VIEW_TEXT_CHARS:
        return RotationStartedSections(
            header_text=header_text,
            assignments_text=assignments_text,
            warnings_text=warnings_text,
            mention_user_ids=rendered_mentions,
        )

    # Step 2: Balance assignments and warnings within the remaining budget by tightening name caps.
    remaining_after_header = max(0, budget - len(header_text))
    target_warnings_budget = (
        min(len(warnings_text or ""), max(300, remaining_after_header // 4)) if outcome.skipped_seeds else 0
    )
    assignments_budget = max(0, remaining_after_header - target_warnings_budget)
    is_compact = len(outcome.initial_assignments) > MAX_ROTATION_INLINE_SLOTS

    cap_steps: tuple[tuple[int, int], ...] = (
        (ROTATION_TEAM_NAME_MAX_LENGTH, ROTATION_SLOT_NAME_MAX_LENGTH),
        (36, 24),
        (28, 18),
        (20, 14),
        (14, 10),
        (10, 8),
        (8, 6),
    )
    for team_cap, slot_cap in cap_steps:
        assignments_text, rendered_mentions = _format_start_assignments_with_mentions(
            outcome=outcome,
            max_team_name_length=team_cap,
            max_slot_name_length=slot_cap,
            max_total_chars=assignments_budget,
        )
        if len(assignments_text) > assignments_budget:
            continue
        # In compact mode, keep tightening team names if they left zero room for initial-holder mentions.
        if is_compact and outcome.mention_user_ids and not rendered_mentions and team_cap > 8:
            continue

        remaining_for_warnings = max(0, remaining_after_header - len(assignments_text))
        warnings_text = (
            format_rotation_skipped_seed_warnings(
                warnings=outcome.skipped_seeds,
                max_chars=remaining_for_warnings,
                max_team_name_length=min(team_cap, 24),
                max_slot_name_length=min(slot_cap, 18),
                include_prerequisite_details=(remaining_for_warnings >= 500),
            )
            if outcome.skipped_seeds
            else None
        )
        if sum_section_chars(sections=(header_text, assignments_text, warnings_text)) < MAX_LAYOUT_VIEW_TEXT_CHARS:
            return RotationStartedSections(
                header_text=header_text,
                assignments_text=assignments_text,
                warnings_text=warnings_text,
                mention_user_ids=rendered_mentions,
            )

    # Step 3: Final safety clamp for adversarial inputs so total TextDisplay content stays < 4,000 chars.
    warnings_budget = max(0, remaining_after_header // 4) if outcome.skipped_seeds else 0
    warnings_text = (
        format_rotation_skipped_seed_warnings(
            warnings=outcome.skipped_seeds,
            max_chars=warnings_budget,
            max_team_name_length=12,
            max_slot_name_length=10,
            include_prerequisite_details=False,
        )
        if outcome.skipped_seeds
        else None
    )
    if warnings_text is not None and len(warnings_text) > warnings_budget:
        warnings_text = truncate_section_to_budget(text=warnings_text, max_chars=warnings_budget) or None

    assignments_limit = max(0, budget - len(header_text) - len(warnings_text or ""))
    assignments_text = truncate_section_to_budget(text=assignments_text, max_chars=assignments_limit)

    # Keep only user IDs whose `<@uid>` mention actually survived truncation, capped at Discord's 100-user limit.
    surviving_mentions = tuple(
        uid for uid in dict.fromkeys(outcome.mention_user_ids) if f"<@{uid}>" in assignments_text
    )[:MAX_DISCORD_ALLOWED_USER_MENTIONS]
    return RotationStartedSections(
        header_text=header_text,
        assignments_text=assignments_text,
        warnings_text=warnings_text,
        mention_user_ids=surviving_mentions,
    )


def format_rotation_stopped_card(*, outcome: StopRotationOutcome) -> str:
    """Formats the non-pinging public confirmation card when a running rotation is stopped."""
    heading = _format_lifecycle_heading(
        verb="Stopped",
        rotation=outcome.rotation,
        status=RotationStatus.STOPPED,
    )
    stopped_ts = format_discord_timestamp(timestamp=outcome.stopped_at, style="t")
    stopped_rel = format_discord_timestamp(timestamp=outcome.stopped_at, style="R")

    ended_noun = pluralize(count=outcome.truncated_shift_count, singular="shift")
    cleared_noun = pluralize(count=outcome.deleted_future_shift_count, singular="shift")
    lines: list[str] = [
        heading,
        f"-# Stopped {stopped_ts} ({stopped_rel})",
        "",
        (
            f"• Ended **{outcome.truncated_shift_count}** active {ended_noun} and cleared "
            f"**{outcome.deleted_future_shift_count}** upcoming {cleared_noun}."
        ),
    ]
    if outcome.cancelled_fill_request_count > 0:
        fill_noun = pluralize(count=outcome.cancelled_fill_request_count, singular="fill request")
        lines.append(f"• Cancelled **{outcome.cancelled_fill_request_count}** active {fill_noun}.")
    if outcome.deleted_opt_out_count > 0:
        opt_out_noun = pluralize(count=outcome.deleted_opt_out_count, singular="opt-out")
        lines.append(f"• Cleared **{outcome.deleted_opt_out_count}** scheduled {opt_out_noun}.")
    lines.append("-# Roster members, teams, slots, and priority lists were preserved. Run `/rotation start` to resume.")
    return "\n".join(lines)
