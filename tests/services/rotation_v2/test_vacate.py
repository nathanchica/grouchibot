"""Unit tests for `services.rotation_v2.vacate`."""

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
    RotationCheckinStatus,
    RotationFillReason,
    RotationFillStatus,
    RotationOptOutReason,
    RotationPlaytimeEndReason,
    RotationStatus,
    RotationWakeKind,
)
from data.rotation_v2.types import (
    RotationBlockRecord,
    RotationCheckinRecord,
    RotationFillRequestRecord,
    RotationMemberRecord,
    RotationPlaytimeSessionRecord,
    RotationRecord,
    RotationSchedulingSnapshot,
    RotationSlotRecord,
    RotationTeamRecord,
)
from services.rotation_v2.constants import RotationBlockVacateReason
from services.rotation_v2.effects import SchedulerWakeEffect, StickyBoardEffect
from services.rotation_v2.eligibility import (
    LoadedSchedulingCandidates,
    MemberEligibilityResult,
    ServerMembershipSnapshot,
)
from services.rotation_v2.engine import EngineCandidateSpec
from services.rotation_v2.vacate import VacateBlocksSpec, vacate_blocks_in_uow
from tests.services.rotation_v2.service_helpers import guard_post_commit

BASE = datetime(2026, 12, 22, 0, 0, 0, tzinfo=UTC)


def _utc(hour: int, minute: int = 0) -> datetime:
    return BASE + timedelta(hours=hour, minutes=minute)


def _rotation() -> RotationRecord:
    return RotationRecord(
        id=uuid4(),
        server_id=100,
        channel_id=200,
        name="Main",
        alias="main",
        access=RotationAccess.PUBLIC,
        description=None,
        role_id=None,
        status=RotationStatus.RUNNING,
        horizon_end_utc=_utc(30, 0),
        sticky_message_id=None,
        started_at=_utc(6, 0),
        created_by=1,
        created_at=_utc(5, 0),
        updated_at=_utc(5, 0),
    )


def _team(rotation_id: UUID) -> RotationTeamRecord:
    return RotationTeamRecord(
        id=uuid4(),
        rotation_id=rotation_id,
        name="Team 1",
        sort_order=1,
        created_at=_utc(5, 0),
        updated_at=_utc(5, 0),
    )


def _slot(rotation_id: UUID, team_id: UUID) -> RotationSlotRecord:
    return RotationSlotRecord(
        id=uuid4(),
        rotation_id=rotation_id,
        team_id=team_id,
        name="Top",
        sort_order=1,
        seeded_user_id=None,
        seeded_block_count=None,
        priority_user_ids=(),
        created_at=_utc(5, 0),
        updated_at=_utc(5, 0),
    )


def _block(
    rotation_id: UUID,
    slot_id: UUID,
    user_id: int,
    start_utc: datetime,
    *,
    state: RotationBlockState,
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


def _make_uow(
    *,
    rotation: RotationRecord,
    teams: tuple[RotationTeamRecord, ...],
    slots: tuple[RotationSlotRecord, ...],
    blocks: tuple[RotationBlockRecord, ...],
    sessions: tuple[RotationPlaytimeSessionRecord, ...],
    checkins: tuple[RotationCheckinRecord, ...],
    fills: tuple[RotationFillRequestRecord, ...],
    members: tuple[RotationMemberRecord, ...] = (),
) -> Any:
    committed = False

    def _is_committed() -> bool:
        return committed

    class _UoW:
        def __init__(self) -> None:
            self.created_fills: dict[UUID, RotationFillRequestRecord] = {}
            self.rotations = SimpleNamespace(
                get=AsyncMock(return_value=rotation),
                lock_for_update=AsyncMock(return_value=rotation),
            )
            self.structure = SimpleNamespace(
                list_teams=AsyncMock(return_value=teams),
                list_slots=AsyncMock(return_value=slots),
            )
            self.schedule = SimpleNamespace(
                get_blocks=AsyncMock(return_value=blocks),
                delete_blocks=AsyncMock(
                    side_effect=lambda payload: tuple(
                        b
                        for b in blocks
                        if b.slot_id == payload.slot_id and b.block_start_utc in payload.block_starts_utc
                    )
                ),
                update_blocks_state=AsyncMock(
                    side_effect=lambda payload: tuple(
                        replace(b, state=payload.new_state, updated_at=payload.curr_time)
                        for b in blocks
                        if b.slot_id == payload.slot_id and b.block_start_utc in payload.block_starts_utc
                    )
                ),
                record_opt_outs=AsyncMock(side_effect=lambda payload: len(payload.opt_outs)),
                get_scheduling_snapshot=AsyncMock(
                    return_value=RotationSchedulingSnapshot(
                        rotation=rotation,
                        teams=teams,
                        slots=slots,
                        members=members,
                        rotation_blocks=blocks,
                    )
                ),
                upsert_blocks=AsyncMock(return_value=()),
            )
            self.playtime = SimpleNamespace(
                list_active_for_rotation=AsyncMock(return_value=sessions),
                close_session=AsyncMock(
                    side_effect=lambda payload: next(
                        replace(s, ended_at=payload.ended_at, end_reason=payload.end_reason)
                        for s in sessions
                        if s.id == payload.session_id
                    )
                ),
            )
            self.checkins = SimpleNamespace(
                list_active_for_rotation=AsyncMock(return_value=checkins),
                resolve=AsyncMock(
                    side_effect=lambda payload: next(
                        replace(c, status=payload.status, resolved_at=payload.resolved_at)
                        for c in checkins
                        if c.id == payload.checkin_id
                    )
                ),
            )
            self.fills = SimpleNamespace(
                list_active_for_rotation=AsyncMock(return_value=fills),
                create=AsyncMock(side_effect=self._create_fill),
                update_progress=AsyncMock(side_effect=self._update_fill_progress),
                close=AsyncMock(
                    side_effect=lambda payload: next(
                        replace(f, status=payload.status, next_ping_at=None, updated_at=payload.curr_time)
                        for f in fills
                        if f.id == payload.fill_request_id
                    )
                ),
            )

        async def _create_fill(self, payload: Any) -> RotationFillRequestRecord:
            rec = RotationFillRequestRecord(
                id=uuid4(),
                rotation_id=payload.rotation_id,
                slot_id=payload.slot_id,
                holder_user_id=payload.holder_user_id,
                requested_by_user_id=payload.requested_by_user_id,
                reason=payload.reason,
                gap_start_utc=payload.gap_start_utc,
                gap_end_utc=payload.gap_end_utc,
                current_target_block_utc=payload.current_target_block_utc,
                status=RotationFillStatus.ACTIVE,
                pinged_user_ids=(),
                next_ping_at=payload.next_ping_at,
                prompt_message_id=payload.prompt_message_id,
                created_at=payload.curr_time,
                updated_at=payload.curr_time,
            )
            self.created_fills[rec.id] = rec
            return rec

        async def _update_fill_progress(self, payload: Any) -> RotationFillRequestRecord:
            base = self.created_fills[payload.fill_request_id]
            updated = replace(base, pinged_user_ids=payload.pinged_user_ids)
            self.created_fills[base.id] = updated
            return updated

        async def __aenter__(self):
            for repo in (self.rotations, self.structure, self.schedule, self.playtime, self.checkins, self.fills):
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


async def test_vacate_blocks_in_uow_full_flow_and_exposed_checkin_wake():
    rot = _rotation()
    team = _team(rot.id)
    slot = _slot(rot.id, team.id)
    curr_block = _block(rot.id, slot.id, 1, _utc(6, 0), state=RotationBlockState.NEEDS_COVER)
    future_block = _block(rot.id, slot.id, 1, _utc(6, 30), state=RotationBlockState.UNCONFIRMED)
    remaining_tail = _block(rot.id, slot.id, 2, _utc(7, 0), state=RotationBlockState.UNCONFIRMED)
    sess = RotationPlaytimeSessionRecord(
        id=uuid4(),
        rotation_id=rot.id,
        server_id=100,
        slot_id=slot.id,
        user_id=1,
        started_at=_utc(6, 0),
        ended_at=None,
        end_reason=None,
        created_at=_utc(6, 0),
    )
    chk = RotationCheckinRecord(
        id=uuid4(),
        rotation_id=rot.id,
        slot_id=slot.id,
        user_id=1,
        shift_start_utc=_utc(6, 30),
        shift_end_utc=_utc(7, 0),
        status=RotationCheckinStatus.PINGED,
        message_id=9555,
        pinged_at=_utc(6, 15),
        deadline_at=_utc(6, 25),
        resolved_at=None,
        created_at=_utc(6, 15),
        updated_at=_utc(6, 15),
    )
    holder_fill = RotationFillRequestRecord(
        id=uuid4(),
        rotation_id=rot.id,
        slot_id=slot.id,
        holder_user_id=1,
        requested_by_user_id=1,
        reason=RotationFillReason.COVER_REQUESTED,
        gap_start_utc=_utc(6, 0),
        gap_end_utc=_utc(7, 0),
        current_target_block_utc=_utc(6, 0),
        status=RotationFillStatus.ACTIVE,
        pinged_user_ids=(),
        next_ping_at=None,
        prompt_message_id=8555,
        created_at=_utc(6, 0),
        updated_at=_utc(6, 0),
    )

    uow = _make_uow(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        blocks=(curr_block, future_block),
        sessions=(sess,),
        checkins=(chk,),
        fills=(holder_fill,),
    )
    # After deleting curr_block and future_block, remaining_tail sits exposed at 7:00.
    uow.schedule.get_blocks.side_effect = [
        (),  # open_imminent_open_fills_in_uow
        (remaining_tail,),  # exposed check-in wake scan
    ]

    res = await vacate_blocks_in_uow(
        uow=uow,
        server_id=100,
        locked_rotation=rot,
        spec=VacateBlocksSpec(
            reason=RotationBlockVacateReason.SHIFT_DROPPED,
            blocks_to_vacate=(curr_block, future_block),
            now_utc=_utc(6, 10),
            opt_out_reason=RotationOptOutReason.SHIFT_DROPPED,
            playtime_end_reason=RotationPlaytimeEndReason.DROPPED,
            fill_reason=RotationFillReason.SHIFT_DROPPED,
            requested_by_user_id=1,
            reschedule_future=True,
            open_imminent_fills=True,
        ),
        candidate_loader=AsyncMock(
            return_value=LoadedSchedulingCandidates(
                candidates=(),
                eligibility_by_user={},
                ineligible_user_ids=frozenset(),
                window_start_utc=_utc(6, 0),
                availability_end_utc=_utc(48, 0),
            )
        ),
    )

    assert len(res.vacated_blocks) == 2
    assert len(res.closed_sessions) == 1
    assert res.closed_sessions[0].end_reason is RotationPlaytimeEndReason.DROPPED
    assert res.cancelled_checkin_ids == (chk.id,)
    assert res.cancelled_checkin_message_ids == (9555,)
    assert holder_fill.id in res.cancelled_fill_ids
    assert 8555 in res.cancelled_fill_message_ids
    assert res.recorded_opt_out_count == 2
    assert (
        SchedulerWakeEffect(
            wake_kind=RotationWakeKind.CHECKIN_DUE,
            wake_at_utc=_utc(6, 45),
            rotation_id=rot.id,
        )
        in res.effects
    )
    assert StickyBoardEffect(server_id=100, channel_id=200, rotation_id=rot.id) in res.effects


def test_vacate_blocks_spec_validation_errors():
    with pytest.raises(ValueError, match="Unsupported vacate reason"):
        VacateBlocksSpec(
            reason="shift_dropped",  # type: ignore[arg-type]
            blocks_to_vacate=(),
            now_utc=_utc(6, 0),
            open_imminent_fills=False,
        )
    with pytest.raises(ValueError, match="Unsupported opt-out reason"):
        VacateBlocksSpec(
            reason=RotationBlockVacateReason.SHIFT_DROPPED,
            blocks_to_vacate=(),
            now_utc=_utc(6, 0),
            opt_out_reason="shift_dropped",  # type: ignore[arg-type]
            open_imminent_fills=False,
        )
    with pytest.raises(ValueError, match="Unsupported playtime end reason"):
        VacateBlocksSpec(
            reason=RotationBlockVacateReason.SHIFT_DROPPED,
            blocks_to_vacate=(),
            now_utc=_utc(6, 0),
            playtime_end_reason="dropped",  # type: ignore[arg-type]
            open_imminent_fills=False,
        )
    with pytest.raises(ValueError, match="Unsupported fill reason"):
        VacateBlocksSpec(
            reason=RotationBlockVacateReason.SHIFT_DROPPED,
            blocks_to_vacate=(),
            now_utc=_utc(6, 0),
            fill_reason="shift_dropped",  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError, match="fill_reason is required"):
        VacateBlocksSpec(
            reason=RotationBlockVacateReason.SHIFT_DROPPED,
            blocks_to_vacate=(),
            now_utc=_utc(6, 0),
            open_imminent_fills=True,
        )
    with pytest.raises(ValueError, match="excluded_user_id"):
        VacateBlocksSpec(
            reason=RotationBlockVacateReason.SHIFT_DROPPED,
            blocks_to_vacate=(),
            now_utc=_utc(6, 0),
            excluded_user_ids=frozenset({0}),
            open_imminent_fills=False,
        )


async def test_vacate_blocks_validation_guards_and_noop_paths():
    rot = _rotation()
    team = _team(rot.id)
    slot = _slot(rot.id, team.id)
    active_block = _block(rot.id, slot.id, 1, _utc(6, 0), state=RotationBlockState.CONFIRMED)
    uow = _make_uow(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        blocks=(active_block,),
        sessions=(),
        checkins=(),
        fills=(),
    )

    # Mismatched membership fails before any DB delete runs.
    with pytest.raises(ValueError, match=r"membership\.server_id"):
        await vacate_blocks_in_uow(
            uow=uow,
            server_id=100,
            locked_rotation=rot,
            spec=VacateBlocksSpec(
                reason=RotationBlockVacateReason.SHIFT_DROPPED,
                blocks_to_vacate=(active_block,),
                now_utc=_utc(6, 10),
                playtime_end_reason=RotationPlaytimeEndReason.DROPPED,
                fill_reason=RotationFillReason.SHIFT_DROPPED,
            ),
            membership=ServerMembershipSnapshot(server_id=999),
        )
    uow.schedule.delete_blocks.assert_not_awaited()

    # Vacating an active non-UNCONFIRMED current block without playtime_end_reason fails upfront.
    with pytest.raises(ValueError, match="playtime_end_reason is required"):
        await vacate_blocks_in_uow(
            uow=uow,
            server_id=100,
            locked_rotation=rot,
            spec=VacateBlocksSpec(
                reason=RotationBlockVacateReason.SHIFT_DROPPED,
                blocks_to_vacate=(active_block,),
                now_utc=_utc(6, 10),
                playtime_end_reason=None,
                fill_reason=RotationFillReason.SHIFT_DROPPED,
            ),
        )
    uow.schedule.delete_blocks.assert_not_awaited()

    # Empty blocks_to_vacate returns immediately without touching the DB.
    empty_res = await vacate_blocks_in_uow(
        uow=uow,
        server_id=100,
        locked_rotation=rot,
        spec=VacateBlocksSpec(
            reason=RotationBlockVacateReason.SHIFT_DROPPED,
            blocks_to_vacate=(),
            now_utc=_utc(6, 10),
            open_imminent_fills=False,
        ),
    )
    assert empty_res.vacated_blocks == ()
    uow.schedule.delete_blocks.assert_not_awaited()

    # Already-deleted blocks return empty without opening fills or check-ins.
    uow.schedule.delete_blocks.side_effect = None
    uow.schedule.delete_blocks.return_value = ()
    deleted_res = await vacate_blocks_in_uow(
        uow=uow,
        server_id=100,
        locked_rotation=rot,
        spec=VacateBlocksSpec(
            reason=RotationBlockVacateReason.SHIFT_DROPPED,
            blocks_to_vacate=(active_block,),
            now_utc=_utc(6, 10),
            playtime_end_reason=RotationPlaytimeEndReason.DROPPED,
            fill_reason=RotationFillReason.SHIFT_DROPPED,
        ),
    )
    assert deleted_res.vacated_blocks == ()
    uow.fills.list_active_for_rotation.assert_not_awaited()


async def test_vacate_partial_needs_cover_recreates_shrunken_fill_and_reverts_detached_tail():
    rot = _rotation()
    team = _team(rot.id)
    slot = _slot(rot.id, team.id)
    b_head = _block(rot.id, slot.id, 1, _utc(6, 0), state=RotationBlockState.NEEDS_COVER)
    b_mid = _block(rot.id, slot.id, 1, _utc(6, 30), state=RotationBlockState.NEEDS_COVER)
    b_tail = _block(rot.id, slot.id, 1, _utc(7, 0), state=RotationBlockState.NEEDS_COVER)
    holder_fill = RotationFillRequestRecord(
        id=uuid4(),
        rotation_id=rot.id,
        slot_id=slot.id,
        holder_user_id=1,
        requested_by_user_id=1,
        reason=RotationFillReason.COVER_REQUESTED,
        gap_start_utc=_utc(6, 0),
        gap_end_utc=_utc(7, 30),
        current_target_block_utc=_utc(6, 0),
        status=RotationFillStatus.ACTIVE,
        pinged_user_ids=(2,),
        next_ping_at=_utc(6, 15),
        prompt_message_id=8600,
        created_at=_utc(6, 0),
        updated_at=_utc(6, 0),
    )
    uow = _make_uow(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        blocks=(b_head, b_mid, b_tail),
        sessions=(),
        checkins=(),
        fills=(holder_fill,),
        members=(
            RotationMemberRecord(rotation_id=rot.id, user_id=1, joined_at=_utc(5, 0), sort_order=1),
            RotationMemberRecord(rotation_id=rot.id, user_id=2, joined_at=_utc(5, 0), sort_order=2),
            RotationMemberRecord(rotation_id=rot.id, user_id=3, joined_at=_utc(5, 0), sort_order=3),
        ),
    )
    # After vacating b_mid, b_head and b_tail remain; Phase 4b sees both, then later scans see updated state.
    uow.schedule.get_blocks.side_effect = [
        (b_head, b_tail),  # Phase 4b partial cover window read
        (b_head, replace(b_tail, state=RotationBlockState.UNCONFIRMED)),  # Phase 8 exposed check-in scan
    ]
    loader = AsyncMock(
        return_value=LoadedSchedulingCandidates(
            candidates=(
                EngineCandidateSpec(
                    user_id=2, joined_at=_utc(5, 0), sort_order=2, available_blocks=frozenset({_utc(6, 0)})
                ),
                EngineCandidateSpec(
                    user_id=3, joined_at=_utc(5, 0), sort_order=3, available_blocks=frozenset({_utc(6, 0)})
                ),
            ),
            eligibility_by_user={
                2: MemberEligibilityResult(user_id=2),
                3: MemberEligibilityResult(user_id=3),
            },
            ineligible_user_ids=frozenset(),
            window_start_utc=_utc(6, 0),
            availability_end_utc=_utc(24, 0),
        )
    )

    res = await vacate_blocks_in_uow(
        uow=uow,
        server_id=100,
        locked_rotation=rot,
        spec=VacateBlocksSpec(
            reason=RotationBlockVacateReason.SLOT_UNASSIGNED,
            blocks_to_vacate=(b_mid,),
            now_utc=_utc(6, 10),
            opt_out_reason=RotationOptOutReason.SLOT_UNASSIGNED,
            playtime_end_reason=RotationPlaytimeEndReason.UNASSIGNED,
            fill_reason=RotationFillReason.SLOT_UNASSIGNED,
            reschedule_future=False,
            open_imminent_fills=True,
        ),
        candidate_loader=loader,
    )
    assert holder_fill.id in res.cancelled_fill_ids
    assert 8600 in res.cancelled_fill_message_ids
    # Detached tail reverted to UNCONFIRMED.
    uow.schedule.update_blocks_state.assert_awaited_once()
    revert_payload = uow.schedule.update_blocks_state.await_args.args[0]
    assert revert_payload.block_starts_utc == (_utc(7, 0),)
    assert revert_payload.new_state is RotationBlockState.UNCONFIRMED
    # Active head got a shrunken holder-backed fill carrying over pinged user 2 and pinging user 3.
    assert len(res.opened_fills) == 1
    shrunken = res.opened_fills[0]
    assert shrunken.fill_request.holder_user_id == 1
    assert shrunken.fill_request.gap_start_utc == _utc(6, 0)
    assert shrunken.fill_request.gap_end_utc == _utc(6, 30)
    assert shrunken.initial_ping_user_ids == (3,)
    assert shrunken.fill_request.pinged_user_ids == (2, 3)


async def test_vacate_partial_needs_cover_head_vacated_reverts_remaining_future_blocks():
    rot = _rotation()
    team = _team(rot.id)
    slot = _slot(rot.id, team.id)
    b_head = _block(rot.id, slot.id, 1, _utc(6, 0), state=RotationBlockState.NEEDS_COVER)
    b_future = _block(rot.id, slot.id, 1, _utc(6, 30), state=RotationBlockState.NEEDS_COVER)
    holder_fill = RotationFillRequestRecord(
        id=uuid4(),
        rotation_id=rot.id,
        slot_id=slot.id,
        holder_user_id=1,
        requested_by_user_id=1,
        reason=RotationFillReason.COVER_REQUESTED,
        gap_start_utc=_utc(6, 0),
        gap_end_utc=_utc(7, 0),
        current_target_block_utc=_utc(6, 0),
        status=RotationFillStatus.ACTIVE,
        pinged_user_ids=(),
        next_ping_at=None,
        prompt_message_id=8601,
        created_at=_utc(6, 0),
        updated_at=_utc(6, 0),
    )
    uow = _make_uow(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        blocks=(b_head, b_future),
        sessions=(),
        checkins=(),
        fills=(holder_fill,),
    )
    uow.schedule.get_blocks.side_effect = [
        (b_future,),  # Phase 4b partial cover window read
        (replace(b_future, state=RotationBlockState.UNCONFIRMED),),  # Phase 8 exposed check-in scan
    ]

    res = await vacate_blocks_in_uow(
        uow=uow,
        server_id=100,
        locked_rotation=rot,
        spec=VacateBlocksSpec(
            reason=RotationBlockVacateReason.SLOT_UNASSIGNED,
            blocks_to_vacate=(b_head,),
            now_utc=_utc(6, 10),
            playtime_end_reason=RotationPlaytimeEndReason.UNASSIGNED,
            fill_reason=RotationFillReason.SLOT_UNASSIGNED,
            reschedule_future=False,
            open_imminent_fills=False,
        ),
    )
    assert res.opened_fills == ()
    uow.schedule.update_blocks_state.assert_awaited_once()
    revert_payload = uow.schedule.update_blocks_state.await_args.args[0]
    assert revert_payload.block_starts_utc == (_utc(6, 30),)
    assert revert_payload.new_state is RotationBlockState.UNCONFIRMED


async def test_vacate_partial_needs_cover_open_imminent_false_confirms_active_head():
    rot = _rotation()
    team = _team(rot.id)
    slot = _slot(rot.id, team.id)
    b_head = _block(rot.id, slot.id, 1, _utc(6, 0), state=RotationBlockState.NEEDS_COVER)
    b_tail = _block(rot.id, slot.id, 1, _utc(6, 30), state=RotationBlockState.NEEDS_COVER)
    holder_fill = RotationFillRequestRecord(
        id=uuid4(),
        rotation_id=rot.id,
        slot_id=slot.id,
        holder_user_id=1,
        requested_by_user_id=1,
        reason=RotationFillReason.COVER_REQUESTED,
        gap_start_utc=_utc(6, 0),
        gap_end_utc=_utc(7, 0),
        current_target_block_utc=_utc(6, 0),
        status=RotationFillStatus.ACTIVE,
        pinged_user_ids=(),
        next_ping_at=None,
        prompt_message_id=8602,
        created_at=_utc(6, 0),
        updated_at=_utc(6, 0),
    )
    uow = _make_uow(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        blocks=(b_head, b_tail),
        sessions=(),
        checkins=(),
        fills=(holder_fill,),
    )
    uow.schedule.get_blocks.side_effect = [
        (b_head,),  # Phase 4b partial cover window read
        (replace(b_head, state=RotationBlockState.CONFIRMED),),  # Phase 8 scan
    ]

    res = await vacate_blocks_in_uow(
        uow=uow,
        server_id=100,
        locked_rotation=rot,
        spec=VacateBlocksSpec(
            reason=RotationBlockVacateReason.SLOT_UNASSIGNED,
            blocks_to_vacate=(b_tail,),
            now_utc=_utc(6, 10),
            playtime_end_reason=RotationPlaytimeEndReason.UNASSIGNED,
            fill_reason=RotationFillReason.SLOT_UNASSIGNED,
            reschedule_future=False,
            open_imminent_fills=False,
        ),
    )
    assert res.opened_fills == ()
    uow.schedule.update_blocks_state.assert_awaited_once()
    revert_payload = uow.schedule.update_blocks_state.await_args.args[0]
    assert revert_payload.block_starts_utc == (_utc(6, 0),)
    assert revert_payload.new_state is RotationBlockState.CONFIRMED


async def test_vacate_excludes_vacated_user_from_imminent_fill_pings():
    rot = _rotation()
    team = _team(rot.id)
    slot = _slot(rot.id, team.id)
    # Alice vacates 6:00 at 6:16; 6:30 is OPEN so ping target resolves to 6:30.
    alice_block = _block(rot.id, slot.id, 1, _utc(6, 0), state=RotationBlockState.CONFIRMED)
    uow = _make_uow(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        blocks=(alice_block,),
        sessions=(),
        checkins=(),
        fills=(),
        members=(
            RotationMemberRecord(rotation_id=rot.id, user_id=1, joined_at=_utc(5, 0), sort_order=1),
            RotationMemberRecord(rotation_id=rot.id, user_id=2, joined_at=_utc(5, 0), sort_order=2),
        ),
    )
    uow.schedule.get_blocks.side_effect = [(), ()]
    loader = AsyncMock(
        return_value=LoadedSchedulingCandidates(
            candidates=(
                EngineCandidateSpec(
                    user_id=1, joined_at=_utc(5, 0), sort_order=1, available_blocks=frozenset({_utc(6, 30)})
                ),
                EngineCandidateSpec(
                    user_id=2, joined_at=_utc(5, 0), sort_order=2, available_blocks=frozenset({_utc(6, 30)})
                ),
            ),
            eligibility_by_user={
                1: MemberEligibilityResult(user_id=1),
                2: MemberEligibilityResult(user_id=2),
            },
            ineligible_user_ids=frozenset(),
            window_start_utc=_utc(6, 0),
            availability_end_utc=_utc(24, 30),
        )
    )

    res = await vacate_blocks_in_uow(
        uow=uow,
        server_id=100,
        locked_rotation=rot,
        spec=VacateBlocksSpec(
            reason=RotationBlockVacateReason.SHIFT_DROPPED,
            blocks_to_vacate=(alice_block,),
            now_utc=_utc(6, 16),
            opt_out_reason=RotationOptOutReason.SHIFT_DROPPED,
            playtime_end_reason=RotationPlaytimeEndReason.DROPPED,
            fill_reason=RotationFillReason.SHIFT_DROPPED,
            reschedule_future=False,
            open_imminent_fills=True,
        ),
        candidate_loader=loader,
    )
    assert len(res.opened_fills) == 1
    assert res.opened_fills[0].initial_ping_user_ids == (2,)


async def test_vacate_phase8_skips_already_pinged_checkins():
    rot = _rotation()
    team = _team(rot.id)
    slot = _slot(rot.id, team.id)
    vacated_later = _block(rot.id, slot.id, 1, _utc(8, 0), state=RotationBlockState.UNCONFIRMED)
    already_pinged_head = _block(rot.id, slot.id, 2, _utc(7, 0), state=RotationBlockState.UNCONFIRMED)
    unpinged_head = _block(rot.id, slot.id, 3, _utc(9, 0), state=RotationBlockState.UNCONFIRMED)
    bob_checkin = RotationCheckinRecord(
        id=uuid4(),
        rotation_id=rot.id,
        slot_id=slot.id,
        user_id=2,
        shift_start_utc=_utc(7, 0),
        shift_end_utc=_utc(7, 30),
        status=RotationCheckinStatus.PINGED,
        message_id=9111,
        pinged_at=_utc(6, 45),
        deadline_at=_utc(6, 55),
        resolved_at=None,
        created_at=_utc(6, 45),
        updated_at=_utc(6, 45),
    )
    uow = _make_uow(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        blocks=(vacated_later,),
        sessions=(),
        checkins=(bob_checkin,),
        fills=(),
    )
    uow.schedule.get_blocks.return_value = (already_pinged_head, unpinged_head)

    res = await vacate_blocks_in_uow(
        uow=uow,
        server_id=100,
        locked_rotation=rot,
        spec=VacateBlocksSpec(
            reason=RotationBlockVacateReason.SLOT_UNASSIGNED,
            blocks_to_vacate=(vacated_later,),
            now_utc=_utc(6, 50),
            reschedule_future=False,
            open_imminent_fills=False,
        ),
    )
    assert res.cancelled_checkin_ids == ()
    checkin_wakes = [
        eff
        for eff in res.effects
        if isinstance(eff, SchedulerWakeEffect) and eff.wake_kind is RotationWakeKind.CHECKIN_DUE
    ]
    assert checkin_wakes == [
        SchedulerWakeEffect(
            wake_kind=RotationWakeKind.CHECKIN_DUE,
            wake_at_utc=_utc(8, 45),
            rotation_id=rot.id,
        )
    ]


async def test_vacate_rolled_holder_fill_ignores_historical_needs_cover_blocks():
    rot = _rotation()
    team = _team(rot.id)
    slot = _slot(rot.id, team.id)
    # Cover started at 5:30; after rolling into 6:00, Alice leaves at 6:10 vacating [6:00, 7:00).
    b_past = _block(rot.id, slot.id, 1, _utc(5, 30), state=RotationBlockState.NEEDS_COVER)
    b_curr = _block(rot.id, slot.id, 1, _utc(6, 0), state=RotationBlockState.NEEDS_COVER)
    b_next = _block(rot.id, slot.id, 1, _utc(6, 30), state=RotationBlockState.NEEDS_COVER)
    holder_fill = RotationFillRequestRecord(
        id=uuid4(),
        rotation_id=rot.id,
        slot_id=slot.id,
        holder_user_id=1,
        requested_by_user_id=1,
        reason=RotationFillReason.COVER_REQUESTED,
        gap_start_utc=_utc(5, 30),
        gap_end_utc=_utc(7, 0),
        current_target_block_utc=_utc(6, 0),
        status=RotationFillStatus.ACTIVE,
        pinged_user_ids=(),
        next_ping_at=None,
        prompt_message_id=8603,
        created_at=_utc(5, 40),
        updated_at=_utc(6, 0),
    )
    uow = _make_uow(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        blocks=(b_past, b_curr, b_next),
        sessions=(),
        checkins=(),
        fills=(holder_fill,),
    )
    uow.schedule.get_blocks.return_value = ()

    res = await vacate_blocks_in_uow(
        uow=uow,
        server_id=100,
        locked_rotation=rot,
        spec=VacateBlocksSpec(
            reason=RotationBlockVacateReason.MEMBER_REMOVED,
            blocks_to_vacate=(b_curr, b_next),
            now_utc=_utc(6, 10),
            playtime_end_reason=RotationPlaytimeEndReason.MEMBER_REMOVED,
            fill_reason=RotationFillReason.MEMBER_REMOVED,
            reschedule_future=False,
            open_imminent_fills=False,
        ),
    )
    assert holder_fill.id in res.cancelled_fill_ids
    # Historical 5:30 block must never be read or reverted to UNCONFIRMED.
    uow.schedule.update_blocks_state.assert_not_awaited()
    assert res.opened_fills == ()


async def test_vacate_future_block_extending_imminent_open_gap_refreshes_sticky():
    rot = _rotation()
    team = _team(rot.id)
    slot = _slot(rot.id, team.id)
    # At 6:16, auto_start is 7:00. [6:00, 7:00) is OPEN; Bob vacates 7:00-7:30 with no replacement.
    future_block = _block(rot.id, slot.id, 2, _utc(7, 0), state=RotationBlockState.UNCONFIRMED)
    uow = _make_uow(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        blocks=(future_block,),
        sessions=(),
        checkins=(),
        fills=(),
    )
    uow.schedule.get_blocks.return_value = ()

    res = await vacate_blocks_in_uow(
        uow=uow,
        server_id=100,
        locked_rotation=rot,
        spec=VacateBlocksSpec(
            reason=RotationBlockVacateReason.SLOT_UNASSIGNED,
            blocks_to_vacate=(future_block,),
            now_utc=_utc(6, 16),
            reschedule_future=False,
            open_imminent_fills=True,
            fill_reason=RotationFillReason.SLOT_UNASSIGNED,
        ),
    )
    assert StickyBoardEffect(server_id=100, channel_id=200, rotation_id=rot.id) in res.effects


async def test_vacate_partial_needs_cover_under_15m_remaining_creates_fill_without_pings():
    rot = _rotation()
    team = _team(rot.id)
    slot = _slot(rot.id, team.id)
    b_head = _block(rot.id, slot.id, 1, _utc(6, 0), state=RotationBlockState.NEEDS_COVER)
    b_tail = _block(rot.id, slot.id, 1, _utc(6, 30), state=RotationBlockState.NEEDS_COVER)
    holder_fill = RotationFillRequestRecord(
        id=uuid4(),
        rotation_id=rot.id,
        slot_id=slot.id,
        holder_user_id=1,
        requested_by_user_id=1,
        reason=RotationFillReason.COVER_REQUESTED,
        gap_start_utc=_utc(6, 0),
        gap_end_utc=_utc(7, 0),
        current_target_block_utc=_utc(6, 0),
        status=RotationFillStatus.ACTIVE,
        pinged_user_ids=(2,),
        next_ping_at=_utc(6, 25),
        prompt_message_id=8604,
        created_at=_utc(6, 0),
        updated_at=_utc(6, 0),
    )
    uow = _make_uow(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        blocks=(b_head, b_tail),
        sessions=(),
        checkins=(),
        fills=(holder_fill,),
    )
    uow.schedule.get_blocks.side_effect = [
        (b_head,),  # Phase 6 partial cover window read
        (b_head,),  # Phase 8 open imminent fills read (b_tail is now open)
        (b_head,),  # Phase 9 scan
    ]

    # At 6:20, remaining active head [6:00, 6:30) has only 10m left so target_block is None.
    res = await vacate_blocks_in_uow(
        uow=uow,
        server_id=100,
        locked_rotation=rot,
        spec=VacateBlocksSpec(
            reason=RotationBlockVacateReason.SLOT_UNASSIGNED,
            blocks_to_vacate=(b_tail,),
            now_utc=_utc(6, 20),
            playtime_end_reason=RotationPlaytimeEndReason.UNASSIGNED,
            fill_reason=RotationFillReason.SLOT_UNASSIGNED,
            reschedule_future=False,
            open_imminent_fills=True,
        ),
    )
    shrunken = next(item for item in res.opened_fills if item.fill_request.holder_user_id == 1)
    assert shrunken.initial_ping_user_ids == ()
    assert shrunken.fill_request.next_ping_at is None
    assert shrunken.fill_request.pinged_user_ids == ()


async def test_vacate_records_opt_outs_before_ranking_partial_holder_fill():
    rot = _rotation()
    team = _team(rot.id)
    slot = _slot(rot.id, team.id)
    b_head = _block(rot.id, slot.id, 1, _utc(6, 0), state=RotationBlockState.NEEDS_COVER)
    b_tail = _block(rot.id, slot.id, 1, _utc(6, 30), state=RotationBlockState.NEEDS_COVER)
    holder_fill = RotationFillRequestRecord(
        id=uuid4(),
        rotation_id=rot.id,
        slot_id=slot.id,
        holder_user_id=1,
        requested_by_user_id=1,
        reason=RotationFillReason.COVER_REQUESTED,
        gap_start_utc=_utc(6, 0),
        gap_end_utc=_utc(7, 0),
        current_target_block_utc=_utc(6, 0),
        status=RotationFillStatus.ACTIVE,
        pinged_user_ids=(),
        next_ping_at=None,
        prompt_message_id=8605,
        created_at=_utc(6, 0),
        updated_at=_utc(6, 0),
    )
    call_order: list[str] = []
    uow = _make_uow(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        blocks=(b_head, b_tail),
        sessions=(),
        checkins=(),
        fills=(holder_fill,),
        members=(RotationMemberRecord(rotation_id=rot.id, user_id=2, joined_at=_utc(5, 0), sort_order=2),),
    )

    async def _record_opt_outs(payload):
        call_order.append("opt_out")
        return len(payload.opt_outs)

    orig_snapshot = uow.schedule.get_scheduling_snapshot.return_value

    async def _snapshot(payload):
        call_order.append("snapshot")
        return orig_snapshot

    uow.schedule.record_opt_outs.side_effect = _record_opt_outs
    uow.schedule.get_scheduling_snapshot.side_effect = _snapshot
    uow.schedule.get_blocks.side_effect = [(b_head,), (b_head,)]
    loader = AsyncMock(
        return_value=LoadedSchedulingCandidates(
            candidates=(
                EngineCandidateSpec(
                    user_id=2, joined_at=_utc(5, 0), sort_order=2, available_blocks=frozenset({_utc(6, 0)})
                ),
            ),
            eligibility_by_user={2: MemberEligibilityResult(user_id=2)},
            ineligible_user_ids=frozenset(),
            window_start_utc=_utc(6, 0),
            availability_end_utc=_utc(24, 0),
        )
    )

    await vacate_blocks_in_uow(
        uow=uow,
        server_id=100,
        locked_rotation=rot,
        spec=VacateBlocksSpec(
            reason=RotationBlockVacateReason.SLOT_UNASSIGNED,
            blocks_to_vacate=(b_tail,),
            now_utc=_utc(6, 10),
            opt_out_reason=RotationOptOutReason.SLOT_UNASSIGNED,
            playtime_end_reason=RotationPlaytimeEndReason.UNASSIGNED,
            fill_reason=RotationFillReason.SLOT_UNASSIGNED,
            reschedule_future=False,
            open_imminent_fills=True,
        ),
        candidate_loader=loader,
    )
    assert call_order == ["opt_out", "snapshot"]


async def test_vacate_detached_imminent_needs_cover_stays_confirmed_and_emits_playtime_wake():
    rot = _rotation()
    team = _team(rot.id)
    slot = _slot(rot.id, team.id)
    b_head = _block(rot.id, slot.id, 1, _utc(6, 0), state=RotationBlockState.NEEDS_COVER)
    b_imminent = _block(rot.id, slot.id, 1, _utc(6, 30), state=RotationBlockState.NEEDS_COVER)
    b_future = _block(rot.id, slot.id, 1, _utc(7, 0), state=RotationBlockState.NEEDS_COVER)
    holder_fill = RotationFillRequestRecord(
        id=uuid4(),
        rotation_id=rot.id,
        slot_id=slot.id,
        holder_user_id=1,
        requested_by_user_id=1,
        reason=RotationFillReason.COVER_REQUESTED,
        gap_start_utc=_utc(6, 0),
        gap_end_utc=_utc(7, 30),
        current_target_block_utc=_utc(6, 0),
        status=RotationFillStatus.ACTIVE,
        pinged_user_ids=(),
        next_ping_at=None,
        prompt_message_id=8605,
        created_at=_utc(6, 0),
        updated_at=_utc(6, 0),
    )
    uow = _make_uow(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        blocks=(b_head, b_imminent, b_future),
        sessions=(),
        checkins=(),
        fills=(holder_fill,),
    )
    uow.schedule.get_blocks.side_effect = [
        (b_imminent, b_future),
        (
            replace(b_imminent, state=RotationBlockState.CONFIRMED),
            replace(b_future, state=RotationBlockState.UNCONFIRMED),
        ),
    ]

    # At 6:27, auto_start is 7:00: detached 6:30 stays CONFIRMED with PLAYTIME_BOUNDARY wake,
    # while detached 7:00 reverts to UNCONFIRMED for a normal check-in.
    res = await vacate_blocks_in_uow(
        uow=uow,
        server_id=100,
        locked_rotation=rot,
        spec=VacateBlocksSpec(
            reason=RotationBlockVacateReason.SLOT_UNASSIGNED,
            blocks_to_vacate=(b_head,),
            now_utc=_utc(6, 27),
            playtime_end_reason=RotationPlaytimeEndReason.UNASSIGNED,
            fill_reason=RotationFillReason.SLOT_UNASSIGNED,
            reschedule_future=False,
            open_imminent_fills=False,
        ),
    )
    state_calls = [call.args[0] for call in uow.schedule.update_blocks_state.await_args_list]
    assert [(c.block_starts_utc, c.new_state) for c in state_calls] == [
        ((_utc(6, 30),), RotationBlockState.CONFIRMED),
        ((_utc(7, 0),), RotationBlockState.UNCONFIRMED),
    ]
    assert SchedulerWakeEffect(RotationWakeKind.PLAYTIME_BOUNDARY, _utc(6, 30), rot.id) in res.effects


async def test_vacate_spec_freezes_blocks_and_rejects_historical_blocks():
    rot = _rotation()
    team = _team(rot.id)
    slot = _slot(rot.id, team.id)
    past_block = _block(rot.id, slot.id, 1, _utc(5, 30), state=RotationBlockState.CONFIRMED)
    mutable_list = [past_block]
    spec = VacateBlocksSpec(
        reason=RotationBlockVacateReason.SLOT_UNASSIGNED,
        blocks_to_vacate=mutable_list,  # type: ignore[arg-type]
        now_utc=_utc(6, 10),
        playtime_end_reason=RotationPlaytimeEndReason.UNASSIGNED,
        fill_reason=RotationFillReason.SLOT_UNASSIGNED,
        open_imminent_fills=False,
    )
    mutable_list.clear()
    assert isinstance(spec.blocks_to_vacate, tuple)
    assert spec.blocks_to_vacate == (past_block,)

    uow = _make_uow(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        blocks=(past_block,),
        sessions=(),
        checkins=(),
        fills=(),
    )
    with pytest.raises(ValueError, match="historical blocks"):
        await vacate_blocks_in_uow(
            uow=uow,
            server_id=100,
            locked_rotation=rot,
            spec=spec,
        )
    uow.schedule.delete_blocks.assert_not_awaited()


async def test_vacate_shortening_active_confirmed_stint_emits_playtime_boundary_wake():
    rot = _rotation()
    team = _team(rot.id)
    slot = _slot(rot.id, team.id)
    b_head = _block(rot.id, slot.id, 1, _utc(6, 0), state=RotationBlockState.CONFIRMED)
    b_mid = _block(rot.id, slot.id, 1, _utc(6, 30), state=RotationBlockState.CONFIRMED)
    b_tail = _block(rot.id, slot.id, 1, _utc(7, 0), state=RotationBlockState.CONFIRMED)
    uow = _make_uow(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        blocks=(b_head, b_mid, b_tail),
        sessions=(),
        checkins=(),
        fills=(),
    )
    uow.schedule.get_blocks.return_value = (b_head, b_tail)

    # Vacating 6:30-7:00 out of an unbroken 6:00-7:30 CONFIRMED stint with no refill must
    # wake at 6:30 so the active session closes on time before reopening at 7:00.
    res = await vacate_blocks_in_uow(
        uow=uow,
        server_id=100,
        locked_rotation=rot,
        spec=VacateBlocksSpec(
            reason=RotationBlockVacateReason.SLOT_UNASSIGNED,
            blocks_to_vacate=(b_mid,),
            now_utc=_utc(6, 10),
            playtime_end_reason=RotationPlaytimeEndReason.UNASSIGNED,
            fill_reason=RotationFillReason.SLOT_UNASSIGNED,
            reschedule_future=False,
            open_imminent_fills=False,
        ),
    )
    assert SchedulerWakeEffect(RotationWakeKind.PLAYTIME_BOUNDARY, _utc(6, 30), rot.id) in res.effects


async def test_vacate_short_imminent_head_emits_playtime_wake_for_confirmed_tail_and_flags_open_gaps():
    rot = _rotation()
    team = _team(rot.id)
    slot = _slot(rot.id, team.id)
    b_head = _block(rot.id, slot.id, 1, _utc(6, 0), state=RotationBlockState.CONFIRMED)
    b_tail = _block(rot.id, slot.id, 1, _utc(6, 30), state=RotationBlockState.CONFIRMED)
    session = RotationPlaytimeSessionRecord(
        id=uuid4(),
        rotation_id=rot.id,
        server_id=100,
        slot_id=slot.id,
        user_id=1,
        started_at=_utc(6, 0),
        ended_at=None,
        end_reason=None,
        created_at=_utc(6, 0),
    )
    uow = _make_uow(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        blocks=(b_head, b_tail),
        sessions=(session,),
        checkins=(),
        fills=(),
    )
    uow.schedule.get_blocks.return_value = (b_tail,)

    # At 6:20, <15m remains in 6:00-6:30 so no fill request (and no FILL_EXPIRE wake) is opened.
    # Phase 9 must still wake at 6:30 to start the remaining CONFIRMED tail's session.
    res = await vacate_blocks_in_uow(
        uow=uow,
        server_id=100,
        locked_rotation=rot,
        spec=VacateBlocksSpec(
            reason=RotationBlockVacateReason.SLOT_UNASSIGNED,
            blocks_to_vacate=(b_head,),
            now_utc=_utc(6, 20),
            playtime_end_reason=RotationPlaytimeEndReason.UNASSIGNED,
            fill_reason=RotationFillReason.SLOT_UNASSIGNED,
            reschedule_future=False,
            open_imminent_fills=True,
        ),
    )
    assert res.opened_fills == ()
    assert res.has_imminent_open_gaps is True
    assert SchedulerWakeEffect(RotationWakeKind.PLAYTIME_BOUNDARY, _utc(6, 30), rot.id) in res.effects

    # With open_imminent_fills=False, has_imminent_open_gaps still reports True when imminent blocks were vacated.
    uow_no_fill = _make_uow(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        blocks=(b_head, b_tail),
        sessions=(session,),
        checkins=(),
        fills=(),
    )
    uow_no_fill.schedule.get_blocks.return_value = (b_tail,)
    res_no_fill = await vacate_blocks_in_uow(
        uow=uow_no_fill,
        server_id=100,
        locked_rotation=rot,
        spec=VacateBlocksSpec(
            reason=RotationBlockVacateReason.SLOT_UNASSIGNED,
            blocks_to_vacate=(b_head,),
            now_utc=_utc(6, 20),
            playtime_end_reason=RotationPlaytimeEndReason.UNASSIGNED,
            fill_reason=RotationFillReason.SLOT_UNASSIGNED,
            reschedule_future=False,
            open_imminent_fills=False,
        ),
    )
    assert res_no_fill.has_imminent_open_gaps is True
    assert SchedulerWakeEffect(RotationWakeKind.PLAYTIME_BOUNDARY, _utc(6, 30), rot.id) in res_no_fill.effects
