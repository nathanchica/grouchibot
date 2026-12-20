from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta, timezone
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError

from data import client
from data.common.errors import (
    DuplicateRecordError,
    PartyCapacityError,
    PartyChannelAlreadyAssignedError,
    PartyLeaderCapacityError,
)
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
    delete_party,
    delete_party_leaders,
    delete_party_member,
    move_party_member,
    update_party,
    update_party_member,
)
from data.party.queries import (
    get_next_party_member_expiration,
    get_parties,
    get_party,
    get_party_members,
    get_party_role_ids,
    get_party_role_snapshot,
    get_party_summary,
)
from data.party.types import (
    CreatePartyMemberInput,
    ExpiredPartyMembers,
    PartyListEntry,
    PartyRoleSnapshot,
    PartySummary,
    PermanentMembership,
    TemporaryMembership,
)
from data.party.validators import GetPartiesInput
from tests.data.helpers import FakePGError, await_kwargs
from utils.types import UNSET


class _StatefulFakeSession:
    def __init__(self) -> None:
        self.expired_all_calls: int = 0
        self.expired_object_ids: list[int] = []
        self.expire_all = MagicMock(side_effect=self._on_expire_all)
        self.expire = MagicMock(side_effect=self._on_expire)

    def _on_expire_all(self) -> None:
        self.expired_all_calls += 1

    def _on_expire(self, obj: object) -> None:
        self.expired_object_ids.append(id(obj))


@pytest.fixture(autouse=True)
def _fake_client(monkeypatch: pytest.MonkeyPatch) -> _StatefulFakeSession:
    fake_session = _StatefulFakeSession()

    @asynccontextmanager
    async def _fake_session_ctx() -> AsyncIterator[_StatefulFakeSession]:
        yield fake_session

    monkeypatch.setattr(client, "get_session", _fake_session_ctx)
    monkeypatch.setattr(client, "get_transaction", _fake_session_ctx)
    return fake_session


def _make_party(
    *,
    curr_time: datetime,
    alias: str = "boss1",
    leader_ids: list[int] | None = None,
    members: list[PartyMember] | None = None,
    channel_id: int | None = None,
) -> Party:
    pid = uuid4()
    leaders = [PartyLeader(party_id=pid, user_id=uid, promoted_at=curr_time) for uid in (leader_ids or [222])]
    return Party(
        id=pid,
        server_id=111,
        name="Boss Run",
        alias=alias,
        category=PartyCategory.BOSS,
        access=PartyAccess.PUBLIC,
        channel_id=channel_id,
        created_by=222,
        created_at=curr_time,
        updated_at=curr_time,
        leaders=leaders,
        members=members or [],
    )


async def test_party_query_handlers(monkeypatch: pytest.MonkeyPatch):
    t0 = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    party = _make_party(curr_time=t0)
    select_party_mock = AsyncMock(return_value=party)
    monkeypatch.setattr(executors, "select_party", select_party_mock)

    assert await get_party(curr_time=t0, server_id=111, alias="  BOSS1 ") is party
    assert await_kwargs(select_party_mock)["alias"] == "boss1"
    assert await_kwargs(select_party_mock)["curr_time"] == t0
    assert await_kwargs(select_party_mock)["include_expired"] is False

    with pytest.raises(ValueError, match="not both"):
        await get_party(curr_time=t0, server_id=111, party_id=uuid4(), alias="boss1")
    with pytest.raises(ValueError, match="Either party_id or alias"):
        await get_party(curr_time=t0, server_id=111)

    # Impossible alias_prefix short-circuits before hitting executors
    count_mock = AsyncMock(return_value=1)
    monkeypatch.setattr(executors, "count_parties", count_mock)
    invalid_prefix_page = await get_parties(server_id=111, curr_time=t0, alias_prefix="not valid!")
    assert invalid_prefix_page.entries == ()
    assert invalid_prefix_page.total_count == 0
    count_mock.assert_not_awaited()

    # Invalid sibling filters still raise even when alias_prefix is impossible
    with pytest.raises(ValueError):
        await get_parties(server_id=111, curr_time=t0, alias_prefix="not valid!", member_user_id=0)
    invalid_exclude_alias: Any = 123
    with pytest.raises(ValueError):
        await get_parties(server_id=111, curr_time=t0, alias_prefix="not valid!", exclude_alias=invalid_exclude_alias)

    # Blank or invalid exclude_alias strings normalize to None like alias_prefix
    count_mock.return_value = 0
    await get_parties(server_id=111, curr_time=t0, exclude_alias="   ")
    assert await_kwargs(count_mock)["exclude_alias"] is None
    await get_parties(server_id=111, curr_time=t0, exclude_alias="bad!")
    assert await_kwargs(count_mock)["exclude_alias"] is None
    count_mock.reset_mock()
    count_mock.return_value = 1

    # Explicit empty categories=[] returns an empty page instead of dropping filter
    empty_cat_page = await get_parties(server_id=111, curr_time=t0, categories=[])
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
    page = await get_parties(server_id=111, curr_time=t0, categories=["boss", PartyCategory.BOSS], alias_prefix="bo")
    assert page.entries == (entry,)
    assert await_kwargs(count_mock)["curr_time"] == t0
    assert await_kwargs(select_page_mock)["curr_time"] == t0
    assert await_kwargs(select_page_mock)["categories"] == [PartyCategory.BOSS]
    assert await_kwargs(select_page_mock)["alias_prefix"] == "bo"

    # get_party_members returns None when party is missing
    monkeypatch.setattr(executors, "resolve_party_id", AsyncMock(return_value=None))
    assert await get_party_members(server_id=111, curr_time=t0, alias="boss1") is None

    # get_party_role_ids short-circuits on empty sequence
    role_ids_mock = AsyncMock(return_value=[999])
    monkeypatch.setattr(executors, "select_party_role_ids", role_ids_mock)
    assert await get_party_role_ids(server_id=111, role_ids=[]) == []
    role_ids_mock.assert_not_awaited()


async def test_create_and_update_party_translating_duplicates(monkeypatch: pytest.MonkeyPatch):
    t0 = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    insert_mock = AsyncMock(side_effect=lambda *, session, party: party)
    monkeypatch.setattr(executors, "insert_party", insert_mock)

    created = await create_party(
        server_id=111,
        name="  Boss   Run ",
        alias=" BOSS1 ",
        category=PartyCategory.BOSS,
        creator_id=222,
        curr_time=t0,
        access=PartyAccess.PRIVATE,
        creator_bio="  tank  ",
        channel_id=555,
    )
    assert created.name == "Boss Run"
    assert created.alias == "boss1"
    assert created.channel_id == 555
    assert created.leader_ids == [222]
    assert created.created_at == t0
    assert created.updated_at == t0
    assert created.leaders[0].promoted_at == t0
    assert created.members[0].bio == "tank"
    assert created.members[0].joined_at == t0

    with pytest.raises(ValueError, match="reserved"):
        await create_party(
            server_id=111, name="X", alias="create", category=PartyCategory.BOSS, creator_id=222, curr_time=t0
        )

    alias_dup = FakePGError(sqlstate="23505", constraint_name="uq_parties_server_id_alias")
    insert_mock.side_effect = IntegrityError("stmt", {}, alias_dup)
    with pytest.raises(DuplicateRecordError, match="alias 'boss1'"):
        await create_party(
            server_id=111, name="X", alias="boss1", category=PartyCategory.BOSS, creator_id=222, curr_time=t0
        )

    channel_dup = FakePGError(
        sqlstate="23505",
        constraint_name="uq_parties_server_channel_id",
    )
    insert_mock.side_effect = IntegrityError("stmt", {}, channel_dup)
    with pytest.raises(PartyChannelAlreadyAssignedError) as create_chan_exc:
        await create_party(
            server_id=111,
            name="X",
            alias="boss2",
            category=PartyCategory.BOSS,
            creator_id=222,
            curr_time=t0,
            channel_id=555,
        )
    assert create_chan_exc.value.channel_id == 555
    assert create_chan_exc.value.owner_alias is None

    party = _make_party(curr_time=t0)
    monkeypatch.setattr(executors, "lock_party_for_update", AsyncMock(return_value=party))
    prune_mock = AsyncMock(return_value=())
    update_row_mock = AsyncMock(return_value=party)
    select_mock = AsyncMock(return_value=party)
    monkeypatch.setattr(executors, "delete_expired_party_member_rows", prune_mock)
    monkeypatch.setattr(executors, "update_party_row", update_row_mock)
    monkeypatch.setattr(executors, "select_party", select_mock)
    upd_res = await update_party(party_id=party.id, server_id=111, curr_time=t0, name="New Name")
    assert upd_res is not None
    assert upd_res.party is party
    assert upd_res.expired_entries == ()
    assert await_kwargs(prune_mock)["curr_time"] == t0
    assert await_kwargs(update_row_mock)["curr_time"] == t0
    assert await_kwargs(select_mock)["curr_time"] == t0


async def test_update_party_channel_id_assignment_clearing_and_conflicts(monkeypatch: pytest.MonkeyPatch):
    t0 = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    party = _make_party(curr_time=t0, channel_id=555)
    lock_mock = AsyncMock(return_value=party)
    prune_mock = AsyncMock(return_value=())
    conflict_lookup_mock = AsyncMock(return_value=None)
    update_row_mock = AsyncMock(return_value=party)
    select_mock = AsyncMock(return_value=party)

    monkeypatch.setattr(executors, "lock_party_for_update", lock_mock)
    monkeypatch.setattr(executors, "delete_expired_party_member_rows", prune_mock)
    monkeypatch.setattr(executors, "select_party_alias_by_channel_id", conflict_lookup_mock)
    monkeypatch.setattr(executors, "update_party_row", update_row_mock)
    monkeypatch.setattr(executors, "select_party", select_mock)

    # 1. Invalid channel_id is rejected by Pydantic before hitting DB executors
    bad_channel_ids: tuple[Any, ...] = (0, -5, True, "abc")
    for bad_channel_id in bad_channel_ids:
        with pytest.raises(ValidationError):
            await update_party(
                party_id=party.id,
                server_id=111,
                curr_time=t0,
                channel_id=bad_channel_id,
            )
    lock_mock.assert_not_awaited()

    # 2. Setting / replacing channel_id checks conflict excluding self and updates row
    updated = await update_party(party_id=party.id, server_id=111, curr_time=t0, channel_id=777)
    assert updated is not None and updated.party is party
    conflict_lookup_mock.assert_awaited_once()
    assert await_kwargs(conflict_lookup_mock)["server_id"] == 111
    assert await_kwargs(conflict_lookup_mock)["channel_id"] == 777
    assert await_kwargs(conflict_lookup_mock)["exclude_party_id"] == party.id
    assert await_kwargs(update_row_mock)["channel_id"] == 777

    # 3. Re-saving the same channel_id on the same party succeeds when conflict lookup excludes party.id
    conflict_lookup_mock.reset_mock()
    update_row_mock.reset_mock()
    re_saved = await update_party(party_id=party.id, server_id=111, curr_time=t0, channel_id=555)
    assert re_saved is not None and re_saved.party is party
    conflict_lookup_mock.assert_awaited_once()
    assert await_kwargs(conflict_lookup_mock)["channel_id"] == 555
    assert await_kwargs(conflict_lookup_mock)["exclude_party_id"] == party.id
    assert await_kwargs(update_row_mock)["channel_id"] == 555

    # 4. Clearing channel_id=None skips conflict lookup and forwards None to update_party_row
    conflict_lookup_mock.reset_mock()
    update_row_mock.reset_mock()
    cleared = await update_party(party_id=party.id, server_id=111, curr_time=t0, channel_id=None)
    assert cleared is not None and cleared.party is party
    conflict_lookup_mock.assert_not_awaited()
    assert await_kwargs(update_row_mock)["channel_id"] is None

    # 5. Leaving channel_id=UNSET skips conflict lookup and leaves channel_id UNSET
    conflict_lookup_mock.reset_mock()
    update_row_mock.reset_mock()
    renamed = await update_party(party_id=party.id, server_id=111, curr_time=t0, name="Renamed")
    assert renamed is not None
    conflict_lookup_mock.assert_not_awaited()
    assert await_kwargs(update_row_mock)["channel_id"] is UNSET

    # 6. No-op update with all fields UNSET and no expired members returns early without DB write
    conflict_lookup_mock.reset_mock()
    update_row_mock.reset_mock()
    noop = await update_party(party_id=party.id, server_id=111, curr_time=t0)
    assert noop is not None and noop.party is party and noop.expired_entries == ()
    conflict_lookup_mock.assert_not_awaited()
    update_row_mock.assert_not_awaited()

    # 7. Conflict with another party in the same server raises PartyChannelAlreadyAssignedError with owner_alias
    conflict_lookup_mock.return_value = "other"
    with pytest.raises(PartyChannelAlreadyAssignedError) as conflict_exc:
        await update_party(party_id=party.id, server_id=111, curr_time=t0, channel_id=888)
    assert conflict_exc.value.channel_id == 888
    assert conflict_exc.value.owner_alias == "other"
    update_row_mock.assert_not_awaited()

    # 8. Concurrent unique-index race translates uq_parties_server_channel_id with owner_alias=None
    conflict_lookup_mock.return_value = None
    channel_dup = FakePGError(
        sqlstate="23505",
        constraint_name="uq_parties_server_channel_id",
    )
    update_row_mock.side_effect = IntegrityError("stmt", {}, channel_dup)
    with pytest.raises(PartyChannelAlreadyAssignedError) as race_exc:
        await update_party(party_id=party.id, server_id=111, curr_time=t0, channel_id=888)
    assert race_exc.value.channel_id == 888
    assert race_exc.value.owner_alias is None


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
        curr_time=t0,
    )
    assert res is not None
    assert res.created_user_ids == (333,)
    assert res.skipped_user_ids == (222,)
    insert_members_mock.assert_awaited_once()
    assert await_kwargs(insert_members_mock)["members"][0].joined_at == t0
    assert await_kwargs(touch_mock)["curr_time"] == t0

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
    with pytest.raises(PartyCapacityError):
        await create_party_members(
            party_id=pid,
            server_id=111,
            members=[CreatePartyMemberInput(user_id=PARTY_MAX_MEMBERS + 99)],
            curr_time=t0,
        )

    monkeypatch.setattr(executors, "lock_party_for_update", AsyncMock(return_value=party))
    upd_perm = await update_party_member(
        party_id=pid,
        server_id=111,
        user_id=222,
        curr_time=t0,
        membership=PermanentMembership(),
        bio="healer",
    )
    assert upd_perm is not None and upd_perm.found is True
    assert await_kwargs(update_member_mock)["membership_type"] == PartyMembershipType.PERMANENT
    assert await_kwargs(update_member_mock)["expires_at"] is None
    assert await_kwargs(update_member_mock)["bio"] == "healer"
    assert await_kwargs(touch_mock)["curr_time"] == t0

    with pytest.raises(ValueError, match="in the future"):
        await update_party_member(
            party_id=pid,
            server_id=111,
            user_id=222,
            curr_time=t0,
            membership=TemporaryMembership(expires_at=t0),
        )

    del_res = await delete_party_member(party_id=pid, server_id=111, user_id=222, curr_time=t0)
    assert del_res is not None and del_res.deleted is True
    assert await_kwargs(touch_mock)["curr_time"] == t0

    lead_res = await create_party_leaders(party_id=pid, server_id=111, user_ids=[222, 333], curr_time=t0)
    assert lead_res is not None
    assert lead_res.created_user_ids == (333,)
    assert lead_res.skipped_user_ids == (222,)
    assert await_kwargs(insert_leaders_mock)["leaders"][0].promoted_at == t0
    assert await_kwargs(touch_mock)["curr_time"] == t0

    dem_res = await delete_party_leaders(party_id=pid, server_id=111, user_ids=[222, 999], curr_time=t0)
    assert dem_res is not None
    assert dem_res.deleted_user_ids == (222,)
    assert dem_res.skipped_user_ids == (999,)
    assert await_kwargs(touch_mock)["curr_time"] == t0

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
        await create_party_leaders(
            party_id=pid,
            server_id=111,
            user_ids=[PARTY_MAX_LEADERS + 99],
            curr_time=t0,
        )


async def test_move_party_member_and_delete_expired(monkeypatch: pytest.MonkeyPatch):
    t0 = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    from_party = _make_party(curr_time=t0, alias="from1")
    to_party = _make_party(curr_time=t0, alias="to1")
    from_party.members.append(PartyMember(party_id=from_party.id, user_id=555, joined_at=t0))

    with pytest.raises(ValueError, match="must be different"):
        await move_party_member(
            from_party_id=from_party.id,
            to_party_id=from_party.id,
            server_id=111,
            user_id=555,
            curr_time=t0,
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
    insert_members_mock = AsyncMock(return_value=None)
    monkeypatch.setattr(executors, "insert_party_member_rows", insert_members_mock)
    monkeypatch.setattr(executors, "touch_party_updated_at", AsyncMock(return_value=None))
    monkeypatch.setattr(
        executors,
        "select_party",
        AsyncMock(side_effect=[from_party, to_party]),
    )

    move_res = await move_party_member(
        from_party_id=from_party.id,
        to_party_id=to_party.id,
        server_id=111,
        user_id=555,
        curr_time=t0,
    )
    assert move_res is not None
    assert move_res.removed_from_source is True
    assert move_res.added_to_destination is True
    assert await_kwargs(insert_members_mock)["members"][0].joined_at == t0
    # Destination expired entry excludes 555 since 555 was re-added as a permanent member
    assert len(move_res.expired_entries) == 1
    assert move_res.expired_entries[0].user_ids == (777,)

    prune_entry = ExpiredPartyMembers(
        server_id=111, party_id=from_party.id, alias="from1", role_id=None, user_ids=(1, 2)
    )
    prune_mock = AsyncMock(return_value=(prune_entry,))
    monkeypatch.setattr(executors, "delete_expired_party_member_rows", prune_mock)
    pruned = await delete_expired_party_members(curr_time=t0, server_id=111)
    assert pruned.parties_updated == 1
    assert pruned.members_deleted == 2
    assert await_kwargs(prune_mock)["curr_time"] == t0


async def test_update_party_forwards_curr_time_consistently_across_executors(monkeypatch: pytest.MonkeyPatch):
    t1 = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    observed: list[datetime] = []
    party = _make_party(curr_time=t1)

    async def _fake_prune(*, session, curr_time, server_id=None, party_id=None):
        del session, server_id, party_id
        observed.append(curr_time)
        return ()

    async def _fake_update(*, session, party_id, server_id, curr_time, **kwargs):
        del session, party_id, server_id, kwargs
        observed.append(curr_time)
        return party

    async def _fake_select(*, session, curr_time, server_id=None, party_id=None, alias=None, include_expired=False):
        del session, server_id, party_id, alias, include_expired
        observed.append(curr_time)
        return party

    monkeypatch.setattr(executors, "lock_party_for_update", AsyncMock(return_value=party))
    monkeypatch.setattr(executors, "delete_expired_party_member_rows", AsyncMock(side_effect=_fake_prune))
    monkeypatch.setattr(executors, "update_party_row", AsyncMock(side_effect=_fake_update))
    monkeypatch.setattr(executors, "select_party", AsyncMock(side_effect=_fake_select))

    updated = await update_party(party_id=party.id, server_id=111, curr_time=t1, name="Renamed")

    assert updated is not None
    assert updated.party is party
    assert observed == [t1, t1, t1]


async def test_party_mutations_surface_expired_entries_expire_session_skip_touch_and_sort_locks(
    monkeypatch: pytest.MonkeyPatch,
    _fake_client: _StatefulFakeSession,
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

    # 1. update_party surfaces expired_entries and expires session before reload
    _fake_client.expire_all.reset_mock()
    u_res = await update_party(party_id=pid, server_id=111, curr_time=t0, name="Updated")
    assert u_res is not None and u_res.expired_entries == (expired_entry,)
    _fake_client.expire_all.assert_called_once_with()

    # 2. create_party_members filters re-added user 777 out of expired_entries and skips touch_party_updated_at
    _fake_client.expire_all.reset_mock()
    cm_res = await create_party_members(
        party_id=pid,
        server_id=111,
        members=[CreatePartyMemberInput(user_id=777)],
        curr_time=t0,
    )
    assert cm_res is not None
    assert cm_res.created_user_ids == (777,)
    assert len(cm_res.expired_entries) == 1
    assert cm_res.expired_entries[0].user_ids == (888,)
    _fake_client.expire_all.assert_called_once_with()

    # 3. update_party_member, delete_party_member, create_party_leaders, and
    # delete_party_leaders surface expired_entries
    um_res = await update_party_member(party_id=pid, server_id=111, user_id=222, curr_time=t0, bio="tank")
    assert um_res is not None and um_res.expired_entries == (expired_entry,)

    dm_res = await delete_party_member(party_id=pid, server_id=111, user_id=222, curr_time=t0)
    assert dm_res is not None and dm_res.expired_entries == (expired_entry,)

    cl_res = await create_party_leaders(party_id=pid, server_id=111, user_ids=[333], curr_time=t0)
    assert cl_res is not None and cl_res.expired_entries == (expired_entry,)

    dl_res = await delete_party_leaders(party_id=pid, server_id=111, user_ids=[222], curr_time=t0)
    assert dl_res is not None and dl_res.expired_entries == (expired_entry,)

    # None of those mutations called touch_party_updated_at because pruning already updated updated_at
    touch_mock.assert_not_awaited()

    # 4. move_party_member passes sorted party_ids to lock_parties_for_update
    from_party = _make_party(curr_time=t0, alias="from2")
    to_party = _make_party(curr_time=t0, alias="to2")
    # Ensure unsorted input order is sorted before locking
    unsorted_from, unsorted_to = (to_party, from_party) if from_party.id < to_party.id else (from_party, to_party)
    lock_many_mock = AsyncMock(return_value={unsorted_from.id: unsorted_from, unsorted_to.id: unsorted_to})
    monkeypatch.setattr(executors, "lock_parties_for_update", lock_many_mock)
    monkeypatch.setattr(executors, "delete_expired_party_member_rows", AsyncMock(return_value=()))

    mv_res = await move_party_member(
        from_party_id=unsorted_from.id,
        to_party_id=unsorted_to.id,
        server_id=111,
        user_id=555,
        curr_time=t0,
    )
    assert mv_res is not None
    assert await_kwargs(lock_many_mock)["party_ids"] == sorted((unsorted_from.id, unsorted_to.id))


async def test_move_party_member_selective_expire_and_capacity_short_circuit(
    monkeypatch: pytest.MonkeyPatch,
    _fake_client: _StatefulFakeSession,
):
    t0 = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    from_party = _make_party(curr_time=t0, alias="from3")
    to_party = _make_party(curr_time=t0, alias="to3")
    from_party.members.append(PartyMember(party_id=from_party.id, user_id=555, joined_at=t0))

    monkeypatch.setattr(executors, "delete_expired_party_member_rows", AsyncMock(return_value=()))
    delete_member_mock = AsyncMock(return_value=True)
    insert_members_mock = AsyncMock(return_value=None)
    touch_mock = AsyncMock(return_value=None)
    monkeypatch.setattr(executors, "delete_party_member_row", delete_member_mock)
    monkeypatch.setattr(executors, "insert_party_member_rows", insert_members_mock)
    monkeypatch.setattr(executors, "touch_party_updated_at", touch_mock)

    # 1. reload_from=False, reload_to=True (user absent from source, added to destination)
    _fake_client.expired_all_calls = 0
    _fake_client.expired_object_ids.clear()
    monkeypatch.setattr(
        executors,
        "lock_parties_for_update",
        AsyncMock(return_value={from_party.id: from_party, to_party.id: to_party}),
    )
    reloaded_to = _make_party(curr_time=t0, alias="to3")
    select_mock = AsyncMock(return_value=reloaded_to)
    monkeypatch.setattr(executors, "select_party", select_mock)

    res_add_only = await move_party_member(
        from_party_id=from_party.id,
        to_party_id=to_party.id,
        server_id=111,
        user_id=999,
        curr_time=t0,
    )
    assert res_add_only is not None
    assert res_add_only.removed_from_source is False
    assert res_add_only.added_to_destination is True
    assert res_add_only.from_party is from_party
    assert res_add_only.to_party is reloaded_to
    assert _fake_client.expired_all_calls == 0
    assert _fake_client.expired_object_ids == [id(to_party)]

    # 2. reload_from=True, reload_to=False (user in source AND already active in destination)
    _fake_client.expired_all_calls = 0
    _fake_client.expired_object_ids.clear()
    to_party.members.append(PartyMember(party_id=to_party.id, user_id=555, joined_at=t0))
    reloaded_from = _make_party(curr_time=t0, alias="from3")
    monkeypatch.setattr(executors, "select_party", AsyncMock(return_value=reloaded_from))

    res_remove_only = await move_party_member(
        from_party_id=from_party.id,
        to_party_id=to_party.id,
        server_id=111,
        user_id=555,
        curr_time=t0,
    )
    assert res_remove_only is not None
    assert res_remove_only.removed_from_source is True
    assert res_remove_only.added_to_destination is False
    assert res_remove_only.from_party is reloaded_from
    assert res_remove_only.to_party is to_party
    assert _fake_client.expired_all_calls == 0
    assert _fake_client.expired_object_ids == [id(from_party)]

    # 3. Destination at capacity raises PartyCapacityError BEFORE deleting from source
    full_to = _make_party(
        curr_time=t0,
        alias="fullto",
        members=[
            PartyMember(party_id=to_party.id, user_id=uid, joined_at=t0) for uid in range(1, PARTY_MAX_MEMBERS + 1)
        ],
    )
    monkeypatch.setattr(
        executors,
        "lock_parties_for_update",
        AsyncMock(return_value={from_party.id: from_party, full_to.id: full_to}),
    )
    delete_member_mock.reset_mock()
    touch_mock.reset_mock()
    with pytest.raises(PartyCapacityError):
        await move_party_member(
            from_party_id=from_party.id,
            to_party_id=full_to.id,
            server_id=111,
            user_id=PARTY_MAX_MEMBERS + 50,
            curr_time=t0,
        )
    delete_member_mock.assert_not_awaited()
    touch_mock.assert_not_awaited()


async def test_party_queries_validation_curr_time_and_edge_cases(monkeypatch: pytest.MonkeyPatch):
    expected_utc = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    naive = datetime(2026, 12, 7, 12, 0, 0)
    pst = datetime(2026, 12, 7, 4, 0, 0, tzinfo=timezone(timedelta(hours=-8)))
    pid = uuid4()
    party = _make_party(curr_time=expected_utc, leader_ids=[222, 333])
    party.members.append(PartyMember(party_id=party.id, user_id=222, joined_at=expected_utc))

    # Validation errors surface as ValidationError (not raw TypeError)
    invalid_members_set: Any = {CreatePartyMemberInput(user_id=222)}
    invalid_members_dict_list: Any = [{"user_id": 222}]
    invalid_expires_at: Any = "2026-12-08T00:00:00Z"
    invalid_curr_time: Any = "bad"
    with pytest.raises(ValidationError):
        await create_party_members(
            party_id=pid,
            server_id=111,
            members=invalid_members_set,
            curr_time=expected_utc,
        )
    with pytest.raises(ValidationError):
        await create_party_members(
            party_id=pid,
            server_id=111,
            members=invalid_members_dict_list,
            curr_time=expected_utc,
        )
    with pytest.raises(ValidationError):
        await update_party_member(
            party_id=pid,
            server_id=111,
            user_id=222,
            curr_time=expected_utc,
            membership=TemporaryMembership(expires_at=invalid_expires_at),
        )
    with pytest.raises(ValidationError):
        await get_party(curr_time=invalid_curr_time, server_id=111, alias="boss1")

    # get_party_summary, get_party_role_snapshot, and delete_party normalize curr_time & delegate
    summary = PartySummary(
        party_id=party.id,
        server_id=111,
        name="Boss Run",
        alias="boss1",
        category=PartyCategory.BOSS,
        access=PartyAccess.PUBLIC,
        description=None,
        leader_ids=(222, 333),
        member_count=1,
        channel_id=777,
    )
    summary_mock = AsyncMock(return_value=summary)
    snapshot = PartyRoleSnapshot(alias="boss1", role_id=9001, active_member_ids=frozenset({222}))
    snapshot_mock = AsyncMock(return_value=snapshot)
    delete_party_mock = AsyncMock(return_value=party)
    monkeypatch.setattr(executors, "select_party_summary", summary_mock)
    monkeypatch.setattr(executors, "select_party_role_snapshot", snapshot_mock)
    monkeypatch.setattr(executors, "delete_party_row", delete_party_mock)

    loaded_summary = await get_party_summary(server_id=111, curr_time=naive, alias=" BOSS1 ")
    assert loaded_summary is summary
    assert loaded_summary is not None and loaded_summary.channel_id == 777
    assert await_kwargs(summary_mock)["curr_time"] == expected_utc

    assert await get_party_role_snapshot(party_id=party.id, server_id=111, curr_time=pst, user_ids=[222]) is snapshot
    assert await_kwargs(snapshot_mock)["curr_time"] == expected_utc

    assert await delete_party(party_id=party.id, server_id=111) is party
    delete_party_mock.assert_awaited_once()

    # Naive/non-UTC curr_time works cleanly in create_party_members and update_party_member
    monkeypatch.setattr(executors, "lock_party_for_update", AsyncMock(return_value=party))
    monkeypatch.setattr(executors, "delete_expired_party_member_rows", AsyncMock(return_value=()))
    monkeypatch.setattr(executors, "insert_party_member_rows", AsyncMock(return_value=None))
    monkeypatch.setattr(executors, "touch_party_updated_at", AsyncMock(return_value=None))
    monkeypatch.setattr(executors, "select_party", AsyncMock(return_value=party))

    added = await create_party_members(
        party_id=party.id,
        server_id=111,
        members=[
            CreatePartyMemberInput(
                user_id=444,
                membership_type=PartyMembershipType.TEMPORARY,
                expires_at=datetime(2026, 12, 7, 12, 30, 0),
            )
        ],
        curr_time=pst,
    )
    assert added is not None and added.created_user_ids == (444,)

    # update_party_member: expires_at <= joined_at raises ValueError even if > curr_time
    with pytest.raises(ValueError, match="after joined_at"):
        await update_party_member(
            party_id=party.id,
            server_id=111,
            user_id=222,
            curr_time=expected_utc - timedelta(hours=2),
            membership=TemporaryMembership(expires_at=expected_utc - timedelta(minutes=1)),
        )

    # update_party_member: reflects updated=False in result.found
    monkeypatch.setattr(executors, "update_party_member_row", AsyncMock(return_value=False))
    not_updated = await update_party_member(
        party_id=party.id,
        server_id=111,
        user_id=222,
        curr_time=expected_utc,
        bio="tank",
    )
    assert not_updated is not None and not_updated.found is False

    # delete_party_leaders: skipped_user_ids partitions all input IDs when executor deletes subset
    monkeypatch.setattr(executors, "delete_party_leader_rows", AsyncMock(return_value=[222]))
    partial_demote = await delete_party_leaders(
        party_id=party.id,
        server_id=111,
        user_ids=[222, 333, 999],
        curr_time=expected_utc,
    )
    assert partial_demote is not None
    assert partial_demote.deleted_user_ids == (222,)
    assert partial_demote.skipped_user_ids == (333, 999)


async def test_get_next_party_member_expiration_delegates_to_executor(monkeypatch: pytest.MonkeyPatch):
    expected = datetime(2026, 12, 7, 15, 30, 0, tzinfo=UTC)
    next_mock = AsyncMock(return_value=expected)
    monkeypatch.setattr(executors, "select_next_party_member_expiration", next_mock)

    assert await get_next_party_member_expiration() == expected
    next_mock.assert_awaited_once()

    next_mock.reset_mock()
    next_mock.return_value = None
    assert await get_next_party_member_expiration() is None
    next_mock.assert_awaited_once()


async def test_standard_party_channel_mutations_sync_rotation_channel_cache(
    monkeypatch: pytest.MonkeyPatch,
):
    from data.common.errors import mark_commit_ambiguous
    from data.party.constants import PartyKind
    from data.rotation.cache import (
        clear_rotation_channel_cache,
        get_cached_channel_binding,
        load_rotation_channel_cache,
        lookup_cached_channel_binding,
        peek_cached_channel_binding,
    )
    from data.rotation.executors import common as rotation_common_executors

    clear_rotation_channel_cache()
    t0 = datetime(2026, 12, 14, 12, 0, 0, tzinfo=UTC)
    monkeypatch.setattr(rotation_common_executors, "select_all_channel_bindings", AsyncMock(return_value=[]))
    assert await load_rotation_channel_cache() == 0

    monkeypatch.setattr(executors, "insert_party", AsyncMock(side_effect=lambda *, session, party: party))

    # Creating a party without a channel_id does not add a channel binding
    no_chan = await create_party(
        server_id=111,
        name="No Channel",
        alias="nochan",
        category=PartyCategory.BOSS,
        creator_id=222,
        curr_time=t0,
    )
    assert no_chan.party_kind is PartyKind.STANDARD
    assert lookup_cached_channel_binding(server_id=111, channel_id=555) == (True, None)

    # Creating a party with channel_id writes through to the channel cache
    with_chan = await create_party(
        server_id=111,
        name="With Channel",
        alias="chan1",
        category=PartyCategory.BOSS,
        creator_id=222,
        curr_time=t0,
        channel_id=555,
    )
    created_binding = peek_cached_channel_binding(server_id=111, channel_id=555)
    assert created_binding is not None
    assert created_binding.party_id == with_chan.id
    assert created_binding.party_kind is PartyKind.STANDARD
    assert created_binding.alias == "chan1"

    # Moving channel and renaming alias on update_party writes through
    moved_party = Party(
        id=with_chan.id,
        server_id=111,
        name="With Channel",
        alias="chan2",
        category=PartyCategory.BOSS,
        access=PartyAccess.PUBLIC,
        party_kind=PartyKind.STANDARD,
        channel_id=556,
        created_by=222,
        created_at=t0,
        updated_at=t0,
        leaders=[],
        members=[],
    )
    monkeypatch.setattr(executors, "lock_party_for_update", AsyncMock(return_value=with_chan))
    monkeypatch.setattr(executors, "delete_expired_party_member_rows", AsyncMock(return_value=()))
    monkeypatch.setattr(executors, "select_party_alias_by_channel_id", AsyncMock(return_value=None))
    monkeypatch.setattr(executors, "update_party_row", AsyncMock(return_value=moved_party))
    monkeypatch.setattr(executors, "select_party", AsyncMock(return_value=moved_party))

    await update_party(party_id=with_chan.id, server_id=111, curr_time=t0, alias="chan2", channel_id=556)
    assert peek_cached_channel_binding(server_id=111, channel_id=555) is None
    moved_binding = peek_cached_channel_binding(server_id=111, channel_id=556)
    assert moved_binding is not None
    assert moved_binding.alias == "chan2"
    assert moved_binding.party_id == with_chan.id

    # Clean rollback preserves cached binding
    monkeypatch.setattr(executors, "update_party_row", AsyncMock(side_effect=RuntimeError("clean rollback")))
    with pytest.raises(RuntimeError, match="clean rollback"):
        await update_party(party_id=with_chan.id, server_id=111, curr_time=t0, channel_id=557)
    assert peek_cached_channel_binding(server_id=111, channel_id=556) == moved_binding

    # Ambiguous commit error invalidates server so next async read reloads from DB
    monkeypatch.setattr(
        executors,
        "update_party_row",
        AsyncMock(side_effect=mark_commit_ambiguous(ConnectionResetError("ack lost"))),
    )
    with pytest.raises(ConnectionResetError, match="ack lost"):
        await update_party(party_id=with_chan.id, server_id=111, curr_time=t0, channel_id=557)
    assert lookup_cached_channel_binding(server_id=111, channel_id=556) == (False, None)

    select_srv_mock = AsyncMock(return_value=[moved_binding])
    monkeypatch.setattr(rotation_common_executors, "select_server_channel_bindings", select_srv_mock)
    assert await get_cached_channel_binding(server_id=111, channel_id=556) == moved_binding
    assert select_srv_mock.await_count == 1

    # Detaching channel (channel_id=None) removes binding from cache
    detached_party = Party(
        id=with_chan.id,
        server_id=111,
        name="With Channel",
        alias="chan2",
        category=PartyCategory.BOSS,
        access=PartyAccess.PUBLIC,
        party_kind=PartyKind.STANDARD,
        channel_id=None,
        created_by=222,
        created_at=t0,
        updated_at=t0,
        leaders=[],
        members=[],
    )
    monkeypatch.setattr(executors, "update_party_row", AsyncMock(return_value=detached_party))
    monkeypatch.setattr(executors, "select_party", AsyncMock(return_value=detached_party))
    await update_party(party_id=with_chan.id, server_id=111, curr_time=t0, channel_id=None)
    assert lookup_cached_channel_binding(server_id=111, channel_id=556) == (True, None)

    # Deleting a channel-attached party removes binding; ambiguous delete invalidates server
    monkeypatch.setattr(executors, "update_party_row", AsyncMock(return_value=moved_party))
    monkeypatch.setattr(executors, "select_party", AsyncMock(return_value=moved_party))
    await update_party(party_id=with_chan.id, server_id=111, curr_time=t0, channel_id=556)
    assert peek_cached_channel_binding(server_id=111, channel_id=556) == moved_binding

    monkeypatch.setattr(executors, "delete_party_row", AsyncMock(return_value=moved_party))
    await delete_party(party_id=with_chan.id, server_id=111)
    assert lookup_cached_channel_binding(server_id=111, channel_id=556) == (True, None)

    monkeypatch.setattr(
        executors,
        "delete_party_row",
        AsyncMock(side_effect=mark_commit_ambiguous(ConnectionResetError("ack lost"))),
    )
    with pytest.raises(ConnectionResetError, match="ack lost"):
        await delete_party(party_id=with_chan.id, server_id=111)
    assert lookup_cached_channel_binding(server_id=111, channel_id=556) == (False, None)


async def test_get_parties_party_kind_validation_and_forwarding(monkeypatch: pytest.MonkeyPatch):
    from data.party.constants import PartyKind

    t0 = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    count_mock = AsyncMock(return_value=0)
    monkeypatch.setattr(executors, "count_parties", count_mock)

    await get_parties(server_id=111, curr_time=t0)
    assert await_kwargs(count_mock)["party_kind"] is PartyKind.STANDARD

    parsed_str_kind = GetPartiesInput.model_validate({"server_id": 111, "curr_time": t0, "party_kind": "rotation"})
    assert parsed_str_kind.party_kind is PartyKind.ROTATION

    await get_parties(server_id=111, curr_time=t0, party_kind=PartyKind.ROTATION)
    assert await_kwargs(count_mock)["party_kind"] is PartyKind.ROTATION

    await get_parties(server_id=111, curr_time=t0, party_kind=None)
    assert await_kwargs(count_mock)["party_kind"] is None

    invalid_party_kind: Any = "invalid"
    with pytest.raises(ValidationError):
        await get_parties(server_id=111, curr_time=t0, party_kind=invalid_party_kind)
