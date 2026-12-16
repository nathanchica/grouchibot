from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Final
from uuid import UUID

import portion as P

from data.common.validators import ensure_utc_datetime
from data.rotation.constants import (
    MAX_SHIFT_DURATION_HOURS,
    MAX_SHIFT_DURATION_SECONDS,
    RotationCheckinStatus,
    RotationShiftSource,
)
from services.rotation.grid import build_schedule_blocks, is_on_30m_grid, round_nearest_30m

ROTATION_MIN_AUTO_SHIFT_MINUTES: Final[int] = 60
ROTATION_START_IMMINENT_MINUTES: Final[int] = 10
ROTATION_FAIRNESS_WINDOW_DAYS: Final[int] = 7

MAX_SHIFT_DURATION: Final[timedelta] = timedelta(hours=MAX_SHIFT_DURATION_HOURS)
MIN_AUTO_SHIFT_DURATION: Final[timedelta] = timedelta(minutes=ROTATION_MIN_AUTO_SHIFT_MINUTES)
FAIRNESS_WINDOW: Final[timedelta] = timedelta(days=ROTATION_FAIRNESS_WINDOW_DAYS)
START_IMMINENT_WINDOW: Final[timedelta] = timedelta(minutes=ROTATION_START_IMMINENT_MINUTES)

type CandidateSortKey = tuple[int, int, int, int, datetime, int]
type SlotRank = tuple[int, int, UUID]


def _validate_positive_snowflake(*, value: int, field_name: str) -> None:
    """Checks that a Discord ID is a whole number greater than zero."""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{field_name} must be a positive integer")


@dataclass(frozen=True, slots=True)
class EngineSlotSpec:
    """Pure slot configuration and priority member set passed into the scheduling solver."""

    slot_id: UUID
    team_id: UUID
    team_sort_order: int
    slot_sort_order: int
    priority_user_ids: frozenset[int] = frozenset()

    def __post_init__(self) -> None:
        if not isinstance(self.slot_id, UUID):
            raise ValueError("slot_id must be a UUID")
        if not isinstance(self.team_id, UUID):
            raise ValueError("team_id must be a UUID")
        for uid in self.priority_user_ids:
            _validate_positive_snowflake(value=uid, field_name="priority_user_id")


@dataclass(frozen=True, slots=True)
class EngineCandidateSpec:
    """Pure candidate snapshot with projected UTC availability and opt-out intervals."""

    user_id: int
    joined_at: datetime
    character_level: int | None = None
    availability: P.Interval = field(default_factory=P.empty)
    opt_outs: P.Interval = field(default_factory=P.empty)

    def __post_init__(self) -> None:
        _validate_positive_snowflake(value=self.user_id, field_name="user_id")
        if self.character_level is not None and (
            isinstance(self.character_level, bool)
            or not isinstance(self.character_level, int)
            or self.character_level < 0
        ):
            raise ValueError("character_level must be a non-negative integer or None")
        object.__setattr__(self, "joined_at", ensure_utc_datetime(self.joined_at))

    @property
    def classicrank_tier(self) -> int:
        """Returns `0` when the candidate has a cached ClassicRank level, or `1` when unscanned."""
        return 0 if self.character_level is not None else 1


@dataclass(frozen=True, slots=True)
class EngineExistingShift:
    """Pure shift record representing historical, locked, straddling, or cross-rotation shifts."""

    shift_id: UUID | None
    slot_id: UUID
    user_id: int
    start_utc: datetime
    end_utc: datetime
    source: RotationShiftSource
    checkin_status: RotationCheckinStatus
    is_from_other_rotation: bool = False

    def __post_init__(self) -> None:
        if self.shift_id is not None and not isinstance(self.shift_id, UUID):
            raise ValueError("shift_id must be a UUID or None")
        if not isinstance(self.slot_id, UUID):
            raise ValueError("slot_id must be a UUID")
        _validate_positive_snowflake(value=self.user_id, field_name="user_id")
        if not isinstance(self.source, RotationShiftSource):
            raise ValueError("source must be a RotationShiftSource value")
        if not isinstance(self.checkin_status, RotationCheckinStatus):
            raise ValueError("checkin_status must be a RotationCheckinStatus value")

        start = ensure_utc_datetime(self.start_utc)
        end = ensure_utc_datetime(self.end_utc)
        if end <= start:
            raise ValueError("end_utc must be after start_utc")
        # Frozen dataclasses block normal assignment, so store normalized UTC timestamps via object.__setattr__.
        object.__setattr__(self, "start_utc", start)
        object.__setattr__(self, "end_utc", end)


@dataclass(frozen=True, slots=True)
class SchedulingRequest:
    """Immutable snapshot of all inputs needed to compute a rotation schedule deterministically."""

    now_utc: datetime
    window_start_utc: datetime
    recompute_start_utc: datetime
    horizon_end_utc: datetime
    is_initial_start: bool = False
    slots: tuple[EngineSlotSpec, ...] = ()
    candidates: tuple[EngineCandidateSpec, ...] = ()
    rotation_shifts: tuple[EngineExistingShift, ...] = ()
    other_server_shifts: tuple[EngineExistingShift, ...] = ()

    def __post_init__(self) -> None:
        now = ensure_utc_datetime(self.now_utc)
        window_start = ensure_utc_datetime(self.window_start_utc)
        recompute_start = ensure_utc_datetime(self.recompute_start_utc)
        horizon_end = ensure_utc_datetime(self.horizon_end_utc)

        if window_start >= horizon_end:
            raise ValueError("window_start_utc must be before horizon_end_utc")
        if recompute_start < window_start:
            raise ValueError("recompute_start_utc cannot be before window_start_utc")
        if recompute_start < now:
            raise ValueError("recompute_start_utc cannot be before now_utc")

        slot_ids = [slot.slot_id for slot in self.slots]
        if len(slot_ids) != len(set(slot_ids)):
            raise ValueError("slots must have unique slot_id values")

        candidate_ids = [candidate.user_id for candidate in self.candidates]
        if len(candidate_ids) != len(set(candidate_ids)):
            raise ValueError("candidates must have unique user_id values")

        # Store normalized UTC timestamps on the frozen dataclass.
        object.__setattr__(self, "now_utc", now)
        object.__setattr__(self, "window_start_utc", window_start)
        object.__setattr__(self, "recompute_start_utc", recompute_start)
        object.__setattr__(self, "horizon_end_utc", horizon_end)


@dataclass(frozen=True, slots=True)
class PlannedNewShift:
    """New `auto` shift row emitted by the solver for insertion."""

    slot_id: UUID
    user_id: int
    start_utc: datetime
    end_utc: datetime
    source: RotationShiftSource = RotationShiftSource.AUTO
    checkin_status: RotationCheckinStatus = RotationCheckinStatus.PENDING

    def __post_init__(self) -> None:
        if not isinstance(self.slot_id, UUID):
            raise ValueError("slot_id must be a UUID")
        _validate_positive_snowflake(value=self.user_id, field_name="user_id")
        if not isinstance(self.source, RotationShiftSource):
            raise ValueError("source must be a RotationShiftSource value")
        if not isinstance(self.checkin_status, RotationCheckinStatus):
            raise ValueError("checkin_status must be a RotationCheckinStatus value")

        start = ensure_utc_datetime(self.start_utc)
        end = ensure_utc_datetime(self.end_utc)
        if end <= start:
            raise ValueError("end_utc must be after start_utc")
        if end - start > MAX_SHIFT_DURATION:
            raise ValueError(f"Planned shift duration cannot exceed {MAX_SHIFT_DURATION_HOURS} hours")
        object.__setattr__(self, "start_utc", start)
        object.__setattr__(self, "end_utc", end)


@dataclass(frozen=True, slots=True)
class PlannedShiftEndUpdate:
    """In-place `end_utc` trim or extension for a straddling unlocked `auto` shift."""

    shift_id: UUID
    old_end_utc: datetime
    new_end_utc: datetime

    def __post_init__(self) -> None:
        if not isinstance(self.shift_id, UUID):
            raise ValueError("shift_id must be a UUID")
        old_end = ensure_utc_datetime(self.old_end_utc)
        new_end = ensure_utc_datetime(self.new_end_utc)
        if new_end == old_end:
            raise ValueError("new_end_utc must differ from old_end_utc")
        object.__setattr__(self, "old_end_utc", old_end)
        object.__setattr__(self, "new_end_utc", new_end)


@dataclass(frozen=True, slots=True)
class SchedulingPlan:
    """Complete diff and final timeline produced by `compute_rotation_schedule`."""

    delete_shift_ids: tuple[UUID, ...]
    end_updates: tuple[PlannedShiftEndUpdate, ...]
    new_shifts: tuple[PlannedNewShift, ...]
    final_shifts: tuple[EngineExistingShift, ...]


@dataclass(slots=True)
class _ActiveAutoDraft:
    """Mutable builder for a newly coalesced `auto` shift row during the block sweep."""

    slot_id: UUID
    user_id: int
    start_utc: datetime
    end_utc: datetime
    chain_start_utc: datetime
    continues_from_manual_or_fill: bool
    force_pending: bool


@dataclass(frozen=True, slots=True)
class _SlotStint:
    """Tracks the player holding a slot at the end of the previous block for continuity carry-forward."""

    user_id: int
    end_utc: datetime
    row_start_utc: datetime
    chain_start_utc: datetime
    straddling_shift: EngineExistingShift | None = None
    active_draft: _ActiveAutoDraft | None = None
    locked_source: RotationShiftSource | None = None


@dataclass(slots=True)
class _SweepState:
    """Cross-block mutable state carried across the entire scheduling sweep."""

    ordered_slots: tuple[EngineSlotSpec, ...]
    slot_rank: dict[UUID, SlotRank]
    candidate_by_id: dict[int, EngineCandidateSpec]
    locked_shifts: list[EngineExistingShift]
    deleted_shifts: list[EngineExistingShift]
    straddling_shifts: list[EngineExistingShift]
    user_rotation_intervals: dict[int, P.Interval]
    user_busy_intervals: dict[int, P.Interval]
    slot_locked_intervals: dict[UUID, P.Interval]
    locked_by_slot: dict[UUID, list[EngineExistingShift]]
    straddling_end_by_id: dict[UUID, datetime]
    stint_by_slot: dict[UUID, _SlotStint]
    drafts: list[_ActiveAutoDraft] = field(default_factory=list)


@dataclass(slots=True)
class _BlockContext:
    """Per-block working state used during carry-forward and the three assignment passes."""

    b_start: datetime
    b_end: datetime
    block_interval: P.Interval
    required_end: datetime
    next_stint_by_slot: dict[UUID, _SlotStint]
    remaining_open_slots: dict[UUID, EngineSlotSpec]
    assigned_users_in_block: set[int] = field(default_factory=set)
    capped_out_at_block: set[tuple[int, UUID]] = field(default_factory=set)
    sort_key_cache: dict[int, CandidateSortKey] = field(default_factory=dict)


def _is_locked_shift(*, shift: EngineExistingShift, now_utc: datetime, recompute_start_utc: datetime) -> bool:
    """Returns True when a rotation shift must remain untouched by unlocked recomputation."""
    # Completed or currently active shifts are never modified.
    if shift.start_utc <= now_utc:
        return True
    # Manual overrides, seeds, and claimed fill shifts are always preserved.
    if shift.source in (RotationShiftSource.MANUAL, RotationShiftSource.FILL):
        return True
    # Auto shifts that already entered check-in or fill workflows are locked.
    if shift.checkin_status in (
        RotationCheckinStatus.PINGED,
        RotationCheckinStatus.CONFIRMED,
        RotationCheckinStatus.SEEKING_FILL,
    ):
        return True
    # Shifts ending at or before the recompute cutoff fall outside the recompute window.
    return shift.end_utc <= recompute_start_utc


def _partition_existing_shifts(
    *,
    request: SchedulingRequest,
) -> tuple[list[EngineExistingShift], list[EngineExistingShift], list[EngineExistingShift]]:
    """Splits rotation shifts into locked, deleted unlocked, and straddling unlocked groups."""
    locked_shifts: list[EngineExistingShift] = []
    deleted_shifts: list[EngineExistingShift] = []
    straddling_shifts: list[EngineExistingShift] = []

    for shift in request.rotation_shifts:
        if _is_locked_shift(
            shift=shift,
            now_utc=request.now_utc,
            recompute_start_utc=request.recompute_start_utc,
        ):
            locked_shifts.append(shift)
            continue

        if shift.shift_id is None:
            raise ValueError("Unlocked rotation shift must have a non-None shift_id")
        if shift.start_utc >= request.recompute_start_utc:
            deleted_shifts.append(shift)
        else:
            straddling_shifts.append(shift)

    return locked_shifts, deleted_shifts, straddling_shifts


def _resolve_contiguous_chain_start(
    *,
    slot_id: UUID,
    user_id: int,
    shift_start_utc: datetime,
    anchor_end_utc: datetime,
    locked_by_slot: Mapping[UUID, Sequence[EngineExistingShift]],
) -> datetime:
    """Finds the earliest contiguous start time for the same user on `slot_id` within the 18h cap."""
    chain_start = shift_start_utc
    slot_shifts = locked_by_slot.get(slot_id, ())
    # Walk backwards across adjacent locked shifts for the same user without crossing a prior 18h boundary.
    while True:
        matched_prev: EngineExistingShift | None = None
        for prev in slot_shifts:
            if (
                prev.user_id == user_id
                and prev.end_utc == chain_start
                and anchor_end_utc - prev.start_utc <= MAX_SHIFT_DURATION
            ):
                matched_prev = prev
                break
        if matched_prev is None:
            return chain_start
        chain_start = matched_prev.start_utc


def _make_locked_stint(
    *,
    shift: EngineExistingShift,
    locked_by_slot: Mapping[UUID, Sequence[EngineExistingShift]],
) -> _SlotStint:
    """Builds a `_SlotStint` anchored at the end of a locked shift for seamless continuation."""
    chain_start = _resolve_contiguous_chain_start(
        slot_id=shift.slot_id,
        user_id=shift.user_id,
        shift_start_utc=shift.start_utc,
        anchor_end_utc=shift.end_utc,
        locked_by_slot=locked_by_slot,
    )
    return _SlotStint(
        user_id=shift.user_id,
        end_utc=shift.end_utc,
        row_start_utc=shift.start_utc,
        chain_start_utc=chain_start,
        locked_source=shift.source,
    )


def _initialize_sweep_state(*, request: SchedulingRequest) -> _SweepState:
    """Builds deterministic slot/candidate indexes and seeds fairness, busy, and stint maps."""
    ordered_slots = tuple(
        sorted(
            request.slots,
            key=lambda slot: (slot.team_sort_order, slot.slot_sort_order, slot.slot_id),
        )
    )
    slot_rank: dict[UUID, SlotRank] = {
        slot.slot_id: (slot.team_sort_order, slot.slot_sort_order, slot.slot_id) for slot in ordered_slots
    }
    candidate_by_id = {candidate.user_id: candidate for candidate in request.candidates}
    locked_shifts, deleted_shifts, straddling_shifts = _partition_existing_shifts(request=request)

    user_rotation_intervals: dict[int, P.Interval] = {}
    user_busy_intervals: dict[int, P.Interval] = {}
    slot_locked_intervals: dict[UUID, P.Interval] = {}
    locked_by_slot: dict[UUID, list[EngineExistingShift]] = {}

    for shift in locked_shifts:
        span = P.closedopen(shift.start_utc, shift.end_utc)
        user_rotation_intervals[shift.user_id] = user_rotation_intervals.get(shift.user_id, P.empty()) | span
        user_busy_intervals[shift.user_id] = user_busy_intervals.get(shift.user_id, P.empty()) | span
        slot_locked_intervals[shift.slot_id] = slot_locked_intervals.get(shift.slot_id, P.empty()) | span
        locked_by_slot.setdefault(shift.slot_id, []).append(shift)

    for shift in request.other_server_shifts:
        span = P.closedopen(shift.start_utc, shift.end_utc)
        user_busy_intervals[shift.user_id] = user_busy_intervals.get(shift.user_id, P.empty()) | span

    stint_by_slot: dict[UUID, _SlotStint] = {}
    straddling_end_by_id: dict[UUID, datetime] = {}

    # Preserve each straddling shift's `< recompute_start_utc` prefix and seed its carry-forward stint.
    for shift in straddling_shifts:
        assert shift.shift_id is not None
        prefix_span = P.closedopen(shift.start_utc, request.recompute_start_utc)
        user_rotation_intervals[shift.user_id] = user_rotation_intervals.get(shift.user_id, P.empty()) | prefix_span
        user_busy_intervals[shift.user_id] = user_busy_intervals.get(shift.user_id, P.empty()) | prefix_span
        straddling_end_by_id[shift.shift_id] = request.recompute_start_utc
        if shift.slot_id in slot_rank:
            chain_start = _resolve_contiguous_chain_start(
                slot_id=shift.slot_id,
                user_id=shift.user_id,
                shift_start_utc=shift.start_utc,
                anchor_end_utc=request.recompute_start_utc,
                locked_by_slot=locked_by_slot,
            )
            stint_by_slot[shift.slot_id] = _SlotStint(
                user_id=shift.user_id,
                end_utc=request.recompute_start_utc,
                row_start_utc=shift.start_utc,
                chain_start_utc=chain_start,
                straddling_shift=shift,
            )

    for shift in locked_shifts:
        if shift.slot_id in slot_rank and shift.end_utc == request.recompute_start_utc:
            stint_by_slot[shift.slot_id] = _make_locked_stint(shift=shift, locked_by_slot=locked_by_slot)

    return _SweepState(
        ordered_slots=ordered_slots,
        slot_rank=slot_rank,
        candidate_by_id=candidate_by_id,
        locked_shifts=locked_shifts,
        deleted_shifts=deleted_shifts,
        straddling_shifts=straddling_shifts,
        user_rotation_intervals=user_rotation_intervals,
        user_busy_intervals=user_busy_intervals,
        slot_locked_intervals=slot_locked_intervals,
        locked_by_slot=locked_by_slot,
        straddling_end_by_id=straddling_end_by_id,
        stint_by_slot=stint_by_slot,
    )


def _interval_duration_seconds(*, interval: P.Interval) -> int:
    """Sums the total duration in whole seconds of all atomic intervals in `interval`."""
    if interval.empty:
        return 0
    total = timedelta(0)
    for atomic in interval:
        total += atomic.upper - atomic.lower
    return int(total.total_seconds())


def _recent_assigned_seconds(
    *,
    user_id: int,
    b_start: datetime,
    user_rotation_intervals: Mapping[int, P.Interval],
) -> int:
    """Computes a player's assigned seconds in this rotation over `[b_start - 7d, b_start)`."""
    user_intervals = user_rotation_intervals.get(user_id)
    if user_intervals is None or user_intervals.empty:
        return 0
    window = P.closedopen(b_start - FAIRNESS_WINDOW, b_start)
    return _interval_duration_seconds(interval=user_intervals & window)


def _remaining_continuous_availability_seconds(
    *,
    candidate: EngineCandidateSpec,
    b_start: datetime,
    busy: P.Interval,
) -> int:
    """Computes continuous available seconds from `b_start`, excluding opt-outs/busy time, capped at 18h."""
    horizon_cap = P.closedopen(b_start, b_start + MAX_SHIFT_DURATION)
    effective = (candidate.availability - candidate.opt_outs - busy) & horizon_cap
    if effective.empty:
        return 0
    first = next(iter(effective))
    if first.lower != b_start or first.left != P.CLOSED:
        return 0
    seconds = int((first.upper - b_start).total_seconds())
    return min(seconds, MAX_SHIFT_DURATION_SECONDS)


def _required_new_auto_end(*, b_start: datetime, request: SchedulingRequest) -> datetime:
    """Returns the minimum continuous end timestamp required to start a new `auto` shift at `b_start`."""
    # Mid-block initial starts snap the 1-hour minimum onto the 30-minute UTC grid.
    if request.is_initial_start and b_start == request.window_start_utc and not is_on_30m_grid(ts=b_start):
        return round_nearest_30m(ts=b_start + MIN_AUTO_SHIFT_DURATION)
    return b_start + MIN_AUTO_SHIFT_DURATION


def _can_start_new_auto_shift(
    *,
    candidate: EngineCandidateSpec,
    slot_id: UUID,
    b_start: datetime,
    required_end: datetime,
    request: SchedulingRequest,
    user_busy_intervals: Mapping[int, P.Interval],
    slot_locked_intervals: Mapping[UUID, P.Interval],
) -> bool:
    """Checks 1-hour continuous availability, opt-outs, server exclusivity, and slot lock clearance."""
    required_span = P.closedopen(b_start, required_end)
    if required_span not in candidate.availability:
        return False
    if not (candidate.opt_outs & required_span).empty:
        return False

    busy = user_busy_intervals.get(candidate.user_id)
    if busy is not None and not (busy & required_span).empty:
        return False

    # Require the target slot to stay unlocked across the 1-hour minimum inside the current horizon.
    slot_check_end = min(required_end, request.horizon_end_utc)
    if slot_check_end > b_start:
        slot_locked = slot_locked_intervals.get(slot_id)
        if slot_locked is not None and not (slot_locked & P.closedopen(b_start, slot_check_end)).empty:
            return False

    return True


def _compute_candidate_sort_key(
    *,
    candidate: EngineCandidateSpec,
    state: _SweepState,
    block: _BlockContext,
) -> CandidateSortKey:
    """Computes and caches the deterministic ranking key for `candidate` at `block.b_start`."""
    cached = block.sort_key_cache.get(candidate.user_id)
    if cached is not None:
        return cached

    recent_secs = _recent_assigned_seconds(
        user_id=candidate.user_id,
        b_start=block.b_start,
        user_rotation_intervals=state.user_rotation_intervals,
    )
    remaining_avail = _remaining_continuous_availability_seconds(
        candidate=candidate,
        b_start=block.b_start,
        busy=state.user_busy_intervals.get(candidate.user_id, P.empty()),
    )
    key: CandidateSortKey = (
        recent_secs,
        candidate.classicrank_tier,
        -(candidate.character_level or 0),
        -remaining_avail,
        candidate.joined_at,
        candidate.user_id,
    )
    block.sort_key_cache[candidate.user_id] = key
    return key


def _record_block_assignment(
    *,
    user_id: int,
    slot_id: UUID,
    state: _SweepState,
    block: _BlockContext,
) -> None:
    """Marks a user and slot as occupied for the current block across fairness and exclusivity maps."""
    block.assigned_users_in_block.add(user_id)
    state.user_rotation_intervals[user_id] = (
        state.user_rotation_intervals.get(user_id, P.empty()) | block.block_interval
    )
    state.user_busy_intervals[user_id] = state.user_busy_intervals.get(user_id, P.empty()) | block.block_interval
    block.remaining_open_slots.pop(slot_id, None)


def _assign_new_block_draft(
    *,
    candidate: EngineCandidateSpec,
    slot: EngineSlotSpec,
    force_pending: bool,
    state: _SweepState,
    block: _BlockContext,
) -> None:
    """Creates a new `auto` draft for `(candidate, slot)` at `[b_start, b_end)` and updates block state."""
    new_draft = _ActiveAutoDraft(
        slot_id=slot.slot_id,
        user_id=candidate.user_id,
        start_utc=block.b_start,
        end_utc=block.b_end,
        chain_start_utc=block.b_start,
        continues_from_manual_or_fill=False,
        force_pending=force_pending,
    )
    state.drafts.append(new_draft)
    block.next_stint_by_slot[slot.slot_id] = _SlotStint(
        user_id=candidate.user_id,
        end_utc=block.b_end,
        row_start_utc=block.b_start,
        chain_start_utc=block.b_start,
        active_draft=new_draft,
    )
    _record_block_assignment(user_id=candidate.user_id, slot_id=slot.slot_id, state=state, block=block)


def _collect_block_open_slots(
    *,
    state: _SweepState,
    b_end: datetime,
    block_interval: P.Interval,
    next_stint_by_slot: dict[UUID, _SlotStint],
) -> list[EngineSlotSpec]:
    """Returns unlocked slots in this block and captures locked shifts ending at `b_end` for carry-forward."""
    open_slots: list[EngineSlotSpec] = []
    for slot in state.ordered_slots:
        slot_locked = state.slot_locked_intervals.get(slot.slot_id)
        if slot_locked is not None and not (slot_locked & block_interval).empty:
            for locked in state.locked_by_slot.get(slot.slot_id, ()):
                if locked.end_utc == b_end:
                    next_stint_by_slot[slot.slot_id] = _make_locked_stint(
                        shift=locked,
                        locked_by_slot=state.locked_by_slot,
                    )
                    break
        else:
            open_slots.append(slot)
    return open_slots


def _carry_forward_block(
    *,
    state: _SweepState,
    block: _BlockContext,
    open_slots: Sequence[EngineSlotSpec],
) -> None:
    """Extends eligible slot holders from the previous block up to the 18-hour continuous cap."""
    for slot in open_slots:
        prev = state.stint_by_slot.get(slot.slot_id)
        if prev is None or prev.end_utc != block.b_start:
            continue

        candidate = state.candidate_by_id.get(prev.user_id)
        if candidate is None or prev.user_id in block.assigned_users_in_block:
            continue
        if block.block_interval not in candidate.availability:
            continue
        if not (candidate.opt_outs & block.block_interval).empty:
            continue
        busy = state.user_busy_intervals.get(prev.user_id)
        if busy is not None and not (busy & block.block_interval).empty:
            continue

        # Enforce the 18-hour continuous cap; if exceeded, withhold from Pass 1 and Pass 2 on this slot.
        within_cap = block.b_end - prev.chain_start_utc <= MAX_SHIFT_DURATION and (
            prev.locked_source is not None or block.b_end - prev.row_start_utc <= MAX_SHIFT_DURATION
        )
        if not within_cap:
            block.capped_out_at_block.add((prev.user_id, slot.slot_id))
            continue

        if prev.straddling_shift is not None:
            assert prev.straddling_shift.shift_id is not None
            state.straddling_end_by_id[prev.straddling_shift.shift_id] = block.b_end
            block.next_stint_by_slot[slot.slot_id] = _SlotStint(
                user_id=prev.user_id,
                end_utc=block.b_end,
                row_start_utc=prev.row_start_utc,
                chain_start_utc=prev.chain_start_utc,
                straddling_shift=prev.straddling_shift,
            )
        elif prev.active_draft is not None:
            prev.active_draft.end_utc = block.b_end
            block.next_stint_by_slot[slot.slot_id] = _SlotStint(
                user_id=prev.user_id,
                end_utc=block.b_end,
                row_start_utc=prev.row_start_utc,
                chain_start_utc=prev.chain_start_utc,
                active_draft=prev.active_draft,
            )
        else:
            new_draft = _ActiveAutoDraft(
                slot_id=slot.slot_id,
                user_id=prev.user_id,
                start_utc=block.b_start,
                end_utc=block.b_end,
                chain_start_utc=prev.chain_start_utc,
                continues_from_manual_or_fill=prev.locked_source
                in (RotationShiftSource.MANUAL, RotationShiftSource.FILL),
                force_pending=False,
            )
            state.drafts.append(new_draft)
            block.next_stint_by_slot[slot.slot_id] = _SlotStint(
                user_id=prev.user_id,
                end_utc=block.b_end,
                row_start_utc=block.b_start,
                chain_start_utc=prev.chain_start_utc,
                active_draft=new_draft,
            )

        _record_block_assignment(user_id=prev.user_id, slot_id=slot.slot_id, state=state, block=block)


def _run_priority_pass(
    *,
    request: SchedulingRequest,
    state: _SweepState,
    block: _BlockContext,
) -> None:
    """Pass 1: Globally sorts and assigns priority `(candidate, slot)` pairs for open slots."""
    priority_pairs: list[tuple[CandidateSortKey, int, int, UUID, EngineCandidateSpec, EngineSlotSpec]] = []
    for slot in block.remaining_open_slots.values():
        if not slot.priority_user_ids:
            continue
        for candidate in request.candidates:
            if candidate.user_id in block.assigned_users_in_block:
                continue
            if candidate.user_id not in slot.priority_user_ids:
                continue
            if (candidate.user_id, slot.slot_id) in block.capped_out_at_block:
                continue
            if not _can_start_new_auto_shift(
                candidate=candidate,
                slot_id=slot.slot_id,
                b_start=block.b_start,
                required_end=block.required_end,
                request=request,
                user_busy_intervals=state.user_busy_intervals,
                slot_locked_intervals=state.slot_locked_intervals,
            ):
                continue
            key = _compute_candidate_sort_key(candidate=candidate, state=state, block=block)
            priority_pairs.append((key, slot.team_sort_order, slot.slot_sort_order, slot.slot_id, candidate, slot))

    priority_pairs.sort(key=lambda item: (item[0], item[1], item[2], item[3]))
    for _, _, _, _, candidate, slot in priority_pairs:
        if slot.slot_id not in block.remaining_open_slots or candidate.user_id in block.assigned_users_in_block:
            continue
        _assign_new_block_draft(
            candidate=candidate,
            slot=slot,
            force_pending=False,
            state=state,
            block=block,
        )


def _run_slot_order_pass(
    *,
    request: SchedulingRequest,
    state: _SweepState,
    block: _BlockContext,
    only_capped_out: bool,
    force_pending: bool,
) -> None:
    """Assigns remaining open slots in deterministic slot order (Pass 2 general pool or Pass 3 solo fallback)."""
    for slot in tuple(block.remaining_open_slots.values()):
        best_candidate: EngineCandidateSpec | None = None
        best_key: CandidateSortKey | None = None
        for candidate in request.candidates:
            if candidate.user_id in block.assigned_users_in_block:
                continue
            is_capped = (candidate.user_id, slot.slot_id) in block.capped_out_at_block
            if is_capped != only_capped_out:
                continue
            if not _can_start_new_auto_shift(
                candidate=candidate,
                slot_id=slot.slot_id,
                b_start=block.b_start,
                required_end=block.required_end,
                request=request,
                user_busy_intervals=state.user_busy_intervals,
                slot_locked_intervals=state.slot_locked_intervals,
            ):
                continue
            key = _compute_candidate_sort_key(candidate=candidate, state=state, block=block)
            if best_key is None or key < best_key:
                best_key = key
                best_candidate = candidate
        if best_candidate is not None:
            _assign_new_block_draft(
                candidate=best_candidate,
                slot=slot,
                force_pending=force_pending,
                state=state,
                block=block,
            )


def _resolve_draft_checkin_status(
    *,
    draft: _ActiveAutoDraft,
    request: SchedulingRequest,
) -> RotationCheckinStatus:
    """Determines whether a newly created `auto` shift requires check-in or starts `not_required`."""
    if draft.force_pending:
        return RotationCheckinStatus.PENDING
    # Initial T-0 and < 10m imminent holders are pinged directly in the start announcement.
    if request.is_initial_start and draft.start_utc < request.window_start_utc + START_IMMINENT_WINDOW:
        return RotationCheckinStatus.NOT_REQUIRED
    # Seamless auto continuation from a manual or fill shift skips redundant check-in while within 18h.
    if draft.continues_from_manual_or_fill and draft.end_utc - draft.chain_start_utc <= MAX_SHIFT_DURATION:
        return RotationCheckinStatus.NOT_REQUIRED
    return RotationCheckinStatus.PENDING


def _build_scheduling_plan(*, request: SchedulingRequest, state: _SweepState) -> SchedulingPlan:
    """Emits deterministic delete/update/insert diffs and the complete post-recompute timeline."""
    state.deleted_shifts.sort(key=lambda shift: (shift.start_utc, shift.slot_id, str(shift.shift_id)))
    delete_shift_ids = tuple(shift.shift_id for shift in state.deleted_shifts if shift.shift_id is not None)

    state.straddling_shifts.sort(key=lambda shift: (shift.start_utc, shift.slot_id, str(shift.shift_id)))
    end_updates: list[PlannedShiftEndUpdate] = []
    updated_straddling_shifts: list[EngineExistingShift] = []
    for shift in state.straddling_shifts:
        assert shift.shift_id is not None
        new_end = state.straddling_end_by_id[shift.shift_id]
        if new_end != shift.end_utc:
            end_updates.append(
                PlannedShiftEndUpdate(
                    shift_id=shift.shift_id,
                    old_end_utc=shift.end_utc,
                    new_end_utc=new_end,
                )
            )
        updated_straddling_shifts.append(
            EngineExistingShift(
                shift_id=shift.shift_id,
                slot_id=shift.slot_id,
                user_id=shift.user_id,
                start_utc=shift.start_utc,
                end_utc=new_end,
                source=shift.source,
                checkin_status=shift.checkin_status,
            )
        )

    new_shifts_list = [
        PlannedNewShift(
            slot_id=draft.slot_id,
            user_id=draft.user_id,
            start_utc=draft.start_utc,
            end_utc=draft.end_utc,
            source=RotationShiftSource.AUTO,
            checkin_status=_resolve_draft_checkin_status(draft=draft, request=request),
        )
        for draft in state.drafts
    ]
    default_slot_rank: SlotRank = (1 << 30, 1 << 30, UUID(int=0))
    new_shifts_list.sort(
        key=lambda shift: (shift.start_utc, state.slot_rank.get(shift.slot_id, default_slot_rank), shift.end_utc)
    )

    final_shifts_list: list[EngineExistingShift] = [
        shift
        for shift in state.locked_shifts
        if shift.end_utc > request.window_start_utc and shift.start_utc < request.horizon_end_utc
    ]
    final_shifts_list.extend(updated_straddling_shifts)
    final_shifts_list.extend(
        EngineExistingShift(
            shift_id=None,
            slot_id=shift.slot_id,
            user_id=shift.user_id,
            start_utc=shift.start_utc,
            end_utc=shift.end_utc,
            source=shift.source,
            checkin_status=shift.checkin_status,
        )
        for shift in new_shifts_list
    )
    final_shifts_list.sort(
        key=lambda shift: (shift.start_utc, state.slot_rank.get(shift.slot_id, default_slot_rank), shift.end_utc)
    )

    return SchedulingPlan(
        delete_shift_ids=delete_shift_ids,
        end_updates=tuple(end_updates),
        new_shifts=tuple(new_shifts_list),
        final_shifts=tuple(final_shifts_list),
    )


def compute_rotation_schedule(*, request: SchedulingRequest) -> SchedulingPlan:
    """Computes a deterministic, GiST-safe schedule diff and timeline over `[recompute_start_utc, horizon_end_utc)`."""
    state = _initialize_sweep_state(request=request)
    blocks = build_schedule_blocks(start_utc=request.recompute_start_utc, end_utc=request.horizon_end_utc)

    for b_start, b_end in blocks:
        block_interval = P.closedopen(b_start, b_end)
        next_stint_by_slot: dict[UUID, _SlotStint] = {}
        open_slots = _collect_block_open_slots(
            state=state,
            b_end=b_end,
            block_interval=block_interval,
            next_stint_by_slot=next_stint_by_slot,
        )
        if not open_slots:
            state.stint_by_slot = next_stint_by_slot
            continue

        block = _BlockContext(
            b_start=b_start,
            b_end=b_end,
            block_interval=block_interval,
            required_end=_required_new_auto_end(b_start=b_start, request=request),
            next_stint_by_slot=next_stint_by_slot,
            remaining_open_slots={slot.slot_id: slot for slot in open_slots},
        )
        _carry_forward_block(state=state, block=block, open_slots=open_slots)

        if block.remaining_open_slots:
            _run_priority_pass(request=request, state=state, block=block)
        if block.remaining_open_slots:
            _run_slot_order_pass(
                request=request,
                state=state,
                block=block,
                only_capped_out=False,
                force_pending=False,
            )
        if block.remaining_open_slots and block.capped_out_at_block:
            _run_slot_order_pass(
                request=request,
                state=state,
                block=block,
                only_capped_out=True,
                force_pending=True,
            )

        state.stint_by_slot = next_stint_by_slot

    return _build_scheduling_plan(request=request, state=state)
