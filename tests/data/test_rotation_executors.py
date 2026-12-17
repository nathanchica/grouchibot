from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from data.party.constants import PartyAccess, PartyCategory, PartyKind, PartyMembershipType
from data.party.models import Party, PartyLeader, PartyMember
from data.rotation.constants import RotationCheckinStatus, RotationFillStatus, RotationStatus
from data.rotation.executors.common import (
    lock_rotation_for_update,
    resolve_rotation_id,
    select_channel_binding_by_channel_id,
    touch_rotation_updated_at,
)
from data.rotation.executors.roster import (
    clear_rotation_slot_seeds_for_user,
    count_rotation_members,
    delete_rotation_leader_rows,
    delete_rotation_member_row,
    delete_rotation_slot_priorities_for_user,
    insert_rotation_leader_rows,
    insert_rotation_member_rows,
    select_rotation_members_page,
    vacate_rotation_shifts_for_user,
    vacate_rotation_shifts_for_users,
)
from data.rotation.executors.rotations import (
    count_rotations,
    delete_rotation_row,
    insert_rotation,
    select_rotation,
    select_rotation_summary,
    select_rotations_page,
    update_rotation_party_row,
)
from data.rotation.models import Rotation, RotationTeam
from data.rotation.types import CachedChannelBinding, RotationListEntry, RotationSummary, RotationTeamSummary
from utils.types import UNSET


def _compile_pg(statement: object) -> tuple[str, dict[str, object]]:
    compiled = statement.compile(dialect=postgresql.dialect())  # type: ignore[attr-defined]
    return " ".join(str(compiled).split()), dict(compiled.params)


def _mock_session() -> MagicMock:
    session = MagicMock(spec=AsyncSession)
    session.scalar = AsyncMock()
    session.scalars = AsyncMock()
    session.execute = AsyncMock()
    session.flush = AsyncMock()
    session.add = MagicMock()
    session.expunge = MagicMock()
    return session


async def test_select_channel_binding_by_channel_id_compiles_and_maps():
    pid = uuid4()
    session = _mock_session()

    missing_res = MagicMock()
    missing_res.one_or_none.return_value = None
    session.execute.return_value = missing_res
    assert await select_channel_binding_by_channel_id(session=session, server_id=111, channel_id=555) is None
    sql, params = _compile_pg(session.execute.await_args.args[0])
    assert "FROM parties LEFT OUTER JOIN rotations ON rotations.id = parties.id" in sql
    assert "parties.server_id =" in sql
    assert "parties.channel_id =" in sql
    assert "parties.channel_id IS NOT NULL" in sql
    assert "parties.id !=" not in sql
    assert list(params.values()) == [111, 555]

    row = SimpleNamespace(
        server_id=111,
        channel_id=555,
        id=pid,
        party_kind=PartyKind.ROTATION,
        alias="hene",
        rotation_status=RotationStatus.RUNNING,
    )
    found_res = MagicMock()
    found_res.one_or_none.return_value = row
    session.execute.return_value = found_res
    binding = await select_channel_binding_by_channel_id(
        session=session,
        server_id=111,
        channel_id=555,
        exclude_party_id=pid,
    )
    assert binding == CachedChannelBinding(
        server_id=111,
        channel_id=555,
        party_id=pid,
        party_kind=PartyKind.ROTATION,
        alias="hene",
        rotation_status=RotationStatus.RUNNING,
    )
    excl_sql, excl_params = _compile_pg(session.execute.await_args.args[0])
    assert "parties.id !=" in excl_sql
    assert list(excl_params.values()) == [111, 555, pid]


async def test_select_rotation_and_resolve_rotation_id_lookup_paths():
    rid = uuid4()
    rotation = Rotation(
        id=rid,
        server_id=111,
        party_kind=PartyKind.ROTATION,
        status=RotationStatus.STOPPED,
    )
    session = _mock_session()
    session.scalar.return_value = rotation

    # By rotation_id without server_id
    loaded = await select_rotation(session=session, rotation_id=rid)
    assert loaded is rotation
    id_stmt = session.scalar.await_args.args[0]
    id_sql, id_params = _compile_pg(id_stmt)
    assert "FROM rotations JOIN parties ON parties.id = rotations.id" in id_sql
    assert "rotations.id =" in id_sql
    assert "rotations.server_id" not in id_sql.split("WHERE", 1)[1]
    assert id_stmt._execution_options.get("populate_existing") is True
    assert len(id_stmt._with_options) == 3
    assert list(id_params.values()) == [rid]

    # By (server_id, alias)
    session.scalar.reset_mock()
    await select_rotation(session=session, server_id=111, alias="hene")
    alias_sql, alias_params = _compile_pg(session.scalar.await_args.args[0])
    assert "parties.server_id =" in alias_sql
    assert "parties.alias =" in alias_sql
    assert "parties.party_kind =" in alias_sql
    assert list(alias_params.values()) == [111, "hene", PartyKind.ROTATION]

    # By (server_id, channel_id)
    session.scalar.reset_mock()
    await select_rotation(session=session, server_id=111, channel_id=555)
    chan_sql, chan_params = _compile_pg(session.scalar.await_args.args[0])
    assert "parties.server_id =" in chan_sql
    assert "parties.channel_id =" in chan_sql
    assert "parties.channel_id IS NOT NULL" in chan_sql
    assert "parties.party_kind =" in chan_sql
    assert list(chan_params.values()) == [111, 555, PartyKind.ROTATION]

    # Invalid selectors raise ValueError
    with pytest.raises(ValueError, match="One of rotation_id, alias, or channel_id"):
        await select_rotation(session=session, server_id=111)
    with pytest.raises(ValueError, match="Provide only one"):
        await select_rotation(session=session, server_id=111, rotation_id=rid, alias="hene")
    with pytest.raises(ValueError, match="server_id is required"):
        await select_rotation(session=session, alias="hene")
    with pytest.raises(ValueError, match="server_id is required"):
        await select_rotation(session=session, channel_id=555)

    # resolve_rotation_id
    session.scalar.reset_mock()
    session.scalar.return_value = rid
    assert await resolve_rotation_id(session=session, server_id=111, channel_id=555) == rid
    res_sql, res_params = _compile_pg(session.scalar.await_args.args[0])
    assert "SELECT rotations.id FROM rotations JOIN parties" in res_sql
    assert list(res_params.values()) == [111, 555, PartyKind.ROTATION]


async def test_select_rotation_summary_with_and_without_member_check():
    rid = uuid4()
    tid = uuid4()
    t0 = datetime(2026, 12, 14, 12, 0, 0)  # naive to verify ensure_utc_datetime normalization
    session = _mock_session()

    missing_res = MagicMock()
    missing_res.one_or_none.return_value = None
    session.execute.return_value = missing_res
    assert await select_rotation_summary(session=session, server_id=111, alias="missing") is None
    assert session.execute.await_count == 1

    session.execute.reset_mock()
    summary_res = MagicMock()
    summary_res.one_or_none.return_value = SimpleNamespace(
        id=rid,
        server_id=111,
        name="Henesys",
        alias="hene",
        access=PartyAccess.PUBLIC,
        description="24/7 grind",
        role_id=888,
        channel_id=555,
        status=RotationStatus.RUNNING,
        horizon_end_utc=t0 + timedelta(hours=24),
        sticky_message_id=777,
        started_at=t0,
        member_count=4,
        leader_ids=[222, 333],
        is_member=True,
    )
    teams_res = MagicMock()
    teams_res.all.return_value = [
        SimpleNamespace(id=tid, name="Team 1", sort_order=1, slot_count=3),
    ]
    slots_res = MagicMock()
    slots_res.all.return_value = []
    session.execute.side_effect = [summary_res, teams_res, slots_res]

    summary = await select_rotation_summary(
        session=session,
        server_id=111,
        channel_id=555,
        member_user_id=222,
    )
    assert summary == RotationSummary(
        rotation_id=rid,
        server_id=111,
        name="Henesys",
        alias="hene",
        access=PartyAccess.PUBLIC,
        description="24/7 grind",
        role_id=888,
        channel_id=555,
        status=RotationStatus.RUNNING,
        horizon_end_utc=(t0 + timedelta(hours=24)).replace(tzinfo=UTC),
        sticky_message_id=777,
        started_at=t0.replace(tzinfo=UTC),
        leader_ids=(222, 333),
        member_count=4,
        teams=(RotationTeamSummary(team_id=tid, name="Team 1", sort_order=1, slot_count=3),),
        is_member=True,
    )
    assert summary.team_count == 1
    assert summary.slot_count == 3

    summary_sql, summary_params = _compile_pg(session.execute.await_args_list[0].args[0])
    assert "EXISTS (SELECT" in summary_sql
    assert summary_sql.count("party_members.membership_type =") == 2
    assert list(summary_params.values()).count(PartyMembershipType.PERMANENT) == 2
    teams_sql, teams_params = _compile_pg(session.execute.await_args_list[1].args[0])
    assert "FROM rotation_teams WHERE rotation_teams.rotation_id =" in teams_sql
    assert "ORDER BY rotation_teams.sort_order ASC, rotation_teams.id ASC" in teams_sql
    assert list(teams_params.values()) == [rid]


async def test_count_and_select_rotations_page():
    rid = uuid4()
    session = _mock_session()

    assert await select_rotations_page(session=session, server_id=111, offset=0, limit=0) == []
    session.execute.assert_not_awaited()

    session.scalar.return_value = 2
    total = await count_rotations(
        session=session,
        server_id=111,
        alias_prefix="a_b%\\c",
        status=RotationStatus.RUNNING,
    )
    assert total == 2
    count_sql, count_params = _compile_pg(session.scalar.await_args.args[0])
    assert "FROM rotations JOIN parties ON parties.id = rotations.id" in count_sql
    assert "parties.party_kind =" in count_sql
    assert "parties.alias LIKE" in count_sql
    assert "ESCAPE '\\'" in count_sql
    assert "rotations.status =" in count_sql
    assert count_params["alias_1"] == "a\\_b\\%\\\\c%"
    assert count_params["status_1"] == RotationStatus.RUNNING

    page_res = MagicMock()
    page_res.all.return_value = [
        SimpleNamespace(
            id=rid,
            server_id=111,
            name="Henesys",
            alias="hene",
            access=PartyAccess.PUBLIC,
            channel_id=555,
            status=RotationStatus.STOPPED,
            team_count=1,
            slot_count=2,
            member_count=5,
            leader_ids=[222],
        )
    ]
    session.execute.return_value = page_res
    entries = await select_rotations_page(session=session, server_id=111, offset=0, limit=25)
    assert entries == [
        RotationListEntry(
            rotation_id=rid,
            server_id=111,
            name="Henesys",
            alias="hene",
            access=PartyAccess.PUBLIC,
            channel_id=555,
            status=RotationStatus.STOPPED,
            team_count=1,
            slot_count=2,
            member_count=5,
            leader_ids=(222,),
        )
    ]
    page_sql, page_params = _compile_pg(session.execute.await_args.args[0])
    assert "ORDER BY parties.alias ASC" in page_sql
    assert "party_members.membership_type =" in page_sql
    assert PartyMembershipType.PERMANENT in page_params.values()


async def test_count_and_select_rotation_members_page():
    rid = uuid4()
    session = _mock_session()

    assert await select_rotation_members_page(session=session, rotation_id=rid, offset=0, limit=0) == []
    session.scalars.assert_not_awaited()

    session.scalar.return_value = 3
    assert await count_rotation_members(session=session, rotation_id=rid) == 3
    count_sql, count_params = _compile_pg(session.scalar.await_args.args[0])
    assert "FROM party_members WHERE party_members.party_id =" in count_sql
    assert "party_members.membership_type =" in count_sql
    assert list(count_params.values()) == [rid, PartyMembershipType.PERMANENT]

    member = PartyMember(
        party_id=rid,
        user_id=222,
        membership_type=PartyMembershipType.PERMANENT,
    )
    scalars_res = MagicMock()
    scalars_res.all.return_value = [member]
    session.scalars.return_value = scalars_res

    leaders_first_rows = await select_rotation_members_page(
        session=session,
        rotation_id=rid,
        offset=0,
        limit=15,
        leaders_first=True,
    )
    assert leaders_first_rows == [member]
    lf_sql, lf_params = _compile_pg(session.scalars.await_args.args[0])
    assert "LEFT OUTER JOIN party_leaders" in lf_sql
    assert "party_members.membership_type =" in lf_sql
    assert PartyMembershipType.PERMANENT in lf_params.values()
    assert "ORDER BY CASE WHEN (party_leaders.user_id IS NOT NULL)" in lf_sql

    session.scalars.reset_mock()
    await select_rotation_members_page(
        session=session,
        rotation_id=rid,
        offset=0,
        limit=15,
        leaders_first=False,
    )
    plain_sql, _ = _compile_pg(session.scalars.await_args.args[0])
    assert "party_leaders" not in plain_sql
    assert "ORDER BY party_members.joined_at ASC, party_members.user_id ASC" in plain_sql


async def test_rotation_write_and_cleanup_executors():
    rid = uuid4()
    slot_id_1 = uuid4()
    slot_id_2 = uuid4()
    shift_id_active = uuid4()
    shift_id_future = uuid4()
    t0 = datetime(2026, 12, 14, 12, 0, 0, tzinfo=UTC)
    session = _mock_session()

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
        leaders=[],
        members=[],
    )
    rotation = Rotation(
        id=rid,
        server_id=111,
        party_kind=PartyKind.ROTATION,
        status=RotationStatus.STOPPED,
        party=party,
        teams=[RotationTeam(rotation_id=rid, name="Team 1")],
    )

    # lock_rotation_for_update
    session.scalar.return_value = rotation
    assert await lock_rotation_for_update(session=session, rotation_id=rid, server_id=111) is rotation
    lock_sql, _ = _compile_pg(session.scalar.await_args.args[0])
    assert "FOR UPDATE OF parties, rotations" in lock_sql

    # insert_rotation
    exec_res = MagicMock()
    exec_res.scalar_one.return_value = rotation
    session.execute.return_value = exec_res
    assert await insert_rotation(session=session, rotation=rotation) is rotation
    session.add.assert_called_once_with(rotation)
    session.flush.assert_awaited_once()

    # update_rotation_party_row
    session.execute.reset_mock()
    upd_res = MagicMock()
    upd_res.rowcount = 1
    session.execute.return_value = upd_res
    assert (
        await update_rotation_party_row(
            session=session,
            rotation_id=rid,
            server_id=111,
            curr_time=t0,
            name="Updated",
            channel_id=666,
            role_id=UNSET,
        )
        is True
    )
    upd_sql, upd_params = _compile_pg(session.execute.await_args.args[0])
    assert "UPDATE parties SET" in upd_sql
    assert "parties.party_kind =" in upd_sql
    assert upd_params["name"] == "Updated"
    assert upd_params["channel_id"] == 666

    # touch_rotation_updated_at with clear_sticky_message_id=True and touch_party=True
    session.execute.reset_mock()
    await touch_rotation_updated_at(
        session=session,
        rotation_id=rid,
        curr_time=t0,
        touch_party=True,
        clear_sticky_message_id=True,
    )
    assert session.execute.await_count == 2
    rot_touch_sql, rot_touch_params = _compile_pg(session.execute.await_args_list[0].args[0])
    assert "UPDATE rotations SET" in rot_touch_sql
    assert "sticky_message_id" in rot_touch_sql
    assert rot_touch_params["sticky_message_id"] is None

    # delete_rotation_row missing vs found
    session.scalar.return_value = None
    assert await delete_rotation_row(session=session, rotation_id=rid, server_id=111) is None

    session.scalar.return_value = rotation
    session.execute.reset_mock()
    deleted = await delete_rotation_row(session=session, rotation_id=rid, server_id=111)
    assert deleted is rotation
    assert session.expunge.call_count == 2
    del_sql, _ = _compile_pg(session.execute.await_args.args[0])
    assert "DELETE FROM parties WHERE" in del_sql
    assert "parties.party_kind =" in del_sql

    # insert/delete rotation members & leaders
    session.execute.reset_mock()
    await insert_rotation_member_rows(session=session, members=[])
    session.execute.assert_not_awaited()
    await insert_rotation_member_rows(
        session=session,
        members=[PartyMember(party_id=rid, user_id=333, joined_at=t0)],
    )
    ins_mem_sql, _ = _compile_pg(session.execute.await_args.args[0])
    assert "INSERT INTO party_members" in ins_mem_sql
    assert "ON CONFLICT (party_id, user_id) DO UPDATE SET" in ins_mem_sql

    del_mem_res = MagicMock()
    del_mem_res.rowcount = 1
    session.execute.return_value = del_mem_res
    assert await delete_rotation_member_row(session=session, rotation_id=rid, user_id=333) is True

    await insert_rotation_leader_rows(session=session, leaders=[])
    await insert_rotation_leader_rows(
        session=session,
        leaders=[PartyLeader(party_id=rid, user_id=333, promoted_at=t0)],
    )
    ins_lead_sql, _ = _compile_pg(session.execute.await_args.args[0])
    assert "INSERT INTO party_leaders" in ins_lead_sql

    assert await delete_rotation_leader_rows(session=session, rotation_id=rid, user_ids=[]) == []
    del_lead_res = MagicMock()
    del_lead_res.scalars.return_value.all.return_value = [444]
    session.execute.return_value = del_lead_res
    assert await delete_rotation_leader_rows(session=session, rotation_id=rid, user_ids=[333, 444, 333]) == [444]

    # delete_rotation_slot_priorities_for_user & clear_rotation_slot_seeds_for_user
    prio_res = MagicMock()
    prio_res.rowcount = 2
    session.execute.return_value = prio_res
    assert await delete_rotation_slot_priorities_for_user(session=session, rotation_id=rid, user_id=333) == 2
    prio_sql, _ = _compile_pg(session.execute.await_args.args[0])
    assert "DELETE FROM rotation_slot_priorities" in prio_sql

    seed_res = MagicMock()
    seed_res.scalars.return_value.all.return_value = [slot_id_1]
    session.execute.return_value = seed_res
    assert await clear_rotation_slot_seeds_for_user(
        session=session,
        rotation_id=rid,
        user_id=333,
        curr_time=t0,
    ) == [slot_id_1]
    seed_sql, seed_params = _compile_pg(session.execute.await_args.args[0])
    assert "UPDATE rotation_slots SET" in seed_sql
    assert seed_params["seeded_user_id"] is None
    assert seed_params["seeded_duration_seconds"] is None

    # vacate_rotation_shifts_for_user: empty result skips fill-request/shift writes
    session.execute.reset_mock()
    empty_select_res = MagicMock()
    empty_select_res.all.return_value = []
    session.execute.return_value = empty_select_res
    assert await vacate_rotation_shifts_for_user(session=session, rotation_id=rid, user_id=333, curr_time=t0) == []
    assert session.execute.await_count == 1

    # vacate_rotation_shifts_for_user: cancels active fill requests, truncates active shift, deletes future shift
    session.execute.reset_mock()
    shifts_select_res = MagicMock()
    shifts_select_res.all.return_value = [
        SimpleNamespace(
            id=shift_id_active,
            slot_id=slot_id_1,
            user_id=333,
            start_utc=t0 - timedelta(hours=1),
            end_utc=t0 + timedelta(hours=2),
            checkin_status=RotationCheckinStatus.CONFIRMED,
            checkin_message_id=9001,
        ),
        SimpleNamespace(
            id=shift_id_future,
            slot_id=slot_id_2,
            user_id=333,
            start_utc=t0 + timedelta(hours=4),
            end_utc=t0 + timedelta(hours=6),
            checkin_status=RotationCheckinStatus.PENDING,
            checkin_message_id=None,
        ),
    ]
    fill_cancel_res = MagicMock()
    active_update_res = MagicMock()
    future_delete_res = MagicMock()
    session.execute.side_effect = [shifts_select_res, fill_cancel_res, active_update_res, future_delete_res]
    vacated = await vacate_rotation_shifts_for_user(
        session=session,
        rotation_id=rid,
        user_id=333,
        curr_time=t0,
    )
    assert len(vacated) == 2
    assert vacated[0].shift_id == shift_id_active
    assert vacated[0].was_active is True
    assert vacated[0].vacated_start_utc == t0
    assert vacated[0].vacated_end_utc == t0 + timedelta(hours=2)
    assert vacated[0].checkin_status == RotationCheckinStatus.CONFIRMED
    assert vacated[0].checkin_message_id == 9001
    assert vacated[1].shift_id == shift_id_future
    assert vacated[1].was_active is False
    assert vacated[1].vacated_start_utc == t0 + timedelta(hours=4)

    cancel_fill_sql, cancel_fill_params = _compile_pg(session.execute.await_args_list[1].args[0])
    assert "UPDATE rotation_fill_requests SET" in cancel_fill_sql
    assert cancel_fill_params["status"] == RotationFillStatus.CANCELLED
    assert cancel_fill_params["shift_id"] is None
    assert cancel_fill_params["next_escalation_at"] is None
    assert cancel_fill_params["updated_at"] == t0
    assert cancel_fill_params["status_1"] == RotationFillStatus.ACTIVE
    assert set(cancel_fill_params["shift_id_1"]) == {shift_id_active, shift_id_future}

    upd_shift_sql, upd_shift_params = _compile_pg(session.execute.await_args_list[2].args[0])
    assert "UPDATE rotation_shifts SET" in upd_shift_sql
    assert upd_shift_params["end_utc"] == t0
    assert upd_shift_params["checkin_status"] == RotationCheckinStatus.NOT_REQUIRED

    del_shift_sql, del_shift_params = _compile_pg(session.execute.await_args_list[3].args[0])
    assert "DELETE FROM rotation_shifts WHERE" in del_shift_sql
    assert del_shift_params["id_1"] == [shift_id_future]

    # vacate_rotation_shifts_for_users: empty user_ids short-circuits with zero SQL queries
    session.execute.reset_mock()
    assert await vacate_rotation_shifts_for_users(session=session, rotation_id=rid, user_ids=(), curr_time=t0) == []
    assert session.execute.await_count == 0

    # vacate_rotation_shifts_for_users: deduplicates user_ids and queries via IN in one batch
    session.execute.reset_mock()
    session.execute.side_effect = None
    empty_batch_res = MagicMock()
    empty_batch_res.all.return_value = []
    session.execute.return_value = empty_batch_res
    assert (
        await vacate_rotation_shifts_for_users(
            session=session,
            rotation_id=rid,
            user_ids=(333, 444, 333),
            curr_time=t0,
        )
        == []
    )
    assert session.execute.await_count == 1
    batch_sql, batch_params = _compile_pg(session.execute.await_args.args[0])
    assert "rotation_shifts.user_id IN" in batch_sql
    assert batch_params["user_id_1"] == [333, 444]

    # vacate_rotation_shifts_for_users: normalizes non-UTC aware curr_time to UTC in SQL predicates
    session.execute.reset_mock()
    session.execute.return_value = empty_batch_res
    t0_est = t0.astimezone(timezone(timedelta(hours=-5)))
    assert (
        await vacate_rotation_shifts_for_users(session=session, rotation_id=rid, user_ids=(333,), curr_time=t0_est)
        == []
    )
    norm_sql, norm_params = _compile_pg(session.execute.await_args.args[0])
    assert "rotation_shifts.end_utc >" in norm_sql
    assert norm_params["end_utc_1"] == t0
