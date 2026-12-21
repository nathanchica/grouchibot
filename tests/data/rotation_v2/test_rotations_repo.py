"""SQL compilation and behavior tests for `SqlAlchemyRotationRepository`."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from data.common.errors import PG_UNIQUE_VIOLATION_SQLSTATE
from data.rotation_v2.constants import RotationAccess, RotationBlockState, RotationStatus
from data.rotation_v2.errors import (
    RotationAliasAlreadyExistsError,
    RotationChannelAlreadyBoundError,
    RotationNotFoundError,
    RotationRoleAlreadyAssignedError,
)
from data.rotation_v2.repositories.rotations import SqlAlchemyRotationRepository
from data.rotation_v2.types import CachedRotationChannelBinding, RunningRotationRef
from data.rotation_v2.validators import (
    CreateRotationInput,
    GetRotationInput,
    ListRotationsInput,
    SetRotationHorizonInput,
    SetRotationStatusInput,
    UpdateRotationInput,
)
from tests.data.helpers import compile_pg
from tests.data.rotation_v2.repo_helpers import (
    make_integrity_error,
    make_mock_session,
    make_result,
    make_rotation,
    utc,
)


async def test_rotation_repo_get_and_lock_for_update():
    session = make_mock_session()
    repo = SqlAlchemyRotationRepository(session)
    rotation = make_rotation(alias="main")
    session.scalar.return_value = rotation

    by_id = await repo.get(GetRotationInput(rotation_id=rotation.id))
    assert by_id is not None and by_id.id == rotation.id
    sql, params = compile_pg(session.scalar.await_args.args[0])
    assert "FROM rotations WHERE rotations.id =" in sql
    assert list(params.values()) == [rotation.id]

    await repo.get(GetRotationInput(server_id=100, alias="main"))
    sql, params = compile_pg(session.scalar.await_args.args[0])
    assert "rotations.server_id =" in sql and "rotations.alias =" in sql
    assert list(params.values()) == [100, "main"]

    await repo.get(GetRotationInput(server_id=100, channel_id=200))
    sql, params = compile_pg(session.scalar.await_args.args[0])
    assert "rotations.server_id =" in sql and "rotations.channel_id =" in sql
    assert list(params.values()) == [100, 200]

    locked = await repo.lock_for_update(server_id=100, rotation_id=rotation.id)
    assert locked is not None and locked.id == rotation.id
    sql, _ = compile_pg(session.scalar.await_args.args[0])
    assert "FOR UPDATE" in sql


async def test_rotation_repo_get_summary_running_and_stopped():
    session = make_mock_session()
    repo = SqlAlchemyRotationRepository(session)
    team_id = uuid4()
    slot_1 = uuid4()
    slot_2 = uuid4()
    rotation = make_rotation(status=RotationStatus.RUNNING)

    header = MagicHeader(rotation, member_count=5, leader_ids=(1, 2), is_member=True)
    team_row = SimpleNamespace(id=team_id, name="Team 1", sort_order=1)
    slot_rows = [
        SimpleNamespace(
            id=slot_1,
            team_id=team_id,
            name="Top",
            sort_order=1,
            seeded_user_id=None,
            seeded_block_count=None,
            priority_count=2,
            active_user_id=10,
            active_state=RotationBlockState.CONFIRMED,
        ),
        SimpleNamespace(
            id=slot_2,
            team_id=team_id,
            name="Bottom",
            sort_order=2,
            seeded_user_id=11,
            seeded_block_count=3,
            priority_count=0,
            active_user_id=None,
            active_state=None,
        ),
    ]
    session.execute.side_effect = [
        make_result(one_or_none=header),
        make_result(all_rows=[team_row]),
        make_result(all_rows=slot_rows),
    ]

    summary = await repo.get_summary(
        server_id=100,
        rotation_id=rotation.id,
        member_user_id=10,
        as_of_utc=utc(7, 17),
    )
    assert summary is not None
    assert summary.leader_ids == (1, 2)
    assert summary.member_count == 5
    assert summary.is_member is True
    assert summary.team_count == 1
    assert summary.slot_count == 2
    assert summary.teams[0].seeded_slot_count == 1
    assert summary.teams[0].active_slot_count == 1
    assert summary.teams[0].slots[0].active_user_id == 10
    header_stmt = session.execute.await_args_list[0].args[0]
    assert header_stmt.get_execution_options().get("populate_existing") is True
    slots_sql, slots_params = compile_pg(session.execute.await_args_list[2].args[0])
    assert "LEFT OUTER JOIN rotation_blocks" in slots_sql
    assert "rotation_blocks.state !=" in slots_sql
    assert utc(7, 0) in slots_params.values()

    # Stopped rotation omits active block outer join even when as_of_utc is supplied
    stopped = make_rotation(status=RotationStatus.STOPPED)
    session.execute.reset_mock()
    session.execute.side_effect = [
        make_result(one_or_none=MagicHeader(stopped, member_count=2, leader_ids=(1,), is_member=False)),
        make_result(all_rows=[team_row]),
        make_result(all_rows=[slot_rows[1]]),
    ]
    stopped_summary = await repo.get_summary(
        server_id=100,
        rotation_id=stopped.id,
        as_of_utc=utc(7, 17),
    )
    assert stopped_summary is not None
    assert stopped_summary.teams[0].active_slot_count == 0
    stopped_slots_sql, _ = compile_pg(session.execute.await_args_list[2].args[0])
    assert "LEFT OUTER JOIN rotation_blocks" not in stopped_slots_sql

    # Missing rotation returns None
    session.execute.reset_mock()
    session.execute.side_effect = [make_result(one_or_none=None)]
    assert await repo.get_summary(server_id=100, rotation_id=uuid4()) is None


class MagicHeader:
    """Minimal row tuple mimic supporting index [0] and attribute access."""

    def __init__(self, rotation, *, member_count: int, leader_ids: tuple[int, ...], is_member: bool):
        self._rotation = rotation
        self.member_count = member_count
        self.leader_ids = leader_ids
        self.is_member = is_member

    def __getitem__(self, idx: int):
        assert idx == 0
        return self._rotation


async def test_rotation_repo_list_page_running_and_bindings():
    session = make_mock_session()
    repo = SqlAlchemyRotationRepository(session)

    # Invalid alias prefix short-circuits with zero DB queries
    empty_invalid = await repo.list_page(ListRotationsInput(server_id=100, alias_prefix="BAD!"))
    assert empty_invalid.entries == ()
    assert empty_invalid.total_pages == 1
    assert session.scalar.await_count == 0

    rot_id = uuid4()
    session.scalar.return_value = 1
    session.execute.return_value = make_result(
        all_rows=[
            SimpleNamespace(
                id=rot_id,
                server_id=100,
                channel_id=200,
                name="Main",
                alias="main_1",
                access=RotationAccess.PUBLIC,
                status=RotationStatus.RUNNING,
                team_count=1,
                slot_count=2,
                member_count=4,
                leader_ids=[10],
            )
        ]
    )
    page = await repo.list_page(
        ListRotationsInput(server_id=100, alias_prefix="m_1", status=RotationStatus.RUNNING, page=3, page_size=10)
    )
    assert page.page == 0
    assert page.total_count == 1
    assert page.entries[0].alias == "main_1"
    count_sql, count_params = compile_pg(session.scalar.await_args.args[0])
    assert "ESCAPE '\\'" in count_sql
    assert "m\\_1%" in count_params.values()

    session.execute.return_value = make_result(
        all_rows=[
            SimpleNamespace(
                id=rot_id,
                server_id=100,
                channel_id=200,
                alias="main",
                horizon_end_utc=utc(22, 0),
                sticky_message_id=999,
                started_at=utc(6, 0),
            )
        ]
    )
    running = await repo.list_running(server_id=100)
    assert running == (
        RunningRotationRef(
            rotation_id=rot_id,
            server_id=100,
            channel_id=200,
            alias="main",
            horizon_end_utc=utc(22, 0),
            sticky_message_id=999,
            started_at=utc(6, 0),
        ),
    )

    session.execute.return_value = make_result(
        all_rows=[
            SimpleNamespace(
                server_id=100,
                channel_id=200,
                id=rot_id,
                alias="main",
                status=RotationStatus.RUNNING,
            )
        ]
    )
    bindings = await repo.list_channel_bindings()
    assert bindings == (
        CachedRotationChannelBinding(
            server_id=100,
            channel_id=200,
            rotation_id=rot_id,
            alias="main",
            status=RotationStatus.RUNNING,
        ),
    )
    bind_sql, _ = compile_pg(session.execute.await_args.args[0])
    assert "ORDER BY rotations.server_id ASC, rotations.channel_id ASC" in bind_sql


async def test_rotation_repo_create_update_delete_and_conflicts():
    session = make_mock_session()
    repo = SqlAlchemyRotationRepository(session)
    create_payload = CreateRotationInput(
        server_id=100,
        channel_id=200,
        name="Main",
        alias="main",
        created_by=1,
        role_id=300,
        curr_time=utc(6, 0),
    )

    created = await repo.create(create_payload)
    assert created.alias == "main"
    assert created.status is RotationStatus.STOPPED
    assert session.savepoint_entries == 1

    # Alias conflict
    session.flush = AsyncMock(
        side_effect=make_integrity_error(
            sqlstate=PG_UNIQUE_VIOLATION_SQLSTATE,
            constraint_name="uq_rotations_server_id_alias",
        )
    )
    with pytest.raises(RotationAliasAlreadyExistsError):
        await repo.create(create_payload)

    # Channel conflict looks up owner alias
    session.flush = AsyncMock(
        side_effect=make_integrity_error(
            sqlstate=PG_UNIQUE_VIOLATION_SQLSTATE,
            constraint_name="uq_rotations_server_id_channel_id",
        )
    )
    session.scalar.return_value = "other"
    with pytest.raises(RotationChannelAlreadyBoundError) as exc_info:
        await repo.create(create_payload)
    assert exc_info.value.owner_alias == "other"

    # Role conflict
    session.flush = AsyncMock(
        side_effect=make_integrity_error(
            sqlstate=PG_UNIQUE_VIOLATION_SQLSTATE,
            constraint_name="uq_rotations_server_role_id",
        )
    )
    with pytest.raises(RotationRoleAlreadyAssignedError):
        await repo.create(create_payload)

    # Update no-op fetches existing row (or raises not found)
    rotation = make_rotation()
    session.scalar.return_value = rotation
    unchanged = await repo.update(UpdateRotationInput(rotation_id=rotation.id, server_id=100, curr_time=utc(6, 5)))
    assert unchanged.id == rotation.id

    session.scalar.return_value = None
    with pytest.raises(RotationNotFoundError):
        await repo.update(UpdateRotationInput(rotation_id=rotation.id, server_id=100, curr_time=utc(6, 5)))

    # Partial update, delete, status, horizon, sticky message id
    session.scalar.return_value = rotation
    updated = await repo.update(
        UpdateRotationInput(
            rotation_id=rotation.id,
            server_id=100,
            name="Renamed",
            curr_time=utc(6, 10),
        )
    )
    assert updated.id == rotation.id
    upd_sql, _ = compile_pg(session.scalar.await_args.args[0])
    assert "UPDATE rotations SET" in upd_sql and "RETURNING rotations." in upd_sql

    deleted = await repo.delete(server_id=100, rotation_id=rotation.id)
    assert deleted.id == rotation.id
    del_sql, _ = compile_pg(session.scalar.await_args.args[0])
    assert "DELETE FROM rotations" in del_sql and "RETURNING rotations." in del_sql

    await repo.set_status(
        SetRotationStatusInput(
            rotation_id=rotation.id,
            server_id=100,
            status=RotationStatus.RUNNING,
            horizon_end_utc=utc(22, 0),
            started_at=utc(6, 0),
            curr_time=utc(6, 0),
        )
    )
    await repo.set_horizon_end_utc(
        SetRotationHorizonInput(
            rotation_id=rotation.id,
            server_id=100,
            horizon_end_utc=utc(23, 0),
            curr_time=utc(6, 15),
        )
    )
    await repo.set_sticky_message_id(
        server_id=100,
        rotation_id=rotation.id,
        sticky_message_id=999,
        curr_time=utc(6, 20),
    )
    with pytest.raises(ValueError, match="sticky_message_id"):
        await repo.set_sticky_message_id(
            server_id=100,
            rotation_id=rotation.id,
            sticky_message_id=0,
            curr_time=utc(6, 20),
        )

    # Update unique conflict translations (alias, channel with exclude_rotation_id, role)
    session.scalar.side_effect = make_integrity_error(
        sqlstate=PG_UNIQUE_VIOLATION_SQLSTATE,
        constraint_name="uq_rotations_server_id_alias",
    )
    with pytest.raises(RotationAliasAlreadyExistsError):
        await repo.update(
            UpdateRotationInput(rotation_id=rotation.id, server_id=100, alias="taken", curr_time=utc(6, 25))
        )

    session.scalar.side_effect = [
        make_integrity_error(
            sqlstate=PG_UNIQUE_VIOLATION_SQLSTATE,
            constraint_name="uq_rotations_server_id_channel_id",
        ),
        "owner",
    ]
    with pytest.raises(RotationChannelAlreadyBoundError) as upd_chan_exc:
        await repo.update(
            UpdateRotationInput(rotation_id=rotation.id, server_id=100, channel_id=201, curr_time=utc(6, 25))
        )
    assert upd_chan_exc.value.owner_alias == "owner"
    owner_sql, owner_params = compile_pg(session.scalar.await_args.args[0])
    assert "rotations.id !=" in owner_sql
    assert rotation.id in owner_params.values()

    session.scalar.side_effect = make_integrity_error(
        sqlstate=PG_UNIQUE_VIOLATION_SQLSTATE,
        constraint_name="uq_rotations_server_role_id",
    )
    with pytest.raises(RotationRoleAlreadyAssignedError):
        await repo.update(
            UpdateRotationInput(rotation_id=rotation.id, server_id=100, role_id=301, curr_time=utc(6, 25))
        )

    # Missing rotation paths raise RotationNotFoundError
    session.scalar.side_effect = None
    session.scalar.return_value = None
    with pytest.raises(RotationNotFoundError):
        await repo.delete(server_id=100, rotation_id=rotation.id)
    with pytest.raises(RotationNotFoundError):
        await repo.set_status(
            SetRotationStatusInput(
                rotation_id=rotation.id,
                server_id=100,
                status=RotationStatus.STOPPED,
                curr_time=utc(6, 30),
            )
        )
    with pytest.raises(RotationNotFoundError):
        await repo.set_horizon_end_utc(
            SetRotationHorizonInput(
                rotation_id=rotation.id,
                server_id=100,
                horizon_end_utc=utc(23, 0),
                curr_time=utc(6, 30),
            )
        )
    with pytest.raises(RotationNotFoundError):
        await repo.set_sticky_message_id(
            server_id=100,
            rotation_id=rotation.id,
            sticky_message_id=999,
            curr_time=utc(6, 30),
        )
