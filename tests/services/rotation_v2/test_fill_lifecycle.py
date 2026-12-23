"""Unit tests for `services.rotation_v2.fill_lifecycle`."""

from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from data.rotation_v2.constants import RotationFillStatus, RotationWakeKind
from data.rotation_v2.types import RotationMemberRecord
from services.rotation_v2.effects import RotationEffectDispatcher, StickyBoardEffect
from services.rotation_v2.errors import RotationV2ErrorCode, RotationV2ServiceError
from services.rotation_v2.fill_lifecycle import (
    advance_due_fill_pings_for_rotation,
    expire_due_fills_for_rotation,
    rollover_due_fills_for_rotation,
    set_fill_prompt_message_id,
)
from tests.services.rotation_v2.shift_fakes import (
    build_shift_uow_factory,
    make_candidate_loader,
    make_fill,
    make_rotation,
    make_slot,
    make_team,
    utc_at,
)


async def test_set_fill_prompt_message_id_checks_server_and_active():
    rot = make_rotation()
    team = make_team(rot.id)
    slot = make_slot(rot.id, team.id)
    fill = make_fill(
        rot.id,
        slot.id,
        gap_start_utc=utc_at(6, 0),
        gap_end_utc=utc_at(8, 0),
        current_target_block_utc=utc_at(6, 0),
    )
    factory, state = build_shift_uow_factory(rotation=rot, fills=[fill])

    updated = await set_fill_prompt_message_id(
        server_id=100,
        fill_request_id=fill.id,
        prompt_message_id=999,
        now_utc=utc_at(6, 2),
        uow_factory=factory,
    )
    assert updated.prompt_message_id == 999
    assert state["commits"] == 1

    # Missing rotation in caller's server reports FILL_REQUEST_NOT_FOUND.
    missing_factory, _ = build_shift_uow_factory(rotation=None, fills=[fill])
    with pytest.raises(RotationV2ServiceError) as exc:
        await set_fill_prompt_message_id(
            server_id=100,
            fill_request_id=fill.id,
            prompt_message_id=888,
            uow_factory=missing_factory,
        )
    assert exc.value.code is RotationV2ErrorCode.FILL_REQUEST_NOT_FOUND


async def test_advance_due_fill_pings_batches_next_candidates_and_skips_when_idle():
    rot = make_rotation()
    team = make_team(rot.id)
    slot = make_slot(rot.id, team.id)
    user_ids = tuple(range(1, 14))
    members = tuple(
        RotationMemberRecord(rotation_id=rot.id, user_id=uid, joined_at=utc_at(0, 0), sort_order=uid)
        for uid in user_ids
    )
    fill = make_fill(
        rot.id,
        slot.id,
        gap_start_utc=utc_at(6, 0),
        gap_end_utc=utc_at(8, 0),
        current_target_block_utc=utc_at(6, 0),
        next_ping_at=utc_at(6, 5),
        pinged_user_ids=tuple(range(1, 11)),
        holder_user_id=99,
        prompt_message_id=555,
    )
    factory, state = build_shift_uow_factory(rotation=rot, teams=(team,), slots=(slot,), members=members, fills=[fill])
    wakes: list[Any] = []
    dispatcher = RotationEffectDispatcher(
        channel_cache=SimpleNamespace(),  # type: ignore[arg-type]
        wake_handler=lambda eff: wakes.append(eff),
    )

    # Not yet due -> zero commits, zero lock acquisitions, and no candidate loader invocation.
    loader_mock = AsyncMock(side_effect=make_candidate_loader(user_ids=user_ids, avail_start=utc_at(6, 0)))
    idle = await advance_due_fill_pings_for_rotation(
        server_id=100,
        rotation_id=rot.id,
        now_utc=utc_at(6, 4),
        dispatcher=dispatcher,
        uow_factory=factory,
        candidate_loader=loader_mock,
    )
    assert idle is not None and not idle.has_changes
    assert state["commits"] == 0
    assert state["lock_calls"] == 0
    loader_mock.assert_not_awaited()

    # Due at 6:05 -> pings remaining 3 candidates (11, 12, 13) and clears next_ping_at.
    res = await advance_due_fill_pings_for_rotation(
        server_id=100,
        rotation_id=rot.id,
        now_utc=utc_at(6, 5),
        dispatcher=dispatcher,
        uow_factory=factory,
        candidate_loader=loader_mock,
    )
    assert res is not None and len(res.advanced_pings) == 1
    adv = res.advanced_pings[0]
    assert adv.ping_user_ids == (11, 12, 13)
    assert adv.previous_prompt_message_id == 555
    assert adv.has_more_candidates is False
    assert adv.fill_request.next_ping_at is None
    assert state["commits"] == 1
    assert any(w.wake_kind is RotationWakeKind.FILL_EXPIRE for w in wakes)


async def test_advance_due_fill_pings_shifts_target_block_and_stops_when_short():
    rot = make_rotation()
    team = make_team(rot.id)
    slot = make_slot(rot.id, team.id)
    members = (
        RotationMemberRecord(rotation_id=rot.id, user_id=2, joined_at=utc_at(0, 0), sort_order=1),
        RotationMemberRecord(rotation_id=rot.id, user_id=3, joined_at=utc_at(0, 0), sort_order=2),
    )
    fill = make_fill(
        rot.id,
        slot.id,
        gap_start_utc=utc_at(6, 0),
        gap_end_utc=utc_at(7, 30),
        current_target_block_utc=utc_at(6, 0),
        next_ping_at=utc_at(6, 20),
        pinged_user_ids=(2,),
    )
    factory, state = build_shift_uow_factory(rotation=rot, teams=(team,), slots=(slot,), members=members, fills=[fill])

    # At 6:20 only 10m remain in 6:00-6:30, so target shifts to 6:30 and pinged_user_ids resets.
    shifted = await advance_due_fill_pings_for_rotation(
        server_id=100,
        rotation_id=rot.id,
        now_utc=utc_at(6, 20),
        uow_factory=factory,
        candidate_loader=make_candidate_loader(user_ids=(2, 3), avail_start=utc_at(6, 30)),
    )
    assert shifted is not None and len(shifted.advanced_pings) == 1
    assert shifted.advanced_pings[0].fill_request.current_target_block_utc == utc_at(6, 30)
    assert shifted.advanced_pings[0].ping_user_ids == (2, 3)

    # At 7:20 only 10m remain in the entire gap [6:00, 7:30), so pinging stops.
    state["fills"][fill.id] = replace(
        state["fills"][fill.id],
        current_target_block_utc=utc_at(7, 0),
        next_ping_at=utc_at(7, 20),
    )
    stopped = await advance_due_fill_pings_for_rotation(
        server_id=100,
        rotation_id=rot.id,
        now_utc=utc_at(7, 20),
        uow_factory=factory,
        candidate_loader=make_candidate_loader(user_ids=(2, 3), avail_start=utc_at(7, 0)),
    )
    assert stopped is not None and stopped.stopped_fill_ids == (fill.id,)
    assert state["fills"][fill.id].next_ping_at is None


async def test_advance_due_fill_pings_emits_sticky_when_consuming_rollover():
    rot = make_rotation()
    team = make_team(rot.id)
    slot = make_slot(rot.id, team.id)
    members = (RotationMemberRecord(rotation_id=rot.id, user_id=2, joined_at=utc_at(0, 0), sort_order=1),)
    fill = make_fill(
        rot.id,
        slot.id,
        gap_start_utc=utc_at(6, 0),
        gap_end_utc=utc_at(7, 30),
        current_target_block_utc=utc_at(6, 0),
        next_ping_at=utc_at(6, 25),
    )
    factory, state = build_shift_uow_factory(rotation=rot, teams=(team,), slots=(slot,), members=members, fills=[fill])
    sticky_calls: list[StickyBoardEffect] = []

    async def _sticky_handler(eff: StickyBoardEffect) -> None:
        sticky_calls.append(eff)

    dispatcher = RotationEffectDispatcher(
        channel_cache=SimpleNamespace(),  # type: ignore[arg-type]
        sticky_handler=_sticky_handler,
    )
    res = await advance_due_fill_pings_for_rotation(
        server_id=100,
        rotation_id=rot.id,
        now_utc=utc_at(6, 46),
        dispatcher=dispatcher,
        uow_factory=factory,
        candidate_loader=make_candidate_loader(user_ids=(2,), avail_start=utc_at(6, 0)),
    )
    assert res is not None and res.has_changes
    assert state["fills"][fill.id].current_target_block_utc == utc_at(7, 0)
    assert len(sticky_calls) == 1


async def test_rollover_due_fills_skips_idle_resets_pinged_list_and_handles_short_tail():
    rot = make_rotation()
    team = make_team(rot.id)
    slot = make_slot(rot.id, team.id)
    members = (
        RotationMemberRecord(rotation_id=rot.id, user_id=2, joined_at=utc_at(0, 0), sort_order=1),
        RotationMemberRecord(rotation_id=rot.id, user_id=3, joined_at=utc_at(0, 0), sort_order=2),
    )
    fill = make_fill(
        rot.id,
        slot.id,
        gap_start_utc=utc_at(6, 0),
        gap_end_utc=utc_at(7, 30),
        current_target_block_utc=utc_at(6, 0),
        pinged_user_ids=(2,),
        prompt_message_id=777,
    )
    factory, state = build_shift_uow_factory(rotation=rot, teams=(team,), slots=(slot,), members=members, fills=[fill])

    # Before 6:30 no rollover is due -> short-circuit without acquiring FOR UPDATE lock.
    idle = await rollover_due_fills_for_rotation(
        server_id=100,
        rotation_id=rot.id,
        now_utc=utc_at(6, 25),
        uow_factory=factory,
        candidate_loader=make_candidate_loader(user_ids=(2, 3), avail_start=utc_at(6, 0)),
    )
    assert idle is not None and not idle.has_changes
    assert state["lock_calls"] == 0

    res = await rollover_due_fills_for_rotation(
        server_id=100,
        rotation_id=rot.id,
        now_utc=utc_at(6, 30),
        uow_factory=factory,
        candidate_loader=make_candidate_loader(user_ids=(2, 3), avail_start=utc_at(6, 30)),
    )
    assert res is not None and len(res.rolled_pings) == 1
    rolled = res.rolled_pings[0]
    assert rolled.fill_request.current_target_block_utc == utc_at(6, 30)
    assert rolled.ping_user_ids == (2, 3)  # User 2 is re-eligible after rollover.
    assert state["commits"] == 1

    # Short remaining tail (< 15m left on a grid-aligned gap end: 7:20 with gap_end 7:30)
    # rolls silently and stops pinging.
    state["fills"][fill.id] = replace(
        fill,
        gap_end_utc=utc_at(7, 30),
        current_target_block_utc=utc_at(6, 30),
        next_ping_at=utc_at(7, 20),
    )
    silent = await rollover_due_fills_for_rotation(
        server_id=100,
        rotation_id=rot.id,
        now_utc=utc_at(7, 20),
        uow_factory=factory,
        candidate_loader=make_candidate_loader(user_ids=(2, 3), avail_start=utc_at(7, 0)),
    )
    assert silent is not None and silent.silent_rolled_fill_ids == (fill.id,)
    assert state["fills"][fill.id].next_ping_at is None
    assert state["fills"][fill.id].pinged_user_ids == ()


async def test_expire_due_fills_closes_expired_and_refreshes_sticky():
    rot = make_rotation()
    team = make_team(rot.id)
    slot = make_slot(rot.id, team.id)
    expired_fill = make_fill(
        rot.id,
        slot.id,
        gap_start_utc=utc_at(6, 0),
        gap_end_utc=utc_at(6, 30),
        current_target_block_utc=utc_at(6, 0),
        prompt_message_id=444,
    )
    active_fill = make_fill(
        rot.id,
        slot.id,
        gap_start_utc=utc_at(6, 30),
        gap_end_utc=utc_at(7, 30),
        current_target_block_utc=utc_at(6, 30),
    )
    factory, state = build_shift_uow_factory(rotation=rot, fills=[expired_fill, active_fill])
    sticky_calls: list[StickyBoardEffect] = []

    async def _sticky_handler(eff: StickyBoardEffect) -> None:
        sticky_calls.append(eff)

    dispatcher = RotationEffectDispatcher(
        channel_cache=SimpleNamespace(),  # type: ignore[arg-type]
        sticky_handler=_sticky_handler,
    )
    res = await expire_due_fills_for_rotation(
        server_id=100,
        rotation_id=rot.id,
        now_utc=utc_at(6, 30),
        dispatcher=dispatcher,
        uow_factory=factory,
    )
    assert res is not None and res.has_changes
    assert [f.id for f in res.expired_fills] == [expired_fill.id]
    assert res.expired_fill_message_ids == (444,)
    assert state["fills"][expired_fill.id].status is RotationFillStatus.EXPIRED
    assert state["fills"][active_fill.id].status is RotationFillStatus.ACTIVE
    assert len(sticky_calls) == 1
