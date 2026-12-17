import dataclasses
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError

from data import client
from data.common.errors import (
    PG_EXCLUSION_VIOLATION_SQLSTATE,
    RotationPriorityNonMemberError,
    RotationShiftConflictError,
    RotationShiftOverlapError,
    RotationSlotAlreadyOpenError,
    RotationSlotSeedConflictError,
    RotationStatusConflictError,
    RotationSwapNoActiveHolderError,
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
    overrides as override_executors,
)
from data.rotation.executors import (
    rotations as rotation_executors,
)
from data.rotation.executors import (
    teams_slots as team_slot_executors,
)
from data.rotation.models import Rotation, RotationShift, RotationSlot, RotationTeam
from data.rotation.mutations.overrides import (
    apply_rotation_slot_assign,
    apply_rotation_slot_swap,
    apply_rotation_slot_unassign,
    clear_rotation_slot_seed,
    set_rotation_slot_seed,
)
from data.rotation.queries import find_user_shift_overlap_conflict
from data.rotation.types import (
    ApplyRotationSlotAssignResult,
    ApplyRotationSlotSwapResult,
    ApplyRotationSlotUnassignResult,
    ClearRotationSlotSeedResult,
    DisplacedRotationShift,
    SetRotationSlotSeedResult,
    SlotIntervalOverrideResult,
    TwoSlotSwapResult,
    UserShiftOverlapConflict,
    VacateSlotChainResult,
)
from data.rotation.validators import (
    ApplyRotationSlotAssignInput,
    ApplyRotationSlotSwapInput,
    FindUserShiftOverlapInput,
    SetRotationSlotSeedInput,
)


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
    slot_specs: tuple[tuple[str, int | None, int | None], ...] = (("Top", None, None), ("Bottom", None, None)),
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
            name=name,
            sort_order=idx + 1,
            seeded_user_id=seeded_uid,
            seeded_duration_seconds=seeded_dur,
            created_at=curr_time,
            updated_at=curr_time,
            priorities=[],
        )
        for idx, (name, seeded_uid, seeded_dur) in enumerate(slot_specs)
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
        sticky_message_id=None,
        started_at=curr_time if status is RotationStatus.RUNNING else None,
        created_at=curr_time,
        updated_at=curr_time,
        party=party,
        teams=[team],
    )


def test_override_validators_and_frozen_dtos() -> None:
    now = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
    rid = uuid4()
    tid = uuid4()
    slot_id = uuid4()
    shift_id = uuid4()

    # SeedDurationSeconds validator boundaries.
    assert (
        SetRotationSlotSeedInput(
            rotation_id=rid, server_id=111, slot_id=slot_id, user_id=222, duration_seconds=None, curr_time=now
        ).duration_seconds
        is None
    )
    assert (
        SetRotationSlotSeedInput(
            rotation_id=rid, server_id=111, slot_id=slot_id, user_id=222, duration_seconds=1800, curr_time=now
        ).duration_seconds
        == 1800
    )
    assert (
        SetRotationSlotSeedInput(
            rotation_id=rid, server_id=111, slot_id=slot_id, user_id=222, duration_seconds=64800, curr_time=now
        ).duration_seconds
        == 64800
    )

    for bad_dur in (0, 900, 2700, 66600, True, False, "3600"):
        with pytest.raises(ValidationError):
            SetRotationSlotSeedInput(
                rotation_id=rid,
                server_id=111,
                slot_id=slot_id,
                user_id=222,
                duration_seconds=bad_dur,  # type: ignore[arg-type]
                curr_time=now,
            )

    with pytest.raises(ValidationError, match="end_utc must be after start_utc"):
        FindUserShiftOverlapInput(server_id=111, user_id=222, start_utc=now, end_utc=now)

    with pytest.raises(ValidationError, match="18 hours"):
        ApplyRotationSlotAssignInput(
            rotation_id=rid,
            server_id=111,
            slot_id=slot_id,
            user_id=222,
            start_utc=now,
            end_utc=now + timedelta(hours=18, minutes=30),
            curr_time=now,
        )

    with pytest.raises(ValidationError, match="distinct"):
        ApplyRotationSlotSwapInput(
            rotation_id=rid,
            server_id=111,
            slot_a_id=slot_id,
            slot_b_id=slot_id,
            curr_time=now,
        )

    rot = _make_rotation(curr_time=now)
    team = rot.teams[0]
    slot = team.slots[0]
    shift = RotationShift(
        id=shift_id,
        rotation_id=rot.id,
        slot_id=slot.id,
        server_id=111,
        user_id=222,
        start_utc=now,
        end_utc=now + timedelta(hours=2),
        source=RotationShiftSource.MANUAL,
        checkin_status=RotationCheckinStatus.NOT_REQUIRED,
    )
    conflict = UserShiftOverlapConflict(
        rotation_id=rid,
        alias="hene",
        team_id=tid,
        team_name="Team 1",
        slot_id=slot_id,
        slot_name="Top",
        start_utc=now,
        end_utc=now + timedelta(hours=2),
    )
    displaced = DisplacedRotationShift(
        shift_id=shift_id,
        team_id=tid,
        team_name="Team 1",
        slot_id=slot_id,
        slot_name="Top",
        user_id=333,
        displaced_start_utc=now,
        displaced_end_utc=now + timedelta(hours=1),
        original_start_utc=now,
        original_end_utc=now + timedelta(hours=2),
    )

    for obj, attr, val in (
        (conflict, "alias", "other"),
        (displaced, "user_id", 444),
        (
            SetRotationSlotSeedResult(
                rotation=rot,
                team=team,
                slot=slot,
                seeded_user_id=222,
                seeded_duration_seconds=3600,
                previous_seeded_user_id=None,
            ),
            "seeded_user_id",
            333,
        ),
        (
            ClearRotationSlotSeedResult(
                rotation=rot,
                team=team,
                slot=slot,
                cleared=True,
                previous_seeded_user_id=222,
            ),
            "cleared",
            False,
        ),
        (
            ApplyRotationSlotAssignResult(rotation=rot, team=team, slot=slot, inserted_shift=shift),
            "displaced_shifts",
            (),
        ),
        (
            ApplyRotationSlotUnassignResult(
                rotation=rot,
                team=team,
                slot=slot,
                removed_user_id=222,
                vacated_start_utc=now,
                vacated_end_utc=now + timedelta(hours=1),
                opt_out_id=uuid4(),
            ),
            "removed_user_id",
            333,
        ),
        (
            ApplyRotationSlotSwapResult(
                rotation=rot,
                team_a=team,
                slot_a=slot,
                team_b=team,
                slot_b=rot.teams[0].slots[1],
                moved_from_a_user_id=222,
                moved_from_a_end_utc=now + timedelta(hours=2),
                moved_from_b_user_id=None,
                moved_from_b_end_utc=None,
            ),
            "moved_from_a_user_id",
            333,
        ),
    ):
        assert dataclasses.is_dataclass(obj)
        with pytest.raises(dataclasses.FrozenInstanceError):
            setattr(obj, attr, val)

    # DisplacedRotationShift rejects displaced intervals outside original bounds.
    with pytest.raises(ValueError, match="original_start_utc"):
        DisplacedRotationShift(
            shift_id=shift_id,
            team_id=tid,
            team_name="Team 1",
            slot_id=slot_id,
            slot_name="Top",
            user_id=333,
            displaced_start_utc=now - timedelta(minutes=30),
            displaced_end_utc=now + timedelta(hours=1),
            original_start_utc=now,
            original_end_utc=now + timedelta(hours=2),
        )
    with pytest.raises(ValueError, match="original_start_utc"):
        DisplacedRotationShift(
            shift_id=shift_id,
            team_id=tid,
            team_name="Team 1",
            slot_id=slot_id,
            slot_name="Top",
            user_id=333,
            displaced_start_utc=now,
            displaced_end_utc=now + timedelta(hours=3),
            original_start_utc=now,
            original_end_utc=now + timedelta(hours=2),
        )

    # Unassign DTOs reject non-UUID opt_out_id.
    with pytest.raises(ValueError, match="opt_out_id must be a UUID"):
        VacateSlotChainResult(
            removed_user_id=222,
            vacated_start_utc=now,
            vacated_end_utc=now + timedelta(hours=1),
            opt_out_id="not-a-uuid",  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError, match="opt_out_id must be a UUID"):
        ApplyRotationSlotUnassignResult(
            rotation=rot,
            team=team,
            slot=slot,
            removed_user_id=222,
            vacated_start_utc=now,
            vacated_end_utc=now + timedelta(hours=1),
            opt_out_id="not-a-uuid",  # type: ignore[arg-type]
        )

    # Swap DTOs reject half-populated legs and non-positive user IDs.
    with pytest.raises(ValueError, match="must both be set or None"):
        TwoSlotSwapResult(
            moved_from_a_user_id=222,
            moved_from_a_end_utc=None,
            moved_from_b_user_id=None,
            moved_from_b_end_utc=None,
        )
    with pytest.raises(ValueError, match="positive integer"):
        ApplyRotationSlotSwapResult(
            rotation=rot,
            team_a=team,
            slot_a=slot,
            team_b=team,
            slot_b=rot.teams[0].slots[1],
            moved_from_a_user_id=0,
            moved_from_a_end_utc=now + timedelta(hours=1),
            moved_from_b_user_id=None,
            moved_from_b_end_utc=None,
        )


async def test_find_user_shift_overlap_conflict_query(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
    conflict = UserShiftOverlapConflict(
        rotation_id=uuid4(),
        alias="zak1",
        team_id=uuid4(),
        team_name="Team 1",
        slot_id=uuid4(),
        slot_name="Top",
        start_utc=now,
        end_utc=now + timedelta(hours=2),
    )
    select_mock = AsyncMock(return_value=conflict)
    monkeypatch.setattr(override_executors, "select_user_shift_overlap_conflict", select_mock)

    res = await find_user_shift_overlap_conflict(
        server_id="111",
        user_id="222",
        start_utc=now,
        end_utc=now + timedelta(hours=2),
    )
    assert res == conflict


async def test_set_and_clear_rotation_slot_seed_handlers(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
    stopped_rot = _make_rotation(
        curr_time=now,
        status=RotationStatus.STOPPED,
        slot_specs=(("Top", 222, 3600), ("Bottom", None, None)),
    )
    top_slot = stopped_rot.teams[0].slots[0]
    bottom_slot = stopped_rot.teams[0].slots[1]

    # Missing rotation returns None.
    monkeypatch.setattr(common_executors, "lock_rotation_for_update", AsyncMock(return_value=None))
    assert (
        await set_rotation_slot_seed(
            rotation_id=stopped_rot.id,
            server_id=111,
            slot_id=top_slot.id,
            user_id=222,
            curr_time=now,
        )
        is None
    )

    # Running rotation rejected.
    running_rot = _make_rotation(curr_time=now, status=RotationStatus.RUNNING)
    monkeypatch.setattr(common_executors, "lock_rotation_for_update", AsyncMock(return_value=running_rot))
    with pytest.raises(RotationStatusConflictError) as status_exc:
        await set_rotation_slot_seed(
            rotation_id=running_rot.id,
            server_id=111,
            slot_id=running_rot.teams[0].slots[0].id,
            user_id=222,
            curr_time=now,
        )
    assert status_exc.value.expected_status is RotationStatus.STOPPED

    with pytest.raises(RotationStatusConflictError):
        await clear_rotation_slot_seed(
            rotation_id=running_rot.id,
            server_id=111,
            slot_id=running_rot.teams[0].slots[0].id,
            curr_time=now,
        )

    # Stopped rotation guards: non-member rejected, duplicate user on another slot rejected.
    monkeypatch.setattr(common_executors, "lock_rotation_for_update", AsyncMock(return_value=stopped_rot))
    monkeypatch.setattr(team_slot_executors, "select_permanent_member_ids_in_set", AsyncMock(return_value=set()))
    with pytest.raises(RotationPriorityNonMemberError):
        await set_rotation_slot_seed(
            rotation_id=stopped_rot.id,
            server_id=111,
            slot_id=bottom_slot.id,
            user_id=999,
            curr_time=now,
        )

    monkeypatch.setattr(team_slot_executors, "select_permanent_member_ids_in_set", AsyncMock(return_value={222, 333}))
    with pytest.raises(RotationSlotSeedConflictError) as dup_exc:
        await set_rotation_slot_seed(
            rotation_id=stopped_rot.id,
            server_id=111,
            slot_id=bottom_slot.id,
            user_id=222,
            curr_time=now,
        )
    assert dup_exc.value.existing_slot_id == top_slot.id
    assert dup_exc.value.existing_slot_name == "Top"
    assert dup_exc.value.existing_team_name == "Team 1"

    # Re-seeding the same slot with updated duration succeeds.
    reloaded_rot = _make_rotation(
        curr_time=now,
        status=RotationStatus.STOPPED,
        slot_specs=(("Top", 222, 7200), ("Bottom", None, None)),
    )
    reloaded_rot.id = stopped_rot.id
    reloaded_rot.teams[0].slots[0].id = top_slot.id
    reloaded_rot.teams[0].slots[1].id = bottom_slot.id

    monkeypatch.setattr(override_executors, "update_rotation_slot_seed", AsyncMock(return_value=True))
    monkeypatch.setattr(common_executors, "touch_rotation_updated_at", AsyncMock())
    monkeypatch.setattr(rotation_executors, "select_rotation", AsyncMock(return_value=reloaded_rot))

    set_res = await set_rotation_slot_seed(
        rotation_id=stopped_rot.id,
        server_id=111,
        slot_id=top_slot.id,
        user_id=222,
        duration_seconds=7200,
        curr_time=now,
    )
    assert set_res is not None
    assert set_res.seeded_user_id == 222
    assert set_res.seeded_duration_seconds == 7200
    assert set_res.previous_seeded_user_id == 222

    # Clear seed on empty slot returns cleared=False without DB update.
    noop_clear = await clear_rotation_slot_seed(
        rotation_id=stopped_rot.id,
        server_id=111,
        slot_id=bottom_slot.id,
        curr_time=now,
    )
    assert noop_clear is not None
    assert noop_clear.cleared is False
    assert noop_clear.previous_seeded_user_id is None

    # Clear seed on seeded slot returns cleared=True.
    cleared_rot = _make_rotation(
        curr_time=now,
        status=RotationStatus.STOPPED,
        slot_specs=(("Top", None, None), ("Bottom", None, None)),
    )
    cleared_rot.id = stopped_rot.id
    cleared_rot.teams[0].slots[0].id = top_slot.id
    monkeypatch.setattr(rotation_executors, "select_rotation", AsyncMock(return_value=cleared_rot))

    clear_res = await clear_rotation_slot_seed(
        rotation_id=stopped_rot.id,
        server_id=111,
        slot_id=top_slot.id,
        curr_time=now,
    )
    assert clear_res is not None
    assert clear_res.cleared is True
    assert clear_res.previous_seeded_user_id == 222


async def test_apply_rotation_slot_assign_handler_conflicts_and_happy_path(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
    stopped_rot = _make_rotation(curr_time=now, status=RotationStatus.STOPPED)
    running_rot = _make_rotation(curr_time=now, status=RotationStatus.RUNNING)
    slot = running_rot.teams[0].slots[0]

    monkeypatch.setattr(common_executors, "lock_rotation_for_update", AsyncMock(return_value=stopped_rot))
    with pytest.raises(RotationStatusConflictError):
        await apply_rotation_slot_assign(
            rotation_id=stopped_rot.id,
            server_id=111,
            slot_id=stopped_rot.teams[0].slots[0].id,
            user_id=222,
            start_utc=now,
            end_utc=now + timedelta(hours=2),
            curr_time=now,
        )

    monkeypatch.setattr(common_executors, "lock_rotation_for_update", AsyncMock(return_value=running_rot))

    # Same-rotation overlap conflict sets is_same_rotation=True.
    same_conflict = UserShiftOverlapConflict(
        rotation_id=running_rot.id,
        alias="hene",
        team_id=running_rot.teams[0].id,
        team_name="Team 1",
        slot_id=running_rot.teams[0].slots[1].id,
        slot_name="Bottom",
        start_utc=now,
        end_utc=now + timedelta(hours=2),
    )
    monkeypatch.setattr(override_executors, "select_user_shift_overlap_conflict", AsyncMock(return_value=same_conflict))
    with pytest.raises(RotationShiftOverlapError) as same_exc:
        await apply_rotation_slot_assign(
            rotation_id=running_rot.id,
            server_id=111,
            slot_id=slot.id,
            user_id=222,
            start_utc=now,
            end_utc=now + timedelta(hours=2),
            curr_time=now,
        )
    assert same_exc.value.is_same_rotation is True
    assert same_exc.value.conflict_slot_name == "Bottom"

    # Cross-rotation overlap conflict sets is_same_rotation=False.
    other_conflict = UserShiftOverlapConflict(
        rotation_id=uuid4(),
        alias="zak1",
        team_id=uuid4(),
        team_name="Team 1",
        slot_id=uuid4(),
        slot_name="Left",
        start_utc=now,
        end_utc=now + timedelta(hours=2),
    )
    monkeypatch.setattr(
        override_executors,
        "select_user_shift_overlap_conflict",
        AsyncMock(return_value=other_conflict),
    )
    with pytest.raises(RotationShiftOverlapError) as other_exc:
        await apply_rotation_slot_assign(
            rotation_id=running_rot.id,
            server_id=111,
            slot_id=slot.id,
            user_id=222,
            start_utc=now,
            end_utc=now + timedelta(hours=2),
            curr_time=now,
        )
    assert other_exc.value.is_same_rotation is False
    assert other_exc.value.conflict_alias == "zak1"

    # 23P01 race translates to RotationShiftConflictError.
    monkeypatch.setattr(override_executors, "select_user_shift_overlap_conflict", AsyncMock(return_value=None))
    monkeypatch.setattr(
        override_executors,
        "apply_slot_interval_override",
        AsyncMock(
            side_effect=_pg_integrity_error(
                sqlstate=PG_EXCLUSION_VIOLATION_SQLSTATE,
                constraint_name="excl_rotation_shifts_server_user_time",
            )
        ),
    )
    with pytest.raises(RotationShiftConflictError) as race_exc:
        await apply_rotation_slot_assign(
            rotation_id=running_rot.id,
            server_id=111,
            slot_id=slot.id,
            user_id=222,
            start_utc=now,
            end_utc=now + timedelta(hours=2),
            curr_time=now,
        )
    assert race_exc.value.constraint_name == "excl_rotation_shifts_server_user_time"

    # Happy path.
    inserted_shift = RotationShift(
        id=uuid4(),
        rotation_id=running_rot.id,
        slot_id=slot.id,
        server_id=111,
        user_id=222,
        start_utc=now,
        end_utc=now + timedelta(hours=2),
        source=RotationShiftSource.MANUAL,
        checkin_status=RotationCheckinStatus.NOT_REQUIRED,
    )
    monkeypatch.setattr(
        override_executors,
        "apply_slot_interval_override",
        AsyncMock(return_value=SlotIntervalOverrideResult(inserted_shift=inserted_shift)),
    )
    monkeypatch.setattr(common_executors, "touch_rotation_updated_at", AsyncMock())
    monkeypatch.setattr(rotation_executors, "select_rotation", AsyncMock(return_value=running_rot))

    res = await apply_rotation_slot_assign(
        rotation_id=running_rot.id,
        server_id=111,
        slot_id=slot.id,
        user_id=222,
        start_utc=now,
        end_utc=now + timedelta(hours=2),
        curr_time=now,
    )
    assert res is not None
    assert res.inserted_shift is inserted_shift
    assert res.slot.id == slot.id


async def test_apply_rotation_slot_unassign_and_swap_handlers(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
    stopped_rot = _make_rotation(curr_time=now, status=RotationStatus.STOPPED)
    running_rot = _make_rotation(curr_time=now, status=RotationStatus.RUNNING)
    slot_a = running_rot.teams[0].slots[0]
    slot_b = running_rot.teams[0].slots[1]

    # Status guards for unassign and swap.
    monkeypatch.setattr(common_executors, "lock_rotation_for_update", AsyncMock(return_value=stopped_rot))
    with pytest.raises(RotationStatusConflictError):
        await apply_rotation_slot_unassign(
            rotation_id=stopped_rot.id,
            server_id=111,
            slot_id=stopped_rot.teams[0].slots[0].id,
            target_utc=now,
            is_now=True,
            curr_time=now,
        )
    with pytest.raises(RotationStatusConflictError):
        await apply_rotation_slot_swap(
            rotation_id=stopped_rot.id,
            server_id=111,
            slot_a_id=stopped_rot.teams[0].slots[0].id,
            slot_b_id=stopped_rot.teams[0].slots[1].id,
            curr_time=now,
        )

    monkeypatch.setattr(common_executors, "lock_rotation_for_update", AsyncMock(return_value=running_rot))
    monkeypatch.setattr(common_executors, "touch_rotation_updated_at", AsyncMock())
    monkeypatch.setattr(rotation_executors, "select_rotation", AsyncMock(return_value=running_rot))

    # Unassign propagates RotationSlotAlreadyOpenError and succeeds when occupied.
    monkeypatch.setattr(
        override_executors,
        "vacate_contiguous_slot_chain",
        AsyncMock(side_effect=RotationSlotAlreadyOpenError(slot_id=slot_a.id, target_utc=now)),
    )
    with pytest.raises(RotationSlotAlreadyOpenError):
        await apply_rotation_slot_unassign(
            rotation_id=running_rot.id,
            server_id=111,
            slot_id=slot_a.id,
            target_utc=now,
            is_now=True,
            curr_time=now,
        )

    opt_out_id = uuid4()
    monkeypatch.setattr(
        override_executors,
        "vacate_contiguous_slot_chain",
        AsyncMock(
            return_value=VacateSlotChainResult(
                removed_user_id=222,
                vacated_start_utc=now,
                vacated_end_utc=now + timedelta(hours=3),
                opt_out_id=opt_out_id,
            )
        ),
    )
    unassign_res = await apply_rotation_slot_unassign(
        rotation_id=running_rot.id,
        server_id=111,
        slot_id=slot_a.id,
        target_utc=now,
        is_now=True,
        curr_time=now,
    )
    assert unassign_res is not None
    assert unassign_res.removed_user_id == 222
    assert unassign_res.opt_out_id == opt_out_id

    # Swap propagates RotationSwapNoActiveHolderError, translates 23P01, and succeeds.
    monkeypatch.setattr(
        override_executors,
        "apply_two_slot_immediate_swap",
        AsyncMock(side_effect=RotationSwapNoActiveHolderError(slot_a_id=slot_a.id, slot_b_id=slot_b.id)),
    )
    with pytest.raises(RotationSwapNoActiveHolderError):
        await apply_rotation_slot_swap(
            rotation_id=running_rot.id,
            server_id=111,
            slot_a_id=slot_a.id,
            slot_b_id=slot_b.id,
            curr_time=now,
        )

    monkeypatch.setattr(
        override_executors,
        "apply_two_slot_immediate_swap",
        AsyncMock(
            side_effect=_pg_integrity_error(
                sqlstate=PG_EXCLUSION_VIOLATION_SQLSTATE,
                constraint_name="excl_rotation_shifts_slot_time",
            )
        ),
    )
    with pytest.raises(RotationShiftConflictError):
        await apply_rotation_slot_swap(
            rotation_id=running_rot.id,
            server_id=111,
            slot_a_id=slot_a.id,
            slot_b_id=slot_b.id,
            curr_time=now,
        )

    monkeypatch.setattr(
        override_executors,
        "apply_two_slot_immediate_swap",
        AsyncMock(
            return_value=TwoSlotSwapResult(
                moved_from_a_user_id=222,
                moved_from_a_end_utc=now + timedelta(hours=4),
                moved_from_b_user_id=333,
                moved_from_b_end_utc=now + timedelta(hours=2),
            )
        ),
    )
    swap_res = await apply_rotation_slot_swap(
        rotation_id=running_rot.id,
        server_id=111,
        slot_a_id=slot_a.id,
        slot_b_id=slot_b.id,
        curr_time=now,
    )
    assert swap_res is not None
    assert swap_res.moved_from_a_user_id == 222
    assert swap_res.moved_from_b_user_id == 333
    assert swap_res.slot_a.id == slot_a.id
    assert swap_res.slot_b.id == slot_b.id


async def test_override_handlers_missing_slot_idempotent_seed_and_non_exclusion_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
    stopped_rot = _make_rotation(
        curr_time=now,
        status=RotationStatus.STOPPED,
        slot_specs=(("Top", 222, 3600), ("Bottom", None, None)),
    )
    running_rot = _make_rotation(curr_time=now, status=RotationStatus.RUNNING)
    missing_slot_id = uuid4()

    # Missing slot returns None across all 5 override handlers.
    monkeypatch.setattr(common_executors, "lock_rotation_for_update", AsyncMock(return_value=stopped_rot))
    assert (
        await set_rotation_slot_seed(
            rotation_id=stopped_rot.id,
            server_id=111,
            slot_id=missing_slot_id,
            user_id=222,
            curr_time=now,
        )
        is None
    )
    assert (
        await clear_rotation_slot_seed(
            rotation_id=stopped_rot.id,
            server_id=111,
            slot_id=missing_slot_id,
            curr_time=now,
        )
        is None
    )

    # Idempotent re-seed (same user_id and duration_seconds) skips DB write and timestamp touch.
    update_seed_mock = AsyncMock(return_value=True)
    touch_mock = AsyncMock()
    monkeypatch.setattr(team_slot_executors, "select_permanent_member_ids_in_set", AsyncMock(return_value={222}))
    monkeypatch.setattr(override_executors, "update_rotation_slot_seed", update_seed_mock)
    monkeypatch.setattr(common_executors, "touch_rotation_updated_at", touch_mock)
    noop_seed = await set_rotation_slot_seed(
        rotation_id=stopped_rot.id,
        server_id=111,
        slot_id=stopped_rot.teams[0].slots[0].id,
        user_id=222,
        duration_seconds=3600,
        curr_time=now,
    )
    assert noop_seed is not None
    assert noop_seed.seeded_user_id == 222
    assert update_seed_mock.await_count == 0
    assert touch_mock.await_count == 0

    monkeypatch.setattr(common_executors, "lock_rotation_for_update", AsyncMock(return_value=running_rot))
    assert (
        await apply_rotation_slot_assign(
            rotation_id=running_rot.id,
            server_id=111,
            slot_id=missing_slot_id,
            user_id=222,
            start_utc=now,
            end_utc=now + timedelta(hours=2),
            curr_time=now,
        )
        is None
    )
    assert (
        await apply_rotation_slot_unassign(
            rotation_id=running_rot.id,
            server_id=111,
            slot_id=missing_slot_id,
            target_utc=now,
            is_now=True,
            curr_time=now,
        )
        is None
    )
    assert (
        await apply_rotation_slot_swap(
            rotation_id=running_rot.id,
            server_id=111,
            slot_a_id=running_rot.teams[0].slots[0].id,
            slot_b_id=missing_slot_id,
            curr_time=now,
        )
        is None
    )

    # Non-23P01 IntegrityError (e.g. 23503 FK violation) re-raises as IntegrityError.
    monkeypatch.setattr(override_executors, "select_user_shift_overlap_conflict", AsyncMock(return_value=None))
    monkeypatch.setattr(
        override_executors,
        "apply_slot_interval_override",
        AsyncMock(side_effect=_pg_integrity_error(sqlstate="23503", constraint_name="fk_other")),
    )
    with pytest.raises(IntegrityError):
        await apply_rotation_slot_assign(
            rotation_id=running_rot.id,
            server_id=111,
            slot_id=running_rot.teams[0].slots[0].id,
            user_id=222,
            start_utc=now,
            end_utc=now + timedelta(hours=2),
            curr_time=now,
        )

    monkeypatch.setattr(
        override_executors,
        "apply_two_slot_immediate_swap",
        AsyncMock(side_effect=_pg_integrity_error(sqlstate="23503", constraint_name="fk_other")),
    )
    with pytest.raises(IntegrityError):
        await apply_rotation_slot_swap(
            rotation_id=running_rot.id,
            server_id=111,
            slot_a_id=running_rot.teams[0].slots[0].id,
            slot_b_id=running_rot.teams[0].slots[1].id,
            curr_time=now,
        )
