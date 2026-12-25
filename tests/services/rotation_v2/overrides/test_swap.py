"""Unit tests for `services.rotation_v2.overrides.swap`."""

import pytest

from data.rotation_v2.constants import (
    RotationBlockSource,
    RotationBlockState,
    RotationFillStatus,
    RotationPlaytimeEndReason,
)
from services.rotation_v2.common import RotationActor, RotationRef
from services.rotation_v2.effects import StickyBoardEffect
from services.rotation_v2.errors import RotationV2ErrorCode, RotationV2ServiceError
from services.rotation_v2.grid import iter_30m_blocks
from services.rotation_v2.overrides.swap import swap_slots
from tests.services.rotation_v2.overrides.helpers import make_dispatcher, make_leader, make_member
from tests.services.rotation_v2.shift_fakes import (
    build_shift_uow_factory,
    make_block,
    make_candidate_loader,
    make_fill,
    make_rotation,
    make_session,
    make_slot,
    make_team,
    utc_at,
)


async def test_swap_slots_two_holders_cross_team_migrates_cover_and_reverts_tail():
    rot = make_rotation(horizon_end_utc=utc_at(16, 0))
    team_a = make_team(rot.id, "ch19", sort_order=1)
    team_b = make_team(rot.id, "ch20", sort_order=2)
    slot_a = make_slot(rot.id, team_a.id, "Top")
    slot_b = make_slot(rot.id, team_b.id, "Bottom")
    now = utc_at(8, 10)
    # Holder 10 holds slot_a 8:00-9:30 (2 NEEDS_COVER blocks; 9:00 tests CLAIM+UNCONFIRMED normalization).
    blocks = [
        make_block(rot.id, slot_a.id, 10, utc_at(8, 0), state=RotationBlockState.NEEDS_COVER),
        make_block(rot.id, slot_a.id, 10, utc_at(8, 30), state=RotationBlockState.NEEDS_COVER),
        make_block(
            rot.id,
            slot_a.id,
            10,
            utc_at(9, 0),
            source=RotationBlockSource.CLAIM,
            state=RotationBlockState.UNCONFIRMED,
        ),
        # Holder 20 holds slot_b 8:00-8:30 CONFIRMED; user 30 holds slot_b 8:30-10:00 CONFIRMED (partially displaced!).
        make_block(rot.id, slot_b.id, 20, utc_at(8, 0), state=RotationBlockState.CONFIRMED),
        make_block(rot.id, slot_b.id, 30, utc_at(8, 30), state=RotationBlockState.CONFIRMED),
        make_block(rot.id, slot_b.id, 30, utc_at(9, 0), state=RotationBlockState.CONFIRMED),
        make_block(rot.id, slot_b.id, 30, utc_at(9, 30), state=RotationBlockState.CONFIRMED),
    ]
    sess_a = make_session(rot.id, slot_a.id, 10, started_at=utc_at(8, 0))
    sess_b = make_session(rot.id, slot_b.id, 20, started_at=utc_at(8, 0))
    cover_fill = make_fill(
        rot.id,
        slot_a.id,
        gap_start_utc=utc_at(8, 0),
        gap_end_utc=utc_at(9, 0),
        holder_user_id=10,
        requested_by_user_id=10,
        prompt_message_id=901,
    )
    dispatcher, dispatched = make_dispatcher()
    uow_factory, state = build_shift_uow_factory(
        rotation=rot,
        teams=(team_a, team_b),
        slots=(slot_a, slot_b),
        members=(make_member(rot.id, 10), make_member(rot.id, 20), make_member(rot.id, 30), make_member(rot.id, 40)),
        leaders=(make_leader(rot.id, 1),),
        blocks=blocks,
        sessions=[sess_a, sess_b],
        fills=[cover_fill],
    )

    # Same-slot guard.
    with pytest.raises(RotationV2ServiceError) as exc_same:
        await swap_slots(
            server_id=100,
            actor=RotationActor(user_id=1),
            rotation=RotationRef.by_id(rot.id),
            slot_a="Top",
            slot_b="Top",
            now_utc=now,
            uow_factory=uow_factory,
        )
    assert exc_same.value.code is RotationV2ErrorCode.SWAP_SAME_SLOT

    res = await swap_slots(
        server_id=100,
        actor=RotationActor(user_id=1),
        rotation=RotationRef.by_id(rot.id),
        slot_a="Top",
        team_a="ch19",
        slot_b="Bottom",
        team_b="ch20",
        now_utc=now,
        candidate_loader=make_candidate_loader(user_ids=(10, 20, 30, 40)),
        dispatcher=dispatcher,  # type: ignore[arg-type]
        uow_factory=uow_factory,
    )

    assert res.moved_from_a_user_id == 10
    assert res.moved_from_a_end_utc == utc_at(9, 30)
    assert res.moved_from_b_user_id == 20
    assert res.moved_from_b_end_utc == utc_at(8, 30)

    # Blocks swapped cleanly without violating non-deferrable uniqueness.
    assert state["blocks"][(slot_b.id, utc_at(8, 0))].user_id == 10
    assert state["blocks"][(slot_b.id, utc_at(8, 30))].user_id == 10
    assert state["blocks"][(slot_b.id, utc_at(9, 0))].user_id == 10
    # CLAIM+UNCONFIRMED normalized to MANUAL+UNCONFIRMED.
    assert state["blocks"][(slot_b.id, utc_at(9, 0))].source is RotationBlockSource.MANUAL
    assert state["blocks"][(slot_a.id, utc_at(8, 0))].user_id == 20

    # User 30 displaced on slot_b 8:30-9:30, and returning tail 9:30-10:00 reverted to UNCONFIRMED.
    assert len(res.displaced_spans) == 1
    assert res.displaced_spans[0].user_id == 30
    assert res.displaced_spans[0].start_utc == utc_at(8, 30)
    assert res.displaced_spans[0].end_utc == utc_at(9, 30)
    assert [b.block_start_utc for b in res.reverted_tail_blocks] == [utc_at(9, 30)]
    assert state["blocks"][(slot_b.id, utc_at(9, 30))].state is RotationBlockState.UNCONFIRMED

    # Seamless playtime handoff with SWAPPED end reason.
    assert len(res.closed_sessions) == 2
    assert all(s.end_reason is RotationPlaytimeEndReason.SWAPPED and s.ended_at == now for s in res.closed_sessions)
    assert len(res.started_sessions) == 2
    assert {(s.slot_id, s.user_id, s.started_at) for s in res.started_sessions} == {
        (slot_b.id, 10, now),
        (slot_a.id, 20, now),
    }

    # Old Needs Cover fill closed and migrated to destination slot_b.
    assert cover_fill.id in res.closed_fill_ids
    assert 901 in res.closed_fill_message_ids
    assert state["fills"][cover_fill.id].status is RotationFillStatus.CANCELLED
    assert len(res.migrated_fills) == 1
    assert res.migrated_fills[0].fill_request.slot_id == slot_b.id
    assert res.migrated_fills[0].fill_request.holder_user_id == 10
    assert res.migrated_fills[0].fill_request.gap_start_utc == utc_at(8, 0)
    assert res.migrated_fills[0].fill_request.gap_end_utc == utc_at(9, 0)

    # Leftover future gap on slot_a (8:30-9:30) was auto-scheduled.
    assert res.fill_result is not None
    assert (slot_a.id, utc_at(8, 30)) in state["blocks"]
    assert any(isinstance(e, StickyBoardEffect) for e in dispatched[-1])


async def test_swap_slots_move_into_open_slot_no_active_holder_and_18h_guard():
    rot = make_rotation(horizon_end_utc=utc_at(30, 0))
    team = make_team(rot.id, "ch19")
    slot_a = make_slot(rot.id, team.id, "Top")
    slot_b = make_slot(rot.id, team.id, "Bottom")
    now = utc_at(8, 10)

    # Reject when neither slot has an active (non-UNCONFIRMED) holder.
    empty_factory, _ = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot_a, slot_b),
        leaders=(make_leader(rot.id, 1),),
        blocks=[make_block(rot.id, slot_a.id, 10, utc_at(8, 0), state=RotationBlockState.UNCONFIRMED)],
    )
    with pytest.raises(RotationV2ServiceError) as exc_none:
        await swap_slots(
            server_id=100,
            actor=RotationActor(user_id=1),
            rotation=RotationRef.by_id(rot.id),
            slot_a="Top",
            slot_b="Bottom",
            now_utc=now,
            uow_factory=empty_factory,
        )
    assert exc_none.value.code is RotationV2ErrorCode.SWAP_NO_ACTIVE_HOLDER

    # Move active holder 10 (8:00-9:00) into open slot_b: opens imminent OPEN fill on slot_a and refills >15m.
    move_factory, move_state = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot_a, slot_b),
        members=(make_member(rot.id, 10), make_member(rot.id, 20)),
        leaders=(make_leader(rot.id, 1),),
        blocks=[
            make_block(rot.id, slot_a.id, 10, utc_at(8, 0), state=RotationBlockState.CONFIRMED),
            make_block(rot.id, slot_a.id, 10, utc_at(8, 30), state=RotationBlockState.CONFIRMED),
        ],
        sessions=[make_session(rot.id, slot_a.id, 10, started_at=utc_at(8, 0))],
    )
    moved = await swap_slots(
        server_id=100,
        actor=RotationActor(user_id=1),
        rotation=RotationRef.by_id(rot.id),
        slot_a="Top",
        slot_b="Bottom",
        now_utc=now,
        candidate_loader=make_candidate_loader(user_ids=(10, 20)),
        uow_factory=move_factory,
    )
    assert moved.moved_from_a_user_id == 10
    assert moved.moved_from_b_user_id is None
    assert move_state["blocks"][(slot_b.id, utc_at(8, 0))].user_id == 10
    assert move_state["blocks"][(slot_b.id, utc_at(8, 30))].user_id == 10
    assert (slot_a.id, utc_at(8, 0)) not in move_state["blocks"]
    assert any(
        f.fill_request.slot_id == slot_a.id and f.fill_request.holder_user_id is None for f in moved.opened_fills
    )

    # Destination 18h overflow rejected cleanly.
    overflow_blocks = [
        *[
            make_block(rot.id, slot_a.id, 10, tick, state=RotationBlockState.CONFIRMED)
            for tick in iter_30m_blocks(start_utc=utc_at(8, 0), end_utc=utc_at(10, 0))
        ],
        *[
            make_block(rot.id, slot_b.id, 10, tick, state=RotationBlockState.CONFIRMED)
            for tick in iter_30m_blocks(start_utc=utc_at(10, 0), end_utc=utc_at(27, 0))
        ],
    ]
    overflow_factory, _ = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot_a, slot_b),
        members=(make_member(rot.id, 10),),
        leaders=(make_leader(rot.id, 1),),
        blocks=overflow_blocks,
    )
    with pytest.raises(RotationV2ServiceError) as exc_18h:
        await swap_slots(
            server_id=100,
            actor=RotationActor(user_id=1),
            rotation=RotationRef.by_id(rot.id),
            slot_a="Top",
            slot_b="Bottom",
            now_utc=now,
            candidate_loader=make_candidate_loader(user_ids=(10,)),
            uow_factory=overflow_factory,
        )
    assert exc_18h.value.code is RotationV2ErrorCode.SHIFT_DURATION_EXCEEDED


async def test_swap_slots_merges_adjacent_open_fill_returns_cancelled_ids_and_preloads_when_open_imminent():
    rot = make_rotation(horizon_end_utc=utc_at(16, 0))
    team = make_team(rot.id, "ch19")
    slot_a = make_slot(rot.id, team.id, "Top")
    slot_b = make_slot(rot.id, team.id, "Bottom")
    # At 8:20, auto_start is 9:00: slot_a has holder 10 on 8:00-8:30 and an adjacent OPEN fill 8:30-9:00.
    now = utc_at(8, 20)
    adjacent_open_fill = make_fill(
        rot.id,
        slot_a.id,
        gap_start_utc=utc_at(8, 30),
        gap_end_utc=utc_at(9, 0),
        holder_user_id=None,
        prompt_message_id=888,
    )
    uow_factory, state = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot_a, slot_b),
        members=(make_member(rot.id, 10), make_member(rot.id, 20)),
        leaders=(make_leader(rot.id, 1),),
        blocks=[make_block(rot.id, slot_a.id, 10, utc_at(8, 0), state=RotationBlockState.CONFIRMED)],
        sessions=[make_session(rot.id, slot_a.id, 10, started_at=utc_at(8, 0))],
        fills=[adjacent_open_fill],
    )
    res = await swap_slots(
        server_id=100,
        actor=RotationActor(user_id=1),
        rotation=RotationRef.by_id(rot.id),
        slot_a="Top",
        slot_b="Bottom",
        now_utc=now,
        candidate_loader=make_candidate_loader(user_ids=(10, 20)),
        uow_factory=uow_factory,
    )
    assert adjacent_open_fill.id in res.closed_fill_ids
    assert 888 in res.closed_fill_message_ids
    assert state["fills"][adjacent_open_fill.id].status is RotationFillStatus.CANCELLED
    assert any(
        f.fill_request.slot_id == slot_a.id
        and f.fill_request.gap_start_utc == utc_at(8, 0)
        and f.fill_request.gap_end_utc == utc_at(9, 0)
        for f in res.opened_fills
    )

    # Equal-length future swap with no active fills and no open imminent blocks skips candidate preloading.
    loader_calls = 0

    async def _counting_loader(**_kwargs):
        nonlocal loader_calls
        loader_calls += 1
        return await make_candidate_loader(user_ids=(10, 20))()

    eq_factory, _ = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot_a, slot_b),
        members=(make_member(rot.id, 10), make_member(rot.id, 20)),
        leaders=(make_leader(rot.id, 1),),
        blocks=[
            make_block(rot.id, slot_a.id, 10, utc_at(8, 0), state=RotationBlockState.CONFIRMED),
            make_block(rot.id, slot_a.id, 10, utc_at(8, 30), state=RotationBlockState.CONFIRMED),
            make_block(rot.id, slot_b.id, 20, utc_at(8, 0), state=RotationBlockState.CONFIRMED),
            make_block(rot.id, slot_b.id, 20, utc_at(8, 30), state=RotationBlockState.CONFIRMED),
        ],
    )
    await swap_slots(
        server_id=100,
        actor=RotationActor(user_id=1),
        rotation=RotationRef.by_id(rot.id),
        slot_a="Top",
        slot_b="Bottom",
        now_utc=utc_at(8, 10),
        candidate_loader=_counting_loader,
        uow_factory=eq_factory,
    )
    assert loader_calls == 0

    # Equal-length swap with an un-filled open imminent block (8:30-9:00 at now=8:20) DOES preload candidates.
    imminent_factory, _ = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot_a, slot_b),
        members=(make_member(rot.id, 10), make_member(rot.id, 20), make_member(rot.id, 30)),
        leaders=(make_leader(rot.id, 1),),
        blocks=[
            make_block(rot.id, slot_a.id, 10, utc_at(8, 0), state=RotationBlockState.CONFIRMED),
            make_block(rot.id, slot_b.id, 20, utc_at(8, 0), state=RotationBlockState.CONFIRMED),
        ],
    )
    await swap_slots(
        server_id=100,
        actor=RotationActor(user_id=1),
        rotation=RotationRef.by_id(rot.id),
        slot_a="Top",
        slot_b="Bottom",
        now_utc=utc_at(8, 20),
        candidate_loader=_counting_loader,
        uow_factory=imminent_factory,
    )
    assert loader_calls == 1


async def test_swap_slots_preserves_moved_head_starts_new_stint_past_dest_history():
    rot = make_rotation(horizon_end_utc=utc_at(30, 0))
    team = make_team(rot.id, "ch19")
    slot_a = make_slot(rot.id, team.id, "Top")
    slot_b = make_slot(rot.id, team.id, "Bottom")
    # 34 preceding blocks (17h) on dest slot_b + 4 moved blocks (2h) from slot_a starting a fresh stint.
    blocks = [
        *[
            make_block(rot.id, slot_b.id, 10, tick, state=RotationBlockState.CONFIRMED)
            for tick in iter_30m_blocks(start_utc=utc_at(0, 0), end_utc=utc_at(17, 0))
        ],
        make_block(rot.id, slot_a.id, 10, utc_at(17, 0), state=RotationBlockState.CONFIRMED, starts_new_stint=True),
        *[
            make_block(rot.id, slot_a.id, 10, tick, state=RotationBlockState.CONFIRMED)
            for tick in iter_30m_blocks(start_utc=utc_at(17, 30), end_utc=utc_at(19, 0))
        ],
    ]
    uow_factory, state = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot_a, slot_b),
        members=(make_member(rot.id, 10), make_member(rot.id, 20)),
        leaders=(make_leader(rot.id, 1),),
        blocks=blocks,
        sessions=[make_session(rot.id, slot_a.id, 10, started_at=utc_at(17, 0))],
    )
    res = await swap_slots(
        server_id=100,
        actor=RotationActor(user_id=1),
        rotation=RotationRef.by_id(rot.id),
        slot_a="Top",
        slot_b="Bottom",
        now_utc=utc_at(17, 10),
        candidate_loader=make_candidate_loader(user_ids=(10, 20)),
        uow_factory=uow_factory,
    )

    assert res.moved_from_a_user_id == 10
    assert state["blocks"][(slot_b.id, utc_at(17, 0))].starts_new_stint is True
    assert state["blocks"][(slot_b.id, utc_at(17, 30))].starts_new_stint is False
    assert state["blocks"][(slot_b.id, utc_at(18, 0))].starts_new_stint is False
    assert state["blocks"][(slot_b.id, utc_at(18, 30))].starts_new_stint is False
