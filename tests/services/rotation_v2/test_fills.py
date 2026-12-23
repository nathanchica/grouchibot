"""Unit tests for `services.rotation_v2.fills`."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from data.rotation_v2.constants import (
    RotationAccess,
    RotationBlockSource,
    RotationBlockState,
    RotationFillReason,
    RotationFillStatus,
    RotationStatus,
    RotationWakeKind,
)
from data.rotation_v2.errors import RotationNotFoundError
from data.rotation_v2.types import (
    RotationBlockRecord,
    RotationFillRequestRecord,
    RotationMemberRecord,
    RotationRecord,
    RotationSchedulingSnapshot,
    RotationSlotRecord,
    RotationTeamRecord,
)
from services.rotation_v2.effects import SchedulerWakeEffect, StickyBoardEffect
from services.rotation_v2.eligibility import (
    LoadedSchedulingCandidates,
    MemberEligibilityResult,
    ServerMembershipSnapshot,
)
from services.rotation_v2.engine import EngineCandidateSpec
from services.rotation_v2.fills import (
    FillRankingTarget,
    compute_fill_request_wake_effects,
    create_and_ping_fill_request_in_uow,
    open_imminent_open_fills_in_uow,
    rank_fill_candidates_batch_in_uow,
    rank_fill_candidates_in_uow,
)
from services.rotation_v2.grid import iter_30m_blocks
from tests.services.rotation_v2.service_helpers import guard_post_commit

BASE = datetime(2026, 12, 22, 0, 0, 0, tzinfo=UTC)


def _utc(hour: int, minute: int = 0) -> datetime:
    return BASE + timedelta(hours=hour, minutes=minute)


def _rotation(
    *,
    rotation_id: UUID | None = None,
    status: RotationStatus = RotationStatus.RUNNING,
    horizon_end_utc: datetime | None = None,
) -> RotationRecord:
    return RotationRecord(
        id=rotation_id or uuid4(),
        server_id=100,
        channel_id=200,
        name="Main",
        alias="main",
        access=RotationAccess.PUBLIC,
        description=None,
        role_id=None,
        status=status,
        horizon_end_utc=(horizon_end_utc or _utc(30, 0)) if status is RotationStatus.RUNNING else None,
        sticky_message_id=None,
        started_at=_utc(6, 0) if status is RotationStatus.RUNNING else None,
        created_by=1,
        created_at=_utc(5, 0),
        updated_at=_utc(5, 0),
    )


def _team(rotation_id: UUID, name: str = "Team 1") -> RotationTeamRecord:
    return RotationTeamRecord(
        id=uuid4(),
        rotation_id=rotation_id,
        name=name,
        sort_order=1,
        created_at=_utc(5, 0),
        updated_at=_utc(5, 0),
    )


def _slot(
    rotation_id: UUID,
    team_id: UUID,
    name: str = "Top",
    *,
    sort_order: int = 1,
    priority_user_ids: tuple[int, ...] = (),
) -> RotationSlotRecord:
    return RotationSlotRecord(
        id=uuid4(),
        rotation_id=rotation_id,
        team_id=team_id,
        name=name,
        sort_order=sort_order,
        seeded_user_id=None,
        seeded_block_count=None,
        priority_user_ids=priority_user_ids,
        created_at=_utc(5, 0),
        updated_at=_utc(5, 0),
    )


def _block(
    rotation_id: UUID,
    slot_id: UUID,
    user_id: int,
    start_utc: datetime,
    *,
    state: RotationBlockState = RotationBlockState.CONFIRMED,
) -> RotationBlockRecord:
    return RotationBlockRecord(
        slot_id=slot_id,
        block_start_utc=start_utc,
        rotation_id=rotation_id,
        server_id=100,
        user_id=user_id,
        source=RotationBlockSource.AUTO,
        state=state,
        starts_new_stint=False,
        created_at=_utc(5, 0),
        updated_at=_utc(5, 0),
    )


def _fill(
    rotation_id: UUID,
    slot_id: UUID,
    start_utc: datetime,
    end_utc: datetime,
    *,
    holder_user_id: int | None = None,
    current_target_block_utc: datetime | None = None,
    pinged_user_ids: tuple[int, ...] = (),
    next_ping_at: datetime | None = None,
    prompt_message_id: int | None = 8001,
) -> RotationFillRequestRecord:
    return RotationFillRequestRecord(
        id=uuid4(),
        rotation_id=rotation_id,
        slot_id=slot_id,
        holder_user_id=holder_user_id,
        requested_by_user_id=holder_user_id,
        reason=(
            RotationFillReason.COVER_REQUESTED if holder_user_id is not None else RotationFillReason.ROTATION_STARTED
        ),
        gap_start_utc=start_utc,
        gap_end_utc=end_utc,
        current_target_block_utc=current_target_block_utc or start_utc,
        status=RotationFillStatus.ACTIVE,
        pinged_user_ids=pinged_user_ids,
        next_ping_at=next_ping_at,
        prompt_message_id=prompt_message_id,
        created_at=start_utc,
        updated_at=start_utc,
    )


def _make_uow(
    *,
    rotation: RotationRecord,
    teams: tuple[RotationTeamRecord, ...] = (),
    slots: tuple[RotationSlotRecord, ...] = (),
    members: tuple[RotationMemberRecord, ...] = (),
    blocks: tuple[RotationBlockRecord, ...] = (),
    fills: tuple[RotationFillRequestRecord, ...] = (),
    snapshot: RotationSchedulingSnapshot | None = None,
) -> Any:
    committed = False

    def _is_committed() -> bool:
        return committed

    resolved_snapshot = snapshot or RotationSchedulingSnapshot(
        rotation=rotation,
        teams=teams,
        slots=slots,
        members=members,
        rotation_blocks=blocks,
    )

    class _UoW:
        def __init__(self) -> None:
            self.structure = SimpleNamespace(
                list_teams=AsyncMock(return_value=teams),
                list_slots=AsyncMock(return_value=slots),
            )
            self.schedule = SimpleNamespace(
                get_blocks=AsyncMock(return_value=blocks),
                get_scheduling_snapshot=AsyncMock(return_value=resolved_snapshot),
            )
            self.fills = SimpleNamespace(
                list_active_for_rotation=AsyncMock(return_value=fills),
                create=AsyncMock(
                    side_effect=lambda payload: _fill(
                        payload.rotation_id,
                        payload.slot_id,
                        payload.gap_start_utc,
                        payload.gap_end_utc,
                        holder_user_id=payload.holder_user_id,
                        current_target_block_utc=payload.current_target_block_utc,
                        next_ping_at=payload.next_ping_at,
                        prompt_message_id=payload.prompt_message_id,
                    )
                ),
                update_progress=AsyncMock(),
                close=AsyncMock(
                    side_effect=lambda payload: next(
                        replace(f, status=payload.status, next_ping_at=None, updated_at=payload.curr_time)
                        for f in fills
                        if f.id == payload.fill_request_id
                    )
                ),
            )

        async def __aenter__(self):
            for repo in (self.structure, self.schedule, self.fills):
                for attr, val in vars(repo).items():
                    if isinstance(val, AsyncMock) and val.side_effect is None:
                        setattr(repo, attr, guard_post_commit(attr, _is_committed, val))
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        @property
        def is_committed(self) -> bool:
            return committed

        async def commit(self) -> None:
            nonlocal committed
            committed = True

    return _UoW()


def test_compute_fill_request_wake_effects():
    rot_id = uuid4()
    slot_id = uuid4()
    fill = _fill(rot_id, slot_id, _utc(6, 0), _utc(7, 0), next_ping_at=_utc(6, 10))
    wakes = compute_fill_request_wake_effects(fill_request=fill)
    assert wakes == (
        SchedulerWakeEffect(RotationWakeKind.FILL_PING_DUE, _utc(6, 10), rot_id),
        SchedulerWakeEffect(RotationWakeKind.FILL_BLOCK_ROLLOVER, _utc(6, 30), rot_id),
        SchedulerWakeEffect(RotationWakeKind.FILL_EXPIRE, _utc(7, 0), rot_id),
    )


async def test_rank_fill_candidates_in_uow_and_edge_cases():
    rot = _rotation(horizon_end_utc=_utc(12, 0))
    team = _team(rot.id)
    slot = _slot(rot.id, team.id, priority_user_ids=(2,))
    members = (
        RotationMemberRecord(rotation_id=rot.id, user_id=1, joined_at=_utc(0, 0), sort_order=1),
        RotationMemberRecord(rotation_id=rot.id, user_id=2, joined_at=_utc(0, 5), sort_order=2),
    )
    uow = _make_uow(rotation=rot, teams=(team,), slots=(slot,), members=members)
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

    not_found_uow = _make_uow(rotation=rot)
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

    stopped = _rotation(rotation_id=rot.id, status=RotationStatus.STOPPED)
    stopped_uow = _make_uow(rotation=stopped, teams=(team,), slots=(slot,), members=members)
    assert (
        await rank_fill_candidates_in_uow(
            uow=stopped_uow,
            server_id=100,
            rotation_id=rot.id,
            slot_id=slot.id,
            target_block_utc=_utc(7, 0),
            now_utc=_utc(6, 16),
        )
        is None
    )

    assert (
        await rank_fill_candidates_in_uow(
            uow=uow,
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
        uow=uow,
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
            uow=uow,
            server_id=100,
            rotation_id=rot.id,
            slot_id=slot.id,
            target_block_utc=_utc(7, 0),
            now_utc=_utc(6, 16),
            already_pinged_user_ids=(True,),
        )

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
        uow=uow,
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


async def test_rank_fill_candidates_batch_in_uow_uses_single_snapshot():
    rot = _rotation(horizon_end_utc=_utc(30, 0))
    team = _team(rot.id)
    slot_a = _slot(rot.id, team.id, "Top", sort_order=1, priority_user_ids=(1,))
    slot_b = _slot(rot.id, team.id, "Bot", sort_order=2)
    m1 = RotationMemberRecord(rotation_id=rot.id, user_id=1, joined_at=_utc(0, 0), sort_order=1)
    m2 = RotationMemberRecord(rotation_id=rot.id, user_id=2, joined_at=_utc(0, 0), sort_order=2)
    uow = _make_uow(rotation=rot, teams=(team,), slots=(slot_a, slot_b), members=(m1, m2))
    avail = frozenset(iter_30m_blocks(start_utc=_utc(6, 0), end_utc=_utc(12, 0)))
    loader = AsyncMock(
        return_value=LoadedSchedulingCandidates(
            candidates=(
                EngineCandidateSpec(
                    user_id=1,
                    joined_at=_utc(0, 0),
                    sort_order=1,
                    character_level=100,
                    available_blocks=avail,
                ),
                EngineCandidateSpec(
                    user_id=2,
                    joined_at=_utc(0, 0),
                    sort_order=2,
                    character_level=100,
                    available_blocks=avail,
                ),
            ),
            eligibility_by_user={},
            ineligible_user_ids=frozenset(),
            window_start_utc=_utc(6, 0),
            availability_end_utc=_utc(24, 30),
        )
    )

    missing_slot_id = uuid4()
    results = await rank_fill_candidates_batch_in_uow(
        uow=uow,
        server_id=100,
        rotation_id=rot.id,
        targets=(
            FillRankingTarget(slot_id=slot_a.id, target_block_utc=_utc(6, 0)),
            FillRankingTarget(slot_id=slot_b.id, target_block_utc=_utc(6, 30), excluded_user_ids=frozenset({2})),
            FillRankingTarget(slot_id=missing_slot_id, target_block_utc=_utc(6, 0)),
        ),
        now_utc=_utc(6, 5),
        candidate_loader=loader,
    )

    assert uow.schedule.get_scheduling_snapshot.await_count == 1
    assert loader.await_count == 1
    assert set(results.keys()) == {(slot_a.id, _utc(6, 0)), (slot_b.id, _utc(6, 30))}
    assert results[(slot_a.id, _utc(6, 0))].batch.user_ids == (1, 2)
    assert results[(slot_b.id, _utc(6, 30))].batch.user_ids == (1,)

    assert (
        await rank_fill_candidates_batch_in_uow(
            uow=uow,
            server_id=100,
            rotation_id=rot.id,
            targets=(),
            now_utc=_utc(6, 5),
        )
        == {}
    )

    stopped = _rotation(status=RotationStatus.STOPPED)
    stopped_uow = _make_uow(rotation=stopped)
    assert (
        await rank_fill_candidates_batch_in_uow(
            uow=stopped_uow,
            server_id=100,
            rotation_id=stopped.id,
            targets=(FillRankingTarget(slot_id=slot_a.id, target_block_utc=_utc(6, 0)),),
            now_utc=_utc(6, 5),
        )
        == {}
    )

    uow_missing = _make_uow(rotation=rot)
    uow_missing.schedule.get_scheduling_snapshot.side_effect = RotationNotFoundError(rotation_id=rot.id)
    assert (
        await rank_fill_candidates_batch_in_uow(
            uow=uow_missing,
            server_id=100,
            rotation_id=rot.id,
            targets=(FillRankingTarget(slot_id=slot_a.id, target_block_utc=_utc(6, 0)),),
            now_utc=_utc(6, 5),
        )
        == {}
    )

    with pytest.raises(ValueError, match="target_block_utc must not have already ended"):
        await rank_fill_candidates_batch_in_uow(
            uow=uow,
            server_id=100,
            rotation_id=rot.id,
            targets=(FillRankingTarget(slot_id=slot_a.id, target_block_utc=_utc(5, 30)),),
            now_utc=_utc(6, 5),
        )


async def test_open_imminent_open_fills_bounds_window_dedups_and_cancels_narrower():
    rot = _rotation()
    team = _team(rot.id)
    slot_a = _slot(rot.id, team.id, "Top", sort_order=1)
    slot_b = _slot(rot.id, team.id, "Bot", sort_order=2)
    slot_c = _slot(rot.id, team.id, "Left", sort_order=3)
    members = tuple(
        RotationMemberRecord(rotation_id=rot.id, user_id=uid, joined_at=_utc(5, 0), sort_order=uid)
        for uid in range(1, 13)
    )
    existing_a = _fill(rot.id, slot_a.id, _utc(6, 0), _utc(7, 0), prompt_message_id=7001)
    existing_b = _fill(rot.id, slot_b.id, _utc(6, 0), _utc(6, 30), prompt_message_id=7002)
    uow = _make_uow(
        rotation=rot,
        teams=(team,),
        slots=(slot_a, slot_b, slot_c),
        members=members,
        fills=(existing_a, existing_b),
    )

    created_fills: dict[UUID, RotationFillRequestRecord] = {}

    async def _create(payload):
        rec = _fill(
            payload.rotation_id,
            payload.slot_id,
            payload.gap_start_utc,
            payload.gap_end_utc,
            next_ping_at=payload.next_ping_at,
            prompt_message_id=None,
        )
        created_fills[rec.id] = rec
        return rec

    async def _update_progress(payload):
        base = created_fills[payload.fill_request_id]
        updated = replace(base, pinged_user_ids=payload.pinged_user_ids)
        created_fills[base.id] = updated
        return updated

    uow.fills.create.side_effect = _create
    uow.fills.update_progress.side_effect = _update_progress

    avail_blocks = frozenset(iter_30m_blocks(start_utc=_utc(6, 0), end_utc=_utc(8, 0)))
    loader = AsyncMock(
        return_value=LoadedSchedulingCandidates(
            candidates=tuple(
                EngineCandidateSpec(
                    user_id=uid,
                    joined_at=_utc(5, 0),
                    sort_order=uid,
                    character_level=100,
                    available_blocks=avail_blocks,
                )
                for uid in range(1, 13)
            ),
            eligibility_by_user={},
            ineligible_user_ids=frozenset(),
            window_start_utc=_utc(6, 0),
            availability_end_utc=_utc(24, 30),
        )
    )

    # At 6:16, auto_start is 7:00 so imminent window is [6:00, 7:00).
    res = await open_imminent_open_fills_in_uow(
        uow=uow,
        server_id=100,
        locked_rotation=rot,
        slot_ids=(slot_a.id, slot_b.id, slot_c.id),
        reason=RotationFillReason.ROTATION_STARTED,
        now_utc=_utc(6, 16),
        candidate_loader=loader,
    )
    assert res.has_imminent_open_gaps is True
    assert res.cancelled_fill_ids == (existing_b.id,)
    assert res.cancelled_fill_message_ids == (7002,)
    assert {item.slot.id for item in res.opened_fills} == {slot_b.id, slot_c.id}
    assert all(item.fill_request.gap_end_utc == _utc(7, 0) for item in res.opened_fills)
    assert all(len(item.initial_ping_user_ids) == 10 for item in res.opened_fills)
    assert all(item.has_more_candidates is True for item in res.opened_fills)
    assert all(item.fill_request.next_ping_at == _utc(6, 21) for item in res.opened_fills)
    assert uow.schedule.get_scheduling_snapshot.await_count == 1
    assert StickyBoardEffect(server_id=100, channel_id=200, rotation_id=rot.id) in res.effects


async def test_open_imminent_open_fills_skips_pings_under_15m_remaining():
    rot = _rotation()
    team = _team(rot.id)
    slot = _slot(rot.id, team.id)
    # 6:30 is occupied so the gap is [6:00, 6:30); at 6:20 only 10m remain.
    blocks = (_block(rot.id, slot.id, 1, _utc(6, 30)),)
    uow = _make_uow(rotation=rot, teams=(team,), slots=(slot,), blocks=blocks)

    res = await open_imminent_open_fills_in_uow(
        uow=uow,
        server_id=100,
        locked_rotation=rot,
        slot_ids=(slot.id,),
        reason=RotationFillReason.COVER_REQUESTED,
        now_utc=_utc(6, 20),
    )
    assert res.has_imminent_open_gaps is True
    assert res.opened_fills == ()
    assert uow.fills.create.await_count == 0
    assert StickyBoardEffect(server_id=100, channel_id=200, rotation_id=rot.id) in res.effects


async def test_open_imminent_open_fills_validates_membership_and_reason_upfront():
    rot = _rotation()
    team = _team(rot.id)
    slot = _slot(rot.id, team.id)
    uow = _make_uow(rotation=rot, teams=(team,), slots=(slot,))

    with pytest.raises(ValueError, match=r"membership\.server_id"):
        await open_imminent_open_fills_in_uow(
            uow=uow,
            server_id=100,
            locked_rotation=rot,
            slot_ids=(slot.id,),
            reason=RotationFillReason.ROTATION_STARTED,
            now_utc=_utc(6, 20),
            membership=ServerMembershipSnapshot(server_id=999),
        )
    with pytest.raises(ValueError, match="Unsupported fill reason"):
        await open_imminent_open_fills_in_uow(
            uow=uow,
            server_id=100,
            locked_rotation=rot,
            slot_ids=(slot.id,),
            reason="rotation_started",  # type: ignore[arg-type]
            now_utc=_utc(6, 20),
        )
    uow.structure.list_teams.assert_not_awaited()


async def test_fill_ranking_target_validation_freezing_and_duplicate_rejection():
    slot_id = uuid4()
    excluded = {2}
    pinged = {3}
    target = FillRankingTarget(
        slot_id=slot_id,
        target_block_utc=_utc(7, 0),
        excluded_user_ids=excluded,  # type: ignore[arg-type]
        already_pinged_user_ids=pinged,  # type: ignore[arg-type]
    )
    excluded.add(99)
    pinged.add(98)
    assert target.excluded_user_ids == frozenset({2})
    assert target.already_pinged_user_ids == frozenset({3})

    with pytest.raises(ValueError, match="UTC :00 or :30"):
        FillRankingTarget(slot_id=slot_id, target_block_utc=_utc(7, 15))
    with pytest.raises(ValueError, match="batch_size"):
        FillRankingTarget(slot_id=slot_id, target_block_utc=_utc(7, 0), batch_size=0)
    with pytest.raises(ValueError, match="holder_user_id"):
        FillRankingTarget(slot_id=slot_id, target_block_utc=_utc(7, 0), holder_user_id=0)

    rot = _rotation()
    uow = _make_uow(rotation=rot)
    with pytest.raises(ValueError, match="Duplicate fill ranking target"):
        await rank_fill_candidates_batch_in_uow(
            uow=uow,
            server_id=100,
            rotation_id=rot.id,
            targets=(
                FillRankingTarget(slot_id=slot_id, target_block_utc=_utc(7, 0)),
                FillRankingTarget(slot_id=slot_id, target_block_utc=_utc(7, 0)),
            ),
            now_utc=_utc(6, 5),
        )


async def test_open_imminent_open_fills_carries_pinged_users_on_same_target_block():
    rot = _rotation()
    team = _team(rot.id)
    slot = _slot(rot.id, team.id)
    # At 6:18, existing OPEN fill [6:30, 7:00) already pinged users (1, 2) for target 6:30.
    # Merging to [6:00, 7:00) keeps target 6:30 and must carry (1, 2) without re-pinging them.
    existing = _fill(
        rot.id,
        slot.id,
        _utc(6, 30),
        _utc(7, 0),
        current_target_block_utc=_utc(6, 30),
        pinged_user_ids=(1, 2),
        prompt_message_id=7100,
    )
    members = tuple(
        RotationMemberRecord(rotation_id=rot.id, user_id=uid, joined_at=_utc(5, 0), sort_order=uid) for uid in (1, 2, 3)
    )
    uow = _make_uow(rotation=rot, teams=(team,), slots=(slot,), members=members, fills=(existing,))
    created_fills: dict[UUID, RotationFillRequestRecord] = {}

    async def _create(payload):
        rec = _fill(
            payload.rotation_id,
            payload.slot_id,
            payload.gap_start_utc,
            payload.gap_end_utc,
            current_target_block_utc=payload.current_target_block_utc,
            next_ping_at=payload.next_ping_at,
            prompt_message_id=None,
        )
        created_fills[rec.id] = rec
        return rec

    async def _update_progress(payload):
        updated = replace(created_fills[payload.fill_request_id], pinged_user_ids=payload.pinged_user_ids)
        created_fills[updated.id] = updated
        return updated

    uow.fills.create.side_effect = _create
    uow.fills.update_progress.side_effect = _update_progress

    avail = frozenset(iter_30m_blocks(start_utc=_utc(6, 0), end_utc=_utc(8, 0)))
    loader = AsyncMock(
        return_value=LoadedSchedulingCandidates(
            candidates=tuple(
                EngineCandidateSpec(user_id=uid, joined_at=_utc(5, 0), sort_order=uid, available_blocks=avail)
                for uid in (1, 2, 3)
            ),
            eligibility_by_user={},
            ineligible_user_ids=frozenset(),
            window_start_utc=_utc(6, 0),
            availability_end_utc=_utc(24, 30),
        )
    )

    res = await open_imminent_open_fills_in_uow(
        uow=uow,
        server_id=100,
        locked_rotation=rot,
        slot_ids=(slot.id,),
        reason=RotationFillReason.SLOT_UNASSIGNED,
        now_utc=_utc(6, 18),
        candidate_loader=loader,
    )
    assert res.cancelled_fill_ids == (existing.id,)
    assert len(res.opened_fills) == 1
    opened = res.opened_fills[0]
    assert opened.initial_ping_user_ids == (3,)
    assert opened.fill_request.pinged_user_ids == (1, 2, 3)


async def test_create_and_ping_fill_request_normalizes_datetimes_and_preserves_order():
    rot = _rotation()
    team = _team(rot.id)
    slot = _slot(rot.id, team.id)
    uow = _make_uow(rotation=rot, teams=(team,), slots=(slot,))
    created_fills: dict[UUID, RotationFillRequestRecord] = {}

    async def _create(payload):
        rec = _fill(
            payload.rotation_id,
            payload.slot_id,
            payload.gap_start_utc,
            payload.gap_end_utc,
            current_target_block_utc=payload.current_target_block_utc,
            next_ping_at=payload.next_ping_at,
            prompt_message_id=None,
        )
        created_fills[rec.id] = rec
        return rec

    async def _update_progress(payload):
        updated = replace(created_fills[payload.fill_request_id], pinged_user_ids=payload.pinged_user_ids)
        created_fills[updated.id] = updated
        return updated

    uow.fills.create.side_effect = _create
    uow.fills.update_progress.side_effect = _update_progress

    # Naive datetimes are normalized to UTC before comparing next_ping_at < gap_end_utc.
    naive_now = datetime(2026, 12, 22, 6, 10, 0)
    naive_start = datetime(2026, 12, 22, 6, 0, 0)
    naive_end = datetime(2026, 12, 22, 7, 0, 0)
    opened, wakes = await create_and_ping_fill_request_in_uow(
        uow=uow,
        rotation_id=rot.id,
        slot=slot,
        team_name=team.name,
        reason=RotationFillReason.ROTATION_STARTED,
        gap_start_utc=naive_start,
        gap_end_utc=naive_end,
        current_target_block_utc=naive_start,
        ranking=None,
        now_utc=naive_now,
        carry_pinged_user_ids=(9, 4, 7, 4),
    )
    assert opened.fill_request.gap_start_utc == _utc(6, 0)
    assert opened.fill_request.gap_end_utc == _utc(7, 0)
    assert opened.fill_request.pinged_user_ids == (9, 4, 7)
    assert wakes == (
        SchedulerWakeEffect(RotationWakeKind.FILL_BLOCK_ROLLOVER, _utc(6, 30), rot.id),
        SchedulerWakeEffect(RotationWakeKind.FILL_EXPIRE, _utc(7, 0), rot.id),
    )


async def test_open_imminent_open_fills_handles_overlapping_holder_fills_and_validates_excluded_upfront():
    rot = _rotation()
    team = _team(rot.id)
    slot_stale = _slot(rot.id, team.id, "Top", sort_order=1)
    slot_live = _slot(rot.id, team.id, "Bot", sort_order=2)
    stale_holder = _fill(
        rot.id,
        slot_stale.id,
        _utc(6, 0),
        _utc(7, 0),
        holder_user_id=10,
        prompt_message_id=7201,
    )
    live_holder = _fill(
        rot.id,
        slot_live.id,
        _utc(6, 0),
        _utc(7, 0),
        holder_user_id=11,
        prompt_message_id=7202,
    )
    # slot_live still has a live NEEDS_COVER block at 6:00; 6:30 is open.
    # slot_stale has NO NEEDS_COVER blocks at all (stale holder fill).
    blocks = (_block(rot.id, slot_live.id, 11, _utc(6, 0), state=RotationBlockState.NEEDS_COVER),)
    uow = _make_uow(
        rotation=rot,
        teams=(team,),
        slots=(slot_stale, slot_live),
        blocks=blocks,
        fills=(stale_holder, live_holder),
    )

    # Invalid excluded snowflake must fail BEFORE closing stale fills.
    with pytest.raises(ValueError, match="excluded_user_id"):
        await open_imminent_open_fills_in_uow(
            uow=uow,
            server_id=100,
            locked_rotation=rot,
            slot_ids=(slot_stale.id, slot_live.id),
            reason=RotationFillReason.SLOT_UNASSIGNED,
            now_utc=_utc(6, 10),
            excluded_user_ids_by_slot={slot_stale.id: (0,)},
        )
    uow.fills.close.assert_not_awaited()

    res = await open_imminent_open_fills_in_uow(
        uow=uow,
        server_id=100,
        locked_rotation=rot,
        slot_ids=(slot_stale.id, slot_live.id),
        reason=RotationFillReason.SLOT_UNASSIGNED,
        now_utc=_utc(6, 10),
    )
    # Stale holder fill cancelled and replaced; live holder fill untouched and skipped.
    assert res.cancelled_fill_ids == (stale_holder.id,)
    assert res.cancelled_fill_message_ids == (7201,)
    assert [item.slot.id for item in res.opened_fills] == [slot_stale.id]
    assert res.has_imminent_open_gaps is True

    # Upfront now_utc validation runs even when stopped/empty.
    stopped = _rotation(status=RotationStatus.STOPPED)
    with pytest.raises(TypeError, match="Expected datetime"):
        await open_imminent_open_fills_in_uow(
            uow=uow,
            server_id=100,
            locked_rotation=stopped,
            slot_ids=(),
            reason=RotationFillReason.SLOT_UNASSIGNED,
            now_utc="2026-12-22T06:10:00Z",  # type: ignore[arg-type]
        )
