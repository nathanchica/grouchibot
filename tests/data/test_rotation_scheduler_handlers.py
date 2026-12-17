from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from pydantic import ValidationError

from data import client
from data.rotation.constants import RotationCheckinStatus, RotationFillReason, RotationStatus
from data.rotation.executors import scheduler as scheduler_executors
from data.rotation.mutations import (
    prune_rotation_history,
    run_rotation_startup_catch_up,
    update_rotation_sticky_message_id,
)
from data.rotation.queries import (
    get_active_rotation_roster_first_characters,
    get_due_checkin_shifts,
    get_due_fill_escalation_requests,
    get_due_noshow_seeking_fill_shifts,
    get_due_unconfirmed_checkin_shifts,
    get_next_rotation_wake_utc,
    get_rotation_sticky_snapshot,
    get_running_rotations_for_sticky_sync,
    get_running_rotations_needing_horizon_replenishment,
)
from data.rotation.types import (
    ActiveRosterCharacterRef,
    ExpiredFillPromptRef,
    RotationHistoricalPruneResult,
    RotationSchedulerDueFillRequest,
    RotationSchedulerDueShift,
    RotationSchedulerHorizonCandidate,
    RotationStartupCatchUpResult,
    RotationStickySnapshot,
)


@pytest.fixture(autouse=True)
def _fake_client(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    fake_session = MagicMock()

    @asynccontextmanager
    async def _fake_session_ctx() -> AsyncIterator[MagicMock]:
        yield fake_session

    monkeypatch.setattr(client, "get_session", _fake_session_ctx)
    monkeypatch.setattr(client, "get_transaction", _fake_session_ctx)
    return fake_session


async def test_scheduler_queries_delegate_and_validate(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime(2026, 12, 17, 10, 0, tzinfo=UTC)
    est = timezone(timedelta(hours=-5))
    now_est = now.astimezone(est)
    wake = now + timedelta(minutes=5)
    rid = uuid4()

    with pytest.raises(ValidationError):
        await get_rotation_sticky_snapshot(rotation_id=rid, server_id=0, curr_time=now)
    with pytest.raises(ValidationError):
        await get_rotation_sticky_snapshot(rotation_id="not-a-uuid", server_id=111, curr_time=now)
    with pytest.raises(ValidationError):
        await get_next_rotation_wake_utc(curr_time="invalid-time")  # type: ignore[arg-type]

    wake_mock = AsyncMock(return_value=wake)
    monkeypatch.setattr(scheduler_executors, "select_next_rotation_wake_utc", wake_mock)
    assert await get_next_rotation_wake_utc(curr_time=now_est) == wake
    assert wake_mock.await_args.kwargs["curr_time"] == now

    monkeypatch.setattr(scheduler_executors, "select_due_checkin_shifts", AsyncMock(return_value=[]))
    assert await get_due_checkin_shifts(curr_time=now) == []

    monkeypatch.setattr(scheduler_executors, "select_due_unconfirmed_checkin_shifts", AsyncMock(return_value=[]))
    assert await get_due_unconfirmed_checkin_shifts(curr_time=now) == []

    monkeypatch.setattr(scheduler_executors, "select_due_noshow_seeking_fill_shifts", AsyncMock(return_value=[]))
    assert await get_due_noshow_seeking_fill_shifts(curr_time=now) == []

    monkeypatch.setattr(scheduler_executors, "select_due_fill_escalation_requests", AsyncMock(return_value=[]))
    assert await get_due_fill_escalation_requests(curr_time=now) == []

    candidate = RotationSchedulerHorizonCandidate(
        rotation_id=rid,
        server_id=111,
        channel_id=222,
        alias="alpha",
        horizon_end_utc=now + timedelta(hours=12),
        sticky_message_id=None,
    )
    monkeypatch.setattr(
        scheduler_executors,
        "select_running_rotations_needing_horizon_replenishment",
        AsyncMock(return_value=[candidate]),
    )
    assert await get_running_rotations_needing_horizon_replenishment(curr_time=now) == [candidate]

    monkeypatch.setattr(
        scheduler_executors,
        "select_running_rotations_for_sticky_sync",
        AsyncMock(return_value=[candidate]),
    )
    assert await get_running_rotations_for_sticky_sync() == [candidate]

    snapshot = RotationStickySnapshot(
        rotation_id=rid,
        server_id=111,
        channel_id=222,
        alias="alpha",
        name="Alpha",
        status=RotationStatus.RUNNING,
        horizon_end_utc=now + timedelta(hours=24),
        sticky_message_id=333,
        teams=(),
        shifts=(),
        active_fill_requests=(),
    )
    monkeypatch.setattr(scheduler_executors, "select_rotation_sticky_snapshot", AsyncMock(return_value=snapshot))
    assert await get_rotation_sticky_snapshot(rotation_id=rid, server_id=111, curr_time=now) == snapshot

    char_ref = ActiveRosterCharacterRef(user_id=444, character_name="HeroOne")
    monkeypatch.setattr(
        scheduler_executors,
        "select_active_rotation_roster_first_characters",
        AsyncMock(return_value=[char_ref]),
    )
    assert await get_active_rotation_roster_first_characters() == [char_ref]


async def test_scheduler_mutations_delegate_and_validate(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime(2026, 12, 17, 10, 0, tzinfo=UTC)
    naive_now = now.replace(tzinfo=None)
    rid = uuid4()
    fid = uuid4()

    expired_ref = ExpiredFillPromptRef(
        fill_request_id=fid,
        rotation_id=rid,
        server_id=111,
        channel_id=222,
        prompt_message_id=333,
    )
    expire_mock = AsyncMock(return_value=[expired_ref])
    missed_mock = AsyncMock(return_value=2)
    monkeypatch.setattr(scheduler_executors, "expire_past_active_fill_requests", expire_mock)
    monkeypatch.setattr(scheduler_executors, "mark_missed_pending_checkins_not_required", missed_mock)

    catchup = await run_rotation_startup_catch_up(curr_time=naive_now)
    assert catchup.expired_fill_requests == (expired_ref,)
    assert catchup.skipped_pending_shift_count == 2
    assert expire_mock.await_args.kwargs["curr_time"] == now
    assert missed_mock.await_args.kwargs["curr_time"] == now

    prune_result = RotationHistoricalPruneResult(
        deleted_shifts_count=10,
        deleted_fill_requests_count=3,
        deleted_opt_outs_count=4,
    )
    monkeypatch.setattr(scheduler_executors, "delete_expired_rotation_history", AsyncMock(return_value=prune_result))
    assert await prune_rotation_history(curr_time=now) == prune_result

    with pytest.raises(ValidationError):
        await update_rotation_sticky_message_id(
            rotation_id=rid,
            server_id=0,
            sticky_message_id=999,
            curr_time=now,
        )
    with pytest.raises(ValidationError):
        await update_rotation_sticky_message_id(
            rotation_id=rid,
            server_id=111,
            sticky_message_id=0,
            curr_time=now,
        )

    monkeypatch.setattr(scheduler_executors, "update_rotation_sticky_message_id", AsyncMock(return_value=True))
    assert (
        await update_rotation_sticky_message_id(
            rotation_id=rid,
            server_id=111,
            sticky_message_id=None,
            curr_time=now,
        )
        is True
    )


def test_scheduler_dtos_enforce_invariants_and_normalize_utc() -> None:
    est = timezone(timedelta(hours=-5))
    start_est = datetime(2026, 12, 17, 5, 0, tzinfo=est)
    end_est = start_est + timedelta(hours=2)
    rid = uuid4()
    tid = uuid4()
    sid = uuid4()
    shift_id = uuid4()
    fid = uuid4()

    due_shift = RotationSchedulerDueShift(
        shift_id=shift_id,
        rotation_id=rid,
        server_id=111,
        channel_id=222,
        alias="alpha",
        team_id=tid,
        team_name="Team 1",
        slot_id=sid,
        slot_name="Tank",
        user_id=333,
        start_utc=start_est,
        end_utc=end_est,
        checkin_status=RotationCheckinStatus.PINGED,
        checkin_pinged_at=start_est - timedelta(minutes=15),
        checkin_message_id=444,
    )
    assert due_shift.start_utc.tzinfo is UTC
    assert due_shift.end_utc.tzinfo is UTC
    assert due_shift.checkin_pinged_at is not None
    assert due_shift.checkin_pinged_at.tzinfo is UTC

    # Paired fill_request_id / fill_reason must both be set or both None.
    with pytest.raises(ValueError, match="must both be set or None"):
        RotationSchedulerDueShift(
            shift_id=shift_id,
            rotation_id=rid,
            server_id=111,
            channel_id=222,
            alias="alpha",
            team_id=tid,
            team_name="Team 1",
            slot_id=sid,
            slot_name="Tank",
            user_id=333,
            start_utc=start_est,
            end_utc=end_est,
            checkin_status=RotationCheckinStatus.SEEKING_FILL,
            checkin_pinged_at=None,
            checkin_message_id=None,
            fill_request_id=fid,
            fill_reason=None,
        )

    # Empty strings rejected.
    with pytest.raises(ValueError, match="non-empty string"):
        RotationSchedulerDueFillRequest(
            fill_request_id=fid,
            rotation_id=rid,
            server_id=111,
            channel_id=222,
            alias="",
            team_id=tid,
            team_name="Team 1",
            slot_id=sid,
            slot_name="Tank",
            shift_id=None,
            requested_by_user_id=None,
            reason=RotationFillReason.SLOT_VACATED,
            gap_start_utc=start_est,
            gap_end_utc=end_est,
            pinged_user_ids=(),
            next_escalation_at=None,
            prompt_message_id=None,
        )

    # Negative counts rejected.
    with pytest.raises(ValueError, match="non-negative integer"):
        RotationStartupCatchUpResult(expired_fill_requests=(), skipped_pending_shift_count=-1)
    with pytest.raises(ValueError, match="non-negative integer"):
        RotationHistoricalPruneResult(
            deleted_shifts_count=0,
            deleted_fill_requests_count=-1,
            deleted_opt_outs_count=0,
        )

    # RotationStickySnapshot enforces horizon_status invariant.
    with pytest.raises(ValueError, match="horizon_end_utc must be set when status is running"):
        RotationStickySnapshot(
            rotation_id=rid,
            server_id=111,
            channel_id=222,
            alias="alpha",
            name="Alpha",
            status=RotationStatus.RUNNING,
            horizon_end_utc=None,
            sticky_message_id=None,
            teams=(),
            shifts=(),
            active_fill_requests=(),
        )
    with pytest.raises(ValueError, match="horizon_end_utc must be None when status is stopped"):
        RotationStickySnapshot(
            rotation_id=rid,
            server_id=111,
            channel_id=222,
            alias="alpha",
            name="Alpha",
            status=RotationStatus.STOPPED,
            horizon_end_utc=end_est,
            sticky_message_id=None,
            teams=(),
            shifts=(),
            active_fill_requests=(),
        )
