from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy.exc import IntegrityError

from data import client
from data.common.errors import (
    PG_EXCLUSION_VIOLATION_SQLSTATE,
    RotationNoSlotsError,
    RotationShiftConflictError,
    RotationStatusConflictError,
)
from data.party.constants import PartyAccess, PartyCategory, PartyKind
from data.party.models import Party
from data.rotation import cache as rotation_cache
from data.rotation.constants import (
    RotationCheckinStatus,
    RotationShiftSource,
    RotationStatus,
)
from data.rotation.executors import (
    common as common_executors,
)
from data.rotation.executors import (
    rotations as rotation_executors,
)
from data.rotation.executors import (
    scheduling as scheduling_executors,
)
from data.rotation.models import Rotation, RotationOptOut, RotationShift, RotationSlot, RotationTeam
from data.rotation.mutations.scheduling import (
    start_rotation_schedule,
    stop_rotation_schedule,
    sync_rotation_shifts,
)
from data.rotation.queries import (
    get_rotation_scheduling_snapshot,
    get_running_rotations_for_server,
)
from data.rotation.types import (
    CachedChannelBinding,
    RotationShiftEndUpdate,
    RotationShiftWrite,
    RunningRotationRef,
    StickyChannelState,
)
from utils.types import UNSET


class _StatefulFakeSession:
    def __init__(self) -> None:
        self.expired_all_calls: int = 0
        self.expire_all = MagicMock(side_effect=self._on_expire_all)
        self.expunge = MagicMock()
        self.flush = AsyncMock()

    def _on_expire_all(self) -> None:
        self.expired_all_calls += 1


@pytest.fixture(autouse=True)
def _fake_client(monkeypatch: pytest.MonkeyPatch) -> _StatefulFakeSession:
    rotation_cache.clear_rotation_channel_cache()
    fake_session = _StatefulFakeSession()

    @asynccontextmanager
    async def _fake_session_ctx() -> AsyncIterator[_StatefulFakeSession]:
        yield fake_session

    monkeypatch.setattr(client, "get_session", _fake_session_ctx)
    monkeypatch.setattr(client, "get_transaction", _fake_session_ctx)
    return fake_session


def _pg_integrity_error(*, sqlstate: str, constraint_name: str) -> IntegrityError:
    orig = SimpleNamespace(
        sqlstate=sqlstate,
        diag=SimpleNamespace(constraint_name=constraint_name),
    )
    return IntegrityError("INSERT/UPDATE", {}, orig)  # type: ignore[arg-type]


def _make_rotation(
    *,
    curr_time: datetime,
    status: RotationStatus = RotationStatus.STOPPED,
    slot_count: int = 1,
    sticky_message_id: int | None = None,
) -> Rotation:
    rid = uuid4()
    tid = uuid4()
    party = Party(
        id=rid,
        server_id=111,
        name="Henesys",
        alias="hene",
        category=PartyCategory.TRAINING,
        access=PartyAccess.PUBLIC,
        party_kind=PartyKind.ROTATION,
        channel_id=555,
        created_by=222,
        created_at=curr_time,
        updated_at=curr_time,
        leaders=[],
        members=[],
    )
    slots = [
        RotationSlot(
            id=uuid4(),
            rotation_id=rid,
            team_id=tid,
            name=f"Slot {idx + 1}",
            sort_order=idx + 1,
            created_at=curr_time,
            updated_at=curr_time,
            priorities=[],
        )
        for idx in range(slot_count)
    ]
    team = RotationTeam(
        id=tid,
        rotation_id=rid,
        name="Team 1",
        sort_order=1,
        created_at=curr_time,
        updated_at=curr_time,
        slots=slots,
    )
    return Rotation(
        id=rid,
        server_id=111,
        party_kind=PartyKind.ROTATION,
        status=status,
        horizon_end_utc=curr_time + timedelta(hours=24) if status is RotationStatus.RUNNING else None,
        sticky_message_id=sticky_message_id,
        started_at=curr_time if status is RotationStatus.RUNNING else None,
        created_at=curr_time,
        updated_at=curr_time,
        party=party,
        teams=[team],
    )


async def test_get_rotation_scheduling_snapshot_and_running_rotations(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
    rot = _make_rotation(curr_time=now, status=RotationStatus.RUNNING)
    shift_self = MagicMock(spec=RotationShift)
    shift_other = MagicMock(spec=RotationShift)
    opt_out = MagicMock(spec=RotationOptOut)

    select_rot = AsyncMock(side_effect=[None, rot])
    select_self_shifts = AsyncMock(return_value=[shift_self])
    select_other_shifts = AsyncMock(return_value=[shift_other])
    select_opt_outs = AsyncMock(return_value=[opt_out])
    monkeypatch.setattr(rotation_executors, "select_rotation", select_rot)
    monkeypatch.setattr(scheduling_executors, "select_rotation_shifts_in_window", select_self_shifts)
    monkeypatch.setattr(scheduling_executors, "select_other_running_server_shifts_in_window", select_other_shifts)
    monkeypatch.setattr(scheduling_executors, "select_rotation_opt_outs_in_window", select_opt_outs)

    missing = await get_rotation_scheduling_snapshot(
        rotation_id=rot.id,
        server_id=111,
        window_start_utc=now,
        window_end_utc=now + timedelta(hours=24),
        history_start_utc=now - timedelta(days=7),
        probe_end_utc=now + timedelta(hours=24, minutes=30),
    )
    assert missing is None
    assert select_self_shifts.await_count == 0

    snapshot = await get_rotation_scheduling_snapshot(
        rotation_id=rot.id,
        server_id=111,
        window_start_utc=now,
        window_end_utc=now + timedelta(hours=24),
        history_start_utc=now - timedelta(days=7),
        probe_end_utc=now + timedelta(hours=24, minutes=30),
    )
    assert snapshot is not None
    assert snapshot.rotation is rot
    assert snapshot.rotation_shifts == (shift_self,)
    assert snapshot.other_running_server_shifts == (shift_other,)
    assert snapshot.opt_outs == (opt_out,)
    assert select_self_shifts.await_args.kwargs["start_utc"] == now - timedelta(days=7)
    assert select_self_shifts.await_args.kwargs["end_utc"] == now + timedelta(hours=24)
    assert select_other_shifts.await_args.kwargs["end_utc"] == now + timedelta(hours=24, minutes=30)
    assert select_opt_outs.await_args.kwargs["end_utc"] == now + timedelta(hours=24, minutes=30)

    expected_refs = [RunningRotationRef(rotation_id=rot.id, started_at=now)]
    select_running = AsyncMock(return_value=expected_refs)
    monkeypatch.setattr(scheduling_executors, "select_running_rotations_for_server", select_running)
    assert await get_running_rotations_for_server(server_id=111) == expected_refs


async def test_start_rotation_schedule_happy_path_and_cache_sync(
    monkeypatch: pytest.MonkeyPatch,
    _fake_client: _StatefulFakeSession,
) -> None:
    now = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
    horizon = now + timedelta(hours=24)
    stopped_rot = _make_rotation(curr_time=now, status=RotationStatus.STOPPED, slot_count=1)
    running_rot = _make_rotation(curr_time=now, status=RotationStatus.RUNNING, slot_count=1)
    running_rot.id = stopped_rot.id

    # Load authoritative channel binding cache as STOPPED to verify commit updates it to RUNNING.
    monkeypatch.setattr(
        common_executors,
        "select_all_channel_bindings",
        AsyncMock(
            return_value=[
                CachedChannelBinding(
                    server_id=111,
                    channel_id=555,
                    party_id=stopped_rot.id,
                    party_kind=PartyKind.ROTATION,
                    alias="hene",
                    rotation_status=RotationStatus.STOPPED,
                )
            ]
        ),
    )
    await rotation_cache.load_rotation_channel_cache()

    slot_id = stopped_rot.teams[0].slots[0].id
    new_shift = RotationShiftWrite(
        slot_id=slot_id,
        user_id=333,
        start_utc=now,
        end_utc=now + timedelta(hours=4),
        source=RotationShiftSource.AUTO,
        checkin_status=RotationCheckinStatus.NOT_REQUIRED,
    )
    inserted_row = MagicMock(spec=RotationShift)

    monkeypatch.setattr(common_executors, "lock_rotation_for_update", AsyncMock(return_value=stopped_rot))
    monkeypatch.setattr(scheduling_executors, "clear_all_rotation_slot_seeds", AsyncMock(return_value=[slot_id]))
    monkeypatch.setattr(scheduling_executors, "delete_rotation_shifts_from", AsyncMock(return_value=1))
    monkeypatch.setattr(
        scheduling_executors,
        "apply_rotation_shift_diff",
        AsyncMock(return_value=(0, 0, [inserted_row])),
    )
    update_lifecycle = AsyncMock()
    monkeypatch.setattr(scheduling_executors, "update_rotation_lifecycle_state", update_lifecycle)
    monkeypatch.setattr(rotation_executors, "select_rotation", AsyncMock(return_value=running_rot))

    result = await start_rotation_schedule(
        rotation_id=stopped_rot.id,
        server_id=111,
        started_at=now,
        horizon_end_utc=horizon,
        new_shifts=[new_shift],
    )
    assert result is not None
    assert result.rotation is running_rot
    assert result.cleared_seed_slot_ids == (slot_id,)
    assert result.inserted_shifts == (inserted_row,)
    assert _fake_client.flush.await_count == 1
    assert _fake_client.expired_all_calls == 1
    assert update_lifecycle.await_args.kwargs["status"] is RotationStatus.RUNNING
    assert update_lifecycle.await_args.kwargs["horizon_end_utc"] == horizon
    assert update_lifecycle.await_args.kwargs["sticky_message_id"] is None

    cached = rotation_cache.peek_cached_channel_binding(server_id=111, channel_id=555)
    assert cached is not None
    assert cached.rotation_status is RotationStatus.RUNNING


async def test_start_rotation_schedule_guards_and_23p01_translation(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
    horizon = now + timedelta(hours=24)

    monkeypatch.setattr(common_executors, "lock_rotation_for_update", AsyncMock(return_value=None))
    assert (
        await start_rotation_schedule(
            rotation_id=uuid4(),
            server_id=111,
            started_at=now,
            horizon_end_utc=horizon,
        )
        is None
    )

    running_rot = _make_rotation(curr_time=now, status=RotationStatus.RUNNING)
    monkeypatch.setattr(common_executors, "lock_rotation_for_update", AsyncMock(return_value=running_rot))
    with pytest.raises(RotationStatusConflictError) as status_exc:
        await start_rotation_schedule(
            rotation_id=running_rot.id,
            server_id=111,
            started_at=now,
            horizon_end_utc=horizon,
        )
    assert status_exc.value.current_status is RotationStatus.RUNNING
    assert status_exc.value.expected_status is RotationStatus.STOPPED

    no_slots_rot = _make_rotation(curr_time=now, status=RotationStatus.STOPPED, slot_count=0)
    monkeypatch.setattr(common_executors, "lock_rotation_for_update", AsyncMock(return_value=no_slots_rot))
    with pytest.raises(RotationNoSlotsError):
        await start_rotation_schedule(
            rotation_id=no_slots_rot.id,
            server_id=111,
            started_at=now,
            horizon_end_utc=horizon,
        )

    stopped_rot = _make_rotation(curr_time=now, status=RotationStatus.STOPPED, slot_count=1)
    monkeypatch.setattr(common_executors, "lock_rotation_for_update", AsyncMock(return_value=stopped_rot))
    monkeypatch.setattr(scheduling_executors, "clear_all_rotation_slot_seeds", AsyncMock(return_value=[]))
    monkeypatch.setattr(scheduling_executors, "delete_rotation_shifts_from", AsyncMock(return_value=0))
    monkeypatch.setattr(
        scheduling_executors,
        "apply_rotation_shift_diff",
        AsyncMock(
            side_effect=_pg_integrity_error(
                sqlstate=PG_EXCLUSION_VIOLATION_SQLSTATE,
                constraint_name="excl_rotation_shifts_server_user_time",
            )
        ),
    )
    with pytest.raises(RotationShiftConflictError) as conflict_exc:
        await start_rotation_schedule(
            rotation_id=stopped_rot.id,
            server_id=111,
            started_at=now,
            horizon_end_utc=horizon,
        )
    assert conflict_exc.value.constraint_name == "excl_rotation_shifts_server_user_time"

    # Non-23P01 IntegrityError (for example 23503 foreign-key violation) must propagate untranslated.
    monkeypatch.setattr(
        scheduling_executors,
        "apply_rotation_shift_diff",
        AsyncMock(
            side_effect=_pg_integrity_error(sqlstate="23503", constraint_name="fk_rotation_shifts_rotation_slot")
        ),
    )
    with pytest.raises(IntegrityError):
        await start_rotation_schedule(
            rotation_id=stopped_rot.id,
            server_id=111,
            started_at=now,
            horizon_end_utc=horizon,
        )


async def test_stop_rotation_schedule_happy_path_and_idempotency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
    fill_id = uuid4()
    running_rot = _make_rotation(curr_time=now, status=RotationStatus.RUNNING, sticky_message_id=987654)
    stopped_rot = _make_rotation(curr_time=now, status=RotationStatus.STOPPED, sticky_message_id=None)
    stopped_rot.id = running_rot.id

    monkeypatch.setattr(
        common_executors,
        "select_all_channel_bindings",
        AsyncMock(
            return_value=[
                CachedChannelBinding(
                    server_id=111,
                    channel_id=555,
                    party_id=running_rot.id,
                    party_kind=PartyKind.ROTATION,
                    alias="hene",
                    rotation_status=RotationStatus.RUNNING,
                )
            ]
        ),
    )
    await rotation_cache.load_rotation_channel_cache()
    rotation_cache.put_sticky_channel_state(
        state=StickyChannelState(
            server_id=111,
            channel_id=555,
            rotation_id=running_rot.id,
            sticky_message_id=987654,
            last_seen_message_id=987654,
        )
    )

    events: list[str] = []

    async def _cancel_fills(**_kwargs: object) -> list[object]:
        events.append("cancel_fills")
        return [fill_id]

    async def _truncate_delete(**_kwargs: object) -> tuple[int, int]:
        events.append("truncate_delete")
        return 1, 4

    async def _delete_opt_outs(**_kwargs: object) -> int:
        events.append("delete_opt_outs")
        return 2

    async def _update_lifecycle(**_kwargs: object) -> None:
        events.append("update_lifecycle")

    monkeypatch.setattr(common_executors, "lock_rotation_for_update", AsyncMock(return_value=running_rot))
    monkeypatch.setattr(scheduling_executors, "cancel_active_fill_requests_for_rotation", _cancel_fills)
    monkeypatch.setattr(scheduling_executors, "truncate_and_delete_shifts_on_stop", _truncate_delete)
    monkeypatch.setattr(scheduling_executors, "delete_opt_outs_for_rotation", _delete_opt_outs)
    monkeypatch.setattr(scheduling_executors, "update_rotation_lifecycle_state", _update_lifecycle)
    monkeypatch.setattr(rotation_executors, "select_rotation", AsyncMock(return_value=stopped_rot))

    result = await stop_rotation_schedule(
        rotation_id=running_rot.id,
        server_id=111,
        curr_time=now,
    )
    assert result is not None
    assert result.was_running is True
    assert result.truncated_shift_count == 1
    assert result.deleted_future_shift_count == 4
    assert result.cancelled_fill_request_ids == (fill_id,)
    assert result.deleted_opt_out_count == 2
    assert result.previous_sticky_message_id == 987654
    assert events == ["cancel_fills", "truncate_delete", "delete_opt_outs", "update_lifecycle"]

    cached = rotation_cache.peek_cached_channel_binding(server_id=111, channel_id=555)
    assert cached is not None
    assert cached.rotation_status is RotationStatus.STOPPED
    assert rotation_cache.peek_sticky_channel_state(channel_id=555) is None

    # Missing rotation returns None.
    monkeypatch.setattr(common_executors, "lock_rotation_for_update", AsyncMock(return_value=None))
    assert await stop_rotation_schedule(rotation_id=uuid4(), server_id=111, curr_time=now) is None

    # Already stopped with allow_already_stopped=False raises RotationStatusConflictError.
    monkeypatch.setattr(common_executors, "lock_rotation_for_update", AsyncMock(return_value=stopped_rot))
    with pytest.raises(RotationStatusConflictError):
        await stop_rotation_schedule(
            rotation_id=stopped_rot.id,
            server_id=111,
            curr_time=now,
            allow_already_stopped=False,
        )

    # Already stopped with allow_already_stopped=True returns a clean was_running=False no-op.
    stopped_with_sticky = _make_rotation(curr_time=now, status=RotationStatus.STOPPED, sticky_message_id=987654)
    monkeypatch.setattr(common_executors, "lock_rotation_for_update", AsyncMock(return_value=stopped_with_sticky))
    noop_result = await stop_rotation_schedule(
        rotation_id=stopped_with_sticky.id,
        server_id=111,
        curr_time=now,
        allow_already_stopped=True,
    )
    assert noop_result is not None
    assert noop_result.was_running is False
    assert noop_result.rotation is stopped_with_sticky
    assert noop_result.previous_sticky_message_id is None


async def test_sync_rotation_shifts_happy_path_guards_and_23p01(
    monkeypatch: pytest.MonkeyPatch,
    _fake_client: _StatefulFakeSession,
) -> None:
    now = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
    stopped_rot = _make_rotation(curr_time=now, status=RotationStatus.STOPPED)
    running_rot = _make_rotation(curr_time=now, status=RotationStatus.RUNNING)

    monkeypatch.setattr(common_executors, "lock_rotation_for_update", AsyncMock(return_value=None))
    assert await sync_rotation_shifts(rotation_id=uuid4(), server_id=111, curr_time=now) is None

    monkeypatch.setattr(common_executors, "lock_rotation_for_update", AsyncMock(return_value=stopped_rot))
    with pytest.raises(RotationStatusConflictError):
        await sync_rotation_shifts(rotation_id=stopped_rot.id, server_id=111, curr_time=now)

    inserted = MagicMock(spec=RotationShift)
    monkeypatch.setattr(common_executors, "lock_rotation_for_update", AsyncMock(return_value=running_rot))
    update_lifecycle = AsyncMock()
    monkeypatch.setattr(scheduling_executors, "update_rotation_lifecycle_state", update_lifecycle)
    monkeypatch.setattr(rotation_executors, "select_rotation", AsyncMock(return_value=running_rot))

    # Pure no-op diff with no horizon change short-circuits without DB writes or reload.
    monkeypatch.setattr(
        scheduling_executors,
        "apply_rotation_shift_diff",
        AsyncMock(return_value=(0, 0, [])),
    )
    noop_sync = await sync_rotation_shifts(rotation_id=running_rot.id, server_id=111, curr_time=now)
    assert noop_sync is not None
    assert noop_sync.rotation is running_rot
    assert noop_sync.deleted_count == 0
    assert noop_sync.updated_count == 0
    assert noop_sync.inserted_shifts == ()
    assert update_lifecycle.await_count == 0
    assert _fake_client.expired_all_calls == 0

    monkeypatch.setattr(
        scheduling_executors,
        "apply_rotation_shift_diff",
        AsyncMock(return_value=(2, 1, [inserted])),
    )

    # Without horizon_end_utc -> calls update_rotation_lifecycle_state with horizon_end_utc=UNSET.
    res_no_horizon = await sync_rotation_shifts(
        rotation_id=running_rot.id,
        server_id=111,
        curr_time=now,
        delete_shift_ids=[uuid4()],
        end_updates=[RotationShiftEndUpdate(shift_id=uuid4(), new_end_utc=now + timedelta(hours=3))],
    )
    assert res_no_horizon is not None
    assert res_no_horizon.deleted_count == 2
    assert res_no_horizon.updated_count == 1
    assert res_no_horizon.inserted_shifts == (inserted,)
    assert update_lifecycle.await_count == 1
    assert update_lifecycle.await_args.kwargs["horizon_end_utc"] is UNSET
    assert _fake_client.expired_all_calls == 1

    # With horizon_end_utc -> updates horizon_end_utc via update_rotation_lifecycle_state.
    new_horizon = now + timedelta(hours=25)
    res_with_horizon = await sync_rotation_shifts(
        rotation_id=running_rot.id,
        server_id=111,
        curr_time=now,
        horizon_end_utc=new_horizon,
    )
    assert res_with_horizon is not None
    assert update_lifecycle.await_count == 2
    assert update_lifecycle.await_args.kwargs["horizon_end_utc"] == new_horizon

    # 23P01 translation on sync_rotation_shifts.
    monkeypatch.setattr(
        scheduling_executors,
        "apply_rotation_shift_diff",
        AsyncMock(
            side_effect=_pg_integrity_error(
                sqlstate=PG_EXCLUSION_VIOLATION_SQLSTATE,
                constraint_name="excl_rotation_shifts_slot_time",
            )
        ),
    )
    with pytest.raises(RotationShiftConflictError) as conflict_exc:
        await sync_rotation_shifts(
            rotation_id=running_rot.id,
            server_id=111,
            curr_time=now,
        )
    assert conflict_exc.value.constraint_name == "excl_rotation_shifts_slot_time"

    # Non-23P01 IntegrityError propagates untranslated.
    monkeypatch.setattr(
        scheduling_executors,
        "apply_rotation_shift_diff",
        AsyncMock(
            side_effect=_pg_integrity_error(sqlstate="23503", constraint_name="fk_rotation_shifts_rotation_slot")
        ),
    )
    with pytest.raises(IntegrityError):
        await sync_rotation_shifts(
            rotation_id=running_rot.id,
            server_id=111,
            curr_time=now,
        )
