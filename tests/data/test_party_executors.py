from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from data.party.constants import PartyAccess, PartyCategory, PartyKind, PartyMembershipType
from data.party.executors import (
    count_parties,
    count_party_members,
    delete_expired_party_member_rows,
    delete_party_leader_rows,
    delete_party_member_row,
    delete_party_row,
    insert_party,
    insert_party_leader_rows,
    insert_party_member_rows,
    lock_parties_for_update,
    lock_party_for_update,
    resolve_party_id,
    select_next_party_member_expiration,
    select_parties_page,
    select_party,
    select_party_alias_by_channel_id,
    select_party_members_page,
    select_party_role_ids,
    select_party_role_snapshot,
    select_party_summary,
    touch_party_updated_at,
    update_party_member_row,
    update_party_row,
)
from data.party.models import Party, PartyLeader, PartyMember
from data.party.types import ExpiredPartyMembers, PartyListEntry, PartyRoleSnapshot, PartySummary
from tests.data.helpers import compile_pg
from utils.types import UNSET


def _mock_session() -> MagicMock:
    session = MagicMock(spec=AsyncSession)
    session.scalar = AsyncMock()
    session.scalars = AsyncMock()
    session.execute = AsyncMock()
    session.flush = AsyncMock()
    session.add = MagicMock()
    session.expunge = MagicMock()
    return session


async def test_select_party_and_resolve_party_id_lookup_paths():
    curr_time = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    pid = uuid4()
    party = Party(
        id=pid,
        server_id=111,
        name="Boss Run",
        alias="boss1",
        category=PartyCategory.BOSS,
        access=PartyAccess.PUBLIC,
        created_by=222,
        leaders=[],
        members=[],
    )
    session = _mock_session()
    session.scalar.return_value = party

    # By party_id without server_id, active members only
    loaded = await select_party(session=session, curr_time=curr_time, party_id=pid, include_expired=False)
    assert loaded is party
    active_statement = session.scalar.await_args.args[0]
    active_sql, active_params = compile_pg(active_statement)
    assert "FROM parties WHERE parties.id =" in active_sql
    assert "parties.server_id" not in active_sql.split("WHERE", 1)[1]
    assert active_statement._execution_options.get("populate_existing") is True
    assert len(active_statement._with_options) == 2
    assert list(active_params.values()) == [pid]

    # By (server_id, alias) with include_expired=True
    session.scalar.reset_mock()
    await select_party(session=session, curr_time=curr_time, server_id=111, alias="boss1", include_expired=True)
    alias_statement = session.scalar.await_args.args[0]
    alias_sql, alias_params = compile_pg(alias_statement)
    assert "parties.server_id =" in alias_sql
    assert "parties.alias =" in alias_sql
    assert list(alias_params.values()) == [111, "boss1"]

    # Invalid selectors raise ValueError
    with pytest.raises(ValueError, match="server_id is required"):
        await select_party(session=session, curr_time=curr_time, alias="boss1")
    with pytest.raises(ValueError, match="Either party_id or alias"):
        await select_party(session=session, curr_time=curr_time, server_id=111)

    # resolve_party_id by party_id and by alias
    session.scalar.reset_mock()
    session.scalar.return_value = pid
    assert await resolve_party_id(session=session, server_id=111, party_id=pid) == pid
    resolve_id_sql, resolve_id_params = compile_pg(session.scalar.await_args.args[0])
    assert "SELECT parties.id FROM parties WHERE parties.id =" in resolve_id_sql
    assert "parties.server_id =" in resolve_id_sql
    assert list(resolve_id_params.values()) == [pid, 111]

    session.scalar.return_value = None
    assert await resolve_party_id(session=session, server_id=111, alias="missing") is None
    resolve_alias_sql, resolve_alias_params = compile_pg(session.scalar.await_args.args[0])
    assert "parties.server_id =" in resolve_alias_sql
    assert "parties.alias =" in resolve_alias_sql
    assert list(resolve_alias_params.values()) == [111, "missing"]

    # select_party_alias_by_channel_id without and with exclude_party_id
    session.scalar.reset_mock()
    session.scalar.return_value = None
    assert await select_party_alias_by_channel_id(session=session, server_id=111, channel_id=555) is None
    channel_sql, channel_params = compile_pg(session.scalar.await_args.args[0])
    assert "SELECT parties.alias FROM parties WHERE" in channel_sql
    assert "parties.server_id =" in channel_sql
    assert "parties.channel_id =" in channel_sql
    assert "parties.channel_id IS NOT NULL" in channel_sql
    assert "parties.id !=" not in channel_sql
    assert list(channel_params.values()) == [111, 555]

    session.scalar.return_value = "other"
    assert (
        await select_party_alias_by_channel_id(
            session=session,
            server_id=111,
            channel_id=555,
            exclude_party_id=pid,
        )
        == "other"
    )
    excl_sql, excl_params = compile_pg(session.scalar.await_args.args[0])
    assert "parties.channel_id IS NOT NULL" in excl_sql
    assert "parties.id !=" in excl_sql
    assert list(excl_params.values()) == [111, 555, pid]


async def test_count_parties_and_select_parties_page_filters_and_projection():
    curr_time = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    pid = uuid4()
    session = _mock_session()

    # Empty categories short-circuits without DB queries
    assert await count_parties(session=session, server_id=111, curr_time=curr_time, categories=[]) == 0
    assert (
        await select_parties_page(
            session=session, server_id=111, offset=0, limit=25, curr_time=curr_time, categories=[]
        )
        == []
    )
    assert await select_parties_page(session=session, server_id=111, offset=0, limit=0, curr_time=curr_time) == []
    session.scalar.assert_not_awaited()
    session.execute.assert_not_awaited()

    # count_parties with all filters including member + leader union and LIKE escaping
    session.scalar.return_value = 3
    total = await count_parties(
        session=session,
        server_id=111,
        curr_time=curr_time,
        categories=[PartyCategory.BOSS, PartyCategory.BOSS, PartyCategory.QUEST],
        alias_prefix="a_b%\\c",
        exclude_alias="skip1",
        member_user_id=222,
        leader_user_id=333,
    )
    assert total == 3
    count_statement = session.scalar.await_args.args[0]
    count_sql, count_params = compile_pg(count_statement)
    assert "SELECT count(*) AS count_1 FROM parties WHERE" in count_sql
    assert "parties.party_kind =" in count_sql
    assert "parties.category IN" in count_sql
    assert "parties.alias LIKE" in count_sql
    assert "ESCAPE '\\'" in count_sql
    assert "parties.alias !=" in count_sql
    assert "EXISTS (SELECT" in count_sql
    assert ") OR (EXISTS (SELECT" in count_sql
    assert count_params["party_kind_1"] == PartyKind.STANDARD
    assert count_params["category_1"] == [PartyCategory.BOSS, PartyCategory.QUEST]
    assert count_params["alias_1"] == "a\\_b\\%\\\\c%"
    assert count_params["alias_2"] == "skip1"

    # party_kind=PartyKind.ROTATION filters to rotation; party_kind=None omits the filter
    session.scalar.reset_mock()
    await count_parties(session=session, server_id=111, curr_time=curr_time, party_kind=PartyKind.ROTATION)
    rot_count_sql, rot_count_params = compile_pg(session.scalar.await_args.args[0])
    assert "parties.party_kind =" in rot_count_sql
    assert rot_count_params["party_kind_1"] == PartyKind.ROTATION

    session.scalar.reset_mock()
    await count_parties(session=session, server_id=111, curr_time=curr_time, party_kind=None)
    all_kind_sql, _ = compile_pg(session.scalar.await_args.args[0])
    assert "parties.party_kind" not in all_kind_sql

    # Member-only filter omits OR; leader-only omits party_members EXISTS
    session.scalar.reset_mock()
    session.scalar.return_value = 1
    await count_parties(session=session, server_id=111, curr_time=curr_time, member_user_id=222)
    member_only_sql, _ = compile_pg(session.scalar.await_args.args[0])
    assert "FROM party_members" in member_only_sql
    assert "FROM party_leaders" not in member_only_sql

    session.scalar.reset_mock()
    await count_parties(session=session, server_id=111, curr_time=curr_time, leader_user_id=333)
    leader_only_sql, _ = compile_pg(session.scalar.await_args.args[0])
    assert "FROM party_leaders" in leader_only_sql
    assert "FROM party_members" not in leader_only_sql

    # select_parties_page compiles array_agg(col ORDER BY ...) and maps rows (including NULL leader_ids)
    page_result = MagicMock()
    page_result.all.return_value = [
        SimpleNamespace(
            id=pid,
            server_id=111,
            name="Boss Run",
            alias="boss1",
            category=PartyCategory.BOSS,
            access=PartyAccess.PUBLIC,
            member_count=4,
            leader_ids=[222, 333],
        ),
        SimpleNamespace(
            id=uuid4(),
            server_id=111,
            name="Solo",
            alias="solo",
            category=PartyCategory.OTHER,
            access=PartyAccess.PRIVATE,
            member_count=None,
            leader_ids=None,
        ),
    ]
    session.execute.return_value = page_result
    entries = await select_parties_page(
        session=session,
        server_id=111,
        offset=10,
        limit=25,
        curr_time=curr_time,
    )
    assert entries[0] == PartyListEntry(
        party_id=pid,
        server_id=111,
        name="Boss Run",
        alias="boss1",
        category=PartyCategory.BOSS,
        access=PartyAccess.PUBLIC,
        member_count=4,
        leader_ids=(222, 333),
    )
    assert entries[1].member_count == 0
    assert entries[1].leader_ids == ()

    page_statement = session.execute.await_args.args[0]
    page_sql, page_params = compile_pg(page_statement)
    assert (
        "array_agg(party_leaders.user_id ORDER BY party_leaders.promoted_at ASC, "
        "party_leaders.sort_order ASC, party_leaders.user_id ASC)" in page_sql
    )
    assert "ORDER BY parties.alias ASC LIMIT %(param_1)s::INTEGER OFFSET %(param_2)s::INTEGER" in page_sql
    assert "parties.party_kind =" in page_sql
    assert page_params["party_kind_1"] == PartyKind.STANDARD
    assert page_params["param_1"] == 25
    assert page_params["param_2"] == 10

    session.execute.reset_mock()
    session.execute.return_value = page_result
    await select_parties_page(
        session=session,
        server_id=111,
        offset=0,
        limit=10,
        curr_time=curr_time,
        party_kind=None,
    )
    all_page_sql, _ = compile_pg(session.execute.await_args.args[0])
    assert "parties.party_kind" not in all_page_sql


async def test_select_party_summary_and_members_and_roles():
    curr_time = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    pid = uuid4()
    session = _mock_session()

    # select_party_summary missing -> None
    missing_summary_result = MagicMock()
    missing_summary_result.one_or_none.return_value = None
    session.execute.return_value = missing_summary_result
    assert await select_party_summary(session=session, server_id=111, curr_time=curr_time, alias="boss1") is None

    # select_party_summary matched (with channel_id set and unset)
    summary_result = MagicMock()
    summary_result.one_or_none.return_value = SimpleNamespace(
        id=pid,
        server_id=111,
        name="Boss Run",
        alias="boss1",
        category=PartyCategory.BOSS,
        access=PartyAccess.PRIVATE,
        description="Daily run",
        role_id=9001,
        channel_id=777,
        party_kind=PartyKind.STANDARD,
        member_count=2,
        leader_ids=[222],
    )
    session.execute.return_value = summary_result
    summary = await select_party_summary(session=session, server_id=111, curr_time=curr_time, party_id=pid)
    assert summary == PartySummary(
        party_id=pid,
        server_id=111,
        name="Boss Run",
        alias="boss1",
        category=PartyCategory.BOSS,
        access=PartyAccess.PRIVATE,
        description="Daily run",
        leader_ids=(222,),
        member_count=2,
        role_id=9001,
        channel_id=777,
        party_kind=PartyKind.STANDARD,
    )
    summary_sql, _ = compile_pg(session.execute.await_args.args[0])
    assert "parties.channel_id" in summary_sql
    assert "parties.party_kind" in summary_sql
    assert "array_agg(party_leaders.user_id ORDER BY" in summary_sql

    none_channel_summary_result = MagicMock()
    none_channel_summary_result.one_or_none.return_value = SimpleNamespace(
        id=pid,
        server_id=111,
        name="Boss Run",
        alias="boss1",
        category=PartyCategory.BOSS,
        access=PartyAccess.PRIVATE,
        description=None,
        role_id=None,
        channel_id=None,
        party_kind=PartyKind.ROTATION,
        member_count=1,
        leader_ids=[222],
    )
    session.execute.return_value = none_channel_summary_result
    none_channel_summary = await select_party_summary(session=session, server_id=111, curr_time=curr_time, party_id=pid)
    assert none_channel_summary is not None
    assert none_channel_summary.channel_id is None
    assert none_channel_summary.party_kind is PartyKind.ROTATION

    # count_party_members active vs include_expired
    session.scalar.return_value = 5
    assert await count_party_members(session=session, party_id=pid, curr_time=curr_time, include_expired=False) == 5
    active_count_sql, _ = compile_pg(session.scalar.await_args.args[0])
    assert "party_members.expires_at IS NULL OR party_members.expires_at >" in active_count_sql

    session.scalar.return_value = None
    assert await count_party_members(session=session, party_id=pid, curr_time=curr_time, include_expired=True) == 0
    all_count_sql, _ = compile_pg(session.scalar.await_args.args[0])
    assert "expires_at" not in all_count_sql

    # select_party_members_page leaders_first=True vs False and limit <= 0
    assert await select_party_members_page(session=session, party_id=pid, offset=0, limit=0, curr_time=curr_time) == []
    member = PartyMember(party_id=pid, user_id=222, joined_at=curr_time)
    scalars_result = MagicMock()
    scalars_result.all.return_value = [member]
    session.scalars.return_value = scalars_result

    members = await select_party_members_page(
        session=session,
        party_id=pid,
        offset=0,
        limit=15,
        curr_time=curr_time,
        include_expired=False,
        leaders_first=True,
    )
    assert members == [member]
    leaders_first_statement = session.scalars.await_args.args[0]
    lf_sql, _ = compile_pg(leaders_first_statement)
    assert "LEFT OUTER JOIN party_leaders" in lf_sql
    assert "ORDER BY CASE WHEN (party_leaders.user_id IS NOT NULL)" in lf_sql
    assert "party_members.joined_at ASC, party_members.user_id ASC" in lf_sql
    assert leaders_first_statement._execution_options.get("populate_existing") is True

    session.scalars.reset_mock()
    await select_party_members_page(
        session=session,
        party_id=pid,
        offset=15,
        limit=15,
        curr_time=curr_time,
        include_expired=True,
        leaders_first=False,
    )
    plain_sql, _ = compile_pg(session.scalars.await_args.args[0])
    assert "LEFT OUTER JOIN" not in plain_sql
    assert "expires_at" not in plain_sql.split("WHERE", 1)[1]
    assert "ORDER BY party_members.joined_at ASC, party_members.user_id ASC" in plain_sql

    # select_party_role_snapshot: None user_ids, empty user_ids, non-empty user_ids, missing party
    session.execute.reset_mock()
    snap_missing = MagicMock()
    snap_missing.one_or_none.return_value = None
    session.execute.return_value = snap_missing
    assert await select_party_role_snapshot(session=session, party_id=pid, server_id=111, curr_time=curr_time) is None

    snap_no_users = MagicMock()
    snap_no_users.one_or_none.return_value = SimpleNamespace(alias="boss1", role_id=9001, party_kind=PartyKind.STANDARD)
    session.execute.return_value = snap_no_users
    snapshot_empty = await select_party_role_snapshot(
        session=session, party_id=pid, server_id=111, curr_time=curr_time, user_ids=None
    )
    assert snapshot_empty == PartyRoleSnapshot(
        alias="boss1", role_id=9001, active_member_ids=frozenset(), party_kind=PartyKind.STANDARD
    )
    empty_snap_sql, _ = compile_pg(session.execute.await_args.args[0])
    assert "party_members" not in empty_snap_sql
    assert "parties.party_kind" in empty_snap_sql

    snap_with_users = MagicMock()
    snap_with_users.one_or_none.return_value = SimpleNamespace(
        alias="boss1", role_id=None, party_kind=PartyKind.ROTATION, active_member_ids=[222, 444]
    )
    session.execute.return_value = snap_with_users
    snapshot_users = await select_party_role_snapshot(
        session=session,
        party_id=pid,
        server_id=111,
        curr_time=curr_time,
        user_ids=[222, 333, 222, 444],
    )
    assert snapshot_users == PartyRoleSnapshot(
        alias="boss1", role_id=None, active_member_ids=frozenset({222, 444}), party_kind=PartyKind.ROTATION
    )
    snap_sql, snap_params = compile_pg(session.execute.await_args.args[0])
    assert "array_agg(party_members.user_id)" in snap_sql
    assert "parties.party_kind" in snap_sql
    assert snap_params["user_id_1"] == [222, 333, 444]

    # select_party_role_ids: empty list, ordered subset, all server role_ids
    session.scalars.reset_mock()
    assert await select_party_role_ids(session=session, server_id=111, role_ids=[]) == []
    session.scalars.assert_not_awaited()

    subset_result = MagicMock()
    subset_result.all.return_value = [10, 30]
    session.scalars.return_value = subset_result
    assert await select_party_role_ids(session=session, server_id=111, role_ids=[30, 20, 10, 30]) == [30, 10]
    subset_sql, _ = compile_pg(session.scalars.await_args.args[0])
    assert "parties.role_id IS NOT NULL" in subset_sql
    assert "parties.role_id IN" in subset_sql
    assert "party_kind" not in subset_sql

    all_roles_result = MagicMock()
    all_roles_result.all.return_value = [10, 20]
    session.scalars.return_value = all_roles_result
    assert await select_party_role_ids(session=session, server_id=111, role_ids=None) == [10, 20]
    all_roles_sql, _ = compile_pg(session.scalars.await_args.args[0])
    assert "ORDER BY parties.role_id ASC" in all_roles_sql
    assert "party_kind" not in all_roles_sql


async def test_locking_and_party_crud_executors():
    curr_time = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    id_low = uuid4()
    id_high = uuid4()
    if id_low > id_high:
        id_low, id_high = id_high, id_low

    party_low = Party(
        id=id_low,
        server_id=111,
        name="Low",
        alias="low",
        category=PartyCategory.BOSS,
        access=PartyAccess.PUBLIC,
        created_by=222,
        leaders=[],
        members=[],
    )
    party_high = Party(
        id=id_high,
        server_id=111,
        name="High",
        alias="high",
        category=PartyCategory.BOSS,
        access=PartyAccess.PUBLIC,
        created_by=222,
        leaders=[],
        members=[],
    )
    session = _mock_session()

    # lock_party_for_update
    session.scalar.return_value = party_low
    assert await lock_party_for_update(session=session, party_id=id_low, server_id=111) is party_low
    lock_one_statement = session.scalar.await_args.args[0]
    lock_one_sql, _ = compile_pg(lock_one_statement)
    assert lock_one_sql.endswith("FOR UPDATE")
    assert lock_one_statement._execution_options.get("populate_existing") is True
    assert len(lock_one_statement._with_options) == 2

    # lock_parties_for_update: empty short-circuit and deterministic sorted ORDER BY parties.id ASC FOR UPDATE
    assert await lock_parties_for_update(session=session, server_id=111, party_ids=[]) == {}
    session.scalars.assert_not_awaited()

    scalars_result = MagicMock()
    scalars_result.all.return_value = [party_low, party_high]
    session.scalars.return_value = scalars_result
    locked_map = await lock_parties_for_update(session=session, server_id=111, party_ids=[id_high, id_low, id_high])
    assert locked_map == {id_low: party_low, id_high: party_high}
    lock_many_statement = session.scalars.await_args.args[0]
    lock_many_sql, lock_many_params = compile_pg(lock_many_statement)
    assert "ORDER BY parties.id ASC FOR UPDATE" in lock_many_sql
    assert lock_many_params["id_1"] == [id_low, id_high]
    assert lock_many_statement._execution_options.get("populate_existing") is True
    assert len(lock_many_statement._with_options) == 2

    # insert_party: add -> flush -> execute(reload).scalar_one()
    events: list[str] = []
    reload_result = MagicMock()
    reload_result.scalar_one.return_value = party_low
    session.add.side_effect = lambda obj: events.append("add")

    async def _on_flush() -> None:
        events.append("flush")

    async def _on_execute(statement: object) -> MagicMock:
        events.append("execute")
        return reload_result

    session.flush.side_effect = _on_flush
    session.execute.side_effect = _on_execute
    inserted = await insert_party(session=session, party=party_low)
    assert inserted is party_low
    assert events == ["add", "flush", "execute"]
    reload_statement = session.execute.await_args.args[0]
    assert reload_statement._execution_options.get("populate_existing") is True
    assert len(reload_statement._with_options) == 2
    session.execute.side_effect = None

    # update_party_row: UNSET omitted, explicit None and int included
    session.scalar.reset_mock()
    session.scalar.return_value = party_low
    updated = await update_party_row(
        session=session,
        party_id=id_low,
        server_id=111,
        curr_time=curr_time,
        name="Renamed",
        alias=UNSET,
        description=None,
        role_id=None,
        channel_id=555,
    )
    assert updated is party_low
    upd_statement = session.scalar.await_args.args[0]
    upd_sql, upd_params = compile_pg(upd_statement)
    assert "UPDATE parties SET" in upd_sql
    assert "name=%(name)s" in upd_sql
    assert "description=%(description)s" in upd_sql
    assert "role_id=%(role_id)s" in upd_sql
    assert "channel_id=%(channel_id)s" in upd_sql
    assert "updated_at=%(updated_at)s" in upd_sql
    assert "alias=" not in upd_sql.split("RETURNING")[0]
    assert upd_params["name"] == "Renamed"
    assert upd_params["description"] is None
    assert upd_params["role_id"] is None
    assert upd_params["channel_id"] == 555
    assert upd_params["updated_at"] == curr_time
    assert upd_statement._execution_options.get("populate_existing") is True
    assert len(upd_statement._with_options) == 2

    # update_party_row with channel_id=UNSET omits channel_id, while channel_id=None clears it
    session.scalar.reset_mock()
    await update_party_row(
        session=session,
        party_id=id_low,
        server_id=111,
        curr_time=curr_time,
        name="No Channel Change",
    )
    unset_upd_sql, _ = compile_pg(session.scalar.await_args.args[0])
    assert "channel_id=" not in unset_upd_sql.split("RETURNING")[0]

    session.scalar.reset_mock()
    await update_party_row(
        session=session,
        party_id=id_low,
        server_id=111,
        curr_time=curr_time,
        channel_id=None,
    )
    clear_upd_sql, clear_upd_params = compile_pg(session.scalar.await_args.args[0])
    assert "channel_id=%(channel_id)s" in clear_upd_sql
    assert clear_upd_params["channel_id"] is None

    # delete_party_row: missing vs present (expunge before DELETE)
    session.scalar.reset_mock()
    session.execute.reset_mock()
    session.scalar.return_value = None
    assert await delete_party_row(session=session, party_id=id_low, server_id=111) is None
    session.expunge.assert_not_called()
    session.execute.assert_not_awaited()

    del_events: list[str] = []
    session.scalar.return_value = party_low
    session.expunge.side_effect = lambda obj: del_events.append("expunge")

    async def _on_del_execute(statement: object) -> MagicMock:
        del_events.append("delete")
        return MagicMock()

    session.execute.side_effect = _on_del_execute
    deleted = await delete_party_row(session=session, party_id=id_low, server_id=111)
    assert deleted is party_low
    assert del_events == ["expunge", "delete"]
    del_statement = session.execute.await_args.args[0]
    del_sql, _ = compile_pg(del_statement)
    assert "DELETE FROM parties WHERE parties.id =" in del_sql
    assert del_statement._execution_options.get("synchronize_session") is False


async def test_delete_expired_party_member_rows_and_child_executors():
    curr_time = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    pid1 = uuid4()
    pid2 = uuid4()
    if pid1 > pid2:
        pid1, pid2 = pid2, pid1

    # 1. No candidate locked parties -> returns () immediately
    session = _mock_session()
    empty_lock_res = MagicMock()
    empty_lock_res.all.return_value = []
    session.execute.return_value = empty_lock_res
    assert await delete_expired_party_member_rows(session=session, curr_time=curr_time) == ()
    assert session.execute.await_count == 1
    lock_sql, _ = compile_pg(session.execute.await_args.args[0])
    assert "ORDER BY parties.id ASC FOR UPDATE" in lock_sql
    assert "EXISTS (SELECT 1 FROM party_members" in lock_sql

    # 2. Locked parties exist, but 0 rows deleted -> returns () without UPDATE parties
    session.execute.reset_mock()
    lock_res = MagicMock()
    lock_res.all.return_value = [SimpleNamespace(id=pid1, server_id=111, alias="p1", role_id=None)]
    empty_del_res = MagicMock()
    empty_del_res.all.return_value = []
    session.execute.side_effect = [lock_res, empty_del_res]
    assert (
        await delete_expired_party_member_rows(session=session, curr_time=curr_time, server_id=111, party_id=pid1) == ()
    )
    assert session.execute.await_count == 2
    scoped_lock_sql, scoped_lock_params = compile_pg(session.execute.await_args_list[0].args[0])
    assert "parties.server_id =" in scoped_lock_sql
    assert "parties.id =" in scoped_lock_sql
    assert scoped_lock_params["server_id_1"] == 111
    assert scoped_lock_params["id_1"] == pid1

    # 3. Full 3-step cleanup: locks in UUID order, deletes expired, bumps updated_at only on affected parties
    session.execute.reset_mock()
    lock_both_res = MagicMock()
    lock_both_res.all.return_value = [
        SimpleNamespace(id=pid1, server_id=111, alias="p1", role_id=9001),
        SimpleNamespace(id=pid2, server_id=222, alias="p2", role_id=None),
    ]
    del_rows_res = MagicMock()
    del_rows_res.all.return_value = [
        SimpleNamespace(party_id=pid2, user_id=30),
        SimpleNamespace(party_id=pid1, user_id=20),
        SimpleNamespace(party_id=pid1, user_id=10),
    ]
    session.execute.side_effect = [lock_both_res, del_rows_res, MagicMock()]
    expired = await delete_expired_party_member_rows(session=session, curr_time=curr_time)
    assert expired == (
        ExpiredPartyMembers(server_id=111, party_id=pid1, alias="p1", role_id=9001, user_ids=(10, 20)),
        ExpiredPartyMembers(server_id=222, party_id=pid2, alias="p2", role_id=None, user_ids=(30,)),
    )
    assert session.execute.await_count == 3
    del_members_statement = session.execute.await_args_list[1].args[0]
    upd_parties_statement = session.execute.await_args_list[2].args[0]
    assert del_members_statement._execution_options.get("synchronize_session") is False
    assert "RETURNING party_members.party_id, party_members.user_id" in compile_pg(del_members_statement)[0]
    upd_parties_sql, upd_parties_params = compile_pg(upd_parties_statement)
    assert "UPDATE parties SET updated_at=" in upd_parties_sql
    assert upd_parties_statement._execution_options.get("synchronize_session") is False
    assert upd_parties_params["updated_at"] == curr_time
    assert upd_parties_params["id_1"] == [pid1, pid2]

    # 4. insert_party_member_rows, update_party_member_row, delete_party_member_row
    session.execute.reset_mock()
    session.execute.side_effect = None
    await insert_party_member_rows(session=session, members=[])
    session.execute.assert_not_awaited()

    member_row = PartyMember(
        party_id=pid1,
        user_id=222,
        membership_type=PartyMembershipType.TEMPORARY,
        bio="healer",
        joined_at=curr_time,
        expires_at=curr_time + timedelta(minutes=30),
    )
    await insert_party_member_rows(session=session, members=[member_row])
    ins_mem_sql, ins_mem_params = compile_pg(session.execute.await_args.args[0])
    assert "INSERT INTO party_members" in ins_mem_sql
    assert ins_mem_params["user_id_m0"] == 222
    assert ins_mem_params["membership_type_m0"] == PartyMembershipType.TEMPORARY

    session.execute.reset_mock()
    await insert_party_member_rows(session=session, members=[PartyMember(party_id=pid1, user_id=333)])
    default_mem_sql, default_mem_params = compile_pg(session.execute.await_args.args[0])
    assert "now()" in default_mem_sql
    assert default_mem_params["membership_type_m0"] is PartyMembershipType.PERMANENT
    assert "joined_at_m0" not in default_mem_params

    session.execute.reset_mock()
    assert await update_party_member_row(session=session, party_id=pid1, user_id=222) is False
    session.execute.assert_not_awaited()

    upd_mem_res = MagicMock()
    upd_mem_res.rowcount = 1
    session.execute.return_value = upd_mem_res
    assert (
        await update_party_member_row(
            session=session,
            party_id=pid1,
            user_id=222,
            membership_type=PartyMembershipType.PERMANENT,
            expires_at=None,
            bio=UNSET,
        )
        is True
    )
    upd_mem_statement = session.execute.await_args.args[0]
    upd_mem_sql, upd_mem_params = compile_pg(upd_mem_statement)
    assert "UPDATE party_members SET membership_type=" in upd_mem_sql
    assert "expires_at=" in upd_mem_sql
    assert "bio=" not in upd_mem_sql
    assert upd_mem_params["expires_at"] is None
    assert upd_mem_statement._execution_options.get("synchronize_session") is False

    del_mem_res = MagicMock()
    del_mem_res.rowcount = 0
    session.execute.return_value = del_mem_res
    assert await delete_party_member_row(session=session, party_id=pid1, user_id=222) is False
    del_mem_statement = session.execute.await_args.args[0]
    assert del_mem_statement._execution_options.get("synchronize_session") is False

    # 5. insert_party_leader_rows, delete_party_leader_rows, touch_party_updated_at
    session.execute.reset_mock()
    await insert_party_leader_rows(session=session, leaders=[])
    session.execute.assert_not_awaited()

    await insert_party_leader_rows(
        session=session,
        leaders=[PartyLeader(party_id=pid1, user_id=222, promoted_at=curr_time)],
    )
    ins_lead_sql, ins_lead_params = compile_pg(session.execute.await_args.args[0])
    assert "INSERT INTO party_leaders (party_id, user_id, promoted_at)" in ins_lead_sql
    assert ins_lead_params["user_id_m0"] == 222

    session.execute.reset_mock()
    await insert_party_leader_rows(session=session, leaders=[PartyLeader(party_id=pid1, user_id=333)])
    default_lead_sql, default_lead_params = compile_pg(session.execute.await_args.args[0])
    assert "now()" in default_lead_sql
    assert "promoted_at_m0" not in default_lead_params

    session.execute.reset_mock()
    assert await delete_party_leader_rows(session=session, party_id=pid1, user_ids=[]) == []
    session.execute.assert_not_awaited()

    del_lead_res = MagicMock()
    del_lead_res.scalars.return_value.all.return_value = [222, 444]
    session.execute.return_value = del_lead_res
    assert await delete_party_leader_rows(session=session, party_id=pid1, user_ids=[444, 333, 222, 444]) == [444, 222]
    del_lead_statement = session.execute.await_args.args[0]
    assert "RETURNING party_leaders.user_id" in compile_pg(del_lead_statement)[0]
    assert del_lead_statement._execution_options.get("synchronize_session") is False

    session.execute.reset_mock()
    await touch_party_updated_at(session=session, party_id=pid1, curr_time=curr_time)
    touch_statement = session.execute.await_args.args[0]
    touch_sql, touch_params = compile_pg(touch_statement)
    assert "UPDATE parties SET updated_at=" in touch_sql
    assert touch_statement._execution_options.get("synchronize_session") is False
    assert list(touch_params.values()) == [curr_time, pid1]


async def test_select_next_party_member_expiration():
    session = _mock_session()
    session.scalar.return_value = None
    assert await select_next_party_member_expiration(session=session) is None

    statement = session.scalar.await_args.args[0]
    sql, params = compile_pg(statement)
    assert "SELECT min(party_members.expires_at)" in sql
    assert "WHERE party_members.expires_at IS NOT NULL" in sql
    assert params == {}

    naive_dt = datetime(2026, 12, 7, 15, 30, 0)
    session.scalar.return_value = naive_dt
    assert await select_next_party_member_expiration(session=session) == datetime(2026, 12, 7, 15, 30, 0, tzinfo=UTC)

    pst_dt = datetime(2026, 12, 7, 7, 30, 0, tzinfo=timezone(timedelta(hours=-8)))
    session.scalar.return_value = pst_dt
    assert await select_next_party_member_expiration(session=session) == datetime(2026, 12, 7, 15, 30, 0, tzinfo=UTC)
