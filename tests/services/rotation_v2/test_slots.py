"""Unit tests for `services.rotation_v2.slots`."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from data.rotation_v2.cache import RotationChannelCache
from data.rotation_v2.constants import (
    RotationAccess,
    RotationCheckinStatus,
    RotationFillReason,
    RotationFillStatus,
    RotationPlaytimeEndReason,
    RotationStatus,
)
from data.rotation_v2.errors import (
    RotationPriorityNonMemberError,
    RotationSlotNameAlreadyExistsError,
)
from data.rotation_v2.types import (
    RotationCheckinRecord,
    RotationFillRequestRecord,
    RotationLeaderRecord,
    RotationMemberRecord,
    RotationPlaytimeSessionRecord,
    RotationRecord,
    RotationSlotRecord,
    RotationTeamRecord,
)
from services.rotation_v2 import scheduling as scheduling_mod
from services.rotation_v2 import slots as slots_mod
from services.rotation_v2.common import RotationActor, RotationRef
from services.rotation_v2.constants import MAX_SLOT_PRIORITIES, MAX_TEAM_SLOTS
from services.rotation_v2.effects import RotationEffectDispatcher, StickyBoardEffect
from services.rotation_v2.eligibility import LoadedSchedulingCandidates
from services.rotation_v2.errors import RotationV2ErrorCode, RotationV2ServiceError
from services.rotation_v2.scheduling import PreloadedRotationCandidates, ScheduleFillResult
from services.rotation_v2.slots import (
    add_slot,
    delete_slot,
    prepare_slot_delete,
    prepare_slot_priority_editor,
    rename_slot,
    set_slot_priorities,
)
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
    sort_order: int = 1,
    priority_user_ids: tuple[int, ...] = (),
) -> RotationSlotRecord:
    return RotationSlotRecord(
        id=uuid4(),
        rotation_id=rotation_id,
        team_id=team_id,
        name=name,
        sort_order=sort_order,
        seeded_user_id=None,
        seeded_block_count=None,
        priority_user_ids=priority_user_ids,
        created_at=NOW,
        updated_at=NOW,
    )


def _make_uow(
    *,
    rotation: RotationRecord,
    teams: tuple[RotationTeamRecord, ...] = (),
    slots: tuple[RotationSlotRecord, ...] = (),
    members: tuple[RotationMemberRecord, ...] = (),
    active_sessions: tuple[RotationPlaytimeSessionRecord, ...] = (),
    active_fills: tuple[RotationFillRequestRecord, ...] = (),
    active_checkins: tuple[RotationCheckinRecord, ...] = (),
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
                list_all_members=AsyncMock(return_value=members),
            )
            self.structure = SimpleNamespace(
                count_slots=AsyncMock(return_value=len(slots)),
                list_teams=AsyncMock(return_value=teams),
                list_slots=AsyncMock(return_value=slots),
                get_slot=AsyncMock(return_value=slots[0] if slots else None),
                create_slot=AsyncMock(),
                rename_slot=AsyncMock(),
                delete_slot=AsyncMock(return_value=slots[0] if slots else None),
                set_slot_priorities=AsyncMock(),
            )
            self.playtime = SimpleNamespace(
                get_active_for_slot=AsyncMock(return_value=active_sessions[0] if active_sessions else None),
                close_session=AsyncMock(),
            )
            self.fills = SimpleNamespace(
                list_active_for_rotation=AsyncMock(return_value=active_fills),
            )
            self.checkins = SimpleNamespace(
                list_active_for_rotation=AsyncMock(return_value=active_checkins),
            )

        async def __aenter__(self):
            for repo in (self.rotations, self.roster, self.structure, self.playtime, self.fills, self.checkins):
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


async def test_slot_crud_priorities_and_last_slot_guard(monkeypatch: pytest.MonkeyPatch):
    rot = _rotation(status=RotationStatus.RUNNING)
    t1 = _team(rot.id, "ch19", 1)
    t2 = _team(rot.id, "ch20", 2)
    s1 = _slot(rot.id, t1.id, "Top")
    s2 = _slot(rot.id, t1.id, "Bottom")

    # 0 teams -> NO_TEAMS_CONFIGURED; 2 teams without team -> TEAM_REQUIRED_MULTI_TEAM.
    no_team_uow = _make_uow(rotation=rot, teams=())
    # Preload must NOT run on auth or precondition failures.
    preload_mock = AsyncMock(return_value=None)
    monkeypatch.setattr(slots_mod, "load_preloaded_candidates", preload_mock)
    with pytest.raises(RotationV2ServiceError) as exc:
        await add_slot(
            server_id=100,
            actor=RotationActor(user_id=99),
            rotation=RotationRef.by_id(rot.id),
            name="Top",
            now_utc=NOW,
            uow_factory=lambda: no_team_uow,
        )
    assert exc.value.code is RotationV2ErrorCode.PERMISSION_DENIED
    preload_mock.assert_not_awaited()

    with pytest.raises(RotationV2ServiceError) as exc:
        await add_slot(
            server_id=100,
            actor=RotationActor(user_id=1),
            rotation=RotationRef.by_id(rot.id),
            name="Top",
            now_utc=NOW,
            uow_factory=lambda: no_team_uow,
        )
    assert exc.value.code is RotationV2ErrorCode.NO_TEAMS_CONFIGURED
    preload_mock.assert_not_awaited()

    multi_uow = _make_uow(rotation=rot, teams=(t1, t2))
    with pytest.raises(RotationV2ServiceError) as exc:
        await add_slot(
            server_id=100,
            actor=RotationActor(user_id=1),
            rotation=RotationRef.by_id(rot.id),
            name="Top",
            now_utc=NOW,
            uow_factory=lambda: multi_uow,
        )
    assert exc.value.code is RotationV2ErrorCode.TEAM_REQUIRED_MULTI_TEAM
    assert exc.value.context.available_team_names == ("ch19", "ch20")
    preload_mock.assert_not_awaited()

    # Slot add auto-selects sole team and checks capacity / duplicate.
    cap_uow = _make_uow(
        rotation=rot,
        teams=(t1,),
        slots=tuple(_slot(rot.id, t1.id, f"s{i}", sort_order=i) for i in range(MAX_TEAM_SLOTS)),
    )
    with pytest.raises(RotationV2ServiceError) as exc:
        await add_slot(
            server_id=100,
            actor=RotationActor(user_id=1),
            rotation=RotationRef.by_id(rot.id),
            name="extra",
            now_utc=NOW,
            uow_factory=lambda: cap_uow,
        )
    assert exc.value.code is RotationV2ErrorCode.SLOT_CAPACITY_REACHED
    assert exc.value.context.alias == rot.alias
    assert exc.value.context.team_name == "ch19"
    preload_mock.assert_not_awaited()

    # Explicit team= with duplicate slot name fast-fails in Phase 1 before preloading candidates.
    dup_add_uow = _make_uow(rotation=rot, teams=(t1, t2), slots=(s1,))
    with pytest.raises(RotationV2ServiceError) as exc:
        await add_slot(
            server_id=100,
            actor=RotationActor(user_id=1),
            rotation=RotationRef.by_id(rot.id),
            name="top",
            team="ch19",
            now_utc=NOW,
            uow_factory=lambda: dup_add_uow,
        )
    assert exc.value.code is RotationV2ErrorCode.SLOT_ALREADY_EXISTS
    preload_mock.assert_not_awaited()

    # Concurrent duplicate name race in Phase 3 still translates DB error.
    dup_race_uow = _make_uow(rotation=rot, teams=(t1, t2), slots=())
    dup_race_uow.structure.create_slot.side_effect = RotationSlotNameAlreadyExistsError(team_id=t2.id, name="Top")
    with pytest.raises(RotationV2ServiceError) as exc:
        await add_slot(
            server_id=100,
            actor=RotationActor(user_id=1),
            rotation=RotationRef.by_id(rot.id),
            name="Top",
            team="ch20",
            now_utc=NOW,
            uow_factory=lambda: dup_race_uow,
        )
    assert exc.value.code is RotationV2ErrorCode.SLOT_ALREADY_EXISTS

    # Preloaded candidates for a different rotation_id are discarded before calling fill_open_blocks_in_uow.
    drifted_preload = PreloadedRotationCandidates(
        rotation_id=uuid4(),
        candidates=LoadedSchedulingCandidates(
            candidates=(),
            eligibility_by_user={},
            ineligible_user_ids=frozenset(),
            window_start_utc=NOW,
            availability_end_utc=NOW + timedelta(hours=24),
        ),
    )
    preload_mock.return_value = drifted_preload
    add_uow = _make_uow(rotation=rot, teams=(t1,), slots=(s1,))
    add_uow.structure.create_slot.return_value = s2
    fill_mock = AsyncMock(return_value=None)
    monkeypatch.setattr(scheduling_mod, "fill_open_blocks_in_uow", fill_mock)
    added = await add_slot(
        server_id=100,
        actor=RotationActor(user_id=1),
        rotation=RotationRef.by_id(rot.id),
        name="Bottom",
        now_utc=NOW,
        uow_factory=lambda: add_uow,
    )
    assert added.slot == s2
    assert added.team == t1
    assert fill_mock.await_args is not None
    assert fill_mock.await_args.kwargs["preloaded_candidates"] is None

    # Rename no-op, sticky refresh while running, and duplicate error translation.
    sticky_calls: list[StickyBoardEffect] = []

    async def _on_sticky(effect: StickyBoardEffect) -> None:
        sticky_calls.append(effect)

    dispatcher = RotationEffectDispatcher(channel_cache=RotationChannelCache(), sticky_handler=_on_sticky)
    noop_ren_uow = _make_uow(rotation=rot, teams=(t1,), slots=(s1, s2))
    noop_ren = await rename_slot(
        server_id=100,
        actor=RotationActor(user_id=1),
        rotation=RotationRef.by_id(rot.id),
        slot="Top",
        new_name="Top",
        now_utc=NOW,
        dispatcher=dispatcher,
        uow_factory=lambda: noop_ren_uow,
    )
    assert noop_ren.changed is False
    assert noop_ren_uow.is_committed is False
    assert sticky_calls == []

    ok_ren_uow = _make_uow(rotation=rot, teams=(t1,), slots=(s1, s2))
    ok_ren_uow.structure.rename_slot.return_value = replace(s1, name="Mid")
    ok_ren = await rename_slot(
        server_id=100,
        actor=RotationActor(user_id=1),
        rotation=RotationRef.by_id(rot.id),
        slot="Top",
        new_name="Mid",
        now_utc=NOW,
        dispatcher=dispatcher,
        uow_factory=lambda: ok_ren_uow,
    )
    assert ok_ren.changed is True
    assert len(sticky_calls) == 1

    ren_uow = _make_uow(rotation=rot, teams=(t1,), slots=(s1, s2))
    ren_uow.structure.rename_slot.side_effect = RotationSlotNameAlreadyExistsError(team_id=t1.id, name="Bottom")
    with pytest.raises(RotationV2ServiceError) as exc:
        await rename_slot(
            server_id=100,
            actor=RotationActor(user_id=1),
            rotation=RotationRef.by_id(rot.id),
            slot="Top",
            new_name="Bottom",
            now_utc=NOW,
            uow_factory=lambda: ren_uow,
        )
    assert exc.value.code is RotationV2ErrorCode.SLOT_ALREADY_EXISTS

    # Last slot guard while running (both prepare and delete skip preload).
    preload_mock.reset_mock()
    last_uow = _make_uow(rotation=rot, teams=(t1,), slots=(s1,))
    with pytest.raises(RotationV2ServiceError) as exc:
        await prepare_slot_delete(
            server_id=100,
            actor=RotationActor(user_id=1),
            rotation=RotationRef.by_id(rot.id),
            slot="Top",
            uow_factory=lambda: last_uow,
        )
    assert exc.value.code is RotationV2ErrorCode.LAST_SLOT_RUNNING
    assert exc.value.context.alias == rot.alias
    assert exc.value.context.slot_name == "Top"

    with pytest.raises(RotationV2ServiceError) as exc:
        await delete_slot(
            server_id=100,
            actor=RotationActor(user_id=1),
            rotation=RotationRef.by_id(rot.id),
            slot="Top",
            now_utc=NOW,
            uow_factory=lambda: last_uow,
        )
    assert exc.value.code is RotationV2ErrorCode.LAST_SLOT_RUNNING
    preload_mock.assert_not_awaited()

    # Delete slot while stopped skips Phase 1 auth/structure reads and closes no sessions.
    preload_mock.reset_mock()
    stopped = _rotation(status=RotationStatus.STOPPED)
    st1 = _team(stopped.id, "ch19", 1)
    ss1 = _slot(stopped.id, st1.id, "Top")
    stopped_del_uow = _make_uow(rotation=stopped, teams=(st1,), slots=(ss1,))
    stopped_del = await delete_slot(
        server_id=100,
        actor=RotationActor(user_id=1),
        rotation=RotationRef.by_id(stopped.id),
        slot="Top",
        now_utc=NOW,
        uow_factory=lambda: stopped_del_uow,
    )
    assert stopped_del.deleted_slot == ss1
    assert stopped_del_uow.roster.list_leaders.await_count == 1
    assert stopped_del_uow.structure.list_teams.await_count == 1
    assert stopped_del_uow.structure.list_slots.await_count == 1
    assert preload_mock.await_args is not None
    assert preload_mock.await_args.kwargs["preload_inputs"] is None

    # Delete slot closes active session (clamping ended_at >= started_at), captures scoped prompt IDs,
    # forwards preloaded candidates, and dispatches sticky effect.
    future_start = NOW + timedelta(seconds=5)
    active_sess = RotationPlaytimeSessionRecord(
        id=uuid4(),
        rotation_id=rot.id,
        server_id=100,
        slot_id=s1.id,
        user_id=5,
        started_at=future_start,
        ended_at=None,
        end_reason=None,
        created_at=future_start,
    )
    slot_fill = RotationFillRequestRecord(
        id=uuid4(),
        rotation_id=rot.id,
        slot_id=s1.id,
        holder_user_id=5,
        requested_by_user_id=5,
        reason=RotationFillReason.COVER_REQUESTED,
        gap_start_utc=NOW,
        gap_end_utc=NOW + timedelta(hours=1),
        current_target_block_utc=NOW,
        status=RotationFillStatus.ACTIVE,
        pinged_user_ids=(),
        next_ping_at=None,
        prompt_message_id=901,
        created_at=NOW,
        updated_at=NOW,
    )
    other_fill = replace(slot_fill, id=uuid4(), slot_id=s2.id, prompt_message_id=902)
    slot_checkin = RotationCheckinRecord(
        id=uuid4(),
        rotation_id=rot.id,
        slot_id=s1.id,
        user_id=5,
        shift_start_utc=NOW + timedelta(minutes=30),
        shift_end_utc=NOW + timedelta(hours=1),
        status=RotationCheckinStatus.PINGED,
        message_id=911,
        pinged_at=NOW,
        deadline_at=NOW + timedelta(minutes=25),
        resolved_at=None,
        created_at=NOW,
        updated_at=NOW,
    )
    other_checkin = replace(slot_checkin, id=uuid4(), slot_id=s2.id, message_id=912)
    closed_sess = replace(active_sess, ended_at=future_start, end_reason=RotationPlaytimeEndReason.SLOT_DELETED)
    del_uow = _make_uow(
        rotation=rot,
        teams=(t1,),
        slots=(s1, s2),
        active_sessions=(active_sess,),
        active_fills=(slot_fill, other_fill),
        active_checkins=(slot_checkin, other_checkin),
    )
    del_uow.playtime.close_session.return_value = closed_sess
    matching_preload = PreloadedRotationCandidates(
        rotation_id=rot.id,
        candidates=LoadedSchedulingCandidates(
            candidates=(),
            eligibility_by_user={},
            ineligible_user_ids=frozenset(),
            window_start_utc=NOW,
            availability_end_utc=NOW + timedelta(hours=24),
        ),
    )
    preload_mock.return_value = matching_preload
    fill_mock.reset_mock()
    fill_mock.return_value = ScheduleFillResult(
        rotation=rot,
        written_blocks=(),
        open_blocks=(),
        horizon_end_utc=NOW + timedelta(hours=24),
        effects=(StickyBoardEffect(server_id=100, channel_id=200, rotation_id=rot.id),),
    )
    sticky_calls.clear()
    uow_enters = 0

    def _counting_factory() -> Any:
        nonlocal uow_enters
        uow_enters += 1
        return del_uow

    del_res = await delete_slot(
        server_id=100,
        actor=RotationActor(user_id=1),
        rotation=RotationRef.by_id(rot.id),
        slot="Top",
        now_utc=NOW,
        dispatcher=dispatcher,
        uow_factory=_counting_factory,
    )
    assert uow_enters == 2
    assert del_res.closed_session == closed_sess
    assert del_res.deleted_fill_message_ids == (901,)
    assert del_res.deleted_checkin_message_ids == (911,)
    close_payload = del_uow.playtime.close_session.await_args.args[0]
    assert close_payload.ended_at == future_start
    assert close_payload.end_reason is RotationPlaytimeEndReason.SLOT_DELETED
    assert fill_mock.await_args is not None
    assert fill_mock.await_args.kwargs["preloaded_candidates"] is matching_preload.candidates
    assert len(sticky_calls) == 1

    # Preloaded candidates for a different rotation_id are discarded before calling fill_open_blocks_in_uow.
    preload_mock.return_value = drifted_preload
    fill_mock.reset_mock()
    drift_uow = _make_uow(rotation=rot, teams=(t1,), slots=(s1, s2))
    await delete_slot(
        server_id=100,
        actor=RotationActor(user_id=1),
        rotation=RotationRef.by_id(rot.id),
        slot="Top",
        now_utc=NOW,
        dispatcher=dispatcher,
        uow_factory=lambda: drift_uow,
    )
    assert fill_mock.await_args is not None
    assert fill_mock.await_args.kwargs["preloaded_candidates"] is None

    # Concurrent STOPPED -> RUNNING transition between Phase 1 and Phase 3 passes preloaded_candidates=None.
    fill_mock.reset_mock()
    st_race_2 = _slot(stopped.id, st1.id, "Bottom", sort_order=2)
    race_del_uow = _make_uow(rotation=stopped, teams=(st1,), slots=(ss1, st_race_2))
    race_del_uow.rotations.lock_for_update.return_value = replace(stopped, status=RotationStatus.RUNNING)
    await delete_slot(
        server_id=100,
        actor=RotationActor(user_id=1),
        rotation=RotationRef.by_id(stopped.id),
        slot="Top",
        now_utc=NOW,
        dispatcher=dispatcher,
        uow_factory=lambda: race_del_uow,
    )
    assert fill_mock.await_args is not None
    assert fill_mock.await_args.kwargs["preloaded_candidates"] is None

    # Concurrent STOPPED -> RUNNING transition on add_slot also passes preloaded_candidates=None.
    fill_mock.reset_mock()
    race_add_uow = _make_uow(rotation=stopped, teams=(st1,), slots=(ss1,))
    race_add_uow.rotations.lock_for_update.return_value = replace(stopped, status=RotationStatus.RUNNING)
    race_add_uow.structure.create_slot.return_value = st_race_2
    await add_slot(
        server_id=100,
        actor=RotationActor(user_id=1),
        rotation=RotationRef.by_id(stopped.id),
        name="Bottom",
        now_utc=NOW,
        dispatcher=dispatcher,
        uow_factory=lambda: race_add_uow,
    )
    assert fill_mock.await_args is not None
    assert fill_mock.await_args.kwargs["preloaded_candidates"] is None

    # Priorities cap, non-member translation, happy path set, and clear [] (without post-commit get_slot).
    with pytest.raises(RotationV2ServiceError) as exc:
        await set_slot_priorities(
            server_id=100,
            actor=RotationActor(user_id=1),
            rotation=RotationRef.by_id(rot.id),
            slot="Top",
            user_ids=list(range(1, MAX_SLOT_PRIORITIES + 2)),
            now_utc=NOW,
            uow_factory=lambda: del_uow,
        )
    assert exc.value.code is RotationV2ErrorCode.PRIORITY_CAPACITY_REACHED

    prio_uow = _make_uow(rotation=rot, teams=(t1,), slots=(s1,))
    prio_uow.structure.set_slot_priorities.side_effect = RotationPriorityNonMemberError(non_member_user_ids=(42,))
    with pytest.raises(RotationV2ServiceError) as exc:
        await set_slot_priorities(
            server_id=100,
            actor=RotationActor(user_id=1),
            rotation=RotationRef.by_id(rot.id),
            slot="Top",
            user_ids=[42],
            now_utc=NOW,
            uow_factory=lambda: prio_uow,
        )
    assert exc.value.code is RotationV2ErrorCode.PRIORITY_NOT_ROSTER_MEMBER
    assert exc.value.context.non_member_user_ids == (42,)
    assert exc.value.context.alias == rot.alias
    assert exc.value.context.team_name == "ch19"
    assert exc.value.context.slot_name == "Top"

    set_prio_uow = _make_uow(rotation=rot, teams=(t1,), slots=(replace(s1, priority_user_ids=(1,)),))
    set_prio_uow.structure.set_slot_priorities.return_value = (10, 20)
    set_prio_res = await set_slot_priorities(
        server_id=100,
        actor=RotationActor(user_id=1),
        rotation=RotationRef.by_id(rot.id),
        slot="Top",
        user_ids=[20, 10, 20],
        now_utc=NOW,
        uow_factory=lambda: set_prio_uow,
    )
    assert set_prio_res.changed is True
    assert set_prio_res.previous_priority_user_ids == (1,)
    assert set_prio_res.priority_user_ids == (10, 20)
    assert set_prio_res.slot.priority_user_ids == (10, 20)
    assert set_prio_res.slot.updated_at == NOW
    set_prio_uow.structure.get_slot.assert_not_awaited()

    # No-op priority update skips writing and committing.
    noop_prio_uow = _make_uow(rotation=rot, teams=(t1,), slots=(replace(s1, priority_user_ids=(10, 20)),))
    noop_prio_res = await set_slot_priorities(
        server_id=100,
        actor=RotationActor(user_id=1),
        rotation=RotationRef.by_id(rot.id),
        slot="Top",
        user_ids=[20, 10, 20],
        now_utc=NOW,
        uow_factory=lambda: noop_prio_uow,
    )
    assert noop_prio_res.changed is False
    assert noop_prio_res.priority_user_ids == (10, 20)
    assert noop_prio_uow.is_committed is False
    noop_prio_uow.structure.set_slot_priorities.assert_not_awaited()

    clear_prio_uow = _make_uow(rotation=rot, teams=(t1,), slots=(replace(s1, priority_user_ids=(10, 20)),))
    clear_prio_uow.structure.set_slot_priorities.return_value = ()
    clear_prio_res = await set_slot_priorities(
        server_id=100,
        actor=RotationActor(user_id=1),
        rotation=RotationRef.by_id(rot.id),
        slot="Top",
        user_ids=[],
        now_utc=NOW,
        uow_factory=lambda: clear_prio_uow,
    )
    assert clear_prio_res.changed is True
    assert clear_prio_res.previous_priority_user_ids == (10, 20)
    assert clear_prio_res.priority_user_ids == ()
    assert clear_prio_res.slot.priority_user_ids == ()
    clear_prio_uow.structure.get_slot.assert_not_awaited()


async def test_prepare_slot_priority_editor_auth_and_resolution() -> None:
    rot = _rotation()
    t1 = _team(rot.id, "ch19", sort_order=1)
    t2 = _team(rot.id, "ch20", sort_order=2)
    s1 = _slot(rot.id, t1.id, "Top", sort_order=1, priority_user_ids=(10, 20))
    s2 = _slot(rot.id, t2.id, "Top", sort_order=1, priority_user_ids=(30,))

    # Leader resolves multi-team slot via explicit team filter.
    leader_uow = _make_uow(rotation=rot, teams=(t1, t2), slots=(s1, s2))
    ctx = await prepare_slot_priority_editor(
        server_id=100,
        actor=RotationActor(user_id=1),
        rotation=RotationRef.by_id(rot.id),
        slot="Top",
        team="ch20",
        uow_factory=lambda: leader_uow,
    )
    assert ctx.rotation.id == rot.id
    assert ctx.team.id == t2.id
    assert ctx.slot.id == s2.id
    assert ctx.priority_user_ids == (30,)
    assert leader_uow.is_committed is False

    # Server admin succeeds without being a rotation leader.
    admin_uow = _make_uow(rotation=rot, teams=(t1,), slots=(s1,))
    admin_ctx = await prepare_slot_priority_editor(
        server_id=100,
        actor=RotationActor(user_id=999, is_server_admin=True),
        rotation=RotationRef.by_id(rot.id),
        slot="Top",
        uow_factory=lambda: admin_uow,
    )
    assert admin_ctx.priority_user_ids == (10, 20)

    # Non-leader, non-admin is denied.
    denied_uow = _make_uow(rotation=rot, teams=(t1,), slots=(s1,))
    with pytest.raises(RotationV2ServiceError) as exc_denied:
        await prepare_slot_priority_editor(
            server_id=100,
            actor=RotationActor(user_id=999, is_server_admin=False),
            rotation=RotationRef.by_id(rot.id),
            slot="Top",
            uow_factory=lambda: denied_uow,
        )
    assert exc_denied.value.code is RotationV2ErrorCode.PERMISSION_DENIED

    # Missing slot raises SLOT_NOT_FOUND.
    missing_slot_uow = _make_uow(rotation=rot, teams=(t1,), slots=(s1,))
    with pytest.raises(RotationV2ServiceError) as exc_slot:
        await prepare_slot_priority_editor(
            server_id=100,
            actor=RotationActor(user_id=1),
            rotation=RotationRef.by_id(rot.id),
            slot="Missing",
            uow_factory=lambda: missing_slot_uow,
        )
    assert exc_slot.value.code is RotationV2ErrorCode.SLOT_NOT_FOUND

    # Missing team raises TEAM_NOT_FOUND.
    missing_team_uow = _make_uow(rotation=rot, teams=(t1,), slots=(s1,))
    with pytest.raises(RotationV2ServiceError) as exc_team:
        await prepare_slot_priority_editor(
            server_id=100,
            actor=RotationActor(user_id=1),
            rotation=RotationRef.by_id(rot.id),
            slot="Top",
            team="ch99",
            uow_factory=lambda: missing_team_uow,
        )
    assert exc_team.value.code is RotationV2ErrorCode.TEAM_NOT_FOUND
