"""Pure waitlist ordering, compaction, position parsing, and diff helpers for guild applications."""

import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import Final

from domain.guild_applications.constants import (
    GUILD_APPLICATIONS_MAX_WAITLIST_SIZE,
    MAX_LIVE_THREAD_POSITION_UPDATES,
    GuildApplicationStatus,
)
from domain.guild_applications.models import WaitlistEntry, WaitlistPositionRow, WaitlistPositionShift
from domain.guild_applications.waitlist_errors import WaitlistError
from utils.text import normalize_single_line
from utils.validation import is_strict_int, require_non_negative_int, require_positive_int, require_strict_int

_MIN_WAITLIST_POSITION: Final[int] = 1
# Cap parsed digits for int_max_str_digits safety and to keep error context values bounded for display.
_MAX_PARSED_POSITION_DIGITS: Final[int] = 12
_WAITLIST_POSITION_RE: Final[re.Pattern[str]] = re.compile(r"^(?:#([0-9]+)|(-?[0-9]+))$")
_WAITLIST_UPDATE_ROW_TYPES: Final[tuple[type[object], ...]] = (
    WaitlistPositionShift,
    WaitlistEntry,
    WaitlistPositionRow,
)

type WaitlistUpdateRow = WaitlistPositionShift | WaitlistEntry | WaitlistPositionRow


@dataclass(frozen=True, slots=True, kw_only=True)
class WaitlistSlot:
    """Single application slot with its 1-based waitlist position."""

    application_id: int
    position: int

    def __post_init__(self) -> None:
        require_positive_int(value=self.application_id, name="application_id")
        require_positive_int(value=self.position, name="position")


@dataclass(frozen=True, slots=True, kw_only=True)
class WaitlistPositionChange:
    """Records an existing waitlisted application that moved from one position to another."""

    application_id: int
    old_position: int
    new_position: int

    def __post_init__(self) -> None:
        require_positive_int(value=self.application_id, name="application_id")
        require_positive_int(value=self.old_position, name="old_position")
        require_positive_int(value=self.new_position, name="new_position")
        if self.old_position == self.new_position:
            raise ValueError("old_position and new_position must differ")


@dataclass(frozen=True, slots=True, kw_only=True)
class WaitlistDiff:
    """Summarizes waitlist rank shifts, additions, removals, and live thread update eligibility."""

    changes: tuple[WaitlistPositionChange, ...]
    added: tuple[WaitlistSlot, ...]
    removed: tuple[WaitlistSlot, ...]
    previous_total: int
    new_total: int
    live_update_threshold: int = MAX_LIVE_THREAD_POSITION_UPDATES

    def __post_init__(self) -> None:
        require_non_negative_int(value=self.previous_total, name="previous_total")
        require_non_negative_int(value=self.new_total, name="new_total")
        require_non_negative_int(value=self.live_update_threshold, name="live_update_threshold")

    @property
    def affected_count(self) -> int:
        """Returns how many existing waitlisted applications changed position."""
        return len(self.changes)

    @property
    def exceeds_live_update_threshold(self) -> bool:
        """Returns True when too many applicants shifted for live thread fan-out updates."""
        return len(self.changes) > self.live_update_threshold

    @property
    def should_update_threads(self) -> bool:
        """Returns True when shifted applicants should receive live thread position updates."""
        return 0 < len(self.changes) <= self.live_update_threshold

    @property
    def live_thread_updates(self) -> tuple[WaitlistPositionChange, ...]:
        """Returns position changes eligible for live thread updates, or an empty tuple if over threshold."""
        return self.changes if self.should_update_threads else ()

    def select_live_thread_updates(
        self,
        *,
        eligible_application_ids: Collection[int],
    ) -> tuple[WaitlistPositionChange, ...]:
        """Filters changes to eligible IDs (e.g. `waitlist_pending`) before enforcing `live_update_threshold`."""
        # Validate every supplied ID up front so malformed caller input always raises immediately.
        eligible_ids = {
            require_positive_int(value=app_id, name="eligible_application_ids") for app_id in eligible_application_ids
        }
        if not eligible_ids:
            return ()
        filtered = tuple(change for change in self.changes if change.application_id in eligible_ids)
        return filtered if 0 < len(filtered) <= self.live_update_threshold else ()


@dataclass(frozen=True, slots=True, kw_only=True)
class WaitlistAppendResult:
    """Result of appending a new application to the end of a waitlist."""

    added_entry: WaitlistSlot
    entries: tuple[WaitlistSlot, ...]
    diff: WaitlistDiff

    @property
    def total(self) -> int:
        """Returns the updated waitlist length after appending."""
        return len(self.entries)


@dataclass(frozen=True, slots=True, kw_only=True)
class WaitlistReorderResult:
    """Result of moving a waitlisted application to a target 1-based position."""

    application_id: int
    old_position: int
    new_position: int
    entries: tuple[WaitlistSlot, ...]
    diff: WaitlistDiff

    @property
    def is_noop(self) -> bool:
        """Returns True when the application stayed at its original position."""
        return self.old_position == self.new_position


@dataclass(frozen=True, slots=True, kw_only=True)
class WaitlistRemovalResult:
    """Result of removing a waitlisted application and compacting remaining positions."""

    removed_entry: WaitlistSlot
    entries: tuple[WaitlistSlot, ...]
    diff: WaitlistDiff


@dataclass(frozen=True, slots=True, kw_only=True)
class WaitlistCompactionResult:
    """Result of compacting a potentially gapped waitlist snapshot to contiguous positions 1..N."""

    entries: tuple[WaitlistSlot, ...]
    diff: WaitlistDiff


def _validate_waitlist_snapshot(
    *,
    entries: Sequence[WaitlistSlot],
    require_contiguous: bool,
    max_size: int | None,
) -> tuple[WaitlistSlot, ...]:
    """Validates uniqueness, optional capacity, and optional 1..N contiguity, returning position-sorted slots."""
    # Phase 1: Check optional size ceiling before scanning individual rows.
    if max_size is not None and len(entries) > max_size:
        raise ValueError(f"entries length {len(entries)} exceeds max_size {max_size}")

    # Phase 2: Ensure each application ID and position appears only once.
    seen_application_ids: set[int] = set()
    seen_positions: set[int] = set()
    for entry in entries:
        if entry.application_id in seen_application_ids:
            raise ValueError(f"entries contains duplicate application_id {entry.application_id}")
        if entry.position in seen_positions:
            raise ValueError(f"entries contains duplicate position {entry.position}")
        seen_application_ids.add(entry.application_id)
        seen_positions.add(entry.position)

    # Phase 3: Sort ascending by position and verify contiguous 1..N numbering when required.
    sorted_entries = tuple(sorted(entries, key=lambda entry: entry.position))
    if require_contiguous:
        for expected_position, entry in enumerate(sorted_entries, start=_MIN_WAITLIST_POSITION):
            if entry.position != expected_position:
                raise ValueError("entries must have contiguous positions 1..N")
    return sorted_entries


def _build_waitlist_diff(
    *,
    before: tuple[WaitlistSlot, ...],
    after: tuple[WaitlistSlot, ...],
    live_update_threshold: int,
) -> WaitlistDiff:
    """Computes added, removed, and shifted waitlist entries between two sorted snapshots."""
    before_by_id = {entry.application_id: entry for entry in before}
    after_by_id = {entry.application_id: entry for entry in after}

    added = tuple(entry for entry in after if entry.application_id not in before_by_id)
    removed = tuple(entry for entry in before if entry.application_id not in after_by_id)

    # Walk `after` in ascending position order so `changes` is deterministically sorted by new_position.
    changes = tuple(
        WaitlistPositionChange(
            application_id=entry.application_id,
            old_position=before_by_id[entry.application_id].position,
            new_position=entry.position,
        )
        for entry in after
        if entry.application_id in before_by_id and before_by_id[entry.application_id].position != entry.position
    )

    return WaitlistDiff(
        changes=changes,
        added=added,
        removed=removed,
        previous_total=len(before),
        new_total=len(after),
        live_update_threshold=live_update_threshold,
    )


def _is_non_string_sequence(*, value: object) -> bool:
    """Returns True when `value` is a `Sequence` other than `str`, `bytes`, `bytearray`, or `memoryview`."""
    return not isinstance(value, str | bytes | bytearray | memoryview) and isinstance(value, Sequence)


def _is_waitlist_update_row(*, value: object) -> bool:
    """Returns True when `value` is one of the supported waitlist row dataclasses."""
    return isinstance(value, _WAITLIST_UPDATE_ROW_TYPES)


def select_pending_waitlist_thread_updates[RowT: WaitlistUpdateRow](
    *,
    rows: Sequence[RowT],
    live_update_threshold: int = MAX_LIVE_THREAD_POSITION_UPDATES,
) -> tuple[RowT, ...]:
    """Filters waitlist rows to `WAITLIST_PENDING` in order before applying the live-thread update cap."""
    # Phase 1: Validate threshold and container type (rejecting text/bytes-like sequences up front).
    require_non_negative_int(value=live_update_threshold, name="live_update_threshold")
    if not _is_non_string_sequence(value=rows):
        raise ValueError("rows must be a sequence of waitlist row models")

    # Phase 2: Validate element types and unique application IDs, collecting pending rows in order.
    seen_application_ids: set[int] = set()
    pending_rows: list[RowT] = []
    for row in rows:
        if not _is_waitlist_update_row(value=row):
            raise ValueError(
                "rows entries must be WaitlistPositionShift, WaitlistEntry, or WaitlistPositionRow instances"
            )
        if row.application_id in seen_application_ids:
            raise ValueError(f"rows contains duplicate application_id {row.application_id}")
        seen_application_ids.add(row.application_id)
        if row.status is GuildApplicationStatus.WAITLIST_PENDING:
            pending_rows.append(row)

    # Phase 3: Enforce the live-update threshold strictly against the filtered pending count.
    if 0 < len(pending_rows) <= live_update_threshold:
        return tuple(pending_rows)
    return ()


def parse_waitlist_position(*, raw_position: str, waitlist_size: int | None = None) -> int:
    """Parses and range-checks a user-entered waitlist position string (e.g. `2` or `#2`)."""
    # Phase 1: Validate the optional waitlist size ceiling used as the upper range bound.
    if waitlist_size is not None and (
        not is_strict_int(waitlist_size)
        or waitlist_size < _MIN_WAITLIST_POSITION
        or waitlist_size > GUILD_APPLICATIONS_MAX_WAITLIST_SIZE
    ):
        raise ValueError(
            f"waitlist_size must be an integer between {_MIN_WAITLIST_POSITION} "
            f"and {GUILD_APPLICATIONS_MAX_WAITLIST_SIZE}"
        )
    upper_bound = GUILD_APPLICATIONS_MAX_WAITLIST_SIZE if waitlist_size is None else waitlist_size

    # Phase 2: Normalize whitespace and match either `#<digits>` or an optional-sign integer.
    normalized = normalize_single_line(text=raw_position)
    match = _WAITLIST_POSITION_RE.match(normalized) if normalized is not None else None
    if match is None:
        raise WaitlistError.invalid_position(
            raw_position=raw_position,
            waitlist_size=waitlist_size,
            min_position=_MIN_WAITLIST_POSITION,
            max_position=upper_bound,
        )

    # Phase 3: Narrow matched regex groups for strict typing, convert digits safely, and enforce bounds.
    hash_digits: str | None = match.group(1)
    signed_digits: str | None = match.group(2)
    if hash_digits is not None:
        raw_digits = hash_digits
    elif signed_digits is not None:
        raw_digits = signed_digits
    else:
        raise WaitlistError.invalid_position(
            raw_position=raw_position,
            waitlist_size=waitlist_size,
            min_position=_MIN_WAITLIST_POSITION,
            max_position=upper_bound,
        )

    is_negative = raw_digits.startswith("-")
    unsigned_digits = raw_digits[1:] if is_negative else raw_digits
    significant_digits = unsigned_digits.lstrip("0")

    if not significant_digits:
        parsed_position = 0
    elif len(significant_digits) > _MAX_PARSED_POSITION_DIGITS:
        raise WaitlistError.position_out_of_range(
            target_position=None,
            min_position=_MIN_WAITLIST_POSITION,
            max_position=upper_bound,
            waitlist_size=waitlist_size,
        )
    else:
        parsed_position = int(significant_digits)
        if is_negative:
            parsed_position = -parsed_position

    if parsed_position < _MIN_WAITLIST_POSITION or parsed_position > upper_bound:
        raise WaitlistError.position_out_of_range(
            target_position=parsed_position,
            min_position=_MIN_WAITLIST_POSITION,
            max_position=upper_bound,
            waitlist_size=waitlist_size,
        )
    return parsed_position


def calculate_waitlist_diff(
    *,
    before: Sequence[WaitlistSlot],
    after: Sequence[WaitlistSlot],
    live_update_threshold: int = MAX_LIVE_THREAD_POSITION_UPDATES,
) -> WaitlistDiff:
    """Calculates added, removed, and shifted waitlist positions between two snapshots."""
    require_non_negative_int(value=live_update_threshold, name="live_update_threshold")
    sorted_before = _validate_waitlist_snapshot(entries=before, require_contiguous=False, max_size=None)
    sorted_after = _validate_waitlist_snapshot(entries=after, require_contiguous=False, max_size=None)
    return _build_waitlist_diff(
        before=sorted_before,
        after=sorted_after,
        live_update_threshold=live_update_threshold,
    )


def append_to_waitlist(
    *,
    entries: Sequence[WaitlistSlot],
    application_id: int,
    max_size: int = GUILD_APPLICATIONS_MAX_WAITLIST_SIZE,
) -> WaitlistAppendResult:
    """Appends an application to the end of a contiguous waitlist if not already present or full."""
    # Phase 1: Validate inputs and current waitlist integrity.
    if (
        not is_strict_int(max_size)
        or max_size < _MIN_WAITLIST_POSITION
        or max_size > GUILD_APPLICATIONS_MAX_WAITLIST_SIZE
    ):
        raise ValueError(
            f"max_size must be an integer between {_MIN_WAITLIST_POSITION} and {GUILD_APPLICATIONS_MAX_WAITLIST_SIZE}"
        )
    require_positive_int(value=application_id, name="application_id")
    sorted_before = _validate_waitlist_snapshot(entries=entries, require_contiguous=True, max_size=max_size)

    # Phase 2: Reject duplicate membership before checking capacity so full waitlists report duplicates clearly.
    for entry in sorted_before:
        if entry.application_id == application_id:
            raise WaitlistError.application_already_waitlisted(
                application_id=application_id,
                current_position=entry.position,
                waitlist_size=len(sorted_before),
            )

    if len(sorted_before) >= max_size:
        raise WaitlistError.waitlist_full(
            waitlist_size=len(sorted_before),
            max_size=max_size,
        )

    # Phase 3: Append at position N + 1 and compute the diff.
    added_entry = WaitlistSlot(
        application_id=application_id,
        position=len(sorted_before) + 1,
    )
    sorted_after = (*sorted_before, added_entry)
    diff = _build_waitlist_diff(
        before=sorted_before,
        after=sorted_after,
        live_update_threshold=MAX_LIVE_THREAD_POSITION_UPDATES,
    )
    return WaitlistAppendResult(
        added_entry=added_entry,
        entries=sorted_after,
        diff=diff,
    )


def reorder_waitlist(
    *,
    entries: Sequence[WaitlistSlot],
    application_id: int,
    target_position: int,
    live_update_threshold: int = MAX_LIVE_THREAD_POSITION_UPDATES,
) -> WaitlistReorderResult:
    """Moves a waitlisted application to `target_position` and shifts intermediate entries across 1..N."""
    # Phase 1: Validate inputs and contiguous waitlist snapshot.
    require_positive_int(value=application_id, name="application_id")
    require_strict_int(value=target_position, name="target_position")
    require_non_negative_int(value=live_update_threshold, name="live_update_threshold")
    sorted_before = _validate_waitlist_snapshot(
        entries=entries,
        require_contiguous=True,
        max_size=GUILD_APPLICATIONS_MAX_WAITLIST_SIZE,
    )

    # Phase 2: Check membership before target bounds so missing IDs always report not-waitlisted.
    waitlist_size = len(sorted_before)
    current_entry = next((entry for entry in sorted_before if entry.application_id == application_id), None)
    if current_entry is None:
        raise WaitlistError.application_not_waitlisted(
            application_id=application_id,
            waitlist_size=waitlist_size,
        )

    if target_position < _MIN_WAITLIST_POSITION or target_position > waitlist_size:
        raise WaitlistError.position_out_of_range(
            target_position=target_position,
            min_position=_MIN_WAITLIST_POSITION,
            max_position=waitlist_size,
            waitlist_size=waitlist_size,
        )

    # Phase 3: Short-circuit no-op moves without rewriting entries.
    if current_entry.position == target_position:
        diff = _build_waitlist_diff(
            before=sorted_before,
            after=sorted_before,
            live_update_threshold=live_update_threshold,
        )
        return WaitlistReorderResult(
            application_id=application_id,
            old_position=current_entry.position,
            new_position=target_position,
            entries=sorted_before,
            diff=diff,
        )

    # Phase 4: Move the application to its new slot, renumber 1..N, and build the shift diff.
    ordered_ids = [entry.application_id for entry in sorted_before]
    moved_id = ordered_ids.pop(current_entry.position - 1)
    ordered_ids.insert(target_position - 1, moved_id)
    sorted_after = tuple(
        WaitlistSlot(application_id=app_id, position=position)
        for position, app_id in enumerate(ordered_ids, start=_MIN_WAITLIST_POSITION)
    )
    diff = _build_waitlist_diff(
        before=sorted_before,
        after=sorted_after,
        live_update_threshold=live_update_threshold,
    )
    return WaitlistReorderResult(
        application_id=application_id,
        old_position=current_entry.position,
        new_position=target_position,
        entries=sorted_after,
        diff=diff,
    )


def remove_from_waitlist(
    *,
    entries: Sequence[WaitlistSlot],
    application_id: int,
    live_update_threshold: int = MAX_LIVE_THREAD_POSITION_UPDATES,
) -> WaitlistRemovalResult:
    """Removes a waitlisted application and compacts the remaining entries to contiguous positions 1..(N-1)."""
    # Phase 1: Validate inputs and contiguous waitlist snapshot.
    require_positive_int(value=application_id, name="application_id")
    require_non_negative_int(value=live_update_threshold, name="live_update_threshold")
    sorted_before = _validate_waitlist_snapshot(
        entries=entries,
        require_contiguous=True,
        max_size=GUILD_APPLICATIONS_MAX_WAITLIST_SIZE,
    )

    # Phase 2: Ensure the target application is currently on the waitlist.
    removed_entry = next((entry for entry in sorted_before if entry.application_id == application_id), None)
    if removed_entry is None:
        raise WaitlistError.application_not_waitlisted(
            application_id=application_id,
            waitlist_size=len(sorted_before),
        )

    # Phase 3: Remove the entry, compact remaining rows to 1..(N-1), and compute shifted entries.
    remaining_ids = [entry.application_id for entry in sorted_before if entry.application_id != application_id]
    sorted_after = tuple(
        WaitlistSlot(application_id=app_id, position=position)
        for position, app_id in enumerate(remaining_ids, start=_MIN_WAITLIST_POSITION)
    )
    diff = _build_waitlist_diff(
        before=sorted_before,
        after=sorted_after,
        live_update_threshold=live_update_threshold,
    )
    return WaitlistRemovalResult(
        removed_entry=removed_entry,
        entries=sorted_after,
        diff=diff,
    )


def compact_waitlist(
    *,
    entries: Sequence[WaitlistSlot],
    live_update_threshold: int = MAX_LIVE_THREAD_POSITION_UPDATES,
) -> WaitlistCompactionResult:
    """Renumbers a potentially gapped waitlist snapshot in ascending position order to 1..N."""
    require_non_negative_int(value=live_update_threshold, name="live_update_threshold")
    sorted_before = _validate_waitlist_snapshot(
        entries=entries,
        require_contiguous=False,
        max_size=GUILD_APPLICATIONS_MAX_WAITLIST_SIZE,
    )
    sorted_after = tuple(
        WaitlistSlot(application_id=entry.application_id, position=position)
        for position, entry in enumerate(sorted_before, start=_MIN_WAITLIST_POSITION)
    )
    diff = _build_waitlist_diff(
        before=sorted_before,
        after=sorted_after,
        live_update_threshold=live_update_threshold,
    )
    return WaitlistCompactionResult(
        entries=sorted_after,
        diff=diff,
    )
