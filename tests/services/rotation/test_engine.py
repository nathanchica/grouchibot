from datetime import UTC, date, datetime, timedelta
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import portion as P
import pytest

from data.rotation.constants import RotationCheckinStatus, RotationShiftSource
from services.availability.projection import project_user_availability_in_utc
from services.availability.types import MINUTES_PER_DAY, WeeklyAvailabilityWindow
from services.rotation.engine import (
    EngineCandidateSpec,
    EngineExistingShift,
    EngineSlotSpec,
    PlannedShiftEndUpdate,
    SchedulingPlan,
    SchedulingRequest,
    compute_rotation_schedule,
)
from services.rotation.grid import (
    build_schedule_blocks,
    ceil_30m,
    compute_default_recompute_start_utc,
    compute_horizon_end_utc,
    compute_open_gaps,
    floor_30m,
    is_on_30m_grid,
    round_nearest_30m,
)


def _dt(
    year: int,
    month: int,
    day: int,
    hour: int = 0,
    minute: int = 0,
    second: int = 0,
) -> datetime:
    return datetime(year, month, day, hour, minute, second, tzinfo=UTC)


def _slot(
    *,
    slot_id: UUID | None = None,
    team_id: UUID | None = None,
    team_sort_order: int = 0,
    slot_sort_order: int = 0,
    priority_user_ids: frozenset[int] = frozenset(),
) -> EngineSlotSpec:
    return EngineSlotSpec(
        slot_id=slot_id or uuid4(),
        team_id=team_id or uuid4(),
        team_sort_order=team_sort_order,
        slot_sort_order=slot_sort_order,
        priority_user_ids=priority_user_ids,
    )


def _span(start: datetime, end: datetime) -> P.Interval:
    return P.closedopen(start, end)


def _candidate(
    *,
    user_id: int,
    joined_at: datetime | None = None,
    character_level: int | None = 100,
    availability: P.Interval | None = None,
    opt_outs: P.Interval | None = None,
) -> EngineCandidateSpec:
    return EngineCandidateSpec(
        user_id=user_id,
        joined_at=joined_at or _dt(2026, 1, 1, 0, 0),
        character_level=character_level,
        availability=P.empty() if availability is None else availability,
        opt_outs=P.empty() if opt_outs is None else opt_outs,
    )


def _shift(
    *,
    shift_id: UUID | None = None,
    slot_id: UUID,
    user_id: int,
    start_utc: datetime,
    end_utc: datetime,
    source: RotationShiftSource = RotationShiftSource.AUTO,
    checkin_status: RotationCheckinStatus = RotationCheckinStatus.PENDING,
    is_from_other_rotation: bool = False,
) -> EngineExistingShift:
    return EngineExistingShift(
        shift_id=shift_id,
        slot_id=slot_id,
        user_id=user_id,
        start_utc=start_utc,
        end_utc=end_utc,
        source=source,
        checkin_status=checkin_status,
        is_from_other_rotation=is_from_other_rotation,
    )


def _run_schedule(
    *,
    now_utc: datetime,
    window_start_utc: datetime | None = None,
    recompute_start_utc: datetime | None = None,
    horizon_end_utc: datetime | None = None,
    is_initial_start: bool = False,
    slots: tuple[EngineSlotSpec, ...],
    candidates: tuple[EngineCandidateSpec, ...],
    rotation_shifts: tuple[EngineExistingShift, ...] = (),
    other_server_shifts: tuple[EngineExistingShift, ...] = (),
) -> SchedulingPlan:
    win_start = window_start_utc or now_utc
    rec_start = recompute_start_utc or (
        now_utc if is_initial_start else compute_default_recompute_start_utc(now_utc=now_utc)
    )
    horizon = horizon_end_utc or compute_horizon_end_utc(now_utc=now_utc)
    request = SchedulingRequest(
        now_utc=now_utc,
        window_start_utc=win_start,
        recompute_start_utc=rec_start,
        horizon_end_utc=horizon,
        is_initial_start=is_initial_start,
        slots=slots,
        candidates=candidates,
        rotation_shifts=rotation_shifts,
        other_server_shifts=other_server_shifts,
    )
    return compute_rotation_schedule(request=request)


class TestGridAndIntervalHelpers:
    def test_floor_ceil_round_nearest_30m_and_is_on_grid(self) -> None:
        assert is_on_30m_grid(ts=_dt(2026, 6, 1, 14, 0)) is True
        assert is_on_30m_grid(ts=_dt(2026, 6, 1, 14, 30)) is True
        assert is_on_30m_grid(ts=_dt(2026, 6, 1, 14, 30, 1)) is False
        assert is_on_30m_grid(ts=_dt(2026, 6, 1, 14, 15)) is False

        assert floor_30m(ts=_dt(2026, 6, 1, 14, 0)) == _dt(2026, 6, 1, 14, 0)
        assert floor_30m(ts=_dt(2026, 6, 1, 14, 29, 59)) == _dt(2026, 6, 1, 14, 0)
        assert floor_30m(ts=_dt(2026, 6, 1, 14, 44, 59)) == _dt(2026, 6, 1, 14, 30)

        assert ceil_30m(ts=_dt(2026, 6, 1, 14, 0)) == _dt(2026, 6, 1, 14, 0)
        assert ceil_30m(ts=_dt(2026, 6, 1, 14, 30)) == _dt(2026, 6, 1, 14, 30)
        assert ceil_30m(ts=_dt(2026, 6, 1, 14, 0, 1)) == _dt(2026, 6, 1, 14, 30)
        assert ceil_30m(ts=_dt(2026, 6, 1, 23, 45)) == _dt(2026, 6, 2, 0, 0)

        # Ties at :15:00 and :45:00 round up; :14:59 and :44:59 round down.
        assert round_nearest_30m(ts=_dt(2026, 6, 1, 14, 0)) == _dt(2026, 6, 1, 14, 0)
        assert round_nearest_30m(ts=_dt(2026, 6, 1, 14, 14, 59)) == _dt(2026, 6, 1, 14, 0)
        assert round_nearest_30m(ts=_dt(2026, 6, 1, 14, 15, 0)) == _dt(2026, 6, 1, 14, 30)
        assert round_nearest_30m(ts=_dt(2026, 6, 1, 14, 28) + timedelta(minutes=30)) == _dt(2026, 6, 1, 15, 0)
        assert round_nearest_30m(ts=_dt(2026, 6, 1, 14, 44, 59)) == _dt(2026, 6, 1, 14, 30)
        assert round_nearest_30m(ts=_dt(2026, 6, 1, 14, 45, 0)) == _dt(2026, 6, 1, 15, 0)
        assert round_nearest_30m(ts=_dt(2026, 6, 1, 23, 50)) == _dt(2026, 6, 2, 0, 0)

        # Non-UTC input converts cleanly to UTC before rounding.
        ny_time = datetime(2026, 6, 1, 10, 15, tzinfo=ZoneInfo("America/New_York"))
        assert round_nearest_30m(ts=ny_time) == _dt(2026, 6, 1, 14, 30)

    def test_horizon_and_recompute_cutoffs(self) -> None:
        assert compute_horizon_end_utc(now_utc=_dt(2026, 6, 1, 14, 0)) == _dt(2026, 6, 2, 14, 0)
        assert compute_horizon_end_utc(now_utc=_dt(2026, 6, 1, 14, 12)) == _dt(2026, 6, 2, 14, 30)

        assert compute_default_recompute_start_utc(now_utc=_dt(2026, 6, 1, 14, 0)) == _dt(2026, 6, 1, 14, 30)
        assert compute_default_recompute_start_utc(now_utc=_dt(2026, 6, 1, 14, 15)) == _dt(2026, 6, 1, 14, 30)
        assert compute_default_recompute_start_utc(now_utc=_dt(2026, 6, 1, 14, 16)) == _dt(2026, 6, 1, 15, 0)

    def test_build_schedule_blocks_aligned_and_mid_block(self) -> None:
        assert build_schedule_blocks(start_utc=_dt(2026, 6, 1, 14, 0), end_utc=_dt(2026, 6, 1, 14, 0)) == ()
        assert build_schedule_blocks(start_utc=_dt(2026, 6, 1, 15, 0), end_utc=_dt(2026, 6, 1, 14, 0)) == ()

        blocks = build_schedule_blocks(start_utc=_dt(2026, 6, 1, 14, 12), end_utc=_dt(2026, 6, 1, 15, 40))
        assert blocks == (
            (_dt(2026, 6, 1, 14, 12), _dt(2026, 6, 1, 14, 30)),
            (_dt(2026, 6, 1, 14, 30), _dt(2026, 6, 1, 15, 0)),
            (_dt(2026, 6, 1, 15, 0), _dt(2026, 6, 1, 15, 30)),
            (_dt(2026, 6, 1, 15, 30), _dt(2026, 6, 1, 15, 40)),
        )

    def test_compute_open_gaps(self) -> None:
        start = _dt(2026, 6, 1, 14, 0)
        end = _dt(2026, 6, 1, 18, 0)

        assert compute_open_gaps(window_start_utc=start, window_end_utc=end, occupied=()) == ((start, end),)
        assert compute_open_gaps(window_start_utc=end, window_end_utc=start, occupied=()) == ()

        gaps = compute_open_gaps(
            window_start_utc=start,
            window_end_utc=end,
            occupied=(
                (_dt(2026, 6, 1, 14, 30), _dt(2026, 6, 1, 15, 30)),
                (_dt(2026, 6, 1, 15, 0), _dt(2026, 6, 1, 16, 0)),
                (_dt(2026, 6, 1, 17, 0), _dt(2026, 6, 1, 18, 0)),
            ),
        )
        assert gaps == (
            (_dt(2026, 6, 1, 14, 0), _dt(2026, 6, 1, 14, 30)),
            (_dt(2026, 6, 1, 16, 0), _dt(2026, 6, 1, 17, 0)),
        )
        assert (
            compute_open_gaps(
                window_start_utc=start,
                window_end_utc=end,
                occupied=((start, end),),
            )
            == ()
        )


class TestRollingFairnessAndTieBreakers:
    def test_lower_level_player_with_fewer_recent_hours_beats_higher_level(self) -> None:
        t0 = _dt(2026, 6, 8, 12, 0)
        horizon = _dt(2026, 6, 8, 14, 0)
        slot = _slot()
        avail = _span(t0, horizon + timedelta(minutes=30))

        c_low_fresh = _candidate(user_id=101, character_level=50, availability=avail)
        c_high_worked = _candidate(user_id=202, character_level=200, availability=avail)

        prior_shift = _shift(
            shift_id=uuid4(),
            slot_id=slot.slot_id,
            user_id=202,
            start_utc=t0 - timedelta(days=2),
            end_utc=t0 - timedelta(days=2) + timedelta(hours=4),
        )

        plan = _run_schedule(
            now_utc=t0,
            horizon_end_utc=horizon,
            is_initial_start=True,
            slots=(slot,),
            candidates=(c_high_worked, c_low_fresh),
            rotation_shifts=(prior_shift,),
        )
        assert len(plan.new_shifts) == 1
        assert plan.new_shifts[0].user_id == 101

    def test_shifts_older_than_7_days_roll_off_dynamically_mid_sweep(self) -> None:
        t0 = _dt(2026, 6, 8, 12, 0)
        horizon = _dt(2026, 6, 8, 16, 0)

        # At 12:00 on 2026-06-08, 7 days earlier is 2026-06-01 12:00.
        # 101 worked 2026-06-01 [13:00, 13:30) (30m) -> at 13:00 still inside 7d window; at 13:30 rolled off!
        # 202 worked 15m recently (2 days ago) -> at 13:00 beats 101 (30m), at 13:30 loses to 101 (0m).
        slot_a = _slot(slot_sort_order=0)
        slot_b = _slot(slot_sort_order=1)

        locked_a = _shift(
            shift_id=uuid4(),
            slot_id=slot_a.slot_id,
            user_id=303,
            start_utc=t0,
            end_utc=_dt(2026, 6, 8, 13, 0),
            source=RotationShiftSource.MANUAL,
            checkin_status=RotationCheckinStatus.NOT_REQUIRED,
        )
        locked_b = _shift(
            shift_id=uuid4(),
            slot_id=slot_b.slot_id,
            user_id=303,
            start_utc=t0,
            end_utc=_dt(2026, 6, 8, 13, 30),
            source=RotationShiftSource.MANUAL,
            checkin_status=RotationCheckinStatus.NOT_REQUIRED,
        )
        shift_101_boundary = _shift(
            shift_id=uuid4(),
            slot_id=slot_a.slot_id,
            user_id=101,
            start_utc=_dt(2026, 6, 1, 13, 0),
            end_utc=_dt(2026, 6, 1, 13, 30),
        )
        shift_202_15m = _shift(
            shift_id=uuid4(),
            slot_id=slot_a.slot_id,
            user_id=202,
            start_utc=_dt(2026, 6, 6, 12, 0),
            end_utc=_dt(2026, 6, 6, 12, 15),
        )
        c101_all = _candidate(
            user_id=101,
            character_level=50,
            availability=_span(_dt(2026, 6, 8, 13, 0), horizon + timedelta(minutes=30)),
        )
        c202_all = _candidate(
            user_id=202,
            character_level=200,
            availability=_span(_dt(2026, 6, 8, 13, 0), horizon + timedelta(minutes=30)),
        )

        plan = _run_schedule(
            now_utc=t0,
            horizon_end_utc=horizon,
            is_initial_start=True,
            slots=(slot_a, slot_b),
            candidates=(c101_all, c202_all),
            rotation_shifts=(locked_a, locked_b, shift_101_boundary, shift_202_15m),
        )
        # At 13:00 slot_a opens: 202 (15m) < 101 (30m) -> 202 takes slot_a [13:00, 16:00).
        # At 13:30 slot_b opens: 101's 2026-06-01 [13:00, 13:30) rolled off -> 101 (0m) takes slot_b [13:30, 16:00).
        by_slot = {s.slot_id: s for s in plan.new_shifts}
        assert by_slot[slot_a.slot_id].user_id == 202
        assert by_slot[slot_a.slot_id].start_utc == _dt(2026, 6, 8, 13, 0)
        assert by_slot[slot_b.slot_id].user_id == 101
        assert by_slot[slot_b.slot_id].start_utc == _dt(2026, 6, 8, 13, 30)

    def test_other_server_shifts_do_not_count_toward_rotation_fairness(self) -> None:
        t0 = _dt(2026, 6, 8, 12, 0)
        horizon = _dt(2026, 6, 8, 14, 0)
        slot = _slot()
        avail = _span(t0, horizon + timedelta(minutes=30))

        c_high = _candidate(user_id=10, character_level=200, availability=avail)
        c_low = _candidate(user_id=20, character_level=50, availability=avail)

        # User 10 worked 10h in ANOTHER rotation yesterday (not overlapping [t0, horizon)).
        other_rot_shift = _shift(
            shift_id=uuid4(),
            slot_id=uuid4(),
            user_id=10,
            start_utc=t0 - timedelta(days=1),
            end_utc=t0 - timedelta(days=1) + timedelta(hours=10),
            is_from_other_rotation=True,
        )

        plan = _run_schedule(
            now_utc=t0,
            horizon_end_utc=horizon,
            is_initial_start=True,
            slots=(slot,),
            candidates=(c_low, c_high),
            other_server_shifts=(other_rot_shift,),
        )
        assert plan.new_shifts[0].user_id == 10

    def test_exact_tie_breaking_hierarchy(self) -> None:
        t0 = _dt(2026, 6, 8, 12, 0)
        horizon = _dt(2026, 6, 8, 14, 0)
        slot = _slot()
        avail_long = _span(t0, t0 + timedelta(hours=24))
        avail_short = _span(t0, t0 + timedelta(hours=3))

        # 1. ClassicRank tier 0 (even level=0) beats unscanned tier 1 (level=None).
        plan_tier = _run_schedule(
            now_utc=t0,
            horizon_end_utc=horizon,
            is_initial_start=True,
            slots=(slot,),
            candidates=(
                _candidate(user_id=1, character_level=None, availability=avail_long),
                _candidate(user_id=2, character_level=0, availability=avail_short),
            ),
        )
        assert plan_tier.new_shifts[0].user_id == 2

        # 2. Higher character_level beats lower character_level when both are scanned and equal hours.
        plan_level = _run_schedule(
            now_utc=t0,
            horizon_end_utc=horizon,
            is_initial_start=True,
            slots=(slot,),
            candidates=(
                _candidate(user_id=1, character_level=150, availability=avail_long),
                _candidate(user_id=2, character_level=200, availability=avail_short),
            ),
        )
        assert plan_level.new_shifts[0].user_id == 2

        # 3. Longer remaining continuous availability beats shorter (when hours, tier, level tie).
        plan_avail = _run_schedule(
            now_utc=t0,
            horizon_end_utc=horizon,
            is_initial_start=True,
            slots=(slot,),
            candidates=(
                _candidate(user_id=1, character_level=200, availability=avail_short),
                _candidate(user_id=2, character_level=200, availability=avail_long),
            ),
        )
        assert plan_avail.new_shifts[0].user_id == 2

        # 4. Remaining availability is capped at 18h, so 24h ties with 18h and falls through to joined_at.
        avail_18h = _span(t0, t0 + timedelta(hours=18))
        avail_24h = _span(t0, t0 + timedelta(hours=24))
        plan_cap_tie = _run_schedule(
            now_utc=t0,
            horizon_end_utc=horizon,
            is_initial_start=True,
            slots=(slot,),
            candidates=(
                _candidate(
                    user_id=1,
                    character_level=200,
                    joined_at=_dt(2026, 1, 2),
                    availability=avail_24h,
                ),
                _candidate(
                    user_id=2,
                    character_level=200,
                    joined_at=_dt(2026, 1, 1),
                    availability=avail_18h,
                ),
            ),
        )
        assert plan_cap_tie.new_shifts[0].user_id == 2

        # 5. Final tie-breaker: user_id ascending when joined_at also ties.
        plan_uid = _run_schedule(
            now_utc=t0,
            horizon_end_utc=horizon,
            is_initial_start=True,
            slots=(slot,),
            candidates=(
                _candidate(user_id=99, character_level=200, availability=avail_long),
                _candidate(user_id=50, character_level=200, availability=avail_long),
            ),
        )
        assert plan_uid.new_shifts[0].user_id == 50


class TestPriorityPools:
    def test_general_slot_does_not_steal_priority_player_from_priority_slot(self) -> None:
        t0 = _dt(2026, 6, 8, 12, 0)
        horizon = _dt(2026, 6, 8, 14, 0)
        avail = _span(t0, horizon + timedelta(minutes=30))

        # Slot 0 has NO priority list, Slot 1 has priority=[100].
        # Candidate 100 is higher-ranked than candidate 200.
        # Pass 1 must assign 100 -> Slot 1 first, leaving 200 -> Slot 0.
        slot_general = _slot(team_sort_order=0, slot_sort_order=0)
        slot_priority = _slot(team_sort_order=0, slot_sort_order=1, priority_user_ids=frozenset({100}))

        c100 = _candidate(user_id=100, character_level=250, availability=avail)
        c200 = _candidate(user_id=200, character_level=100, availability=avail)

        plan = _run_schedule(
            now_utc=t0,
            horizon_end_utc=horizon,
            is_initial_start=True,
            slots=(slot_general, slot_priority),
            candidates=(c100, c200),
        )
        by_slot = {s.slot_id: s.user_id for s in plan.new_shifts}
        assert by_slot[slot_priority.slot_id] == 100
        assert by_slot[slot_general.slot_id] == 200

    def test_multi_slot_priority_tie_breaking_uses_candidate_then_slot_order(self) -> None:
        t0 = _dt(2026, 6, 8, 12, 0)
        horizon = _dt(2026, 6, 8, 14, 0)
        avail = _span(t0, horizon + timedelta(minutes=30))

        slot_a = _slot(team_sort_order=0, slot_sort_order=0, priority_user_ids=frozenset({100}))
        slot_b = _slot(team_sort_order=0, slot_sort_order=1, priority_user_ids=frozenset({100, 200}))

        # 100 has higher level than 200 -> 100 is sorted first globally, takes slot_a (lower sort_order),
        # then 200 takes slot_b.
        c100 = _candidate(user_id=100, character_level=250, availability=avail)
        c200 = _candidate(user_id=200, character_level=150, availability=avail)

        plan = _run_schedule(
            now_utc=t0,
            horizon_end_utc=horizon,
            is_initial_start=True,
            slots=(slot_b, slot_a),
            candidates=(c200, c100),
        )
        by_slot = {s.slot_id: s.user_id for s in plan.new_shifts}
        assert by_slot[slot_a.slot_id] == 100
        assert by_slot[slot_b.slot_id] == 200

    def test_priority_player_beats_non_priority_with_fewer_hours_but_loses_to_fresher_priority_player(self) -> None:
        t0 = _dt(2026, 6, 8, 12, 0)
        horizon = _dt(2026, 6, 8, 14, 0)
        avail = _span(t0, horizon + timedelta(minutes=30))

        slot = _slot(priority_user_ids=frozenset({100, 200}))
        c_prio_worked = _candidate(user_id=100, character_level=250, availability=avail)
        c_prio_fresh = _candidate(user_id=200, character_level=100, availability=avail)
        c_non_prio = _candidate(user_id=300, character_level=299, availability=avail)

        prior_100 = _shift(
            shift_id=uuid4(),
            slot_id=slot.slot_id,
            user_id=100,
            start_utc=t0 - timedelta(days=1),
            end_utc=t0 - timedelta(days=1) + timedelta(hours=3),
        )

        # With both priority players present, 200 (0h) beats 100 (3h).
        plan_both = _run_schedule(
            now_utc=t0,
            horizon_end_utc=horizon,
            is_initial_start=True,
            slots=(slot,),
            candidates=(c_prio_worked, c_prio_fresh, c_non_prio),
            rotation_shifts=(prior_100,),
        )
        assert plan_both.new_shifts[0].user_id == 200

        # Without 200, worked priority player 100 still beats non-priority 300 (0h).
        plan_one = _run_schedule(
            now_utc=t0,
            horizon_end_utc=horizon,
            is_initial_start=True,
            slots=(slot,),
            candidates=(c_prio_worked, c_non_prio),
            rotation_shifts=(prior_100,),
        )
        assert plan_one.new_shifts[0].user_id == 100


class TestEighteenHourCapAndFallback:
    def test_24_7_holder_yields_at_18h_to_teammate(self) -> None:
        t0 = _dt(2026, 6, 8, 12, 0)
        horizon = compute_horizon_end_utc(now_utc=t0)  # 24h
        slot = _slot(priority_user_ids=frozenset({100}))
        avail = _span(t0, horizon + timedelta(minutes=30))

        c100 = _candidate(user_id=100, character_level=200, availability=avail)
        c200 = _candidate(user_id=200, character_level=150, availability=avail)

        plan = _run_schedule(
            now_utc=t0,
            horizon_end_utc=horizon,
            is_initial_start=True,
            slots=(slot,),
            candidates=(c100, c200),
        )
        assert len(plan.new_shifts) == 2
        s1, s2 = plan.new_shifts
        assert s1.user_id == 100
        assert s1.start_utc == t0
        assert s1.end_utc == t0 + timedelta(hours=18)
        assert s1.checkin_status == RotationCheckinStatus.NOT_REQUIRED

        assert s2.user_id == 200
        assert s2.start_utc == t0 + timedelta(hours=18)
        assert s2.end_utc == horizon
        assert s2.checkin_status == RotationCheckinStatus.PENDING

    def test_solo_24_7_holder_triggers_pass_3_separate_pending_row(self) -> None:
        t0 = _dt(2026, 6, 8, 12, 0)
        horizon = compute_horizon_end_utc(now_utc=t0)
        slot = _slot()
        avail = _span(t0, horizon + timedelta(minutes=30))

        c100 = _candidate(user_id=100, character_level=200, availability=avail)

        plan = _run_schedule(
            now_utc=t0,
            horizon_end_utc=horizon,
            is_initial_start=True,
            slots=(slot,),
            candidates=(c100,),
        )
        assert len(plan.new_shifts) == 2
        s1, s2 = plan.new_shifts
        assert s1.user_id == 100
        assert s1.start_utc == t0
        assert s1.end_utc == t0 + timedelta(hours=18)
        assert s1.checkin_status == RotationCheckinStatus.NOT_REQUIRED

        assert s2.user_id == 100
        assert s2.start_utc == t0 + timedelta(hours=18)
        assert s2.end_utc == horizon
        assert s2.checkin_status == RotationCheckinStatus.PENDING

    def test_mid_block_start_14_12_yields_at_08_00_within_18h(self) -> None:
        t0 = _dt(2026, 6, 8, 14, 12)
        horizon = compute_horizon_end_utc(now_utc=t0)  # 2026-06-09 14:30
        slot = _slot()
        avail = _span(t0, horizon + timedelta(minutes=30))

        c100 = _candidate(user_id=100, character_level=200, availability=avail)
        c200 = _candidate(user_id=200, character_level=150, availability=avail)

        plan = _run_schedule(
            now_utc=t0,
            horizon_end_utc=horizon,
            is_initial_start=True,
            slots=(slot,),
            candidates=(c100, c200),
        )
        assert len(plan.new_shifts) == 2
        s1, s2 = plan.new_shifts
        assert s1.user_id == 100
        assert s1.start_utc == t0
        # 14:12 + 18h = 08:12 -> carry-forward stops at 08:00 (17h 48m) before [08:00, 08:30) (18h 18m).
        assert s1.end_utc == _dt(2026, 6, 9, 8, 0)
        assert s1.end_utc - s1.start_utc <= timedelta(hours=18)

        assert s2.user_id == 200
        assert s2.start_utc == _dt(2026, 6, 9, 8, 0)
        assert s2.end_utc == horizon

    def test_seamless_manual_and_fill_continuation_respects_combined_18h_cap(self) -> None:
        t0 = _dt(2026, 6, 8, 12, 0)
        horizon = compute_horizon_end_utc(now_utc=t0)
        slot = _slot()
        avail = _span(t0, horizon + timedelta(minutes=30))

        c100 = _candidate(user_id=100, character_level=200, availability=avail)
        c200 = _candidate(user_id=200, character_level=150, availability=avail)

        for source, seed_hours in ((RotationShiftSource.MANUAL, 2), (RotationShiftSource.FILL, 4)):
            seed = _shift(
                shift_id=None if source == RotationShiftSource.MANUAL else uuid4(),
                slot_id=slot.slot_id,
                user_id=100,
                start_utc=t0,
                end_utc=t0 + timedelta(hours=seed_hours),
                source=source,
                checkin_status=RotationCheckinStatus.NOT_REQUIRED,
            )
            plan = _run_schedule(
                now_utc=t0,
                horizon_end_utc=horizon,
                is_initial_start=True,
                slots=(slot,),
                candidates=(c100, c200),
                rotation_shifts=(seed,),
            )
            assert len(plan.new_shifts) == 2
            auto_cont, next_player = plan.new_shifts
            assert auto_cont.user_id == 100
            assert auto_cont.start_utc == t0 + timedelta(hours=seed_hours)
            assert auto_cont.end_utc == t0 + timedelta(hours=18)
            assert auto_cont.checkin_status == RotationCheckinStatus.NOT_REQUIRED

            assert next_player.user_id == 200
            assert next_player.start_utc == t0 + timedelta(hours=18)
            assert next_player.checkin_status == RotationCheckinStatus.PENDING

    def test_full_18h_manual_seed_does_not_carry_forward(self) -> None:
        t0 = _dt(2026, 6, 8, 12, 0)
        horizon = compute_horizon_end_utc(now_utc=t0)
        slot = _slot()
        avail = _span(t0, horizon + timedelta(minutes=30))

        c100 = _candidate(user_id=100, character_level=200, availability=avail)
        seed_18h = _shift(
            shift_id=None,
            slot_id=slot.slot_id,
            user_id=100,
            start_utc=t0,
            end_utc=t0 + timedelta(hours=18),
            source=RotationShiftSource.MANUAL,
            checkin_status=RotationCheckinStatus.NOT_REQUIRED,
        )

        plan = _run_schedule(
            now_utc=t0,
            horizon_end_utc=horizon,
            is_initial_start=True,
            slots=(slot,),
            candidates=(c100,),
            rotation_shifts=(seed_18h,),
        )
        assert len(plan.new_shifts) == 1
        assert plan.new_shifts[0].user_id == 100
        assert plan.new_shifts[0].start_utc == t0 + timedelta(hours=18)
        assert plan.new_shifts[0].checkin_status == RotationCheckinStatus.PENDING

    def test_initial_start_imminent_window_checkin_status(self) -> None:
        t0 = _dt(2026, 6, 8, 12, 22)
        horizon = _dt(2026, 6, 8, 16, 0)
        slot_a = _slot(slot_sort_order=0)
        slot_b = _slot(slot_sort_order=1)

        # Locked 8m manual seed on slot_a ends at 12:30 (< 12:32), so 200 starts at 12:30 (< t0 + 10m).
        seed_a = _shift(
            shift_id=None,
            slot_id=slot_a.slot_id,
            user_id=100,
            start_utc=t0,
            end_utc=_dt(2026, 6, 8, 12, 30),
            source=RotationShiftSource.MANUAL,
            checkin_status=RotationCheckinStatus.NOT_REQUIRED,
        )
        # Locked 1h manual seed on slot_b ends at 13:30 (>= t0 + 10m).
        seed_b = _shift(
            shift_id=None,
            slot_id=slot_b.slot_id,
            user_id=300,
            start_utc=t0,
            end_utc=_dt(2026, 6, 8, 13, 30),
            source=RotationShiftSource.MANUAL,
            checkin_status=RotationCheckinStatus.NOT_REQUIRED,
        )

        c200 = _candidate(user_id=200, availability=_span(_dt(2026, 6, 8, 12, 30), horizon + timedelta(minutes=30)))
        c400 = _candidate(user_id=400, availability=_span(_dt(2026, 6, 8, 13, 30), horizon + timedelta(minutes=30)))

        plan = _run_schedule(
            now_utc=t0,
            horizon_end_utc=horizon,
            is_initial_start=True,
            slots=(slot_a, slot_b),
            candidates=(c200, c400),
            rotation_shifts=(seed_a, seed_b),
        )
        by_slot = {s.slot_id: s for s in plan.new_shifts}
        assert by_slot[slot_a.slot_id].checkin_status == RotationCheckinStatus.NOT_REQUIRED
        assert by_slot[slot_b.slot_id].checkin_status == RotationCheckinStatus.PENDING


class TestStraddlingUnlockedAutoShifts:
    def test_straddling_extends_in_place_up_to_18h_preserving_id(self) -> None:
        now = _dt(2026, 6, 8, 13, 46)
        recompute_start = compute_default_recompute_start_utc(now_utc=now)  # 14:30
        horizon = _dt(2026, 6, 9, 14, 0)
        slot = _slot()
        straddling_id = uuid4()

        # Existing unlocked auto shift [14:00, 18:00) straddles recompute_start 14:30.
        straddling = _shift(
            shift_id=straddling_id,
            slot_id=slot.slot_id,
            user_id=100,
            start_utc=_dt(2026, 6, 8, 14, 0),
            end_utc=_dt(2026, 6, 8, 18, 0),
            source=RotationShiftSource.AUTO,
            checkin_status=RotationCheckinStatus.PENDING,
        )
        c100 = _candidate(
            user_id=100,
            character_level=200,
            availability=_span(_dt(2026, 6, 8, 14, 0), horizon + timedelta(minutes=30)),
        )
        c200 = _candidate(
            user_id=200,
            character_level=150,
            availability=_span(_dt(2026, 6, 8, 14, 0), horizon + timedelta(minutes=30)),
        )

        plan = _run_schedule(
            now_utc=now,
            window_start_utc=_dt(2026, 6, 8, 13, 0),
            recompute_start_utc=recompute_start,
            horizon_end_utc=horizon,
            slots=(slot,),
            candidates=(c100, c200),
            rotation_shifts=(straddling,),
        )

        assert plan.delete_shift_ids == ()
        # Straddling row extends from 18:00 to 14:00 + 18h = 08:00 next day in place.
        assert plan.end_updates == (
            PlannedShiftEndUpdate(
                shift_id=straddling_id,
                old_end_utc=_dt(2026, 6, 8, 18, 0),
                new_end_utc=_dt(2026, 6, 9, 8, 0),
            ),
        )
        # Teammate 200 takes over at 08:00.
        assert len(plan.new_shifts) == 1
        assert plan.new_shifts[0].user_id == 200
        assert plan.new_shifts[0].start_utc == _dt(2026, 6, 9, 8, 0)
        assert plan.new_shifts[0].end_utc == horizon

        # Final timeline preserves straddling shift_id.
        assert plan.final_shifts[0].shift_id == straddling_id
        assert plan.final_shifts[0].end_utc == _dt(2026, 6, 9, 8, 0)

    def test_straddling_unchanged_end_emits_no_end_update(self) -> None:
        now = _dt(2026, 6, 8, 13, 46)
        recompute_start = _dt(2026, 6, 8, 14, 30)
        horizon = _dt(2026, 6, 8, 18, 0)
        slot = _slot()
        straddling_id = uuid4()

        straddling = _shift(
            shift_id=straddling_id,
            slot_id=slot.slot_id,
            user_id=100,
            start_utc=_dt(2026, 6, 8, 14, 0),
            end_utc=horizon,
        )
        c100 = _candidate(user_id=100, availability=_span(_dt(2026, 6, 8, 14, 0), horizon + timedelta(minutes=30)))

        plan = _run_schedule(
            now_utc=now,
            window_start_utc=_dt(2026, 6, 8, 13, 0),
            recompute_start_utc=recompute_start,
            horizon_end_utc=horizon,
            slots=(slot,),
            candidates=(c100,),
            rotation_shifts=(straddling,),
        )
        assert plan.end_updates == ()
        assert plan.new_shifts == ()
        assert plan.final_shifts[0].end_utc == horizon

    def test_straddling_trims_to_recompute_start_when_unavailable_or_opted_out(self) -> None:
        now = _dt(2026, 6, 8, 13, 46)
        recompute_start = _dt(2026, 6, 8, 14, 30)
        horizon = _dt(2026, 6, 8, 18, 0)
        slot = _slot()
        straddling_id = uuid4()

        straddling = _shift(
            shift_id=straddling_id,
            slot_id=slot.slot_id,
            user_id=100,
            start_utc=_dt(2026, 6, 8, 14, 0),
            end_utc=_dt(2026, 6, 8, 18, 0),
        )
        # 100 opts out starting at 14:30.
        c100 = _candidate(
            user_id=100,
            availability=_span(_dt(2026, 6, 8, 14, 0), horizon + timedelta(minutes=30)),
            opt_outs=_span(recompute_start, horizon),
        )
        c200 = _candidate(
            user_id=200,
            availability=_span(recompute_start, horizon + timedelta(minutes=30)),
        )

        plan = _run_schedule(
            now_utc=now,
            window_start_utc=_dt(2026, 6, 8, 13, 0),
            recompute_start_utc=recompute_start,
            horizon_end_utc=horizon,
            slots=(slot,),
            candidates=(c100, c200),
            rotation_shifts=(straddling,),
        )
        assert plan.end_updates == (
            PlannedShiftEndUpdate(
                shift_id=straddling_id,
                old_end_utc=_dt(2026, 6, 8, 18, 0),
                new_end_utc=recompute_start,
            ),
        )
        assert len(plan.new_shifts) == 1
        assert plan.new_shifts[0].user_id == 200
        assert plan.new_shifts[0].start_utc == recompute_start

    def test_straddling_respects_combined_18h_cap_after_locked_manual_shift(self) -> None:
        now = _dt(2026, 6, 8, 13, 46)
        recompute_start = _dt(2026, 6, 8, 14, 30)
        horizon = _dt(2026, 6, 9, 12, 0)
        slot = _slot()
        straddling_id = uuid4()

        # Locked manual [10:00, 14:00) + straddling auto [14:00, 18:00) -> combined 18h ends at 04:00 next day.
        locked_manual = _shift(
            shift_id=uuid4(),
            slot_id=slot.slot_id,
            user_id=100,
            start_utc=_dt(2026, 6, 8, 10, 0),
            end_utc=_dt(2026, 6, 8, 14, 0),
            source=RotationShiftSource.MANUAL,
            checkin_status=RotationCheckinStatus.NOT_REQUIRED,
        )
        straddling = _shift(
            shift_id=straddling_id,
            slot_id=slot.slot_id,
            user_id=100,
            start_utc=_dt(2026, 6, 8, 14, 0),
            end_utc=_dt(2026, 6, 8, 18, 0),
        )
        c100 = _candidate(
            user_id=100,
            availability=_span(_dt(2026, 6, 8, 10, 0), horizon + timedelta(minutes=30)),
        )

        plan = _run_schedule(
            now_utc=now,
            window_start_utc=_dt(2026, 6, 8, 10, 0),
            recompute_start_utc=recompute_start,
            horizon_end_utc=horizon,
            slots=(slot,),
            candidates=(c100,),
            rotation_shifts=(locked_manual, straddling),
        )
        assert plan.end_updates == (
            PlannedShiftEndUpdate(
                shift_id=straddling_id,
                old_end_utc=_dt(2026, 6, 8, 18, 0),
                new_end_utc=_dt(2026, 6, 9, 4, 0),
            ),
        )
        assert len(plan.new_shifts) == 1
        assert plan.new_shifts[0].start_utc == _dt(2026, 6, 9, 4, 0)
        assert plan.new_shifts[0].checkin_status == RotationCheckinStatus.PENDING


class TestOneHourMinimumAndHorizonProbe:
    def test_isolated_30m_sliver_and_gap_before_locked_shift_stay_open(self) -> None:
        t0 = _dt(2026, 6, 8, 12, 0)
        horizon = _dt(2026, 6, 8, 15, 0)
        slot = _slot()

        # Candidate only available for 30m [12:00, 12:30).
        c_short = _candidate(user_id=1, availability=_span(t0, t0 + timedelta(minutes=30)))
        plan_sliver = _run_schedule(
            now_utc=t0,
            horizon_end_utc=horizon,
            is_initial_start=True,
            slots=(slot,),
            candidates=(c_short,),
        )
        assert plan_sliver.new_shifts == ()

        # Candidate available 2h, but a locked manual shift occupies [12:30, 15:00) leaving a 30m gap at T-0.
        c_full = _candidate(user_id=2, availability=_span(t0, horizon + timedelta(minutes=30)))
        locked = _shift(
            shift_id=uuid4(),
            slot_id=slot.slot_id,
            user_id=3,
            start_utc=_dt(2026, 6, 8, 12, 30),
            end_utc=horizon,
            source=RotationShiftSource.MANUAL,
            checkin_status=RotationCheckinStatus.NOT_REQUIRED,
        )
        plan_gap = _run_schedule(
            now_utc=t0,
            horizon_end_utc=horizon,
            is_initial_start=True,
            slots=(slot,),
            candidates=(c_full,),
            rotation_shifts=(locked,),
        )
        assert plan_gap.new_shifts == ()

    def test_plus_30m_horizon_probe_schedules_final_block_only_when_probe_passes(self) -> None:
        t0 = _dt(2026, 6, 8, 12, 0)
        horizon = _dt(2026, 6, 8, 14, 0)
        final_block_start = horizon - timedelta(minutes=30)
        slot = _slot()

        # Ends right at horizon_end -> lacks 1h continuous availability at 13:30.
        c_ends_at_horizon = _candidate(
            user_id=1,
            availability=_span(final_block_start, horizon),
        )
        plan_blocked = _run_schedule(
            now_utc=t0,
            horizon_end_utc=horizon,
            is_initial_start=True,
            slots=(slot,),
            candidates=(c_ends_at_horizon,),
        )
        assert plan_blocked.new_shifts == ()

        # Extends to horizon_end + 30m -> 1h minimum passes at 13:30.
        c_passes_probe = _candidate(
            user_id=2,
            availability=_span(final_block_start, horizon + timedelta(minutes=30)),
        )
        plan_ok = _run_schedule(
            now_utc=t0,
            horizon_end_utc=horizon,
            is_initial_start=True,
            slots=(slot,),
            candidates=(c_passes_probe,),
        )
        assert len(plan_ok.new_shifts) == 1
        assert plan_ok.new_shifts[0].start_utc == final_block_start
        assert plan_ok.new_shifts[0].end_utc == horizon

        # Cross-rotation shift starting at horizon_end blocks starting at horizon_end - 30m.
        other_conflict = _shift(
            shift_id=uuid4(),
            slot_id=uuid4(),
            user_id=2,
            start_utc=horizon,
            end_utc=horizon + timedelta(hours=1),
            is_from_other_rotation=True,
        )
        plan_conflict = _run_schedule(
            now_utc=t0,
            horizon_end_utc=horizon,
            is_initial_start=True,
            slots=(slot,),
            candidates=(c_passes_probe,),
            other_server_shifts=(other_conflict,),
        )
        assert plan_conflict.new_shifts == ()

    def test_mid_block_t0_1h_snapping(self) -> None:
        slot = _slot()

        # 14:12 -> round_nearest_30m(15:12) = 15:00.
        t_1412 = _dt(2026, 6, 8, 14, 12)
        c_ok = _candidate(user_id=1, availability=_span(t_1412, _dt(2026, 6, 8, 15, 0)))
        plan_ok = _run_schedule(
            now_utc=t_1412,
            horizon_end_utc=_dt(2026, 6, 8, 16, 0),
            is_initial_start=True,
            slots=(slot,),
            candidates=(c_ok,),
        )
        assert len(plan_ok.new_shifts) == 1
        assert plan_ok.new_shifts[0].start_utc == t_1412
        assert plan_ok.new_shifts[0].end_utc == _dt(2026, 6, 8, 15, 0)

        # 14:15 -> round_nearest_30m(15:15) = 15:30 (tie rounds up).
        t_1415 = _dt(2026, 6, 8, 14, 15)
        c_short = _candidate(user_id=2, availability=_span(t_1415, _dt(2026, 6, 8, 15, 0)))
        plan_short = _run_schedule(
            now_utc=t_1415,
            horizon_end_utc=_dt(2026, 6, 8, 16, 0),
            is_initial_start=True,
            slots=(slot,),
            candidates=(c_short,),
        )
        assert plan_short.new_shifts == ()


class TestDstProjectionIntegration:
    @pytest.mark.parametrize(
        ("local_date", "start_utc", "horizon_utc"),
        [
            # US Spring Forward (2026-03-08): 02:00 EST -> 03:00 EDT (23-hour local day).
            (date(2026, 3, 8), _dt(2026, 3, 8, 5, 0), _dt(2026, 3, 9, 5, 0)),
            # US Fall Back (2026-11-01): 02:00 EDT -> 01:00 EST (25-hour local day).
            (date(2026, 11, 1), _dt(2026, 11, 1, 4, 0), _dt(2026, 11, 2, 5, 0)),
        ],
    )
    def test_dst_transitions_project_cleanly_onto_30m_utc_grid(
        self,
        local_date: date,
        start_utc: datetime,
        horizon_utc: datetime,
    ) -> None:
        slot = _slot()
        probe_end = horizon_utc + timedelta(minutes=30)

        weekly = (
            WeeklyAvailabilityWindow(
                day_of_week=local_date.weekday(),
                start_minute=0,
                end_minute=MINUTES_PER_DAY,
            ),
            WeeklyAvailabilityWindow(
                day_of_week=(local_date + timedelta(days=1)).weekday(),
                start_minute=0,
                end_minute=MINUTES_PER_DAY,
            ),
        )
        projected = project_user_availability_in_utc(
            weekly_windows=weekly,
            overrides=(),
            timezone="America/New_York",
            window_start_utc=start_utc,
            window_end_utc=probe_end,
        )
        avail = P.empty()
        for interval in projected:
            avail |= _span(interval.start_utc, interval.end_utc)

        c1 = _candidate(user_id=10, character_level=200, availability=avail)
        c2 = _candidate(user_id=20, character_level=150, availability=avail)

        plan = _run_schedule(
            now_utc=start_utc,
            horizon_end_utc=horizon_utc,
            is_initial_start=True,
            slots=(slot,),
            candidates=(c1, c2),
        )
        assert len(plan.new_shifts) == 2
        assert plan.new_shifts[0].end_utc == plan.new_shifts[1].start_utc
        assert plan.new_shifts[0].start_utc == start_utc
        assert plan.new_shifts[1].end_utc == horizon_utc


class TestLocksExclusivityOptOutsAndValidation:
    def test_locked_shifts_preserved_and_unlocked_future_auto_replaced(self) -> None:
        now = _dt(2026, 6, 8, 12, 0)
        recompute_start = compute_default_recompute_start_utc(now_utc=now)  # 12:30
        horizon = _dt(2026, 6, 8, 16, 0)
        slot = _slot()

        active_auto = _shift(
            shift_id=uuid4(),
            slot_id=slot.slot_id,
            user_id=1,
            start_utc=_dt(2026, 6, 8, 11, 30),
            end_utc=_dt(2026, 6, 8, 12, 30),
            source=RotationShiftSource.AUTO,
            checkin_status=RotationCheckinStatus.PENDING,
        )
        locked_pinged = _shift(
            shift_id=uuid4(),
            slot_id=slot.slot_id,
            user_id=2,
            start_utc=_dt(2026, 6, 8, 12, 30),
            end_utc=_dt(2026, 6, 8, 13, 30),
            source=RotationShiftSource.AUTO,
            checkin_status=RotationCheckinStatus.PINGED,
        )
        locked_manual = _shift(
            shift_id=uuid4(),
            slot_id=slot.slot_id,
            user_id=3,
            start_utc=_dt(2026, 6, 8, 13, 30),
            end_utc=_dt(2026, 6, 8, 14, 30),
            source=RotationShiftSource.MANUAL,
            checkin_status=RotationCheckinStatus.NOT_REQUIRED,
        )
        unlocked_future_id = uuid4()
        unlocked_future = _shift(
            shift_id=unlocked_future_id,
            slot_id=slot.slot_id,
            user_id=999,
            start_utc=_dt(2026, 6, 8, 14, 30),
            end_utc=horizon,
            source=RotationShiftSource.AUTO,
            checkin_status=RotationCheckinStatus.PENDING,
        )

        c4 = _candidate(user_id=4, availability=_span(now, horizon + timedelta(minutes=30)))
        plan = _run_schedule(
            now_utc=now,
            window_start_utc=now,
            recompute_start_utc=recompute_start,
            horizon_end_utc=horizon,
            slots=(slot,),
            candidates=(c4,),
            rotation_shifts=(active_auto, locked_pinged, locked_manual, unlocked_future),
        )
        assert plan.delete_shift_ids == (unlocked_future_id,)
        assert plan.end_updates == ()
        assert len(plan.new_shifts) == 1
        assert plan.new_shifts[0].user_id == 4
        assert plan.new_shifts[0].start_utc == _dt(2026, 6, 8, 14, 30)
        assert plan.new_shifts[0].end_utc == horizon

    def test_cross_rotation_exclusivity_and_opt_outs(self) -> None:
        t0 = _dt(2026, 6, 8, 12, 0)
        horizon = _dt(2026, 6, 8, 16, 0)
        slot = _slot()
        avail = _span(t0, horizon + timedelta(minutes=30))

        # 100 is booked in another rotation [12:00, 14:00) and opted out [14:00, 16:00).
        c100 = _candidate(
            user_id=100,
            character_level=250,
            availability=avail,
            opt_outs=_span(_dt(2026, 6, 8, 14, 0), horizon),
        )
        c200 = _candidate(user_id=200, character_level=100, availability=avail)
        other_shift = _shift(
            shift_id=uuid4(),
            slot_id=uuid4(),
            user_id=100,
            start_utc=t0,
            end_utc=_dt(2026, 6, 8, 14, 0),
            is_from_other_rotation=True,
        )

        plan = _run_schedule(
            now_utc=t0,
            horizon_end_utc=horizon,
            is_initial_start=True,
            slots=(slot,),
            candidates=(c100, c200),
            other_server_shifts=(other_shift,),
        )
        assert len(plan.new_shifts) == 1
        assert plan.new_shifts[0].user_id == 200
        assert plan.new_shifts[0].start_utc == t0
        assert plan.new_shifts[0].end_utc == horizon

    def test_open_gaps_when_no_eligible_candidates_exist(self) -> None:
        t0 = _dt(2026, 6, 8, 12, 0)
        horizon = _dt(2026, 6, 8, 16, 0)
        slot = _slot()

        plan = _run_schedule(
            now_utc=t0,
            horizon_end_utc=horizon,
            is_initial_start=True,
            slots=(slot,),
            candidates=(),
        )
        assert plan.new_shifts == ()
        assert plan.final_shifts == ()
        assert compute_open_gaps(window_start_utc=t0, window_end_utc=horizon, occupied=()) == ((t0, horizon),)

    def test_input_validation_guards(self) -> None:
        t0 = _dt(2026, 6, 8, 12, 0)
        t1 = _dt(2026, 6, 8, 14, 0)
        slot_id = uuid4()

        with pytest.raises(ValueError, match="unique slot_id"):
            SchedulingRequest(
                now_utc=t0,
                window_start_utc=t0,
                recompute_start_utc=t0,
                horizon_end_utc=t1,
                slots=(_slot(slot_id=slot_id), _slot(slot_id=slot_id)),
            )

        with pytest.raises(ValueError, match="unique user_id"):
            SchedulingRequest(
                now_utc=t0,
                window_start_utc=t0,
                recompute_start_utc=t0,
                horizon_end_utc=t1,
                candidates=(_candidate(user_id=1), _candidate(user_id=1)),
            )

        with pytest.raises(ValueError, match="before horizon_end_utc"):
            SchedulingRequest(
                now_utc=t0,
                window_start_utc=t1,
                recompute_start_utc=t1,
                horizon_end_utc=t0,
            )

        bad_unlocked = _shift(
            shift_id=None,
            slot_id=slot_id,
            user_id=1,
            start_utc=t0 + timedelta(minutes=30),
            end_utc=t1,
            source=RotationShiftSource.AUTO,
            checkin_status=RotationCheckinStatus.PENDING,
        )
        with pytest.raises(ValueError, match="non-None shift_id"):
            _run_schedule(
                now_utc=t0,
                recompute_start_utc=t0,
                horizon_end_utc=t1,
                slots=(_slot(slot_id=slot_id),),
                candidates=(),
                rotation_shifts=(bad_unlocked,),
            )
