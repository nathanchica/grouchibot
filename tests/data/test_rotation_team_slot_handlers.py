from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from pydantic import TypeAdapter, ValidationError
from sqlalchemy.exc import IntegrityError

from data import client
from data.common.errors import (
    PG_UNIQUE_VIOLATION_SQLSTATE,
    DuplicateRecordError,
    RotationLastSlotGuardError,
    RotationPriorityNonMemberError,
    RotationSlotCapacityError,
    RotationSlotPriorityCapacityError,
    RotationTeamCapacityError,
)
from data.party.constants import PartyAccess, PartyCategory, PartyKind, PartyMembershipType
from data.party.models import Party, PartyLeader, PartyMember
from data.rotation import cache as rotation_cache
from data.rotation.constants import (
    MAX_ROTATION_TEAMS,
    MAX_SLOT_PRIORITIES,
    MAX_TEAM_SLOTS,
    ROTATION_SLOT_NAME_MAX_LENGTH,
    ROTATION_TEAM_NAME_MAX_LENGTH,
    RotationStatus,
)
from data.rotation.executors import (
    common as common_executors,
)
from data.rotation.executors import (
    roster as roster_executors,
)
from data.rotation.executors import (
    rotations as rotation_executors,
)
from data.rotation.executors import (
    teams_slots as team_slot_executors,
)
from data.rotation.models import Rotation, RotationSlot, RotationSlotPriority, RotationTeam
from data.rotation.mutations.roster import remove_rotation_member
from data.rotation.mutations.teams_slots import (
    create_rotation_slot,
    create_rotation_team,
    delete_rotation_slot,
    delete_rotation_team,
    rename_rotation_slot,
    rename_rotation_team,
    set_rotation_slot_priorities,
)
from data.rotation.queries import (
    get_rotation_slot,
    get_rotation_slots,
    get_rotation_team_inspector,
    get_rotation_team_slots,
    get_rotation_teams,
    search_rotation_slots_autocomplete,
    search_rotation_teams_autocomplete,
)
from data.rotation.types import (
    RotationSlotAutocompleteEntry,
    RotationSlotSummary,
    RotationSummary,
    RotationTeamAutocompleteEntry,
    RotationTeamInspectorSnapshot,
    RotationTeamSummary,
)
from data.rotation.validators import (
    RotationFieldErrorType,
    RotationSlotName,
    RotationTeamName,
    SetRotationSlotPrioritiesInput,
)


class _StatefulFakeSession:
    def __init__(self) -> None:
        self.expired_all_calls: int = 0
        self.expire_all = MagicMock(side_effect=self._on_expire_all)
        self.expunge = MagicMock()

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


def _pg_unique_integrity_error(*, constraint_name: str) -> IntegrityError:
    orig = SimpleNamespace(
        sqlstate=PG_UNIQUE_VIOLATION_SQLSTATE,
        diag=SimpleNamespace(constraint_name=constraint_name),
    )
    return IntegrityError("INSERT/UPDATE", {}, orig)  # type: ignore[arg-type]


def _make_rotation(
    *,
    curr_time: datetime,
    status: RotationStatus = RotationStatus.STOPPED,
    teams: list[RotationTeam] | None = None,
    member_ids: list[int] | None = None,
) -> Rotation:
    rid = uuid4()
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
        leaders=[PartyLeader(party_id=rid, user_id=222, promoted_at=curr_time)],
        members=[
            PartyMember(
                party_id=rid,
                user_id=uid,
                membership_type=PartyMembershipType.PERMANENT,
                joined_at=curr_time,
            )
            for uid in (member_ids or [])
        ],
    )
    return Rotation(
        id=rid,
        server_id=111,
        party_kind=PartyKind.ROTATION,
        status=status,
        horizon_end_utc=curr_time if status is RotationStatus.RUNNING else None,
        created_at=curr_time,
        updated_at=curr_time,
        party=party,
        teams=teams if teams is not None else [],
    )


def test_team_and_slot_name_validators():
    team_adapter = TypeAdapter(RotationTeamName)
    slot_adapter = TypeAdapter(RotationSlotName)

    assert team_adapter.validate_python("  CH19 \n\x00 ") == "CH19"
    assert slot_adapter.validate_python("  Top \t Left ") == "Top Left"

    with pytest.raises(ValidationError) as exc_team_empty:
        team_adapter.validate_python("   \u200b ")
    assert exc_team_empty.value.errors()[0]["type"] == RotationFieldErrorType.TEAM_NAME_MISSING

    with pytest.raises(ValidationError) as exc_team_long:
        team_adapter.validate_python("x" * (ROTATION_TEAM_NAME_MAX_LENGTH + 1))
    assert exc_team_long.value.errors()[0]["type"] == RotationFieldErrorType.TEAM_NAME_TOO_LONG

    with pytest.raises(ValidationError) as exc_slot_empty:
        slot_adapter.validate_python("   ")
    assert exc_slot_empty.value.errors()[0]["type"] == RotationFieldErrorType.SLOT_NAME_MISSING

    with pytest.raises(ValidationError) as exc_slot_long:
        slot_adapter.validate_python("x" * (ROTATION_SLOT_NAME_MAX_LENGTH + 1))
    assert exc_slot_long.value.errors()[0]["type"] == RotationFieldErrorType.SLOT_NAME_TOO_LONG

    prio_input = SetRotationSlotPrioritiesInput(
        rotation_id=uuid4(),
        server_id=111,
        slot_id=uuid4(),
        user_ids=[222, "333", 222],
        curr_time=datetime(2026, 12, 15, 10, 0, 0, tzinfo=UTC),
    )
    assert prio_input.user_ids == [222, 333]

    empty_prio_input = SetRotationSlotPrioritiesInput(
        rotation_id=uuid4(),
        server_id=111,
        slot_id=uuid4(),
        user_ids=[],
        curr_time=datetime(2026, 12, 15, 10, 0, 0, tzinfo=UTC),
    )
    assert empty_prio_input.user_ids == []


async def test_team_crud_capacity_duplicates_case_rename_and_running_guard(monkeypatch: pytest.MonkeyPatch):
    now = datetime(2026, 12, 15, 10, 0, 0, tzinfo=UTC)
    team1 = RotationTeam(id=uuid4(), rotation_id=uuid4(), name="ch19", sort_order=1, slots=[])
    rot = _make_rotation(curr_time=now, status=RotationStatus.STOPPED, teams=[team1])
    team1.rotation_id = rot.id

    monkeypatch.setattr(common_executors, "lock_rotation_for_update", AsyncMock(return_value=rot))
    monkeypatch.setattr(
        team_slot_executors, "insert_rotation_team", AsyncMock(side_effect=lambda *, session, team: team)
    )
    monkeypatch.setattr(team_slot_executors, "update_rotation_team_name", AsyncMock(return_value=True))
    monkeypatch.setattr(team_slot_executors, "delete_rotation_team_row", AsyncMock(return_value=True))
    monkeypatch.setattr(common_executors, "touch_rotation_updated_at", AsyncMock())

    # Duplicate team name (case-insensitive)
    with pytest.raises(DuplicateRecordError):
        await create_rotation_team(rotation_id=rot.id, server_id=111, name="CH19", curr_time=now)

    # DB unique index race translation
    async def _raise_unique(*, session, team):
        raise _pg_unique_integrity_error(constraint_name="uq_rotation_teams_rotation_name")

    monkeypatch.setattr(team_slot_executors, "insert_rotation_team", AsyncMock(side_effect=_raise_unique))
    with pytest.raises(DuplicateRecordError):
        await create_rotation_team(rotation_id=rot.id, server_id=111, name="CH20", curr_time=now)

    # Capacity limit at 25 teams
    rot.teams = [
        RotationTeam(id=uuid4(), rotation_id=rot.id, name=f"Team {i}", sort_order=i, slots=[])
        for i in range(1, MAX_ROTATION_TEAMS + 1)
    ]
    with pytest.raises(RotationTeamCapacityError) as exc_cap:
        await create_rotation_team(rotation_id=rot.id, server_id=111, name="Team 26", curr_time=now)
    assert exc_cap.value.max_teams == MAX_ROTATION_TEAMS

    # Successful team creation
    rot.teams = [team1]
    created_ref: dict[str, RotationTeam] = {}

    async def _insert_team(*, session, team):
        team.sort_order = 2
        created_ref["team"] = team
        return team

    async def _select_rot_after_create(*, session, server_id, rotation_id, **kwargs):
        team1_copy = RotationTeam(id=team1.id, rotation_id=rot.id, name=team1.name, sort_order=1, slots=[])
        created_copy = RotationTeam(
            id=created_ref["team"].id,
            rotation_id=rot.id,
            name=created_ref["team"].name,
            sort_order=2,
            slots=[],
        )
        return _make_rotation(curr_time=now, teams=[team1_copy, created_copy])

    monkeypatch.setattr(team_slot_executors, "insert_rotation_team", AsyncMock(side_effect=_insert_team))
    monkeypatch.setattr(rotation_executors, "select_rotation", AsyncMock(side_effect=_select_rot_after_create))
    create_res = await create_rotation_team(rotation_id=rot.id, server_id=111, name="CH20", curr_time=now)
    assert create_res is not None
    assert create_res.team.name == "CH20"
    assert create_res.team.sort_order == 2

    # Case-only rename succeeds (ch19 -> CH19)
    renamed_team = RotationTeam(id=team1.id, rotation_id=rot.id, name="CH19", sort_order=1, slots=[])
    monkeypatch.setattr(
        rotation_executors,
        "select_rotation",
        AsyncMock(return_value=_make_rotation(curr_time=now, teams=[renamed_team])),
    )
    rename_res = await rename_rotation_team(
        rotation_id=rot.id,
        server_id=111,
        team_id=team1.id,
        name="CH19",
        curr_time=now,
    )
    assert rename_res is not None
    assert rename_res.previous_name == "ch19"
    assert rename_res.team.name == "CH19"

    # Running last-slotted-team guard
    slot1 = RotationSlot(id=uuid4(), rotation_id=rot.id, team_id=team1.id, name="Top", sort_order=1)
    team1.slots = [slot1]
    team2 = RotationTeam(id=uuid4(), rotation_id=rot.id, name="Empty", sort_order=2, slots=[])
    running_rot = _make_rotation(curr_time=now, status=RotationStatus.RUNNING, teams=[team1, team2])
    monkeypatch.setattr(common_executors, "lock_rotation_for_update", AsyncMock(return_value=running_rot))
    with pytest.raises(RotationLastSlotGuardError) as exc_guard:
        await delete_rotation_team(rotation_id=running_rot.id, server_id=111, team_id=team1.id, curr_time=now)
    assert exc_guard.value.target_kind == "team"

    # Deleting empty second team while running is allowed
    monkeypatch.setattr(
        rotation_executors,
        "select_rotation",
        AsyncMock(return_value=_make_rotation(curr_time=now, status=RotationStatus.RUNNING, teams=[team1])),
    )
    del_empty_res = await delete_rotation_team(
        rotation_id=running_rot.id,
        server_id=111,
        team_id=team2.id,
        curr_time=now,
    )
    assert del_empty_res is not None
    assert del_empty_res.deleted_slot_count == 0

    # Deleting last slotted team while stopped is allowed
    stopped_rot = _make_rotation(curr_time=now, status=RotationStatus.STOPPED, teams=[team1])
    monkeypatch.setattr(common_executors, "lock_rotation_for_update", AsyncMock(return_value=stopped_rot))
    monkeypatch.setattr(
        rotation_executors,
        "select_rotation",
        AsyncMock(return_value=_make_rotation(curr_time=now, status=RotationStatus.STOPPED, teams=[])),
    )
    del_stopped_res = await delete_rotation_team(
        rotation_id=stopped_rot.id,
        server_id=111,
        team_id=team1.id,
        curr_time=now,
    )
    assert del_stopped_res is not None
    assert del_stopped_res.deleted_slot_count == 1


async def test_slot_crud_capacity_duplicates_case_rename_and_running_guard(monkeypatch: pytest.MonkeyPatch):
    now = datetime(2026, 12, 15, 10, 0, 0, tzinfo=UTC)
    team = RotationTeam(id=uuid4(), rotation_id=uuid4(), name="CH19", sort_order=1, slots=[])
    slot1 = RotationSlot(id=uuid4(), rotation_id=team.rotation_id, team_id=team.id, name="top", sort_order=1)
    team.slots = [slot1]
    rot = _make_rotation(curr_time=now, status=RotationStatus.STOPPED, teams=[team])
    team.rotation_id = rot.id
    slot1.rotation_id = rot.id

    monkeypatch.setattr(common_executors, "lock_rotation_for_update", AsyncMock(return_value=rot))
    monkeypatch.setattr(team_slot_executors, "update_rotation_slot_name", AsyncMock(return_value=True))
    monkeypatch.setattr(team_slot_executors, "delete_rotation_slot_row", AsyncMock(return_value=True))
    monkeypatch.setattr(common_executors, "touch_rotation_updated_at", AsyncMock())

    # Duplicate slot name
    with pytest.raises(DuplicateRecordError):
        await create_rotation_slot(rotation_id=rot.id, server_id=111, team_id=team.id, name="TOP", curr_time=now)

    # Capacity limit at 25 slots
    team.slots = [
        RotationSlot(id=uuid4(), rotation_id=rot.id, team_id=team.id, name=f"Slot {i}", sort_order=i)
        for i in range(1, MAX_TEAM_SLOTS + 1)
    ]
    with pytest.raises(RotationSlotCapacityError) as exc_cap:
        await create_rotation_slot(rotation_id=rot.id, server_id=111, team_id=team.id, name="Slot 26", curr_time=now)
    assert exc_cap.value.max_slots == MAX_TEAM_SLOTS
    assert exc_cap.value.team_name == "CH19"

    # Successful slot creation
    team.slots = [slot1]
    created_ref: dict[str, RotationSlot] = {}

    async def _insert_slot(*, session, slot):
        slot.sort_order = 2
        created_ref["slot"] = slot
        return slot

    async def _select_rot_after_slot(*, session, server_id, rotation_id, **kwargs):
        slot1_copy = RotationSlot(id=slot1.id, rotation_id=rot.id, team_id=team.id, name=slot1.name, sort_order=1)
        created_copy = RotationSlot(
            id=created_ref["slot"].id,
            rotation_id=rot.id,
            team_id=team.id,
            name=created_ref["slot"].name,
            sort_order=2,
        )
        reloaded_team = RotationTeam(
            id=team.id,
            rotation_id=rot.id,
            name="CH19",
            sort_order=1,
            slots=[slot1_copy, created_copy],
        )
        return _make_rotation(curr_time=now, teams=[reloaded_team])

    monkeypatch.setattr(team_slot_executors, "insert_rotation_slot", AsyncMock(side_effect=_insert_slot))
    monkeypatch.setattr(rotation_executors, "select_rotation", AsyncMock(side_effect=_select_rot_after_slot))
    create_res = await create_rotation_slot(
        rotation_id=rot.id,
        server_id=111,
        team_id=team.id,
        name="Bot",
        curr_time=now,
    )
    assert create_res is not None
    assert create_res.slot.name == "Bot"

    # Case-only rename (top -> Top)
    renamed_slot = RotationSlot(id=slot1.id, rotation_id=rot.id, team_id=team.id, name="Top", sort_order=1)
    monkeypatch.setattr(
        rotation_executors,
        "select_rotation",
        AsyncMock(
            return_value=_make_rotation(
                curr_time=now,
                teams=[RotationTeam(id=team.id, rotation_id=rot.id, name="CH19", sort_order=1, slots=[renamed_slot])],
            )
        ),
    )
    rename_res = await rename_rotation_slot(
        rotation_id=rot.id,
        server_id=111,
        slot_id=slot1.id,
        name="Top",
        curr_time=now,
    )
    assert rename_res is not None
    assert rename_res.previous_name == "top"
    assert rename_res.slot.name == "Top"

    # Running last-slot guard
    running_team = RotationTeam(id=team.id, rotation_id=rot.id, name="CH19", sort_order=1, slots=[slot1])
    running_rot = _make_rotation(curr_time=now, status=RotationStatus.RUNNING, teams=[running_team])
    monkeypatch.setattr(common_executors, "lock_rotation_for_update", AsyncMock(return_value=running_rot))
    with pytest.raises(RotationLastSlotGuardError) as exc_guard:
        await delete_rotation_slot(rotation_id=running_rot.id, server_id=111, slot_id=slot1.id, curr_time=now)
    assert exc_guard.value.target_kind == "slot"


async def test_priority_replacement_and_member_removal_cleanup(monkeypatch: pytest.MonkeyPatch):
    now = datetime(2026, 12, 15, 10, 0, 0, tzinfo=UTC)
    slot_id = uuid4()
    team_id = uuid4()
    rot_id = uuid4()
    slot = RotationSlot(
        id=slot_id,
        rotation_id=rot_id,
        team_id=team_id,
        name="Top",
        sort_order=1,
        priorities=[RotationSlotPriority(slot_id=slot_id, user_id=222, added_at=now)],
    )
    team = RotationTeam(id=team_id, rotation_id=rot_id, name="CH19", sort_order=1, slots=[slot])
    rot = _make_rotation(curr_time=now, teams=[team], member_ids=[222, 333])
    rot.id = rot_id

    # Capacity > 25 rejected before lock
    with pytest.raises(RotationSlotPriorityCapacityError) as exc_prio_cap:
        await set_rotation_slot_priorities(
            rotation_id=rot.id,
            server_id=111,
            slot_id=slot_id,
            user_ids=list(range(100, 100 + MAX_SLOT_PRIORITIES + 1)),
            curr_time=now,
        )
    assert exc_prio_cap.value.max_priorities == MAX_SLOT_PRIORITIES

    monkeypatch.setattr(common_executors, "lock_rotation_for_update", AsyncMock(return_value=rot))
    monkeypatch.setattr(team_slot_executors, "select_permanent_member_ids_in_set", AsyncMock(return_value={222}))
    replace_mock = AsyncMock()
    monkeypatch.setattr(team_slot_executors, "replace_rotation_slot_priorities", replace_mock)
    monkeypatch.setattr(common_executors, "touch_rotation_updated_at", AsyncMock())

    # Non-roster user rejected without mutating DB
    with pytest.raises(RotationPriorityNonMemberError) as exc_non_member:
        await set_rotation_slot_priorities(
            rotation_id=rot.id,
            server_id=111,
            slot_id=slot_id,
            user_ids=[222, 999],
            curr_time=now,
        )
    assert exc_non_member.value.non_member_user_ids == (999,)
    replace_mock.assert_not_awaited()

    # Valid update + clear
    monkeypatch.setattr(team_slot_executors, "select_permanent_member_ids_in_set", AsyncMock(return_value={222, 333}))
    updated_slot = RotationSlot(
        id=slot_id,
        rotation_id=rot_id,
        team_id=team_id,
        name="Top",
        sort_order=1,
        priorities=[
            RotationSlotPriority(slot_id=slot_id, user_id=222, added_at=now),
            RotationSlotPriority(slot_id=slot_id, user_id=333, added_at=now),
        ],
    )
    monkeypatch.setattr(
        rotation_executors,
        "select_rotation",
        AsyncMock(
            return_value=_make_rotation(
                curr_time=now,
                teams=[RotationTeam(id=team_id, rotation_id=rot_id, name="CH19", sort_order=1, slots=[updated_slot])],
            )
        ),
    )
    prio_res = await set_rotation_slot_priorities(
        rotation_id=rot.id,
        server_id=111,
        slot_id=slot_id,
        user_ids=[222, 333],
        curr_time=now,
    )
    assert prio_res is not None
    assert prio_res.previous_priority_user_ids == (222,)
    assert prio_res.priority_user_ids == (222, 333)

    # Clearing priorities with []
    cleared_slot = RotationSlot(
        id=slot_id,
        rotation_id=rot_id,
        team_id=team_id,
        name="Top",
        sort_order=1,
        priorities=[],
    )
    monkeypatch.setattr(
        rotation_executors,
        "select_rotation",
        AsyncMock(
            return_value=_make_rotation(
                curr_time=now,
                teams=[RotationTeam(id=team_id, rotation_id=rot_id, name="CH19", sort_order=1, slots=[cleared_slot])],
            )
        ),
    )
    clear_res = await set_rotation_slot_priorities(
        rotation_id=rot.id,
        server_id=111,
        slot_id=slot_id,
        user_ids=[],
        curr_time=now,
    )
    assert clear_res is not None
    assert clear_res.priority_user_ids == ()

    # remove_rotation_member purges priorities and clears seeds
    monkeypatch.setattr(roster_executors, "delete_rotation_member_row", AsyncMock(return_value=True))
    monkeypatch.setattr(roster_executors, "delete_rotation_slot_priorities_for_user", AsyncMock(return_value=1))
    monkeypatch.setattr(roster_executors, "clear_rotation_slot_seeds_for_user", AsyncMock(return_value=[slot_id]))
    monkeypatch.setattr(roster_executors, "vacate_rotation_shifts_for_user", AsyncMock(return_value=[]))
    rem_res = await remove_rotation_member(rotation_id=rot.id, server_id=111, user_id=222, curr_time=now)
    assert rem_res is not None
    assert rem_res.removed is True
    assert rem_res.priorities_deleted == 1
    assert rem_res.cleared_seed_slot_ids == (slot_id,)


async def test_team_slot_query_handlers(monkeypatch: pytest.MonkeyPatch):
    rid = uuid4()
    tid = uuid4()
    sid = uuid4()
    now = datetime(2026, 12, 15, 10, 0, 0, tzinfo=UTC)

    monkeypatch.setattr(common_executors, "resolve_rotation_id", AsyncMock(return_value=None))
    assert await get_rotation_teams(rotation_id=rid, server_id=111) is None
    assert await get_rotation_team_slots(rotation_id=rid, server_id=111, team_id=tid) is None
    assert await get_rotation_slots(rotation_id=rid, server_id=111) is None
    assert await get_rotation_slot(rotation_id=rid, server_id=111, slot_id=sid) is None

    team_obj = RotationTeam(id=tid, rotation_id=rid, name="CH19")
    slot_summary = RotationSlotSummary(slot_id=sid, team_id=tid, name="Top", sort_order=1)
    slot_obj = RotationSlot(id=sid, rotation_id=rid, team_id=tid, name="Top")
    team_ac = [RotationTeamAutocompleteEntry(team_id=tid, name="CH19", sort_order=1)]
    slot_ac = (
        1,
        [
            RotationSlotAutocompleteEntry(
                slot_id=sid,
                team_id=tid,
                team_name="CH19",
                slot_name="Top",
                team_sort_order=1,
                slot_sort_order=1,
            )
        ],
    )

    monkeypatch.setattr(common_executors, "resolve_rotation_id", AsyncMock(return_value=rid))
    monkeypatch.setattr(team_slot_executors, "select_rotation_teams", AsyncMock(return_value=[team_obj]))
    monkeypatch.setattr(team_slot_executors, "select_rotation_team_slots", AsyncMock(return_value=[slot_summary]))
    monkeypatch.setattr(team_slot_executors, "select_rotation_slots", AsyncMock(return_value=[team_obj]))
    monkeypatch.setattr(team_slot_executors, "select_rotation_slot", AsyncMock(return_value=slot_obj))
    monkeypatch.setattr(team_slot_executors, "select_rotation_teams_autocomplete", AsyncMock(return_value=team_ac))
    monkeypatch.setattr(team_slot_executors, "select_rotation_slots_autocomplete", AsyncMock(return_value=slot_ac))

    assert await get_rotation_teams(rotation_id=rid, server_id=111) == [team_obj]
    assert await get_rotation_team_slots(rotation_id=rid, server_id=111, team_id=tid, as_of_utc=now) == [slot_summary]
    assert await get_rotation_slots(rotation_id=rid, server_id=111) == [team_obj]
    assert await get_rotation_slot(rotation_id=rid, server_id=111, slot_id=sid) is slot_obj
    assert (
        await search_rotation_teams_autocomplete(
            server_id=111,
            channel_id=555,
            query="ch",
            leader_user_id=222,
        )
        == team_ac
    )
    assert team_slot_executors.select_rotation_teams_autocomplete.await_args.kwargs["leader_user_id"] == 222
    assert (
        await search_rotation_slots_autocomplete(
            server_id=111,
            channel_id=555,
            query="top",
            leader_user_id=222,
        )
        == slot_ac
    )
    assert team_slot_executors.select_rotation_slots_autocomplete.await_args.kwargs["leader_user_id"] == 222
    with pytest.raises(ValidationError):
        await search_rotation_teams_autocomplete(server_id=111, channel_id=555, leader_user_id=0)
    with pytest.raises(ValidationError):
        await search_rotation_slots_autocomplete(server_id=111, channel_id=555, leader_user_id=True)

    insp_team = RotationTeamSummary(team_id=tid, name="CH19", sort_order=1, slot_count=1)
    insp_summary = RotationSummary(
        rotation_id=rid,
        server_id=111,
        name="Henesys",
        alias="hene",
        access=PartyAccess.PUBLIC,
        description=None,
        role_id=None,
        channel_id=555,
        status=RotationStatus.STOPPED,
        horizon_end_utc=None,
        sticky_message_id=None,
        started_at=None,
        leader_ids=(100,),
        member_count=1,
        teams=(insp_team,),
    )
    expected_snap = RotationTeamInspectorSnapshot(summary=insp_summary, team=insp_team, slots=(slot_summary,))
    monkeypatch.setattr(team_slot_executors, "select_rotation_team_inspector", AsyncMock(return_value=expected_snap))
    assert (
        await get_rotation_team_inspector(server_id=111, team_id=tid, rotation_id=rid, as_of_utc=now) is expected_snap
    )
