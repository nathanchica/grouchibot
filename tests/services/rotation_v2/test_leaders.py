"""Unit tests for `services.rotation_v2.leaders`."""

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from data.rotation_v2.constants import RotationAccess, RotationStatus
from data.rotation_v2.types import RosterBatchResult, RotationLeaderRecord, RotationRecord
from services.rotation_v2.common import RotationActor, RotationRef
from services.rotation_v2.constants import ROTATION_MAX_LEADERS
from services.rotation_v2.errors import RotationV2ErrorCode, RotationV2ServiceError
from services.rotation_v2.leaders import demote_leaders, promote_leaders
from tests.services.rotation_v2.service_helpers import guard_post_commit

NOW = datetime(2026, 12, 22, 6, 0, 0, tzinfo=UTC)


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
        status=RotationStatus.STOPPED,
        horizon_end_utc=None,
        sticky_message_id=None,
        started_at=None,
        created_by=1,
        created_at=NOW,
        updated_at=NOW,
    )


def _leader(rotation_id, user_id: int) -> RotationLeaderRecord:
    return RotationLeaderRecord(rotation_id=rotation_id, user_id=user_id, promoted_at=NOW, sort_order=user_id)


def _make_uow(*, rotation: RotationRecord, leaders: tuple[RotationLeaderRecord, ...] = ()) -> Any:
    committed = False

    def _is_committed() -> bool:
        return committed

    class _UoW:
        def __init__(self) -> None:
            self.rotations = SimpleNamespace(
                get=AsyncMock(return_value=rotation),
                lock_for_update=AsyncMock(return_value=rotation),
            )
            self.roster = SimpleNamespace(
                list_leaders=AsyncMock(return_value=leaders),
                add_leaders=AsyncMock(),
                remove_leaders=AsyncMock(),
            )

        async def __aenter__(self):
            for repo in (self.rotations, self.roster):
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


async def test_promote_leaders_skips_existing_and_enforces_capacity():
    rot = _rotation()
    existing = (_leader(rot.id, 1),)
    uow = _make_uow(rotation=rot, leaders=existing)
    uow.roster.add_leaders.return_value = RosterBatchResult(
        rotation_id=rot.id,
        changed_user_ids=(2,),
        skipped_user_ids=(),
    )
    # Non-admin leader reuses the leader list from authorization (1 pre-write read + 1 post-write read).
    uow.roster.list_leaders.side_effect = [existing, (_leader(rot.id, 1), _leader(rot.id, 2))]

    res = await promote_leaders(
        server_id=100,
        actor=RotationActor(user_id=1),
        rotation=RotationRef.by_id(rot.id),
        user_ids=[1, 2, 2],
        now_utc=NOW,
        uow_factory=lambda: uow,
    )
    assert res.promoted_user_ids == (2,)
    assert res.skipped_leader_ids == (1,)
    assert res.leader_ids == (1, 2)
    assert uow.is_committed is True

    # Server admin bypasses auth query and calls list_leaders once before writing.
    admin_uow = _make_uow(rotation=rot, leaders=existing)
    admin_uow.roster.add_leaders.return_value = RosterBatchResult(
        rotation_id=rot.id,
        changed_user_ids=(2,),
        skipped_user_ids=(),
    )
    admin_uow.roster.list_leaders.side_effect = [existing, (_leader(rot.id, 1), _leader(rot.id, 2))]
    admin_res = await promote_leaders(
        server_id=100,
        actor=RotationActor(user_id=99, is_server_admin=True),
        rotation=RotationRef.by_id(rot.id),
        user_ids=[2],
        now_utc=NOW,
        uow_factory=lambda: admin_uow,
    )
    assert admin_res.promoted_user_ids == (2,)

    # At max cap, re-promoting an existing leader skips cleanly without committing or raising.
    full = tuple(_leader(rot.id, uid) for uid in range(1, ROTATION_MAX_LEADERS + 1))
    full_uow = _make_uow(rotation=rot, leaders=full)
    skip_res = await promote_leaders(
        server_id=100,
        actor=RotationActor(user_id=1),
        rotation=RotationRef.by_id(rot.id),
        user_ids=[1],
        now_utc=NOW,
        uow_factory=lambda: full_uow,
    )
    assert skip_res.promoted_user_ids == ()
    assert skip_res.skipped_leader_ids == (1,)
    assert full_uow.is_committed is False

    # Adding a brand-new leader at cap raises LEADER_CAPACITY_REACHED.
    cap_uow = _make_uow(rotation=rot, leaders=full)
    with pytest.raises(RotationV2ServiceError) as exc:
        await promote_leaders(
            server_id=100,
            actor=RotationActor(user_id=1),
            rotation=RotationRef.by_id(rot.id),
            user_ids=[999],
            now_utc=NOW,
            uow_factory=lambda: cap_uow,
        )
    assert exc.value.code is RotationV2ErrorCode.LEADER_CAPACITY_REACHED


async def test_demote_leaders_reports_leaderless_and_skips_noop():
    rot = _rotation()
    leaders = (_leader(rot.id, 1),)
    uow = _make_uow(rotation=rot, leaders=leaders)
    uow.roster.remove_leaders.return_value = RosterBatchResult(
        rotation_id=rot.id,
        changed_user_ids=(1,),
        skipped_user_ids=(2,),
    )
    uow.roster.list_leaders.side_effect = [leaders, ()]

    res = await demote_leaders(
        server_id=100,
        actor=RotationActor(user_id=1),
        rotation=RotationRef.by_id(rot.id),
        user_ids=[1, 2],
        now_utc=NOW,
        uow_factory=lambda: uow,
    )
    assert res.demoted_user_ids == (1,)
    assert res.skipped_non_leader_ids == (2,)
    assert res.remaining_leader_ids == ()
    assert res.became_leaderless is True
    assert uow.is_committed is True

    # Non-admin no-op demote reuses auth leader list (no remove_leaders or second list_leaders).
    noop_uow = _make_uow(rotation=rot, leaders=leaders)
    noop_res = await demote_leaders(
        server_id=100,
        actor=RotationActor(user_id=1),
        rotation=RotationRef.by_id(rot.id),
        user_ids=[5],
        now_utc=NOW,
        uow_factory=lambda: noop_uow,
    )
    assert noop_res.became_leaderless is False
    assert noop_res.skipped_non_leader_ids == (5,)
    assert noop_res.remaining_leader_ids == (1,)
    assert noop_uow.is_committed is False
    noop_uow.roster.remove_leaders.assert_not_awaited()
    assert noop_uow.roster.list_leaders.await_count == 1

    # Demote leaving remaining leaders reports became_leaderless=False.
    two_leaders = (_leader(rot.id, 1), _leader(rot.id, 2))
    partial_uow = _make_uow(rotation=rot, leaders=two_leaders)
    partial_uow.roster.remove_leaders.return_value = RosterBatchResult(
        rotation_id=rot.id,
        changed_user_ids=(2,),
        skipped_user_ids=(),
    )
    partial_uow.roster.list_leaders.side_effect = [two_leaders, (_leader(rot.id, 1),)]
    partial_res = await demote_leaders(
        server_id=100,
        actor=RotationActor(user_id=1),
        rotation=RotationRef.by_id(rot.id),
        user_ids=[2],
        now_utc=NOW,
        uow_factory=lambda: partial_uow,
    )
    assert partial_res.demoted_user_ids == (2,)
    assert partial_res.remaining_leader_ids == (1,)
    assert partial_res.became_leaderless is False

    # Server admin no-op demote skips auth lookup, does not commit, and reports became_leaderless=False.
    admin_noop_uow = _make_uow(rotation=rot, leaders=leaders)
    admin_noop_uow.roster.remove_leaders.return_value = RosterBatchResult(
        rotation_id=rot.id,
        changed_user_ids=(),
        skipped_user_ids=(99,),
    )
    admin_noop_uow.roster.list_leaders.return_value = leaders
    admin_noop_res = await demote_leaders(
        server_id=100,
        actor=RotationActor(user_id=99, is_server_admin=True),
        rotation=RotationRef.by_id(rot.id),
        user_ids=[99],
        now_utc=NOW,
        uow_factory=lambda: admin_noop_uow,
    )
    assert admin_noop_res.demoted_user_ids == ()
    assert admin_noop_res.skipped_non_leader_ids == (99,)
    assert admin_noop_res.remaining_leader_ids == (1,)
    assert admin_noop_res.became_leaderless is False
    assert admin_noop_uow.is_committed is False
    assert admin_noop_uow.roster.list_leaders.await_count == 1

    # Unauthorized callers fail with PERMISSION_DENIED (reporting is_leaderless=True when empty).
    leaderless_uow = _make_uow(rotation=rot, leaders=())
    with pytest.raises(RotationV2ServiceError) as exc:
        await promote_leaders(
            server_id=100,
            actor=RotationActor(user_id=7),
            rotation=RotationRef.by_id(rot.id),
            user_ids=[7],
            now_utc=NOW,
            uow_factory=lambda: leaderless_uow,
        )
    assert exc.value.code is RotationV2ErrorCode.PERMISSION_DENIED
    assert exc.value.context.is_leaderless is True

    denied_uow = _make_uow(rotation=rot, leaders=leaders)
    with pytest.raises(RotationV2ServiceError) as exc:
        await demote_leaders(
            server_id=100,
            actor=RotationActor(user_id=7),
            rotation=RotationRef.by_id(rot.id),
            user_ids=[1],
            now_utc=NOW,
            uow_factory=lambda: denied_uow,
        )
    assert exc.value.code is RotationV2ErrorCode.PERMISSION_DENIED
    assert exc.value.context.is_leaderless is False
