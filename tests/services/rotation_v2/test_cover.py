"""Unit tests for `services.rotation_v2.cover`."""

from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from data.rotation_v2.constants import (
    RotationBlockState,
    RotationCheckinStatus,
    RotationFillReason,
    RotationFillStatus,
    RotationOptOutReason,
    RotationPlaytimeEndReason,
    RotationWakeKind,
)
from data.rotation_v2.types import RotationLeaderRecord, RotationMemberRecord
from services.availability.errors import AvailabilityError, AvailabilityErrorCode
from services.rotation_v2.common import RotationActor, RotationRef
from services.rotation_v2.cover import CoverRequestMode, drop_cover, keep_cover, prepare_drop_cover, request_cover
from services.rotation_v2.effects import RotationEffectDispatcher
from services.rotation_v2.errors import RotationV2ErrorCode, RotationV2ServiceError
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


async def test_request_cover_active_keeps_holder_and_expands_existing_search():
    rot = make_rotation()
    team = make_team(rot.id)
    slot = make_slot(rot.id, team.id)
    members = (
        RotationMemberRecord(rotation_id=rot.id, user_id=10, joined_at=utc_at(0, 0), sort_order=1),
        RotationMemberRecord(rotation_id=rot.id, user_id=11, joined_at=utc_at(0, 0), sort_order=2),
    )
    blocks = [
        make_block(rot.id, slot.id, 10, utc_at(6, 0), state=RotationBlockState.CONFIRMED),
        make_block(rot.id, slot.id, 10, utc_at(6, 30), state=RotationBlockState.CONFIRMED),
        make_block(rot.id, slot.id, 10, utc_at(7, 0), state=RotationBlockState.CONFIRMED),
    ]
    sess = make_session(rot.id, slot.id, 10, started_at=utc_at(6, 0))
    factory, state = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=members,
        blocks=blocks,
        sessions=[sess],
    )

    res = await request_cover(
        server_id=100,
        actor=RotationActor(user_id=10),
        rotation=RotationRef.by_id(rot.id),
        raw_when=None,
        raw_duration="1h",
        now_utc=utc_at(6, 5),
        uow_factory=factory,
        candidate_loader=make_candidate_loader(user_ids=(10, 11)),
    )
    assert res.mode is CoverRequestMode.ACTIVE_NEEDS_COVER
    assert res.start_utc == utc_at(6, 0)
    assert res.end_utc == utc_at(7, 0)
    assert res.opened_fill is not None
    assert res.opened_fill.fill_request.holder_user_id == 10
    assert res.opened_fill.initial_ping_user_ids == (11,)
    # Playtime stays open and blocks remain assigned to holder 10 as NEEDS_COVER.
    assert state["sessions"][sess.id].ended_at is None
    assert state["blocks"][(slot.id, utc_at(6, 0))].state is RotationBlockState.NEEDS_COVER
    assert state["blocks"][(slot.id, utc_at(6, 30))].state is RotationBlockState.NEEDS_COVER
    assert state["blocks"][(slot.id, utc_at(7, 0))].state is RotationBlockState.CONFIRMED

    # Re-requesting the exact same covered range raises COVER_ALREADY_ACTIVE.
    with pytest.raises(RotationV2ServiceError) as exc_dup:
        await request_cover(
            server_id=100,
            actor=RotationActor(user_id=10),
            rotation=RotationRef.by_id(rot.id),
            raw_when="now",
            raw_duration="30m",
            now_utc=utc_at(6, 6),
            uow_factory=factory,
            candidate_loader=make_candidate_loader(user_ids=(10, 11)),
        )
    assert exc_dup.value.code is RotationV2ErrorCode.COVER_ALREADY_ACTIVE

    # Expanding to "all" cancels prior fill, carries pinged users, and marks 7:00 NEEDS_COVER too.
    expanded = await request_cover(
        server_id=100,
        actor=RotationActor(user_id=10),
        rotation=RotationRef.by_id(rot.id),
        raw_when="now",
        raw_duration="all",
        now_utc=utc_at(6, 7),
        uow_factory=factory,
        candidate_loader=make_candidate_loader(user_ids=(10, 11)),
    )
    assert expanded.end_utc == utc_at(7, 30)
    assert expanded.cancelled_fill_ids == (res.opened_fill.fill_request.id,)
    assert expanded.opened_fill is not None
    assert expanded.opened_fill.fill_request.pinged_user_ids == (11,)
    assert state["blocks"][(slot.id, utc_at(7, 0))].state is RotationBlockState.NEEDS_COVER


async def test_request_cover_active_short_window_skips_pings():
    rot = make_rotation()
    team = make_team(rot.id)
    slot = make_slot(rot.id, team.id)
    blocks = [make_block(rot.id, slot.id, 10, utc_at(6, 0), state=RotationBlockState.CONFIRMED)]
    factory, _ = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=(RotationMemberRecord(rotation_id=rot.id, user_id=10, joined_at=utc_at(0, 0), sort_order=1),),
        blocks=blocks,
    )
    # At 6:20 only 10m remain in 6:00-6:30 -> creates holder-backed fill without pings.
    res = await request_cover(
        server_id=100,
        actor=RotationActor(user_id=10),
        rotation=RotationRef.by_id(rot.id),
        raw_when=None,
        raw_duration=None,
        now_utc=utc_at(6, 20),
        uow_factory=factory,
        candidate_loader=make_candidate_loader(user_ids=(10, 11)),
    )
    assert res.opened_fill is not None
    assert res.opened_fill.initial_ping_user_ids == ()
    assert res.opened_fill.fill_request.next_ping_at is None
    assert res.opened_fill.fill_request.holder_user_id == 10


async def test_request_cover_imminent_and_future_revert_returning_tail():
    rot = make_rotation()
    team = make_team(rot.id)
    slot = make_slot(rot.id, team.id)
    members = (
        RotationMemberRecord(rotation_id=rot.id, user_id=10, joined_at=utc_at(0, 0), sort_order=1),
        RotationMemberRecord(rotation_id=rot.id, user_id=11, joined_at=utc_at(0, 0), sort_order=2),
    )
    blocks = [
        make_block(rot.id, slot.id, 10, utc_at(6, 0), state=RotationBlockState.CONFIRMED),
        make_block(rot.id, slot.id, 10, utc_at(6, 30), state=RotationBlockState.CONFIRMED),
        make_block(rot.id, slot.id, 10, utc_at(7, 0), state=RotationBlockState.CONFIRMED),
    ]
    factory, state = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=members,
        blocks=blocks,
    )

    with patch("services.rotation_v2.cover.get_user_settings") as mock_settings:
        mock_settings.return_value.timezone = "UTC"
        # Mode 3: Release 6:30 (strictly >15m away at 6:05) -> reschedules 6:30 to user 11 and
        # reverts returning tail 7:00 to UNCONFIRMED with CHECKIN_DUE wake.
        res = await request_cover(
            server_id=100,
            actor=RotationActor(user_id=10),
            rotation=RotationRef.by_id(rot.id),
            raw_when="6:30",
            raw_duration="30m",
            now_utc=utc_at(6, 5),
            uow_factory=factory,
            candidate_loader=make_candidate_loader(user_ids=(10, 11)),
        )
    assert res.mode is CoverRequestMode.FUTURE_RELEASE
    assert state["blocks"][(slot.id, utc_at(6, 30))].user_id == 11
    assert state["blocks"][(slot.id, utc_at(7, 0))].state is RotationBlockState.UNCONFIRMED
    assert len(res.reverted_tail_blocks) == 1

    # Mode 2: Pre-start imminent cover at 6:50 for unconfirmed 7:00 opens an OPEN gap (holder_user_id=None).
    state["blocks"][(slot.id, utc_at(7, 0))] = make_block(
        rot.id, slot.id, 10, utc_at(7, 0), state=RotationBlockState.UNCONFIRMED
    )
    with patch("services.rotation_v2.cover.get_user_settings") as mock_settings:
        mock_settings.return_value.timezone = "UTC"
        imm = await request_cover(
            server_id=100,
            actor=RotationActor(user_id=10),
            rotation=RotationRef.by_id(rot.id),
            raw_when="7:00",
            raw_duration="30m",
            now_utc=utc_at(6, 50),
            uow_factory=factory,
            candidate_loader=make_candidate_loader(user_ids=(10, 11)),
        )
    assert imm.mode is CoverRequestMode.IMMINENT_OPEN
    assert imm.opened_fill is not None
    assert imm.opened_fill.fill_request.holder_user_id is None
    assert imm.opened_fill.fill_request.reason is RotationFillReason.COVER_REQUESTED
    assert (slot.id, utc_at(7, 0)) not in state["blocks"]


async def test_request_cover_rejects_no_blocks_not_active_and_missing_timezone():
    rot = make_rotation()
    team = make_team(rot.id)
    slot = make_slot(rot.id, team.id)
    factory, state = build_shift_uow_factory(rotation=rot, teams=(team,), slots=(slot,), blocks=[])

    with pytest.raises(RotationV2ServiceError) as exc_none:
        await request_cover(
            server_id=100,
            actor=RotationActor(user_id=10),
            rotation=RotationRef.by_id(rot.id),
            now_utc=utc_at(6, 5),
            uow_factory=factory,
        )
    assert exc_none.value.code is RotationV2ErrorCode.NO_SCHEDULED_BLOCKS

    # Upcoming shift only, calling "now" -> NOT_IN_ACTIVE_SHIFT.
    state["blocks"][(slot.id, utc_at(8, 0))] = make_block(
        rot.id, slot.id, 10, utc_at(8, 0), state=RotationBlockState.UNCONFIRMED
    )
    with pytest.raises(RotationV2ServiceError) as exc_inactive:
        await request_cover(
            server_id=100,
            actor=RotationActor(user_id=10),
            rotation=RotationRef.by_id(rot.id),
            raw_when="now",
            now_utc=utc_at(6, 5),
            uow_factory=factory,
        )
    assert exc_inactive.value.code is RotationV2ErrorCode.NOT_IN_ACTIVE_SHIFT

    # Wall-clock input with no timezone configured -> TIMEZONE_REQUIRED.
    with patch("services.rotation_v2.cover.get_user_settings") as mock_settings:
        mock_settings.return_value.timezone = None
        with pytest.raises(AvailabilityError) as exc_tz:
            await request_cover(
                server_id=100,
                actor=RotationActor(user_id=10),
                rotation=RotationRef.by_id(rot.id),
                raw_when="8:00",
                now_utc=utc_at(6, 5),
                uow_factory=factory,
            )
    assert exc_tz.value.code is AvailabilityErrorCode.TIMEZONE_REQUIRED


async def test_keep_cover_holder_only_and_restores_confirmed():
    rot = make_rotation()
    team = make_team(rot.id)
    slot = make_slot(rot.id, team.id)
    blocks = [
        make_block(rot.id, slot.id, 10, utc_at(6, 0), state=RotationBlockState.NEEDS_COVER),
        make_block(rot.id, slot.id, 10, utc_at(6, 30), state=RotationBlockState.NEEDS_COVER),
    ]
    fill = make_fill(
        rot.id,
        slot.id,
        gap_start_utc=utc_at(6, 0),
        gap_end_utc=utc_at(7, 0),
        holder_user_id=10,
        requested_by_user_id=10,
        prompt_message_id=321,
    )
    factory, state = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        leaders=(RotationLeaderRecord(rotation_id=rot.id, user_id=20, promoted_at=utc_at(0, 0), sort_order=1),),
        blocks=blocks,
        fills=[fill],
    )

    # Even a leader cannot click Keep on someone else's cover card.
    with pytest.raises(RotationV2ServiceError) as exc_perm:
        await keep_cover(
            server_id=100,
            actor=RotationActor(user_id=20),
            fill_request_id=fill.id,
            now_utc=utc_at(6, 5),
            uow_factory=factory,
        )
    assert exc_perm.value.code is RotationV2ErrorCode.FILL_NOT_HOLDER

    res = await keep_cover(
        server_id=100,
        actor=RotationActor(user_id=10),
        fill_request_id=fill.id,
        now_utc=utc_at(6, 5),
        uow_factory=factory,
    )
    assert res.fill_request.status is RotationFillStatus.CANCELLED
    assert res.cancelled_fill_message_id == 321
    assert len(res.restored_blocks) == 2
    assert state["blocks"][(slot.id, utc_at(6, 0))].state is RotationBlockState.CONFIRMED


async def test_drop_cover_allows_leader_ends_playtime_vacates_and_reverts_tail():
    rot = make_rotation()
    team = make_team(rot.id)
    slot = make_slot(rot.id, team.id)
    members = (
        RotationMemberRecord(rotation_id=rot.id, user_id=10, joined_at=utc_at(0, 0), sort_order=1),
        RotationMemberRecord(rotation_id=rot.id, user_id=11, joined_at=utc_at(0, 0), sort_order=2),
    )
    blocks = [
        make_block(rot.id, slot.id, 10, utc_at(6, 0), state=RotationBlockState.NEEDS_COVER),
        make_block(rot.id, slot.id, 10, utc_at(6, 30), state=RotationBlockState.NEEDS_COVER),
        make_block(rot.id, slot.id, 10, utc_at(7, 0), state=RotationBlockState.CONFIRMED),
    ]
    fill = make_fill(
        rot.id,
        slot.id,
        gap_start_utc=utc_at(6, 0),
        gap_end_utc=utc_at(7, 0),
        holder_user_id=10,
        requested_by_user_id=10,
        prompt_message_id=654,
    )
    sess = make_session(rot.id, slot.id, 10, started_at=utc_at(6, 0))
    factory, state = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=members,
        leaders=(RotationLeaderRecord(rotation_id=rot.id, user_id=20, promoted_at=utc_at(0, 0), sort_order=1),),
        blocks=blocks,
        fills=[fill],
        sessions=[sess],
    )

    wakes: list[Any] = []
    dispatcher = RotationEffectDispatcher(
        channel_cache=SimpleNamespace(),  # type: ignore[arg-type]
        wake_handler=lambda eff: wakes.append(eff),
    )
    res = await drop_cover(
        server_id=100,
        actor=RotationActor(user_id=20),
        fill_request_id=fill.id,
        now_utc=utc_at(6, 10),
        dispatcher=dispatcher,
        uow_factory=factory,
        candidate_loader=make_candidate_loader(user_ids=(10, 11)),
    )
    assert res.fill_request.status is RotationFillStatus.CANCELLED
    assert res.cancelled_fill_message_id == 654
    assert state["sessions"][sess.id].ended_at == utc_at(6, 10)
    assert state["sessions"][sess.id].end_reason is RotationPlaytimeEndReason.DROPPED
    assert state["opt_outs"][(rot.id, 10, utc_at(6, 0))].reason is RotationOptOutReason.SHIFT_DROPPED
    # 6:00 vacated (OPEN fill), 6:30 rescheduled to user 11, returning tail 7:00 reverted to UNCONFIRMED.
    assert (slot.id, utc_at(6, 0)) not in state["blocks"]
    assert state["blocks"][(slot.id, utc_at(6, 30))].user_id == 11
    assert state["blocks"][(slot.id, utc_at(7, 0))].state is RotationBlockState.UNCONFIRMED
    assert len(res.reverted_tail_blocks) == 1
    assert any(w.wake_kind is RotationWakeKind.CHECKIN_DUE and w.wake_at_utc == utc_at(6, 45) for w in wakes)


async def test_keep_and_drop_cover_reject_expired_active_fill():
    rot = make_rotation()
    team = make_team(rot.id)
    slot = make_slot(rot.id, team.id)
    expired_fill = make_fill(
        rot.id,
        slot.id,
        gap_start_utc=utc_at(6, 0),
        gap_end_utc=utc_at(6, 30),
        holder_user_id=10,
        requested_by_user_id=10,
    )
    factory, state = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        fills=[expired_fill],
    )

    with pytest.raises(RotationV2ServiceError) as exc_keep:
        await keep_cover(
            server_id=100,
            actor=RotationActor(user_id=10),
            fill_request_id=expired_fill.id,
            now_utc=utc_at(6, 30),
            uow_factory=factory,
        )
    assert exc_keep.value.code is RotationV2ErrorCode.FILL_REQUEST_ALREADY_CLOSED
    assert exc_keep.value.context.fill_status is RotationFillStatus.EXPIRED

    with pytest.raises(RotationV2ServiceError) as exc_drop:
        await drop_cover(
            server_id=100,
            actor=RotationActor(user_id=10),
            fill_request_id=expired_fill.id,
            now_utc=utc_at(6, 30),
            uow_factory=factory,
        )
    assert exc_drop.value.code is RotationV2ErrorCode.FILL_REQUEST_ALREADY_CLOSED
    assert exc_drop.value.context.fill_status is RotationFillStatus.EXPIRED
    assert state["commits"] == 0


async def test_drop_cover_rejects_unauthorized_and_open_fill():
    rot = make_rotation()
    team = make_team(rot.id)
    slot = make_slot(rot.id, team.id)
    holder_fill = make_fill(
        rot.id,
        slot.id,
        gap_start_utc=utc_at(6, 0),
        gap_end_utc=utc_at(7, 0),
        holder_user_id=10,
        requested_by_user_id=10,
    )
    open_fill = make_fill(
        rot.id,
        slot.id,
        gap_start_utc=utc_at(7, 0),
        gap_end_utc=utc_at(8, 0),
        holder_user_id=None,
        reason=RotationFillReason.CHECKIN_DECLINED,
    )
    factory, state = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        fills=[holder_fill, open_fill],
    )

    with pytest.raises(RotationV2ServiceError) as exc_perm:
        await drop_cover(
            server_id=100,
            actor=RotationActor(user_id=99),
            fill_request_id=holder_fill.id,
            now_utc=utc_at(6, 10),
            uow_factory=factory,
        )
    assert exc_perm.value.code is RotationV2ErrorCode.PERMISSION_DENIED

    with pytest.raises(RotationV2ServiceError) as exc_open:
        await drop_cover(
            server_id=100,
            actor=RotationActor(user_id=10),
            fill_request_id=open_fill.id,
            now_utc=utc_at(6, 10),
            uow_factory=factory,
        )
    assert exc_open.value.code is RotationV2ErrorCode.FILL_REQUEST_NOT_HOLDER_BACKED
    assert state["commits"] == 0


async def test_request_cover_active_cancels_overlapping_checkin():
    rot = make_rotation()
    team = make_team(rot.id)
    slot = make_slot(rot.id, team.id)
    blocks = [
        make_block(rot.id, slot.id, 10, utc_at(6, 0), state=RotationBlockState.CONFIRMED),
        make_block(rot.id, slot.id, 10, utc_at(6, 30), state=RotationBlockState.UNCONFIRMED),
    ]
    ci = make_checkin(
        rot.id,
        slot.id,
        10,
        shift_start_utc=utc_at(6, 30),
        shift_end_utc=utc_at(7, 0),
        pinged_at=utc_at(6, 15),
        deadline_at=utc_at(6, 25),
        message_id=808,
    )
    factory, state = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=(RotationMemberRecord(rotation_id=rot.id, user_id=10, joined_at=utc_at(0, 0), sort_order=1),),
        blocks=blocks,
        checkins=[ci],
    )
    res = await request_cover(
        server_id=100,
        actor=RotationActor(user_id=10),
        rotation=RotationRef.by_id(rot.id),
        raw_when="now",
        raw_duration="1h",
        now_utc=utc_at(6, 16),
        uow_factory=factory,
        candidate_loader=make_candidate_loader(user_ids=(10,)),
    )
    assert res.cancelled_checkin_ids == (ci.id,)
    assert res.cancelled_checkin_message_ids == (808,)
    assert state["checkins"][ci.id].status is RotationCheckinStatus.CANCELLED


async def test_request_cover_mode2_returns_open_fill_and_reresolves_until_on_drift():
    rot = make_rotation()
    team = make_team(rot.id)
    slot = make_slot(rot.id, team.id)
    members = (
        RotationMemberRecord(rotation_id=rot.id, user_id=10, joined_at=utc_at(0, 0), sort_order=1),
        RotationMemberRecord(rotation_id=rot.id, user_id=11, joined_at=utc_at(0, 0), sort_order=2),
    )
    blocks = [
        make_block(rot.id, slot.id, 10, utc_at(6, 0), state=RotationBlockState.NEEDS_COVER),
        make_block(rot.id, slot.id, 10, utc_at(6, 30), state=RotationBlockState.NEEDS_COVER),
    ]
    existing_holder = make_fill(
        rot.id,
        slot.id,
        gap_start_utc=utc_at(6, 0),
        gap_end_utc=utc_at(7, 0),
        holder_user_id=10,
        requested_by_user_id=10,
    )
    factory, _ = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=members,
        blocks=blocks,
        fills=[existing_holder],
    )
    # At 6:20 requesting cover on 6:30-7:00 shrinks the holder fill to [6:00, 6:30) and opens
    # an OPEN fill on [6:30, 7:00). Mode 2 must return the OPEN fill, not the shrunken holder fill.
    with patch("services.rotation_v2.cover.get_user_settings") as mock_settings:
        mock_settings.return_value.timezone = "UTC"
        res_mode2 = await request_cover(
            server_id=100,
            actor=RotationActor(user_id=10),
            rotation=RotationRef.by_id(rot.id),
            raw_when="6:30",
            raw_duration="30m",
            now_utc=utc_at(6, 20),
            uow_factory=factory,
            candidate_loader=make_candidate_loader(user_ids=(10, 11)),
        )
    assert res_mode2.mode is CoverRequestMode.IMMINENT_OPEN
    assert res_mode2.opened_fill is not None
    assert res_mode2.opened_fill.fill_request.holder_user_id is None
    assert res_mode2.opened_fill.fill_request.gap_start_utc == utc_at(6, 30)
    assert res_mode2.opened_fill.fill_request.gap_end_utc == utc_at(7, 0)

    # Simulate clock crossing 6:29 -> 6:30 between Phase 2 parsing and Phase 3 locking for "now" + "until 7:30".
    drift_blocks = [
        make_block(rot.id, slot.id, 10, utc_at(6, 0), state=RotationBlockState.CONFIRMED),
        make_block(rot.id, slot.id, 10, utc_at(6, 30), state=RotationBlockState.CONFIRMED),
        make_block(rot.id, slot.id, 10, utc_at(7, 0), state=RotationBlockState.CONFIRMED),
        make_block(rot.id, slot.id, 10, utc_at(7, 30), state=RotationBlockState.CONFIRMED),
    ]
    drift_factory, _ = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=members,
        blocks=drift_blocks,
    )
    clock_ticks = iter((utc_at(6, 29), utc_at(6, 30)))
    with (
        patch("services.rotation_v2.cover.get_user_settings") as mock_settings,
        patch("services.rotation_v2.cover.resolve_utc_now", side_effect=lambda **_kw: next(clock_ticks)),
    ):
        mock_settings.return_value.timezone = "UTC"
        res_drift = await request_cover(
            server_id=100,
            actor=RotationActor(user_id=10),
            rotation=RotationRef.by_id(rot.id),
            raw_when="now",
            raw_duration="until 7:30",
            now_utc=None,
            uow_factory=drift_factory,
            candidate_loader=make_candidate_loader(user_ids=(10, 11)),
        )
    assert res_drift.start_utc == utc_at(6, 30)
    assert res_drift.end_utc == utc_at(7, 30)
    assert res_drift.block_count == 2


async def test_request_cover_active_cleans_stale_foreign_holder_and_overlapping_open_fills():
    rot = make_rotation()
    team = make_team(rot.id)
    slot = make_slot(rot.id, team.id)
    members = (
        RotationMemberRecord(rotation_id=rot.id, user_id=10, joined_at=utc_at(0, 0), sort_order=1),
        RotationMemberRecord(rotation_id=rot.id, user_id=11, joined_at=utc_at(0, 0), sort_order=2),
    )
    blocks = [
        make_block(rot.id, slot.id, 11, utc_at(6, 0), state=RotationBlockState.CONFIRMED),
    ]
    stale_foreign = make_fill(
        rot.id,
        slot.id,
        gap_start_utc=utc_at(5, 30),
        gap_end_utc=utc_at(6, 0),
        holder_user_id=10,
        requested_by_user_id=10,
        prompt_message_id=901,
    )
    overlapping_open = make_fill(
        rot.id,
        slot.id,
        gap_start_utc=utc_at(6, 0),
        gap_end_utc=utc_at(6, 30),
        holder_user_id=None,
        reason=RotationFillReason.CHECKIN_EXPIRED,
        prompt_message_id=902,
    )
    factory, state = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=members,
        blocks=blocks,
        fills=[stale_foreign, overlapping_open],
    )

    res = await request_cover(
        server_id=100,
        actor=RotationActor(user_id=11),
        rotation=RotationRef.by_id(rot.id),
        raw_when="now",
        raw_duration="30m",
        now_utc=utc_at(6, 5),
        uow_factory=factory,
        candidate_loader=make_candidate_loader(user_ids=(10, 11)),
    )
    assert res.mode is CoverRequestMode.ACTIVE_NEEDS_COVER
    assert res.opened_fill is not None
    assert res.opened_fill.fill_request.holder_user_id == 11
    assert state["fills"][stale_foreign.id].status is RotationFillStatus.EXPIRED
    assert state["fills"][overlapping_open.id].status is RotationFillStatus.CANCELLED
    assert set(res.cancelled_fill_ids) == {stale_foreign.id, overlapping_open.id}
    assert set(res.cancelled_fill_message_ids) == {901, 902}


async def test_request_cover_mode3_preserves_and_shrinks_active_holder_fill():
    rot = make_rotation()
    team = make_team(rot.id)
    slot = make_slot(rot.id, team.id)
    members = (
        RotationMemberRecord(rotation_id=rot.id, user_id=10, joined_at=utc_at(0, 0), sort_order=1),
        RotationMemberRecord(rotation_id=rot.id, user_id=11, joined_at=utc_at(0, 0), sort_order=2),
    )
    blocks = [
        make_block(rot.id, slot.id, 10, utc_at(6, 0), state=RotationBlockState.NEEDS_COVER),
        make_block(rot.id, slot.id, 10, utc_at(6, 30), state=RotationBlockState.NEEDS_COVER),
    ]
    active_holder = make_fill(
        rot.id,
        slot.id,
        gap_start_utc=utc_at(6, 0),
        gap_end_utc=utc_at(7, 0),
        holder_user_id=10,
        requested_by_user_id=10,
    )
    factory, state = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=members,
        blocks=blocks,
        fills=[active_holder],
    )

    # At 6:10 (auto_start=6:30), releasing 6:30-7:00 is Mode 3 (FUTURE_RELEASE) and must keep
    # 6:00-6:30 as NEEDS_COVER with a shrunken holder-backed fill [6:00, 6:30).
    with patch("services.rotation_v2.cover.get_user_settings") as mock_settings:
        mock_settings.return_value.timezone = "UTC"
        res = await request_cover(
            server_id=100,
            actor=RotationActor(user_id=10),
            rotation=RotationRef.by_id(rot.id),
            raw_when="6:30",
            raw_duration="30m",
            now_utc=utc_at(6, 10),
            uow_factory=factory,
            candidate_loader=make_candidate_loader(user_ids=(10, 11)),
        )
    assert res.mode is CoverRequestMode.FUTURE_RELEASE
    assert res.opened_fill is None  # No OPEN fill created for future release.
    assert state["fills"][active_holder.id].status is RotationFillStatus.CANCELLED
    assert state["blocks"][(slot.id, utc_at(6, 0))].state is RotationBlockState.NEEDS_COVER
    assert state["blocks"][(slot.id, utc_at(6, 30))].user_id == 11
    shrunken = [f for f in state["fills"].values() if f.status is RotationFillStatus.ACTIVE]
    assert len(shrunken) == 1
    assert shrunken[0].holder_user_id == 10
    assert shrunken[0].gap_start_utc == utc_at(6, 0)
    assert shrunken[0].gap_end_utc == utc_at(6, 30)


async def test_request_cover_middle_split_reverts_full_returning_confirmed_tail():
    rot = make_rotation()
    team = make_team(rot.id)
    slot = make_slot(rot.id, team.id)
    members = (
        RotationMemberRecord(rotation_id=rot.id, user_id=10, joined_at=utc_at(0, 0), sort_order=1),
        RotationMemberRecord(rotation_id=rot.id, user_id=11, joined_at=utc_at(0, 0), sort_order=2),
    )
    # Alice holds 6:00-9:00: 6:00-8:00 NEEDS_COVER and 8:00-9:00 CONFIRMED.
    blocks = [
        make_block(rot.id, slot.id, 10, utc_at(6, 0), state=RotationBlockState.NEEDS_COVER),
        make_block(rot.id, slot.id, 10, utc_at(6, 30), state=RotationBlockState.NEEDS_COVER),
        make_block(rot.id, slot.id, 10, utc_at(7, 0), state=RotationBlockState.NEEDS_COVER),
        make_block(rot.id, slot.id, 10, utc_at(7, 30), state=RotationBlockState.NEEDS_COVER),
        make_block(rot.id, slot.id, 10, utc_at(8, 0), state=RotationBlockState.CONFIRMED),
        make_block(rot.id, slot.id, 10, utc_at(8, 30), state=RotationBlockState.CONFIRMED),
    ]
    active_holder = make_fill(
        rot.id,
        slot.id,
        gap_start_utc=utc_at(6, 0),
        gap_end_utc=utc_at(8, 0),
        holder_user_id=10,
        requested_by_user_id=10,
    )
    factory, state = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=members,
        blocks=blocks,
        fills=[active_holder],
    )
    wakes: list[Any] = []
    dispatcher = RotationEffectDispatcher(
        channel_cache=SimpleNamespace(),  # type: ignore[arg-type]
        wake_handler=lambda eff: wakes.append(eff),
    )

    with patch("services.rotation_v2.cover.get_user_settings") as mock_settings:
        mock_settings.return_value.timezone = "UTC"
        res = await request_cover(
            server_id=100,
            actor=RotationActor(user_id=10),
            rotation=RotationRef.by_id(rot.id),
            raw_when="6:30",
            raw_duration="30m",
            now_utc=utc_at(6, 10),
            dispatcher=dispatcher,
            uow_factory=factory,
            candidate_loader=make_candidate_loader(user_ids=(10, 11)),
        )

    assert res.mode is CoverRequestMode.FUTURE_RELEASE
    assert state["blocks"][(slot.id, utc_at(6, 0))].state is RotationBlockState.NEEDS_COVER
    assert state["blocks"][(slot.id, utc_at(6, 30))].user_id == 11
    for tick in (utc_at(7, 0), utc_at(7, 30), utc_at(8, 0), utc_at(8, 30)):
        assert state["blocks"][(slot.id, tick)].state is RotationBlockState.UNCONFIRMED
    assert {b.block_start_utc for b in res.reverted_tail_blocks} == {utc_at(8, 0), utc_at(8, 30)}
    assert any(w.wake_kind is RotationWakeKind.CHECKIN_DUE and w.wake_at_utc == utc_at(6, 45) for w in wakes)


async def test_request_cover_unassigned_start_reports_full_requested_end():
    rot = make_rotation()
    team = make_team(rot.id)
    slot = make_slot(rot.id, team.id)
    # Caller only holds 6:00 so no_scheduled_blocks passes, then requests 8:00 for 2h.
    factory, _ = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=(RotationMemberRecord(rotation_id=rot.id, user_id=10, joined_at=utc_at(0, 0), sort_order=1),),
        blocks=[make_block(rot.id, slot.id, 10, utc_at(6, 0), state=RotationBlockState.CONFIRMED)],
    )
    with patch("services.rotation_v2.cover.get_user_settings") as mock_settings:
        mock_settings.return_value.timezone = "UTC"
        with pytest.raises(RotationV2ServiceError) as exc:
            await request_cover(
                server_id=100,
                actor=RotationActor(user_id=10),
                rotation=RotationRef.by_id(rot.id),
                raw_when="8:00",
                raw_duration="2h",
                now_utc=utc_at(6, 5),
                uow_factory=factory,
                candidate_loader=make_candidate_loader(user_ids=(10,)),
            )
    assert exc.value.code is RotationV2ErrorCode.COVER_BLOCKS_NOT_ASSIGNED
    assert exc.value.context.start_utc == utc_at(8, 0)
    assert exc.value.context.end_utc == utc_at(10, 0)


async def test_prepare_drop_cover_authorizes_holder_leader_admin_and_reports_teams():
    rot = make_rotation()
    team1 = make_team(rot.id, name="Team 1", sort_order=0)
    team2 = make_team(rot.id, name="Team 2", sort_order=1)
    slot = make_slot(rot.id, team1.id, name="Top")
    fill = make_fill(
        rot.id,
        slot.id,
        gap_start_utc=utc_at(6, 0),
        gap_end_utc=utc_at(7, 0),
        holder_user_id=10,
        requested_by_user_id=10,
    )
    leader = RotationLeaderRecord(rotation_id=rot.id, user_id=20, promoted_at=utc_at(0, 0), sort_order=1)
    factory, _ = build_shift_uow_factory(
        rotation=rot,
        teams=(team1, team2),
        slots=(slot,),
        leaders=(leader,),
        fills=[fill],
    )

    for actor in (
        RotationActor(user_id=10),
        RotationActor(user_id=20),
        RotationActor(user_id=99, is_server_admin=True),
    ):
        ctx = await prepare_drop_cover(
            server_id=100,
            actor=actor,
            fill_request_id=fill.id,
            now_utc=utc_at(6, 10),
            uow_factory=factory,
        )
        assert ctx.rotation.id == rot.id
        assert ctx.fill_request.id == fill.id
        assert ctx.slot.id == slot.id
        assert ctx.team_name == "Team 1"
        assert ctx.has_multiple_teams is True

    # Single-team rotation reports has_multiple_teams=False.
    single_factory, _ = build_shift_uow_factory(
        rotation=rot,
        teams=(team1,),
        slots=(slot,),
        fills=[fill],
    )
    single_ctx = await prepare_drop_cover(
        server_id=100,
        actor=RotationActor(user_id=10),
        fill_request_id=fill.id,
        now_utc=utc_at(6, 10),
        uow_factory=single_factory,
    )
    assert single_ctx.has_multiple_teams is False

    # Unrelated roster member is denied before seeing the confirmation prompt.
    with pytest.raises(RotationV2ServiceError) as exc_denied:
        await prepare_drop_cover(
            server_id=100,
            actor=RotationActor(user_id=30),
            fill_request_id=fill.id,
            now_utc=utc_at(6, 10),
            uow_factory=factory,
        )
    assert exc_denied.value.code is RotationV2ErrorCode.PERMISSION_DENIED


async def test_prepare_drop_cover_rejects_open_missing_and_closed_fills():
    rot = make_rotation()
    team = make_team(rot.id)
    slot = make_slot(rot.id, team.id)
    open_fill = make_fill(
        rot.id,
        slot.id,
        gap_start_utc=utc_at(6, 0),
        gap_end_utc=utc_at(7, 0),
        holder_user_id=None,
        reason=RotationFillReason.ROTATION_STARTED,
    )
    closed_fill = make_fill(
        rot.id,
        slot.id,
        gap_start_utc=utc_at(7, 0),
        gap_end_utc=utc_at(8, 0),
        holder_user_id=10,
        status=RotationFillStatus.CANCELLED,
    )
    factory, _ = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        fills=[open_fill, closed_fill],
    )

    with pytest.raises(RotationV2ServiceError) as exc_open:
        await prepare_drop_cover(
            server_id=100,
            actor=RotationActor(user_id=10),
            fill_request_id=open_fill.id,
            now_utc=utc_at(6, 5),
            uow_factory=factory,
        )
    assert exc_open.value.code is RotationV2ErrorCode.FILL_REQUEST_NOT_HOLDER_BACKED

    with pytest.raises(RotationV2ServiceError) as exc_closed:
        await prepare_drop_cover(
            server_id=100,
            actor=RotationActor(user_id=10),
            fill_request_id=closed_fill.id,
            now_utc=utc_at(7, 5),
            uow_factory=factory,
        )
    assert exc_closed.value.code is RotationV2ErrorCode.FILL_REQUEST_ALREADY_CLOSED

    with pytest.raises(RotationV2ServiceError) as exc_missing:
        await prepare_drop_cover(
            server_id=100,
            actor=RotationActor(user_id=10),
            fill_request_id=make_fill(rot.id, slot.id, gap_start_utc=utc_at(6, 0), gap_end_utc=utc_at(7, 0)).id,
            now_utc=utc_at(6, 5),
            uow_factory=factory,
        )
    assert exc_missing.value.code is RotationV2ErrorCode.FILL_REQUEST_NOT_FOUND
