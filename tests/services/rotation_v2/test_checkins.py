"""Unit tests for `services.rotation_v2.checkins`."""

from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from data.rotation_v2.constants import (
    RotationBlockState,
    RotationCheckinStatus,
    RotationFillStatus,
    RotationOptOutReason,
    RotationStatus,
    RotationWakeKind,
)
from data.rotation_v2.types import RotationMemberRecord
from services.rotation_v2.checkins import (
    confirm_checkin,
    decline_checkin,
    expire_due_checkins_for_rotation,
    process_due_checkins_for_rotation,
    set_checkin_message_id,
)
from services.rotation_v2.common import RotationActor
from services.rotation_v2.effects import RotationEffectDispatcher
from services.rotation_v2.errors import RotationV2ErrorCode, RotationV2ServiceError
from tests.services.rotation_v2.shift_fakes import (
    build_shift_uow_factory,
    make_block,
    make_candidate_loader,
    make_checkin,
    make_rotation,
    make_slot,
    make_team,
    utc_at,
)


async def test_set_checkin_message_id_updates_active_and_rejects_missing_server():
    rot = make_rotation()
    team = make_team(rot.id)
    slot = make_slot(rot.id, team.id)
    ci = make_checkin(
        rot.id,
        slot.id,
        10,
        shift_start_utc=utc_at(7, 0),
        shift_end_utc=utc_at(8, 0),
        pinged_at=utc_at(6, 45),
        deadline_at=utc_at(6, 55),
    )
    factory, state = build_shift_uow_factory(rotation=rot, teams=(team,), slots=(slot,), checkins=[ci])
    updated = await set_checkin_message_id(
        server_id=100,
        checkin_id=ci.id,
        message_id=1234,
        now_utc=utc_at(6, 46),
        uow_factory=factory,
    )
    assert updated.message_id == 1234
    assert state["commits"] == 1

    # Different server cannot find rotation -> CHECKIN_NOT_FOUND.
    other_factory, _ = build_shift_uow_factory(rotation=None, checkins=[ci])
    with pytest.raises(RotationV2ServiceError) as exc:
        await set_checkin_message_id(
            server_id=999,
            checkin_id=ci.id,
            message_id=4321,
            uow_factory=other_factory,
        )
    assert exc.value.code is RotationV2ErrorCode.CHECKIN_NOT_FOUND


async def test_process_due_checkins_opens_prompt_clamps_late_deadline_and_skips_preload():
    rot = make_rotation()
    team = make_team(rot.id)
    slot = make_slot(rot.id, team.id)
    blocks = [
        make_block(rot.id, slot.id, 12, utc_at(6, 30), state=RotationBlockState.CONFIRMED),
        make_block(rot.id, slot.id, 10, utc_at(7, 0), state=RotationBlockState.UNCONFIRMED),
        make_block(rot.id, slot.id, 10, utc_at(7, 30), state=RotationBlockState.UNCONFIRMED),
    ]
    factory, state = build_shift_uow_factory(rotation=rot, teams=(team,), slots=(slot,), blocks=blocks)
    loader = AsyncMock(side_effect=make_candidate_loader(user_ids=(10, 11)))
    wakes: list[Any] = []
    dispatcher = RotationEffectDispatcher(
        channel_cache=SimpleNamespace(),  # type: ignore[arg-type]
        wake_handler=lambda eff: wakes.append(eff),
    )

    # Normal 15m lead prompt at 6:45 -> deadline 6:55, zero candidate preload.
    res = await process_due_checkins_for_rotation(
        server_id=100,
        rotation_id=rot.id,
        now_utc=utc_at(6, 45),
        dispatcher=dispatcher,
        uow_factory=factory,
        candidate_loader=loader,
    )
    assert res is not None and len(res.opened_checkins) == 1
    opened = res.opened_checkins[0]
    assert opened.checkin.shift_start_utc == utc_at(7, 0)
    assert opened.checkin.shift_end_utc == utc_at(8, 0)
    assert opened.checkin.deadline_at == utc_at(6, 55)
    assert state["commits"] == 1
    loader.assert_not_awaited()
    assert any(w.wake_kind is RotationWakeKind.CHECKIN_DEADLINE and w.wake_at_utc == utc_at(6, 55) for w in wakes)

    # Late catch-up at 6:57 (inside [start-5m, start)) clamps deadline to shift_start_utc (7:00).
    state["checkins"].clear()
    res_late = await process_due_checkins_for_rotation(
        server_id=100,
        rotation_id=rot.id,
        now_utc=utc_at(6, 57),
        uow_factory=factory,
        candidate_loader=loader,
    )
    assert res_late is not None and len(res_late.opened_checkins) == 1
    assert res_late.opened_checkins[0].checkin.deadline_at == utc_at(7, 0)


async def test_process_due_checkins_vacates_outage_orphaned_unconfirmed_shift():
    rot = make_rotation()
    team = make_team(rot.id)
    slot = make_slot(rot.id, team.id)
    members = (
        RotationMemberRecord(rotation_id=rot.id, user_id=10, joined_at=utc_at(0, 0), sort_order=1),
        RotationMemberRecord(rotation_id=rot.id, user_id=11, joined_at=utc_at(0, 0), sort_order=2),
    )
    blocks = [
        make_block(rot.id, slot.id, 12, utc_at(6, 30), state=RotationBlockState.CONFIRMED),
        make_block(rot.id, slot.id, 10, utc_at(7, 0), state=RotationBlockState.UNCONFIRMED),
        make_block(rot.id, slot.id, 10, utc_at(7, 30), state=RotationBlockState.UNCONFIRMED),
    ]
    factory, state = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=members,
        blocks=blocks,
    )
    # At 7:05 the 7:00 block is orphaned unconfirmed; must be vacated instead of creating an invalid check-in.
    res = await process_due_checkins_for_rotation(
        server_id=100,
        rotation_id=rot.id,
        now_utc=utc_at(7, 5),
        uow_factory=factory,
        candidate_loader=make_candidate_loader(user_ids=(10, 11)),
    )
    assert res is not None and res.has_changes
    assert res.opened_checkins == ()
    assert res.orphan_vacate_result is not None
    assert len(res.orphan_vacate_result.vacated_blocks) == 2
    assert (rot.id, 10, utc_at(7, 0)) in state["opt_outs"]
    assert state["opt_outs"][(rot.id, 10, utc_at(7, 0))].reason is RotationOptOutReason.CHECKIN_EXPIRED
    # 7:30 is >15m away at 7:05 so user 11 should be auto-scheduled into it.
    assert state["blocks"][(slot.id, utc_at(7, 30))].user_id == 11


async def test_confirm_checkin_locks_shift_and_rejects_wrong_user_or_late_start():
    rot = make_rotation()
    team = make_team(rot.id)
    slot = make_slot(rot.id, team.id)
    blocks = [
        make_block(rot.id, slot.id, 12, utc_at(6, 30), state=RotationBlockState.CONFIRMED),
        make_block(rot.id, slot.id, 10, utc_at(7, 0), state=RotationBlockState.UNCONFIRMED),
        make_block(rot.id, slot.id, 10, utc_at(7, 30), state=RotationBlockState.UNCONFIRMED),
    ]
    ci = make_checkin(
        rot.id,
        slot.id,
        10,
        shift_start_utc=utc_at(7, 0),
        shift_end_utc=utc_at(8, 0),
        pinged_at=utc_at(6, 45),
        deadline_at=utc_at(6, 55),
    )
    factory, state = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        blocks=blocks,
        checkins=[ci],
    )

    with pytest.raises(RotationV2ServiceError) as exc_user:
        await confirm_checkin(
            server_id=100,
            actor=RotationActor(user_id=99),
            checkin_id=ci.id,
            now_utc=utc_at(6, 50),
            uow_factory=factory,
        )
    assert exc_user.value.code is RotationV2ErrorCode.CHECKIN_NOT_ASSIGNED_USER

    with pytest.raises(RotationV2ServiceError) as exc_late:
        await confirm_checkin(
            server_id=100,
            actor=RotationActor(user_id=10),
            checkin_id=ci.id,
            now_utc=utc_at(7, 0),
            uow_factory=factory,
        )
    assert exc_late.value.code is RotationV2ErrorCode.CHECKIN_ALREADY_RESOLVED
    assert exc_late.value.context.checkin_status is RotationCheckinStatus.EXPIRED

    wakes: list[Any] = []
    dispatcher = RotationEffectDispatcher(
        channel_cache=SimpleNamespace(),  # type: ignore[arg-type]
        wake_handler=lambda eff: wakes.append(eff),
    )
    res = await confirm_checkin(
        server_id=100,
        actor=RotationActor(user_id=10),
        checkin_id=ci.id,
        now_utc=utc_at(6, 50),
        dispatcher=dispatcher,
        uow_factory=factory,
    )
    assert res.checkin.status is RotationCheckinStatus.CONFIRMED
    assert len(res.confirmed_blocks) == 2
    assert state["blocks"][(slot.id, utc_at(7, 0))].state is RotationBlockState.CONFIRMED
    assert state["blocks"][(slot.id, utc_at(7, 30))].state is RotationBlockState.CONFIRMED
    assert any(w.wake_kind is RotationWakeKind.PLAYTIME_BOUNDARY and w.wake_at_utc == utc_at(7, 0) for w in wakes)


async def test_confirm_checkin_rejects_already_confirmed_start_block():
    rot = make_rotation()
    team = make_team(rot.id)
    slot = make_slot(rot.id, team.id)
    blocks = [make_block(rot.id, slot.id, 10, utc_at(7, 0), state=RotationBlockState.CONFIRMED)]
    ci = make_checkin(
        rot.id,
        slot.id,
        10,
        shift_start_utc=utc_at(7, 0),
        shift_end_utc=utc_at(8, 0),
        pinged_at=utc_at(6, 45),
        deadline_at=utc_at(6, 55),
    )
    factory, state = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        blocks=blocks,
        checkins=[ci],
    )
    with pytest.raises(RotationV2ServiceError) as exc:
        await confirm_checkin(
            server_id=100,
            actor=RotationActor(user_id=10),
            checkin_id=ci.id,
            now_utc=utc_at(6, 50),
            uow_factory=factory,
        )
    assert exc.value.code is RotationV2ErrorCode.CHECKIN_ALREADY_RESOLVED
    assert exc.value.context.checkin_status is RotationCheckinStatus.CANCELLED
    assert state["checkins"][ci.id].status is RotationCheckinStatus.PINGED
    assert state["commits"] == 0


async def test_decline_checkin_resolves_before_vacate_opts_out_and_recovers():
    rot = make_rotation()
    team = make_team(rot.id)
    slot = make_slot(rot.id, team.id)
    members = (
        RotationMemberRecord(rotation_id=rot.id, user_id=10, joined_at=utc_at(0, 0), sort_order=1),
        RotationMemberRecord(rotation_id=rot.id, user_id=11, joined_at=utc_at(0, 0), sort_order=2),
    )
    blocks = [
        make_block(rot.id, slot.id, 12, utc_at(6, 30), state=RotationBlockState.CONFIRMED),
        make_block(rot.id, slot.id, 10, utc_at(7, 0), state=RotationBlockState.UNCONFIRMED),
        make_block(rot.id, slot.id, 10, utc_at(7, 30), state=RotationBlockState.UNCONFIRMED),
    ]
    ci = make_checkin(
        rot.id,
        slot.id,
        10,
        shift_start_utc=utc_at(7, 0),
        shift_end_utc=utc_at(8, 0),
        pinged_at=utc_at(6, 45),
        deadline_at=utc_at(6, 55),
        message_id=501,
    )
    factory, state = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=members,
        blocks=blocks,
        checkins=[ci],
    )
    res = await decline_checkin(
        server_id=100,
        actor=RotationActor(user_id=10),
        checkin_id=ci.id,
        now_utc=utc_at(6, 50),
        uow_factory=factory,
        candidate_loader=make_candidate_loader(user_ids=(10, 11)),
    )
    # Check-in stays DECLINED (not overwritten to CANCELLED by vacate).
    assert res.checkin.status is RotationCheckinStatus.DECLINED
    assert state["checkins"][ci.id].status is RotationCheckinStatus.DECLINED
    assert state["opt_outs"][(rot.id, 10, utc_at(7, 0))].reason is RotationOptOutReason.CHECKIN_DECLINED
    # 7:00 is imminent (<15m) -> opened fill request; 7:30 is future -> auto-scheduled to user 11.
    assert any(
        f.status is RotationFillStatus.ACTIVE and f.gap_start_utc == utc_at(7, 0) for f in state["fills"].values()
    )
    assert state["blocks"][(slot.id, utc_at(7, 30))].user_id == 11


async def test_expire_due_checkins_resolves_expired_and_vacates():
    rot = make_rotation()
    team = make_team(rot.id)
    slot = make_slot(rot.id, team.id)
    members = (
        RotationMemberRecord(rotation_id=rot.id, user_id=10, joined_at=utc_at(0, 0), sort_order=1),
        RotationMemberRecord(rotation_id=rot.id, user_id=11, joined_at=utc_at(0, 0), sort_order=2),
    )
    blocks = [
        make_block(rot.id, slot.id, 12, utc_at(6, 30), state=RotationBlockState.CONFIRMED),
        make_block(rot.id, slot.id, 10, utc_at(7, 0), state=RotationBlockState.UNCONFIRMED),
        make_block(rot.id, slot.id, 10, utc_at(7, 30), state=RotationBlockState.UNCONFIRMED),
    ]
    ci = make_checkin(
        rot.id,
        slot.id,
        10,
        shift_start_utc=utc_at(7, 0),
        shift_end_utc=utc_at(8, 0),
        pinged_at=utc_at(6, 45),
        deadline_at=utc_at(6, 55),
        message_id=601,
    )
    factory, state = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=members,
        blocks=blocks,
        checkins=[ci],
    )
    # Not yet due at 6:54 -> zero commits, zero lock calls, and no preload.
    loader = AsyncMock(side_effect=make_candidate_loader(user_ids=(10, 11)))
    early = await expire_due_checkins_for_rotation(
        server_id=100,
        rotation_id=rot.id,
        now_utc=utc_at(6, 55) - timedelta(seconds=1),
        uow_factory=factory,
        candidate_loader=loader,
    )
    assert early is not None and not early.has_changes
    assert state["lock_calls"] == 0
    loader.assert_not_awaited()

    res = await expire_due_checkins_for_rotation(
        server_id=100,
        rotation_id=rot.id,
        now_utc=utc_at(6, 55),
        uow_factory=factory,
        candidate_loader=loader,
    )
    assert res is not None and res.has_changes
    assert res.expired_checkin_message_ids == (601,)
    assert state["checkins"][ci.id].status is RotationCheckinStatus.EXPIRED
    assert state["opt_outs"][(rot.id, 10, utc_at(7, 0))].reason is RotationOptOutReason.CHECKIN_EXPIRED
    assert state["blocks"][(slot.id, utc_at(7, 30))].user_id == 11


async def test_stopped_rotation_returns_not_running_on_confirm():
    rot = make_rotation(status=RotationStatus.STOPPED)
    team = make_team(rot.id)
    slot = make_slot(rot.id, team.id)
    ci = make_checkin(
        rot.id,
        slot.id,
        10,
        shift_start_utc=utc_at(7, 0),
        shift_end_utc=utc_at(8, 0),
        pinged_at=utc_at(6, 45),
        deadline_at=utc_at(6, 55),
    )
    factory, _ = build_shift_uow_factory(rotation=rot, checkins=[ci])
    with pytest.raises(RotationV2ServiceError) as exc:
        await confirm_checkin(
            server_id=100,
            actor=RotationActor(user_id=10),
            checkin_id=ci.id,
            now_utc=utc_at(6, 50),
            uow_factory=factory,
        )
    assert exc.value.code is RotationV2ErrorCode.ROTATION_NOT_RUNNING


async def test_decline_checkin_rejects_expired_and_stale_start_block():
    rot = make_rotation()
    team = make_team(rot.id)
    slot = make_slot(rot.id, team.id)
    ci = make_checkin(
        rot.id,
        slot.id,
        10,
        shift_start_utc=utc_at(7, 0),
        shift_end_utc=utc_at(8, 0),
        pinged_at=utc_at(6, 45),
        deadline_at=utc_at(6, 55),
    )
    # Missing start block -> CANCELLED without resolving check-in as DECLINED.
    factory_missing, state_missing = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        blocks=[],
        checkins=[ci],
    )
    loader = AsyncMock(side_effect=make_candidate_loader(user_ids=(10,)))
    with pytest.raises(RotationV2ServiceError) as exc_stale:
        await decline_checkin(
            server_id=100,
            actor=RotationActor(user_id=10),
            checkin_id=ci.id,
            now_utc=utc_at(6, 50),
            uow_factory=factory_missing,
            candidate_loader=loader,
        )
    assert exc_stale.value.code is RotationV2ErrorCode.CHECKIN_ALREADY_RESOLVED
    assert exc_stale.value.context.checkin_status is RotationCheckinStatus.CANCELLED
    assert state_missing["checkins"][ci.id].status is RotationCheckinStatus.PINGED
    assert state_missing["commits"] == 0
    loader.assert_not_awaited()

    # Already-started check-in -> EXPIRED without preloading or committing.
    factory_late, state_late = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        blocks=[make_block(rot.id, slot.id, 10, utc_at(7, 0), state=RotationBlockState.UNCONFIRMED)],
        checkins=[ci],
    )
    with pytest.raises(RotationV2ServiceError) as exc_late:
        await decline_checkin(
            server_id=100,
            actor=RotationActor(user_id=10),
            checkin_id=ci.id,
            now_utc=utc_at(7, 0),
            uow_factory=factory_late,
            candidate_loader=loader,
        )
    assert exc_late.value.code is RotationV2ErrorCode.CHECKIN_ALREADY_RESOLVED
    assert exc_late.value.context.checkin_status is RotationCheckinStatus.EXPIRED
    assert state_late["checkins"][ci.id].status is RotationCheckinStatus.PINGED
    assert state_late["commits"] == 0
    loader.assert_not_awaited()

    # Post-deadline, pre-start clicks (at or after deadline_at=6:55, before shift_start=7:00)
    # are rejected as EXPIRED for both confirm and decline before the expiry sweep runs.
    with pytest.raises(RotationV2ServiceError) as exc_confirm_deadline:
        await confirm_checkin(
            server_id=100,
            actor=RotationActor(user_id=10),
            checkin_id=ci.id,
            now_utc=utc_at(6, 55),
            uow_factory=factory_late,
        )
    assert exc_confirm_deadline.value.code is RotationV2ErrorCode.CHECKIN_ALREADY_RESOLVED
    assert exc_confirm_deadline.value.context.checkin_status is RotationCheckinStatus.EXPIRED

    with pytest.raises(RotationV2ServiceError) as exc_decline_deadline:
        await decline_checkin(
            server_id=100,
            actor=RotationActor(user_id=10),
            checkin_id=ci.id,
            now_utc=utc_at(6, 56),
            uow_factory=factory_late,
            candidate_loader=loader,
        )
    assert exc_decline_deadline.value.code is RotationV2ErrorCode.CHECKIN_ALREADY_RESOLVED
    assert exc_decline_deadline.value.context.checkin_status is RotationCheckinStatus.EXPIRED
    assert state_late["checkins"][ci.id].status is RotationCheckinStatus.PINGED
    assert state_late["commits"] == 0
    loader.assert_not_awaited()


async def test_process_due_checkins_continuation_outage_and_stale_checkin_cancel():
    rot = make_rotation()
    team = make_team(rot.id)
    slot = make_slot(rot.id, team.id)
    members = (
        RotationMemberRecord(rotation_id=rot.id, user_id=10, joined_at=utc_at(0, 0), sort_order=1),
        RotationMemberRecord(rotation_id=rot.id, user_id=11, joined_at=utc_at(0, 0), sort_order=2),
    )

    # Seamless CONFIRMED (6:30, >= current_block 6:30) -> UNCONFIRMED (7:00) skips check-in at 6:45.
    contig_factory, _ = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=members,
        blocks=[
            make_block(rot.id, slot.id, 10, utc_at(6, 30), state=RotationBlockState.CONFIRMED),
            make_block(rot.id, slot.id, 10, utc_at(7, 0), state=RotationBlockState.UNCONFIRMED),
        ],
    )
    res_skip = await process_due_checkins_for_rotation(
        server_id=100,
        rotation_id=rot.id,
        now_utc=utc_at(6, 45),
        uow_factory=contig_factory,
        candidate_loader=make_candidate_loader(user_ids=(10, 11)),
    )
    assert res_skip is not None and res_skip.opened_checkins == ()

    # Outage across 6:30 (CONFIRMED < current_block 7:00) -> UNCONFIRMED (7:00) vacates the orphan shift.
    outage_factory, outage_state = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=members,
        blocks=[
            make_block(rot.id, slot.id, 10, utc_at(6, 30), state=RotationBlockState.CONFIRMED),
            make_block(rot.id, slot.id, 10, utc_at(7, 0), state=RotationBlockState.UNCONFIRMED),
        ],
    )
    res_outage = await process_due_checkins_for_rotation(
        server_id=100,
        rotation_id=rot.id,
        now_utc=utc_at(7, 5),
        uow_factory=outage_factory,
        candidate_loader=make_candidate_loader(user_ids=(10, 11)),
    )
    assert res_outage is not None and res_outage.orphan_vacate_result is not None
    assert (slot.id, utc_at(7, 0)) not in outage_state["blocks"]

    # Stale PINGED check-in belonging to user 99 is cancelled when user 10 now holds 7:00.
    stale_ci = make_checkin(
        rot.id,
        slot.id,
        99,
        shift_start_utc=utc_at(7, 0),
        shift_end_utc=utc_at(8, 0),
        pinged_at=utc_at(6, 45),
        deadline_at=utc_at(6, 55),
        message_id=707,
    )
    stale_factory, stale_state = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=members,
        blocks=[make_block(rot.id, slot.id, 10, utc_at(7, 0), state=RotationBlockState.UNCONFIRMED)],
        checkins=[stale_ci],
    )
    res_replace = await process_due_checkins_for_rotation(
        server_id=100,
        rotation_id=rot.id,
        now_utc=utc_at(6, 46),
        uow_factory=stale_factory,
        candidate_loader=make_candidate_loader(user_ids=(10, 11)),
    )
    assert res_replace is not None
    assert res_replace.cancelled_stale_checkin_ids == (stale_ci.id,)
    assert res_replace.cancelled_stale_checkin_message_ids == (707,)
    assert stale_state["checkins"][stale_ci.id].status is RotationCheckinStatus.CANCELLED
    assert len(res_replace.opened_checkins) == 1
    assert res_replace.opened_checkins[0].checkin.user_id == 10
