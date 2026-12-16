from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from data.party.constants import PartyAccess, PartyKind
from data.rotation.constants import RotationCheckinStatus, RotationStatus
from data.rotation.executors import teams_slots as teams_slots_executors
from data.rotation.executors.rotations import select_rotation_summary
from data.rotation.executors.teams_slots import (
    delete_rotation_slot_row,
    delete_rotation_team_row,
    insert_rotation_slot,
    insert_rotation_team,
    replace_rotation_slot_priorities,
    select_permanent_member_ids_in_set,
    select_rotation_slot,
    select_rotation_slots,
    select_rotation_slots_autocomplete,
    select_rotation_team_inspector,
    select_rotation_team_slots,
    select_rotation_teams,
    select_rotation_teams_autocomplete,
    update_rotation_slot_name,
    update_rotation_team_name,
)
from data.rotation.models import RotationSlot, RotationTeam
from data.rotation.types import (
    RotationSlotAutocompleteEntry,
    RotationSlotSummary,
    RotationSummary,
    RotationTeamAutocompleteEntry,
    RotationTeamInspectorSnapshot,
    RotationTeamSummary,
)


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


async def test_select_rotation_summary_populates_inline_slots_when_under_limit():
    rid = uuid4()
    tid = uuid4()
    sid1 = uuid4()
    sid2 = uuid4()
    now = datetime(2026, 12, 15, 10, 0, 0, tzinfo=UTC)
    session = _mock_session()

    summary_res = MagicMock()
    summary_res.one_or_none.return_value = SimpleNamespace(
        id=rid,
        server_id=111,
        name="Henesys",
        alias="hene",
        access=PartyAccess.PUBLIC,
        description=None,
        role_id=None,
        channel_id=555,
        status=RotationStatus.RUNNING,
        horizon_end_utc=now,
        sticky_message_id=None,
        started_at=now,
        member_count=3,
        leader_ids=[222],
        is_member=True,
    )
    teams_res = MagicMock()
    teams_res.all.return_value = [
        SimpleNamespace(
            id=tid,
            name="CH19",
            sort_order=1,
            slot_count=2,
            seeded_slot_count=1,
            active_slot_count=1,
        )
    ]
    slots_res = MagicMock()
    slots_res.all.return_value = [
        SimpleNamespace(
            id=sid1,
            team_id=tid,
            name="Top",
            sort_order=1,
            seeded_user_id=222,
            seeded_duration_seconds=3600,
            priority_count=2,
            active_user_id=222,
            active_checkin_status=RotationCheckinStatus.CONFIRMED,
        ),
        SimpleNamespace(
            id=sid2,
            team_id=tid,
            name="Bottom",
            sort_order=2,
            seeded_user_id=None,
            seeded_duration_seconds=None,
            priority_count=0,
            active_user_id=None,
            active_checkin_status=None,
        ),
    ]
    session.execute.side_effect = [summary_res, teams_res, slots_res]

    summary = await select_rotation_summary(
        session=session,
        server_id=111,
        rotation_id=rid,
        as_of_utc=now,
    )
    assert summary is not None
    assert summary.slot_count == 2
    assert summary.teams == (
        RotationTeamSummary(
            team_id=tid,
            name="CH19",
            sort_order=1,
            slot_count=2,
            seeded_slot_count=1,
            active_slot_count=1,
            slots=(
                RotationSlotSummary(
                    slot_id=sid1,
                    team_id=tid,
                    name="Top",
                    sort_order=1,
                    seeded_user_id=222,
                    seeded_duration_seconds=3600,
                    priority_count=2,
                    active_user_id=222,
                    active_checkin_status=RotationCheckinStatus.CONFIRMED,
                ),
                RotationSlotSummary(
                    slot_id=sid2,
                    team_id=tid,
                    name="Bottom",
                    sort_order=2,
                    seeded_user_id=None,
                    seeded_duration_seconds=None,
                    priority_count=0,
                    active_user_id=None,
                    active_checkin_status=None,
                ),
            ),
        ),
    )
    assert session.execute.await_count == 3


async def test_select_rotation_summary_omits_inline_slots_when_over_25():
    rid = uuid4()
    tid1 = uuid4()
    tid2 = uuid4()
    now = datetime(2026, 12, 15, 10, 0, 0, tzinfo=UTC)
    session = _mock_session()

    summary_res = MagicMock()
    summary_res.one_or_none.return_value = SimpleNamespace(
        id=rid,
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
        member_count=10,
        leader_ids=[222],
        is_member=False,
    )
    teams_res = MagicMock()
    teams_res.all.return_value = [
        SimpleNamespace(id=tid1, name="CH19", sort_order=1, slot_count=15, seeded_slot_count=3, active_slot_count=99),
        SimpleNamespace(id=tid2, name="CH20", sort_order=2, slot_count=11, seeded_slot_count=2, active_slot_count=99),
    ]
    session.execute.side_effect = [summary_res, teams_res]

    summary = await select_rotation_summary(
        session=session,
        server_id=111,
        rotation_id=rid,
        as_of_utc=now,
    )
    assert summary is not None
    assert summary.slot_count == 26
    assert session.execute.await_count == 2
    assert summary.teams[0].slots == ()
    assert summary.teams[0].seeded_slot_count == 3
    assert summary.teams[0].active_slot_count == 0
    assert summary.teams[1].slots == ()


async def test_select_rotation_teams_and_team_slots_and_slot_queries():
    rid = uuid4()
    tid = uuid4()
    sid = uuid4()
    now = datetime(2026, 12, 15, 10, 0, 0, tzinfo=UTC)
    session = _mock_session()

    teams_scalars = MagicMock()
    team_obj = RotationTeam(id=tid, rotation_id=rid, name="CH19")
    teams_scalars.all.return_value = [team_obj]
    session.scalars.return_value = teams_scalars

    teams = await select_rotation_teams(session=session, rotation_id=rid)
    assert teams == [team_obj]
    teams_sql, teams_params = _compile_pg(session.scalars.await_args.args[0])
    assert "FROM rotation_teams WHERE rotation_teams.rotation_id =" in teams_sql
    assert "ORDER BY rotation_teams.sort_order ASC, rotation_teams.id ASC" in teams_sql
    assert list(teams_params.values()) == [rid]

    session.scalar.return_value = RotationStatus.RUNNING
    slots_res = MagicMock()
    slots_res.all.return_value = [
        SimpleNamespace(
            id=sid,
            team_id=tid,
            name="Top",
            sort_order=1,
            seeded_user_id=None,
            seeded_duration_seconds=None,
            priority_count=1,
            active_user_id=333,
            active_checkin_status=RotationCheckinStatus.PENDING,
        )
    ]
    session.execute.return_value = slots_res
    team_slots = await select_rotation_team_slots(
        session=session,
        rotation_id=rid,
        team_id=tid,
        as_of_utc=now,
    )
    assert team_slots == [
        RotationSlotSummary(
            slot_id=sid,
            team_id=tid,
            name="Top",
            sort_order=1,
            priority_count=1,
            active_user_id=333,
            active_checkin_status=RotationCheckinStatus.PENDING,
        )
    ]
    team_slots_sql, _ = _compile_pg(session.execute.await_args.args[0])
    assert "LEFT OUTER JOIN rotation_shifts ON rotation_shifts.slot_id = rotation_slots.id" in team_slots_sql
    assert "rotation_slots.team_id =" in team_slots_sql

    await select_rotation_slots(session=session, rotation_id=rid)
    all_slots_sql, _ = _compile_pg(session.scalars.await_args.args[0])
    assert "FROM rotation_teams WHERE rotation_teams.rotation_id =" in all_slots_sql

    await select_rotation_slot(session=session, rotation_id=rid, slot_id=sid)
    one_slot_sql, one_slot_params = _compile_pg(session.scalar.await_args.args[0])
    assert "FROM rotation_slots WHERE rotation_slots.rotation_id = " in one_slot_sql
    assert "rotation_slots.id =" in one_slot_sql
    assert list(one_slot_params.values()) == [rid, sid]


async def test_select_rotation_teams_and_slots_autocomplete():
    tid = uuid4()
    sid = uuid4()
    rid = uuid4()
    session = _mock_session()

    assert await select_rotation_teams_autocomplete(session=session, server_id=111, channel_id=555, limit=0) == []
    assert await select_rotation_slots_autocomplete(session=session, server_id=111, channel_id=555, limit=0) == (0, [])

    team_rows = MagicMock()
    team_rows.all.return_value = [SimpleNamespace(team_id=tid, name="CH19", sort_order=1)]
    session.execute.return_value = team_rows

    team_entries = await select_rotation_teams_autocomplete(
        session=session,
        server_id=111,
        channel_id=555,
        query="100%_\\",
        limit=10,
        leader_user_id=222,
    )
    assert team_entries == [RotationTeamAutocompleteEntry(team_id=tid, name="CH19", sort_order=1)]
    team_ac_sql, team_ac_params = _compile_pg(session.execute.await_args.args[0])
    assert PartyKind.ROTATION in team_ac_params.values()
    assert "%100\\%\\_\\\\%" in team_ac_params.values()
    assert 222 in team_ac_params.values()
    assert "EXISTS" in team_ac_sql
    assert "party_leaders" in team_ac_sql
    assert "ILIKE" in team_ac_sql

    session.execute.reset_mock()
    rot_res = MagicMock()
    rot_res.one_or_none.return_value = None
    session.execute.return_value = rot_res
    assert await select_rotation_slots_autocomplete(
        session=session,
        server_id=111,
        channel_id=555,
        leader_user_id=222,
    ) == (0, [])
    slot_rot_sql, slot_rot_params = _compile_pg(session.execute.await_args.args[0])
    assert 222 in slot_rot_params.values()
    assert "party_leaders" in slot_rot_sql

    session.execute.reset_mock()
    rot_found = MagicMock()
    rot_found.one_or_none.return_value = SimpleNamespace(id=rid, team_count=2)
    slot_rows = MagicMock()
    slot_rows.all.return_value = [
        SimpleNamespace(
            slot_id=sid,
            team_id=tid,
            team_name="CH19",
            slot_name="Top",
            team_sort_order=1,
            slot_sort_order=1,
        )
    ]
    session.execute.side_effect = [rot_found, slot_rows]
    team_count, slot_entries = await select_rotation_slots_autocomplete(
        session=session,
        server_id=111,
        channel_id=555,
        query="ch19:top",
        limit=25,
    )
    assert team_count == 2
    assert slot_entries == [
        RotationSlotAutocompleteEntry(
            slot_id=sid,
            team_id=tid,
            team_name="CH19",
            slot_name="Top",
            team_sort_order=1,
            slot_sort_order=1,
        )
    ]
    slot_ac_sql, slot_ac_params = _compile_pg(session.execute.await_args_list[1].args[0])
    assert "%ch19:top%" in slot_ac_params.values()
    assert "rotation_teams.name ||" in slot_ac_sql


async def test_team_slot_and_priority_write_executors():
    rid = uuid4()
    tid = uuid4()
    sid = uuid4()
    now = datetime(2026, 12, 15, 10, 0, 0, tzinfo=UTC)
    session = _mock_session()

    team = RotationTeam(id=tid, rotation_id=rid, name="CH19")
    assert await insert_rotation_team(session=session, team=team) is team
    session.add.assert_called_once_with(team)
    session.flush.assert_awaited_once()

    update_res = MagicMock()
    update_res.rowcount = 1
    session.execute.return_value = update_res
    assert await update_rotation_team_name(session=session, rotation_id=rid, team_id=tid, name="CH20", curr_time=now)
    assert await delete_rotation_team_row(session=session, rotation_id=rid, team_id=tid)

    slot = RotationSlot(id=sid, rotation_id=rid, team_id=tid, name="Top")
    assert await insert_rotation_slot(session=session, slot=slot) is slot
    assert await update_rotation_slot_name(session=session, rotation_id=rid, slot_id=sid, name="Bot", curr_time=now)
    assert await delete_rotation_slot_row(session=session, rotation_id=rid, slot_id=sid)

    assert await select_permanent_member_ids_in_set(session=session, rotation_id=rid, user_ids=[]) == set()
    member_scalars = MagicMock()
    member_scalars.all.return_value = [222]
    session.scalars.return_value = member_scalars
    assert await select_permanent_member_ids_in_set(session=session, rotation_id=rid, user_ids=[222, 333, 222]) == {222}

    session.execute.reset_mock()
    await replace_rotation_slot_priorities(session=session, slot_id=sid, user_ids=[], curr_time=now)
    assert session.execute.await_count == 1
    clear_sql, clear_params = _compile_pg(session.execute.await_args.args[0])
    assert "DELETE FROM rotation_slot_priorities WHERE rotation_slot_priorities.slot_id =" in clear_sql
    assert list(clear_params.values()) == [sid]

    session.execute.reset_mock()
    await replace_rotation_slot_priorities(session=session, slot_id=sid, user_ids=[222, 333, 222], curr_time=now)
    assert session.execute.await_count == 2
    del_sql, _ = _compile_pg(session.execute.await_args_list[0].args[0])
    ins_sql, _ = _compile_pg(session.execute.await_args_list[1].args[0])
    assert "NOT IN" in del_sql
    assert "ON CONFLICT (slot_id, user_id) DO NOTHING" in ins_sql


async def test_select_rotation_team_inspector_handles_0_slots_vs_concurrent_deletes(monkeypatch):
    rid = uuid4()
    tid = uuid4()
    sid = uuid4()
    now = datetime(2026, 12, 15, 10, 0, 0, tzinfo=UTC)
    session = _mock_session()

    # 1. Missing rotation returns None.
    monkeypatch.setattr(teams_slots_executors, "select_rotation_summary", AsyncMock(return_value=None))
    assert (
        await select_rotation_team_inspector(
            session=session,
            server_id=111,
            team_id=tid,
            rotation_id=rid,
            as_of_utc=now,
        )
        is None
    )

    # 2. Inline summary reuses already-loaded slots without extra team slot queries.
    inline_slot = RotationSlotSummary(slot_id=sid, team_id=tid, name="Top", sort_order=1)
    inline_team = RotationTeamSummary(team_id=tid, name="CH19", sort_order=1, slot_count=1, slots=(inline_slot,))
    inline_summary = RotationSummary(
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
        teams=(inline_team,),
    )
    monkeypatch.setattr(teams_slots_executors, "select_rotation_summary", AsyncMock(return_value=inline_summary))
    snap = await select_rotation_team_inspector(session=session, server_id=111, team_id=tid, rotation_id=rid)
    assert snap == RotationTeamInspectorSnapshot(summary=inline_summary, team=inline_team, slots=(inline_slot,))

    # 3. Missing team in summary returns team=None.
    other_snap = await select_rotation_team_inspector(
        session=session,
        server_id=111,
        team_id=uuid4(),
        rotation_id=rid,
    )
    assert other_snap == RotationTeamInspectorSnapshot(summary=inline_summary, team=None, slots=())

    # 4. Compact summary (> 25 slots) distinguishes valid 0-slot team from concurrently deleted team.
    large_team = RotationTeamSummary(team_id=tid, name="CH19", sort_order=1, slot_count=0)
    other_large_team = RotationTeamSummary(team_id=uuid4(), name="CH20", sort_order=2, slot_count=26)
    compact_summary = RotationSummary(
        rotation_id=rid,
        server_id=111,
        name="Henesys",
        alias="hene",
        access=PartyAccess.PUBLIC,
        description=None,
        role_id=None,
        channel_id=555,
        status=RotationStatus.RUNNING,
        horizon_end_utc=None,
        sticky_message_id=None,
        started_at=now,
        leader_ids=(100,),
        member_count=1,
        teams=(large_team, other_large_team),
    )
    monkeypatch.setattr(teams_slots_executors, "select_rotation_summary", AsyncMock(return_value=compact_summary))

    # 4a. Existing 0-slot team -> outer join returns 1 row with slot_id=None -> valid team with slots=().
    zero_slot_res = MagicMock()
    zero_slot_res.all.return_value = [SimpleNamespace(team_row_id=tid, id=None)]
    session.execute.return_value = zero_slot_res
    zero_snap = await select_rotation_team_inspector(
        session=session,
        server_id=111,
        team_id=tid,
        rotation_id=rid,
        as_of_utc=now,
    )
    assert zero_snap == RotationTeamInspectorSnapshot(summary=compact_summary, team=large_team, slots=())
    checked_sql, _ = _compile_pg(session.execute.await_args.args[0])
    assert "LEFT OUTER JOIN rotation_slots" in checked_sql

    # 4b. Team deleted between summary and slot query -> 0 rows + rotation still exists -> team=None.
    missing_team_res = MagicMock()
    missing_team_res.all.return_value = []
    session.execute.return_value = missing_team_res
    monkeypatch.setattr(teams_slots_executors, "resolve_rotation_id", AsyncMock(return_value=rid))
    deleted_team_snap = await select_rotation_team_inspector(
        session=session,
        server_id=111,
        team_id=tid,
        rotation_id=rid,
        as_of_utc=now,
    )
    assert deleted_team_snap == RotationTeamInspectorSnapshot(
        summary=compact_summary,
        team=None,
        slots=(),
        missing_team_name="CH19",
    )

    # 4c. Rotation also deleted between queries -> returns None.
    monkeypatch.setattr(teams_slots_executors, "resolve_rotation_id", AsyncMock(return_value=None))
    assert (
        await select_rotation_team_inspector(
            session=session,
            server_id=111,
            team_id=tid,
            rotation_id=rid,
            as_of_utc=now,
        )
        is None
    )

    # 4d. Team slot count changed concurrently -> refreshes summary inside the same session.
    stale_team = RotationTeamSummary(team_id=tid, name="CH19", sort_order=1, slot_count=26)
    stale_summary = RotationSummary(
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
        teams=(stale_team,),
    )
    refreshed_team = RotationTeamSummary(team_id=tid, name="CH19", sort_order=1, slot_count=1, slots=(inline_slot,))
    refreshed_summary = RotationSummary(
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
        teams=(refreshed_team,),
    )
    slot_rows_res = MagicMock()
    slot_rows_res.all.return_value = [
        SimpleNamespace(
            team_row_id=tid,
            id=sid,
            team_id=tid,
            name="Top",
            sort_order=1,
            seeded_user_id=None,
            seeded_duration_seconds=None,
            priority_count=0,
            active_user_id=None,
            active_checkin_status=None,
        )
    ]
    session.execute.return_value = slot_rows_res
    monkeypatch.setattr(
        teams_slots_executors,
        "select_rotation_summary",
        AsyncMock(side_effect=[stale_summary, refreshed_summary]),
    )
    refreshed_snap = await select_rotation_team_inspector(
        session=session,
        server_id=111,
        team_id=tid,
        rotation_id=rid,
    )
    assert refreshed_snap == RotationTeamInspectorSnapshot(
        summary=refreshed_summary,
        team=refreshed_team,
        slots=(inline_slot,),
    )
