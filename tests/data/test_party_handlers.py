from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy.exc import IntegrityError

from data import client
from data.common.clock import freeze_time, override_clock, utc_now
from data.common.errors import DuplicateRecordError, PartyCapacityError, PartyLeaderCapacityError
from data.party import executors
from data.party.constants import (
    PARTY_MAX_LEADERS,
    PARTY_MAX_MEMBERS,
    PartyAccess,
    PartyCategory,
    PartyMembershipType,
)
from data.party.models import Party, PartyLeader, PartyMember
from data.party.mutations import (
    create_party,
    create_party_leaders,
    create_party_members,
    delete_expired_party_members,
    delete_party_leaders,
    delete_party_member,
    move_party_member,
    update_party,
    update_party_member,
)
from data.party.queries import get_parties, get_party, get_party_members, get_party_role_ids
from data.party.types import (
    CreatePartyMemberInput,
    ExpiredPartyMembers,
    PartyListEntry,
    PermanentMembership,
    TemporaryMembership,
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


def _make_party(
    *,
    now: datetime,
    alias: str = "boss1",
    leader_ids: list[int] | None = None,
    members: list[PartyMember] | None = None,
) -> Party:
    pid = uuid4()
    leaders = [PartyLeader(party_id=pid, user_id=uid, promoted_at=now) for uid in (leader_ids or [222])]
    return Party(
        id=pid,
        server_id=111,
        name="Boss Run",
        alias=alias,
        category=PartyCategory.BOSS,
        access=PartyAccess.PUBLIC,
        created_by=222,
        created_at=now,
        updated_at=now,
        leaders=leaders,
        members=members or [],
    )


async def test_party_query_handlers(monkeypatch: pytest.MonkeyPatch):
    t0 = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    party = _make_party(now=t0)
    select_party_mock = AsyncMock(return_value=party)
    monkeypatch.setattr(executors, "select_party", select_party_mock)

    with freeze_time(t0):
        assert await get_party(server_id="111", alias="  BOSS1 ") is party
    assert select_party_mock.await_args.kwargs["alias"] == "boss1"
    assert select_party_mock.await_args.kwargs["include_expired"] is False

    with pytest.raises(ValueError, match="not both"):
        await get_party(server_id=111, party_id=uuid4(), alias="boss1")
    with pytest.raises(ValueError, match="Either party_id or alias"):
        await get_party(server_id=111)

    # Impossible alias_prefix short-circuits before hitting executors
    count_mock = AsyncMock(return_value=1)
    monkeypatch.setattr(executors, "count_parties", count_mock)
    invalid_prefix_page = await get_parties(server_id=111, alias_prefix="not valid!")
    assert invalid_prefix_page.entries == ()
    assert invalid_prefix_page.total_count == 0
    count_mock.assert_not_awaited()

    # Invalid sibling filters still raise even when alias_prefix is impossible
    with pytest.raises(ValueError):
        await get_parties(server_id=111, alias_prefix="not valid!", member_user_id=0)
    with pytest.raises(ValueError):
        await get_parties(server_id=111, alias_prefix="not valid!", exclude_alias="bad!")

    # Explicit empty categories=[] returns an empty page instead of dropping filter
    empty_cat_page = await get_parties(server_id=111, categories=[])
    assert empty_cat_page.entries == ()
    assert empty_cat_page.total_count == 0
    count_mock.assert_not_awaited()

    entry = PartyListEntry(
        party_id=party.id,
        server_id=111,
        name="Boss Run",
        alias="boss1",
        category=PartyCategory.BOSS,
        access=PartyAccess.PUBLIC,
        member_count=1,
        leader_ids=(222,),
    )
    select_page_mock = AsyncMock(return_value=[entry])
    monkeypatch.setattr(executors, "select_parties_page", select_page_mock)
    page = await get_parties(server_id=111, categories=["boss", PartyCategory.BOSS], alias_prefix="bo")
    assert page.entries == (entry,)
    assert select_page_mock.await_args.kwargs["categories"] == [PartyCategory.BOSS]
    assert select_page_mock.await_args.kwargs["alias_prefix"] == "bo"

    # get_party_members returns None when party is missing
    monkeypatch.setattr(executors, "resolve_party_id", AsyncMock(return_value=None))
    assert await get_party_members(server_id=111, alias="boss1") is None

    # get_party_role_ids short-circuits on empty sequence
    role_ids_mock = AsyncMock(return_value=[999])
    monkeypatch.setattr(executors, "select_party_role_ids", role_ids_mock)
    assert await get_party_role_ids(server_id=111, role_ids=[]) == []
    role_ids_mock.assert_not_awaited()


async def test_create_and_update_party_translating_duplicates(monkeypatch: pytest.MonkeyPatch):
    t0 = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    insert_mock = AsyncMock(side_effect=lambda *, session, party: party)
    monkeypatch.setattr(executors, "insert_party", insert_mock)

    with freeze_time(t0):
        created = await create_party(
            server_id="111",
            name="  Boss   Run ",
            alias=" BOSS1 ",
            category="boss",
            creator_id="222",
            access="private",
            creator_bio="  tank  ",
        )
    assert created.name == "Boss Run"
    assert created.alias == "boss1"
    assert created.leader_ids == [222]
    assert created.members[0].bio == "tank"

    with pytest.raises(ValueError, match="reserved"):
        await create_party(server_id=111, name="X", alias="create", category="boss", creator_id=222)

    alias_dup = SimpleNamespace(sqlstate="23505", diag=SimpleNamespace(constraint_name="uq_parties_server_id_alias"))
    insert_mock.side_effect = IntegrityError("stmt", {}, alias_dup)  # type: ignore[arg-type]
    with pytest.raises(DuplicateRecordError, match="alias 'boss1'"):
        await create_party(server_id=111, name="X", alias="boss1", category="boss", creator_id=222)

    party = _make_party(now=t0)
    monkeypatch.setattr(executors, "lock_party_for_update", AsyncMock(return_value=party))
    monkeypatch.setattr(executors, "delete_expired_party_member_rows", AsyncMock(return_value=()))
    monkeypatch.setattr(executors, "update_party_row", AsyncMock(return_value=party))
    monkeypatch.setattr(executors, "select_party", AsyncMock(return_value=party))
    upd_res = await update_party(party_id=party.id, server_id=111, name="New Name")
    assert upd_res is not None
    assert upd_res.party is party
    assert upd_res.expired_entries == ()


async def test_member_and_leader_mutations(monkeypatch: pytest.MonkeyPatch):
    t0 = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    pid = uuid4()
    active_member = PartyMember(party_id=pid, user_id=222, joined_at=t0)
    party = Party(
        id=pid,
        server_id=111,
        name="Boss Run",
        alias="boss1",
        category=PartyCategory.BOSS,
        access=PartyAccess.PUBLIC,
        created_by=222,
        leaders=[PartyLeader(party_id=pid, user_id=222, promoted_at=t0)],
        members=[active_member],
    )

    monkeypatch.setattr(executors, "lock_party_for_update", AsyncMock(return_value=party))
    monkeypatch.setattr(executors, "delete_expired_party_member_rows", AsyncMock(return_value=()))
    insert_members_mock = AsyncMock(return_value=None)
    update_member_mock = AsyncMock(return_value=True)
    delete_member_mock = AsyncMock(return_value=True)
    insert_leaders_mock = AsyncMock(return_value=None)
    delete_leaders_mock = AsyncMock(return_value=[222])
    touch_mock = AsyncMock(return_value=None)
    monkeypatch.setattr(executors, "insert_party_member_rows", insert_members_mock)
    monkeypatch.setattr(executors, "update_party_member_row", update_member_mock)
    monkeypatch.setattr(executors, "delete_party_member_row", delete_member_mock)
    monkeypatch.setattr(executors, "insert_party_leader_rows", insert_leaders_mock)
    monkeypatch.setattr(executors, "delete_party_leader_rows", delete_leaders_mock)
    monkeypatch.setattr(executors, "touch_party_updated_at", touch_mock)
    monkeypatch.setattr(executors, "select_party", AsyncMock(return_value=party))

    with freeze_time(t0):
        res = await create_party_members(
            party_id=pid,
            server_id=111,
            members=[
                CreatePartyMemberInput(user_id=222),
                CreatePartyMemberInput(
                    user_id=333,
                    membership_type=PartyMembershipType.TEMPORARY,
                    expires_at=t0 + timedelta(minutes=30),
                ),
            ],
        )
    assert res is not None
    assert res.created_user_ids == (333,)
    assert res.skipped_user_ids == (222,)
    insert_members_mock.assert_awaited_once()

    # Capacity check
    full_party = Party(
        id=pid,
        server_id=111,
        name="Full",
        alias="full1",
        category=PartyCategory.BOSS,
        access=PartyAccess.PUBLIC,
        created_by=222,
        members=[PartyMember(party_id=pid, user_id=uid, joined_at=t0) for uid in range(1, PARTY_MAX_MEMBERS + 1)],
    )
    monkeypatch.setattr(executors, "lock_party_for_update", AsyncMock(return_value=full_party))
    with freeze_time(t0), pytest.raises(PartyCapacityError):
        await create_party_members(
            party_id=pid,
            server_id=111,
            members=[CreatePartyMemberInput(user_id=PARTY_MAX_MEMBERS + 99)],
        )

    monkeypatch.setattr(executors, "lock_party_for_update", AsyncMock(return_value=party))
    with freeze_time(t0):
        upd_perm = await update_party_member(
            party_id=pid,
            server_id=111,
            user_id=222,
            membership=PermanentMembership(),
            bio="healer",
        )
        assert upd_perm is not None and upd_perm.found is True
        assert update_member_mock.await_args.kwargs["membership_type"] == PartyMembershipType.PERMANENT
        assert update_member_mock.await_args.kwargs["expires_at"] is None
        assert update_member_mock.await_args.kwargs["bio"] == "healer"

        with pytest.raises(ValueError, match="in the future"):
            await update_party_member(
                party_id=pid,
                server_id=111,
                user_id=222,
                membership=TemporaryMembership(expires_at=t0),
            )

        del_res = await delete_party_member(party_id=pid, server_id=111, user_id=222)
        assert del_res is not None and del_res.deleted is True

        lead_res = await create_party_leaders(party_id=pid, server_id=111, user_ids=[222, 333])
        assert lead_res is not None
        assert lead_res.created_user_ids == (333,)
        assert lead_res.skipped_user_ids == (222,)

        dem_res = await delete_party_leaders(party_id=pid, server_id=111, user_ids=[222, 999])
        assert dem_res is not None
        assert dem_res.deleted_user_ids == (222,)
        assert dem_res.skipped_user_ids == (999,)

    # Leader capacity check
    full_leaders_party = Party(
        id=pid,
        server_id=111,
        name="Leaders",
        alias="lead1",
        category=PartyCategory.BOSS,
        access=PartyAccess.PUBLIC,
        created_by=222,
        leaders=[PartyLeader(party_id=pid, user_id=uid, promoted_at=t0) for uid in range(1, PARTY_MAX_LEADERS + 1)],
    )
    monkeypatch.setattr(executors, "lock_party_for_update", AsyncMock(return_value=full_leaders_party))
    with pytest.raises(PartyLeaderCapacityError):
        await create_party_leaders(party_id=pid, server_id=111, user_ids=[PARTY_MAX_LEADERS + 99])


async def test_move_party_member_and_delete_expired(monkeypatch: pytest.MonkeyPatch):
    t0 = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    from_party = _make_party(now=t0, alias="from1")
    to_party = _make_party(now=t0, alias="to1")
    from_party.members.append(PartyMember(party_id=from_party.id, user_id=555, joined_at=t0))

    with pytest.raises(ValueError, match="must be different"):
        await move_party_member(
            from_party_id=from_party.id,
            to_party_id=from_party.id,
            server_id=111,
            user_id=555,
        )

    monkeypatch.setattr(
        executors,
        "lock_parties_for_update",
        AsyncMock(return_value={from_party.id: from_party, to_party.id: to_party}),
    )
    monkeypatch.setattr(
        executors,
        "delete_expired_party_member_rows",
        AsyncMock(
            side_effect=[
                (),
                (
                    ExpiredPartyMembers(
                        server_id=111,
                        party_id=to_party.id,
                        alias=to_party.alias,
                        role_id=None,
                        user_ids=(555, 777),
                    ),
                ),
            ]
        ),
    )
    monkeypatch.setattr(executors, "delete_party_member_row", AsyncMock(return_value=True))
    monkeypatch.setattr(executors, "insert_party_member_rows", AsyncMock(return_value=None))
    monkeypatch.setattr(executors, "touch_party_updated_at", AsyncMock(return_value=None))
    monkeypatch.setattr(
        executors,
        "select_party",
        AsyncMock(side_effect=[from_party, to_party]),
    )

    with freeze_time(t0):
        move_res = await move_party_member(
            from_party_id=from_party.id,
            to_party_id=to_party.id,
            server_id=111,
            user_id=555,
        )
    assert move_res is not None
    assert move_res.removed_from_source is True
    assert move_res.added_to_destination is True
    # Destination expired entry excludes 555 since 555 was re-added as a permanent member
    assert len(move_res.expired_entries) == 1
    assert move_res.expired_entries[0].user_ids == (777,)

    prune_entry = ExpiredPartyMembers(
        server_id=111, party_id=from_party.id, alias="from1", role_id=None, user_ids=(1, 2)
    )
    monkeypatch.setattr(executors, "delete_expired_party_member_rows", AsyncMock(return_value=(prune_entry,)))
    pruned = await delete_expired_party_members(server_id="111")
    assert pruned.parties_updated == 1
    assert pruned.members_deleted == 2


async def test_update_party_pins_clock_across_executors_under_stepping_clock(monkeypatch: pytest.MonkeyPatch):
    t1 = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    t2 = datetime(2026, 12, 7, 12, 5, 0, tzinfo=UTC)
    ticks = iter([t1, t2])
    observed: list[datetime] = []
    party = _make_party(now=t1)

    async def _fake_prune(*, session, server_id=None, party_id=None):
        del session, server_id, party_id
        observed.append(utc_now())
        return ()

    async def _fake_update(*, session, party_id, server_id, **kwargs):
        del session, party_id, server_id, kwargs
        observed.append(utc_now())
        return party

    async def _fake_select(*, session, server_id=None, party_id=None, alias=None, include_expired=False):
        del session, server_id, party_id, alias, include_expired
        observed.append(utc_now())
        return party

    monkeypatch.setattr(executors, "lock_party_for_update", AsyncMock(return_value=party))
    monkeypatch.setattr(executors, "delete_expired_party_member_rows", AsyncMock(side_effect=_fake_prune))
    monkeypatch.setattr(executors, "update_party_row", AsyncMock(side_effect=_fake_update))
    monkeypatch.setattr(executors, "select_party", AsyncMock(side_effect=_fake_select))

    with override_clock(lambda: next(ticks)):
        updated = await update_party(party_id=party.id, server_id=111, name="Renamed")
        assert utc_now() == t2

    assert updated is not None
    assert updated.party is party
    assert observed == [t1, t1, t1]


async def test_party_mutations_surface_expired_entries_expire_session_skip_touch_and_sort_locks(
    monkeypatch: pytest.MonkeyPatch,
    _fake_client: MagicMock,
):
    t0 = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    pid = uuid4()
    active_member = PartyMember(party_id=pid, user_id=222, joined_at=t0)
    party = Party(
        id=pid,
        server_id=111,
        name="Boss Run",
        alias="boss1",
        category=PartyCategory.BOSS,
        access=PartyAccess.PUBLIC,
        created_by=222,
        leaders=[PartyLeader(party_id=pid, user_id=222, promoted_at=t0)],
        members=[active_member],
    )
    expired_entry = ExpiredPartyMembers(
        server_id=111,
        party_id=pid,
        alias="boss1",
        role_id=9001,
        user_ids=(777, 888),
    )

    monkeypatch.setattr(executors, "lock_party_for_update", AsyncMock(return_value=party))
    monkeypatch.setattr(executors, "delete_expired_party_member_rows", AsyncMock(return_value=(expired_entry,)))
    monkeypatch.setattr(executors, "update_party_row", AsyncMock(return_value=party))
    monkeypatch.setattr(executors, "insert_party_member_rows", AsyncMock(return_value=None))
    monkeypatch.setattr(executors, "update_party_member_row", AsyncMock(return_value=True))
    monkeypatch.setattr(executors, "delete_party_member_row", AsyncMock(return_value=True))
    monkeypatch.setattr(executors, "insert_party_leader_rows", AsyncMock(return_value=None))
    monkeypatch.setattr(executors, "delete_party_leader_rows", AsyncMock(return_value=[222]))
    touch_mock = AsyncMock(return_value=None)
    monkeypatch.setattr(executors, "touch_party_updated_at", touch_mock)
    monkeypatch.setattr(executors, "select_party", AsyncMock(return_value=party))

    with freeze_time(t0):
        # 1. update_party surfaces expired_entries and expires session before reload
        _fake_client.expire_all.reset_mock()
        u_res = await update_party(party_id=pid, server_id=111, name="Updated")
        assert u_res is not None and u_res.expired_entries == (expired_entry,)
        _fake_client.expire_all.assert_called_once_with()

        # 2. create_party_members filters re-added user 777 out of expired_entries and skips touch_party_updated_at
        _fake_client.expire_all.reset_mock()
        cm_res = await create_party_members(
            party_id=pid,
            server_id=111,
            members=[CreatePartyMemberInput(user_id=777)],
        )
        assert cm_res is not None
        assert cm_res.created_user_ids == (777,)
        assert len(cm_res.expired_entries) == 1
        assert cm_res.expired_entries[0].user_ids == (888,)
        _fake_client.expire_all.assert_called_once_with()

        # 3. update_party_member, delete_party_member, create_party_leaders, and
        # delete_party_leaders surface expired_entries
        um_res = await update_party_member(party_id=pid, server_id=111, user_id=222, bio="tank")
        assert um_res is not None and um_res.expired_entries == (expired_entry,)

        dm_res = await delete_party_member(party_id=pid, server_id=111, user_id=222)
        assert dm_res is not None and dm_res.expired_entries == (expired_entry,)

        cl_res = await create_party_leaders(party_id=pid, server_id=111, user_ids=[333])
        assert cl_res is not None and cl_res.expired_entries == (expired_entry,)

        dl_res = await delete_party_leaders(party_id=pid, server_id=111, user_ids=[222])
        assert dl_res is not None and dl_res.expired_entries == (expired_entry,)

        # None of those mutations called touch_party_updated_at because pruning already updated updated_at
        touch_mock.assert_not_awaited()

    # 4. move_party_member passes sorted party_ids to lock_parties_for_update
    from_party = _make_party(now=t0, alias="from2")
    to_party = _make_party(now=t0, alias="to2")
    # Ensure unsorted input order is sorted before locking
    unsorted_from, unsorted_to = (to_party, from_party) if from_party.id < to_party.id else (from_party, to_party)
    lock_many_mock = AsyncMock(return_value={unsorted_from.id: unsorted_from, unsorted_to.id: unsorted_to})
    monkeypatch.setattr(executors, "lock_parties_for_update", lock_many_mock)
    monkeypatch.setattr(executors, "delete_expired_party_member_rows", AsyncMock(return_value=()))

    with freeze_time(t0):
        mv_res = await move_party_member(
            from_party_id=unsorted_from.id,
            to_party_id=unsorted_to.id,
            server_id=111,
            user_id=555,
        )
    assert mv_res is not None
    assert lock_many_mock.await_args.kwargs["party_ids"] == sorted((unsorted_from.id, unsorted_to.id))
