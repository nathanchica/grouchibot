"""Unit tests for `services.rotation_v2.playtime`."""

from dataclasses import replace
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
    RotationCheckinStatus,
    RotationPlaytimeEndReason,
    RotationStatus,
    RotationWakeKind,
)
from data.rotation_v2.errors import (
    RotationExclusivityConflictKind,
    RotationPlaytimeSessionConflictError,
)
from data.rotation_v2.types import (
    RotationBlockRecord,
    RotationCheckinRecord,
    RotationPlaytimeSessionRecord,
    RotationRecord,
    RotationSlotRecord,
    RotationTeamRecord,
)
from services.rotation_v2.effects import RotationEffectDispatcher, SchedulerWakeEffect, StickyBoardEffect
from services.rotation_v2.playtime import (
    close_playtime_session_in_uow,
    reconcile_playtime_boundaries,
    reconcile_playtime_boundaries_in_uow,
    start_playtime_session_in_uow,
)
from services.rotation_v2.sticky import StickyBoardStore
from tests.services.rotation_v2.service_helpers import guard_post_commit

BASE = datetime(2026, 12, 22, 0, 0, 0, tzinfo=UTC)


def _utc(hour: int, minute: int = 0) -> datetime:
    return BASE + timedelta(hours=hour, minutes=minute)


def _rotation(*, status: RotationStatus = RotationStatus.RUNNING, started_at: datetime | None = None) -> RotationRecord:
    return RotationRecord(
        id=uuid4(),
        server_id=100,
        channel_id=200,
        name="Main",
        alias="main",
        access=RotationAccess.PUBLIC,
        description=None,
        role_id=None,
        status=status,
        horizon_end_utc=_utc(30, 0) if status is RotationStatus.RUNNING else None,
        sticky_message_id=None,
        started_at=(started_at or _utc(6, 0)) if status is RotationStatus.RUNNING else None,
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


def _slot(rotation_id: UUID, team_id: UUID, name: str = "Top", sort_order: int = 1) -> RotationSlotRecord:
    return RotationSlotRecord(
        id=uuid4(),
        rotation_id=rotation_id,
        team_id=team_id,
        name=name,
        sort_order=sort_order,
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
    state: RotationBlockState = RotationBlockState.CONFIRMED,
    source: RotationBlockSource = RotationBlockSource.AUTO,
    starts_new_stint: bool = False,
) -> RotationBlockRecord:
    return RotationBlockRecord(
        slot_id=slot_id,
        block_start_utc=start_utc,
        rotation_id=rotation_id,
        server_id=100,
        user_id=user_id,
        source=source,
        state=state,
        starts_new_stint=starts_new_stint,
        created_at=_utc(5, 0),
        updated_at=_utc(5, 0),
    )


def _session(
    rotation_id: UUID,
    slot_id: UUID,
    user_id: int,
    started_at: datetime,
    *,
    ended_at: datetime | None = None,
    end_reason: RotationPlaytimeEndReason | None = None,
) -> RotationPlaytimeSessionRecord:
    return RotationPlaytimeSessionRecord(
        id=uuid4(),
        rotation_id=rotation_id,
        server_id=100,
        slot_id=slot_id,
        user_id=user_id,
        started_at=started_at,
        ended_at=ended_at,
        end_reason=end_reason,
        created_at=started_at,
    )


def _checkin(
    rotation_id: UUID,
    slot_id: UUID,
    user_id: int,
    start_utc: datetime,
    end_utc: datetime,
    *,
    message_id: int | None = 9001,
) -> RotationCheckinRecord:
    return RotationCheckinRecord(
        id=uuid4(),
        rotation_id=rotation_id,
        slot_id=slot_id,
        user_id=user_id,
        shift_start_utc=start_utc,
        shift_end_utc=end_utc,
        status=RotationCheckinStatus.PINGED,
        message_id=message_id,
        pinged_at=start_utc - timedelta(minutes=15),
        deadline_at=start_utc - timedelta(minutes=5),
        resolved_at=None,
        created_at=start_utc - timedelta(minutes=15),
        updated_at=start_utc - timedelta(minutes=15),
    )


def _make_uow(
    *,
    rotation: RotationRecord,
    blocks: tuple[RotationBlockRecord, ...] = (),
    sessions: tuple[RotationPlaytimeSessionRecord, ...] = (),
    checkins: tuple[RotationCheckinRecord, ...] = (),
) -> Any:
    committed = False

    def _is_committed() -> bool:
        return committed

    class _UoW:
        def __init__(self) -> None:
            self.rotations = SimpleNamespace(
                get=AsyncMock(return_value=rotation),
                lock_for_update=AsyncMock(return_value=rotation),
            )
            self.schedule = SimpleNamespace(
                get_blocks=AsyncMock(return_value=blocks),
                update_blocks_state=AsyncMock(
                    side_effect=lambda payload: tuple(
                        replace(b, state=payload.new_state, updated_at=payload.curr_time)
                        for b in blocks
                        if b.slot_id == payload.slot_id and b.block_start_utc in payload.block_starts_utc
                    )
                ),
            )
            self.playtime = SimpleNamespace(
                list_active_for_rotation=AsyncMock(return_value=sessions),
                start_session=AsyncMock(
                    side_effect=lambda payload: _session(
                        payload.rotation_id,
                        payload.slot_id,
                        payload.user_id,
                        payload.started_at,
                    )
                ),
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

        async def __aenter__(self):
            for repo in (self.rotations, self.schedule, self.playtime, self.checkins):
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


async def test_playtime_monotonicity_helpers():
    rot = _rotation()
    slot_id = uuid4()
    sess = _session(rot.id, slot_id, 1, _utc(7, 0))
    uow = _make_uow(rotation=rot, sessions=(sess,))

    with pytest.raises(ValueError, match="started_at cannot be in the future"):
        await start_playtime_session_in_uow(
            uow=uow,
            server_id=100,
            rotation_id=rot.id,
            slot_id=slot_id,
            user_id=1,
            started_at=_utc(7, 1),
            now_utc=_utc(7, 0),
        )

    # Closing slightly earlier than started_at clamps ended_at up to started_at.
    closed = await close_playtime_session_in_uow(
        uow=uow,
        session=sess,
        ended_at=_utc(6, 59),
        end_reason=RotationPlaytimeEndReason.SHIFT_ENDED,
    )
    assert closed.ended_at == _utc(7, 0)
    assert closed.end_reason is RotationPlaytimeEndReason.SHIFT_ENDED


async def test_reconcile_playtime_boundaries_promotes_seamless_continuation_and_resolves_checkin():
    rot = _rotation()
    team = _team(rot.id)
    slot = _slot(rot.id, team.id)
    blocks = (
        _block(rot.id, slot.id, 1, _utc(6, 30), state=RotationBlockState.CONFIRMED),
        _block(rot.id, slot.id, 1, _utc(7, 0), state=RotationBlockState.UNCONFIRMED),
        _block(rot.id, slot.id, 1, _utc(7, 30), state=RotationBlockState.UNCONFIRMED),
    )
    sess = _session(rot.id, slot.id, 1, _utc(6, 30))
    chk = _checkin(rot.id, slot.id, 1, _utc(7, 0), _utc(8, 0), message_id=9111)
    uow = _make_uow(rotation=rot, blocks=blocks, sessions=(sess,), checkins=(chk,))

    res = await reconcile_playtime_boundaries_in_uow(
        uow=uow,
        server_id=100,
        locked_rotation=rot,
        now_utc=_utc(7, 0),
    )
    assert len(res.promoted_blocks) == 2
    assert all(b.state is RotationBlockState.CONFIRMED for b in res.promoted_blocks)
    assert res.resolved_checkin_ids == (chk.id,)
    assert res.resolved_checkin_message_ids == (9111,)
    assert res.closed_sessions == ()
    assert res.started_sessions == ()
    assert (
        SchedulerWakeEffect(
            wake_kind=RotationWakeKind.PLAYTIME_BOUNDARY,
            wake_at_utc=_utc(8, 0),
            rotation_id=rot.id,
        )
        in res.effects
    )
    # Continuation-only promotions keep the existing session open and do not refresh the sticky board.
    assert not any(isinstance(effect, StickyBoardEffect) for effect in res.effects)


async def test_reconcile_playtime_boundaries_close_before_start_and_stint_reset():
    rot = _rotation()
    team = _team(rot.id)
    slot_a = _slot(rot.id, team.id, "Top", 1)
    slot_b = _slot(rot.id, team.id, "Bot", 2)
    call_order: list[str] = []

    blocks = (
        _block(rot.id, slot_a.id, 1, _utc(6, 30), state=RotationBlockState.CONFIRMED),
        _block(rot.id, slot_a.id, 2, _utc(7, 0), state=RotationBlockState.CONFIRMED),
        _block(rot.id, slot_b.id, 3, _utc(6, 30), state=RotationBlockState.CONFIRMED),
        _block(rot.id, slot_b.id, 3, _utc(7, 0), state=RotationBlockState.CONFIRMED, starts_new_stint=True),
    )
    sess_a = _session(rot.id, slot_a.id, 1, _utc(6, 30))
    sess_b = _session(rot.id, slot_b.id, 3, _utc(6, 30))
    uow = _make_uow(rotation=rot, blocks=blocks, sessions=(sess_a, sess_b))

    async def _close(payload):
        call_order.append(f"close:{payload.session_id}")
        orig = next(s for s in (sess_a, sess_b) if s.id == payload.session_id)
        return replace(orig, ended_at=payload.ended_at, end_reason=payload.end_reason)

    async def _start(payload):
        call_order.append(f"start:{payload.slot_id}")
        return _session(payload.rotation_id, payload.slot_id, payload.user_id, payload.started_at)

    uow.playtime.close_session.side_effect = _close
    uow.playtime.start_session.side_effect = _start

    # Late wake at 7:05 must still close ended shifts at natural boundary 7:00.
    res = await reconcile_playtime_boundaries_in_uow(
        uow=uow,
        server_id=100,
        locked_rotation=rot,
        now_utc=_utc(7, 5),
    )
    assert len(res.closed_sessions) == 2
    assert all(s.ended_at == _utc(7, 0) for s in res.closed_sessions)
    assert len(res.started_sessions) == 2
    first_start_idx = next(i for i, item in enumerate(call_order) if item.startswith("start:"))
    assert all(item.startswith("close:") for item in call_order[:first_start_idx])
    assert (
        StickyBoardEffect(
            server_id=100,
            channel_id=rot.channel_id,
            rotation_id=rot.id,
        )
        in res.effects
    )


async def test_reconcile_playtime_boundaries_defers_cross_rotation_user_conflict():
    rot = _rotation()
    team = _team(rot.id)
    slot_a = _slot(rot.id, team.id, "Top", 1)
    slot_b = _slot(rot.id, team.id, "Bot", 2)
    if slot_a.id > slot_b.id:
        slot_a, slot_b = slot_b, slot_a
    blocks = (
        _block(rot.id, slot_a.id, 1, _utc(7, 0), state=RotationBlockState.CONFIRMED),
        _block(rot.id, slot_b.id, 2, _utc(7, 0), state=RotationBlockState.CONFIRMED),
    )
    uow = _make_uow(rotation=rot, blocks=blocks)

    async def _start(payload):
        if payload.slot_id == slot_a.id:
            raise RotationPlaytimeSessionConflictError(
                conflict_kind=RotationExclusivityConflictKind.SERVER_USER,
                slot_id=slot_a.id,
                user_id=1,
            )
        return _session(payload.rotation_id, payload.slot_id, payload.user_id, payload.started_at)

    uow.playtime.start_session.side_effect = _start

    wakes: list[SchedulerWakeEffect] = []
    dispatcher = RotationEffectDispatcher(
        channel_cache=RotationChannelCache(uow_factory=lambda: uow),
        sticky_store=StickyBoardStore(),
        wake_handler=lambda eff: wakes.append(eff),
    )
    res = await reconcile_playtime_boundaries(
        server_id=100,
        rotation_id=rot.id,
        now_utc=_utc(7, 0),
        dispatcher=dispatcher,
        uow_factory=lambda: uow,
    )
    assert res is not None
    assert res.deferred_user_conflict_slot_ids == (slot_a.id,)
    assert len(res.started_sessions) == 1
    assert res.started_sessions[0].slot_id == slot_b.id
    assert any(w.wake_at_utc == _utc(7, 0) and w.wake_kind is RotationWakeKind.PLAYTIME_BOUNDARY for w in wakes)
    assert (
        StickyBoardEffect(
            server_id=100,
            channel_id=rot.channel_id,
            rotation_id=rot.id,
        )
        in res.effects
    )


async def test_reconcile_playtime_boundaries_dispatches_retry_wake_when_all_slots_defer():
    rot = _rotation()
    team = _team(rot.id)
    slot_a = _slot(rot.id, team.id, "Top", 1)
    blocks = (_block(rot.id, slot_a.id, 1, _utc(7, 0), state=RotationBlockState.CONFIRMED),)
    uow = _make_uow(rotation=rot, blocks=blocks)
    uow.playtime.start_session.side_effect = RotationPlaytimeSessionConflictError(
        conflict_kind=RotationExclusivityConflictKind.SERVER_USER,
        slot_id=slot_a.id,
        user_id=1,
    )

    wakes: list[SchedulerWakeEffect] = []
    dispatcher = RotationEffectDispatcher(
        channel_cache=RotationChannelCache(uow_factory=lambda: uow),
        sticky_store=StickyBoardStore(),
        wake_handler=lambda eff: wakes.append(eff),
    )
    res = await reconcile_playtime_boundaries(
        server_id=100,
        rotation_id=rot.id,
        now_utc=_utc(7, 0),
        dispatcher=dispatcher,
        uow_factory=lambda: uow,
    )
    assert res is not None
    assert res.has_changes is False
    assert uow.is_committed is False
    assert res.deferred_user_conflict_slot_ids == (slot_a.id,)
    assert wakes == [
        SchedulerWakeEffect(
            wake_kind=RotationWakeKind.PLAYTIME_BOUNDARY,
            wake_at_utc=_utc(7, 0),
            rotation_id=rot.id,
        )
    ]
    assert not any(isinstance(effect, StickyBoardEffect) for effect in res.effects)


async def test_reconcile_playtime_boundaries_natural_end_does_not_cross_gap_or_stint_reset():
    rot = _rotation()
    team = _team(rot.id)
    slot_gap = _slot(rot.id, team.id, "Top", 1)
    slot_reset = _slot(rot.id, team.id, "Bot", 2)

    # Gap case: held 6:00-7:00, open gap 7:00-7:30, separate block 7:30-8:00; catch-up at 8:05.
    # Reset case: held 6:00-6:30, new stint 6:30-7:00; catch-up at 7:05.
    blocks = (
        _block(rot.id, slot_gap.id, 1, _utc(6, 0), state=RotationBlockState.CONFIRMED),
        _block(rot.id, slot_gap.id, 1, _utc(6, 30), state=RotationBlockState.CONFIRMED),
        _block(rot.id, slot_gap.id, 1, _utc(7, 30), state=RotationBlockState.CONFIRMED),
        _block(rot.id, slot_reset.id, 2, _utc(6, 0), state=RotationBlockState.CONFIRMED),
        _block(rot.id, slot_reset.id, 2, _utc(6, 30), state=RotationBlockState.CONFIRMED, starts_new_stint=True),
    )
    sess_gap = _session(rot.id, slot_gap.id, 1, _utc(6, 0))
    sess_reset = _session(rot.id, slot_reset.id, 2, _utc(6, 0))
    uow = _make_uow(rotation=rot, blocks=blocks, sessions=(sess_gap, sess_reset))

    res = await reconcile_playtime_boundaries_in_uow(
        uow=uow,
        server_id=100,
        locked_rotation=rot,
        now_utc=_utc(8, 5),
    )
    ended_by_user = {session.user_id: session.ended_at for session in res.closed_sessions}
    assert ended_by_user == {1: _utc(7, 0), 2: _utc(6, 30)}


async def test_reconcile_playtime_boundaries_reads_full_24h_retention_window_on_outage():
    rot = _rotation(started_at=_utc(0, 0))
    team = _team(rot.id)
    slot = _slot(rot.id, team.id, "Top", 1)
    # Session started 20 hours before `now` (past the 18h MAX_SHIFT_SPAN, inside 24h retention).
    session_start = _utc(4, 0)
    catch_up_now = _utc(24, 5)
    block_4am = _block(rot.id, slot.id, 1, session_start, state=RotationBlockState.CONFIRMED)
    sess = _session(rot.id, slot.id, 1, session_start)
    uow = _make_uow(rotation=rot, blocks=(block_4am,), sessions=(sess,))

    res = await reconcile_playtime_boundaries_in_uow(
        uow=uow,
        server_id=100,
        locked_rotation=rot,
        now_utc=catch_up_now,
    )
    get_blocks_payload = uow.schedule.get_blocks.await_args.args[0]
    assert get_blocks_payload.start_utc <= session_start
    assert len(res.closed_sessions) == 1
    assert res.closed_sessions[0].ended_at == _utc(4, 30)


async def test_reconcile_playtime_boundaries_closes_pre_gap_and_pre_reset_sessions_on_catchup():
    rot = _rotation()
    team = _team(rot.id)
    slot_gap = _slot(rot.id, team.id, "Top", 1)
    slot_reset = _slot(rot.id, team.id, "Bot", 2)

    # Gap slot: Alice holds 6:00-6:30, 6:30-7:00 is OPEN, Alice holds 7:00-7:30 (CONFIRMED)
    # followed by 7:30-8:00 (UNCONFIRMED). Catch-up at 7:05 must close the 6:00 session at 6:30,
    # open a fresh session at 7:00, and NOT promote 7:30 via the stale 6:00 session.
    # Reset slot: Bob holds 6:00-6:30, then 6:30-7:00 (starts_new_stint=True), then 7:00-7:30.
    blocks = (
        _block(rot.id, slot_gap.id, 1, _utc(6, 0), state=RotationBlockState.CONFIRMED),
        _block(rot.id, slot_gap.id, 1, _utc(7, 0), state=RotationBlockState.CONFIRMED),
        _block(rot.id, slot_gap.id, 1, _utc(7, 30), state=RotationBlockState.UNCONFIRMED),
        _block(rot.id, slot_reset.id, 2, _utc(6, 0), state=RotationBlockState.CONFIRMED),
        _block(rot.id, slot_reset.id, 2, _utc(6, 30), state=RotationBlockState.CONFIRMED, starts_new_stint=True),
        _block(rot.id, slot_reset.id, 2, _utc(7, 0), state=RotationBlockState.CONFIRMED),
    )
    sess_gap = _session(rot.id, slot_gap.id, 1, _utc(6, 0))
    sess_reset = _session(rot.id, slot_reset.id, 2, _utc(6, 0))
    uow = _make_uow(rotation=rot, blocks=blocks, sessions=(sess_gap, sess_reset))

    res = await reconcile_playtime_boundaries_in_uow(
        uow=uow,
        server_id=100,
        locked_rotation=rot,
        now_utc=_utc(7, 5),
    )
    assert res.promoted_blocks == ()
    assert {s.user_id: s.ended_at for s in res.closed_sessions} == {1: _utc(6, 30), 2: _utc(6, 30)}
    assert {s.user_id: s.started_at for s in res.started_sessions} == {1: _utc(7, 0), 2: _utc(7, 0)}


async def test_reconcile_playtime_boundaries_does_not_promote_across_broken_gap():
    rot = _rotation()
    team = _team(rot.id)
    slot = _slot(rot.id, team.id, "Top", 1)
    # Session started at 6:00, gap at 6:30-7:00, 7:00-7:30 CONFIRMED, 7:30-8:00 UNCONFIRMED.
    # Catch-up at 7:35 must close the stale 6:00 session at 6:30 and NOT promote 7:30 via Phase 1.
    blocks = (
        _block(rot.id, slot.id, 1, _utc(6, 0), state=RotationBlockState.CONFIRMED),
        _block(rot.id, slot.id, 1, _utc(7, 0), state=RotationBlockState.CONFIRMED),
        _block(rot.id, slot.id, 1, _utc(7, 30), state=RotationBlockState.UNCONFIRMED),
    )
    sess = _session(rot.id, slot.id, 1, _utc(6, 0))
    uow = _make_uow(rotation=rot, blocks=blocks, sessions=(sess,))

    res = await reconcile_playtime_boundaries_in_uow(
        uow=uow,
        server_id=100,
        locked_rotation=rot,
        now_utc=_utc(7, 35),
    )
    assert res.promoted_blocks == ()
    assert len(res.closed_sessions) == 1
    assert res.closed_sessions[0].ended_at == _utc(6, 30)
    assert res.started_sessions == ()
    assert (
        StickyBoardEffect(
            server_id=100,
            channel_id=rot.channel_id,
            rotation_id=rot.id,
        )
        in res.effects
    )


async def test_reconcile_playtime_boundaries_reads_past_24h_before_pruning():
    rot = _rotation(started_at=_utc(0, 0))
    team = _team(rot.id)
    slot = _slot(rot.id, team.id, "Top", 1)
    session_start = _utc(0, 0)
    catch_up_now = _utc(26, 5)
    block_0am = _block(rot.id, slot.id, 1, session_start, state=RotationBlockState.CONFIRMED)
    sess = _session(rot.id, slot.id, 1, session_start)
    uow = _make_uow(rotation=rot, blocks=(block_0am,), sessions=(sess,))

    res = await reconcile_playtime_boundaries_in_uow(
        uow=uow,
        server_id=100,
        locked_rotation=rot,
        now_utc=catch_up_now,
    )
    get_blocks_payload = uow.schedule.get_blocks.await_args.args[0]
    assert get_blocks_payload.start_utc == session_start
    assert len(res.closed_sessions) == 1
    assert res.closed_sessions[0].ended_at == _utc(0, 30)


async def test_reconcile_playtime_boundaries_validates_now_utc_upfront_on_stopped():
    stopped = _rotation(status=RotationStatus.STOPPED)
    uow = _make_uow(rotation=stopped)
    with pytest.raises(TypeError, match="Expected datetime"):
        await reconcile_playtime_boundaries_in_uow(
            uow=uow,
            server_id=100,
            locked_rotation=stopped,
            now_utc="2026-12-22T06:00:00Z",  # type: ignore[arg-type]
        )


async def test_reconcile_playtime_boundaries_populates_effect_result_on_committed_and_deferred_paths():
    # Committed path: failing sticky_handler is surfaced on result.effect_result.
    rot = _rotation()
    team = _team(rot.id)
    slot_a = _slot(rot.id, team.id, "Top", 1)
    blocks = (_block(rot.id, slot_a.id, 1, _utc(7, 0), state=RotationBlockState.CONFIRMED),)
    committed_uow = _make_uow(rotation=rot, blocks=blocks)
    committed_dispatcher = RotationEffectDispatcher(
        channel_cache=RotationChannelCache(uow_factory=lambda: committed_uow),
        sticky_store=StickyBoardStore(),
        sticky_handler=AsyncMock(side_effect=RuntimeError("discord sticky failure")),
    )
    committed_res = await reconcile_playtime_boundaries(
        server_id=100,
        rotation_id=rot.id,
        now_utc=_utc(7, 0),
        dispatcher=committed_dispatcher,
        uow_factory=lambda: committed_uow,
    )
    assert committed_res is not None
    assert committed_res.has_changes is True
    assert committed_res.effect_result is not None
    assert committed_res.effect_result.ok is False
    assert len(committed_res.effect_result.failures) == 1
    assert isinstance(committed_res.effect_result.failures[0].effect, StickyBoardEffect)

    # All-slots-deferred path: failing wake_handler is surfaced on result.effect_result.
    deferred_uow = _make_uow(rotation=rot, blocks=blocks)
    deferred_uow.playtime.start_session.side_effect = RotationPlaytimeSessionConflictError(
        conflict_kind=RotationExclusivityConflictKind.SERVER_USER,
        slot_id=slot_a.id,
        user_id=1,
    )
    deferred_dispatcher = RotationEffectDispatcher(
        channel_cache=RotationChannelCache(uow_factory=lambda: deferred_uow),
        sticky_store=StickyBoardStore(),
        wake_handler=AsyncMock(side_effect=RuntimeError("wake dispatch failure")),
    )
    deferred_res = await reconcile_playtime_boundaries(
        server_id=100,
        rotation_id=rot.id,
        now_utc=_utc(7, 0),
        dispatcher=deferred_dispatcher,
        uow_factory=lambda: deferred_uow,
    )
    assert deferred_res is not None
    assert deferred_res.has_changes is False
    assert deferred_res.effect_result is not None
    assert deferred_res.effect_result.ok is False
    assert len(deferred_res.effect_result.failures) == 1
    assert isinstance(deferred_res.effect_result.failures[0].effect, SchedulerWakeEffect)
