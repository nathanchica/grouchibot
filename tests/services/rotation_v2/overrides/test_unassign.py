"""Unit tests for `services.rotation_v2.overrides.unassign`."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from data.rotation_v2.constants import (
    RotationBlockState,
    RotationFillReason,
    RotationPlaytimeEndReason,
    RotationStatus,
    RotationWakeKind,
)
from services.availability.errors import AvailabilityError
from services.rotation_v2.common import RotationActor, RotationRef
from services.rotation_v2.effects import SchedulerWakeEffect, StickyBoardEffect
from services.rotation_v2.errors import RotationV2ErrorCode, RotationV2ServiceError
from services.rotation_v2.grid import iter_30m_blocks
from services.rotation_v2.overrides import common as common_mod
from services.rotation_v2.overrides import unassign as unassign_mod
from services.rotation_v2.overrides.unassign import prepare_slot_unassign, unassign_slot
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


async def test_prepare_and_unassign_slot_multi_shift_span_and_single_shift(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(common_mod, "get_user_settings", AsyncMock(return_value=SimpleNamespace(timezone="UTC")))
    rot = make_rotation(horizon_end_utc=utc_at(16, 0))
    team = make_team(rot.id, "ch19")
    slot = make_slot(rot.id, team.id, "Top")
    now = utc_at(8, 10)
    # Alice (10): 7:00-9:00 CONFIRMED; Bob (20): 9:00-11:00 CONFIRMED.
    blocks = [
        *[
            make_block(rot.id, slot.id, 10, tick, state=RotationBlockState.CONFIRMED)
            for tick in iter_30m_blocks(start_utc=utc_at(7, 0), end_utc=utc_at(9, 0))
        ],
        *[
            make_block(rot.id, slot.id, 20, tick, state=RotationBlockState.CONFIRMED)
            for tick in iter_30m_blocks(start_utc=utc_at(9, 0), end_utc=utc_at(11, 0))
        ],
    ]
    alice_session = make_session(rot.id, slot.id, 10, started_at=utc_at(7, 0))
    dispatcher, dispatched = make_dispatcher()
    uow_factory, state = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=(make_member(rot.id, 10), make_member(rot.id, 20), make_member(rot.id, 30)),
        leaders=(make_leader(rot.id, 1),),
        blocks=blocks,
        sessions=[alice_session],
    )

    # Mutual exclusion guards on explicit args.
    with pytest.raises(ValueError, match="raw_when or start_utc"):
        await unassign_slot(
            server_id=100,
            actor=RotationActor(user_id=1),
            rotation=RotationRef.by_id(rot.id),
            slot="Top",
            raw_when="8:30",
            start_utc=utc_at(8, 30),
            now_utc=now,
            uow_factory=uow_factory,
        )
    with pytest.raises(ValueError, match="raw_duration or block_count"):
        await unassign_slot(
            server_id=100,
            actor=RotationActor(user_id=1),
            rotation=RotationRef.by_id(rot.id),
            slot="Top",
            raw_duration="1h",
            block_count=2,
            now_utc=now,
            uow_factory=uow_factory,
        )

    # Preview unassigning 8:30-9:30 crossing Alice and Bob.
    preview = await prepare_slot_unassign(
        server_id=100,
        actor=RotationActor(user_id=1),
        rotation=RotationRef.by_id(rot.id),
        slot="Top",
        raw_when="8:30",
        raw_duration="1h",
        now_utc=now,
        uow_factory=uow_factory,
    )
    assert preview.start_utc == utc_at(8, 30)
    assert preview.end_utc == utc_at(9, 30)
    assert preview.affected_block_count == 2
    assert [(s.user_id, s.start_utc, s.end_utc) for s in preview.affected_spans] == [
        (10, utc_at(8, 30), utc_at(9, 0)),
        (20, utc_at(9, 0), utc_at(9, 30)),
    ]
    assert preview.has_active_or_imminent_blocks is False
    assert preview.has_future_blocks is True

    # Execute with pre-resolved start_utc / block_count from confirmation preview.
    trimmed = await unassign_slot(
        server_id=100,
        actor=RotationActor(user_id=1),
        rotation=RotationRef.by_id(rot.id),
        slot="Top",
        start_utc=preview.start_utc,
        block_count=2,
        now_utc=now,
        candidate_loader=make_candidate_loader(user_ids=(10, 20, 30)),
        dispatcher=dispatcher,  # type: ignore[arg-type]
        uow_factory=uow_factory,
    )
    assert len(trimmed.affected_spans) == 2
    # Each player opted out ONLY of the block removed from them.
    assert (rot.id, 10, utc_at(8, 30)) in state["opt_outs"]
    assert (rot.id, 20, utc_at(9, 0)) in state["opt_outs"]
    assert (rot.id, 10, utc_at(8, 0)) not in state["opt_outs"]
    assert (rot.id, 20, utc_at(9, 30)) not in state["opt_outs"]
    # Bob's returning CONFIRMED tail (9:30-11:00) reverted to UNCONFIRMED.
    assert [b.block_start_utc for b in trimmed.reverted_tail_blocks] == [utc_at(9, 30), utc_at(10, 0), utc_at(10, 30)]
    assert state["blocks"][(slot.id, utc_at(9, 30))].state is RotationBlockState.UNCONFIRMED
    # Auto-scheduler filled 8:30-9:30 with eligible user 30 (since 10 & 20 are opted out of those blocks).
    assert state["blocks"][(slot.id, utc_at(8, 30))].user_id == 30
    assert state["blocks"][(slot.id, utc_at(9, 0))].user_id == 30
    assert any(
        isinstance(e, SchedulerWakeEffect) and e.wake_kind is RotationWakeKind.CHECKIN_DUE for e in dispatched[-1]
    )

    # Now unassign without duration from `now` (8:00): closes Alice's active session with UNASSIGNED and opens fill.
    cleared = await unassign_slot(
        server_id=100,
        actor=RotationActor(user_id=1),
        rotation=RotationRef.by_id(rot.id),
        slot="Top",
        now_utc=now,
        candidate_loader=make_candidate_loader(user_ids=(10, 20, 30)),
        dispatcher=dispatcher,  # type: ignore[arg-type]
        uow_factory=uow_factory,
    )
    assert cleared.vacate_result.closed_sessions[0].end_reason is RotationPlaytimeEndReason.UNASSIGNED
    assert cleared.vacate_result.closed_sessions[0].ended_at == now
    assert len(cleared.vacate_result.opened_fills) == 1
    assert cleared.vacate_result.opened_fills[0].fill_request.reason is RotationFillReason.SLOT_UNASSIGNED
    assert any(isinstance(e, StickyBoardEffect) for e in dispatched[-1])

    # Unassigning an already-open slot raises SLOT_ALREADY_OPEN.
    with pytest.raises(RotationV2ServiceError) as exc_open:
        await unassign_slot(
            server_id=100,
            actor=RotationActor(user_id=1),
            rotation=RotationRef.by_id(rot.id),
            slot="Top",
            now_utc=now,
            uow_factory=uow_factory,
        )
    assert exc_open.value.code is RotationV2ErrorCode.SLOT_ALREADY_OPEN


async def test_unassign_guards_validation_and_uow_round_trips(monkeypatch: pytest.MonkeyPatch):
    rot = make_rotation(horizon_end_utc=utc_at(16, 0))
    stopped = make_rotation(status=RotationStatus.STOPPED)
    team = make_team(rot.id, "ch19")
    slot = make_slot(rot.id, team.id, "Top")
    now = utc_at(8, 10)

    stopped_factory, _ = build_shift_uow_factory(
        rotation=stopped,
        leaders=(make_leader(stopped.id, 1),),
    )
    with pytest.raises(RotationV2ServiceError) as exc_stopped:
        await prepare_slot_unassign(
            server_id=100,
            actor=RotationActor(user_id=1),
            rotation=RotationRef.by_id(stopped.id),
            slot="Top",
            now_utc=now,
            uow_factory=stopped_factory,
        )
    assert exc_stopped.value.code is RotationV2ErrorCode.ROTATION_NOT_RUNNING

    # Count UoW openings to ensure non-timezone paths skip the redundant _auth_check transaction.
    uow_opens = 0
    base_factory, _ = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=(make_member(rot.id, 10),),
        leaders=(make_leader(rot.id, 1),),
        blocks=[
            make_block(rot.id, slot.id, 10, utc_at(8, 0), state=RotationBlockState.CONFIRMED),
            make_block(rot.id, slot.id, 10, utc_at(8, 30), state=RotationBlockState.CONFIRMED),
        ],
        sessions=[make_session(rot.id, slot.id, 10, started_at=utc_at(8, 0))],
    )

    def _counting_factory():
        nonlocal uow_opens
        uow_opens += 1
        return base_factory()

    # Unauthorized caller still rejected inside _preload_read / _load_preview with only 1 UoW.
    with pytest.raises(RotationV2ServiceError) as exc_perm_prep:
        await prepare_slot_unassign(
            server_id=100,
            actor=RotationActor(user_id=99),
            rotation=RotationRef.by_id(rot.id),
            slot="Top",
            now_utc=now,
            uow_factory=_counting_factory,
        )
    assert exc_perm_prep.value.code is RotationV2ErrorCode.PERMISSION_DENIED
    assert uow_opens == 1

    uow_opens = 0
    with pytest.raises(RotationV2ServiceError) as exc_perm_exec:
        await unassign_slot(
            server_id=100,
            actor=RotationActor(user_id=99),
            rotation=RotationRef.by_id(rot.id),
            slot="Top",
            now_utc=now,
            uow_factory=_counting_factory,
        )
    assert exc_perm_exec.value.code is RotationV2ErrorCode.PERMISSION_DENIED
    assert uow_opens == 1

    # Authorized preview without timezone input opens 1 UoW; execution opens 2 (preload + locked write).
    uow_opens = 0
    preview = await prepare_slot_unassign(
        server_id=100,
        actor=RotationActor(user_id=1),
        rotation=RotationRef.by_id(rot.id),
        slot="Top",
        now_utc=now,
        uow_factory=_counting_factory,
    )
    assert preview.affected_block_count == 2
    assert uow_opens == 1

    uow_opens = 0
    await unassign_slot(
        server_id=100,
        actor=RotationActor(user_id=1),
        rotation=RotationRef.by_id(rot.id),
        slot="Top",
        start_utc=preview.start_utc,
        block_count=1,
        now_utc=now,
        candidate_loader=make_candidate_loader(user_ids=(10,)),
        uow_factory=_counting_factory,
    )
    assert uow_opens == 2

    # Invalid block_count and missing timezone checks.
    with pytest.raises(ValueError, match="positive integer"):
        await unassign_slot(
            server_id=100,
            actor=RotationActor(user_id=1),
            rotation=RotationRef.by_id(rot.id),
            slot="Top",
            start_utc=utc_at(8, 0),
            block_count=0,
            now_utc=now,
            uow_factory=base_factory,
        )
    with pytest.raises(RotationV2ServiceError) as exc_max:
        await unassign_slot(
            server_id=100,
            actor=RotationActor(user_id=1),
            rotation=RotationRef.by_id(rot.id),
            slot="Top",
            start_utc=utc_at(8, 0),
            block_count=37,
            now_utc=now,
            uow_factory=base_factory,
        )
    assert exc_max.value.code is RotationV2ErrorCode.SHIFT_DURATION_EXCEEDED

    monkeypatch.setattr(common_mod, "get_user_settings", AsyncMock(return_value=SimpleNamespace(timezone=None)))
    with pytest.raises(AvailabilityError):
        await prepare_slot_unassign(
            server_id=100,
            actor=RotationActor(user_id=1),
            rotation=RotationRef.by_id(rot.id),
            slot="Top",
            raw_when="10:00",
            now_utc=now,
            uow_factory=base_factory,
        )

    # Outside horizon rejected cleanly.
    with pytest.raises(RotationV2ServiceError) as exc_horizon:
        await unassign_slot(
            server_id=100,
            actor=RotationActor(user_id=1),
            rotation=RotationRef.by_id(rot.id),
            slot="Top",
            start_utc=utc_at(16, 0),
            now_utc=now,
            uow_factory=base_factory,
        )
    assert exc_horizon.value.code is RotationV2ErrorCode.WHEN_OUTSIDE_HORIZON


async def test_unassign_partial_needs_cover_horizon_clamp_and_boundary_reanchor(monkeypatch: pytest.MonkeyPatch):
    rot = make_rotation(horizon_end_utc=utc_at(10, 0))
    team = make_team(rot.id, "ch19")
    slot = make_slot(rot.id, team.id, "Top")

    # Partial unassign of NEEDS_COVER tail (8:30-9:00) shrinks active holder fill to 8:00-8:30.
    cover_fill = make_fill(
        rot.id,
        slot.id,
        gap_start_utc=utc_at(8, 0),
        gap_end_utc=utc_at(9, 0),
        holder_user_id=10,
        prompt_message_id=911,
    )
    cover_factory, _ = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=(make_member(rot.id, 10), make_member(rot.id, 20)),
        leaders=(make_leader(rot.id, 1),),
        blocks=[
            make_block(rot.id, slot.id, 10, utc_at(8, 0), state=RotationBlockState.NEEDS_COVER),
            make_block(rot.id, slot.id, 10, utc_at(8, 30), state=RotationBlockState.NEEDS_COVER),
            make_block(rot.id, slot.id, 10, utc_at(9, 0), state=RotationBlockState.CONFIRMED),
            make_block(rot.id, slot.id, 10, utc_at(9, 30), state=RotationBlockState.CONFIRMED),
        ],
        fills=[cover_fill],
        sessions=[make_session(rot.id, slot.id, 10, started_at=utc_at(8, 0))],
    )
    # Explicit 4h span starting at 8:30 clamps cleanly to horizon_end (10:00).
    clamped = await unassign_slot(
        server_id=100,
        actor=RotationActor(user_id=1),
        rotation=RotationRef.by_id(rot.id),
        slot="Top",
        start_utc=utc_at(8, 30),
        block_count=8,
        now_utc=utc_at(8, 10),
        candidate_loader=make_candidate_loader(user_ids=(10, 20)),
        uow_factory=cover_factory,
    )
    assert clamped.end_utc == utc_at(10, 0)
    assert any(
        f.fill_request.holder_user_id == 10
        and f.fill_request.gap_start_utc == utc_at(8, 0)
        and f.fill_request.gap_end_utc == utc_at(8, 30)
        for f in clamped.vacate_result.opened_fills
    )

    # Default "now" re-anchors across a 30-minute boundary rolled between preload and lock.
    reanchor_factory, _ = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=(make_member(rot.id, 10), make_member(rot.id, 20)),
        leaders=(make_leader(rot.id, 1),),
        blocks=[
            make_block(rot.id, slot.id, 10, utc_at(8, 0), state=RotationBlockState.CONFIRMED),
            make_block(rot.id, slot.id, 10, utc_at(8, 30), state=RotationBlockState.CONFIRMED),
        ],
        sessions=[make_session(rot.id, slot.id, 10, started_at=utc_at(8, 0))],
    )
    times = iter((utc_at(8, 29), utc_at(8, 30)))
    monkeypatch.setattr(unassign_mod, "resolve_utc_now", lambda *, curr_time=None: next(times))
    reanchored = await unassign_slot(
        server_id=100,
        actor=RotationActor(user_id=1),
        rotation=RotationRef.by_id(rot.id),
        slot="Top",
        raw_duration="30m",
        candidate_loader=make_candidate_loader(user_ids=(10, 20)),
        uow_factory=reanchor_factory,
    )
    assert reanchored.start_utc == utc_at(8, 30)
    assert reanchored.end_utc == utc_at(9, 0)
