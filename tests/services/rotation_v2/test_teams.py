"""Unit tests for `services.rotation_v2.teams`."""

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
from data.rotation_v2.errors import RotationTeamNameAlreadyExistsError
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
from services.rotation_v2 import teams as teams_mod
from services.rotation_v2.common import RotationActor, RotationRef
from services.rotation_v2.constants import MAX_ROTATION_TEAMS
from services.rotation_v2.effects import RotationEffectDispatcher, StickyBoardEffect
from services.rotation_v2.eligibility import LoadedSchedulingCandidates
from services.rotation_v2.errors import RotationV2ErrorCode, RotationV2ServiceError
from services.rotation_v2.scheduling import PreloadedRotationCandidates, ScheduleFillResult
from services.rotation_v2.teams import (
    add_team,
    delete_team,
    prepare_team_delete,
    rename_team,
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


def _slot(rotation_id, team_id, name: str, *, sort_order: int = 1) -> RotationSlotRecord:
    return RotationSlotRecord(
        id=uuid4(),
        rotation_id=rotation_id,
        team_id=team_id,
        name=name,
        sort_order=sort_order,
        seeded_user_id=None,
        seeded_block_count=None,
        priority_user_ids=(),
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
                count_teams=AsyncMock(return_value=len(teams)),
                list_teams=AsyncMock(return_value=teams),
                list_slots=AsyncMock(return_value=slots),
                create_team=AsyncMock(),
                rename_team=AsyncMock(),
                delete_team=AsyncMock(return_value=len(slots)),
            )
            self.playtime = SimpleNamespace(
                list_active_for_rotation=AsyncMock(return_value=active_sessions),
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


async def test_team_crud_and_last_slotted_team_guard(monkeypatch: pytest.MonkeyPatch):
    rot = _rotation(status=RotationStatus.RUNNING)
    t1 = _team(rot.id, "ch19", 1)
    t2 = _team(rot.id, "ch20", 2)
    s1 = _slot(rot.id, t1.id, "Top")
    s2 = _slot(rot.id, t2.id, "Bottom")

    # Add team success, capacity, and duplicate name.
    sticky_calls: list[StickyBoardEffect] = []

    async def _on_sticky(effect: StickyBoardEffect) -> None:
        sticky_calls.append(effect)

    dispatcher = RotationEffectDispatcher(channel_cache=RotationChannelCache(), sticky_handler=_on_sticky)
    uow = _make_uow(rotation=rot, teams=(t1,))
    uow.structure.create_team.return_value = t2
    res = await add_team(
        server_id=100,
        actor=RotationActor(user_id=1),
        rotation=RotationRef.by_id(rot.id),
        name=" ch20 ",
        now_utc=NOW,
        dispatcher=dispatcher,
        uow_factory=lambda: uow,
    )
    assert res.team == t2
    assert uow.is_committed is True
    assert len(sticky_calls) == 1

    # Adding a 3rd team while running (2 -> 3) does not emit a sticky refresh.
    sticky_calls.clear()
    t3 = _team(rot.id, "ch21", 3)
    third_uow = _make_uow(rotation=rot, teams=(t1, t2))
    third_uow.structure.create_team.return_value = t3
    await add_team(
        server_id=100,
        actor=RotationActor(user_id=1),
        rotation=RotationRef.by_id(rot.id),
        name="ch21",
        now_utc=NOW,
        dispatcher=dispatcher,
        uow_factory=lambda: third_uow,
    )
    assert sticky_calls == []

    cap_uow = _make_uow(rotation=rot, teams=tuple(_team(rot.id, f"t{i}", i) for i in range(MAX_ROTATION_TEAMS)))
    with pytest.raises(RotationV2ServiceError) as exc:
        await add_team(
            server_id=100,
            actor=RotationActor(user_id=1),
            rotation=RotationRef.by_id(rot.id),
            name="overflow",
            now_utc=NOW,
            uow_factory=lambda: cap_uow,
        )
    assert exc.value.code is RotationV2ErrorCode.TEAM_CAPACITY_REACHED
    assert exc.value.context.alias == rot.alias

    dup_uow = _make_uow(rotation=rot, teams=(t1,))
    dup_uow.structure.create_team.side_effect = RotationTeamNameAlreadyExistsError(rotation_id=rot.id, name="ch19")
    with pytest.raises(RotationV2ServiceError) as exc:
        await add_team(
            server_id=100,
            actor=RotationActor(user_id=1),
            rotation=RotationRef.by_id(rot.id),
            name="ch19",
            now_utc=NOW,
            uow_factory=lambda: dup_uow,
        )
    assert exc.value.code is RotationV2ErrorCode.TEAM_ALREADY_EXISTS

    # Rename no-op vs running sticky refresh.
    noop_uow = _make_uow(rotation=rot, teams=(t1,))
    noop = await rename_team(
        server_id=100,
        actor=RotationActor(user_id=1),
        rotation=RotationRef.by_id(rot.id),
        team="ch19",
        new_name="ch19",
        now_utc=NOW,
        uow_factory=lambda: noop_uow,
    )
    assert noop.changed is False
    assert noop_uow.is_committed is False

    sticky_calls.clear()
    ren_uow = _make_uow(rotation=rot, teams=(t1,))
    ren_uow.structure.rename_team.return_value = replace(t1, name="ch21")
    renamed = await rename_team(
        server_id=100,
        actor=RotationActor(user_id=1),
        rotation=RotationRef.by_id(rot.id),
        team="ch19",
        new_name="ch21",
        now_utc=NOW,
        dispatcher=dispatcher,
        uow_factory=lambda: ren_uow,
    )
    assert renamed.changed is True
    assert len(sticky_calls) == 1

    # Rename duplicate error translation.
    dup_ren_uow = _make_uow(rotation=rot, teams=(t1, t2))
    dup_ren_uow.structure.rename_team.side_effect = RotationTeamNameAlreadyExistsError(
        rotation_id=rot.id,
        name="ch20",
    )
    with pytest.raises(RotationV2ServiceError) as exc:
        await rename_team(
            server_id=100,
            actor=RotationActor(user_id=1),
            rotation=RotationRef.by_id(rot.id),
            team="ch19",
            new_name="ch20",
            now_utc=NOW,
            uow_factory=lambda: dup_ren_uow,
        )
    assert exc.value.code is RotationV2ErrorCode.TEAM_ALREADY_EXISTS

    # Last slotted team guard while running (delete also skips preload on auth/guard failure).
    preload_mock = AsyncMock(
        return_value=PreloadedRotationCandidates(
            rotation_id=rot.id,
            candidates=LoadedSchedulingCandidates(
                candidates=(),
                eligibility_by_user={},
                ineligible_user_ids=frozenset(),
                window_start_utc=NOW,
                availability_end_utc=NOW + timedelta(hours=24),
            ),
        )
    )
    monkeypatch.setattr(teams_mod, "load_preloaded_candidates", preload_mock)
    guard_uow = _make_uow(rotation=rot, teams=(t1,), slots=(s1,))
    with pytest.raises(RotationV2ServiceError) as exc:
        await prepare_team_delete(
            server_id=100,
            actor=RotationActor(user_id=1),
            rotation=RotationRef.by_id(rot.id),
            team="ch19",
            uow_factory=lambda: guard_uow,
        )
    assert exc.value.code is RotationV2ErrorCode.LAST_SLOTTED_TEAM_RUNNING
    assert exc.value.context.alias == rot.alias
    assert exc.value.context.team_name == "ch19"

    with pytest.raises(RotationV2ServiceError) as exc:
        await delete_team(
            server_id=100,
            actor=RotationActor(user_id=99),
            rotation=RotationRef.by_id(rot.id),
            team="ch19",
            now_utc=NOW,
            uow_factory=lambda: guard_uow,
        )
    assert exc.value.code is RotationV2ErrorCode.PERMISSION_DENIED
    preload_mock.assert_not_awaited()

    with pytest.raises(RotationV2ServiceError) as exc:
        await delete_team(
            server_id=100,
            actor=RotationActor(user_id=1),
            rotation=RotationRef.by_id(rot.id),
            team="ch19",
            now_utc=NOW,
            uow_factory=lambda: guard_uow,
        )
    assert exc.value.code is RotationV2ErrorCode.LAST_SLOTTED_TEAM_RUNNING
    preload_mock.assert_not_awaited()

    # Empty team delete while running skips candidate projection, and emits sticky refresh on 2 -> 1.
    sticky_calls.clear()
    empty_team_uow = _make_uow(rotation=rot, teams=(t1, t2), slots=(s1,))
    empty_team_uow.structure.delete_team.return_value = 0
    empty_del = await delete_team(
        server_id=100,
        actor=RotationActor(user_id=1),
        rotation=RotationRef.by_id(rot.id),
        team="ch20",
        now_utc=NOW,
        dispatcher=dispatcher,
        uow_factory=lambda: empty_team_uow,
    )
    assert empty_del.deleted_slot_count == 0
    assert preload_mock.await_args is not None
    assert preload_mock.await_args.kwargs["preload_inputs"] is None
    assert len(sticky_calls) == 1

    # Deleting an empty 3rd team (3 -> 2) skips sticky refresh.
    sticky_calls.clear()
    three_team_uow = _make_uow(rotation=rot, teams=(t1, t2, t3), slots=(s1,))
    three_team_uow.structure.delete_team.return_value = 0
    await delete_team(
        server_id=100,
        actor=RotationActor(user_id=1),
        rotation=RotationRef.by_id(rot.id),
        team="ch21",
        now_utc=NOW,
        dispatcher=dispatcher,
        uow_factory=lambda: three_team_uow,
    )
    assert sticky_calls == []

    # Stopped rotation team delete skips Phase 1 auth/structure reads and candidate projection.
    preload_mock.reset_mock()
    stopped = _rotation(status=RotationStatus.STOPPED)
    st1 = _team(stopped.id, "ch19", 1)
    ss1 = _slot(stopped.id, st1.id, "Top")
    stopped_del_uow = _make_uow(rotation=stopped, teams=(st1,), slots=(ss1,))
    stopped_del = await delete_team(
        server_id=100,
        actor=RotationActor(user_id=1),
        rotation=RotationRef.by_id(stopped.id),
        team="ch19",
        now_utc=NOW,
        uow_factory=lambda: stopped_del_uow,
    )
    assert stopped_del.deleted_slot_count == 1
    assert stopped_del_uow.roster.list_leaders.await_count == 1
    assert stopped_del_uow.structure.list_teams.await_count == 1
    assert stopped_del_uow.structure.list_slots.await_count == 1
    assert preload_mock.await_args is not None
    assert preload_mock.await_args.kwargs["preload_inputs"] is None

    # Delete team closes active session (clamping ended_at >= started_at), captures scoped prompt IDs, and reschedules.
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
    team_fill = RotationFillRequestRecord(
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
        prompt_message_id=701,
        created_at=NOW,
        updated_at=NOW,
    )
    other_fill = replace(team_fill, id=uuid4(), slot_id=s2.id, prompt_message_id=702)
    team_checkin = RotationCheckinRecord(
        id=uuid4(),
        rotation_id=rot.id,
        slot_id=s1.id,
        user_id=5,
        shift_start_utc=NOW + timedelta(minutes=30),
        shift_end_utc=NOW + timedelta(hours=1),
        status=RotationCheckinStatus.PINGED,
        message_id=801,
        pinged_at=NOW,
        deadline_at=NOW + timedelta(minutes=25),
        resolved_at=None,
        created_at=NOW,
        updated_at=NOW,
    )
    other_checkin = replace(team_checkin, id=uuid4(), slot_id=s2.id, message_id=802)
    closed_sess = replace(active_sess, ended_at=future_start, end_reason=RotationPlaytimeEndReason.SLOT_DELETED)
    del_uow = _make_uow(
        rotation=rot,
        teams=(t1, t2),
        slots=(s1, s2),
        active_sessions=(active_sess,),
        active_fills=(team_fill, other_fill),
        active_checkins=(team_checkin, other_checkin),
    )
    del_uow.structure.delete_team.return_value = 1
    del_uow.playtime.close_session.return_value = closed_sess

    fill_mock = AsyncMock(
        return_value=ScheduleFillResult(
            rotation=rot,
            written_blocks=(),
            open_blocks=(),
            horizon_end_utc=NOW + timedelta(hours=24),
            effects=(StickyBoardEffect(server_id=100, channel_id=200, rotation_id=rot.id),),
        )
    )
    monkeypatch.setattr(scheduling_mod, "fill_open_blocks_in_uow", fill_mock)

    sticky_calls.clear()
    uow_enters = 0

    def _counting_uow_factory() -> Any:
        nonlocal uow_enters
        uow_enters += 1
        return del_uow

    del_res = await delete_team(
        server_id=100,
        actor=RotationActor(user_id=1),
        rotation=RotationRef.by_id(rot.id),
        team="ch19",
        now_utc=NOW,
        dispatcher=dispatcher,
        uow_factory=_counting_uow_factory,
    )
    # Exactly 2 UoWs: Phase 1 (auth + guard + preload inputs) and Phase 3 (locked delete + reschedule).
    assert uow_enters == 2
    assert del_res.closed_sessions == (closed_sess,)
    assert del_res.deleted_fill_message_ids == (701,)
    assert del_res.deleted_checkin_message_ids == (801,)
    close_payload = del_uow.playtime.close_session.await_args.args[0]
    assert close_payload.ended_at == future_start
    assert close_payload.end_reason is RotationPlaytimeEndReason.SLOT_DELETED
    fill_mock.assert_awaited_once()
    assert fill_mock.await_args is not None
    assert fill_mock.await_args.kwargs["preloaded_candidates"] is preload_mock.return_value.candidates
    assert len(sticky_calls) == 1

    # Preloaded candidates for a different rotation_id are discarded before calling fill_open_blocks_in_uow.
    preload_mock.return_value = PreloadedRotationCandidates(
        rotation_id=uuid4(),
        candidates=LoadedSchedulingCandidates(
            candidates=(),
            eligibility_by_user={},
            ineligible_user_ids=frozenset(),
            window_start_utc=NOW,
            availability_end_utc=NOW + timedelta(hours=24),
        ),
    )
    fill_mock.reset_mock()
    drift_uow = _make_uow(rotation=rot, teams=(t1, t2), slots=(s1, s2))
    drift_uow.structure.delete_team.return_value = 1
    await delete_team(
        server_id=100,
        actor=RotationActor(user_id=1),
        rotation=RotationRef.by_id(rot.id),
        team="ch19",
        now_utc=NOW,
        dispatcher=dispatcher,
        uow_factory=lambda: drift_uow,
    )
    assert fill_mock.await_args is not None
    assert fill_mock.await_args.kwargs["preloaded_candidates"] is None

    # Concurrent STOPPED -> RUNNING transition between Phase 1 and Phase 3 passes preloaded_candidates=None.
    fill_mock.reset_mock()
    preload_mock.reset_mock()
    st2 = _team(stopped.id, "ch20", 2)
    race_uow = _make_uow(
        rotation=stopped,
        teams=(st1, st2),
        slots=(ss1, _slot(stopped.id, st2.id, "B")),
    )
    race_uow.rotations.lock_for_update.return_value = replace(stopped, status=RotationStatus.RUNNING)
    race_uow.structure.delete_team.return_value = 1
    await delete_team(
        server_id=100,
        actor=RotationActor(user_id=1),
        rotation=RotationRef.by_id(stopped.id),
        team="ch19",
        now_utc=NOW,
        dispatcher=dispatcher,
        uow_factory=lambda: race_uow,
    )
    assert fill_mock.await_args is not None
    assert fill_mock.await_args.kwargs["preloaded_candidates"] is None
