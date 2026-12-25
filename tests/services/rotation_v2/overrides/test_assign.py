"""Unit tests for `services.rotation_v2.overrides.assign`."""

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from data.rotation_v2.constants import (
    RotationBlockSource,
    RotationBlockState,
    RotationCheckinStatus,
    RotationFillStatus,
    RotationOptOutReason,
    RotationPlaytimeEndReason,
    RotationStatus,
    RotationWakeKind,
)
from data.rotation_v2.errors import (
    RotationBlockConflictError,
    RotationExclusivityConflictKind,
    RotationPlaytimeSessionConflictError,
)
from data.rotation_v2.types import RotationOptOutRecord
from services.availability.errors import AvailabilityError
from services.rotation_v2.common import RotationActor, RotationRef
from services.rotation_v2.constants import MAX_SHIFT_BLOCKS
from services.rotation_v2.effects import SchedulerWakeEffect, StickyBoardEffect
from services.rotation_v2.eligibility import MemberEligibilityResult, RotationEligibilityFailure
from services.rotation_v2.errors import RotationV2ErrorCode, RotationV2ServiceError
from services.rotation_v2.grid import iter_30m_blocks
from services.rotation_v2.overrides import assign as assign_mod
from services.rotation_v2.overrides import common as common_mod
from services.rotation_v2.overrides.assign import assign_slot
from tests.services.rotation_v2.overrides.helpers import make_dispatcher, make_leader, make_member
from tests.services.rotation_v2.shift_fakes import (
    build_shift_uow_factory,
    make_block,
    make_candidate_loader,
    make_checkin,
    make_fill,
    make_rotation,
    make_session,
    make_slot,
    make_team,
    utc_at,
)


@pytest.fixture(autouse=True)
def _default_eligible(monkeypatch: pytest.MonkeyPatch):
    async def _elig(*, user_ids, **_kwargs):
        return {uid: MemberEligibilityResult(user_id=uid, timezone="UTC") for uid in user_ids}

    monkeypatch.setattr(assign_mod, "load_member_eligibility", _elig)


async def test_assign_slot_guards_and_timezone_fast_path(monkeypatch: pytest.MonkeyPatch):
    rot = make_rotation(horizon_end_utc=utc_at(16, 0))
    stopped = make_rotation(status=RotationStatus.STOPPED)
    team = make_team(rot.id, "ch19")
    slot = make_slot(rot.id, team.id, "Top")
    uow_factory, _ = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=(make_member(rot.id, 10),),
        leaders=(make_leader(rot.id, 1),),
    )

    # Stopped rotation rejected.
    stopped_factory, _ = build_shift_uow_factory(
        rotation=stopped,
        teams=(make_team(stopped.id, "ch19"),),
        leaders=(make_leader(stopped.id, 1),),
    )
    with pytest.raises(RotationV2ServiceError) as exc:
        await assign_slot(
            server_id=100,
            actor=RotationActor(user_id=1),
            rotation=RotationRef.by_id(stopped.id),
            slot="Top",
            user_id=10,
            now_utc=utc_at(8, 0),
            uow_factory=stopped_factory,
        )
    assert exc.value.code is RotationV2ErrorCode.ROTATION_NOT_RUNNING

    # Unauthorized caller rejected.
    with pytest.raises(RotationV2ServiceError) as exc:
        await assign_slot(
            server_id=100,
            actor=RotationActor(user_id=99),
            rotation=RotationRef.by_id(rot.id),
            slot="Top",
            user_id=10,
            now_utc=utc_at(8, 0),
            uow_factory=uow_factory,
        )
    assert exc.value.code is RotationV2ErrorCode.PERMISSION_DENIED

    # Non-roster target rejected.
    with pytest.raises(RotationV2ServiceError) as exc:
        await assign_slot(
            server_id=100,
            actor=RotationActor(user_id=1),
            rotation=RotationRef.by_id(rot.id),
            slot="Top",
            user_id=77,
            now_utc=utc_at(8, 0),
            uow_factory=uow_factory,
        )
    assert exc.value.code is RotationV2ErrorCode.USER_NOT_IN_ROSTER

    # Ineligible member rejected.
    monkeypatch.setattr(
        assign_mod,
        "load_member_eligibility",
        AsyncMock(
            return_value={
                10: MemberEligibilityResult(
                    user_id=10,
                    failures=(RotationEligibilityFailure.MISSING_CHARACTER,),
                )
            }
        ),
    )
    with pytest.raises(RotationV2ServiceError) as exc:
        await assign_slot(
            server_id=100,
            actor=RotationActor(user_id=1),
            rotation=RotationRef.by_id(rot.id),
            slot="Top",
            user_id=10,
            now_utc=utc_at(8, 0),
            uow_factory=uow_factory,
        )
    assert exc.value.code is RotationV2ErrorCode.MEMBER_INELIGIBLE

    # Restore eligibility and verify timezone is skipped for "now" + relative duration, required for future "when".
    monkeypatch.setattr(
        assign_mod,
        "load_member_eligibility",
        AsyncMock(return_value={10: MemberEligibilityResult(user_id=10, timezone="UTC")}),
    )
    tz_mock = AsyncMock(return_value=SimpleNamespace(timezone=None))
    monkeypatch.setattr(common_mod, "get_user_settings", tz_mock)
    immediate = await assign_slot(
        server_id=100,
        actor=RotationActor(user_id=1),
        rotation=RotationRef.by_id(rot.id),
        slot="Top",
        user_id=10,
        raw_duration="31m",
        now_utc=utc_at(8, 10),
        uow_factory=uow_factory,
    )
    tz_mock.assert_not_awaited()
    assert immediate.block_count == 2  # 31m rounds up to 2 blocks.
    assert immediate.is_immediate is True
    assert immediate.is_imminent is True
    assert immediate.start_utc == utc_at(8, 0)
    assert immediate.end_utc == utc_at(9, 0)
    assert all(b.state is RotationBlockState.CONFIRMED for b in immediate.written_blocks)
    assert all(b.source is RotationBlockSource.MANUAL for b in immediate.written_blocks)

    with pytest.raises(AvailabilityError):
        await assign_slot(
            server_id=100,
            actor=RotationActor(user_id=1),
            rotation=RotationRef.by_id(rot.id),
            slot="Top",
            user_id=10,
            raw_when="10:00",
            now_utc=utc_at(8, 10),
            uow_factory=uow_factory,
        )

    # Outside horizon rejected.
    tz_mock.return_value = SimpleNamespace(timezone="UTC")
    with pytest.raises(RotationV2ServiceError) as exc:
        await assign_slot(
            server_id=100,
            actor=RotationActor(user_id=1),
            rotation=RotationRef.by_id(rot.id),
            slot="Top",
            user_id=10,
            raw_when="15:30",
            raw_duration="1h",
            now_utc=utc_at(8, 10),
            uow_factory=uow_factory,
        )
    assert exc.value.code is RotationV2ErrorCode.WHEN_OUTSIDE_HORIZON


async def test_assign_slot_overwrites_active_holder_reverts_tail_and_clears_assignee_opt_outs(
    monkeypatch: pytest.MonkeyPatch,
):
    rot = make_rotation(horizon_end_utc=utc_at(18, 0))
    team = make_team(rot.id, "ch19")
    slot = make_slot(rot.id, team.id, "Top")
    now = utc_at(8, 10)
    # Existing holder 20 holds 8:00-10:00 CONFIRMED with an active session and a check-in.
    blocks = [
        make_block(
            rot.id,
            slot.id,
            20,
            tick,
            source=RotationBlockSource.AUTO,
            state=RotationBlockState.CONFIRMED,
        )
        for tick in iter_30m_blocks(start_utc=utc_at(8, 0), end_utc=utc_at(10, 0))
    ]
    active_session = make_session(rot.id, slot.id, 20, started_at=utc_at(8, 0))
    checkin = make_checkin(
        rot.id,
        slot.id,
        20,
        shift_start_utc=utc_at(8, 30),
        shift_end_utc=utc_at(9, 0),
        pinged_at=utc_at(8, 15),
        deadline_at=utc_at(8, 25),
        message_id=501,
    )
    opt_out = RotationOptOutRecord(
        rotation_id=rot.id,
        user_id=10,
        block_start_utc=utc_at(8, 0),
        reason=RotationOptOutReason.COVER_REQUESTED,
        created_at=utc_at(7, 0),
    )
    dispatcher, dispatched = make_dispatcher()
    uow_factory, state = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=(make_member(rot.id, 10), make_member(rot.id, 20)),
        leaders=(make_leader(rot.id, 1),),
        blocks=blocks,
        sessions=[active_session],
        checkins=[checkin],
        opt_outs=[opt_out],
    )
    monkeypatch.setattr(common_mod, "get_user_settings", AsyncMock(return_value=SimpleNamespace(timezone="UTC")))

    result = await assign_slot(
        server_id=100,
        actor=RotationActor(user_id=1),
        rotation=RotationRef.by_id(rot.id),
        slot="Top",
        user_id=10,
        raw_duration="1h",
        now_utc=now,
        dispatcher=dispatcher,  # type: ignore[arg-type]
        uow_factory=uow_factory,
    )

    assert result.assigned_user_id == 10
    assert result.start_utc == utc_at(8, 0)
    assert result.end_utc == utc_at(9, 0)
    assert len(result.displaced_blocks) == 2
    assert len(result.displaced_spans) == 1
    assert result.displaced_spans[0].user_id == 20
    assert result.displaced_spans[0].start_utc == utc_at(8, 0)
    assert result.displaced_spans[0].end_utc == utc_at(9, 0)

    # Displaced holder playtime closed as OVERWRITTEN; assignee session started at now.
    assert len(result.closed_sessions) == 1
    assert result.closed_sessions[0].end_reason is RotationPlaytimeEndReason.OVERWRITTEN
    assert result.closed_sessions[0].ended_at == now
    assert result.started_session is not None
    assert result.started_session.user_id == 10
    assert result.started_session.started_at == now

    # Displaced player must NOT be opted out; assignee opt-out cleared.
    assert not any(key[1] == 20 for key in state["opt_outs"])
    assert (rot.id, 10, utc_at(8, 0)) not in state["opt_outs"]

    # Overlapping check-in cancelled.
    assert result.cancelled_checkin_ids == (checkin.id,)
    assert result.cancelled_checkin_message_ids == (501,)
    assert state["checkins"][checkin.id].status is RotationCheckinStatus.CANCELLED

    # Returning future CONFIRMED tail for displaced user 20 (9:00-10:00) reverted to UNCONFIRMED.
    assert [b.block_start_utc for b in result.reverted_tail_blocks] == [utc_at(9, 0), utc_at(9, 30)]
    assert state["blocks"][(slot.id, utc_at(9, 0))].state is RotationBlockState.UNCONFIRMED
    assert state["blocks"][(slot.id, utc_at(9, 30))].state is RotationBlockState.UNCONFIRMED

    # Wakes & sticky board emitted.
    assert dispatched
    flat_effects = dispatched[0]
    assert any(isinstance(e, SchedulerWakeEffect) and e.wake_kind is RotationWakeKind.CHECKIN_DUE for e in flat_effects)
    assert any(
        isinstance(e, SchedulerWakeEffect)
        and e.wake_kind is RotationWakeKind.PLAYTIME_BOUNDARY
        and e.wake_at_utc == utc_at(9, 0)
        for e in flat_effects
    )
    assert any(isinstance(e, StickyBoardEffect) for e in flat_effects)


async def test_assign_slot_future_imminent_self_retain_and_conflicts(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(common_mod, "get_user_settings", AsyncMock(return_value=SimpleNamespace(timezone="UTC")))
    rot = make_rotation(horizon_end_utc=utc_at(24, 0))
    other_rot = make_rotation(alias="alt", channel_id=201, horizon_end_utc=utc_at(24, 0))
    team = make_team(rot.id, "ch19")
    slot_a = make_slot(rot.id, team.id, "Top")
    slot_b = make_slot(rot.id, team.id, "Bottom")
    other_team = make_team(other_rot.id, "ch99")
    other_slot = make_slot(other_rot.id, other_team.id, "Side")

    # Future assign (>15m away) writes UNCONFIRMED and emits CHECKIN_DUE.
    dispatcher, dispatched = make_dispatcher()
    uow_factory, state = build_shift_uow_factory(
        rotation=rot,
        other_rotations=(other_rot,),
        teams=(team,),
        slots=(slot_a, slot_b),
        other_teams=(other_team,),
        other_slots=(other_slot,),
        members=(make_member(rot.id, 10), make_member(rot.id, 20)),
        leaders=(make_leader(rot.id, 1),),
        blocks=[
            make_block(rot.id, slot_b.id, 10, utc_at(10, 0), state=RotationBlockState.CONFIRMED),
            make_block(rot.id, slot_a.id, 20, utc_at(8, 0), state=RotationBlockState.CONFIRMED),
        ],
        other_blocks=[
            make_block(other_rot.id, other_slot.id, 10, utc_at(12, 0), state=RotationBlockState.CONFIRMED),
        ],
        sessions=[make_session(rot.id, slot_a.id, 20, started_at=utc_at(8, 0))],
    )

    future = await assign_slot(
        server_id=100,
        actor=RotationActor(user_id=1),
        rotation=RotationRef.by_id(rot.id),
        slot="Top",
        user_id=10,
        raw_when="11:00",
        raw_duration="1h",
        now_utc=utc_at(8, 10),
        dispatcher=dispatcher,  # type: ignore[arg-type]
        uow_factory=uow_factory,
    )
    assert future.is_immediate is False
    assert future.is_imminent is False
    assert all(b.state is RotationBlockState.UNCONFIRMED for b in future.written_blocks)
    assert any(
        isinstance(e, SchedulerWakeEffect)
        and e.wake_kind is RotationWakeKind.CHECKIN_DUE
        and e.wake_at_utc == utc_at(10, 45)
        for e in dispatched[-1]
    )

    # Re-assigning the active holder on the same slot retains their playtime session and allows self-overwrite.
    retained = await assign_slot(
        server_id=100,
        actor=RotationActor(user_id=1),
        rotation=RotationRef.by_id(rot.id),
        slot="Top",
        user_id=20,
        raw_duration="1h",
        now_utc=utc_at(8, 10),
        uow_factory=uow_factory,
    )
    assert retained.closed_sessions == ()
    assert retained.started_session is None
    assert len(state["sessions"]) == 1

    # Same-rotation conflict on another slot populates full metadata.
    with pytest.raises(RotationV2ServiceError) as exc_same:
        await assign_slot(
            server_id=100,
            actor=RotationActor(user_id=1),
            rotation=RotationRef.by_id(rot.id),
            slot="Top",
            user_id=10,
            raw_when="10:00",
            now_utc=utc_at(8, 10),
            uow_factory=uow_factory,
        )
    assert exc_same.value.code is RotationV2ErrorCode.ASSIGN_USER_CONFLICT
    assert exc_same.value.context.conflict_alias == "main"
    assert exc_same.value.context.conflict_slot_id == slot_b.id
    assert exc_same.value.context.conflict_slot_name == "Bottom"
    assert exc_same.value.context.conflict_team_name == "ch19"

    # Cross-rotation conflict populates sibling alias, team, and slot names.
    with pytest.raises(RotationV2ServiceError) as exc_other:
        await assign_slot(
            server_id=100,
            actor=RotationActor(user_id=1),
            rotation=RotationRef.by_id(rot.id),
            slot="Top",
            user_id=10,
            raw_when="12:00",
            now_utc=utc_at(8, 10),
            uow_factory=uow_factory,
        )
    assert exc_other.value.code is RotationV2ErrorCode.ASSIGN_USER_CONFLICT
    assert exc_other.value.context.conflict_alias == "alt"
    assert exc_other.value.context.conflict_slot_id == other_slot.id
    assert exc_other.value.context.conflict_slot_name == "Side"
    assert exc_other.value.context.conflict_team_name == "ch99"


async def test_assign_slot_18h_limit_and_imminent_block_37_fresh_stint(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(common_mod, "get_user_settings", AsyncMock(return_value=SimpleNamespace(timezone="UTC")))
    rot = make_rotation(horizon_end_utc=utc_at(30, 0))
    team = make_team(rot.id, "ch19")
    slot = make_slot(rot.id, team.id, "Top")
    # 36 contiguous blocks for user 10 ending at 18:00 (00:00 -> 18:00).
    blocks = [
        make_block(rot.id, slot.id, 10, tick, state=RotationBlockState.CONFIRMED)
        for tick in iter_30m_blocks(start_utc=utc_at(0, 0), end_utc=utc_at(18, 0))
    ]
    assert len(blocks) == MAX_SHIFT_BLOCKS
    uow_factory, _ = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=(make_member(rot.id, 10),),
        leaders=(make_leader(rot.id, 1),),
        blocks=blocks,
    )

    # At 17:10, 18:00 is future (>= auto_start=17:30) so block 37 violates the 18h cap.
    with pytest.raises(RotationV2ServiceError) as exc:
        await assign_slot(
            server_id=100,
            actor=RotationActor(user_id=1),
            rotation=RotationRef.by_id(rot.id),
            slot="Top",
            user_id=10,
            raw_when="18:00",
            now_utc=utc_at(17, 10),
            uow_factory=uow_factory,
        )
    assert exc.value.code is RotationV2ErrorCode.SHIFT_DURATION_EXCEEDED

    # At 17:50, 18:00 is imminent (< auto_start=18:30) so block 37 starts a fresh 18h stint.
    fresh = await assign_slot(
        server_id=100,
        actor=RotationActor(user_id=1),
        rotation=RotationRef.by_id(rot.id),
        slot="Top",
        user_id=10,
        raw_when="18:00",
        now_utc=utc_at(17, 50),
        uow_factory=uow_factory,
    )
    assert fresh.starts_new_stint is True
    assert fresh.written_blocks[0].starts_new_stint is True


async def test_assign_slot_shrinks_holder_cover_fill_and_reopens_open_fill(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(common_mod, "get_user_settings", AsyncMock(return_value=SimpleNamespace(timezone="UTC")))
    rot = make_rotation(horizon_end_utc=utc_at(18, 0))
    team = make_team(rot.id, "ch19")
    slot = make_slot(rot.id, team.id, "Top")
    now = utc_at(8, 10)
    # Holder 20 has NEEDS_COVER on 8:00-9:00; leader assigns 10 to 8:30-9:00, leaving 8:00-8:30 NEEDS_COVER.
    cover_blocks = [
        make_block(rot.id, slot.id, 20, utc_at(8, 0), state=RotationBlockState.NEEDS_COVER),
        make_block(rot.id, slot.id, 20, utc_at(8, 30), state=RotationBlockState.NEEDS_COVER),
    ]
    cover_fill = make_fill(
        rot.id,
        slot.id,
        gap_start_utc=utc_at(8, 0),
        gap_end_utc=utc_at(9, 0),
        holder_user_id=20,
        prompt_message_id=701,
    )
    uow_factory, state = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=(make_member(rot.id, 10), make_member(rot.id, 20), make_member(rot.id, 30)),
        leaders=(make_leader(rot.id, 1),),
        blocks=cover_blocks,
        fills=[cover_fill],
    )
    res = await assign_slot(
        server_id=100,
        actor=RotationActor(user_id=1),
        rotation=RotationRef.by_id(rot.id),
        slot="Top",
        user_id=10,
        raw_when="8:30",
        now_utc=now,
        candidate_loader=make_candidate_loader(user_ids=(10, 20, 30)),
        uow_factory=uow_factory,
    )
    assert cover_fill.id in res.closed_fill_ids
    assert 701 in res.closed_fill_message_ids
    assert state["fills"][cover_fill.id].status is RotationFillStatus.CANCELLED
    assert len(res.opened_fills) == 1
    assert res.opened_fills[0].fill_request.gap_start_utc == utc_at(8, 0)
    assert res.opened_fills[0].fill_request.gap_end_utc == utc_at(8, 30)
    assert res.opened_fills[0].fill_request.holder_user_id == 20


async def test_assign_slot_race_conflict_and_deferred_playtime():
    rot = make_rotation(horizon_end_utc=utc_at(16, 0))
    team = make_team(rot.id, "ch19")
    slot = make_slot(rot.id, team.id, "Top")

    # Block upsert conflict race -> ASSIGN_USER_CONFLICT.
    race_factory, _ = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=(make_member(rot.id, 10),),
        leaders=(make_leader(rot.id, 1),),
    )

    def _wrapped_race() -> Any:
        inner = race_factory()

        class _Proxy:
            def __getattr__(self, name: str):
                return getattr(inner, name)

            async def __aenter__(self):
                entered = await inner.__aenter__()
                entered.schedule.upsert_blocks = AsyncMock(
                    side_effect=RotationBlockConflictError(
                        block_start_utc=utc_at(8, 0),
                        conflict_kind=RotationExclusivityConflictKind.SERVER_USER,
                        user_id=10,
                        slot_id=slot.id,
                        conflict_rotation_id=rot.id,
                    )
                )
                return entered

            async def __aexit__(self, *args: object):
                return await inner.__aexit__(*args)

        return _Proxy()

    with pytest.raises(RotationV2ServiceError) as exc:
        await assign_slot(
            server_id=100,
            actor=RotationActor(user_id=1),
            rotation=RotationRef.by_id(rot.id),
            slot="Top",
            user_id=10,
            now_utc=utc_at(8, 0),
            uow_factory=_wrapped_race,
        )
    assert exc.value.code is RotationV2ErrorCode.ASSIGN_USER_CONFLICT
    assert exc.value.context.conflict_slot_id == slot.id
    assert exc.value.context.conflict_slot_name == "Top"
    assert exc.value.context.conflict_team_name == "ch19"

    # Cross-rotation playtime start conflict defers cleanly and emits immediate PLAYTIME_BOUNDARY wake.
    pt_factory, _ = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=(make_member(rot.id, 10),),
        leaders=(make_leader(rot.id, 1),),
    )
    dispatcher, dispatched = make_dispatcher()

    def _wrapped_pt() -> Any:
        inner = pt_factory()

        class _Proxy:
            def __getattr__(self, name: str):
                return getattr(inner, name)

            async def __aenter__(self):
                entered = await inner.__aenter__()
                entered.playtime.start_session = AsyncMock(
                    side_effect=RotationPlaytimeSessionConflictError(
                        conflict_kind=RotationExclusivityConflictKind.SERVER_USER,
                        slot_id=slot.id,
                        user_id=10,
                    )
                )
                return entered

            async def __aexit__(self, *args: object):
                return await inner.__aexit__(*args)

        return _Proxy()

    deferred = await assign_slot(
        server_id=100,
        actor=RotationActor(user_id=1),
        rotation=RotationRef.by_id(rot.id),
        slot="Top",
        user_id=10,
        now_utc=utc_at(8, 10),
        dispatcher=dispatcher,  # type: ignore[arg-type]
        uow_factory=_wrapped_pt,
    )
    assert deferred.deferred_playtime_conflict is True
    assert deferred.started_session is None
    assert any(
        isinstance(e, SchedulerWakeEffect)
        and e.wake_kind is RotationWakeKind.PLAYTIME_BOUNDARY
        and e.wake_at_utc == utc_at(8, 10)
        for e in dispatched[0]
    )


async def test_assign_slot_trimmed_checkin_wakes_head_continuation_and_open_fill_reopen(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(common_mod, "get_user_settings", AsyncMock(return_value=SimpleNamespace(timezone="UTC")))
    rot = make_rotation(horizon_end_utc=utc_at(18, 0))
    team = make_team(rot.id, "ch19")
    slot = make_slot(rot.id, team.id, "Top")

    # 1. Partial trim of a PINGED check-in (8:30-10:00 trimmed at 9:30) re-wakes 8:30 head at 8:15.
    blocks = [
        make_block(rot.id, slot.id, 20, tick, state=RotationBlockState.UNCONFIRMED)
        for tick in iter_30m_blocks(start_utc=utc_at(8, 30), end_utc=utc_at(10, 0))
    ]
    trimmed_ci = make_checkin(
        rot.id,
        slot.id,
        20,
        shift_start_utc=utc_at(8, 30),
        shift_end_utc=utc_at(10, 0),
        pinged_at=utc_at(8, 15),
        deadline_at=utc_at(8, 25),
        message_id=601,
    )
    dispatcher, dispatched = make_dispatcher()
    uow_factory, _ = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=(make_member(rot.id, 10), make_member(rot.id, 20), make_member(rot.id, 30)),
        leaders=(make_leader(rot.id, 1),),
        blocks=blocks,
        checkins=[trimmed_ci],
    )
    res_trim = await assign_slot(
        server_id=100,
        actor=RotationActor(user_id=1),
        rotation=RotationRef.by_id(rot.id),
        slot="Top",
        user_id=10,
        raw_when="9:30",
        now_utc=utc_at(8, 16),
        dispatcher=dispatcher,  # type: ignore[arg-type]
        uow_factory=uow_factory,
    )
    assert res_trim.cancelled_checkin_ids == (trimmed_ci.id,)
    assert any(
        isinstance(e, SchedulerWakeEffect)
        and e.wake_kind is RotationWakeKind.CHECKIN_DUE
        and e.wake_at_utc == utc_at(8, 15)
        for e in dispatched[-1]
    )

    # 2. Imminent assign immediately before user's own UNCONFIRMED shift cancels redundant continuation check-in.
    cont_ci = make_checkin(
        rot.id,
        slot.id,
        10,
        shift_start_utc=utc_at(8, 30),
        shift_end_utc=utc_at(9, 30),
        pinged_at=utc_at(8, 15),
        deadline_at=utc_at(8, 25),
        message_id=602,
    )
    open_fill = make_fill(
        rot.id,
        slot.id,
        gap_start_utc=utc_at(8, 0),
        gap_end_utc=utc_at(8, 30),
        holder_user_id=None,
        prompt_message_id=603,
    )
    cont_factory, _ = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=(make_member(rot.id, 10), make_member(rot.id, 20), make_member(rot.id, 30)),
        leaders=(make_leader(rot.id, 1),),
        blocks=[
            make_block(rot.id, slot.id, 10, utc_at(8, 30), state=RotationBlockState.UNCONFIRMED),
            make_block(rot.id, slot.id, 10, utc_at(9, 0), state=RotationBlockState.UNCONFIRMED),
        ],
        checkins=[cont_ci],
        fills=[open_fill],
    )
    res_cont = await assign_slot(
        server_id=100,
        actor=RotationActor(user_id=1),
        rotation=RotationRef.by_id(rot.id),
        slot="Top",
        user_id=10,
        raw_duration="30m",
        now_utc=utc_at(8, 16),
        candidate_loader=make_candidate_loader(user_ids=(10, 20, 30)),
        uow_factory=cont_factory,
    )
    assert res_cont.cancelled_checkin_ids == (cont_ci.id,)
    assert res_cont.cancelled_checkin_message_ids == (602,)
    assert open_fill.id in res_cont.closed_fill_ids

    # 3. Assigning over the first block of an OPEN fill (8:00-9:00 at 8:20) reopens 8:30-9:00 OPEN fill.
    wide_open_fill = make_fill(
        rot.id,
        slot.id,
        gap_start_utc=utc_at(8, 0),
        gap_end_utc=utc_at(9, 0),
        holder_user_id=None,
        prompt_message_id=604,
    )
    reopen_factory, _ = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=(make_member(rot.id, 10), make_member(rot.id, 20)),
        leaders=(make_leader(rot.id, 1),),
        fills=[wide_open_fill],
    )
    res_reopen = await assign_slot(
        server_id=100,
        actor=RotationActor(user_id=1),
        rotation=RotationRef.by_id(rot.id),
        slot="Top",
        user_id=10,
        raw_duration="30m",
        now_utc=utc_at(8, 20),
        candidate_loader=make_candidate_loader(user_ids=(10, 20)),
        uow_factory=reopen_factory,
    )
    assert wide_open_fill.id in res_reopen.closed_fill_ids
    assert 604 in res_reopen.closed_fill_message_ids
    assert any(
        f.fill_request.holder_user_id is None
        and f.fill_request.gap_start_utc == utc_at(8, 30)
        and f.fill_request.gap_end_utc == utc_at(9, 0)
        for f in res_reopen.opened_fills
    )


async def test_assign_slot_self_needs_cover_refreshes_slot_map_and_future_split_wakes_boundary(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(common_mod, "get_user_settings", AsyncMock(return_value=SimpleNamespace(timezone="UTC")))
    rot = make_rotation(horizon_end_utc=utc_at(18, 0))
    team = make_team(rot.id, "ch19")
    slot = make_slot(rot.id, team.id, "Top")

    # 1. Self-assign over first block of NEEDS_COVER (8:00-9:00 at 8:10) refreshes slot_map so
    # PLAYTIME_BOUNDARY wakes at 8:30 (where detached 8:30 reverted to UNCONFIRMED), not stale 9:00.
    cover_fill = make_fill(
        rot.id,
        slot.id,
        gap_start_utc=utc_at(8, 0),
        gap_end_utc=utc_at(9, 0),
        holder_user_id=20,
        prompt_message_id=710,
    )
    dispatcher, dispatched = make_dispatcher()
    self_cover_factory, state = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=(make_member(rot.id, 10), make_member(rot.id, 20)),
        leaders=(make_leader(rot.id, 1),),
        blocks=[
            make_block(rot.id, slot.id, 20, utc_at(8, 0), state=RotationBlockState.NEEDS_COVER),
            make_block(rot.id, slot.id, 20, utc_at(8, 30), state=RotationBlockState.NEEDS_COVER),
        ],
        fills=[cover_fill],
        sessions=[make_session(rot.id, slot.id, 20, started_at=utc_at(8, 0))],
    )
    await assign_slot(
        server_id=100,
        actor=RotationActor(user_id=1),
        rotation=RotationRef.by_id(rot.id),
        slot="Top",
        user_id=20,
        raw_duration="30m",
        now_utc=utc_at(8, 10),
        candidate_loader=make_candidate_loader(user_ids=(10, 20)),
        dispatcher=dispatcher,  # type: ignore[arg-type]
        uow_factory=self_cover_factory,
    )
    assert state["blocks"][(slot.id, utc_at(8, 30))].state is RotationBlockState.UNCONFIRMED
    assert any(
        isinstance(e, SchedulerWakeEffect)
        and e.wake_kind is RotationWakeKind.PLAYTIME_BOUNDARY
        and e.wake_at_utc == utc_at(8, 30)
        for e in dispatched[-1]
    )

    # 2. Future assign splitting an active CONFIRMED stint (both same-user and cross-user) emits PLAYTIME_BOUNDARY.
    for target_uid in (20, 10):
        split_factory, _ = build_shift_uow_factory(
            rotation=rot,
            teams=(team,),
            slots=(slot,),
            members=(make_member(rot.id, 10), make_member(rot.id, 20)),
            leaders=(make_leader(rot.id, 1),),
            blocks=[
                make_block(rot.id, slot.id, 20, utc_at(8, 0), state=RotationBlockState.CONFIRMED),
                make_block(rot.id, slot.id, 20, utc_at(8, 30), state=RotationBlockState.CONFIRMED),
                make_block(rot.id, slot.id, 20, utc_at(9, 0), state=RotationBlockState.CONFIRMED),
            ],
            sessions=[make_session(rot.id, slot.id, 20, started_at=utc_at(8, 0))],
        )
        await assign_slot(
            server_id=100,
            actor=RotationActor(user_id=1),
            rotation=RotationRef.by_id(rot.id),
            slot="Top",
            user_id=target_uid,
            raw_when="8:30",
            raw_duration="30m",
            now_utc=utc_at(8, 10),
            dispatcher=dispatcher,  # type: ignore[arg-type]
            uow_factory=split_factory,
        )
        assert any(
            isinstance(e, SchedulerWakeEffect)
            and e.wake_kind is RotationWakeKind.PLAYTIME_BOUNDARY
            and e.wake_at_utc == utc_at(8, 30)
            for e in dispatched[-1]
        )


async def test_assign_slot_reanchors_default_now_across_30m_boundary(monkeypatch: pytest.MonkeyPatch):
    rot = make_rotation(horizon_end_utc=utc_at(16, 0))
    team = make_team(rot.id, "ch19")
    slot = make_slot(rot.id, team.id, "Top")
    uow_factory, _ = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=(make_member(rot.id, 10),),
        leaders=(make_leader(rot.id, 1),),
    )
    # Phase 2 reads at 08:29:59 (block 08:00), Phase 3 locks at 08:30:01 (block 08:30).
    times = iter((utc_at(8, 29), utc_at(8, 30)))
    monkeypatch.setattr(assign_mod, "resolve_utc_now", lambda *, curr_time=None: next(times))

    res = await assign_slot(
        server_id=100,
        actor=RotationActor(user_id=1),
        rotation=RotationRef.by_id(rot.id),
        slot="Top",
        user_id=10,
        raw_duration="1h",
        uow_factory=uow_factory,
    )
    assert res.start_utc == utc_at(8, 30)
    assert res.end_utc == utc_at(9, 30)
    assert res.is_immediate is True
