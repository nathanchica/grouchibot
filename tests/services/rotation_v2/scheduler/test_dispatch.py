"""Unit tests for `services.rotation_v2.scheduler.dispatch`."""

from dataclasses import replace
from datetime import datetime
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from data.rotation_v2.constants import (
    RotationBlockSource,
    RotationBlockState,
    RotationCheckinStatus,
    RotationFillReason,
    RotationPlaytimeEndReason,
    RotationStatus,
    RotationWakeKind,
)
from data.rotation_v2.types import NextWakeDescriptor, RotationPlaytimeSessionRecord
from services.rotation_v2.checkins import ExpireDueCheckinsResult, OpenedCheckin, ProcessDueCheckinsResult
from services.rotation_v2.effects import EffectDispatchFailure, EffectDispatchResult, StickyBoardEffect
from services.rotation_v2.eligibility import ServerMembershipSnapshot
from services.rotation_v2.fill_lifecycle import (
    AdvancedFillPing,
    AdvanceFillPingsResult,
    ExpireFillsResult,
    RolloverFillsResult,
)
from services.rotation_v2.fills import OpenedFillRequest
from services.rotation_v2.playtime import PlaytimeBoundaryResult
from services.rotation_v2.scheduler import dispatch as dispatch_mod
from services.rotation_v2.scheduler.dispatch import (
    dispatch_due_wake,
    load_next_rotation_wake,
    reconcile_server_playtime_boundaries,
)
from services.rotation_v2.scheduler.types import RotationWakeDispatchResult
from services.rotation_v2.scheduling import ScheduleFillResult
from services.rotation_v2.vacate import VacateBlocksResult
from tests.services.rotation_v2.shift_fakes import (
    build_shift_uow_factory,
    make_block,
    make_checkin,
    make_fill,
    make_rotation,
    make_slot,
    make_team,
    utc_at,
)


def _session(
    rotation_id: UUID,
    slot_id: UUID,
    user_id: int,
    started_at: datetime,
    *,
    server_id: int = 100,
) -> RotationPlaytimeSessionRecord:
    return RotationPlaytimeSessionRecord(
        id=uuid4(),
        rotation_id=rotation_id,
        server_id=server_id,
        slot_id=slot_id,
        user_id=user_id,
        started_at=started_at,
        ended_at=None,
        end_reason=None,
        created_at=started_at,
    )


async def test_load_next_rotation_wake_delegates_to_uow():
    rot = make_rotation()
    expected = NextWakeDescriptor(
        wake_kind=RotationWakeKind.FILL_EXPIRE,
        wake_at_utc=utc_at(7, 0),
        rotation_id=rot.id,
        target_id=uuid4(),
    )
    uow_factory, _ = build_shift_uow_factory(rotation=rot, next_wake=expected)
    loaded = await load_next_rotation_wake(as_of_utc=utc_at(6, 55), uow_factory=uow_factory)
    assert loaded == expected


async def test_playtime_boundary_two_pass_cross_rotation_handoff():
    # Ensure Rotation A has the strictly lower UUID so single-rotation dispatch would starve it.
    id_a, id_b = sorted((uuid4(), uuid4()))
    rot_a = replace(make_rotation(channel_id=201, alias="rota"), id=id_a)
    rot_b = replace(make_rotation(channel_id=202, alias="rotb"), id=id_b)
    team_a = make_team(rot_a.id)
    team_b = make_team(rot_b.id)
    slot_a = make_slot(rot_a.id, team_a.id)
    slot_b = make_slot(rot_b.id, team_b.id)

    # User 1 finishes on B at 07:00 and immediately starts on A at 07:00.
    blocks = [
        make_block(rot_b.id, slot_b.id, 1, utc_at(6, 0), state=RotationBlockState.CONFIRMED),
        make_block(rot_b.id, slot_b.id, 1, utc_at(6, 30), state=RotationBlockState.CONFIRMED),
        make_block(rot_a.id, slot_a.id, 1, utc_at(7, 0), state=RotationBlockState.CONFIRMED),
    ]
    sess_b = _session(rot_b.id, slot_b.id, 1, utc_at(6, 0))
    uow_factory, state = build_shift_uow_factory(
        rotation=rot_a,
        other_rotations=(rot_b,),
        teams=(team_a,),
        other_teams=(team_b,),
        slots=(slot_a,),
        other_slots=(slot_b,),
        blocks=blocks,
        sessions=[sess_b],
    )

    wake = NextWakeDescriptor(
        wake_kind=RotationWakeKind.PLAYTIME_BOUNDARY,
        wake_at_utc=utc_at(7, 0),
        rotation_id=rot_a.id,
    )
    result = await dispatch_due_wake(wake=wake, now_utc=utc_at(7, 0), uow_factory=uow_factory)

    assert result.server_id == 100
    assert result.rotation_ids == (rot_a.id, rot_b.id)
    assert result.failed_rotation_ids == ()
    assert result.unresolved_playtime_conflict_rotation_ids == ()
    assert result.has_failures is False
    assert result.has_changes is True
    # Pass 1 deferred A, Pass 1 closed B, Pass 2 opened A (all 3 results preserved).
    assert len(result.playtime_results) == 3
    assert result.playtime_results[0].deferred_user_conflict_slot_ids == (slot_a.id,)
    assert len(result.playtime_results[1].closed_sessions) == 1
    assert len(result.playtime_results[2].started_sessions) == 1

    closed_b = state["sessions"][sess_b.id]
    assert closed_b.ended_at == utc_at(7, 0)
    assert closed_b.end_reason is RotationPlaytimeEndReason.SHIFT_ENDED
    active_sessions = [s for s in state["sessions"].values() if s.ended_at is None]
    assert len(active_sessions) == 1
    assert active_sessions[0].rotation_id == rot_a.id
    assert active_sessions[0].slot_id == slot_a.id
    assert active_sessions[0].user_id == 1


async def test_playtime_boundary_three_rotation_chain_handoff():
    id_a, id_b, id_c = sorted((uuid4(), uuid4(), uuid4()))
    rot_a = replace(make_rotation(channel_id=201, alias="rota"), id=id_a)
    rot_b = replace(make_rotation(channel_id=202, alias="rotb"), id=id_b)
    rot_c = replace(make_rotation(channel_id=203, alias="rotc"), id=id_c)
    team_a, team_b, team_c = make_team(rot_a.id), make_team(rot_b.id), make_team(rot_c.id)
    slot_a = make_slot(rot_a.id, team_a.id)
    slot_b = make_slot(rot_b.id, team_b.id)
    slot_c = make_slot(rot_c.id, team_c.id)

    # User 1: B -> A, User 2: C -> B. Both handoffs complete inside Pass 2.
    blocks = [
        make_block(rot_b.id, slot_b.id, 1, utc_at(6, 30), state=RotationBlockState.CONFIRMED),
        make_block(rot_a.id, slot_a.id, 1, utc_at(7, 0), state=RotationBlockState.CONFIRMED),
        make_block(rot_c.id, slot_c.id, 2, utc_at(6, 30), state=RotationBlockState.CONFIRMED),
        make_block(rot_b.id, slot_b.id, 2, utc_at(7, 0), state=RotationBlockState.CONFIRMED),
    ]
    sess_1 = _session(rot_b.id, slot_b.id, 1, utc_at(6, 30))
    sess_2 = _session(rot_c.id, slot_c.id, 2, utc_at(6, 30))
    uow_factory, state = build_shift_uow_factory(
        rotation=rot_a,
        other_rotations=(rot_b, rot_c),
        teams=(team_a,),
        other_teams=(team_b, team_c),
        slots=(slot_a,),
        other_slots=(slot_b, slot_c),
        blocks=blocks,
        sessions=[sess_1, sess_2],
    )

    _, failed, unresolved = await reconcile_server_playtime_boundaries(
        server_id=100,
        running_rotation_ids=(rot_a.id, rot_b.id, rot_c.id),
        now_utc=utc_at(7, 0),
        uow_factory=uow_factory,
    )
    assert failed == ()
    assert unresolved == ()
    active_by_user = {s.user_id: s.rotation_id for s in state["sessions"].values() if s.ended_at is None}
    assert active_by_user == {1: rot_a.id, 2: rot_b.id}


async def test_playtime_boundary_isolates_per_rotation_failure(monkeypatch: pytest.MonkeyPatch):
    rot_a = make_rotation(channel_id=201, alias="rota")
    rot_b = make_rotation(channel_id=202, alias="rotb")
    closed_sess = _session(rot_b.id, uuid4(), 1, utc_at(6, 0))
    res_b = PlaytimeBoundaryResult(rotation=rot_b, closed_sessions=(closed_sess,))

    async def _fake_reconcile(**kwargs: object) -> PlaytimeBoundaryResult:
        if kwargs["rotation_id"] == rot_a.id:
            raise RuntimeError("boom on A")
        return res_b

    monkeypatch.setattr(dispatch_mod, "reconcile_playtime_boundaries", AsyncMock(side_effect=_fake_reconcile))
    results, failed, unresolved = await reconcile_server_playtime_boundaries(
        server_id=100,
        running_rotation_ids=(rot_a.id, rot_b.id),
        now_utc=utc_at(7, 0),
    )
    assert results == (res_b,)
    assert failed == (rot_a.id,)
    assert unresolved == ()


async def test_playtime_boundary_reports_unresolved_conflicts_when_no_session_closed_or_still_deferred(
    monkeypatch: pytest.MonkeyPatch,
):
    rot_a = make_rotation(channel_id=201, alias="rota")
    rot_b = make_rotation(channel_id=202, alias="rotb")
    slot_a = uuid4()

    # Case 1: deferred with no sibling closing any session -> skip Pass 2, mark unresolved.
    deferred_res = PlaytimeBoundaryResult(rotation=rot_a, deferred_user_conflict_slot_ids=(slot_a,))
    mock_1 = AsyncMock(return_value=deferred_res)
    monkeypatch.setattr(dispatch_mod, "reconcile_playtime_boundaries", mock_1)
    _, failed, unresolved = await reconcile_server_playtime_boundaries(
        server_id=100,
        running_rotation_ids=(rot_a.id,),
        now_utc=utc_at(7, 0),
    )
    assert failed == ()
    assert unresolved == (rot_a.id,)
    assert mock_1.await_count == 1

    # Case 2: sibling closed a session, but Pass 2 is still deferred -> still mark unresolved.
    closed_b = _session(rot_b.id, uuid4(), 2, utc_at(6, 0))
    closed_res_b = PlaytimeBoundaryResult(rotation=rot_b, closed_sessions=(closed_b,))
    mock_2 = AsyncMock(side_effect=[deferred_res, closed_res_b, deferred_res])
    monkeypatch.setattr(dispatch_mod, "reconcile_playtime_boundaries", mock_2)
    results, failed, unresolved = await reconcile_server_playtime_boundaries(
        server_id=100,
        running_rotation_ids=(rot_a.id, rot_b.id),
        now_utc=utc_at(7, 0),
    )
    assert failed == ()
    assert unresolved == (rot_a.id,)
    assert len(results) == 3
    assert mock_2.await_count == 3


async def test_playtime_boundary_without_rotation_id_groups_across_servers(monkeypatch: pytest.MonkeyPatch):
    rot_s1 = make_rotation(server_id=100, channel_id=201, alias="s1")
    rot_s2 = make_rotation(server_id=200, channel_id=202, alias="s2")
    uow_factory, _ = build_shift_uow_factory(rotation=rot_s1, other_rotations=(rot_s2,))
    seen_calls: list[tuple[int, tuple[UUID, ...]]] = []

    async def _fake_server(
        **kwargs: object,
    ) -> tuple[tuple[PlaytimeBoundaryResult, ...], tuple[UUID, ...], tuple[UUID, ...]]:
        server_id = int(kwargs["server_id"])  # type: ignore[arg-type]
        ids = tuple(kwargs["running_rotation_ids"])  # type: ignore[arg-type]
        seen_calls.append((server_id, ids))
        rot = rot_s1 if server_id == 100 else rot_s2
        return (
            (PlaytimeBoundaryResult(rotation=rot, resolved_checkin_message_ids=(500 if server_id == 100 else 600,)),),
            (),
            (),
        )

    monkeypatch.setattr(dispatch_mod, "reconcile_server_playtime_boundaries", AsyncMock(side_effect=_fake_server))
    wake = NextWakeDescriptor(
        wake_kind=RotationWakeKind.PLAYTIME_BOUNDARY,
        wake_at_utc=utc_at(7, 0),
        rotation_id=None,
    )
    result = await dispatch_due_wake(wake=wake, now_utc=utc_at(7, 0), uow_factory=uow_factory)
    assert seen_calls == [(100, (rot_s1.id,)), (200, (rot_s2.id,))]
    assert result.server_id is None
    assert result.rotation_ids == (rot_s1.id, rot_s2.id)
    assert result.resolved_checkin_message_ids == (500, 600)
    assert result.has_discord_actions is True


async def test_dispatch_remaining_six_wake_kinds_and_stopped_noop(monkeypatch: pytest.MonkeyPatch):
    rot = make_rotation()
    team = make_team(rot.id)
    slot = make_slot(rot.id, team.id)
    uow_factory, _ = build_shift_uow_factory(rotation=rot, teams=(team,), slots=(slot,))

    # 1. FILL_EXPIRE
    fill_expire_res = ExpireFillsResult(
        rotation=rot,
        expired_fills=(make_fill(rot.id, slot.id, gap_start_utc=utc_at(6, 0), gap_end_utc=utc_at(7, 0)),),
        expired_fill_message_ids=(111,),
    )
    monkeypatch.setattr(dispatch_mod, "expire_due_fills_for_rotation", AsyncMock(return_value=fill_expire_res))
    res = await dispatch_due_wake(
        wake=NextWakeDescriptor(RotationWakeKind.FILL_EXPIRE, utc_at(7, 0), rot.id),
        now_utc=utc_at(7, 0),
        uow_factory=uow_factory,
    )
    assert res.expired_fill_message_ids == (111,)
    assert res.has_changes is True
    assert res.has_discord_actions is True

    # 2. CHECKIN_DEADLINE
    opened_fill = OpenedFillRequest(
        fill_request=make_fill(
            rot.id,
            slot.id,
            gap_start_utc=utc_at(7, 0),
            gap_end_utc=utc_at(7, 30),
            reason=RotationFillReason.CHECKIN_EXPIRED,
        ),
        slot=slot,
        team_name=team.name,
        initial_ping_user_ids=(20,),
        remaining_candidate_count=0,
        has_more_candidates=False,
    )
    vacate = VacateBlocksResult(
        rotation=rot,
        opened_fills=(opened_fill,),
        cancelled_checkin_message_ids=(222,),
        cancelled_fill_message_ids=(333,),
    )
    checkin_expire_res = ExpireDueCheckinsResult(
        rotation=rot,
        expired_checkins=(
            make_checkin(
                rot.id,
                slot.id,
                10,
                shift_start_utc=utc_at(7, 0),
                shift_end_utc=utc_at(8, 0),
                pinged_at=utc_at(6, 45),
                deadline_at=utc_at(6, 55),
                status=RotationCheckinStatus.EXPIRED,
            ),
        ),
        expired_checkin_message_ids=(444,),
        vacate_result=vacate,
    )
    monkeypatch.setattr(dispatch_mod, "expire_due_checkins_for_rotation", AsyncMock(return_value=checkin_expire_res))
    res = await dispatch_due_wake(
        wake=NextWakeDescriptor(RotationWakeKind.CHECKIN_DEADLINE, utc_at(6, 55), rot.id),
        now_utc=utc_at(6, 55),
        uow_factory=uow_factory,
    )
    assert res.expired_checkin_message_ids == (444,)
    assert res.opened_fills == (opened_fill,)
    assert res.cancelled_checkin_message_ids == (222,)
    assert res.cancelled_fill_message_ids == (333,)

    # 3. FILL_BLOCK_ROLLOVER
    ping = AdvancedFillPing(
        fill_request=make_fill(rot.id, slot.id, gap_start_utc=utc_at(6, 0), gap_end_utc=utc_at(8, 0)),
        slot=slot,
        team_name=team.name,
        ping_user_ids=(21,),
        previous_prompt_message_id=555,
        remaining_candidate_count=0,
        has_more_candidates=False,
    )
    rollover_res = RolloverFillsResult(rotation=rot, rolled_pings=(ping,))
    monkeypatch.setattr(dispatch_mod, "rollover_due_fills_for_rotation", AsyncMock(return_value=rollover_res))
    res = await dispatch_due_wake(
        wake=NextWakeDescriptor(RotationWakeKind.FILL_BLOCK_ROLLOVER, utc_at(6, 30), rot.id),
        now_utc=utc_at(6, 30),
        uow_factory=uow_factory,
    )
    assert res.advanced_fill_pings == (ping,)
    assert res.has_changes is True

    # 4. FILL_PING_DUE
    ping_res = AdvanceFillPingsResult(rotation=rot, advanced_pings=(ping,))
    monkeypatch.setattr(dispatch_mod, "advance_due_fill_pings_for_rotation", AsyncMock(return_value=ping_res))
    res = await dispatch_due_wake(
        wake=NextWakeDescriptor(RotationWakeKind.FILL_PING_DUE, utc_at(6, 35), rot.id),
        now_utc=utc_at(6, 35),
        uow_factory=uow_factory,
    )
    assert res.advanced_fill_pings == (ping,)

    # 5. CHECKIN_DUE (deduplicates cancelled checkin message IDs across stale + orphan vacate)
    opened_chk = OpenedCheckin(
        checkin=make_checkin(
            rot.id,
            slot.id,
            10,
            shift_start_utc=utc_at(7, 0),
            shift_end_utc=utc_at(8, 0),
            pinged_at=utc_at(6, 45),
            deadline_at=utc_at(6, 55),
        ),
        slot=slot,
        team_name=team.name,
    )
    orphan_vacate = VacateBlocksResult(
        rotation=rot,
        opened_fills=(opened_fill,),
        cancelled_checkin_message_ids=(222, 666),
        cancelled_fill_message_ids=(777,),
    )
    checkin_proc_res = ProcessDueCheckinsResult(
        rotation=rot,
        opened_checkins=(opened_chk,),
        cancelled_stale_checkin_message_ids=(222, 888),
        orphan_vacate_result=orphan_vacate,
    )
    monkeypatch.setattr(dispatch_mod, "process_due_checkins_for_rotation", AsyncMock(return_value=checkin_proc_res))
    res = await dispatch_due_wake(
        wake=NextWakeDescriptor(RotationWakeKind.CHECKIN_DUE, utc_at(6, 45), rot.id),
        now_utc=utc_at(6, 45),
        uow_factory=uow_factory,
    )
    assert res.opened_checkins == (opened_chk,)
    assert res.opened_fills == (opened_fill,)
    assert res.cancelled_checkin_message_ids == (222, 888, 666)
    assert res.cancelled_fill_message_ids == (777,)

    # 6. HORIZON_REPLENISH
    horizon_res = ScheduleFillResult(
        rotation=rot,
        written_blocks=(make_block(rot.id, slot.id, 10, utc_at(24, 0), source=RotationBlockSource.AUTO),),
        open_blocks=(),
        horizon_end_utc=utc_at(30, 0),
        horizon_extended=True,
    )
    monkeypatch.setattr(dispatch_mod, "replenish_rotation_horizon", AsyncMock(return_value=horizon_res))
    res = await dispatch_due_wake(
        wake=NextWakeDescriptor(RotationWakeKind.HORIZON_REPLENISH, utc_at(12, 0), rot.id),
        now_utc=utc_at(12, 0),
        uow_factory=uow_factory,
    )
    assert res.horizon_replenish_result == horizon_res
    assert res.has_changes is True
    assert res.has_discord_actions is False

    # Stopped rotation returns no-op without calling underlying services.
    stopped = make_rotation(status=RotationStatus.STOPPED)
    stopped_uow, _ = build_shift_uow_factory(rotation=stopped)
    res_stopped = await dispatch_due_wake(
        wake=NextWakeDescriptor(RotationWakeKind.FILL_EXPIRE, utc_at(7, 0), stopped.id),
        now_utc=utc_at(7, 0),
        uow_factory=stopped_uow,
    )
    assert res_stopped.rotation_ids == ()
    assert res_stopped.has_changes is False


async def test_dispatch_fails_closed_when_membership_provider_returns_none(monkeypatch: pytest.MonkeyPatch):
    rot = make_rotation()
    uow_factory, _ = build_shift_uow_factory(rotation=rot)
    captured_memberships: list[ServerMembershipSnapshot | None] = []

    async def _fake_replenish(**kwargs: object) -> None:
        captured_memberships.append(kwargs["membership"])  # type: ignore[arg-type]
        return None

    monkeypatch.setattr(dispatch_mod, "replenish_rotation_horizon", AsyncMock(side_effect=_fake_replenish))
    wake = NextWakeDescriptor(RotationWakeKind.HORIZON_REPLENISH, utc_at(12, 0), rot.id)

    # Provider returning None -> empty incomplete snapshot (fails closed for servers with blocked roles).
    await dispatch_due_wake(
        wake=wake,
        now_utc=utc_at(12, 0),
        membership_provider=lambda _sid: None,
        uow_factory=uow_factory,
    )
    # Provider omitted -> None passed through unchanged.
    await dispatch_due_wake(
        wake=wake,
        now_utc=utc_at(12, 0),
        membership_provider=None,
        uow_factory=uow_factory,
    )

    assert captured_memberships[0] == ServerMembershipSnapshot(server_id=100, is_complete=False)
    assert captured_memberships[1] is None


def test_wake_dispatch_result_aggregates_nested_effect_failures():
    rot = make_rotation()
    wake = NextWakeDescriptor(RotationWakeKind.PLAYTIME_BOUNDARY, utc_at(7, 0), rot.id)
    ok_result = EffectDispatchResult(dispatched_sticky_effects=1)
    assert (
        RotationWakeDispatchResult(
            wake=wake,
            dispatched_at_utc=utc_at(7, 0),
            playtime_results=(PlaytimeBoundaryResult(rotation=rot, effect_result=None),),
            checkin_process_result=ProcessDueCheckinsResult(rotation=rot, effect_result=ok_result),
            checkin_expire_result=ExpireDueCheckinsResult(rotation=rot, effect_result=None),
            fill_ping_result=AdvanceFillPingsResult(rotation=rot, effect_result=ok_result),
            fill_rollover_result=RolloverFillsResult(rotation=rot, effect_result=None),
            fill_expire_result=ExpireFillsResult(rotation=rot, effect_result=ok_result),
            horizon_replenish_result=ScheduleFillResult(
                rotation=rot,
                written_blocks=(),
                open_blocks=(),
                horizon_end_utc=utc_at(30, 0),
                effect_result=None,
            ),
        ).has_failures
        is False
    )

    def _fail(channel_id: int, label: str) -> EffectDispatchFailure:
        return EffectDispatchFailure(
            effect=StickyBoardEffect(server_id=100, channel_id=channel_id, rotation_id=rot.id),
            error=RuntimeError(label),
        )

    f_playtime = _fail(201, "playtime")
    f_checkin_proc = _fail(202, "checkin_process")
    f_checkin_exp = _fail(203, "checkin_expire")
    f_fill_ping = _fail(204, "fill_ping")
    f_fill_roll = _fail(205, "fill_rollover")
    f_fill_exp = _fail(206, "fill_expire")
    f_horizon = _fail(207, "horizon")

    nested_cases = (
        RotationWakeDispatchResult(
            wake=wake,
            dispatched_at_utc=utc_at(7, 0),
            playtime_results=(
                PlaytimeBoundaryResult(rotation=rot, effect_result=ok_result),
                PlaytimeBoundaryResult(rotation=rot, effect_result=EffectDispatchResult(failures=(f_playtime,))),
            ),
        ),
        RotationWakeDispatchResult(
            wake=wake,
            dispatched_at_utc=utc_at(7, 0),
            checkin_process_result=ProcessDueCheckinsResult(
                rotation=rot, effect_result=EffectDispatchResult(failures=(f_checkin_proc,))
            ),
        ),
        RotationWakeDispatchResult(
            wake=wake,
            dispatched_at_utc=utc_at(7, 0),
            checkin_expire_result=ExpireDueCheckinsResult(
                rotation=rot, effect_result=EffectDispatchResult(failures=(f_checkin_exp,))
            ),
        ),
        RotationWakeDispatchResult(
            wake=wake,
            dispatched_at_utc=utc_at(7, 0),
            fill_ping_result=AdvanceFillPingsResult(
                rotation=rot, effect_result=EffectDispatchResult(failures=(f_fill_ping,))
            ),
        ),
        RotationWakeDispatchResult(
            wake=wake,
            dispatched_at_utc=utc_at(7, 0),
            fill_rollover_result=RolloverFillsResult(
                rotation=rot, effect_result=EffectDispatchResult(failures=(f_fill_roll,))
            ),
        ),
        RotationWakeDispatchResult(
            wake=wake,
            dispatched_at_utc=utc_at(7, 0),
            fill_expire_result=ExpireFillsResult(
                rotation=rot, effect_result=EffectDispatchResult(failures=(f_fill_exp,))
            ),
        ),
        RotationWakeDispatchResult(
            wake=wake,
            dispatched_at_utc=utc_at(7, 0),
            horizon_replenish_result=ScheduleFillResult(
                rotation=rot,
                written_blocks=(),
                open_blocks=(),
                horizon_end_utc=utc_at(30, 0),
                effect_result=EffectDispatchResult(failures=(f_horizon,)),
            ),
        ),
    )
    expected_each = (f_playtime, f_checkin_proc, f_checkin_exp, f_fill_ping, f_fill_roll, f_fill_exp, f_horizon)
    for case_res, expected in zip(nested_cases, expected_each, strict=True):
        assert case_res.effect_failures == (expected,)
        assert case_res.has_failures is True

    combined = RotationWakeDispatchResult(
        wake=wake,
        dispatched_at_utc=utc_at(7, 0),
        playtime_results=(
            PlaytimeBoundaryResult(rotation=rot, effect_result=EffectDispatchResult(failures=(f_playtime,))),
        ),
        checkin_process_result=ProcessDueCheckinsResult(
            rotation=rot, effect_result=EffectDispatchResult(failures=(f_checkin_proc,))
        ),
        checkin_expire_result=ExpireDueCheckinsResult(
            rotation=rot, effect_result=EffectDispatchResult(failures=(f_checkin_exp,))
        ),
        fill_ping_result=AdvanceFillPingsResult(
            rotation=rot, effect_result=EffectDispatchResult(failures=(f_fill_ping,))
        ),
        fill_rollover_result=RolloverFillsResult(
            rotation=rot, effect_result=EffectDispatchResult(failures=(f_fill_roll,))
        ),
        fill_expire_result=ExpireFillsResult(rotation=rot, effect_result=EffectDispatchResult(failures=(f_fill_exp,))),
        horizon_replenish_result=ScheduleFillResult(
            rotation=rot,
            written_blocks=(),
            open_blocks=(),
            horizon_end_utc=utc_at(30, 0),
            effect_result=EffectDispatchResult(failures=(f_horizon,)),
        ),
    )
    assert combined.effect_failures == expected_each
    assert combined.has_failures is True
