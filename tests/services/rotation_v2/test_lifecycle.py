"""Unit tests for `services.rotation_v2.lifecycle`."""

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
    RotationPlaytimeEndReason,
    RotationStatus,
    RotationWakeKind,
)
from data.rotation_v2.errors import (
    RotationBlockConflictError,
    RotationExclusivityConflictKind,
    RotationPlaytimeSessionConflictError,
)
from data.rotation_v2.types import (
    CachedRotationChannelBinding,
    RotationBlockRecord,
    RotationCheckinRecord,
    RotationFillRequestRecord,
    RotationLeaderRecord,
    RotationMemberRecord,
    RotationPlaytimeSessionRecord,
    RotationRecord,
    RotationSchedulingSnapshot,
    RotationSlotRecord,
    RotationTeamRecord,
)
from services.rotation_v2 import lifecycle as lifecycle_mod
from services.rotation_v2.common import RotationActor, RotationRef
from services.rotation_v2.constants import RotationStopReason
from services.rotation_v2.effects import RotationEffectDispatcher, SchedulerWakeEffect, StickyBoardEffect
from services.rotation_v2.eligibility import (
    LoadedSchedulingCandidates,
    MemberEligibilityResult,
    RotationEligibilityFailure,
)
from services.rotation_v2.errors import RotationV2ErrorCode, RotationV2ServiceError
from services.rotation_v2.lifecycle import (
    SkippedSeedReason,
    auto_stop_rotation,
    start_rotation,
    stop_rotation,
)
from services.rotation_v2.sticky import StickyBoardStore
from tests.services.rotation_v2.service_helpers import guard_post_commit

BASE = datetime(2026, 12, 22, 0, 0, 0, tzinfo=UTC)


def _utc(hour: int, minute: int = 0) -> datetime:
    return BASE + timedelta(hours=hour, minutes=minute)


def _rotation(
    *,
    status: RotationStatus = RotationStatus.STOPPED,
    sticky_message_id: int | None = None,
) -> RotationRecord:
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
        sticky_message_id=sticky_message_id,
        started_at=_utc(6, 0) if status is RotationStatus.RUNNING else None,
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


def _slot(
    rotation_id: UUID,
    team_id: UUID,
    name: str = "Top",
    *,
    sort_order: int = 1,
    seeded_user_id: int | None = None,
    seeded_block_count: int | None = None,
) -> RotationSlotRecord:
    return RotationSlotRecord(
        id=uuid4(),
        rotation_id=rotation_id,
        team_id=team_id,
        name=name,
        sort_order=sort_order,
        seeded_user_id=seeded_user_id,
        seeded_block_count=seeded_block_count,
        priority_user_ids=(),
        created_at=_utc(5, 0),
        updated_at=_utc(5, 0),
    )


def _session(rotation_id: UUID, slot_id: UUID, user_id: int, started_at: datetime) -> RotationPlaytimeSessionRecord:
    return RotationPlaytimeSessionRecord(
        id=uuid4(),
        rotation_id=rotation_id,
        server_id=100,
        slot_id=slot_id,
        user_id=user_id,
        started_at=started_at,
        ended_at=None,
        end_reason=None,
        created_at=started_at,
    )


def _make_uow(
    *,
    rotation: RotationRecord | None,
    teams: tuple[RotationTeamRecord, ...] = (),
    slots: tuple[RotationSlotRecord, ...] = (),
    members: tuple[RotationMemberRecord, ...] = (),
    leaders: tuple[RotationLeaderRecord, ...] = (),
    active_fills: tuple[RotationFillRequestRecord, ...] = (),
    active_checkins: tuple[RotationCheckinRecord, ...] = (),
    closed_sessions: tuple[RotationPlaytimeSessionRecord, ...] = (),
) -> Any:
    committed = False
    current_rot = rotation
    written_blocks: list[RotationBlockRecord] = []

    def _is_committed() -> bool:
        return committed

    class _UoW:
        def __init__(self) -> None:
            self.written_blocks = written_blocks
            self.rotations = SimpleNamespace(
                get=AsyncMock(side_effect=lambda _: current_rot),
                lock_for_update=AsyncMock(side_effect=lambda **_: current_rot),
                set_status=AsyncMock(
                    side_effect=lambda payload: _update_rot(
                        status=payload.status,
                        horizon_end_utc=payload.horizon_end_utc,
                        started_at=payload.started_at,
                        updated_at=payload.curr_time,
                    )
                ),
                set_sticky_message_id=AsyncMock(
                    side_effect=lambda **kwargs: _update_rot(
                        sticky_message_id=kwargs["sticky_message_id"],
                        updated_at=kwargs["curr_time"],
                    )
                ),
                set_horizon_end_utc=AsyncMock(
                    side_effect=lambda payload: _update_rot(
                        horizon_end_utc=payload.horizon_end_utc,
                        updated_at=payload.curr_time,
                    )
                ),
            )
            self.roster = SimpleNamespace(
                list_leaders=AsyncMock(return_value=leaders),
                list_all_members=AsyncMock(return_value=members),
            )
            self.structure = SimpleNamespace(
                list_teams=AsyncMock(return_value=teams),
                list_slots=AsyncMock(return_value=slots),
                count_slots=AsyncMock(return_value=len(slots)),
                clear_all_seeds=AsyncMock(return_value=tuple(s.id for s in slots if s.seeded_user_id is not None)),
            )
            self.schedule = SimpleNamespace(
                get_user_server_blocks=AsyncMock(return_value=()),
                upsert_blocks=AsyncMock(side_effect=_upsert),
                delete_blocks=AsyncMock(side_effect=_delete),
                delete_blocks_from=AsyncMock(return_value=4),
                get_blocks=AsyncMock(
                    side_effect=lambda payload: tuple(
                        b for b in written_blocks if payload.start_utc <= b.block_start_utc < payload.end_utc
                    )
                ),
                get_scheduling_snapshot=AsyncMock(
                    side_effect=lambda payload: RotationSchedulingSnapshot(
                        rotation=current_rot or _rotation(),
                        teams=teams,
                        slots=slots,
                        members=members,
                        rotation_blocks=tuple(written_blocks),
                    )
                ),
            )
            self.playtime = SimpleNamespace(
                get_active_for_user=AsyncMock(return_value=None),
                start_session=AsyncMock(
                    side_effect=lambda payload: _session(
                        payload.rotation_id,
                        payload.slot_id,
                        payload.user_id,
                        payload.started_at,
                    )
                ),
                close_all_for_rotation=AsyncMock(return_value=closed_sessions),
            )
            self.checkins = SimpleNamespace(
                list_active_for_rotation=AsyncMock(return_value=active_checkins),
                cancel_all_for_rotation=AsyncMock(return_value=tuple(c.id for c in active_checkins)),
            )
            self.fills = SimpleNamespace(
                list_active_for_rotation=AsyncMock(return_value=active_fills),
                create=AsyncMock(
                    side_effect=lambda payload: RotationFillRequestRecord(
                        id=uuid4(),
                        rotation_id=payload.rotation_id,
                        slot_id=payload.slot_id,
                        holder_user_id=None,
                        requested_by_user_id=payload.requested_by_user_id,
                        reason=payload.reason,
                        gap_start_utc=payload.gap_start_utc,
                        gap_end_utc=payload.gap_end_utc,
                        current_target_block_utc=payload.current_target_block_utc,
                        status="active",  # type: ignore[arg-type]
                        pinged_user_ids=(),
                        next_ping_at=payload.next_ping_at,
                        prompt_message_id=None,
                        created_at=payload.curr_time,
                        updated_at=payload.curr_time,
                    )
                ),
                update_progress=AsyncMock(),
                cancel_all_for_rotation=AsyncMock(return_value=tuple(f.id for f in active_fills)),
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

    def _update_rot(**kwargs: Any) -> RotationRecord:
        nonlocal current_rot
        assert current_rot is not None
        current_rot = replace(current_rot, **kwargs)
        return current_rot

    def _upsert(payload: Any) -> tuple[RotationBlockRecord, ...]:
        created = [
            RotationBlockRecord(
                slot_id=b.slot_id,
                block_start_utc=b.block_start_utc,
                rotation_id=payload.rotation_id,
                server_id=payload.server_id,
                user_id=b.user_id,
                source=b.source,
                state=b.state,
                starts_new_stint=b.starts_new_stint,
                created_at=payload.curr_time,
                updated_at=payload.curr_time,
            )
            for b in payload.blocks
        ]
        written_blocks.extend(created)
        return tuple(created)

    def _delete(payload: Any) -> tuple[RotationBlockRecord, ...]:
        removed = [
            b for b in written_blocks if b.slot_id == payload.slot_id and b.block_start_utc in payload.block_starts_utc
        ]
        for b in removed:
            written_blocks.remove(b)
        return tuple(removed)

    return _UoW()


async def test_start_rotation_validation_guards():
    rot_running = _rotation(status=RotationStatus.RUNNING)
    leader = RotationLeaderRecord(rotation_id=rot_running.id, user_id=1, promoted_at=_utc(5, 0), sort_order=1)
    uow_running = _make_uow(rotation=rot_running, leaders=(leader,))
    with pytest.raises(RotationV2ServiceError) as exc_info:
        await start_rotation(
            server_id=100,
            actor=RotationActor(user_id=1),
            rotation=RotationRef.by_id(rot_running.id),
            uow_factory=lambda: uow_running,
        )
    assert exc_info.value.code is RotationV2ErrorCode.ALREADY_RUNNING

    rot_no_teams = _rotation(status=RotationStatus.STOPPED)
    uow_no_teams = _make_uow(rotation=rot_no_teams, teams=())
    with pytest.raises(RotationV2ServiceError) as exc_info:
        await start_rotation(
            server_id=100,
            actor=RotationActor(user_id=1, is_server_admin=True),
            rotation=RotationRef.by_id(rot_no_teams.id),
            uow_factory=lambda: uow_no_teams,
        )
    assert exc_info.value.code is RotationV2ErrorCode.NO_TEAMS_CONFIGURED

    rot_no_slots = _rotation(status=RotationStatus.STOPPED)
    team = _team(rot_no_slots.id)
    uow_no_slots = _make_uow(rotation=rot_no_slots, teams=(team,), slots=())
    with pytest.raises(RotationV2ServiceError) as exc_info:
        await start_rotation(
            server_id=100,
            actor=RotationActor(user_id=1, is_server_admin=True),
            rotation=RotationRef.by_id(rot_no_slots.id),
            uow_factory=lambda: uow_no_slots,
        )
    assert exc_info.value.code is RotationV2ErrorCode.NO_SLOTS_CONFIGURED


async def test_start_rotation_consumes_valid_and_skipped_seeds_and_emits_horizon_wake():
    rot = _rotation(status=RotationStatus.STOPPED)
    team = _team(rot.id)
    slot_ok = _slot(rot.id, team.id, "Top", sort_order=1, seeded_user_id=1, seeded_block_count=2)
    slot_non_member = _slot(rot.id, team.id, "Bot", sort_order=2, seeded_user_id=99, seeded_block_count=1)
    slot_inelig = _slot(rot.id, team.id, "Left", sort_order=3, seeded_user_id=2, seeded_block_count=1)
    slot_conflict = _slot(rot.id, team.id, "Right", sort_order=4, seeded_user_id=3, seeded_block_count=1)
    members = tuple(
        RotationMemberRecord(rotation_id=rot.id, user_id=uid, joined_at=_utc(5, 0), sort_order=uid) for uid in (1, 2, 3)
    )
    uow = _make_uow(
        rotation=rot,
        teams=(team,),
        slots=(slot_ok, slot_non_member, slot_inelig, slot_conflict),
        members=members,
    )

    # User 3 conflicts on playtime session start; blocks written for slot_conflict must roll back
    # and conflict_rotation_id must be populated from the active session lookup.
    conflict_rot_id = uuid4()

    async def _start_session(payload):
        if payload.user_id == 3:
            raise RotationPlaytimeSessionConflictError(
                conflict_kind=RotationExclusivityConflictKind.SERVER_USER,
                slot_id=payload.slot_id,
                user_id=3,
            )
        return _session(payload.rotation_id, payload.slot_id, payload.user_id, payload.started_at)

    async def _get_active_for_user(*, server_id: int, user_id: int):
        if user_id == 3 and uow.playtime.start_session.await_count > 0:
            return _session(conflict_rot_id, uuid4(), 3, _utc(5, 30))
        return None

    uow.playtime.start_session.side_effect = _start_session
    uow.playtime.get_active_for_user.side_effect = _get_active_for_user

    cache = RotationChannelCache(uow_factory=lambda: uow)
    cache.put_server_bindings(
        server_id=100,
        bindings=(
            CachedRotationChannelBinding(
                server_id=100,
                channel_id=200,
                rotation_id=rot.id,
                alias="main",
                status=RotationStatus.STOPPED,
            ),
        ),
    )
    wakes: list[SchedulerWakeEffect] = []
    stickies: list[StickyBoardEffect] = []
    dispatcher = RotationEffectDispatcher(
        channel_cache=cache,
        sticky_store=StickyBoardStore(),
        wake_handler=lambda eff: wakes.append(eff),
        sticky_handler=AsyncMock(side_effect=lambda eff: stickies.append(eff)),
    )

    loader = AsyncMock(
        return_value=LoadedSchedulingCandidates(
            candidates=(),
            eligibility_by_user={
                1: MemberEligibilityResult(user_id=1, failures=(), timezone="UTC"),
                2: MemberEligibilityResult(
                    user_id=2,
                    failures=(RotationEligibilityFailure.MISSING_TIMEZONE,),
                ),
                3: MemberEligibilityResult(user_id=3, failures=(), timezone="UTC"),
            },
            ineligible_user_ids=frozenset({2}),
            window_start_utc=_utc(6, 0),
            availability_end_utc=_utc(48, 0),
        )
    )

    res = await start_rotation(
        server_id=100,
        actor=RotationActor(user_id=1, is_server_admin=True),
        rotation=RotationRef.by_id(rot.id),
        now_utc=_utc(6, 12),
        dispatcher=dispatcher,
        uow_factory=lambda: uow,
        candidate_loader=loader,
    )

    assert res.rotation.status is RotationStatus.RUNNING
    assert uow.structure.clear_all_seeds.await_count == 1
    assert len(res.accepted_seeds) == 1
    assert res.accepted_seeds[0].user_id == 1
    assert res.accepted_seeds[0].start_utc == _utc(6, 12)
    assert res.accepted_seeds[0].end_utc == _utc(7, 0)
    assert {w.reason for w in res.skipped_seeds} == {
        SkippedSeedReason.NOT_ROSTER_MEMBER,
        SkippedSeedReason.INELIGIBLE,
        SkippedSeedReason.CONFLICT_OTHER_ROTATION,
    }
    conflict_warning = next(w for w in res.skipped_seeds if w.user_id == 3)
    assert conflict_warning.conflict_rotation_id == conflict_rot_id
    assert res.has_imminent_open_gaps is True
    assert cache.peek_binding(server_id=100, channel_id=200) == CachedRotationChannelBinding(
        server_id=100,
        channel_id=200,
        rotation_id=rot.id,
        alias="main",
        status=RotationStatus.RUNNING,
    )
    assert any(w.wake_kind is RotationWakeKind.HORIZON_REPLENISH for w in wakes)
    assert any(w.wake_kind is RotationWakeKind.PLAYTIME_BOUNDARY and w.wake_at_utc == _utc(7, 0) for w in wakes)
    assert len(stickies) == 1
    assert stickies[0].remove is False
    # Seed blocks written for user 3 should have been deleted on playtime conflict.
    assert not any(b.slot_id == slot_conflict.id and b.source is RotationBlockSource.SEED for b in uow.written_blocks)


async def test_start_rotation_omits_sticky_when_all_imminent_blocks_seeded():
    rot = _rotation(status=RotationStatus.STOPPED)
    team = _team(rot.id)
    slot = _slot(rot.id, team.id, "Top", seeded_user_id=1, seeded_block_count=2)
    member = RotationMemberRecord(rotation_id=rot.id, user_id=1, joined_at=_utc(5, 0), sort_order=1)
    uow = _make_uow(rotation=rot, teams=(team,), slots=(slot,), members=(member,))
    stickies: list[StickyBoardEffect] = []
    dispatcher = RotationEffectDispatcher(
        channel_cache=RotationChannelCache(uow_factory=lambda: uow),
        sticky_store=StickyBoardStore(),
        sticky_handler=AsyncMock(side_effect=lambda eff: stickies.append(eff)),
    )
    loader = AsyncMock(
        return_value=LoadedSchedulingCandidates(
            candidates=(),
            eligibility_by_user={1: MemberEligibilityResult(user_id=1, failures=(), timezone="UTC")},
            ineligible_user_ids=frozenset(),
            window_start_utc=_utc(6, 0),
            availability_end_utc=_utc(48, 0),
        )
    )

    res = await start_rotation(
        server_id=100,
        actor=RotationActor(user_id=1, is_server_admin=True),
        rotation=RotationRef.by_id(rot.id),
        now_utc=_utc(6, 16),
        dispatcher=dispatcher,
        uow_factory=lambda: uow,
        candidate_loader=loader,
    )
    assert res.has_imminent_open_gaps is False
    assert stickies == []


async def test_stop_rotation_and_auto_stop_rotation():
    rot = _rotation(status=RotationStatus.RUNNING, sticky_message_id=777)
    sess = _session(rot.id, uuid4(), 1, _utc(5, 30))
    closed_sess = replace(sess, ended_at=_utc(6, 10), end_reason=RotationPlaytimeEndReason.ROTATION_STOPPED)
    uow = _make_uow(rotation=rot, closed_sessions=(closed_sess,))
    cache = RotationChannelCache(uow_factory=lambda: uow)
    cache.put_server_bindings(
        server_id=100,
        bindings=(
            CachedRotationChannelBinding(
                server_id=100,
                channel_id=200,
                rotation_id=rot.id,
                alias="main",
                status=RotationStatus.RUNNING,
            ),
        ),
    )
    stickies: list[StickyBoardEffect] = []
    dispatcher = RotationEffectDispatcher(
        channel_cache=cache,
        sticky_store=StickyBoardStore(),
        sticky_handler=AsyncMock(side_effect=lambda eff: stickies.append(eff)),
    )

    res = await stop_rotation(
        server_id=100,
        actor=RotationActor(user_id=1, is_server_admin=True),
        rotation=RotationRef.by_id(rot.id),
        now_utc=_utc(6, 10),
        dispatcher=dispatcher,
        uow_factory=lambda: uow,
    )
    assert res.rotation.status is RotationStatus.STOPPED
    assert res.rotation.sticky_message_id is None
    assert res.reason is RotationStopReason.MANUAL
    assert res.deleted_block_count == 4
    assert res.closed_sessions == (closed_sess,)
    assert stickies == [
        StickyBoardEffect(server_id=100, channel_id=200, rotation_id=rot.id, remove=True, sticky_message_id=777)
    ]

    # auto_stop rejects MANUAL.
    with pytest.raises(ValueError, match="non-manual"):
        await auto_stop_rotation(
            server_id=100,
            rotation=RotationRef.by_id(rot.id),
            reason=RotationStopReason.MANUAL,
            uow_factory=lambda: uow,
        )

    # auto_stop returns None idempotently when already stopped.
    stopped_uow = _make_uow(rotation=_rotation(status=RotationStatus.STOPPED))
    assert (
        await auto_stop_rotation(
            server_id=100,
            rotation=RotationRef.by_id(rot.id),
            reason=RotationStopReason.CHANNEL_DELETED,
            dispatcher=dispatcher,
            uow_factory=lambda: stopped_uow,
        )
        is None
    )

    # auto_stop succeeds without actor auth when running.
    running_uow = _make_uow(rotation=_rotation(status=RotationStatus.RUNNING))
    auto_res = await auto_stop_rotation(
        server_id=100,
        rotation=RotationRef.by_id(rot.id),
        reason=RotationStopReason.CHANNEL_LOCKED,
        now_utc=_utc(6, 15),
        dispatcher=dispatcher,
        uow_factory=lambda: running_uow,
    )
    assert auto_res is not None
    assert auto_res.reason is RotationStopReason.CHANNEL_LOCKED
    assert auto_res.rotation.status is RotationStatus.STOPPED

    # auto_stop returns None when the rotation is missing.
    missing_uow = _make_uow(rotation=None)
    assert (
        await auto_stop_rotation(
            server_id=100,
            rotation=RotationRef.by_id(uuid4()),
            reason=RotationStopReason.CHANNEL_DELETED,
            dispatcher=dispatcher,
            uow_factory=lambda: missing_uow,
        )
        is None
    )

    # auto_stop re-raises unexpected RotationV2ServiceError codes.
    broken_uow = _make_uow(rotation=rot)
    broken_uow.rotations.lock_for_update.side_effect = RotationV2ServiceError.permission_denied(action="stop")
    with pytest.raises(RotationV2ServiceError) as exc_info:
        await auto_stop_rotation(
            server_id=100,
            rotation=RotationRef.by_id(rot.id),
            reason=RotationStopReason.CHANNEL_DELETED,
            dispatcher=dispatcher,
            uow_factory=lambda: broken_uow,
        )
    assert exc_info.value.code is RotationV2ErrorCode.PERMISSION_DENIED

    # stop_rotation enforces leader/admin auth and running state.
    with pytest.raises(RotationV2ServiceError) as exc_info:
        await stop_rotation(
            server_id=100,
            actor=RotationActor(user_id=99),
            rotation=RotationRef.by_id(rot.id),
            dispatcher=dispatcher,
            uow_factory=lambda: _make_uow(rotation=_rotation(status=RotationStatus.RUNNING)),
        )
    assert exc_info.value.code is RotationV2ErrorCode.PERMISSION_DENIED

    with pytest.raises(RotationV2ServiceError) as exc_info:
        await stop_rotation(
            server_id=100,
            actor=RotationActor(user_id=1, is_server_admin=True),
            rotation=RotationRef.by_id(rot.id),
            dispatcher=dispatcher,
            uow_factory=lambda: _make_uow(rotation=_rotation(status=RotationStatus.STOPPED)),
        )
    assert exc_info.value.code is RotationV2ErrorCode.ALREADY_STOPPED


async def test_start_rotation_skips_invalid_duration_and_duplicate_user_seeds():
    rot = _rotation(status=RotationStatus.STOPPED)
    team = _team(rot.id)
    slot_bad_dur = _slot(rot.id, team.id, "Top", sort_order=1, seeded_user_id=1, seeded_block_count=37)
    slot_first = _slot(rot.id, team.id, "Mid", sort_order=2, seeded_user_id=2, seeded_block_count=1)
    slot_dup = _slot(rot.id, team.id, "Bot", sort_order=3, seeded_user_id=2, seeded_block_count=1)
    members = (
        RotationMemberRecord(rotation_id=rot.id, user_id=1, joined_at=_utc(5, 0), sort_order=1),
        RotationMemberRecord(rotation_id=rot.id, user_id=2, joined_at=_utc(5, 0), sort_order=2),
    )
    uow = _make_uow(
        rotation=rot,
        teams=(team,),
        slots=(slot_bad_dur, slot_first, slot_dup),
        members=members,
    )
    loader = AsyncMock(
        return_value=LoadedSchedulingCandidates(
            candidates=(),
            eligibility_by_user={
                1: MemberEligibilityResult(user_id=1, failures=(), timezone="UTC"),
                2: MemberEligibilityResult(user_id=2, failures=(), timezone="UTC"),
            },
            ineligible_user_ids=frozenset(),
            window_start_utc=_utc(6, 0),
            availability_end_utc=_utc(48, 0),
        )
    )

    res = await start_rotation(
        server_id=100,
        actor=RotationActor(user_id=1, is_server_admin=True),
        rotation=RotationRef.by_id(rot.id),
        now_utc=_utc(6, 12),
        uow_factory=lambda: uow,
        candidate_loader=loader,
    )
    assert [s.slot.id for s in res.accepted_seeds] == [slot_first.id]
    skipped_by_slot = {w.slot.id: w.reason for w in res.skipped_seeds}
    assert skipped_by_slot == {
        slot_bad_dur.id: SkippedSeedReason.INVALID_DURATION,
        slot_dup.id: SkippedSeedReason.DUPLICATE_USER,
    }


async def test_start_rotation_unauthorized_skips_preload_and_batches_missing_seed_eligibility(
    monkeypatch: pytest.MonkeyPatch,
):
    rot = _rotation(status=RotationStatus.STOPPED)
    team = _team(rot.id)
    slot_a = _slot(rot.id, team.id, "Top", sort_order=1, seeded_user_id=1, seeded_block_count=1)
    slot_b = _slot(rot.id, team.id, "Mid", sort_order=2, seeded_user_id=2, seeded_block_count=1)
    members = (
        RotationMemberRecord(rotation_id=rot.id, user_id=1, joined_at=_utc(5, 0), sort_order=1),
        RotationMemberRecord(rotation_id=rot.id, user_id=2, joined_at=_utc(5, 0), sort_order=2),
    )
    uow = _make_uow(rotation=rot, teams=(team,), slots=(slot_a, slot_b), members=members)
    loader = AsyncMock(
        return_value=LoadedSchedulingCandidates(
            candidates=(),
            eligibility_by_user={},
            ineligible_user_ids=frozenset(),
            window_start_utc=_utc(6, 0),
            availability_end_utc=_utc(48, 0),
        )
    )

    with pytest.raises(RotationV2ServiceError) as exc_info:
        await start_rotation(
            server_id=100,
            actor=RotationActor(user_id=99),
            rotation=RotationRef.by_id(rot.id),
            uow_factory=lambda: uow,
            candidate_loader=loader,
        )
    assert exc_info.value.code is RotationV2ErrorCode.PERMISSION_DENIED
    loader.assert_not_awaited()

    # Both seeded members are absent from preloaded_eligibility; verify one batched lookup.
    batch_elig = AsyncMock(
        return_value={
            1: MemberEligibilityResult(user_id=1, failures=(), timezone="UTC"),
            2: MemberEligibilityResult(user_id=2, failures=(), timezone="UTC"),
        }
    )
    monkeypatch.setattr(lifecycle_mod, "load_member_eligibility", batch_elig)
    res = await start_rotation(
        server_id=100,
        actor=RotationActor(user_id=1, is_server_admin=True),
        rotation=RotationRef.by_id(rot.id),
        now_utc=_utc(6, 12),
        uow_factory=lambda: uow,
        candidate_loader=loader,
    )
    assert {s.user_id for s in res.accepted_seeds} == {1, 2}
    batch_elig.assert_awaited_once()
    assert batch_elig.await_args is not None
    assert set(batch_elig.await_args.kwargs["user_ids"]) == {1, 2}


async def test_start_rotation_skips_precheck_and_upsert_block_conflicts():
    rot = _rotation(status=RotationStatus.STOPPED)
    team = _team(rot.id)
    slot_blocks = _slot(rot.id, team.id, "Top", sort_order=1, seeded_user_id=1, seeded_block_count=1)
    slot_session = _slot(rot.id, team.id, "Mid", sort_order=2, seeded_user_id=2, seeded_block_count=1)
    slot_upsert = _slot(rot.id, team.id, "Bot", sort_order=3, seeded_user_id=3, seeded_block_count=1)
    members = tuple(
        RotationMemberRecord(rotation_id=rot.id, user_id=uid, joined_at=_utc(5, 0), sort_order=uid) for uid in (1, 2, 3)
    )
    uow = _make_uow(
        rotation=rot,
        teams=(team,),
        slots=(slot_blocks, slot_session, slot_upsert),
        members=members,
    )
    conflict_a = uuid4()
    conflict_b = uuid4()
    conflict_c = uuid4()

    async def _user_server_blocks(*, server_id: int, user_id: int, start_utc: datetime, end_utc: datetime):
        if user_id == 1:
            return (
                RotationBlockRecord(
                    slot_id=uuid4(),
                    block_start_utc=_utc(6, 0),
                    rotation_id=conflict_a,
                    server_id=100,
                    user_id=1,
                    source=RotationBlockSource.AUTO,
                    state="confirmed",  # type: ignore[arg-type]
                    starts_new_stint=False,
                    created_at=_utc(5, 0),
                    updated_at=_utc(5, 0),
                ),
            )
        return ()

    async def _active_for_user(*, server_id: int, user_id: int):
        if user_id == 2:
            return _session(conflict_b, uuid4(), 2, _utc(5, 30))
        return None

    orig_upsert = uow.schedule.upsert_blocks.side_effect

    async def _upsert(payload):
        if any(b.user_id == 3 for b in payload.blocks):
            raise RotationBlockConflictError(
                block_start_utc=_utc(6, 0),
                conflict_kind=RotationExclusivityConflictKind.SERVER_USER,
                user_id=3,
                slot_id=slot_upsert.id,
                conflict_rotation_id=conflict_c,
                constraint_name="uq_rotation_blocks_server_user_block",
            )
        return orig_upsert(payload)

    uow.schedule.get_user_server_blocks.side_effect = _user_server_blocks
    uow.playtime.get_active_for_user.side_effect = _active_for_user
    uow.schedule.upsert_blocks.side_effect = _upsert

    loader = AsyncMock(
        return_value=LoadedSchedulingCandidates(
            candidates=(),
            eligibility_by_user={
                1: MemberEligibilityResult(user_id=1, failures=(), timezone="UTC"),
                2: MemberEligibilityResult(user_id=2, failures=(), timezone="UTC"),
                3: MemberEligibilityResult(user_id=3, failures=(), timezone="UTC"),
            },
            ineligible_user_ids=frozenset(),
            window_start_utc=_utc(6, 0),
            availability_end_utc=_utc(48, 0),
        )
    )

    res = await start_rotation(
        server_id=100,
        actor=RotationActor(user_id=1, is_server_admin=True),
        rotation=RotationRef.by_id(rot.id),
        now_utc=_utc(6, 12),
        uow_factory=lambda: uow,
        candidate_loader=loader,
    )
    assert res.accepted_seeds == ()
    by_user = {w.user_id: w for w in res.skipped_seeds}
    assert by_user[1].conflict_rotation_id == conflict_a
    assert by_user[2].conflict_rotation_id == conflict_b
    assert by_user[3].conflict_rotation_id == conflict_c
    assert all(w.reason is SkippedSeedReason.CONFLICT_OTHER_ROTATION for w in res.skipped_seeds)


async def test_start_rotation_marks_first_seed_block_new_stint_and_collapses_playtime_wakes():
    rot = _rotation(status=RotationStatus.STOPPED)
    team = _team(rot.id)
    slot_short = _slot(rot.id, team.id, "Top", sort_order=1, seeded_user_id=1, seeded_block_count=2)
    slot_long = _slot(rot.id, team.id, "Bot", sort_order=2, seeded_user_id=2, seeded_block_count=4)
    members = tuple(
        RotationMemberRecord(rotation_id=rot.id, user_id=uid, joined_at=_utc(5, 0), sort_order=uid) for uid in (1, 2)
    )
    uow = _make_uow(rotation=rot, teams=(team,), slots=(slot_short, slot_long), members=members)
    wakes: list[SchedulerWakeEffect] = []
    dispatcher = RotationEffectDispatcher(
        channel_cache=RotationChannelCache(uow_factory=lambda: uow),
        sticky_store=StickyBoardStore(),
        wake_handler=lambda eff: wakes.append(eff),
    )
    loader = AsyncMock(
        return_value=LoadedSchedulingCandidates(
            candidates=(),
            eligibility_by_user={
                1: MemberEligibilityResult(user_id=1, failures=(), timezone="UTC"),
                2: MemberEligibilityResult(user_id=2, failures=(), timezone="UTC"),
            },
            ineligible_user_ids=frozenset(),
            window_start_utc=_utc(6, 0),
            availability_end_utc=_utc(48, 0),
        )
    )

    res = await start_rotation(
        server_id=100,
        actor=RotationActor(user_id=1, is_server_admin=True),
        rotation=RotationRef.by_id(rot.id),
        now_utc=_utc(6, 12),
        dispatcher=dispatcher,
        uow_factory=lambda: uow,
        candidate_loader=loader,
    )
    assert len(res.accepted_seeds) == 2
    short_blocks = sorted(
        (b for b in uow.written_blocks if b.slot_id == slot_short.id),
        key=lambda b: b.block_start_utc,
    )
    assert [b.starts_new_stint for b in short_blocks] == [True, False]
    long_blocks = sorted(
        (b for b in uow.written_blocks if b.slot_id == slot_long.id),
        key=lambda b: b.block_start_utc,
    )
    assert [b.starts_new_stint for b in long_blocks] == [True, False, False, False]
    playtime_wakes = [w for w in wakes if w.wake_kind is RotationWakeKind.PLAYTIME_BOUNDARY]
    assert playtime_wakes == [
        SchedulerWakeEffect(
            wake_kind=RotationWakeKind.PLAYTIME_BOUNDARY,
            wake_at_utc=_utc(7, 0),
            rotation_id=rot.id,
        )
    ]
