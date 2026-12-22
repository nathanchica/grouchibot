"""Unit tests for `services.rotation_v2.scheduling`."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from data.rotation_v2.cache import RotationChannelCache
from data.rotation_v2.constants import (
    RotationAccess,
    RotationBlockSource,
    RotationBlockState,
    RotationFillReason,
    RotationFillStatus,
    RotationOptOutReason,
    RotationStatus,
    RotationWakeKind,
)
from data.rotation_v2.errors import (
    RotationBlockConflictError,
    RotationExclusivityConflictKind,
    RotationNotFoundError,
)
from data.rotation_v2.types import (
    CachedRotationChannelBinding,
    RotationBlockRecord,
    RotationFillRequestRecord,
    RotationMemberRecord,
    RotationOptOutRecord,
    RotationRecord,
    RotationSchedulingSnapshot,
    RotationSlotRecord,
    RotationTeamRecord,
)
from services.rotation_v2 import scheduling as scheduling_mod
from services.rotation_v2.effects import RotationEffectDispatcher, SchedulerWakeEffect, StickyBoardEffect
from services.rotation_v2.eligibility import (
    LoadedSchedulingCandidates,
    MemberEligibilityResult,
    ServerMembershipSnapshot,
)
from services.rotation_v2.engine import EngineCandidateSpec
from services.rotation_v2.grid import iter_30m_blocks
from services.rotation_v2.scheduling import (
    _has_changed_imminent_open_gap,
    compute_schedule_wake_effects,
    compute_sticky_claimable_gaps_in_uow,
    fill_open_blocks_for_rotation,
    fill_open_blocks_in_uow,
    load_preloaded_candidates,
    rank_fill_candidates_in_uow,
    read_preload_inputs_in_uow,
    replenish_rotation_horizon,
)
from services.rotation_v2.sticky import StickyBoardStore, StickyChannelState

BASE_DAY = datetime(2026, 12, 22, 0, 0, 0, tzinfo=UTC)


def _utc(hour: int, minute: int = 0) -> datetime:
    return BASE_DAY + timedelta(hours=hour, minutes=minute)


def _rotation(
    *,
    rotation_id: UUID | None = None,
    server_id: int = 100,
    status: RotationStatus = RotationStatus.RUNNING,
    horizon_end_utc: datetime | None = None,
) -> RotationRecord:
    return RotationRecord(
        id=rotation_id or uuid4(),
        server_id=server_id,
        channel_id=200,
        name="Main",
        alias="main",
        access=RotationAccess.PUBLIC,
        description=None,
        role_id=None,
        status=status,
        horizon_end_utc=horizon_end_utc if status is RotationStatus.RUNNING else None,
        sticky_message_id=None,
        started_at=_utc(0, 0) if status is RotationStatus.RUNNING else None,
        created_by=1,
        created_at=_utc(0, 0),
        updated_at=_utc(0, 0),
    )


def _block(
    *,
    rotation_id: UUID,
    slot_id: UUID,
    start_utc: datetime,
    user_id: int,
    state: RotationBlockState = RotationBlockState.UNCONFIRMED,
    source: RotationBlockSource = RotationBlockSource.AUTO,
) -> RotationBlockRecord:
    return RotationBlockRecord(
        slot_id=slot_id,
        block_start_utc=start_utc,
        rotation_id=rotation_id,
        server_id=100,
        user_id=user_id,
        source=source,
        state=state,
        starts_new_stint=False,
        created_at=_utc(0, 0),
        updated_at=_utc(0, 0),
    )


def _make_fake_uow(*, rotation: RotationRecord | None, snapshot: RotationSchedulingSnapshot | None = None) -> Any:
    committed = False

    class _FakeUoW:
        def __init__(self) -> None:
            self.rotations = SimpleNamespace(
                get=AsyncMock(return_value=rotation),
                lock_for_update=AsyncMock(return_value=rotation),
                set_horizon_end_utc=AsyncMock(
                    side_effect=lambda payload: _rotation(
                        rotation_id=payload.rotation_id,
                        server_id=payload.server_id,
                        horizon_end_utc=payload.horizon_end_utc,
                    )
                ),
            )
            self.schedule = SimpleNamespace(
                get_scheduling_snapshot=AsyncMock(return_value=snapshot),
                upsert_blocks=AsyncMock(return_value=()),
                get_blocks=AsyncMock(return_value=()),
                list_opt_outs=AsyncMock(return_value=snapshot.opt_outs if snapshot is not None else ()),
            )
            self.structure = SimpleNamespace(
                list_teams=AsyncMock(return_value=snapshot.teams if snapshot is not None else ()),
                list_slots=AsyncMock(return_value=snapshot.slots if snapshot is not None else ()),
                count_slots=AsyncMock(return_value=len(snapshot.slots) if snapshot is not None else 0),
            )
            self.roster = SimpleNamespace(
                list_all_members=AsyncMock(return_value=snapshot.members if snapshot is not None else ()),
            )
            self.fills = SimpleNamespace(
                list_active_for_rotation=AsyncMock(return_value=()),
            )

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        @property
        def is_committed(self) -> bool:
            return committed

        async def commit(self) -> None:
            nonlocal committed
            committed = True

        async def rollback(self) -> None:
            return None

    return _FakeUoW()


def test_compute_schedule_wake_effects_handles_checkins_continuations_and_horizon():
    rot_id = uuid4()
    slot_a = uuid4()
    slot_b = uuid4()
    existing = (
        # Confirmed predecessor on slot_b -> unconfirmed continuation at 07:30 wakes PLAYTIME_BOUNDARY, not CHECKIN_DUE.
        _block(
            rotation_id=rot_id,
            slot_id=slot_b,
            start_utc=_utc(7, 0),
            user_id=2,
            state=RotationBlockState.CONFIRMED,
            source=RotationBlockSource.CLAIM,
        ),
    )
    written = (
        _block(rotation_id=rot_id, slot_id=slot_a, start_utc=_utc(8, 0), user_id=1),
        _block(rotation_id=rot_id, slot_id=slot_a, start_utc=_utc(8, 30), user_id=1),
        _block(rotation_id=rot_id, slot_id=slot_b, start_utc=_utc(7, 30), user_id=2),
    )
    effects = compute_schedule_wake_effects(
        rotation_id=rot_id,
        written_blocks=written,
        existing_blocks=existing,
        horizon_end_utc=_utc(30, 0),
        horizon_extended=True,
        now_utc=_utc(6, 16),
    )
    assert [(e.wake_kind, e.wake_at_utc) for e in effects] == [
        (RotationWakeKind.PLAYTIME_BOUNDARY, _utc(7, 30)),
        (RotationWakeKind.CHECKIN_DUE, _utc(7, 45)),
        (RotationWakeKind.HORIZON_REPLENISH, _utc(12, 0)),
    ]

    # Predecessor strictly before current_block (e.g. outage across boundary) still emits CHECKIN_DUE.
    outage_effects = compute_schedule_wake_effects(
        rotation_id=rot_id,
        written_blocks=(_block(rotation_id=rot_id, slot_id=slot_b, start_utc=_utc(7, 30), user_id=2),),
        existing_blocks=(
            _block(
                rotation_id=rot_id,
                slot_id=slot_b,
                start_utc=_utc(7, 0),
                user_id=2,
                state=RotationBlockState.CONFIRMED,
                source=RotationBlockSource.CLAIM,
            ),
        ),
        horizon_end_utc=_utc(30, 0),
        horizon_extended=False,
        now_utc=_utc(7, 35),
    )
    assert [(e.wake_kind, e.wake_at_utc) for e in outage_effects] == [
        (RotationWakeKind.CHECKIN_DUE, _utc(7, 15)),
    ]

    # Past blocks strictly before current_block emit no check-in or continuation wakes.
    past_effects = compute_schedule_wake_effects(
        rotation_id=rot_id,
        written_blocks=(_block(rotation_id=rot_id, slot_id=slot_a, start_utc=_utc(6, 0), user_id=1),),
        existing_blocks=(),
        horizon_end_utc=_utc(30, 0),
        horizon_extended=False,
        now_utc=_utc(7, 35),
    )
    assert past_effects == ()

    # Off-grid horizon_end_utc and block_start_utc are rejected.
    with pytest.raises(ValueError, match="horizon_end_utc"):
        compute_schedule_wake_effects(
            rotation_id=rot_id,
            written_blocks=(),
            existing_blocks=(),
            horizon_end_utc=_utc(30, 10),
            horizon_extended=True,
            now_utc=_utc(6, 16),
        )
    with pytest.raises(ValueError, match="block_start_utc"):
        compute_schedule_wake_effects(
            rotation_id=rot_id,
            written_blocks=(_block(rotation_id=rot_id, slot_id=slot_a, start_utc=_utc(8, 10), user_id=1),),
            existing_blocks=(),
            horizon_end_utc=_utc(30, 0),
            horizon_extended=False,
            now_utc=_utc(6, 16),
        )


async def test_fill_open_blocks_in_uow_retries_server_user_conflict_and_preserves_horizon():
    rot = _rotation(horizon_end_utc=_utc(30, 0))
    team = RotationTeamRecord(
        id=uuid4(), rotation_id=rot.id, name="Team 1", sort_order=1, created_at=_utc(0, 0), updated_at=_utc(0, 0)
    )
    slot = RotationSlotRecord(
        id=uuid4(),
        rotation_id=rot.id,
        team_id=team.id,
        name="Top",
        sort_order=1,
        seeded_user_id=None,
        seeded_block_count=None,
        priority_user_ids=(),
        created_at=_utc(0, 0),
        updated_at=_utc(0, 0),
    )
    members = (
        RotationMemberRecord(rotation_id=rot.id, user_id=1, joined_at=_utc(0, 0), sort_order=1),
        RotationMemberRecord(rotation_id=rot.id, user_id=2, joined_at=_utc(0, 5), sort_order=2),
    )
    snap_1 = RotationSchedulingSnapshot(rotation=rot, teams=(team,), slots=(slot,), members=members)
    snap_2 = RotationSchedulingSnapshot(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=members,
        other_running_server_blocks=(_block(rotation_id=uuid4(), slot_id=uuid4(), start_utc=_utc(7, 0), user_id=1),),
    )
    uow = _make_fake_uow(rotation=rot, snapshot=snap_1)
    uow.schedule.get_scheduling_snapshot.side_effect = [snap_1, snap_2]

    written_user_2 = (_block(rotation_id=rot.id, slot_id=slot.id, start_utc=_utc(7, 0), user_id=2),)
    uow.schedule.upsert_blocks.side_effect = [
        RotationBlockConflictError(
            block_start_utc=_utc(7, 0),
            conflict_kind=RotationExclusivityConflictKind.SERVER_USER,
            user_id=1,
        ),
        written_user_2,
    ]
    loader = AsyncMock(
        return_value=LoadedSchedulingCandidates(
            candidates=(
                EngineCandidateSpec(
                    user_id=1, joined_at=_utc(0, 0), sort_order=1, available_blocks=frozenset({_utc(7, 0)})
                ),
                EngineCandidateSpec(
                    user_id=2, joined_at=_utc(0, 5), sort_order=2, available_blocks=frozenset({_utc(7, 0)})
                ),
            ),
            eligibility_by_user={
                1: MemberEligibilityResult(user_id=1),
                2: MemberEligibilityResult(user_id=2),
            },
            ineligible_user_ids=frozenset(),
        )
    )

    result = await fill_open_blocks_in_uow(
        uow=uow,
        server_id=100,
        rotation_id=rot.id,
        now_utc=_utc(6, 16),
        candidate_loader=loader,
    )
    assert result is not None
    assert result.horizon_extended is False
    assert result.assigned_count == 1
    assert result.written_blocks[0].user_id == 2
    assert uow.rotations.lock_for_update.await_count == 1
    uow.rotations.get.assert_not_awaited()
    assert uow.schedule.upsert_blocks.await_count == 2
    assert loader.await_count == 1
    uow.rotations.set_horizon_end_utc.assert_not_awaited()

    # Snapshot window_end_utc extends 18h past effective_horizon to match availability projection.
    first_snap_call = uow.schedule.get_scheduling_snapshot.await_args_list[0].args[0]
    assert first_snap_call.window_end_utc == _utc(30, 0) + timedelta(hours=18)

    # Stopped rotation returns None cleanly.
    stopped_uow = _make_fake_uow(rotation=_rotation(status=RotationStatus.STOPPED))
    assert (
        await fill_open_blocks_in_uow(
            uow=stopped_uow,
            server_id=100,
            rotation_id=rot.id,
            now_utc=_utc(6, 16),
            candidate_loader=loader,
        )
        is None
    )


async def test_fill_and_replenish_dispatch_wakes_and_skip_fresh_horizon():
    fresh_rot = _rotation(horizon_end_utc=_utc(28, 0))
    fresh_uow = _make_fake_uow(rotation=fresh_rot)
    wakes: list[SchedulerWakeEffect] = []
    dispatcher = RotationEffectDispatcher(
        channel_cache=RotationChannelCache(),
        sticky_store=StickyBoardStore(),
        wake_handler=lambda effect: wakes.append(effect),
    )

    # Fresh horizon (>18h remaining) skips snapshot read and commit when force=False.
    assert (
        await replenish_rotation_horizon(
            server_id=100,
            rotation_id=fresh_rot.id,
            now_utc=_utc(6, 0),
            dispatcher=dispatcher,
            uow_factory=lambda: fresh_uow,
        )
        is None
    )
    fresh_uow.schedule.get_scheduling_snapshot.assert_not_awaited()
    assert wakes == []

    # Stale horizon (<=18h remaining) extends to 24h, commits, and dispatches SchedulerWakeEffect
    # plus StickyBoardEffect because the written 07:00 block truncates the open 06:00-18:00 span.
    stale_rot = _rotation(horizon_end_utc=_utc(18, 0))
    team = RotationTeamRecord(
        id=uuid4(), rotation_id=stale_rot.id, name="Team 1", sort_order=1, created_at=_utc(0, 0), updated_at=_utc(0, 0)
    )
    slot = RotationSlotRecord(
        id=uuid4(),
        rotation_id=stale_rot.id,
        team_id=team.id,
        name="Top",
        sort_order=1,
        seeded_user_id=None,
        seeded_block_count=None,
        priority_user_ids=(),
        created_at=_utc(0, 0),
        updated_at=_utc(0, 0),
    )
    stale_snap = RotationSchedulingSnapshot(
        rotation=stale_rot,
        teams=(team,),
        slots=(slot,),
        members=(RotationMemberRecord(rotation_id=stale_rot.id, user_id=1, joined_at=_utc(0, 0), sort_order=1),),
    )
    stale_uow = _make_fake_uow(rotation=stale_rot, snapshot=stale_snap)
    stale_uow.schedule.upsert_blocks.return_value = (
        _block(rotation_id=stale_rot.id, slot_id=slot.id, start_utc=_utc(7, 0), user_id=1),
    )
    loader = AsyncMock(
        return_value=LoadedSchedulingCandidates(
            candidates=(
                EngineCandidateSpec(
                    user_id=1,
                    joined_at=_utc(0, 0),
                    sort_order=1,
                    available_blocks=frozenset(iter_30m_blocks(start_utc=_utc(7, 0), end_utc=_utc(8, 0))),
                ),
            ),
            eligibility_by_user={1: MemberEligibilityResult(user_id=1)},
            ineligible_user_ids=frozenset(),
        )
    )
    res = await fill_open_blocks_for_rotation(
        server_id=100,
        rotation_id=stale_rot.id,
        now_utc=_utc(6, 16),
        dispatcher=dispatcher,
        uow_factory=lambda: stale_uow,
        candidate_loader=loader,
    )
    assert res is not None
    assert res.horizon_extended is True
    assert res.horizon_end_utc == _utc(30, 0)
    assert stale_uow.is_committed is True
    assert {effect.wake_kind for effect in wakes} == {
        RotationWakeKind.CHECKIN_DUE,
        RotationWakeKind.HORIZON_REPLENISH,
    }
    stale_uow.schedule.list_opt_outs.assert_not_awaited()
    assert any(isinstance(effect, StickyBoardEffect) for effect in res.effects)


async def test_rank_fill_candidates_and_sticky_gaps_in_uow():
    rot = _rotation(horizon_end_utc=_utc(12, 0))
    team = RotationTeamRecord(
        id=uuid4(), rotation_id=rot.id, name="Team 1", sort_order=1, created_at=_utc(0, 0), updated_at=_utc(0, 0)
    )
    slot = RotationSlotRecord(
        id=uuid4(),
        rotation_id=rot.id,
        team_id=team.id,
        name="Top",
        sort_order=1,
        seeded_user_id=None,
        seeded_block_count=None,
        priority_user_ids=(2,),
        created_at=_utc(0, 0),
        updated_at=_utc(0, 0),
    )
    snap = RotationSchedulingSnapshot(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=(
            RotationMemberRecord(rotation_id=rot.id, user_id=1, joined_at=_utc(0, 0), sort_order=1),
            RotationMemberRecord(rotation_id=rot.id, user_id=2, joined_at=_utc(0, 5), sort_order=2),
        ),
    )
    uow = _make_fake_uow(rotation=rot, snapshot=snap)
    loader = AsyncMock(
        return_value=LoadedSchedulingCandidates(
            candidates=(
                EngineCandidateSpec(
                    user_id=1, joined_at=_utc(0, 0), sort_order=1, available_blocks=frozenset({_utc(7, 0)})
                ),
                EngineCandidateSpec(
                    user_id=2, joined_at=_utc(0, 5), sort_order=2, available_blocks=frozenset({_utc(7, 0)})
                ),
            ),
            eligibility_by_user={
                1: MemberEligibilityResult(user_id=1),
                2: MemberEligibilityResult(user_id=2),
            },
            ineligible_user_ids=frozenset(),
        )
    )

    ranked_res = await rank_fill_candidates_in_uow(
        uow=uow,
        server_id=100,
        rotation_id=rot.id,
        slot_id=slot.id,
        target_block_utc=_utc(7, 0),
        now_utc=_utc(6, 16),
        candidate_loader=loader,
    )
    assert ranked_res is not None
    assert [c.user_id for c in ranked_res.ranked_candidates] == [2, 1]
    assert ranked_res.batch.user_ids == (2, 1)

    with pytest.raises(ValueError, match="already ended"):
        await rank_fill_candidates_in_uow(
            uow=uow,
            server_id=100,
            rotation_id=rot.id,
            slot_id=slot.id,
            target_block_utc=_utc(6, 0),
            now_utc=_utc(6, 30),
            candidate_loader=loader,
        )

    fill_req = RotationFillRequestRecord(
        id=uuid4(),
        rotation_id=rot.id,
        slot_id=slot.id,
        holder_user_id=None,
        requested_by_user_id=None,
        reason=RotationFillReason.ROTATION_STARTED,
        gap_start_utc=_utc(6, 0),
        gap_end_utc=_utc(7, 0),
        current_target_block_utc=_utc(6, 0),
        status=RotationFillStatus.ACTIVE,
        pinged_user_ids=(),
        next_ping_at=None,
        prompt_message_id=None,
        created_at=_utc(6, 0),
        updated_at=_utc(6, 0),
    )
    uow.structure.list_teams.return_value = (team,)
    uow.structure.list_slots.return_value = (slot,)
    uow.fills.list_active_for_rotation.return_value = (fill_req,)

    gaps = await compute_sticky_claimable_gaps_in_uow(
        uow=uow,
        server_id=100,
        rotation_id=rot.id,
        now_utc=_utc(6, 16),
        locked_rotation=rot,
    )
    assert len(gaps) == 1
    assert gaps[0].fill_request_id == fill_req.id
    assert gaps[0].gap_start_utc == _utc(6, 0)
    assert gaps[0].gap_end_utc == _utc(12, 0)

    # Empty slots skip block and fill-request queries.
    empty_uow = _make_fake_uow(rotation=rot)
    empty_uow.structure.list_teams.return_value = (team,)
    empty_uow.structure.list_slots.return_value = ()
    assert (
        await compute_sticky_claimable_gaps_in_uow(
            uow=empty_uow,
            server_id=100,
            rotation_id=rot.id,
            now_utc=_utc(6, 16),
            locked_rotation=rot,
        )
        == ()
    )
    empty_uow.schedule.get_blocks.assert_not_awaited()
    empty_uow.fills.list_active_for_rotation.assert_not_awaited()

    # rank_fill_candidates_in_uow forwards excluded_user_ids and validates inputs before DB snapshot reads.
    excluded_res = await rank_fill_candidates_in_uow(
        uow=uow,
        server_id=100,
        rotation_id=rot.id,
        slot_id=slot.id,
        target_block_utc=_utc(7, 0),
        now_utc=_utc(6, 16),
        excluded_user_ids=(2,),
        candidate_loader=loader,
    )
    assert excluded_res is not None
    assert [c.user_id for c in excluded_res.ranked_candidates] == [1]

    uow.schedule.get_scheduling_snapshot.reset_mock()
    with pytest.raises(ValueError, match=r"membership\.server_id"):
        await rank_fill_candidates_in_uow(
            uow=uow,
            server_id=100,
            rotation_id=rot.id,
            slot_id=slot.id,
            target_block_utc=_utc(7, 0),
            now_utc=_utc(6, 16),
            membership=ServerMembershipSnapshot(server_id=999),
            candidate_loader=loader,
        )
    uow.schedule.get_scheduling_snapshot.assert_not_awaited()


async def test_scheduling_error_paths_reconciliation_and_cache_isolation():
    rot = _rotation(horizon_end_utc=_utc(30, 0))
    team = RotationTeamRecord(
        id=uuid4(), rotation_id=rot.id, name="Team 1", sort_order=1, created_at=_utc(0, 0), updated_at=_utc(0, 0)
    )
    slot = RotationSlotRecord(
        id=uuid4(),
        rotation_id=rot.id,
        team_id=team.id,
        name="Top",
        sort_order=1,
        seeded_user_id=None,
        seeded_block_count=None,
        priority_user_ids=(),
        created_at=_utc(0, 0),
        updated_at=_utc(0, 0),
    )
    members = (
        RotationMemberRecord(rotation_id=rot.id, user_id=1, joined_at=_utc(0, 0), sort_order=1),
        RotationMemberRecord(rotation_id=rot.id, user_id=2, joined_at=_utc(0, 5), sort_order=2),
    )
    snap = RotationSchedulingSnapshot(rotation=rot, teams=(team,), slots=(slot,), members=members)
    loader = AsyncMock(
        return_value=LoadedSchedulingCandidates(
            candidates=(
                EngineCandidateSpec(
                    user_id=1, joined_at=_utc(0, 0), sort_order=1, available_blocks=frozenset({_utc(7, 0)})
                ),
            ),
            eligibility_by_user={
                1: MemberEligibilityResult(user_id=1),
                2: MemberEligibilityResult(user_id=2),
            },
            ineligible_user_ids=frozenset(),
        )
    )

    # Exhausting SERVER_USER retries re-raises RotationBlockConflictError.
    retry_uow = _make_fake_uow(rotation=rot, snapshot=snap)
    retry_uow.schedule.upsert_blocks.side_effect = RotationBlockConflictError(
        block_start_utc=_utc(7, 0),
        conflict_kind=RotationExclusivityConflictKind.SERVER_USER,
        user_id=1,
    )
    with pytest.raises(RotationBlockConflictError):
        await fill_open_blocks_in_uow(
            uow=retry_uow,
            server_id=100,
            rotation_id=rot.id,
            now_utc=_utc(6, 16),
            candidate_loader=loader,
        )
    assert retry_uow.schedule.upsert_blocks.await_count == 3

    # Non-SERVER_USER conflict re-raises immediately on the first attempt.
    slot_err_uow = _make_fake_uow(rotation=rot, snapshot=snap)
    slot_err_uow.schedule.upsert_blocks.side_effect = RotationBlockConflictError(
        block_start_utc=_utc(7, 0),
        conflict_kind=RotationExclusivityConflictKind.SLOT,
        user_id=1,
    )
    with pytest.raises(RotationBlockConflictError):
        await fill_open_blocks_in_uow(
            uow=slot_err_uow,
            server_id=100,
            rotation_id=rot.id,
            now_utc=_utc(6, 16),
            candidate_loader=loader,
        )
    assert slot_err_uow.schedule.upsert_blocks.await_count == 1

    # min_schedule_start_utc >= effective_horizon short-circuits without snapshot read.
    short_uow = _make_fake_uow(rotation=rot, snapshot=snap)
    short_res = await fill_open_blocks_in_uow(
        uow=short_uow,
        server_id=100,
        rotation_id=rot.id,
        now_utc=_utc(6, 16),
        min_schedule_start_utc=_utc(30, 0),
        candidate_loader=loader,
    )
    assert short_res is not None
    assert short_res.written_blocks == ()
    short_uow.schedule.get_scheduling_snapshot.assert_not_awaited()

    # Standalone fill reconciles preloaded candidates against locked snapshot (opt-out added between phases).
    channel_cache = RotationChannelCache()
    binding = CachedRotationChannelBinding(
        server_id=100, channel_id=200, rotation_id=rot.id, alias="main", status=RotationStatus.RUNNING
    )
    channel_cache.put_server_bindings(server_id=100, bindings=(binding,))
    sticky_store = StickyBoardStore()
    sticky_store.put(
        StickyChannelState(
            server_id=100,
            channel_id=200,
            rotation_id=rot.id,
            sticky_message_id=111,
            last_seen_message_id=111,
        )
    )
    wakes: list[SchedulerWakeEffect] = []
    dispatcher = RotationEffectDispatcher(
        channel_cache=channel_cache,
        sticky_store=sticky_store,
        wake_handler=lambda effect: wakes.append(effect),
    )

    locked_snap_with_opt_out = RotationSchedulingSnapshot(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=members,
        opt_outs=(
            RotationOptOutRecord(
                rotation_id=rot.id,
                user_id=1,
                block_start_utc=_utc(7, 0),
                reason=RotationOptOutReason.COVER_REQUESTED,
                created_at=_utc(6, 16),
            ),
        ),
    )
    noop_uow = _make_fake_uow(rotation=rot, snapshot=snap)
    noop_uow.schedule.get_scheduling_snapshot.return_value = locked_snap_with_opt_out
    noop_res = await fill_open_blocks_for_rotation(
        server_id=100,
        rotation_id=rot.id,
        now_utc=_utc(6, 16),
        dispatcher=dispatcher,
        uow_factory=lambda: noop_uow,
        candidate_loader=loader,
    )
    assert noop_res is not None
    assert noop_res.written_blocks == ()
    assert noop_uow.is_committed is False
    assert wakes == []

    # force=True runs replenish even when horizon is fresh.
    forced_uow = _make_fake_uow(rotation=rot, snapshot=snap)
    forced_res = await replenish_rotation_horizon(
        server_id=100,
        rotation_id=rot.id,
        now_utc=_utc(6, 16),
        force=True,
        dispatcher=dispatcher,
        uow_factory=lambda: forced_uow,
        candidate_loader=loader,
    )
    assert forced_res is not None
    assert forced_uow.schedule.get_scheduling_snapshot.await_count == 1

    # Invalid inputs are rejected upfront even for stopped rotations.
    stopped_uow = _make_fake_uow(rotation=_rotation(status=RotationStatus.STOPPED))
    with pytest.raises(ValueError, match="align to a UTC :00 or :30"):
        await fill_open_blocks_for_rotation(
            server_id=100,
            rotation_id=rot.id,
            now_utc=_utc(6, 16),
            min_schedule_start_utc=_utc(7, 10),
            dispatcher=dispatcher,
            uow_factory=lambda: stopped_uow,
        )

    # Ambiguous commit error in standalone scheduling does NOT wipe channel cache or sticky store.
    ambig_uow = _make_fake_uow(rotation=rot, snapshot=snap)
    ambig_uow.schedule.upsert_blocks.return_value = (
        _block(rotation_id=rot.id, slot_id=slot.id, start_utc=_utc(7, 0), user_id=1),
    )

    async def _ambig_commit() -> None:
        raise RuntimeError("commit failed")

    ambig_uow.commit = _ambig_commit
    with pytest.raises(RuntimeError, match="commit failed"):
        await fill_open_blocks_for_rotation(
            server_id=100,
            rotation_id=rot.id,
            now_utc=_utc(6, 16),
            dispatcher=dispatcher,
            uow_factory=lambda: ambig_uow,
            candidate_loader=loader,
        )
    assert channel_cache.peek_binding(server_id=100, channel_id=200) == binding
    assert sticky_store.peek(channel_id=200) is not None


async def test_scheduling_concurrent_join_stale_window_sticky_effect_and_rank_parity():
    rot = _rotation(horizon_end_utc=_utc(30, 0))
    team = RotationTeamRecord(
        id=uuid4(), rotation_id=rot.id, name="Team 1", sort_order=1, created_at=_utc(0, 0), updated_at=_utc(0, 0)
    )
    slot = RotationSlotRecord(
        id=uuid4(),
        rotation_id=rot.id,
        team_id=team.id,
        name="Top",
        sort_order=1,
        seeded_user_id=None,
        seeded_block_count=None,
        priority_user_ids=(),
        created_at=_utc(0, 0),
        updated_at=_utc(0, 0),
    )
    member_1 = RotationMemberRecord(rotation_id=rot.id, user_id=1, joined_at=_utc(0, 0), sort_order=1)
    member_2 = RotationMemberRecord(rotation_id=rot.id, user_id=2, joined_at=_utc(0, 5), sort_order=2)
    member_3 = RotationMemberRecord(rotation_id=rot.id, user_id=3, joined_at=_utc(0, 10), sort_order=3)

    # Concurrent join (member 2) and concurrent leave (member 3) happen between preload
    # (members=[1, 3]) and locked snapshot (members=[1, 2]). The locked phase reconciles
    # strictly in-memory: it drops member 3 and skips backfilling member 2 inside the lock.
    preload_uow = _make_fake_uow(
        rotation=rot,
        snapshot=RotationSchedulingSnapshot(rotation=rot, teams=(team,), slots=(slot,), members=(member_1, member_3)),
    )
    write_uow = _make_fake_uow(
        rotation=rot,
        snapshot=RotationSchedulingSnapshot(
            rotation=rot,
            teams=(team,),
            slots=(slot,),
            members=(member_1, member_2),
            rotation_blocks=(
                _block(
                    rotation_id=rot.id,
                    slot_id=slot.id,
                    start_utc=_utc(6, 0),
                    user_id=9,
                    state=RotationBlockState.CONFIRMED,
                ),
                _block(
                    rotation_id=rot.id,
                    slot_id=slot.id,
                    start_utc=_utc(6, 30),
                    user_id=9,
                    state=RotationBlockState.CONFIRMED,
                ),
            ),
        ),
    )
    write_uow.schedule.upsert_blocks.return_value = (
        _block(rotation_id=rot.id, slot_id=slot.id, start_utc=_utc(7, 0), user_id=1),
    )
    uows = iter([preload_uow, write_uow])
    loader_calls: list[tuple[int, ...]] = []

    async def _preload_loader(**kwargs: Any) -> LoadedSchedulingCandidates:
        ids = tuple(m.user_id for m in kwargs["members"])
        loader_calls.append(ids)
        return LoadedSchedulingCandidates(
            candidates=(
                EngineCandidateSpec(
                    user_id=1, joined_at=_utc(0, 0), sort_order=1, available_blocks=frozenset({_utc(7, 0)})
                ),
                EngineCandidateSpec(
                    user_id=3, joined_at=_utc(0, 10), sort_order=3, available_blocks=frozenset({_utc(7, 0)})
                ),
            ),
            eligibility_by_user={
                1: MemberEligibilityResult(user_id=1),
                3: MemberEligibilityResult(user_id=3),
            },
            ineligible_user_ids=frozenset(),
            window_start_utc=kwargs["window_start_utc"],
            availability_end_utc=kwargs["availability_end_utc"],
        )

    # dispatcher=None skips dispatch cleanly; occupied 06:00+06:30 means NO StickyBoardEffect.
    res = await fill_open_blocks_for_rotation(
        server_id=100,
        rotation_id=rot.id,
        now_utc=_utc(6, 16),
        dispatcher=None,
        uow_factory=lambda: next(uows),
        candidate_loader=_preload_loader,
    )
    assert res is not None
    assert loader_calls == [(1, 3)]
    assert res.written_blocks[0].user_id == 1
    assert write_uow.schedule.upsert_blocks.await_args is not None
    assert write_uow.schedule.upsert_blocks.await_args.args[0].blocks[0].user_id == 1
    assert not any(isinstance(effect, StickyBoardEffect) for effect in res.effects)

    # Stale preloaded_candidates window forces a full reload inside fill_open_blocks_in_uow.
    stale_preloaded = LoadedSchedulingCandidates(
        candidates=(),
        eligibility_by_user={1: MemberEligibilityResult(user_id=1)},
        ineligible_user_ids=frozenset(),
        window_start_utc=_utc(7, 30),
        availability_end_utc=_utc(30, 0) + timedelta(hours=18),
    )
    reload_loader = AsyncMock(
        return_value=LoadedSchedulingCandidates(
            candidates=(),
            eligibility_by_user={1: MemberEligibilityResult(user_id=1)},
            ineligible_user_ids=frozenset(),
            window_start_utc=_utc(7, 0),
            availability_end_utc=_utc(30, 0) + timedelta(hours=18),
        )
    )
    stale_uow = _make_fake_uow(
        rotation=rot,
        snapshot=RotationSchedulingSnapshot(rotation=rot, teams=(team,), slots=(slot,), members=(member_1,)),
    )
    await fill_open_blocks_in_uow(
        uow=stale_uow,
        server_id=100,
        rotation_id=rot.id,
        now_utc=_utc(6, 16),
        preloaded_candidates=stale_preloaded,
        candidate_loader=reload_loader,
    )
    reload_loader.assert_awaited_once()

    # locked_rotation mismatch raises ValueError before reading snapshots.
    with pytest.raises(ValueError, match="locked_rotation"):
        await fill_open_blocks_in_uow(
            uow=stale_uow,
            server_id=999,
            rotation_id=rot.id,
            now_utc=_utc(6, 16),
            locked_rotation=rot,
        )

    # rank_fill_candidates_in_uow: missing rotation (RotationNotFoundError), stopped, missing slot,
    # preloaded_candidates reuse, and already_pinged_user_ids validation.
    not_found_uow = _make_fake_uow(rotation=rot)
    not_found_uow.schedule.get_scheduling_snapshot.side_effect = RotationNotFoundError(rotation_id=rot.id)
    assert (
        await rank_fill_candidates_in_uow(
            uow=not_found_uow,
            server_id=100,
            rotation_id=rot.id,
            slot_id=slot.id,
            target_block_utc=_utc(7, 0),
            now_utc=_utc(6, 16),
        )
        is None
    )

    stopped_rank_uow = _make_fake_uow(
        rotation=_rotation(rotation_id=rot.id, status=RotationStatus.STOPPED),
        snapshot=RotationSchedulingSnapshot(
            rotation=_rotation(rotation_id=rot.id, status=RotationStatus.STOPPED),
            teams=(team,),
            slots=(slot,),
            members=(member_1,),
        ),
    )
    assert (
        await rank_fill_candidates_in_uow(
            uow=stopped_rank_uow,
            server_id=100,
            rotation_id=rot.id,
            slot_id=slot.id,
            target_block_utc=_utc(7, 0),
            now_utc=_utc(6, 16),
        )
        is None
    )

    missing_slot_uow = _make_fake_uow(
        rotation=rot,
        snapshot=RotationSchedulingSnapshot(rotation=rot, teams=(team,), slots=(slot,), members=(member_1,)),
    )
    assert (
        await rank_fill_candidates_in_uow(
            uow=missing_slot_uow,
            server_id=100,
            rotation_id=rot.id,
            slot_id=uuid4(),
            target_block_utc=_utc(7, 0),
            now_utc=_utc(6, 16),
        )
        is None
    )

    reuse_loader = AsyncMock()
    preloaded_for_rank = LoadedSchedulingCandidates(
        candidates=(
            EngineCandidateSpec(
                user_id=1, joined_at=_utc(0, 0), sort_order=1, available_blocks=frozenset({_utc(7, 0)})
            ),
        ),
        eligibility_by_user={1: MemberEligibilityResult(user_id=1)},
        ineligible_user_ids=frozenset(),
        window_start_utc=_utc(7, 0),
        availability_end_utc=_utc(7, 0) + timedelta(hours=18),
    )
    reused_rank = await rank_fill_candidates_in_uow(
        uow=missing_slot_uow,
        server_id=100,
        rotation_id=rot.id,
        slot_id=slot.id,
        target_block_utc=_utc(7, 0),
        now_utc=_utc(6, 16),
        preloaded_candidates=preloaded_for_rank,
        candidate_loader=reuse_loader,
    )
    assert reused_rank is not None
    assert [c.user_id for c in reused_rank.ranked_candidates] == [1]
    reuse_loader.assert_not_awaited()

    with pytest.raises(ValueError, match="already_pinged_user_id"):
        await rank_fill_candidates_in_uow(
            uow=missing_slot_uow,
            server_id=100,
            rotation_id=rot.id,
            slot_id=slot.id,
            target_block_utc=_utc(7, 0),
            now_utc=_utc(6, 16),
            already_pinged_user_ids=(True,),
        )

    # Targeting the active current_block (06:00 at now=06:16) succeeds.
    active_preloaded = LoadedSchedulingCandidates(
        candidates=(
            EngineCandidateSpec(
                user_id=1, joined_at=_utc(0, 0), sort_order=1, available_blocks=frozenset({_utc(6, 0)})
            ),
        ),
        eligibility_by_user={1: MemberEligibilityResult(user_id=1)},
        ineligible_user_ids=frozenset(),
        window_start_utc=_utc(6, 0),
        availability_end_utc=_utc(6, 0) + timedelta(hours=18),
    )
    active_rank = await rank_fill_candidates_in_uow(
        uow=missing_slot_uow,
        server_id=100,
        rotation_id=rot.id,
        slot_id=slot.id,
        target_block_utc=_utc(6, 0),
        now_utc=_utc(6, 16),
        preloaded_candidates=active_preloaded,
        candidate_loader=reuse_loader,
    )
    assert active_rank is not None
    assert [c.user_id for c in active_rank.ranked_candidates] == [1]


async def test_horizon_extension_sticky_effect_and_empty_roster_skip():
    # Extending horizon with zero written blocks emits StickyBoardEffect when an active/imminent
    # OPEN span grows from previous_horizon to effective_horizon.
    stale_rot = _rotation(horizon_end_utc=_utc(18, 0))
    team = RotationTeamRecord(
        id=uuid4(), rotation_id=stale_rot.id, name="Team 1", sort_order=1, created_at=_utc(0, 0), updated_at=_utc(0, 0)
    )
    slot = RotationSlotRecord(
        id=uuid4(),
        rotation_id=stale_rot.id,
        team_id=team.id,
        name="Top",
        sort_order=1,
        seeded_user_id=None,
        seeded_block_count=None,
        priority_user_ids=(),
        created_at=_utc(0, 0),
        updated_at=_utc(0, 0),
    )
    empty_loader = AsyncMock(
        return_value=LoadedSchedulingCandidates(
            candidates=(),
            eligibility_by_user={},
            ineligible_user_ids=frozenset(),
        )
    )
    open_uow = _make_fake_uow(
        rotation=stale_rot,
        snapshot=RotationSchedulingSnapshot(rotation=stale_rot, teams=(team,), slots=(slot,), members=()),
    )
    open_res = await fill_open_blocks_in_uow(
        uow=open_uow,
        server_id=100,
        rotation_id=stale_rot.id,
        now_utc=_utc(6, 16),
        extend_horizon=True,
        candidate_loader=empty_loader,
    )
    assert open_res is not None
    assert open_res.horizon_extended is True
    assert open_res.written_blocks == ()
    assert any(isinstance(effect, StickyBoardEffect) for effect in open_res.effects)
    # Empty roster must skip candidate_loader inside the locked transaction.
    empty_loader.assert_not_awaited()

    # If an existing block closes the active/imminent gap before previous_horizon, no StickyBoardEffect is emitted.
    bounded_uow = _make_fake_uow(
        rotation=stale_rot,
        snapshot=RotationSchedulingSnapshot(
            rotation=stale_rot,
            teams=(team,),
            slots=(slot,),
            members=(),
            rotation_blocks=(
                _block(
                    rotation_id=stale_rot.id,
                    slot_id=slot.id,
                    start_utc=_utc(7, 0),
                    user_id=1,
                    state=RotationBlockState.CONFIRMED,
                ),
            ),
        ),
    )
    bounded_res = await fill_open_blocks_in_uow(
        uow=bounded_uow,
        server_id=100,
        rotation_id=stale_rot.id,
        now_utc=_utc(6, 16),
        extend_horizon=True,
        candidate_loader=empty_loader,
    )
    assert bounded_res is not None
    assert bounded_res.horizon_extended is True
    assert not any(isinstance(effect, StickyBoardEffect) for effect in bounded_res.effects)

    # When horizon extends with min_schedule_start_utc >= effective_horizon, schedule_start clamps
    # down to previous_horizon (18:00) so the newly exposed [18:00, 30:00) slice is still scheduled
    # before advancing horizon_end_utc, and StickyBoardEffect is emitted for the extended OPEN gap.
    member_1 = RotationMemberRecord(rotation_id=stale_rot.id, user_id=1, joined_at=_utc(0, 0), sort_order=1)
    clamped_uow = _make_fake_uow(
        rotation=stale_rot,
        snapshot=RotationSchedulingSnapshot(rotation=stale_rot, teams=(team,), slots=(slot,), members=(member_1,)),
    )
    clamped_uow.schedule.upsert_blocks.return_value = (
        _block(rotation_id=stale_rot.id, slot_id=slot.id, start_utc=_utc(18, 0), user_id=1),
    )
    clamped_loader = AsyncMock(
        return_value=LoadedSchedulingCandidates(
            candidates=(
                EngineCandidateSpec(
                    user_id=1,
                    joined_at=_utc(0, 0),
                    sort_order=1,
                    available_blocks=frozenset({_utc(18, 0)}),
                ),
            ),
            eligibility_by_user={1: MemberEligibilityResult(user_id=1)},
            ineligible_user_ids=frozenset(),
            window_start_utc=_utc(18, 0),
            availability_end_utc=_utc(30, 0) + timedelta(hours=18),
        )
    )
    clamped_res = await fill_open_blocks_in_uow(
        uow=clamped_uow,
        server_id=100,
        rotation_id=stale_rot.id,
        now_utc=_utc(6, 16),
        extend_horizon=True,
        min_schedule_start_utc=_utc(30, 0),
        candidate_loader=clamped_loader,
    )
    assert clamped_res is not None
    assert clamped_res.horizon_extended is True
    assert clamped_res.horizon_end_utc == _utc(30, 0)
    assert [block.block_start_utc for block in clamped_res.written_blocks] == [_utc(18, 0)]
    assert any(isinstance(effect, StickyBoardEffect) for effect in clamped_res.effects)
    assert clamped_loader.await_args is not None
    assert clamped_loader.await_args.kwargs["window_start_utc"] == _utc(18, 0)

    # min_schedule_start_utc between previous_horizon (18:00) and effective_horizon (30:00) also
    # clamps down to 18:00 even when extend_horizon=False (stale horizon triggers auto-extension).
    mid_uow = _make_fake_uow(
        rotation=stale_rot,
        snapshot=RotationSchedulingSnapshot(rotation=stale_rot, teams=(team,), slots=(slot,), members=(member_1,)),
    )
    mid_uow.schedule.upsert_blocks.return_value = (
        _block(rotation_id=stale_rot.id, slot_id=slot.id, start_utc=_utc(18, 0), user_id=1),
    )
    clamped_loader.reset_mock()
    mid_res = await fill_open_blocks_in_uow(
        uow=mid_uow,
        server_id=100,
        rotation_id=stale_rot.id,
        now_utc=_utc(6, 16),
        extend_horizon=False,
        min_schedule_start_utc=_utc(22, 0),
        candidate_loader=clamped_loader,
    )
    assert mid_res is not None
    assert mid_res.horizon_extended is True
    assert [block.block_start_utc for block in mid_res.written_blocks] == [_utc(18, 0)]
    assert clamped_loader.await_args is not None
    assert clamped_loader.await_args.kwargs["window_start_utc"] == _utc(18, 0)

    # Fresh horizon with min_schedule_start_utc >= effective_horizon takes the early return
    # without extending horizon or reading snapshots.
    fresh_rot = _rotation(rotation_id=stale_rot.id, horizon_end_utc=_utc(30, 0))
    early_fresh_uow = _make_fake_uow(rotation=fresh_rot)
    early_fresh_res = await fill_open_blocks_in_uow(
        uow=early_fresh_uow,
        server_id=100,
        rotation_id=fresh_rot.id,
        now_utc=_utc(6, 16),
        min_schedule_start_utc=_utc(30, 0),
        candidate_loader=empty_loader,
    )
    assert early_fresh_res is not None
    assert early_fresh_res.horizon_extended is False
    assert early_fresh_res.written_blocks == ()
    assert early_fresh_res.effects == ()
    early_fresh_uow.schedule.get_scheduling_snapshot.assert_not_awaited()

    # Naive UTC horizon_end_utc is normalized before comparing against scan_end.
    assert (
        _has_changed_imminent_open_gap(
            slot_ids=(slot.id,),
            written_blocks=(),
            existing_blocks=(),
            previous_horizon_utc=_utc(18, 0).replace(tzinfo=None),
            horizon_end_utc=_utc(30, 0).replace(tzinfo=None),
            horizon_extended=True,
            now_utc=_utc(6, 16),
        )
        is True
    )


async def test_standalone_empty_roster_preload_vs_empty_slot_preload():
    rot = _rotation(horizon_end_utc=_utc(30, 0))
    team = RotationTeamRecord(
        id=uuid4(), rotation_id=rot.id, name="Team 1", sort_order=1, created_at=_utc(0, 0), updated_at=_utc(0, 0)
    )
    slot = RotationSlotRecord(
        id=uuid4(),
        rotation_id=rot.id,
        team_id=team.id,
        name="Top",
        sort_order=1,
        seeded_user_id=None,
        seeded_block_count=None,
        priority_user_ids=(),
        created_at=_utc(0, 0),
        updated_at=_utc(0, 0),
    )
    member_1 = RotationMemberRecord(rotation_id=rot.id, user_id=1, joined_at=_utc(0, 0), sort_order=1)

    # Case 1: 0 -> 1 concurrent join after Phase 1 confirmed zero members.
    # Phase 2 provides an empty window-bounded LoadedSchedulingCandidates so Phase 3
    # reconciles to no candidates in-memory instead of calling loader under FOR UPDATE.
    empty_preload_uow = _make_fake_uow(
        rotation=rot,
        snapshot=RotationSchedulingSnapshot(rotation=rot, teams=(team,), slots=(slot,), members=()),
    )
    empty_preload_uow.structure.count_slots.return_value = 1
    empty_preload_uow.roster.list_all_members.return_value = ()
    joined_write_uow = _make_fake_uow(
        rotation=rot,
        snapshot=RotationSchedulingSnapshot(rotation=rot, teams=(team,), slots=(slot,), members=(member_1,)),
    )
    join_uows = iter([empty_preload_uow, joined_write_uow])
    join_loader = AsyncMock()
    join_res = await fill_open_blocks_for_rotation(
        server_id=100,
        rotation_id=rot.id,
        now_utc=_utc(6, 16),
        uow_factory=lambda: next(join_uows),
        candidate_loader=join_loader,
    )
    assert join_res is not None
    assert join_res.written_blocks == ()
    assert len(join_res.open_blocks) == 46
    assert join_res.open_blocks[0] == (slot.id, _utc(7, 0))
    join_loader.assert_not_awaited()

    # Case 2: Phase 1 saw 0 slots so it never read the roster; a concurrent slot add before
    # Phase 3 must still load candidates so existing roster members are scheduled.
    no_slot_preload_uow = _make_fake_uow(
        rotation=rot,
        snapshot=RotationSchedulingSnapshot(rotation=rot, teams=(team,), slots=(), members=(member_1,)),
    )
    no_slot_preload_uow.structure.count_slots.return_value = 0
    slot_added_write_uow = _make_fake_uow(
        rotation=rot,
        snapshot=RotationSchedulingSnapshot(rotation=rot, teams=(team,), slots=(slot,), members=(member_1,)),
    )
    slot_added_write_uow.schedule.upsert_blocks.return_value = (
        _block(rotation_id=rot.id, slot_id=slot.id, start_utc=_utc(7, 0), user_id=1),
    )
    slot_uows = iter([no_slot_preload_uow, slot_added_write_uow])
    slot_loader = AsyncMock(
        return_value=LoadedSchedulingCandidates(
            candidates=(
                EngineCandidateSpec(
                    user_id=1, joined_at=_utc(0, 0), sort_order=1, available_blocks=frozenset({_utc(7, 0)})
                ),
            ),
            eligibility_by_user={1: MemberEligibilityResult(user_id=1)},
            ineligible_user_ids=frozenset(),
            window_start_utc=_utc(7, 0),
            availability_end_utc=_utc(30, 0) + timedelta(hours=18),
        )
    )
    slot_res = await fill_open_blocks_for_rotation(
        server_id=100,
        rotation_id=rot.id,
        now_utc=_utc(6, 16),
        uow_factory=lambda: next(slot_uows),
        candidate_loader=slot_loader,
    )
    assert slot_res is not None
    assert len(slot_res.written_blocks) == 1
    assert slot_res.written_blocks[0].user_id == 1
    slot_loader.assert_awaited_once()


async def test_standalone_sticky_dispatch_and_clock_boundary_reload(monkeypatch: pytest.MonkeyPatch):
    rot = _rotation(horizon_end_utc=_utc(18, 0))
    team = RotationTeamRecord(
        id=uuid4(), rotation_id=rot.id, name="Team 1", sort_order=1, created_at=_utc(0, 0), updated_at=_utc(0, 0)
    )
    slot = RotationSlotRecord(
        id=uuid4(),
        rotation_id=rot.id,
        team_id=team.id,
        name="Top",
        sort_order=1,
        seeded_user_id=None,
        seeded_block_count=None,
        priority_user_ids=(),
        created_at=_utc(0, 0),
        updated_at=_utc(0, 0),
    )
    member_1 = RotationMemberRecord(rotation_id=rot.id, user_id=1, joined_at=_utc(0, 0), sort_order=1)

    # Phase 1 reads clock at 06:29 (horizon 06:00+24h=30:00, availability_end=48:00).
    # Phase 3 reads clock at 06:30 (horizon 06:30+24h=30:30, availability_end=48:30),
    # which exceeds the preloaded window and triggers a fallback reload inside Phase 3.
    # Also verify sticky_handler receives StickyBoardEffect end-to-end on commit.
    clock_ticks = iter([_utc(6, 29), _utc(6, 30)])
    monkeypatch.setattr(scheduling_mod, "resolve_utc_now", lambda curr_time=None: next(clock_ticks))

    preload_uow = _make_fake_uow(
        rotation=rot,
        snapshot=RotationSchedulingSnapshot(rotation=rot, teams=(team,), slots=(slot,), members=(member_1,)),
    )
    preload_uow.structure.count_slots.return_value = 1
    preload_uow.roster.list_all_members.return_value = (member_1,)
    write_uow = _make_fake_uow(
        rotation=rot,
        snapshot=RotationSchedulingSnapshot(rotation=rot, teams=(team,), slots=(slot,), members=(member_1,)),
    )
    write_uow.schedule.upsert_blocks.return_value = (
        _block(rotation_id=rot.id, slot_id=slot.id, start_utc=_utc(7, 0), user_id=1),
    )
    uows = iter([preload_uow, write_uow])
    loader_windows: list[tuple[datetime, datetime]] = []

    async def _window_tracking_loader(**kwargs: Any) -> LoadedSchedulingCandidates:
        win = (kwargs["window_start_utc"], kwargs["availability_end_utc"])
        loader_windows.append(win)
        return LoadedSchedulingCandidates(
            candidates=(
                EngineCandidateSpec(
                    user_id=1,
                    joined_at=_utc(0, 0),
                    sort_order=1,
                    available_blocks=frozenset({_utc(7, 0)}),
                ),
            ),
            eligibility_by_user={1: MemberEligibilityResult(user_id=1)},
            ineligible_user_ids=frozenset(),
            window_start_utc=win[0],
            availability_end_utc=win[1],
        )

    sticky_effects: list[StickyBoardEffect] = []

    async def _capture_sticky(effect: StickyBoardEffect) -> None:
        sticky_effects.append(effect)

    dispatcher = RotationEffectDispatcher(
        channel_cache=RotationChannelCache(),
        sticky_store=StickyBoardStore(),
        sticky_handler=_capture_sticky,
    )

    res = await fill_open_blocks_for_rotation(
        server_id=100,
        rotation_id=rot.id,
        now_utc=None,
        extend_horizon=True,
        dispatcher=dispatcher,
        uow_factory=lambda: next(uows),
        candidate_loader=_window_tracking_loader,
    )
    assert res is not None
    assert res.horizon_extended is True
    assert res.horizon_end_utc == _utc(30, 30)
    assert loader_windows == [
        (_utc(7, 0), _utc(30, 0) + timedelta(hours=18)),
        (_utc(7, 0), _utc(30, 30) + timedelta(hours=18)),
    ]
    assert len(sticky_effects) == 1
    assert sticky_effects[0] == StickyBoardEffect(
        server_id=100,
        channel_id=200,
        rotation_id=rot.id,
    )


async def test_preload_helpers_validate_arguments_directly():
    running = _rotation(status=RotationStatus.RUNNING, horizon_end_utc=_utc(30, 0))
    run_uow = _make_fake_uow(rotation=running)

    with pytest.raises(ValueError, match="server_id"):
        await read_preload_inputs_in_uow(
            uow=run_uow,
            server_id=0,
            rotation=running,
            read_now=_utc(6, 0),
        )
    with pytest.raises(ValueError, match="min_schedule_start_utc"):
        await read_preload_inputs_in_uow(
            uow=run_uow,
            server_id=100,
            rotation=running,
            read_now=_utc(6, 0),
            min_schedule_start_utc=_utc(6, 15),
        )
    with pytest.raises(ValueError, match="does not match server_id"):
        await read_preload_inputs_in_uow(
            uow=run_uow,
            server_id=999,
            rotation=running,
            read_now=_utc(6, 0),
        )

    with pytest.raises(ValueError, match="server_id"):
        await load_preloaded_candidates(server_id=0, preload_inputs=None)
    with pytest.raises(ValueError, match=r"membership\.server_id"):
        await load_preloaded_candidates(
            server_id=100,
            preload_inputs=None,
            membership=ServerMembershipSnapshot(server_id=999),
        )
