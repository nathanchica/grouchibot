"""Unit tests for `services.rotation_v2.members`."""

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
    RotationStatus,
)
from data.rotation_v2.types import (
    RosterBatchResult,
    RotationBlockRecord,
    RotationLeaderRecord,
    RotationMemberRecord,
    RotationPlaytimeSessionRecord,
    RotationRecord,
    RotationSchedulingSnapshot,
    RotationSlotRecord,
    RotationTeamRecord,
    UserRotationMembershipRef,
)
from services.rotation_v2 import members as members_mod
from services.rotation_v2.common import RotationActor, RotationRef
from services.rotation_v2.constants import ROTATION_MAX_MEMBERS, RotationMemberRemoveReason
from services.rotation_v2.eligibility import (
    LoadedSchedulingCandidates,
    MemberEligibilityResult,
    RotationEligibilityFailure,
)
from services.rotation_v2.engine import EngineCandidateSpec
from services.rotation_v2.errors import RotationV2ErrorCode, RotationV2ServiceError
from services.rotation_v2.members import (
    add_members,
    evict_member_from_rotation,
    join_rotation,
    leave_rotation,
    remove_member,
)
from tests.services.rotation_v2.service_helpers import guard_post_commit

BASE = datetime(2026, 12, 22, 0, 0, 0, tzinfo=UTC)


def _utc(hour: int, minute: int = 0) -> datetime:
    return BASE + timedelta(hours=hour, minutes=minute)


def _rotation(
    *,
    access: RotationAccess = RotationAccess.PUBLIC,
    status: RotationStatus = RotationStatus.STOPPED,
) -> RotationRecord:
    return RotationRecord(
        id=uuid4(),
        server_id=100,
        channel_id=200,
        name="Main",
        alias="main",
        access=access,
        description=None,
        role_id=None,
        status=status,
        horizon_end_utc=_utc(30, 0) if status is RotationStatus.RUNNING else None,
        sticky_message_id=None,
        started_at=_utc(6, 0) if status is RotationStatus.RUNNING else None,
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


def _slot(rotation_id: UUID, team_id: UUID, *, priority_user_ids: tuple[int, ...] = ()) -> RotationSlotRecord:
    return RotationSlotRecord(
        id=uuid4(),
        rotation_id=rotation_id,
        team_id=team_id,
        name="Top",
        sort_order=1,
        seeded_user_id=None,
        seeded_block_count=None,
        priority_user_ids=priority_user_ids,
        created_at=_utc(5, 0),
        updated_at=_utc(5, 0),
    )


def _member(rotation_id: UUID, user_id: int) -> RotationMemberRecord:
    return RotationMemberRecord(
        rotation_id=rotation_id,
        user_id=user_id,
        joined_at=_utc(5, 0),
        sort_order=user_id,
    )


def _make_uow(
    *,
    rotation: RotationRecord | None,
    leaders: tuple[RotationLeaderRecord, ...] = (),
    members: tuple[RotationMemberRecord, ...] = (),
    teams: tuple[RotationTeamRecord, ...] = (),
    slots: tuple[RotationSlotRecord, ...] = (),
    blocks: tuple[RotationBlockRecord, ...] = (),
    active_session: RotationPlaytimeSessionRecord | None = None,
    cleared_seeds: tuple[UUID, ...] = (),
) -> Any:
    committed = False
    roster_list = list(members)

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
                list_all_members=AsyncMock(side_effect=lambda **_: tuple(roster_list)),
                list_user_memberships=AsyncMock(
                    side_effect=lambda **kwargs: (
                        (
                            UserRotationMembershipRef(
                                server_id=100,
                                rotation_id=rotation.id,
                                status=rotation.status,
                                is_roster_member=True,
                                has_active_or_future_blocks=bool(blocks),
                            ),
                        )
                        if rotation is not None and any(m.user_id == kwargs["user_id"] for m in roster_list)
                        else ()
                    )
                ),
                add_members=AsyncMock(side_effect=_add_members),
                remove_member=AsyncMock(side_effect=_remove_member),
            )
            self.structure = SimpleNamespace(
                list_teams=AsyncMock(return_value=teams),
                list_slots=AsyncMock(return_value=slots),
                count_slots=AsyncMock(return_value=len(slots)),
                set_slot_priorities=AsyncMock(side_effect=lambda payload: payload.user_ids),
                clear_user_seeds=AsyncMock(return_value=cleared_seeds),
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
                get_scheduling_snapshot=AsyncMock(
                    return_value=RotationSchedulingSnapshot(
                        rotation=rotation or _rotation(),
                        teams=teams,
                        slots=slots,
                        members=tuple(roster_list),
                        rotation_blocks=blocks,
                    )
                ),
                upsert_blocks=AsyncMock(return_value=()),
            )
            self.playtime = SimpleNamespace(
                list_active_for_rotation=AsyncMock(return_value=(active_session,) if active_session else ()),
                get_active_for_user=AsyncMock(return_value=active_session),
                close_session=AsyncMock(
                    side_effect=lambda payload: (
                        replace(
                            active_session,
                            ended_at=payload.ended_at,
                            end_reason=payload.end_reason,
                        )
                        if active_session is not None
                        else None
                    )
                ),
            )
            self.checkins = SimpleNamespace(list_active_for_rotation=AsyncMock(return_value=()))
            self.fills = SimpleNamespace(
                list_active_for_rotation=AsyncMock(return_value=()),
                create=AsyncMock(),
            )

        async def __aenter__(self):
            for repo in (
                self.rotations,
                self.roster,
                self.structure,
                self.schedule,
                self.playtime,
                self.checkins,
                self.fills,
            ):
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

    def _add_members(payload: Any) -> RosterBatchResult:
        existing = {m.user_id for m in roster_list}
        added: list[int] = []
        skipped: list[int] = []
        for uid in payload.user_ids:
            if uid in existing:
                skipped.append(uid)
            else:
                roster_list.append(_member(payload.rotation_id, uid))
                added.append(uid)
        return RosterBatchResult(
            rotation_id=payload.rotation_id,
            changed_user_ids=tuple(added),
            skipped_user_ids=tuple(skipped),
        )

    def _remove_member(*, server_id: int, rotation_id: UUID, user_id: int) -> bool:
        for idx, member in enumerate(roster_list):
            if member.user_id == user_id:
                roster_list.pop(idx)
                return True
        return False

    return _UoW()


async def test_join_rotation_access_capacity_and_ineligibility(monkeypatch: pytest.MonkeyPatch):
    private_rot = _rotation(access=RotationAccess.PRIVATE)
    uow = _make_uow(rotation=private_rot)
    elig_mock = AsyncMock(
        return_value={2: MemberEligibilityResult(user_id=2, failures=(), primary_character_name="Hero")}
    )
    monkeypatch.setattr(members_mod, "load_member_eligibility", elig_mock)

    # Non-leader non-admin rejected on private rotation before eligibility check.
    with pytest.raises(RotationV2ServiceError) as exc_info:
        await join_rotation(
            server_id=100,
            actor=RotationActor(user_id=2),
            rotation=RotationRef.by_id(private_rot.id),
            uow_factory=lambda: uow,
        )
    assert exc_info.value.code is RotationV2ErrorCode.PRIVATE_ROTATION_JOIN
    assert elig_mock.await_count == 0

    # Leader can join private rotation.
    leader = RotationLeaderRecord(rotation_id=private_rot.id, user_id=2, promoted_at=_utc(5, 0), sort_order=1)
    uow_leader = _make_uow(rotation=private_rot, leaders=(leader,))
    joined = await join_rotation(
        server_id=100,
        actor=RotationActor(user_id=2),
        rotation=RotationRef.by_id(private_rot.id),
        uow_factory=lambda: uow_leader,
    )
    assert joined.user_id == 2
    assert joined.primary_character_name == "Hero"

    # Already on roster raises ALREADY_IN_ROSTER.
    public_rot = _rotation(access=RotationAccess.PUBLIC)
    uow_dup = _make_uow(rotation=public_rot, members=(_member(public_rot.id, 2),))
    with pytest.raises(RotationV2ServiceError) as exc_info:
        await join_rotation(
            server_id=100,
            actor=RotationActor(user_id=2),
            rotation=RotationRef.by_id(public_rot.id),
            uow_factory=lambda: uow_dup,
        )
    assert exc_info.value.code is RotationV2ErrorCode.ALREADY_IN_ROSTER

    # Capacity reached raises MEMBER_CAPACITY_REACHED.
    full_members = tuple(_member(public_rot.id, uid) for uid in range(1, ROTATION_MAX_MEMBERS + 1))
    uow_full = _make_uow(rotation=public_rot, members=full_members)
    with pytest.raises(RotationV2ServiceError) as exc_info:
        await join_rotation(
            server_id=100,
            actor=RotationActor(user_id=9999),
            rotation=RotationRef.by_id(public_rot.id),
            uow_factory=lambda: uow_full,
        )
    assert exc_info.value.code is RotationV2ErrorCode.MEMBER_CAPACITY_REACHED

    # Ineligible raises MEMBER_INELIGIBLE.
    elig_mock.return_value = {
        2: MemberEligibilityResult(user_id=2, failures=(RotationEligibilityFailure.MISSING_CHARACTER,))
    }
    uow_inelig = _make_uow(rotation=public_rot)
    with pytest.raises(RotationV2ServiceError) as exc_info:
        await join_rotation(
            server_id=100,
            actor=RotationActor(user_id=2),
            rotation=RotationRef.by_id(public_rot.id),
            uow_factory=lambda: uow_inelig,
        )
    assert exc_info.value.code is RotationV2ErrorCode.MEMBER_INELIGIBLE


async def test_add_members_auth_before_eligibility_and_partitioning(monkeypatch: pytest.MonkeyPatch):
    rot = _rotation(status=RotationStatus.RUNNING)
    team = _team(rot.id)
    slot = _slot(rot.id, team.id)
    existing = (_member(rot.id, 1),)
    uow = _make_uow(rotation=rot, members=existing, teams=(team,), slots=(slot,))
    elig_mock = AsyncMock(
        return_value={
            2: MemberEligibilityResult(user_id=2, failures=(), primary_character_name="Alice"),
            3: MemberEligibilityResult(user_id=3, failures=(RotationEligibilityFailure.TIMED_OUT,)),
        }
    )
    monkeypatch.setattr(members_mod, "load_member_eligibility", elig_mock)

    # Unauthorized caller fails before eligibility query.
    with pytest.raises(RotationV2ServiceError) as exc_info:
        await add_members(
            server_id=100,
            actor=RotationActor(user_id=50),
            rotation=RotationRef.by_id(rot.id),
            user_ids=(2, 3),
            uow_factory=lambda: uow,
        )
    assert exc_info.value.code is RotationV2ErrorCode.PERMISSION_DENIED
    assert elig_mock.await_count == 0

    loader = AsyncMock(
        return_value=LoadedSchedulingCandidates(
            candidates=(),
            eligibility_by_user={2: MemberEligibilityResult(user_id=2, failures=(), primary_character_name="Alice")},
            ineligible_user_ids=frozenset(),
            window_start_utc=_utc(6, 0),
            availability_end_utc=_utc(48, 0),
        )
    )
    res = await add_members(
        server_id=100,
        actor=RotationActor(user_id=1, is_server_admin=True),
        rotation=RotationRef.by_id(rot.id),
        user_ids=(1, 2, 3, 2),
        now_utc=_utc(6, 0),
        uow_factory=lambda: uow,
        candidate_loader=loader,
    )
    assert res.added_user_ids == (2,)
    assert res.already_member_user_ids == (1,)
    assert len(res.ineligible_members) == 1
    assert res.ineligible_members[0].user_id == 3
    assert dict(res.active_character_names) == {2: "Alice"}
    assert loader.await_count == 1
    # Synthetic member record for user 2 was included in preload.
    assert loader.await_args is not None
    preloaded_members = loader.await_args.kwargs["members"]
    assert any(m.user_id == 2 for m in preloaded_members)
    # Phase 1 reused existing_members instead of reading the full roster twice.
    assert uow.roster.list_all_members.await_count == 2


async def test_leave_remove_and_evict_member_behaviors():
    rot = _rotation(status=RotationStatus.RUNNING)
    team = _team(rot.id)
    slot = _slot(rot.id, team.id, priority_user_ids=(2, 3))
    member2 = _member(rot.id, 2)
    curr_block = RotationBlockRecord(
        slot_id=slot.id,
        block_start_utc=_utc(6, 0),
        rotation_id=rot.id,
        server_id=100,
        user_id=2,
        source=RotationBlockSource.AUTO,
        state=RotationBlockState.CONFIRMED,
        starts_new_stint=False,
        created_at=_utc(5, 0),
        updated_at=_utc(5, 0),
    )
    orphan_session = RotationPlaytimeSessionRecord(
        id=uuid4(),
        rotation_id=rot.id,
        server_id=100,
        slot_id=slot.id,
        user_id=2,
        started_at=_utc(5, 30),
        ended_at=None,
        end_reason=None,
        created_at=_utc(5, 30),
    )
    empty_loader = AsyncMock(
        return_value=LoadedSchedulingCandidates(
            candidates=(),
            eligibility_by_user={},
            ineligible_user_ids=frozenset(),
            window_start_utc=_utc(6, 0),
            availability_end_utc=_utc(48, 0),
        )
    )

    # RESTRICTED keeps member on roster, strips priorities, clears seeds, vacates blocks.
    uow_restricted = _make_uow(
        rotation=rot,
        members=(member2,),
        teams=(team,),
        slots=(slot,),
        blocks=(curr_block,),
        active_session=orphan_session,
        cleared_seeds=(slot.id,),
    )
    restricted_res = await evict_member_from_rotation(
        server_id=100,
        rotation=RotationRef.by_id(rot.id),
        user_id=2,
        reason=RotationMemberRemoveReason.RESTRICTED,
        now_utc=_utc(6, 10),
        uow_factory=lambda: uow_restricted,
        candidate_loader=empty_loader,
    )
    assert restricted_res is not None
    assert restricted_res.removed_from_roster is False
    assert restricted_res.removed_priority_slot_ids == (slot.id,)
    assert restricted_res.cleared_seed_slot_ids == (slot.id,)
    assert len(restricted_res.vacated_blocks) == 1
    assert len(restricted_res.closed_sessions) == 1
    uow_restricted.playtime.get_active_for_user.assert_not_awaited()
    assert uow_restricted.structure.set_slot_priorities.await_count == 1
    assert uow_restricted.structure.set_slot_priorities.await_args.args[0].user_ids == (3,)
    assert uow_restricted.roster.remove_member.await_count == 0

    # GUILD_LEFT removes roster row directly.
    uow_left = _make_uow(
        rotation=rot,
        members=(member2,),
        teams=(team,),
        slots=(slot,),
        blocks=(),
    )
    left_res = await evict_member_from_rotation(
        server_id=100,
        rotation=RotationRef.by_id(rot.id),
        user_id=2,
        reason=RotationMemberRemoveReason.GUILD_LEFT,
        now_utc=_utc(6, 10),
        uow_factory=lambda: uow_left,
        candidate_loader=empty_loader,
    )
    assert left_res is not None
    assert left_res.removed_from_roster is True
    assert uow_left.structure.set_slot_priorities.await_count == 0

    # evict returns None idempotently when nothing to clean.
    uow_noop = _make_uow(rotation=rot, members=(), teams=(team,), slots=(slot,))
    assert (
        await evict_member_from_rotation(
            server_id=100,
            rotation=RotationRef.by_id(rot.id),
            user_id=999,
            reason=RotationMemberRemoveReason.GUILD_LEFT,
            now_utc=_utc(6, 10),
            uow_factory=lambda: uow_noop,
        )
        is None
    )

    # evict rejects non-system reasons and raw strings.
    with pytest.raises(ValueError, match="GUILD_LEFT or RESTRICTED"):
        await evict_member_from_rotation(
            server_id=100,
            rotation=RotationRef.by_id(rot.id),
            user_id=2,
            reason=RotationMemberRemoveReason.LEFT,
        )
    for raw_reason in ("guild_left", "restricted"):
        with pytest.raises(ValueError, match="GUILD_LEFT or RESTRICTED"):
            await evict_member_from_rotation(
                server_id=100,
                rotation=RotationRef.by_id(rot.id),
                user_id=2,
                reason=raw_reason,  # type: ignore[arg-type]
            )

    # leave_rotation requires roster membership.
    with pytest.raises(RotationV2ServiceError) as exc_info:
        await leave_rotation(
            server_id=100,
            actor=RotationActor(user_id=999),
            rotation=RotationRef.by_id(rot.id),
            uow_factory=lambda: uow_noop,
        )
    assert exc_info.value.code is RotationV2ErrorCode.USER_NOT_IN_ROSTER

    # remove_member checks leader/admin auth.
    uow_remove = _make_uow(rotation=rot, members=(member2,), teams=(team,), slots=(slot,))
    with pytest.raises(RotationV2ServiceError) as exc_info:
        await remove_member(
            server_id=100,
            actor=RotationActor(user_id=50),
            rotation=RotationRef.by_id(rot.id),
            user_id=2,
            uow_factory=lambda: uow_remove,
        )
    assert exc_info.value.code is RotationV2ErrorCode.PERMISSION_DENIED

    # Admin remove_member succeeds and returns removed_user_id.
    rem_res = await remove_member(
        server_id=100,
        actor=RotationActor(user_id=1, is_server_admin=True),
        rotation=RotationRef.by_id(rot.id),
        user_id=2,
        now_utc=_utc(6, 10),
        uow_factory=lambda: uow_remove,
        candidate_loader=empty_loader,
    )
    assert rem_res.removed_user_id == 2
    assert rem_res.removed_from_roster is True
    assert rem_res.self_removed is False


async def test_restricted_eviction_preload_fallback_still_excludes_restricted_user():
    rot = _rotation(status=RotationStatus.RUNNING)
    team = _team(rot.id)
    slot = _slot(rot.id, team.id)
    member_restricted = _member(rot.id, 2)
    member_other = _member(rot.id, 3)
    future_block = RotationBlockRecord(
        slot_id=slot.id,
        block_start_utc=_utc(8, 0),
        rotation_id=rot.id,
        server_id=100,
        user_id=2,
        source=RotationBlockSource.AUTO,
        state=RotationBlockState.UNCONFIRMED,
        starts_new_stint=False,
        created_at=_utc(5, 0),
        updated_at=_utc(5, 0),
    )
    uow = _make_uow(
        rotation=rot,
        members=(member_restricted, member_other),
        teams=(team,),
        slots=(slot,),
        blocks=(future_block,),
    )
    # After delete_blocks removes future_block, the scheduling snapshot sees 8:00 as open.
    uow.schedule.get_scheduling_snapshot.return_value = RotationSchedulingSnapshot(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=(member_restricted, member_other),
        rotation_blocks=(),
    )
    # Return a mismatched window on preload so Phase 3 falls back to reloading from snapshot.members.
    fallback_loader = AsyncMock(
        side_effect=[
            LoadedSchedulingCandidates(
                candidates=(),
                eligibility_by_user={},
                ineligible_user_ids=frozenset(),
                window_start_utc=_utc(10, 0),
                availability_end_utc=_utc(12, 0),
            ),
            LoadedSchedulingCandidates(
                candidates=(
                    EngineCandidateSpec(
                        user_id=2, joined_at=_utc(5, 0), sort_order=2, available_blocks=frozenset({_utc(8, 0)})
                    ),
                    EngineCandidateSpec(
                        user_id=3, joined_at=_utc(5, 0), sort_order=3, available_blocks=frozenset({_utc(8, 0)})
                    ),
                ),
                eligibility_by_user={
                    2: MemberEligibilityResult(user_id=2),
                    3: MemberEligibilityResult(user_id=3),
                },
                ineligible_user_ids=frozenset(),
                window_start_utc=_utc(6, 0),
                availability_end_utc=_utc(48, 0),
            ),
        ]
    )

    res = await evict_member_from_rotation(
        server_id=100,
        rotation=RotationRef.by_id(rot.id),
        user_id=2,
        reason=RotationMemberRemoveReason.RESTRICTED,
        now_utc=_utc(6, 10),
        uow_factory=lambda: uow,
        candidate_loader=fallback_loader,
    )
    assert res is not None
    assert fallback_loader.await_count == 2
    upsert_payload = uow.schedule.upsert_blocks.await_args.args[0]
    assert [b.user_id for b in upsert_payload.blocks] == [3]


async def test_add_members_deduplicates_concurrent_join_from_ineligible_members(monkeypatch: pytest.MonkeyPatch):
    rot = _rotation(status=RotationStatus.STOPPED)
    uow = _make_uow(rotation=rot, members=())
    list_calls = 0

    async def _list_members(**_: Any) -> tuple[RotationMemberRecord, ...]:
        nonlocal list_calls
        list_calls += 1
        # Phase 1 sees no members; Phase 3 sees user 3 having concurrently joined.
        return () if list_calls == 1 else (_member(rot.id, 3),)

    uow.roster.list_all_members.side_effect = _list_members
    monkeypatch.setattr(
        members_mod,
        "load_member_eligibility",
        AsyncMock(
            return_value={
                3: MemberEligibilityResult(user_id=3, failures=(RotationEligibilityFailure.TIMED_OUT,)),
            }
        ),
    )

    # User 3 fails Phase 2a eligibility, so add_members returns early from Phase 2a when no eligible_ids exist.
    res_only_inelig = await add_members(
        server_id=100,
        actor=RotationActor(user_id=1, is_server_admin=True),
        rotation=RotationRef.by_id(rot.id),
        user_ids=(3,),
        uow_factory=lambda: uow,
    )
    assert len(res_only_inelig.ineligible_members) == 1

    # Now include eligible user 2 so Phase 3 runs and sees user 3 already on roster.
    list_calls = 0
    monkeypatch.setattr(
        members_mod,
        "load_member_eligibility",
        AsyncMock(
            return_value={
                2: MemberEligibilityResult(user_id=2, failures=(), primary_character_name="Alice"),
                3: MemberEligibilityResult(user_id=3, failures=(RotationEligibilityFailure.TIMED_OUT,)),
            }
        ),
    )
    res_mixed = await add_members(
        server_id=100,
        actor=RotationActor(user_id=1, is_server_admin=True),
        rotation=RotationRef.by_id(rot.id),
        user_ids=(2, 3),
        uow_factory=lambda: uow,
    )
    assert res_mixed.added_user_ids == (2,)
    assert res_mixed.already_member_user_ids == (3,)
    assert res_mixed.ineligible_members == ()


async def test_add_members_preserves_phase1_already_member_who_leaves_before_phase3(
    monkeypatch: pytest.MonkeyPatch,
):
    rot = _rotation(status=RotationStatus.STOPPED)
    uow = _make_uow(rotation=rot, members=(_member(rot.id, 1),))
    list_calls = 0

    async def _list_members(**_: Any) -> tuple[RotationMemberRecord, ...]:
        nonlocal list_calls
        list_calls += 1
        # Phase 1 sees user 1 on roster; Phase 3 sees user 1 removed concurrently.
        return (_member(rot.id, 1),) if list_calls == 1 else ()

    uow.roster.list_all_members.side_effect = _list_members
    monkeypatch.setattr(
        members_mod,
        "load_member_eligibility",
        AsyncMock(
            return_value={
                2: MemberEligibilityResult(user_id=2, failures=(), primary_character_name="Alice"),
            }
        ),
    )

    res = await add_members(
        server_id=100,
        actor=RotationActor(user_id=99, is_server_admin=True),
        rotation=RotationRef.by_id(rot.id),
        user_ids=(1, 2),
        uow_factory=lambda: uow,
    )
    assert res.added_user_ids == (2,)
    assert res.already_member_user_ids == (1,)
    assert res.ineligible_members == ()


async def test_add_members_does_not_leak_phase1_already_ids_across_moved_rotation_id(
    monkeypatch: pytest.MonkeyPatch,
):
    rot_old = _rotation(status=RotationStatus.STOPPED)
    rot_new = _rotation(status=RotationStatus.STOPPED)
    uow = _make_uow(rotation=rot_new, members=(_member(rot_new.id, 3),))
    get_calls = 0

    async def _get_rotation(_payload: Any) -> RotationRecord:
        nonlocal get_calls
        get_calls += 1
        # Phase 1 resolves rot_old; Phase 3 resolves rot_new after a concurrent channel/alias move.
        return rot_old if get_calls == 1 else rot_new

    uow.rotations.get.side_effect = _get_rotation
    uow.rotations.lock_for_update.return_value = rot_new
    uow.roster.list_all_members.side_effect = [
        (_member(rot_old.id, 1),),  # Phase 1 sees user 1 on rot_old
        (),  # Phase 3 sees empty roster on rot_new
    ]
    monkeypatch.setattr(
        members_mod,
        "load_member_eligibility",
        AsyncMock(
            return_value={
                2: MemberEligibilityResult(user_id=2, failures=(), primary_character_name="Alice"),
            }
        ),
    )

    res = await add_members(
        server_id=100,
        actor=RotationActor(user_id=99, is_server_admin=True),
        rotation=RotationRef.by_channel(200),
        user_ids=(1, 2),
        uow_factory=lambda: uow,
    )
    assert res.rotation.id == rot_new.id
    assert res.added_user_ids == (2,)
    assert res.already_member_user_ids == ()


async def test_join_rotation_running_preloads_synthetic_member_and_schedules(monkeypatch: pytest.MonkeyPatch):
    rot = _rotation(status=RotationStatus.RUNNING)
    team = _team(rot.id)
    slot = _slot(rot.id, team.id)
    uow = _make_uow(rotation=rot, teams=(team,), slots=(slot,), members=())
    monkeypatch.setattr(
        members_mod,
        "load_member_eligibility",
        AsyncMock(
            return_value={
                2: MemberEligibilityResult(user_id=2, failures=(), primary_character_name="Alice"),
            }
        ),
    )
    loader = AsyncMock(
        return_value=LoadedSchedulingCandidates(
            candidates=(
                EngineCandidateSpec(
                    user_id=2, joined_at=_utc(6, 0), sort_order=0, available_blocks=frozenset({_utc(7, 0)})
                ),
            ),
            eligibility_by_user={2: MemberEligibilityResult(user_id=2, primary_character_name="Alice")},
            ineligible_user_ids=frozenset(),
            window_start_utc=_utc(6, 0),
            availability_end_utc=_utc(48, 0),
        )
    )

    res = await join_rotation(
        server_id=100,
        actor=RotationActor(user_id=2),
        rotation=RotationRef.by_id(rot.id),
        now_utc=_utc(6, 0),
        uow_factory=lambda: uow,
        candidate_loader=loader,
    )
    assert res.user_id == 2
    assert res.fill_result is not None
    loader.assert_awaited_once()
    assert loader.await_args is not None
    assert any(m.user_id == 2 for m in loader.await_args.kwargs["members"])


async def test_departure_skips_preload_when_no_blocks_and_closes_orphan_session():
    rot_running = _rotation(status=RotationStatus.RUNNING)
    team = _team(rot_running.id)
    slot = _slot(rot_running.id, team.id)
    orphan_session = RotationPlaytimeSessionRecord(
        id=uuid4(),
        rotation_id=rot_running.id,
        server_id=100,
        slot_id=slot.id,
        user_id=2,
        started_at=_utc(5, 30),
        ended_at=None,
        end_reason=None,
        created_at=_utc(5, 30),
    )
    uow_orphan = _make_uow(
        rotation=rot_running,
        members=(_member(rot_running.id, 2),),
        teams=(team,),
        slots=(slot,),
        blocks=(),
        active_session=orphan_session,
    )
    loader = AsyncMock()

    res = await evict_member_from_rotation(
        server_id=100,
        rotation=RotationRef.by_id(rot_running.id),
        user_id=2,
        reason=RotationMemberRemoveReason.GUILD_LEFT,
        now_utc=_utc(6, 10),
        uow_factory=lambda: uow_orphan,
        candidate_loader=loader,
    )
    assert res is not None
    assert len(res.closed_sessions) == 1
    assert res.vacated_blocks == ()
    loader.assert_not_awaited()

    # Stopped leave_rotation uses list_user_memberships instead of list_all_members.
    rot_stopped = _rotation(status=RotationStatus.STOPPED)
    uow_stopped = _make_uow(rotation=rot_stopped, members=(_member(rot_stopped.id, 2),))
    await leave_rotation(
        server_id=100,
        actor=RotationActor(user_id=2),
        rotation=RotationRef.by_id(rot_stopped.id),
        uow_factory=lambda: uow_stopped,
    )
    uow_stopped.roster.list_user_memberships.assert_awaited_once()
    uow_stopped.roster.list_all_members.assert_not_awaited()

    # Running leave_rotation with no blocks also validates via list_user_memberships without loading full roster.
    uow_running_empty = _make_uow(
        rotation=rot_running,
        members=(_member(rot_running.id, 2),),
        teams=(team,),
        slots=(slot,),
        blocks=(),
    )
    await leave_rotation(
        server_id=100,
        actor=RotationActor(user_id=2),
        rotation=RotationRef.by_id(rot_running.id),
        now_utc=_utc(6, 10),
        uow_factory=lambda: uow_running_empty,
        candidate_loader=loader,
    )
    uow_running_empty.roster.list_user_memberships.assert_awaited_once()
    uow_running_empty.roster.list_all_members.assert_not_awaited()
    # Phase 1 short-circuits on has_active_or_future_blocks=False; only Phase 3 reads blocks under lock.
    uow_running_empty.schedule.get_blocks.assert_awaited_once()
    loader.assert_not_awaited()


async def test_join_and_add_members_skip_preload_when_roster_not_loaded(monkeypatch: pytest.MonkeyPatch):
    rot = _rotation(status=RotationStatus.RUNNING)
    team = _team(rot.id)
    slot = _slot(rot.id, team.id)
    unloaded = members_mod.RotationPreloadInputs(
        rotation_id=rot.id,
        read_now=_utc(6, 0),
        preload_start=_utc(30, 0),
        preload_availability_end=_utc(48, 0),
        members=(),
        roster_loaded=False,
    )
    monkeypatch.setattr(members_mod, "read_preload_inputs_in_uow", AsyncMock(return_value=unloaded))
    monkeypatch.setattr(
        members_mod,
        "load_member_eligibility",
        AsyncMock(
            return_value={
                2: MemberEligibilityResult(user_id=2, failures=(), primary_character_name="Alice"),
                3: MemberEligibilityResult(user_id=3, failures=(), primary_character_name="Bob"),
            }
        ),
    )
    fill_mock = AsyncMock(return_value=None)
    monkeypatch.setattr(members_mod, "fill_open_blocks_in_uow", fill_mock)
    loader = AsyncMock()

    join_uow = _make_uow(rotation=rot, teams=(team,), slots=(slot,), members=(_member(rot.id, 1),))
    join_res = await join_rotation(
        server_id=100,
        actor=RotationActor(user_id=2),
        rotation=RotationRef.by_id(rot.id),
        now_utc=_utc(6, 0),
        uow_factory=lambda: join_uow,
        candidate_loader=loader,
    )
    assert join_res.user_id == 2
    loader.assert_not_awaited()
    assert fill_mock.await_args is not None
    assert fill_mock.await_args.kwargs["preloaded_candidates"] is None

    fill_mock.reset_mock()
    add_uow = _make_uow(rotation=rot, teams=(team,), slots=(slot,), members=(_member(rot.id, 1),))
    add_res = await add_members(
        server_id=100,
        actor=RotationActor(user_id=1, is_server_admin=True),
        rotation=RotationRef.by_id(rot.id),
        user_ids=(3,),
        now_utc=_utc(6, 0),
        uow_factory=lambda: add_uow,
        candidate_loader=loader,
    )
    assert add_res.added_user_ids == (3,)
    loader.assert_not_awaited()
    assert fill_mock.await_args is not None
    assert fill_mock.await_args.kwargs["preloaded_candidates"] is None


async def test_evict_member_respects_additional_excluded_user_ids():
    rot = _rotation(status=RotationStatus.RUNNING)
    team = _team(rot.id)
    slot = _slot(rot.id, team.id)
    member_1 = _member(rot.id, 2)
    member_2 = _member(rot.id, 3)
    member_3 = _member(rot.id, 4)
    future_block = RotationBlockRecord(
        slot_id=slot.id,
        block_start_utc=_utc(8, 0),
        rotation_id=rot.id,
        server_id=100,
        user_id=2,
        source=RotationBlockSource.AUTO,
        state=RotationBlockState.UNCONFIRMED,
        starts_new_stint=False,
        created_at=_utc(5, 0),
        updated_at=_utc(5, 0),
    )
    uow = _make_uow(
        rotation=rot,
        members=(member_1, member_2, member_3),
        teams=(team,),
        slots=(slot,),
        blocks=(future_block,),
    )
    uow.schedule.get_scheduling_snapshot.return_value = RotationSchedulingSnapshot(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=(member_1, member_2, member_3),
        rotation_blocks=(),
    )
    captured_member_ids: list[list[int]] = []

    async def _loader(**kwargs: Any) -> LoadedSchedulingCandidates:
        captured_member_ids.append([m.user_id for m in kwargs["members"]])
        return LoadedSchedulingCandidates(
            candidates=(
                EngineCandidateSpec(
                    user_id=4,
                    joined_at=_utc(5, 0),
                    sort_order=4,
                    available_blocks=frozenset({_utc(8, 0)}),
                ),
            ),
            eligibility_by_user={4: MemberEligibilityResult(user_id=4)},
            ineligible_user_ids=frozenset(),
            window_start_utc=kwargs["window_start_utc"],
            availability_end_utc=kwargs["availability_end_utc"],
        )

    res = await evict_member_from_rotation(
        server_id=100,
        rotation=RotationRef.by_id(rot.id),
        user_id=2,
        reason=RotationMemberRemoveReason.RESTRICTED,
        additional_excluded_user_ids=(3,),
        now_utc=_utc(6, 10),
        uow_factory=lambda: uow,
        candidate_loader=_loader,
    )
    assert res is not None
    # Preload must omit both the evicted user (2) and peer excluded user (3).
    assert captured_member_ids == [[4]]
    upsert_payload = uow.schedule.upsert_blocks.await_args.args[0]
    assert [b.user_id for b in upsert_payload.blocks] == [4]

    with pytest.raises(ValueError, match="additional_excluded_user_id"):
        await evict_member_from_rotation(
            server_id=100,
            rotation=RotationRef.by_id(rot.id),
            user_id=2,
            reason=RotationMemberRemoveReason.RESTRICTED,
            additional_excluded_user_ids=(0,),
            now_utc=_utc(6, 10),
            uow_factory=lambda: uow,
        )


async def test_evict_member_can_skip_refills_and_validates_unsent_pings():
    rot = _rotation(status=RotationStatus.RUNNING)
    team = _team(rot.id)
    slot = _slot(rot.id, team.id)
    member_1 = _member(rot.id, 2)
    imminent_block = RotationBlockRecord(
        slot_id=slot.id,
        block_start_utc=_utc(6, 0),
        rotation_id=rot.id,
        server_id=100,
        user_id=2,
        source=RotationBlockSource.AUTO,
        state=RotationBlockState.CONFIRMED,
        starts_new_stint=False,
        created_at=_utc(5, 0),
        updated_at=_utc(5, 0),
    )
    future_block = RotationBlockRecord(
        slot_id=slot.id,
        block_start_utc=_utc(8, 0),
        rotation_id=rot.id,
        server_id=100,
        user_id=2,
        source=RotationBlockSource.AUTO,
        state=RotationBlockState.UNCONFIRMED,
        starts_new_stint=False,
        created_at=_utc(5, 0),
        updated_at=_utc(5, 0),
    )
    uow = _make_uow(
        rotation=rot,
        members=(member_1,),
        teams=(team,),
        slots=(slot,),
        blocks=(imminent_block, future_block),
    )
    loader = AsyncMock()
    res = await evict_member_from_rotation(
        server_id=100,
        rotation=RotationRef.by_id(rot.id),
        user_id=2,
        reason=RotationMemberRemoveReason.GUILD_LEFT,
        reschedule_future=False,
        open_imminent_fills=False,
        now_utc=_utc(6, 10),
        uow_factory=lambda: uow,
        candidate_loader=loader,
    )
    assert res is not None
    assert len(res.vacated_blocks) == 2
    assert res.fill_result is None
    assert res.opened_fills == ()
    loader.assert_not_awaited()
    uow.schedule.upsert_blocks.assert_not_awaited()
    uow.fills.create.assert_not_awaited()

    with pytest.raises(ValueError, match="unsent_ping_user_id"):
        await evict_member_from_rotation(
            server_id=100,
            rotation=RotationRef.by_id(rot.id),
            user_id=2,
            reason=RotationMemberRemoveReason.GUILD_LEFT,
            unsent_ping_user_ids_by_fill={uuid4(): (0,)},
            now_utc=_utc(6, 10),
            uow_factory=lambda: uow,
        )
