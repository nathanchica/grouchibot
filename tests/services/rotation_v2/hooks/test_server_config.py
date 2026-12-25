"""Unit tests for Discord-free rotation v2 server blocked-role config hook reconciler."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from data.rotation_v2.constants import (
    RotationBlockSource,
    RotationBlockState,
    RotationStatus,
)
from services.rotation_v2.constants import RotationMemberRemoveReason
from services.rotation_v2.eligibility import ServerMembershipSnapshot
from services.rotation_v2.hooks import common as hooks_common_mod
from services.rotation_v2.hooks import server_config as server_config_mod
from services.rotation_v2.hooks.server_config import reconcile_server_config_update
from services.rotation_v2.members import RemoveMemberResult
from services.rotation_v2.scheduling import ScheduleFillResult
from tests.services.rotation_v2.hooks.helpers import make_member
from tests.services.rotation_v2.shift_fakes import (
    build_shift_uow_factory,
    make_block,
    make_candidate_loader,
    make_rotation,
    make_slot,
    make_team,
    utc_at,
)


def _stub_server_config(monkeypatch: pytest.MonkeyPatch, *, blocked_role_ids: tuple[int, ...] = ()) -> AsyncMock:
    mock = AsyncMock(return_value=SimpleNamespace(blocked_role_ids=frozenset(blocked_role_ids)))
    monkeypatch.setattr(server_config_mod, "get_server_config", mock)
    return mock


async def test_reconcile_server_config_update_evicts_blocked_and_refills_unblocked(
    monkeypatch: pytest.MonkeyPatch,
):
    now = utc_at(6, 10)
    rot = make_rotation(
        server_id=100, status=RotationStatus.RUNNING, started_at=utc_at(4, 0), horizon_end_utc=utc_at(10, 0)
    )
    team = make_team(rot.id)
    slot = make_slot(rot.id, team.id)
    # User 10 and non-roster holder 30 both hold blocked role 999; user 20 is clean.
    b_10 = make_block(
        rot.id, slot.id, 10, utc_at(8, 0), source=RotationBlockSource.AUTO, state=RotationBlockState.UNCONFIRMED
    )
    b_30 = make_block(
        rot.id, slot.id, 30, utc_at(8, 30), source=RotationBlockSource.MANUAL, state=RotationBlockState.UNCONFIRMED
    )
    uow_factory, state = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=(make_member(rot.id, 10), make_member(rot.id, 20)),
        blocks=[b_10, b_30],
    )
    _stub_server_config(monkeypatch, blocked_role_ids=(999,))
    membership = ServerMembershipSnapshot(
        server_id=100,
        is_complete=True,
        member_role_ids_by_user={
            10: frozenset({999}),
            20: frozenset({1}),
            30: frozenset({999}),
        },
    )
    loader = make_candidate_loader(user_ids=(20,), avail_start=utc_at(8, 0), avail_end=utc_at(9, 0))

    summary = await reconcile_server_config_update(
        server_id=100,
        now_utc=now,
        membership=membership,
        uow_factory=uow_factory,
        candidate_loader=loader,
    )
    assert summary.changed_rotation_ids == (rot.id,)
    assert {ev.removed_user_id for ev in summary.evictions} == {10, 30}
    assert all(ev.reason is RotationMemberRemoveReason.RESTRICTED for ev in summary.evictions)
    assert state["blocks"][(slot.id, utc_at(8, 0))].user_id == 20
    assert state["blocks"][(slot.id, utc_at(8, 30))].user_id == 20

    # When blocked roles are cleared (no evictions), running rotations refill open future blocks.
    _stub_server_config(monkeypatch, blocked_role_ids=())
    refill_result = ScheduleFillResult(
        rotation=rot,
        written_blocks=(),
        open_blocks=(),
        horizon_end_utc=utc_at(10, 0),
    )
    fill_mock = AsyncMock(return_value=refill_result)
    monkeypatch.setattr(server_config_mod, "fill_open_blocks_for_rotation", fill_mock)
    summary_clear = await reconcile_server_config_update(
        server_id=100,
        now_utc=now,
        membership=membership,
        uow_factory=uow_factory,
        candidate_loader=loader,
    )
    fill_mock.assert_awaited_once()
    assert summary_clear.recomputed_rotation_ids == (rot.id,)
    assert summary_clear.changed_rotation_ids == ()


async def test_reconcile_server_config_skips_when_blocked_roles_without_membership(monkeypatch: pytest.MonkeyPatch):
    _stub_server_config(monkeypatch, blocked_role_ids=(999,))
    fill_mock = AsyncMock()
    monkeypatch.setattr(server_config_mod, "fill_open_blocks_for_rotation", fill_mock)
    uow_factory = AsyncMock()

    summary = await reconcile_server_config_update(
        server_id=100,
        now_utc=utc_at(6, 10),
        membership=None,
        uow_factory=uow_factory,
    )
    assert not summary.has_changes
    uow_factory.assert_not_called()
    fill_mock.assert_not_awaited()


async def test_reconcile_server_config_refills_when_eviction_had_no_future_fill(monkeypatch: pytest.MonkeyPatch):
    now = utc_at(6, 10)
    rot = make_rotation(
        server_id=100,
        status=RotationStatus.RUNNING,
        started_at=utc_at(4, 0),
        horizon_end_utc=utc_at(10, 0),
    )
    uow_factory, _ = build_shift_uow_factory(rotation=rot, members=(make_member(rot.id, 10), make_member(rot.id, 20)))
    _stub_server_config(monkeypatch, blocked_role_ids=(999,))
    membership = ServerMembershipSnapshot(
        server_id=100,
        is_complete=True,
        member_role_ids_by_user={10: frozenset({999}), 20: frozenset()},
    )
    # Eviction vacated only an imminent block so fill_result is None.
    evict_mock = AsyncMock(
        return_value=RemoveMemberResult(
            rotation=rot,
            removed_user_id=10,
            reason=RotationMemberRemoveReason.RESTRICTED,
            self_removed=False,
            removed_from_roster=False,
            removed_priority_slot_ids=(),
            cleared_seed_slot_ids=(),
            vacated_blocks=(),
            closed_sessions=(),
            cancelled_checkin_ids=(),
            cancelled_checkin_message_ids=(),
            cancelled_fill_ids=(),
            cancelled_fill_message_ids=(),
            fill_result=None,
        )
    )
    monkeypatch.setattr(hooks_common_mod, "evict_member_from_rotation", evict_mock)
    fill_mock = AsyncMock(
        return_value=ScheduleFillResult(
            rotation=rot,
            written_blocks=(),
            open_blocks=(),
            horizon_end_utc=utc_at(10, 0),
        )
    )
    monkeypatch.setattr(server_config_mod, "fill_open_blocks_for_rotation", fill_mock)

    summary = await reconcile_server_config_update(
        server_id=100,
        now_utc=now,
        membership=membership,
        uow_factory=uow_factory,
    )
    evict_mock.assert_awaited_once()
    fill_mock.assert_awaited_once()
    assert summary.recomputed_rotation_ids == (rot.id,)
    assert summary.changed_rotation_ids == (rot.id,)


async def test_reconcile_server_config_empty_blocked_roles_skips_roster_scan(monkeypatch: pytest.MonkeyPatch):
    now = utc_at(6, 10)
    rot = make_rotation(
        server_id=100,
        status=RotationStatus.RUNNING,
        started_at=utc_at(4, 0),
        horizon_end_utc=utc_at(10, 0),
    )
    base_factory, _ = build_shift_uow_factory(rotation=rot, members=(make_member(rot.id, 10),))
    list_server_roster_mock = AsyncMock(return_value=())
    list_running_calls = 0

    def _spy_factory():
        uow = base_factory()
        orig_list_running = uow.rotations.list_running

        async def _list_running(**kwargs):
            nonlocal list_running_calls
            list_running_calls += 1
            return await orig_list_running(**kwargs)

        uow.rotations.list_running = AsyncMock(side_effect=_list_running)
        uow.roster.list_server_roster_members = list_server_roster_mock
        return uow

    _stub_server_config(monkeypatch, blocked_role_ids=())
    fill_mock = AsyncMock(
        return_value=ScheduleFillResult(
            rotation=rot,
            written_blocks=(),
            open_blocks=(),
            horizon_end_utc=utc_at(10, 0),
        )
    )
    monkeypatch.setattr(server_config_mod, "fill_open_blocks_for_rotation", fill_mock)

    summary = await reconcile_server_config_update(
        server_id=100,
        now_utc=now,
        membership=None,
        uow_factory=_spy_factory,
    )
    assert list_running_calls == 1
    list_server_roster_mock.assert_not_awaited()
    fill_mock.assert_awaited_once()
    assert summary.recomputed_rotation_ids == (rot.id,)


async def test_reconcile_server_config_skips_when_blocked_roles_with_incomplete_membership(
    monkeypatch: pytest.MonkeyPatch,
):
    _stub_server_config(monkeypatch, blocked_role_ids=(999,))
    fill_mock = AsyncMock()
    monkeypatch.setattr(server_config_mod, "fill_open_blocks_for_rotation", fill_mock)
    uow_factory = AsyncMock()
    incomplete = ServerMembershipSnapshot(
        server_id=100,
        is_complete=False,
        member_role_ids_by_user={20: frozenset()},
    )

    summary = await reconcile_server_config_update(
        server_id=100,
        now_utc=utc_at(6, 10),
        membership=incomplete,
        uow_factory=uow_factory,
    )
    assert not summary.has_changes
    uow_factory.assert_not_called()
    fill_mock.assert_not_awaited()


async def test_reconcile_server_config_clears_stopped_rotation_priorities_and_seeds(
    monkeypatch: pytest.MonkeyPatch,
):
    rot = make_rotation(server_id=100, status=RotationStatus.STOPPED)
    team = make_team(rot.id)
    slot = replace(
        make_slot(rot.id, team.id, priority_user_ids=(10, 20)),
        seeded_user_id=10,
        seeded_block_count=2,
    )
    uow_factory, state = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=(make_member(rot.id, 10), make_member(rot.id, 20)),
    )
    _stub_server_config(monkeypatch, blocked_role_ids=(999,))
    fill_mock = AsyncMock()
    monkeypatch.setattr(server_config_mod, "fill_open_blocks_for_rotation", fill_mock)
    membership = ServerMembershipSnapshot(
        server_id=100,
        is_complete=True,
        member_role_ids_by_user={10: frozenset({999}), 20: frozenset()},
    )

    summary = await reconcile_server_config_update(
        server_id=100,
        now_utc=utc_at(6, 10),
        membership=membership,
        uow_factory=uow_factory,
    )
    assert summary.changed_rotation_ids == (rot.id,)
    assert [ev.removed_user_id for ev in summary.evictions] == [10]
    assert summary.evictions[0].reason is RotationMemberRemoveReason.RESTRICTED
    assert state["slots"][0].priority_user_ids == (20,)
    assert state["slots"][0].seeded_user_id is None
    assert state["slots"][0].seeded_block_count is None
    # RESTRICTED keeps user 10 on the roster while stripping priorities and seeds.
    assert [m.user_id for m in state["members"]] == [10, 20]
    fill_mock.assert_not_awaited()
