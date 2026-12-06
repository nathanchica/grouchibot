from datetime import UTC, datetime, timedelta

import pytest
from bson import ObjectId

from db.constants import PARTY_MAX_LEADERS, PARTY_MAX_MEMBERS, PartyCategory, PartyMembershipType
from db.errors import DuplicateRecordError, PartyCapacityError, PartyLeaderCapacityError
from db.models import PartyMember
from db.parties.common import filter_active_leader_ids
from db.parties.members import (
    add_party_members,
    create_party_member,
    delete_expired_members,
    delete_party_expired_members,
    delete_party_member,
    demote_party_leaders,
    promote_party_leaders,
    update_party_member,
)
from db.parties.mutations import create_party
from db.parties.queries import get_party_by_alias, get_party_by_id
from db.parties.types import (
    AddPartyMembersResult,
    DeleteExpiredMembersResult,
    DeletePartyMemberResult,
    DemotePartyLeadersResult,
    ExpiredPartyMembers,
    PromotePartyLeadersResult,
    UpdatePartyMemberResult,
)
from tests.db.parties.fake_collection import InMemoryPartiesCollection, mock_parties_db
from utils.lock import KeyedAsyncLock


def test_filter_active_leader_ids():
    t1 = datetime(2026, 12, 1, 10, 0, 0, tzinfo=UTC)
    exp = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)

    temp_member = PartyMember(
        user_id="temp1",
        membership_type=PartyMembershipType.TEMPORARY,
        joined_at=t1,
        expires_at=exp,
    )
    perm1 = PartyMember(user_id="perm1", membership_type=PartyMembershipType.PERMANENT, joined_at=t1)
    perm2 = PartyMember(user_id="perm2", membership_type=PartyMembershipType.PERMANENT, joined_at=t1)

    assert filter_active_leader_ids(leader_ids=["perm1"], active_members=[]) == []
    assert filter_active_leader_ids(
        leader_ids=["perm2", "missing", "temp1", "perm1", "perm2"],
        active_members=[temp_member, perm1, perm2],
    ) == ["perm2", "perm1"]


async def test_create_add_update_delete_promote_demote_and_leaderless_persistence():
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
    assert party.leader_ids == ["u1"]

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

    # Temporary member u2 cannot be promoted to leader
    t3 = t0 + timedelta(minutes=3)
    temp_promote = await promote_party_leaders(
        db=db,
        party_id=party.id,
        server_id="111",
        user_ids=["u2", "u3"],
        now=t3,
    )
    assert temp_promote is not None
    assert temp_promote.promoted_user_ids == ()
    assert temp_promote.temporary_member_user_ids == ("u2",)
    assert temp_promote.party.leader_ids == ["u1"]

    # Member update: edit bio and upgrade temporary -> permanent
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

    # Multi-target promote (skips already-leader u1, rejects non-member cleanly)
    t4 = t0 + timedelta(minutes=4)
    prom_bad = await promote_party_leaders(
        db=db,
        party_id=party.id,
        server_id="111",
        user_ids=["u3", "stranger"],
        now=t4,
    )
    assert prom_bad is not None
    assert prom_bad.promoted_user_ids == ()
    assert prom_bad.not_member_user_ids == ("stranger",)
    assert prom_bad.party.leader_ids == ["u1"]

    prom_res = await promote_party_leaders(
        db=db,
        party_id=party.id,
        server_id="111",
        user_ids=["u1", "u3", "u2", "u3"],
        now=t4,
    )
    assert prom_res == PromotePartyLeadersResult(
        party=prom_res.party,  # type: ignore[union-attr]
        promoted_user_ids=("u3", "u2"),
        already_leader_user_ids=("u1",),
        not_member_user_ids=(),
        temporary_member_user_ids=(),
    )
    assert prom_res.party.leader_ids == ["u1", "u3", "u2"]

    prom_noop = await promote_party_leaders(
        db=db,
        party_id=party.id,
        server_id="111",
        user_ids=["u3"],
        now=t4,
    )
    assert prom_noop is not None and prom_noop.promoted_user_ids == () and prom_noop.already_leader_user_ids == ("u3",)

    # Multi-target demote: non-member rejection, partial non-leader skip, and demoting all -> leaderless
    dem_bad = await demote_party_leaders(
        db=db,
        party_id=party.id,
        server_id="111",
        user_ids=["u3", "stranger"],
        now=t4,
    )
    assert dem_bad is not None and dem_bad.demoted_user_ids == () and dem_bad.not_member_user_ids == ("stranger",)

    dem_res = await demote_party_leaders(
        db=db,
        party_id=party.id,
        server_id="111",
        user_ids=["u2", "u4"],
        now=t4,
    )
    assert dem_res == DemotePartyLeadersResult(
        party=dem_res.party,  # type: ignore[union-attr]
        demoted_user_ids=("u2",),
        not_leader_user_ids=("u4",),
        not_member_user_ids=(),
        became_leaderless=False,
    )
    assert dem_res.party.leader_ids == ["u1", "u3"]

    # Leader u3 removed -> no auto-reassignment; u1 remains leader
    t5 = t0 + timedelta(minutes=5)
    rem_leader = await delete_party_member(db=db, party_id=party.id, server_id="111", user_id="u3", now=t5)
    assert rem_leader == DeletePartyMemberResult(
        party=rem_leader.party,  # type: ignore[union-attr]
        deleted=True,
        was_leader=True,
        became_leaderless=False,
    )
    assert rem_leader.party.leader_ids == ["u1"]

    # Remaining leader u1 leaves while u2 & u4 stay -> party becomes leaderless (no auto-reassignment!)
    rem_last_leader = await delete_party_member(db=db, party_id=party.id, server_id="111", user_id="u1", now=t5)
    assert rem_last_leader == DeletePartyMemberResult(
        party=rem_last_leader.party,  # type: ignore[union-attr]
        deleted=True,
        was_leader=True,
        became_leaderless=True,
    )
    assert rem_last_leader.party.leader_ids == []
    assert [m.user_id for m in rem_last_leader.party.members] == ["u2", "u4"]

    # Delete non-member
    rem_none = await delete_party_member(db=db, party_id=party.id, server_id="111", user_id="u3", now=t5)
    assert rem_none is not None and rem_none.deleted is False and rem_none.was_leader is False

    # Joining or adding to a leaderless/empty party does NOT auto-promote anyone
    await delete_party_member(db=db, party_id=party.id, server_id="111", user_id="u2", now=t5)
    emptied = await delete_party_member(db=db, party_id=party.id, server_id="111", user_id="u4", now=t5)
    assert emptied is not None and emptied.party.members == [] and emptied.party.leader_ids == []

    t6 = t0 + timedelta(minutes=6)
    rejoined = await create_party_member(
        db=db,
        party_id=party.id,
        server_id="111",
        user_id="u5",
        membership_type=PartyMembershipType.PERMANENT,
        now=t6,
    )
    assert rejoined is not None
    assert rejoined.leader_ids == []

    added_after = await add_party_members(db=db, party_id=party.id, server_id="111", user_ids=["u6", "u7"], now=t6)
    assert added_after is not None
    assert added_after.party.leader_ids == []

    # Promoting and demoting last leader back to leaderless
    prom_u5 = await promote_party_leaders(db=db, party_id=party.id, server_id="111", user_ids=["u5"], now=t6)
    assert prom_u5 is not None and prom_u5.party.leader_ids == ["u5"]
    dem_u5 = await demote_party_leaders(db=db, party_id=party.id, server_id="111", user_ids=["u5"], now=t6)
    assert dem_u5 is not None and dem_u5.became_leaderless is True and dem_u5.party.leader_ids == []


async def test_promote_party_leaders_enforces_25_leader_cap():
    col = InMemoryPartiesCollection()
    db = mock_parties_db(col)
    t0 = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)

    party = await create_party(
        db=db,
        server_id="111",
        name="Many Leaders",
        alias="leaders",
        category=PartyCategory.BOSS,
        creator_id="u0",
        now=t0,
    )
    assert party.id is not None
    await add_party_members(
        db=db,
        party_id=party.id,
        server_id="111",
        user_ids=[f"u{i}" for i in range(1, PARTY_MAX_LEADERS + 5)],
        now=t0,
    )

    # Promote 24 more (total 25) -> succeeds
    prom_24 = await promote_party_leaders(
        db=db,
        party_id=party.id,
        server_id="111",
        user_ids=[f"u{i}" for i in range(1, PARTY_MAX_LEADERS)],
        now=t0,
    )
    assert prom_24 is not None and len(prom_24.party.leader_ids) == PARTY_MAX_LEADERS == 25

    # Promoting already-leader at cap still succeeds as no-op
    noop = await promote_party_leaders(
        db=db,
        party_id=party.id,
        server_id="111",
        user_ids=["u0", "u1"],
        now=t0,
    )
    assert noop is not None and noop.promoted_user_ids == ()

    # Promoting a 26th leader raises PartyLeaderCapacityError
    with pytest.raises(PartyLeaderCapacityError) as exc:
        await promote_party_leaders(
            db=db,
            party_id=party.id,
            server_id="111",
            user_ids=[f"u{PARTY_MAX_LEADERS}"],
            now=t0,
        )
    assert exc.value.max_leaders == PARTY_MAX_LEADERS
    assert exc.value.current_count == PARTY_MAX_LEADERS
    assert exc.value.requested_count == 1


async def test_delete_expired_members_on_read_and_bulk_cleanup():
    col = InMemoryPartiesCollection()
    db = mock_parties_db(col)
    t0 = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)

    p1 = await create_party(
        db=db,
        server_id="111",
        name="Party One",
        alias="p1",
        category=PartyCategory.OTHER,
        creator_id="u1",
        role_id="9111",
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
    # Creator leaves -> leaderless, remaining temp members stay
    rem = await delete_party_member(db=db, party_id=p1.id, server_id="111", user_id="u1", now=t0 + timedelta(minutes=3))
    assert rem is not None and rem.was_leader is True and rem.became_leaderless is True
    assert rem.party.leader_ids == []

    # Before expiration (t0 + 9m), delete_expired=True keeps both
    still_there = await get_party_by_alias(db=db, server_id="111", alias="p1", now=t0 + timedelta(minutes=9))
    assert still_there is not None and [m.user_id for m in still_there.members] == ["u2", "u3"]

    # With delete_expired=False at t0 + 10m, raw doc retains u2; with delete_expired=True, u2 is deleted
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
    assert cleaned_on_read.leader_ids == []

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
        role_id="9222",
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
    assert cleanup == DeleteExpiredMembersResult(
        parties_updated=2,
        members_deleted=2,
        expired_by_party=(
            ExpiredPartyMembers(server_id="111", party_id=p1.id, alias="p1", role_id="9111", user_ids=("u3",)),
            ExpiredPartyMembers(server_id="222", party_id=p2.id, alias="p2", role_id="9222", user_ids=("x2",)),
        ),
    )
    assert col.find_queries[-1] == {"members.expires_at": {"$type": "date", "$lte": t0 + timedelta(minutes=20)}}

    p1_after = await get_party_by_id(db=db, party_id=p1.id, server_id="111", delete_expired=False)
    assert p1_after is not None and p1_after.leader_ids == [] and [m.user_id for m in p1_after.members] == ["u2"]

    # Cleanup at t0 + 40m empties p1 completely
    cleanup2 = await delete_expired_members(db=db, now=t0 + timedelta(minutes=40))
    assert cleanup2 == DeleteExpiredMembersResult(
        parties_updated=1,
        members_deleted=1,
        expired_by_party=(
            ExpiredPartyMembers(server_id="111", party_id=p1.id, alias="p1", role_id="9111", user_ids=("u2",)),
        ),
    )
    p1_empty = await get_party_by_id(db=db, party_id=p1.id, server_id="111", delete_expired=False)
    assert p1_empty is not None and p1_empty.leader_ids == [] and p1_empty.members == []

    # Explicit single-party cleanup returns None if party missing, and populates expired_out when present
    assert await delete_party_expired_members(db=db, party_id=ObjectId(), server_id="111", now=t0) is None
    await create_party_member(
        db=db,
        party_id=p1.id,
        server_id="111",
        user_id="u9",
        membership_type=PartyMembershipType.TEMPORARY,
        expires_at=t0 + timedelta(minutes=45),
        now=t0 + timedelta(minutes=41),
    )
    single_expired: list[ExpiredPartyMembers] = []
    cleaned_single = await delete_party_expired_members(
        db=db,
        party_id=p1.id,
        server_id="111",
        now=t0 + timedelta(minutes=50),
        expired_out=single_expired,
    )
    assert cleaned_single is not None and cleaned_single.members == []
    assert single_expired == [
        ExpiredPartyMembers(server_id="111", party_id=p1.id, alias="p1", role_id="9111", user_ids=("u9",))
    ]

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
    assert locked_cleanup == DeleteExpiredMembersResult(
        parties_updated=1,
        members_deleted=1,
        expired_by_party=(
            ExpiredPartyMembers(server_id="333", party_id=p3.id, alias="p3", role_id=None, user_ids=("z2",)),
        ),
    )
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

    with pytest.raises(DuplicateRecordError, match="already a member"):
        await create_party_member(
            db=db,
            party_id=party.id,
            server_id="111",
            user_id="u1",
            now=t0 + timedelta(minutes=1),
        )

    noop_at_cap = await add_party_members(
        db=db,
        party_id=party.id,
        server_id="111",
        user_ids=["u1", "u2"],
        now=t0 + timedelta(minutes=1),
    )
    assert noop_at_cap is not None and noop_at_cap.added_user_ids == () and noop_at_cap.skipped_user_ids == ("u1", "u2")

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
