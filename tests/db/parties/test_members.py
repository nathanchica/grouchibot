from datetime import UTC, datetime, timedelta

import pytest
from bson import ObjectId

from db.constants import PARTY_MAX_MEMBERS, PartyCategory, PartyMembershipType
from db.errors import DuplicateRecordError, PartyCapacityError
from db.models import PartyMember
from db.parties import (
    AddPartyMembersResult,
    DeleteExpiredMembersResult,
    DeletePartyMemberResult,
    UpdatePartyHostResult,
    UpdatePartyMemberResult,
    add_party_members,
    create_party,
    create_party_member,
    delete_expired_members,
    delete_party_expired_members,
    delete_party_member,
    get_party_by_alias,
    get_party_by_id,
    select_next_host,
    update_party_host,
    update_party_member,
)
from tests.db.parties.fake_collection import InMemoryPartiesCollection, mock_parties_db
from utils.lock import KeyedAsyncLock


def test_select_next_host_precedence():
    t1 = datetime(2026, 12, 1, 10, 0, 0, tzinfo=UTC)
    t2 = datetime(2026, 12, 1, 10, 5, 0, tzinfo=UTC)
    t3 = datetime(2026, 12, 1, 10, 10, 0, tzinfo=UTC)
    exp = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)

    temp_early = PartyMember(
        user_id="temp1",
        membership_type=PartyMembershipType.TEMPORARY,
        joined_at=t1,
        expires_at=exp,
    )
    perm_mid = PartyMember(user_id="perm1", membership_type=PartyMembershipType.PERMANENT, joined_at=t2)
    perm_late = PartyMember(user_id="perm2", membership_type=PartyMembershipType.PERMANENT, joined_at=t3)
    temp_mid = PartyMember(user_id="temp2", membership_type=PartyMembershipType.TEMPORARY, joined_at=t2, expires_at=exp)

    assert select_next_host(members=[], current_host_id="perm1") is None
    assert select_next_host(members=[temp_early, perm_mid, perm_late], current_host_id="perm2") == "perm2"
    assert select_next_host(members=[temp_early, perm_mid, perm_late], current_host_id="missing") == "perm1"
    assert select_next_host(members=[temp_early, temp_mid], current_host_id=None) == "temp1"


async def test_create_add_update_delete_party_members_host_and_empty_recovery():
    col = InMemoryPartiesCollection()
    db = mock_parties_db(col)
    t0 = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)

    party = await create_party(
        db=db,
        server_id="111",
        name="Boss Run",
        alias="boss1",
        category=PartyCategory.BOSS,
        creator_id="u1",
        now=t0,
    )
    assert party.id is not None

    # Temporary member creation + duplicate active member rejected
    t1 = t0 + timedelta(minutes=1)
    exp1 = t0 + timedelta(minutes=30)
    party = await create_party_member(
        db=db,
        party_id=party.id,
        server_id="111",
        user_id="u2",
        membership_type=PartyMembershipType.TEMPORARY,
        bio="  NL   Lv 250 ",
        expires_at=exp1,
        now=t1,
    )
    assert party is not None
    assert [m.user_id for m in party.members] == ["u1", "u2"]
    assert party.members[1].bio == "NL Lv 250"
    assert party.members[1].expires_at == exp1

    with pytest.raises(DuplicateRecordError, match="already a member"):
        await create_party_member(db=db, party_id=party.id, server_id="111", user_id="u2", now=t1)

    with pytest.raises(ValueError, match="cannot have expires_at"):
        await create_party_member(
            db=db,
            party_id=party.id,
            server_id="111",
            user_id="u3",
            membership_type=PartyMembershipType.PERMANENT,
            expires_at=exp1,
            now=t1,
        )

    with pytest.raises(ValueError, match="must have expires_at"):
        await create_party_member(
            db=db,
            party_id=party.id,
            server_id="111",
            user_id="u3",
            membership_type=PartyMembershipType.TEMPORARY,
            expires_at=None,
            now=t1,
        )

    with pytest.raises(ValueError, match="future"):
        await create_party_member(
            db=db,
            party_id=party.id,
            server_id="111",
            user_id="u3",
            membership_type=PartyMembershipType.TEMPORARY,
            expires_at=t1,
            now=t1,
        )

    # Bulk add deduplicates and skips active members
    t2 = t0 + timedelta(minutes=2)
    add_res = await add_party_members(
        db=db,
        party_id=party.id,
        server_id="111",
        user_ids=["u2", "u3", "u4", "u3"],
        now=t2,
    )
    assert add_res == AddPartyMembersResult(
        party=add_res.party,  # type: ignore[union-attr]
        added_user_ids=("u3", "u4"),
        skipped_user_ids=("u2",),
    )
    assert [m.user_id for m in add_res.party.members] == ["u1", "u2", "u3", "u4"]

    no_op_add = await add_party_members(db=db, party_id=party.id, server_id="111", user_ids=["u1", "u3"], now=t2)
    assert no_op_add is not None and no_op_add.added_user_ids == () and no_op_add.skipped_user_ids == ("u1", "u3")

    # Member update: edit bio and upgrade temporary -> permanent
    t3 = t0 + timedelta(minutes=3)
    self_res = await update_party_member(
        db=db,
        party_id=party.id,
        server_id="111",
        user_id="u2",
        bio="  Bishop Main  ",
        upgrade_to_permanent=True,
        now=t3,
    )
    assert self_res == UpdatePartyMemberResult(
        party=self_res.party,  # type: ignore[union-attr]
        found=True,
        upgraded=True,
    )
    u2_member = next(m for m in self_res.party.members if m.user_id == "u2")
    assert u2_member.membership_type == PartyMembershipType.PERMANENT
    assert u2_member.expires_at is None
    assert u2_member.bio == "Bishop Main"

    # Re-upgrading permanent member is idempotent (`upgraded=False`)
    self_again = await update_party_member(
        db=db,
        party_id=party.id,
        server_id="111",
        user_id="u2",
        upgrade_to_permanent=True,
        now=t3,
    )
    assert self_again is not None and self_again.found is True and self_again.upgraded is False

    # Missing user in member update
    self_missing = await update_party_member(
        db=db,
        party_id=party.id,
        server_id="111",
        user_id="nobody",
        bio="hello",
        now=t3,
    )
    assert self_missing is not None and self_missing.found is False and self_missing.upgraded is False

    # Manual host reassignment & no-op & non-member rejection
    t4 = t0 + timedelta(minutes=4)
    host_res = await update_party_host(db=db, party_id=party.id, server_id="111", new_host_id="u3", now=t4)
    assert host_res == UpdatePartyHostResult(
        party=host_res.party,  # type: ignore[union-attr]
        target_is_member=True,
        changed=True,
        previous_host_id="u1",
    )
    assert host_res.party.host_id == "u3"

    host_noop = await update_party_host(db=db, party_id=party.id, server_id="111", new_host_id="u3", now=t4)
    assert host_noop is not None and host_noop.target_is_member is True and host_noop.changed is False

    host_bad = await update_party_host(db=db, party_id=party.id, server_id="111", new_host_id="stranger", now=t4)
    assert host_bad is not None and host_bad.target_is_member is False and host_bad.party.host_id == "u3"

    # Host deleted -> auto-reassigns to earliest-joined permanent member (u1)
    t5 = t0 + timedelta(minutes=5)
    rem_host = await delete_party_member(db=db, party_id=party.id, server_id="111", user_id="u3", now=t5)
    assert rem_host == DeletePartyMemberResult(
        party=rem_host.party,  # type: ignore[union-attr]
        deleted=True,
        previous_host_id="u3",
        new_host_id="u1",
    )

    # Delete non-member
    rem_none = await delete_party_member(db=db, party_id=party.id, server_id="111", user_id="u3", now=t5)
    assert rem_none is not None and rem_none.deleted is False

    # Delete all remaining members -> empty party persists with host_id = None
    await delete_party_member(db=db, party_id=party.id, server_id="111", user_id="u1", now=t5)
    await delete_party_member(db=db, party_id=party.id, server_id="111", user_id="u2", now=t5)
    emptied = await delete_party_member(db=db, party_id=party.id, server_id="111", user_id="u4", now=t5)
    assert emptied is not None
    assert emptied.deleted is True
    assert emptied.previous_host_id == "u4"
    assert emptied.new_host_id is None
    assert emptied.party.members == []
    assert emptied.party.host_id is None

    # Empty party recovery via create_party_member and add_party_members
    t6 = t0 + timedelta(minutes=6)
    recovered = await create_party_member(
        db=db,
        party_id=party.id,
        server_id="111",
        user_id="u5",
        membership_type=PartyMembershipType.TEMPORARY,
        expires_at=t6 + timedelta(minutes=30),
        now=t6,
    )
    assert recovered is not None
    assert recovered.host_id == "u5"

    await delete_party_member(db=db, party_id=party.id, server_id="111", user_id="u5", now=t6)
    recovered_add = await add_party_members(db=db, party_id=party.id, server_id="111", user_ids=["u6", "u7"], now=t6)
    assert recovered_add is not None
    assert recovered_add.party.host_id == "u6"


async def test_delete_expired_members_on_read_and_bulk_cleanup():
    col = InMemoryPartiesCollection()
    db = mock_parties_db(col)
    t0 = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)

    # Party 1: creator u1 leaves so temp member u2 becomes host, then u2 expires leaving temp u3
    p1 = await create_party(
        db=db,
        server_id="111",
        name="Party One",
        alias="p1",
        category=PartyCategory.OTHER,
        creator_id="u1",
        now=t0,
    )
    assert p1.id is not None
    await create_party_member(
        db=db,
        party_id=p1.id,
        server_id="111",
        user_id="u2",
        membership_type=PartyMembershipType.TEMPORARY,
        expires_at=t0 + timedelta(minutes=10),
        now=t0 + timedelta(minutes=1),
    )
    await create_party_member(
        db=db,
        party_id=p1.id,
        server_id="111",
        user_id="u3",
        membership_type=PartyMembershipType.TEMPORARY,
        expires_at=t0 + timedelta(minutes=20),
        now=t0 + timedelta(minutes=2),
    )
    rem = await delete_party_member(db=db, party_id=p1.id, server_id="111", user_id="u1", now=t0 + timedelta(minutes=3))
    assert rem is not None and rem.new_host_id == "u2"

    # Before expiration (t0 + 9m), delete_expired=True keeps both
    still_there = await get_party_by_alias(db=db, server_id="111", alias="p1", now=t0 + timedelta(minutes=9))
    assert still_there is not None and [m.user_id for m in still_there.members] == ["u2", "u3"]

    # With delete_expired=False at t0 + 10m, raw doc retains u2; with delete_expired=True, u2 is deleted and u3 hosts
    uncleaned = await get_party_by_id(
        db=db,
        party_id=p1.id,
        server_id="111",
        delete_expired=False,
        now=t0 + timedelta(minutes=10),
    )
    assert uncleaned is not None and [m.user_id for m in uncleaned.members] == ["u2", "u3"]

    cleaned_on_read = await get_party_by_alias(db=db, server_id="111", alias="p1", now=t0 + timedelta(minutes=10))
    assert cleaned_on_read is not None
    assert [m.user_id for m in cleaned_on_read.members] == ["u3"]
    assert cleaned_on_read.host_id == "u3"

    # Expired temp member u2 can immediately rejoin
    rejoined = await create_party_member(
        db=db,
        party_id=p1.id,
        server_id="111",
        user_id="u2",
        membership_type=PartyMembershipType.TEMPORARY,
        expires_at=t0 + timedelta(minutes=40),
        now=t0 + timedelta(minutes=11),
    )
    assert rejoined is not None and [m.user_id for m in rejoined.members] == ["u3", "u2"]

    # Party 2 on another server also has an expiring member; bulk cleanup deletes both at t0 + 20m
    p2 = await create_party(
        db=db,
        server_id="222",
        name="Party Two",
        alias="p2",
        category=PartyCategory.MOVIE,
        creator_id="x1",
        now=t0,
    )
    assert p2.id is not None
    await create_party_member(
        db=db,
        party_id=p2.id,
        server_id="222",
        user_id="x2",
        membership_type=PartyMembershipType.TEMPORARY,
        expires_at=t0 + timedelta(minutes=15),
        now=t0 + timedelta(minutes=1),
    )

    cleanup = await delete_expired_members(db=db, now=t0 + timedelta(minutes=20))
    assert cleanup == DeleteExpiredMembersResult(parties_updated=2, members_deleted=2)
    assert col.find_queries[-1] == {"members.expires_at": {"$type": "date", "$lte": t0 + timedelta(minutes=20)}}

    p1_after = await get_party_by_id(db=db, party_id=p1.id, server_id="111", delete_expired=False)
    assert p1_after is not None and p1_after.host_id == "u2" and [m.user_id for m in p1_after.members] == ["u2"]

    # Cleanup at t0 + 40m empties p1 completely (host_id=None)
    cleanup2 = await delete_expired_members(db=db, now=t0 + timedelta(minutes=40))
    assert cleanup2 == DeleteExpiredMembersResult(parties_updated=1, members_deleted=1)
    p1_empty = await get_party_by_id(db=db, party_id=p1.id, server_id="111", delete_expired=False)
    assert p1_empty is not None and p1_empty.host_id is None and p1_empty.members == []

    # Explicit single-party cleanup returns None if party missing
    assert await delete_party_expired_members(db=db, party_id=ObjectId(), server_id="111", now=t0) is None

    # Lock-aware cleanup acquires per-party (server_id, str(party_id)) locks
    p3 = await create_party(
        db=db,
        server_id="333",
        name="Party Three",
        alias="p3",
        category=PartyCategory.BOSS,
        creator_id="z1",
        now=t0,
    )
    assert p3.id is not None
    await create_party_member(
        db=db,
        party_id=p3.id,
        server_id="333",
        user_id="z2",
        membership_type=PartyMembershipType.TEMPORARY,
        expires_at=t0 + timedelta(minutes=5),
        now=t0 + timedelta(minutes=1),
    )
    locks: KeyedAsyncLock[tuple[str, str]] = KeyedAsyncLock()
    locked_keys: list[tuple[str, str]] = []
    orig_acquire = locks.acquire

    class _SpyLock:
        def acquire(self, key: tuple[str, str]):
            locked_keys.append(key)
            return orig_acquire(key)

    locked_cleanup = await delete_expired_members(
        db=db,
        now=t0 + timedelta(minutes=10),
        party_locks=_SpyLock(),  # type: ignore[arg-type]
    )
    assert locked_cleanup == DeleteExpiredMembersResult(parties_updated=1, members_deleted=1)
    assert locked_keys == [("333", str(p3.id))]
    assert len(locks) == 0


async def test_party_member_capacity_limit_enforced_with_expired_cleanup():
    col = InMemoryPartiesCollection()
    db = mock_parties_db(col)
    t0 = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)

    party = await create_party(
        db=db,
        server_id="111",
        name="Full Party",
        alias="cap1",
        category=PartyCategory.BOSS,
        creator_id="u0",
        now=t0,
    )
    assert party.id is not None

    # Fill to PARTY_MAX_MEMBERS - 1 (999) active permanent members + 1 expiring temp member = 1000
    add_998 = await add_party_members(
        db=db,
        party_id=party.id,
        server_id="111",
        user_ids=[f"u{i}" for i in range(1, PARTY_MAX_MEMBERS - 1)],
        now=t0 + timedelta(seconds=1),
    )
    assert add_998 is not None and len(add_998.party.members) == PARTY_MAX_MEMBERS - 1

    at_cap = await create_party_member(
        db=db,
        party_id=party.id,
        server_id="111",
        user_id="temp_slot",
        membership_type=PartyMembershipType.TEMPORARY,
        expires_at=t0 + timedelta(minutes=5),
        now=t0 + timedelta(seconds=2),
    )
    assert at_cap is not None and len(at_cap.members) == PARTY_MAX_MEMBERS == 1000

    # At 1000 active members, new join or bulk add of new user fails with PartyCapacityError
    with pytest.raises(PartyCapacityError) as cap_exc:
        await create_party_member(
            db=db,
            party_id=party.id,
            server_id="111",
            user_id="overflow_1",
            now=t0 + timedelta(minutes=1),
        )
    assert cap_exc.value.max_members == PARTY_MAX_MEMBERS
    assert cap_exc.value.current_count == PARTY_MAX_MEMBERS
    assert cap_exc.value.requested_count == 1

    # Duplicate check still takes precedence over capacity when user is already a member
    with pytest.raises(DuplicateRecordError, match="already a member"):
        await create_party_member(
            db=db,
            party_id=party.id,
            server_id="111",
            user_id="u1",
            now=t0 + timedelta(minutes=1),
        )

    # Bulk add containing only existing members still succeeds as a no-op at capacity
    noop_at_cap = await add_party_members(
        db=db,
        party_id=party.id,
        server_id="111",
        user_ids=["u1", "u2"],
        now=t0 + timedelta(minutes=1),
    )
    assert noop_at_cap is not None and noop_at_cap.added_user_ids == () and noop_at_cap.skipped_user_ids == ("u1", "u2")

    # Once temp_slot expires, active count drops to 999: adding 2 fails (999 + 2 > 1000), adding 1 succeeds
    with pytest.raises(PartyCapacityError) as bulk_exc:
        await add_party_members(
            db=db,
            party_id=party.id,
            server_id="111",
            user_ids=["u1", "new_1", "new_2"],
            now=t0 + timedelta(minutes=10),
        )
    assert bulk_exc.value.current_count == PARTY_MAX_MEMBERS - 1
    assert bulk_exc.value.requested_count == 2

    filled = await add_party_members(
        db=db,
        party_id=party.id,
        server_id="111",
        user_ids=["u1", "new_1"],
        now=t0 + timedelta(minutes=10),
    )
    assert filled is not None
    assert filled.added_user_ids == ("new_1",)
    assert filled.skipped_user_ids == ("u1",)
    assert len(filled.party.members) == PARTY_MAX_MEMBERS
