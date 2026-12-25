"""SQL compilation and behavior tests for roster and structure repositories."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from data.common.errors import PG_FOREIGN_KEY_VIOLATION_SQLSTATE, PG_UNIQUE_VIOLATION_SQLSTATE
from data.rotation_v2.constants import RotationStatus
from data.rotation_v2.errors import (
    RotationNotFoundError,
    RotationPriorityNonMemberError,
    RotationSlotNameAlreadyExistsError,
    RotationSlotNotFoundError,
    RotationSlotSeedConflictError,
    RotationTeamNameAlreadyExistsError,
    RotationTeamNotFoundError,
)
from data.rotation_v2.repositories.roster import SqlAlchemyRotationRosterRepository
from data.rotation_v2.repositories.structure import SqlAlchemyRotationStructureRepository
from data.rotation_v2.validators import (
    CreateSlotInput,
    CreateTeamInput,
    ListRotationMembersInput,
    RenameSlotInput,
    RenameTeamInput,
    RosterUsersInput,
    SearchSlotsInput,
    SearchTeamsInput,
    SetSlotPrioritiesInput,
    SetSlotSeedInput,
)
from tests.data.helpers import compile_pg
from tests.data.rotation_v2.repo_helpers import (
    make_integrity_error,
    make_leader,
    make_member,
    make_mock_session,
    make_result,
    make_slot,
    make_team,
    utc,
)


def _scalars_result(items) -> MagicMock:
    res = MagicMock()
    res.all.return_value = list(items)
    return res


async def test_roster_repo_leaders_members_and_batch_partitioning():
    session = make_mock_session()
    repo = SqlAlchemyRotationRosterRepository(session)
    rot_id = uuid4()

    session.scalar.return_value = 2
    assert await repo.count_leaders(rotation_id=rot_id) == 2
    assert await repo.count_members(rotation_id=rot_id) == 2

    leader = make_leader(rotation_id=rot_id, user_id=10)
    member = make_member(rotation_id=rot_id, user_id=20)
    session.scalars.side_effect = [_scalars_result([leader]), _scalars_result([member])]
    assert (await repo.list_leaders(rotation_id=rot_id))[0].user_id == 10
    assert (await repo.list_all_members(rotation_id=rot_id))[0].user_id == 20

    # Batch add/remove leaders and members preserves input order
    session.scalar.return_value = 1
    session.scalars.side_effect = [
        _scalars_result([30, 10]),
        _scalars_result([20]),
        _scalars_result([10]),
    ]
    added_leaders = await repo.add_leaders(
        RosterUsersInput(rotation_id=rot_id, server_id=100, user_ids=(10, 20, 30), curr_time=utc(6, 0))
    )
    assert added_leaders.changed_user_ids == (10, 30)
    assert added_leaders.skipped_user_ids == (20,)
    sql, _ = compile_pg(session.scalars.await_args_list[2].args[0])
    assert "ON CONFLICT (rotation_id, user_id) DO NOTHING" in sql

    removed_leaders = await repo.remove_leaders(
        RosterUsersInput(rotation_id=rot_id, server_id=100, user_ids=(20, 40), curr_time=utc(6, 0))
    )
    assert removed_leaders.changed_user_ids == (20,)
    assert removed_leaders.skipped_user_ids == (40,)

    added_members = await repo.add_members(
        RosterUsersInput(rotation_id=rot_id, server_id=100, user_ids=(10, 20), curr_time=utc(6, 0))
    )
    assert added_members.changed_user_ids == (10,)
    assert added_members.skipped_user_ids == (20,)

    # Missing rotation raises RotationNotFoundError
    session.scalar.return_value = None
    with pytest.raises(RotationNotFoundError):
        await repo.add_members(RosterUsersInput(rotation_id=rot_id, server_id=100, user_ids=(10,), curr_time=utc(6, 0)))

    # Concurrent rotation delete FK violation translates to RotationNotFoundError
    session.scalar.return_value = 1
    session.scalars.side_effect = make_integrity_error(sqlstate=PG_FOREIGN_KEY_VIOLATION_SQLSTATE)
    with pytest.raises(RotationNotFoundError):
        await repo.add_leaders(RosterUsersInput(rotation_id=rot_id, server_id=100, user_ids=(10,), curr_time=utc(6, 0)))
    with pytest.raises(RotationNotFoundError):
        await repo.add_members(RosterUsersInput(rotation_id=rot_id, server_id=100, user_ids=(10,), curr_time=utc(6, 0)))

    # Paginated members list (leaders_first True & False) and remove_member
    session.scalar.return_value = 1
    session.scalars.side_effect = [_scalars_result([member]), _scalars_result([member])]
    page_lf = await repo.list_members_page(
        ListRotationMembersInput(rotation_id=rot_id, server_id=100, leaders_first=True)
    )
    assert len(page_lf.members) == 1
    lf_sql, _ = compile_pg(session.scalars.await_args.args[0])
    assert "LEFT OUTER JOIN rotation_leaders" in lf_sql

    page_plain = await repo.list_members_page(
        ListRotationMembersInput(rotation_id=rot_id, server_id=100, leaders_first=False)
    )
    assert len(page_plain.members) == 1
    plain_sql, _ = compile_pg(session.scalars.await_args.args[0])
    assert "LEFT OUTER JOIN rotation_leaders" not in plain_sql

    session.execute.return_value = make_result(rowcount=1)
    assert await repo.remove_member(server_id=100, rotation_id=rot_id, user_id=20) is True
    rem_sql, _ = compile_pg(session.execute.await_args.args[0])
    assert "EXISTS" in rem_sql


async def test_roster_repo_list_user_memberships_union_all():
    session = make_mock_session()
    repo = SqlAlchemyRotationRosterRepository(session)
    rot_id = uuid4()
    session.execute.return_value = make_result(
        all_rows=[
            SimpleNamespace(
                server_id=100,
                id=rot_id,
                status=RotationStatus.RUNNING,
                started_at=utc(6, 0),
                is_roster_member=True,
                has_active_or_future_blocks=True,
            )
        ]
    )
    refs = await repo.list_user_memberships(user_id=20, curr_time=utc(7, 17), server_id=100)
    assert len(refs) == 1
    assert refs[0].is_roster_member is True
    assert refs[0].has_active_or_future_blocks is True
    assert refs[0].started_at == utc(6, 0)
    sql, params = compile_pg(session.execute.await_args.args[0])
    assert "UNION ALL" in sql
    assert "bool_or(" in sql
    assert "NULLS LAST" in sql
    assert utc(7, 0) in params.values()


async def test_roster_repo_list_server_roster_members():
    session = make_mock_session()
    repo = SqlAlchemyRotationRosterRepository(session)
    rot_id = uuid4()
    session.execute.return_value = make_result(
        all_rows=[
            SimpleNamespace(
                id=rot_id,
                user_id=20,
                status=RotationStatus.RUNNING,
                started_at=utc(6, 0),
            ),
            SimpleNamespace(
                id=rot_id,
                user_id=21,
                status=RotationStatus.STOPPED,
                started_at=None,
            ),
        ]
    )
    refs = await repo.list_server_roster_members(server_id=100)
    assert len(refs) == 2
    assert refs[0].rotation_id == rot_id
    assert refs[0].user_id == 20
    assert refs[0].status is RotationStatus.RUNNING
    assert refs[0].started_at == utc(6, 0)
    assert refs[1].user_id == 21
    assert refs[1].started_at is None
    sql, _ = compile_pg(session.execute.await_args.args[0])
    assert "JOIN rotation_members" in sql
    assert "NULLS LAST" in sql

    with pytest.raises(ValueError, match="server_id"):
        await repo.list_server_roster_members(server_id=0)


async def test_roster_repo_list_server_running_block_holders():
    session = make_mock_session()
    repo = SqlAlchemyRotationRosterRepository(session)
    rot_id = uuid4()
    session.execute.return_value = make_result(
        all_rows=[
            SimpleNamespace(rotation_id=rot_id, user_id=10),
            SimpleNamespace(rotation_id=rot_id, user_id=30),
        ]
    )
    pairs = await repo.list_server_running_block_holders(server_id=100, curr_time=utc(6, 17))
    assert pairs == ((rot_id, 10), (rot_id, 30))
    sql, params = compile_pg(session.execute.await_args.args[0])
    assert "DISTINCT" in sql
    assert "JOIN rotations" in sql
    assert "rotations.status =" in sql
    assert "rotation_blocks.block_start_utc >=" in sql
    assert utc(6, 0) in params.values()

    with pytest.raises(ValueError, match="server_id"):
        await repo.list_server_running_block_holders(server_id=0, curr_time=utc(6, 0))


async def test_structure_repo_teams_slots_autocomplete_and_errors():
    session = make_mock_session()
    repo = SqlAlchemyRotationStructureRepository(session)
    rot_id = uuid4()
    team_id = uuid4()
    slot_id = uuid4()

    session.scalar.return_value = 1
    assert await repo.count_teams(rotation_id=rot_id) == 1
    assert await repo.count_slots(rotation_id=rot_id, team_id=team_id) == 1

    team = make_team(rotation_id=rot_id, team_id=team_id)
    slot = make_slot(rotation_id=rot_id, team_id=team_id, slot_id=slot_id, priority_user_ids=(20, 21))
    session.scalars.side_effect = [_scalars_result([team]), _scalars_result([slot])]
    assert (await repo.list_teams(server_id=100, rotation_id=rot_id))[0].id == team_id
    loaded_slots = await repo.list_slots(server_id=100, rotation_id=rot_id, team_id=team_id)
    assert loaded_slots[0].priority_user_ids == (20, 21)

    session.scalar.return_value = slot
    got = await repo.get_slot(server_id=100, rotation_id=rot_id, slot_id=slot_id)
    assert got is not None and got.id == slot_id

    # Autocomplete escapes LIKE wildcards
    session.execute.return_value = make_result(all_rows=[SimpleNamespace(team_id=team_id, name="ch_1", sort_order=1)])
    found_teams = await repo.search_teams(SearchTeamsInput(server_id=100, channel_id=200, query="ch_1"))
    assert found_teams[0].name == "ch_1"
    t_sql, t_params = compile_pg(session.execute.await_args.args[0])
    assert "ESCAPE '\\'" in t_sql and "%ch\\_1%" in t_params.values()

    session.execute.return_value = make_result(
        all_rows=[
            SimpleNamespace(
                slot_id=slot_id,
                team_id=team_id,
                team_name="ch1",
                slot_name="Top%",
                team_sort_order=1,
                slot_sort_order=1,
            )
        ]
    )
    found_slots = await repo.search_slots(
        SearchSlotsInput(server_id=100, channel_id=200, query="Top%", team_id=team_id)
    )
    assert found_slots[0].slot_name == "Top%"
    s_sql, s_params = compile_pg(session.execute.await_args.args[0])
    assert "%Top\\%%" in s_params.values() and "rotation_slots.team_id =" in s_sql
    assert "] " in s_params.values()
    assert " " in s_params.values()
    assert ": " in s_params.values()
    assert ":" in s_params.values()

    # Create team + duplicate error
    session.scalar.return_value = 1

    async def _assign_sort_order() -> None:
        added_obj = session.add.call_args.args[0]
        if getattr(added_obj, "sort_order", None) is None:
            added_obj.sort_order = 1

    session.flush = AsyncMock(side_effect=_assign_sort_order)
    created_team = await repo.create_team(
        CreateTeamInput(rotation_id=rot_id, server_id=100, name="Team 2", curr_time=utc(6, 0))
    )
    assert created_team.name == "Team 2"
    session.flush = AsyncMock(
        side_effect=make_integrity_error(
            sqlstate=PG_UNIQUE_VIOLATION_SQLSTATE,
            constraint_name="uq_rotation_teams_rotation_name",
        )
    )
    with pytest.raises(RotationTeamNameAlreadyExistsError):
        await repo.create_team(CreateTeamInput(rotation_id=rot_id, server_id=100, name="Team 2", curr_time=utc(6, 0)))

    # Rename team not found distinguishes rotation vs team
    session.scalar.side_effect = [None, 1]
    with pytest.raises(RotationTeamNotFoundError):
        await repo.rename_team(
            RenameTeamInput(rotation_id=rot_id, server_id=100, team_id=team_id, name="Team X", curr_time=utc(6, 0))
        )

    # Delete team returns removed slot count
    session.scalar.side_effect = None
    session.execute.side_effect = [make_result(rowcount=3), make_result(rowcount=1)]
    assert await repo.delete_team(server_id=100, rotation_id=rot_id, team_id=team_id) == 3

    # Create slot passes priority_user_ids=() (never touches lazy='raise')
    session.flush = AsyncMock(side_effect=_assign_sort_order)
    session.scalar.return_value = 1
    created_slot = await repo.create_slot(
        CreateSlotInput(rotation_id=rot_id, server_id=100, team_id=team_id, name="Left", curr_time=utc(6, 0))
    )
    assert created_slot.priority_user_ids == ()

    session.flush = AsyncMock(
        side_effect=make_integrity_error(
            sqlstate=PG_UNIQUE_VIOLATION_SQLSTATE,
            constraint_name="uq_rotation_slots_team_name",
        )
    )
    with pytest.raises(RotationSlotNameAlreadyExistsError):
        await repo.create_slot(
            CreateSlotInput(rotation_id=rot_id, server_id=100, team_id=team_id, name="Left", curr_time=utc(6, 0))
        )

    # FK race on concurrent rotation/team deletion during create_slot distinguishes rotation vs team
    session.flush = AsyncMock(
        side_effect=make_integrity_error(
            sqlstate=PG_FOREIGN_KEY_VIOLATION_SQLSTATE,
            constraint_name="fk_rotation_slots_rotation_team",
        )
    )
    session.scalar.side_effect = [1, None]
    with pytest.raises(RotationNotFoundError):
        await repo.create_slot(
            CreateSlotInput(rotation_id=rot_id, server_id=100, team_id=team_id, name="Left", curr_time=utc(6, 0))
        )

    session.scalar.side_effect = [1, 1]
    with pytest.raises(RotationTeamNotFoundError):
        await repo.create_slot(
            CreateSlotInput(rotation_id=rot_id, server_id=100, team_id=team_id, name="Left", curr_time=utc(6, 0))
        )
    session.scalar.side_effect = None


async def test_structure_repo_rename_delete_priorities_and_seeds():
    session = make_mock_session()
    repo = SqlAlchemyRotationStructureRepository(session)
    rot_id = uuid4()
    team_id = uuid4()
    slot_id = uuid4()
    other_slot_id = uuid4()
    slot = make_slot(rotation_id=rot_id, team_id=team_id, slot_id=slot_id, priority_user_ids=(20,))

    # Rename & delete slot
    renamed_orm = make_slot(
        rotation_id=rot_id,
        team_id=team_id,
        slot_id=slot_id,
        name="Right",
        priority_user_ids=(20,),
    )
    session.scalar.side_effect = [slot, renamed_orm]
    renamed = await repo.rename_slot(
        RenameSlotInput(rotation_id=rot_id, server_id=100, slot_id=slot_id, name="Right", curr_time=utc(6, 5))
    )
    assert renamed.name == "Right"
    assert renamed.priority_user_ids == (20,)
    rename_sql, _ = compile_pg(session.scalar.await_args.args[0])
    assert "UPDATE rotation_slots SET" in rename_sql and "RETURNING rotation_slots." in rename_sql

    session.scalar.side_effect = None
    session.scalar.return_value = slot
    session.execute.return_value = make_result(rowcount=1)
    deleted = await repo.delete_slot(server_id=100, rotation_id=rot_id, slot_id=slot_id)
    assert deleted.id == slot_id
    session.expunge.assert_called_once_with(slot)

    # Missing slot raises RotationSlotNotFoundError when rotation exists
    session.scalar.side_effect = [None, 1]
    with pytest.raises(RotationSlotNotFoundError):
        await repo.delete_slot(server_id=100, rotation_id=rot_id, slot_id=slot_id)

    # Concurrent delete returning rowcount == 0 also raises RotationSlotNotFoundError without expunging
    session.expunge.reset_mock()
    session.scalar.side_effect = None
    session.scalar.return_value = slot
    session.execute.return_value = make_result(rowcount=0)
    with pytest.raises(RotationSlotNotFoundError):
        await repo.delete_slot(server_id=100, rotation_id=rot_id, slot_id=slot_id)
    session.expunge.assert_not_called()

    # Set slot priorities: non-member pre-check rejects missing user IDs
    session.scalar.side_effect = None
    session.scalar.return_value = 1
    session.scalars.return_value = _scalars_result([20])
    with pytest.raises(RotationPriorityNonMemberError) as exc_info:
        await repo.set_slot_priorities(
            SetSlotPrioritiesInput(
                rotation_id=rot_id,
                server_id=100,
                slot_id=slot_id,
                user_ids=(20, 99),
                curr_time=utc(6, 10),
            )
        )
    assert exc_info.value.non_member_user_ids == (99,)

    # Set slot priorities uses bulk Core insert and returns sorted IDs
    session.execute.reset_mock()
    session.execute.side_effect = [make_result(rowcount=0), make_result(rowcount=2), make_result(rowcount=1)]
    session.scalars.return_value = _scalars_result([20, 10])
    result_ids = await repo.set_slot_priorities(
        SetSlotPrioritiesInput(
            rotation_id=rot_id,
            server_id=100,
            slot_id=slot_id,
            user_ids=(20, 10),
            curr_time=utc(6, 10),
        )
    )
    assert result_ids == (10, 20)
    insert_sql, _ = compile_pg(session.execute.await_args_list[1].args[0])
    assert "INSERT INTO rotation_slot_priorities" in insert_sql

    # Clearing priorities with user_ids=() skips insert
    session.execute.reset_mock()
    session.execute.side_effect = [make_result(rowcount=1), make_result(rowcount=1)]
    assert (
        await repo.set_slot_priorities(
            SetSlotPrioritiesInput(
                rotation_id=rot_id,
                server_id=100,
                slot_id=slot_id,
                user_ids=(),
                curr_time=utc(6, 10),
            )
        )
        == ()
    )
    assert session.execute.await_count == 2

    # Clearing priorities with concurrent slot delete (update rowcount=0) raises not-found
    session.execute.side_effect = [make_result(rowcount=0), make_result(rowcount=0)]
    session.scalar.side_effect = [1, 1]
    with pytest.raises(RotationSlotNotFoundError):
        await repo.set_slot_priorities(
            SetSlotPrioritiesInput(
                rotation_id=rot_id,
                server_id=100,
                slot_id=slot_id,
                user_ids=(),
                curr_time=utc(6, 10),
            )
        )

    session.execute.side_effect = [make_result(rowcount=0), make_result(rowcount=0)]
    session.scalar.side_effect = [1, None]
    with pytest.raises(RotationNotFoundError):
        await repo.set_slot_priorities(
            SetSlotPrioritiesInput(
                rotation_id=rot_id,
                server_id=100,
                slot_id=slot_id,
                user_ids=(),
                curr_time=utc(6, 10),
            )
        )
    session.scalar.side_effect = None
    session.scalar.return_value = 1

    # FK race fallback on concurrent member removal
    session.scalars.side_effect = [_scalars_result([10, 20]), _scalars_result([10])]
    session.execute.side_effect = [
        make_result(rowcount=0),
        make_integrity_error(
            sqlstate=PG_FOREIGN_KEY_VIOLATION_SQLSTATE,
            constraint_name="fk_rotation_slot_priorities_rotation_member",
        ),
    ]
    with pytest.raises(RotationPriorityNonMemberError) as race_exc:
        await repo.set_slot_priorities(
            SetSlotPrioritiesInput(
                rotation_id=rot_id,
                server_id=100,
                slot_id=slot_id,
                user_ids=(10, 20),
                curr_time=utc(6, 10),
            )
        )
    assert race_exc.value.non_member_user_ids == (20,)

    # FK race on concurrent slot/rotation deletion during set_slot_priorities
    session.scalars.side_effect = [_scalars_result([10])]
    session.execute.side_effect = [
        make_result(rowcount=0),
        make_integrity_error(
            sqlstate=PG_FOREIGN_KEY_VIOLATION_SQLSTATE,
            constraint_name="fk_rotation_slot_priorities_rotation_slot",
        ),
    ]
    session.scalar.side_effect = [1, 1]
    with pytest.raises(RotationSlotNotFoundError):
        await repo.set_slot_priorities(
            SetSlotPrioritiesInput(
                rotation_id=rot_id,
                server_id=100,
                slot_id=slot_id,
                user_ids=(10,),
                curr_time=utc(6, 10),
            )
        )

    session.scalars.side_effect = [_scalars_result([10])]
    session.execute.side_effect = [
        make_result(rowcount=0),
        make_integrity_error(
            sqlstate=PG_FOREIGN_KEY_VIOLATION_SQLSTATE,
            constraint_name="fk_rotation_slot_priorities_rotation_slot",
        ),
    ]
    session.scalar.side_effect = [1, None]
    with pytest.raises(RotationNotFoundError):
        await repo.set_slot_priorities(
            SetSlotPrioritiesInput(
                rotation_id=rot_id,
                server_id=100,
                slot_id=slot_id,
                user_ids=(10,),
                curr_time=utc(6, 10),
            )
        )

    # Seed conflict lookup uses Core UPDATE ... RETURNING inside savepoint
    session.execute.side_effect = None
    session.scalars.side_effect = None
    session.scalar.side_effect = [
        slot,
        make_integrity_error(
            sqlstate=PG_UNIQUE_VIOLATION_SQLSTATE,
            constraint_name="uq_rotation_slots_rotation_seeded_user",
        ),
    ]
    session.execute.return_value = make_result(
        one_or_none=SimpleNamespace(id=other_slot_id, slot_name="Bottom", team_name="Team 1")
    )
    with pytest.raises(RotationSlotSeedConflictError) as seed_exc:
        await repo.set_slot_seed(
            SetSlotSeedInput(
                rotation_id=rot_id,
                server_id=100,
                slot_id=slot_id,
                user_id=20,
                block_count=2,
                curr_time=utc(6, 15),
            )
        )
    assert seed_exc.value.existing_slot_id == other_slot_id
    assert seed_exc.value.existing_slot_name == "Bottom"
    assert seed_exc.value.existing_team_name == "Team 1"
    seed_sql, _ = compile_pg(session.scalar.await_args.args[0])
    assert "UPDATE rotation_slots SET" in seed_sql and "RETURNING rotation_slots." in seed_sql

    # Clear seed helpers
    session.scalar.side_effect = None
    session.execute.return_value = make_result(rowcount=1)
    assert await repo.clear_slot_seed(server_id=100, rotation_id=rot_id, slot_id=slot_id, curr_time=utc(6, 20)) is True
    session.scalars.return_value = _scalars_result([other_slot_id, slot_id])
    assert await repo.clear_all_seeds(server_id=100, rotation_id=rot_id, curr_time=utc(6, 20)) == tuple(
        sorted((other_slot_id, slot_id))
    )
    session.scalars.return_value = _scalars_result([slot_id])
    assert await repo.clear_user_seeds(server_id=100, rotation_id=rot_id, user_id=20, curr_time=utc(6, 20)) == (
        slot_id,
    )
