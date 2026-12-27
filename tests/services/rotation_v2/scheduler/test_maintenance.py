"""Unit tests for `services.rotation_v2.scheduler.maintenance`."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from data.rotation_v2.cache import RotationChannelCache
from data.rotation_v2.constants import RotationBlockState, RotationStatus
from data.rotation_v2.types import RotationPlaytimeSessionRecord, RotationPruneResult
from services.rotation_v2.constants import (
    BLOCK_RETENTION_HOURS,
    OPT_OUT_RETENTION_HOURS,
    PLAYTIME_SESSION_RETENTION_DAYS,
    TERMINAL_CHECKIN_RETENTION_HOURS,
    TERMINAL_FILL_RETENTION_HOURS,
)
from services.rotation_v2.effects import RotationEffectDispatcher, StickyBoardEffect
from services.rotation_v2.scheduler import maintenance as maint_mod
from services.rotation_v2.scheduler.maintenance import (
    build_prune_history_input,
    load_sticky_board_snapshot,
    prune_rotation_history,
    recover_running_rotations_on_startup,
    set_sticky_board_message_id,
)
from services.rotation_v2.sticky import StickyBoardStore
from tests.services.rotation_v2.shift_fakes import (
    build_shift_uow_factory,
    make_block,
    make_rotation,
    make_slot,
    make_team,
    utc_at,
)


def test_build_prune_history_input_floors_grid_cutoffs():
    off_grid_now = datetime(2026, 12, 23, 0, 0, 1, tzinfo=UTC)
    payload = build_prune_history_input(now_utc=off_grid_now)
    expected_floor = datetime(2026, 12, 23, 0, 0, 0, tzinfo=UTC)

    assert payload.curr_time == off_grid_now
    assert payload.blocks_before_utc == expected_floor - timedelta(hours=BLOCK_RETENTION_HOURS)
    assert payload.opt_outs_before_utc == expected_floor - timedelta(hours=OPT_OUT_RETENTION_HOURS)
    assert payload.checkins_before_utc == off_grid_now - timedelta(hours=TERMINAL_CHECKIN_RETENTION_HOURS)
    assert payload.fills_before_utc == off_grid_now - timedelta(hours=TERMINAL_FILL_RETENTION_HOURS)
    assert payload.playtime_sessions_before_utc == off_grid_now - timedelta(days=PLAYTIME_SESSION_RETENTION_DAYS)


async def test_prune_rotation_history_commits_and_returns_summary():
    prune_result = RotationPruneResult(
        deleted_blocks_count=10,
        deleted_checkins_count=3,
        deleted_fill_requests_count=2,
        deleted_opt_outs_count=4,
        deleted_playtime_sessions_count=6,
    )
    uow_factory, state = build_shift_uow_factory(rotation=None, prune_result=prune_result)
    summary = await prune_rotation_history(now_utc=utc_at(12, 17), uow_factory=uow_factory)

    assert state["commits"] == 1
    assert summary.total_deleted == 25
    assert summary.result == prune_result
    assert state["last_prune_payload"].blocks_before_utc == utc_at(12, 0) - timedelta(hours=BLOCK_RETENTION_HOURS)


async def test_load_sticky_board_snapshot_covers_missing_stopped_and_running():
    missing_uow, _ = build_shift_uow_factory(rotation=None)
    assert await load_sticky_board_snapshot(server_id=100, rotation_id=uuid4(), uow_factory=missing_uow) is None

    stopped = make_rotation(status=RotationStatus.STOPPED)
    stopped_uow, _ = build_shift_uow_factory(rotation=stopped)
    stopped_snap = await load_sticky_board_snapshot(server_id=100, rotation_id=stopped.id, uow_factory=stopped_uow)
    assert stopped_snap is not None
    assert stopped_snap.should_display is False

    rot = make_rotation()
    team_1 = make_team(rot.id, "Team 1", sort_order=1)
    team_2 = make_team(rot.id, "Team 2", sort_order=2)
    slot_1 = make_slot(rot.id, team_1.id, "Top", sort_order=1)
    slot_2 = make_slot(rot.id, team_2.id, "Bot", sort_order=1)
    # Slot 1 is occupied right now; Slot 2 is OPEN -> 1 claimable gap.
    blocks = [make_block(rot.id, slot_1.id, 10, utc_at(6, 0), state=RotationBlockState.CONFIRMED)]
    uow_factory, _ = build_shift_uow_factory(
        rotation=rot,
        teams=(team_1, team_2),
        slots=(slot_1, slot_2),
        blocks=blocks,
    )
    snap = await load_sticky_board_snapshot(
        server_id=100, rotation_id=rot.id, now_utc=utc_at(6, 5), uow_factory=uow_factory
    )
    assert snap is not None
    assert snap.should_display is True
    assert snap.has_multiple_teams is True
    assert len(snap.claimable_gaps) == 1
    assert snap.claimable_gaps[0].slot_id == slot_2.id


async def test_set_sticky_board_message_id_race_guards():
    rot = make_rotation(channel_id=200)
    uow_factory, state = build_shift_uow_factory(rotation=rot)

    # Set on running rotation matching expected channel.
    updated = await set_sticky_board_message_id(
        server_id=100,
        rotation_id=rot.id,
        sticky_message_id=9001,
        expected_channel_id=200,
        now_utc=utc_at(6, 0),
        uow_factory=uow_factory,
    )
    assert updated is not None and updated.sticky_message_id == 9001
    assert state["commits"] == 1

    # No-op when value unchanged.
    noop = await set_sticky_board_message_id(
        server_id=100,
        rotation_id=rot.id,
        sticky_message_id=9001,
        now_utc=utc_at(6, 1),
        uow_factory=uow_factory,
    )
    assert noop is not None and noop.sticky_message_id == 9001
    assert state["commits"] == 1

    # Refuse overwrite when channel moved.
    moved = await set_sticky_board_message_id(
        server_id=100,
        rotation_id=rot.id,
        sticky_message_id=9002,
        expected_channel_id=999,
        now_utc=utc_at(6, 2),
        uow_factory=uow_factory,
    )
    assert moved is not None and moved.sticky_message_id == 9001
    assert state["commits"] == 1

    # Refuse repost overwrite when expected_sticky_message_id does not match.
    stale_repost = await set_sticky_board_message_id(
        server_id=100,
        rotation_id=rot.id,
        sticky_message_id=9002,
        expected_sticky_message_id=8888,
        now_utc=utc_at(6, 2),
        uow_factory=uow_factory,
    )
    assert stale_repost is not None and stale_repost.sticky_message_id == 9001
    assert state["commits"] == 1

    # Repost overwrite succeeds when expected_sticky_message_id matches.
    reposted = await set_sticky_board_message_id(
        server_id=100,
        rotation_id=rot.id,
        sticky_message_id=9002,
        expected_sticky_message_id=9001,
        now_utc=utc_at(6, 2),
        uow_factory=uow_factory,
    )
    assert reposted is not None and reposted.sticky_message_id == 9002
    assert state["commits"] == 2

    # Refuse clear when channel moved.
    moved_clear = await set_sticky_board_message_id(
        server_id=100,
        rotation_id=rot.id,
        sticky_message_id=None,
        expected_channel_id=999,
        now_utc=utc_at(6, 3),
        uow_factory=uow_factory,
    )
    assert moved_clear is not None and moved_clear.sticky_message_id == 9002
    assert state["commits"] == 2

    # Refuse clear when expected_sticky_message_id does not match.
    stale_clear = await set_sticky_board_message_id(
        server_id=100,
        rotation_id=rot.id,
        sticky_message_id=None,
        expected_sticky_message_id=8888,
        now_utc=utc_at(6, 3),
        uow_factory=uow_factory,
    )
    assert stale_clear is not None and stale_clear.sticky_message_id == 9002
    assert state["commits"] == 2

    # Refuse initial NULL-expected CAS when a sticky message ID already exists.
    non_null_cas = await set_sticky_board_message_id(
        server_id=100,
        rotation_id=rot.id,
        sticky_message_id=9005,
        expected_sticky_message_id=None,
        now_utc=utc_at(6, 4),
        uow_factory=uow_factory,
    )
    assert non_null_cas is not None and non_null_cas.sticky_message_id == 9002
    assert state["commits"] == 2

    # Clear succeeds when both expected IDs match.
    cleared = await set_sticky_board_message_id(
        server_id=100,
        rotation_id=rot.id,
        sticky_message_id=None,
        expected_channel_id=200,
        expected_sticky_message_id=9002,
        now_utc=utc_at(6, 4),
        uow_factory=uow_factory,
    )
    assert cleared is not None and cleared.sticky_message_id is None
    assert state["commits"] == 3

    # NULL-expected CAS succeeds when sticky_message_id is currently NULL.
    created_cas = await set_sticky_board_message_id(
        server_id=100,
        rotation_id=rot.id,
        sticky_message_id=9006,
        expected_channel_id=200,
        expected_sticky_message_id=None,
        now_utc=utc_at(6, 4),
        uow_factory=uow_factory,
    )
    assert created_cas is not None and created_cas.sticky_message_id == 9006
    assert state["commits"] == 4

    # Invalid expected_sticky_message_id snowflake is rejected before opening a UoW.
    with pytest.raises(ValueError, match="expected_sticky_message_id"):
        await set_sticky_board_message_id(
            server_id=100,
            rotation_id=rot.id,
            sticky_message_id=9007,
            expected_sticky_message_id=0,
            uow_factory=uow_factory,
        )

    # Refuse set when stopped.
    stopped = replace(state["rotation"], status=RotationStatus.STOPPED, horizon_end_utc=None, started_at=None)
    state["rotation"] = stopped
    stopped_res = await set_sticky_board_message_id(
        server_id=100,
        rotation_id=stopped.id,
        sticky_message_id=9003,
        now_utc=utc_at(6, 5),
        uow_factory=uow_factory,
    )
    assert stopped_res is not None and stopped_res.sticky_message_id == 9006
    assert state["commits"] == 4

    # Deleted rotation returns None.
    empty_uow, _ = build_shift_uow_factory(rotation=None)
    assert (
        await set_sticky_board_message_id(
            server_id=100,
            rotation_id=uuid4(),
            sticky_message_id=9004,
            uow_factory=empty_uow,
        )
        is None
    )


async def test_recover_running_rotations_on_startup_empty():
    uow_factory, _ = build_shift_uow_factory(rotation=None)
    result = await recover_running_rotations_on_startup(now_utc=utc_at(7, 0), uow_factory=uow_factory)
    assert result.running_rotations_checked == 0
    assert result.rehydrated_sticky_states == ()
    assert result.sticky_effects == ()
    assert result.playtime_results == ()
    assert result.has_failures is False


async def test_recover_running_rotations_on_startup_all_four_sticky_cases_and_playtime():
    # 1. has sticky msg + has gaps -> rehydrate + refresh effect
    rot_rehydrate = replace(make_rotation(channel_id=201, alias="r1"), sticky_message_id=1001)
    # 2. no sticky msg + has gaps -> create effect
    rot_create = replace(make_rotation(channel_id=202, alias="r2"), sticky_message_id=None)
    # 3. has sticky msg + no gaps -> delete from store + remove effect
    rot_remove = replace(make_rotation(channel_id=203, alias="r3"), sticky_message_id=1003)
    # 4. no sticky msg + no gaps -> no effect
    rot_clean = replace(make_rotation(channel_id=204, alias="r4"), sticky_message_id=None)

    t1, t2, t3, t4 = (
        make_team(rot_rehydrate.id),
        make_team(rot_create.id),
        make_team(rot_remove.id),
        make_team(rot_clean.id),
    )
    s1 = make_slot(rot_rehydrate.id, t1.id)
    s2 = make_slot(rot_create.id, t2.id)
    s3 = make_slot(rot_remove.id, t3.id)
    s4 = make_slot(rot_clean.id, t4.id)

    # rot_remove and rot_clean are occupied for the entire imminent window [6:30, 7:00) so no gaps exist.
    # Also include an ended session on s3 at 6:00-6:30 + new stint at 6:30 to verify playtime catch-up.
    blocks = [
        make_block(rot_remove.id, s3.id, 10, utc_at(6, 0), state=RotationBlockState.CONFIRMED),
        make_block(rot_remove.id, s3.id, 10, utc_at(6, 30), state=RotationBlockState.CONFIRMED, starts_new_stint=True),
        make_block(rot_clean.id, s4.id, 11, utc_at(6, 30), state=RotationBlockState.CONFIRMED),
    ]
    stale_sess = RotationPlaytimeSessionRecord(
        id=uuid4(),
        rotation_id=rot_remove.id,
        server_id=100,
        slot_id=s3.id,
        user_id=10,
        started_at=utc_at(6, 0),
        ended_at=None,
        end_reason=None,
        created_at=utc_at(6, 0),
    )

    uow_factory, state = build_shift_uow_factory(
        rotation=rot_rehydrate,
        other_rotations=(rot_create, rot_remove, rot_clean),
        teams=(t1,),
        other_teams=(t2, t3, t4),
        slots=(s1,),
        other_slots=(s2, s3, s4),
        blocks=blocks,
        sessions=[stale_sess],
    )
    sticky_store = StickyBoardStore()
    dispatched_sticky: list[StickyBoardEffect] = []

    async def _sticky_handler(effect: StickyBoardEffect) -> None:
        dispatched_sticky.append(effect)

    dispatcher = RotationEffectDispatcher(
        channel_cache=RotationChannelCache(uow_factory=uow_factory),
        sticky_store=sticky_store,
        sticky_handler=_sticky_handler,
    )

    recovery = await recover_running_rotations_on_startup(
        now_utc=utc_at(6, 35),
        sticky_store=sticky_store,
        dispatcher=dispatcher,
        uow_factory=uow_factory,
    )

    assert recovery.running_rotations_checked == 4
    assert recovery.has_failures is False
    assert state["sessions"][stale_sess.id].ended_at == utc_at(6, 30)
    assert len(recovery.rehydrated_sticky_states) == 1
    assert recovery.rehydrated_sticky_states[0].rotation_id == rot_rehydrate.id
    assert sticky_store.peek_by_rotation(rotation_id=rot_rehydrate.id) is not None
    assert sticky_store.peek_by_rotation(rotation_id=rot_create.id) is None
    assert sticky_store.peek_by_rotation(rotation_id=rot_remove.id) is None
    assert sticky_store.peek_by_rotation(rotation_id=rot_clean.id) is None

    # Exactly 3 sticky effects emitted once each (no duplicate from playtime reconciliation).
    expected_effects = {
        StickyBoardEffect(
            server_id=100, channel_id=201, rotation_id=rot_rehydrate.id, remove=False, sticky_message_id=1001
        ),
        StickyBoardEffect(
            server_id=100, channel_id=202, rotation_id=rot_create.id, remove=False, sticky_message_id=None
        ),
        StickyBoardEffect(
            server_id=100, channel_id=203, rotation_id=rot_remove.id, remove=True, sticky_message_id=1003
        ),
    }
    assert len(recovery.sticky_effects) == 3
    assert set(recovery.sticky_effects) == expected_effects
    assert len(dispatched_sticky) == 3
    assert set(dispatched_sticky) == expected_effects


async def test_recover_running_rotations_isolates_sticky_failure(monkeypatch):
    rot_a = make_rotation(channel_id=201, alias="r1")
    rot_b = make_rotation(channel_id=202, alias="r2")
    uow_factory, _ = build_shift_uow_factory(rotation=rot_a, other_rotations=(rot_b,))

    real_load = maint_mod.load_sticky_board_snapshot

    async def _flaky_load(**kwargs):
        if kwargs["rotation_id"] == rot_a.id:
            raise RuntimeError("snapshot error")
        return await real_load(**kwargs)

    monkeypatch.setattr(maint_mod, "load_sticky_board_snapshot", AsyncMock(side_effect=_flaky_load))
    recovery = await recover_running_rotations_on_startup(
        now_utc=utc_at(6, 35),
        sticky_store=StickyBoardStore(),
        uow_factory=uow_factory,
    )
    assert recovery.failed_rotation_ids == (rot_a.id,)
    assert recovery.has_failures is True


async def test_prune_rotation_history_preserves_open_session_blocks_across_outage():
    rot = make_rotation(horizon_end_utc=utc_at(36, 0), started_at=utc_at(0, 0))
    team = make_team(rot.id)
    slot_1 = make_slot(rot.id, team.id, "Top", sort_order=1)
    slot_2 = make_slot(rot.id, team.id, "Bot", sort_order=2)
    open_session = RotationPlaytimeSessionRecord(
        id=uuid4(),
        rotation_id=rot.id,
        server_id=100,
        slot_id=slot_1.id,
        user_id=10,
        started_at=utc_at(0, 5),
        ended_at=None,
        end_reason=None,
        created_at=utc_at(0, 5),
    )
    blocks = [
        # Strictly before the open session's floored start: safe to prune.
        make_block(rot.id, slot_1.id, 10, utc_at(-1, 30), state=RotationBlockState.CONFIRMED),
        # Needed by the open session even after a >24h outage (gap begins at 01:30).
        make_block(rot.id, slot_1.id, 10, utc_at(0, 0), state=RotationBlockState.CONFIRMED),
        make_block(rot.id, slot_1.id, 10, utc_at(0, 30), state=RotationBlockState.CONFIRMED),
        make_block(rot.id, slot_1.id, 10, utc_at(1, 0), state=RotationBlockState.CONFIRMED),
        # Unrelated old block on another slot: safe to prune.
        make_block(rot.id, slot_2.id, 11, utc_at(2, 0), state=RotationBlockState.CONFIRMED),
    ]
    uow_factory, state = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot_1, slot_2),
        blocks=blocks,
        sessions=[open_session],
    )

    now_after_outage = utc_at(30, 0)
    summary = await prune_rotation_history(now_utc=now_after_outage, uow_factory=uow_factory)
    assert summary.result.deleted_blocks_count == 2
    assert set(state["blocks"].keys()) == {
        (slot_1.id, utc_at(0, 0)),
        (slot_1.id, utc_at(0, 30)),
        (slot_1.id, utc_at(1, 0)),
    }

    recovery = await recover_running_rotations_on_startup(
        now_utc=now_after_outage,
        sticky_store=StickyBoardStore(),
        uow_factory=uow_factory,
    )
    assert recovery.has_failures is False
    # Continuity traces all 3 held blocks and closes at the actual gap (01:30) instead of 00:05.
    assert state["sessions"][open_session.id].ended_at == utc_at(1, 30)


async def test_recover_running_rotations_reports_effect_dispatch_failures():
    rot = make_rotation(channel_id=201, alias="r1")
    team = make_team(rot.id)
    slot = make_slot(rot.id, team.id)
    uow_factory, _ = build_shift_uow_factory(rotation=rot, teams=(team,), slots=(slot,))
    sticky_store = StickyBoardStore()

    async def _failing_sticky_handler(_effect: StickyBoardEffect) -> None:
        raise RuntimeError("discord 503")

    dispatcher = RotationEffectDispatcher(
        channel_cache=RotationChannelCache(uow_factory=uow_factory),
        sticky_store=sticky_store,
        sticky_handler=_failing_sticky_handler,
    )
    recovery = await recover_running_rotations_on_startup(
        now_utc=utc_at(6, 35),
        sticky_store=sticky_store,
        dispatcher=dispatcher,
        uow_factory=uow_factory,
    )
    assert recovery.effect_result is not None
    assert recovery.effect_result.ok is False
    assert recovery.has_failures is True


async def test_recover_running_rotations_only_rotation_ids_scopes_sticky_effects():
    rot_a = make_rotation(channel_id=201, alias="r1")
    rot_b = make_rotation(channel_id=202, alias="r2")
    team_a = make_team(rot_a.id)
    team_b = make_team(rot_b.id)
    slot_a = make_slot(rot_a.id, team_a.id)
    slot_b = make_slot(rot_b.id, team_b.id)
    uow_factory, _ = build_shift_uow_factory(
        rotation=rot_a,
        other_rotations=(rot_b,),
        teams=(team_a,),
        other_teams=(team_b,),
        slots=(slot_a,),
        other_slots=(slot_b,),
    )
    sticky_store = StickyBoardStore()
    dispatched_sticky: list[StickyBoardEffect] = []

    async def _sticky_handler(effect: StickyBoardEffect) -> None:
        dispatched_sticky.append(effect)

    dispatcher = RotationEffectDispatcher(
        channel_cache=RotationChannelCache(uow_factory=uow_factory),
        sticky_store=sticky_store,
        sticky_handler=_sticky_handler,
    )

    empty_recovery = await recover_running_rotations_on_startup(
        now_utc=utc_at(6, 35),
        only_rotation_ids=(),
        sticky_store=sticky_store,
        dispatcher=dispatcher,
        uow_factory=uow_factory,
    )
    assert empty_recovery.running_rotations_checked == 0
    assert dispatched_sticky == []

    recovery = await recover_running_rotations_on_startup(
        now_utc=utc_at(6, 35),
        only_rotation_ids=(rot_a.id,),
        sticky_store=sticky_store,
        dispatcher=dispatcher,
        uow_factory=uow_factory,
    )
    assert recovery.running_rotations_checked == 1
    assert recovery.has_failures is False
    assert [effect.rotation_id for effect in recovery.sticky_effects] == [rot_a.id]
    assert [effect.rotation_id for effect in dispatched_sticky] == [rot_a.id]


async def test_recover_running_rotations_only_rotation_ids_refreshes_changed_sibling():
    rot_a = make_rotation(channel_id=201, alias="r1")
    rot_b = replace(make_rotation(channel_id=202, alias="r2"), sticky_message_id=2002)
    team_a = make_team(rot_a.id)
    team_b = make_team(rot_b.id)
    slot_a = make_slot(rot_a.id, team_a.id)
    slot_b = make_slot(rot_b.id, team_b.id)
    # Confirmed block on sibling rot_b opens a playtime session in Phase 2 (emitting a StickyBoardEffect)
    # and leaves no claimable gaps at 6:35, so rot_b's stale sticky board must be removed in Phase 3.
    blocks = [make_block(rot_b.id, slot_b.id, 11, utc_at(6, 30), state=RotationBlockState.CONFIRMED)]
    uow_factory, _ = build_shift_uow_factory(
        rotation=rot_a,
        other_rotations=(rot_b,),
        teams=(team_a,),
        other_teams=(team_b,),
        slots=(slot_a,),
        other_slots=(slot_b,),
        blocks=blocks,
    )
    sticky_store = StickyBoardStore()
    dispatched_sticky: list[StickyBoardEffect] = []

    async def _sticky_handler(effect: StickyBoardEffect) -> None:
        dispatched_sticky.append(effect)

    dispatcher = RotationEffectDispatcher(
        channel_cache=RotationChannelCache(uow_factory=uow_factory),
        sticky_store=sticky_store,
        sticky_handler=_sticky_handler,
    )

    recovery = await recover_running_rotations_on_startup(
        now_utc=utc_at(6, 35),
        only_rotation_ids=(rot_a.id,),
        sticky_store=sticky_store,
        dispatcher=dispatcher,
        uow_factory=uow_factory,
    )
    assert recovery.running_rotations_checked == 2
    assert recovery.has_failures is False
    expected = {
        StickyBoardEffect(server_id=100, channel_id=201, rotation_id=rot_a.id, remove=False, sticky_message_id=None),
        StickyBoardEffect(server_id=100, channel_id=202, rotation_id=rot_b.id, remove=True, sticky_message_id=2002),
    }
    assert set(recovery.sticky_effects) == expected
    assert set(dispatched_sticky) == expected
