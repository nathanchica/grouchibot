"""Unit tests for `services.rotation_v2.overrides.seeds`."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from data.rotation_v2.constants import RotationAccess, RotationStatus
from data.rotation_v2.errors import RotationSlotSeedConflictError
from data.rotation_v2.types import (
    RotationLeaderRecord,
    RotationRecord,
    RotationSlotRecord,
    RotationTeamRecord,
    UserRotationMembershipRef,
)
from services.rotation_v2.common import RotationActor, RotationRef
from services.rotation_v2.constants import DEFAULT_SEED_BLOCK_COUNT
from services.rotation_v2.eligibility import MemberEligibilityResult, RotationEligibilityFailure
from services.rotation_v2.errors import RotationV2ErrorCode, RotationV2ServiceError
from services.rotation_v2.overrides import seeds as seeds_mod
from services.rotation_v2.overrides.seeds import clear_slot_seed, set_slot_seed
from tests.services.rotation_v2.service_helpers import guard_post_commit

NOW = datetime(2026, 12, 22, 6, 0, 0, tzinfo=UTC)


def _rotation(*, status: RotationStatus = RotationStatus.STOPPED) -> RotationRecord:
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
        horizon_end_utc=NOW + timedelta(hours=24) if status is RotationStatus.RUNNING else None,
        sticky_message_id=None,
        started_at=NOW if status is RotationStatus.RUNNING else None,
        created_by=1,
        created_at=NOW,
        updated_at=NOW,
    )


def _team(rotation_id, name: str, sort_order: int = 1) -> RotationTeamRecord:
    return RotationTeamRecord(
        id=uuid4(),
        rotation_id=rotation_id,
        name=name,
        sort_order=sort_order,
        created_at=NOW,
        updated_at=NOW,
    )


def _slot(
    rotation_id,
    team_id,
    name: str,
    *,
    seeded_user_id: int | None = None,
    seeded_block_count: int | None = None,
) -> RotationSlotRecord:
    return RotationSlotRecord(
        id=uuid4(),
        rotation_id=rotation_id,
        team_id=team_id,
        name=name,
        sort_order=1,
        seeded_user_id=seeded_user_id,
        seeded_block_count=seeded_block_count,
        priority_user_ids=(),
        created_at=NOW,
        updated_at=NOW,
    )


def _membership(rotation_id, *, is_roster_member: bool = True) -> UserRotationMembershipRef:
    return UserRotationMembershipRef(
        server_id=100,
        rotation_id=rotation_id,
        status=RotationStatus.STOPPED,
        is_roster_member=is_roster_member,
        has_active_or_future_blocks=False,
    )


def _make_uow(
    *,
    rotation: RotationRecord,
    teams: tuple[RotationTeamRecord, ...] = (),
    slots: tuple[RotationSlotRecord, ...] = (),
    memberships: tuple[UserRotationMembershipRef, ...] = (),
) -> Any:
    committed = False
    leader = RotationLeaderRecord(rotation_id=rotation.id, user_id=1, promoted_at=NOW, sort_order=1)

    def _is_committed() -> bool:
        return committed

    class _UoW:
        def __init__(self) -> None:
            self.rotations = SimpleNamespace(
                get=AsyncMock(return_value=rotation),
                lock_for_update=AsyncMock(return_value=rotation),
            )
            self.roster = SimpleNamespace(
                list_leaders=AsyncMock(return_value=(leader,)),
                list_user_memberships=AsyncMock(return_value=memberships),
            )
            self.structure = SimpleNamespace(
                list_teams=AsyncMock(return_value=teams),
                list_slots=AsyncMock(return_value=slots),
                get_slot=AsyncMock(return_value=slots[0] if slots else None),
                set_slot_seed=AsyncMock(),
                clear_slot_seed=AsyncMock(return_value=True),
            )

        async def __aenter__(self):
            for repo in (self.rotations, self.roster, self.structure):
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


async def test_set_and_clear_slot_seed(monkeypatch: pytest.MonkeyPatch):
    stopped = _rotation(status=RotationStatus.STOPPED)
    running = _rotation(status=RotationStatus.RUNNING)
    t1 = _team(stopped.id, "ch19", 1)
    s1 = _slot(stopped.id, t1.id, "Top")
    seeded_s1 = replace(s1, seeded_user_id=5, seeded_block_count=2)

    # Invalid block_count rejected before opening DB/lock.
    for bad_blocks in (0, 37, True):
        with pytest.raises(RotationV2ServiceError) as exc:
            await set_slot_seed(
                server_id=100,
                actor=RotationActor(user_id=1),
                rotation=RotationRef.by_id(stopped.id),
                slot="Top",
                user_id=5,
                block_count=bad_blocks,
                now_utc=NOW,
                uow_factory=lambda: (_ for _ in ()).throw(AssertionError("UoW should not open")),
            )
        assert exc.value.code is RotationV2ErrorCode.SEED_BLOCK_COUNT_INVALID

    # Unauthorized caller fails before eligibility lookup.
    elig_mock = AsyncMock()
    monkeypatch.setattr(seeds_mod, "load_member_eligibility", elig_mock)
    unauth_uow = _make_uow(rotation=stopped, teams=(t1,), slots=(s1,), memberships=(_membership(stopped.id),))
    with pytest.raises(RotationV2ServiceError) as exc:
        await set_slot_seed(
            server_id=100,
            actor=RotationActor(user_id=99),
            rotation=RotationRef.by_id(stopped.id),
            slot="Top",
            user_id=5,
            block_count=2,
            now_utc=NOW,
            uow_factory=lambda: unauth_uow,
        )
    assert exc.value.code is RotationV2ErrorCode.PERMISSION_DENIED
    elig_mock.assert_not_awaited()

    # Running rotation rejects seeds.
    run_team = _team(running.id, "ch19", 1)
    run_slot = _slot(running.id, run_team.id, "Top")
    run_uow = _make_uow(rotation=running, teams=(run_team,), slots=(run_slot,), memberships=(_membership(running.id),))
    with pytest.raises(RotationV2ServiceError) as exc:
        await set_slot_seed(
            server_id=100,
            actor=RotationActor(user_id=1),
            rotation=RotationRef.by_id(running.id),
            slot="Top",
            user_id=5,
            block_count=2,
            now_utc=NOW,
            uow_factory=lambda: run_uow,
        )
    assert exc.value.code is RotationV2ErrorCode.SEED_REQUIRES_STOPPED

    # Non-roster member rejected before eligibility lookup (including non-roster block-only refs).
    non_member_uow = _make_uow(
        rotation=stopped,
        teams=(t1,),
        slots=(s1,),
        memberships=(_membership(stopped.id, is_roster_member=False),),
    )
    with pytest.raises(RotationV2ServiceError) as exc:
        await set_slot_seed(
            server_id=100,
            actor=RotationActor(user_id=1),
            rotation=RotationRef.by_id(stopped.id),
            slot="Top",
            user_id=5,
            block_count=2,
            now_utc=NOW,
            uow_factory=lambda: non_member_uow,
        )
    assert exc.value.code is RotationV2ErrorCode.USER_NOT_IN_ROSTER
    elig_mock.assert_not_awaited()

    # Ineligible member rejected.
    elig_mock.return_value = {
        5: MemberEligibilityResult(user_id=5, failures=(RotationEligibilityFailure.MISSING_TIMEZONE,))
    }
    member_uow = _make_uow(rotation=stopped, teams=(t1,), slots=(s1,), memberships=(_membership(stopped.id),))
    with pytest.raises(RotationV2ServiceError) as exc:
        await set_slot_seed(
            server_id=100,
            actor=RotationActor(user_id=1),
            rotation=RotationRef.by_id(stopped.id),
            slot="Top",
            user_id=5,
            block_count=2,
            now_utc=NOW,
            uow_factory=lambda: member_uow,
        )
    assert exc.value.code is RotationV2ErrorCode.MEMBER_INELIGIBLE

    # Happy path create with default block_count=1.
    elig_mock.return_value = {5: MemberEligibilityResult(user_id=5, failures=())}
    default_seeded = replace(s1, seeded_user_id=5, seeded_block_count=DEFAULT_SEED_BLOCK_COUNT)
    create_uow = _make_uow(rotation=stopped, teams=(t1,), slots=(s1,), memberships=(_membership(stopped.id),))
    create_uow.structure.set_slot_seed.return_value = default_seeded
    created = await set_slot_seed(
        server_id=100,
        actor=RotationActor(user_id=1),
        rotation=RotationRef.by_id(stopped.id),
        slot="Top",
        user_id=5,
        now_utc=NOW,
        uow_factory=lambda: create_uow,
    )
    assert created.changed is True
    assert created.slot == default_seeded
    assert created.previous_seeded_user_id is None
    assert created.previous_seeded_block_count is None
    assert create_uow.structure.set_slot_seed.await_args.args[0].block_count == DEFAULT_SEED_BLOCK_COUNT
    assert create_uow.is_committed is True

    # Happy path overwrite reports previous seeded user and block count and writes matching user_id.
    elig_mock.return_value = {9: MemberEligibilityResult(user_id=9, failures=())}
    overwrite_slot = replace(s1, seeded_user_id=9, seeded_block_count=4)
    overwrite_uow = _make_uow(
        rotation=stopped,
        teams=(t1,),
        slots=(seeded_s1,),
        memberships=(_membership(stopped.id),),
    )
    overwrite_uow.structure.set_slot_seed.return_value = overwrite_slot
    overwritten = await set_slot_seed(
        server_id=100,
        actor=RotationActor(user_id=1),
        rotation=RotationRef.by_id(stopped.id),
        slot="Top",
        user_id=9,
        block_count=4,
        now_utc=NOW,
        uow_factory=lambda: overwrite_uow,
    )
    assert overwritten.changed is True
    assert overwritten.slot == overwrite_slot
    assert overwritten.previous_seeded_user_id == 5
    assert overwritten.previous_seeded_block_count == 2
    write_payload = overwrite_uow.structure.set_slot_seed.await_args.args[0]
    assert write_payload.user_id == 9
    assert write_payload.block_count == 4

    # No-op seed skips DB write and commit.
    elig_mock.return_value = {5: MemberEligibilityResult(user_id=5, failures=())}
    noop_seed_uow = _make_uow(
        rotation=stopped,
        teams=(t1,),
        slots=(seeded_s1,),
        memberships=(_membership(stopped.id),),
    )
    noop_seed = await set_slot_seed(
        server_id=100,
        actor=RotationActor(user_id=1),
        rotation=RotationRef.by_id(stopped.id),
        slot="Top",
        user_id=5,
        block_count=2,
        now_utc=NOW,
        uow_factory=lambda: noop_seed_uow,
    )
    assert noop_seed.changed is False
    assert noop_seed.slot == seeded_s1
    assert noop_seed_uow.is_committed is False
    noop_seed_uow.structure.set_slot_seed.assert_not_awaited()

    # Phase 1 seed conflict fast-fails before Phase 2 eligibility lookup.
    elig_mock.reset_mock()
    other_seeded = _slot(stopped.id, t1.id, "Bottom", seeded_user_id=5, seeded_block_count=1)
    fast_conflict_uow = _make_uow(
        rotation=stopped,
        teams=(t1,),
        slots=(s1, other_seeded),
        memberships=(_membership(stopped.id),),
    )
    with pytest.raises(RotationV2ServiceError) as exc:
        await set_slot_seed(
            server_id=100,
            actor=RotationActor(user_id=1),
            rotation=RotationRef.by_id(stopped.id),
            slot="Top",
            user_id=5,
            block_count=2,
            now_utc=NOW,
            uow_factory=lambda: fast_conflict_uow,
        )
    assert exc.value.code is RotationV2ErrorCode.SEED_CONFLICT
    assert exc.value.context.alias == stopped.alias
    assert exc.value.context.slot_name == "Bottom"
    elig_mock.assert_not_awaited()

    # Phase 3 re-validation rejects when rotation starts or user leaves roster between precheck and lock.
    race_start_uow = _make_uow(
        rotation=stopped,
        teams=(t1,),
        slots=(s1,),
        memberships=(_membership(stopped.id),),
    )
    race_start_uow.rotations.lock_for_update.return_value = replace(stopped, status=RotationStatus.RUNNING)
    with pytest.raises(RotationV2ServiceError) as exc:
        await set_slot_seed(
            server_id=100,
            actor=RotationActor(user_id=1),
            rotation=RotationRef.by_id(stopped.id),
            slot="Top",
            user_id=5,
            block_count=2,
            now_utc=NOW,
            uow_factory=lambda: race_start_uow,
        )
    assert exc.value.code is RotationV2ErrorCode.SEED_REQUIRES_STOPPED

    race_leave_uow = _make_uow(
        rotation=stopped,
        teams=(t1,),
        slots=(s1,),
        memberships=(_membership(stopped.id),),
    )
    race_leave_uow.roster.list_user_memberships.side_effect = [(_membership(stopped.id),), ()]
    with pytest.raises(RotationV2ServiceError) as exc:
        await set_slot_seed(
            server_id=100,
            actor=RotationActor(user_id=1),
            rotation=RotationRef.by_id(stopped.id),
            slot="Top",
            user_id=5,
            block_count=2,
            now_utc=NOW,
            uow_factory=lambda: race_leave_uow,
        )
    assert exc.value.code is RotationV2ErrorCode.USER_NOT_IN_ROSTER

    # Seed conflict translated.
    conflict_uow = _make_uow(rotation=stopped, teams=(t1,), slots=(s1,), memberships=(_membership(stopped.id),))
    conflict_uow.structure.set_slot_seed.side_effect = RotationSlotSeedConflictError(
        user_id=5,
        existing_slot_id=uuid4(),
        existing_slot_name="Bottom",
        existing_team_name="ch19",
    )
    with pytest.raises(RotationV2ServiceError) as exc:
        await set_slot_seed(
            server_id=100,
            actor=RotationActor(user_id=1),
            rotation=RotationRef.by_id(stopped.id),
            slot="Top",
            user_id=5,
            block_count=2,
            now_utc=NOW,
            uow_factory=lambda: conflict_uow,
        )
    assert exc.value.code is RotationV2ErrorCode.SEED_CONFLICT
    assert exc.value.context.alias == stopped.alias

    # clear_slot_seed rejects running rotations.
    with pytest.raises(RotationV2ServiceError) as exc:
        await clear_slot_seed(
            server_id=100,
            actor=RotationActor(user_id=1),
            rotation=RotationRef.by_id(running.id),
            slot="Top",
            now_utc=NOW,
            uow_factory=lambda: run_uow,
        )
    assert exc.value.code is RotationV2ErrorCode.SEED_REQUIRES_STOPPED

    # Clear seed no-op when unseeded, then clears when seeded (without post-commit get_slot).
    noop_clear = await clear_slot_seed(
        server_id=100,
        actor=RotationActor(user_id=1),
        rotation=RotationRef.by_id(stopped.id),
        slot="Top",
        now_utc=NOW,
        uow_factory=lambda: member_uow,
    )
    assert noop_clear.cleared is False
    assert member_uow.is_committed is False

    seeded_uow = _make_uow(rotation=stopped, teams=(t1,), slots=(seeded_s1,))
    cleared = await clear_slot_seed(
        server_id=100,
        actor=RotationActor(user_id=1),
        rotation=RotationRef.by_id(stopped.id),
        slot="Top",
        now_utc=NOW,
        uow_factory=lambda: seeded_uow,
    )
    assert cleared.cleared is True
    assert cleared.previous_seeded_user_id == 5
    assert cleared.previous_seeded_block_count == 2
    assert cleared.slot.seeded_user_id is None
    assert cleared.slot.seeded_block_count is None
    assert cleared.slot.updated_at == NOW
    seeded_uow.structure.get_slot.assert_not_awaited()
    assert seeded_uow.is_committed is True

    # When clear_slot_seed returns False, the transaction stays uncommitted.
    false_clear_uow = _make_uow(rotation=stopped, teams=(t1,), slots=(seeded_s1,))
    false_clear_uow.structure.clear_slot_seed.return_value = False
    not_cleared = await clear_slot_seed(
        server_id=100,
        actor=RotationActor(user_id=1),
        rotation=RotationRef.by_id(stopped.id),
        slot="Top",
        now_utc=NOW,
        uow_factory=lambda: false_clear_uow,
    )
    assert not_cleared.cleared is False
    assert not_cleared.slot == seeded_s1
    assert false_clear_uow.is_committed is False
