from datetime import UTC, datetime, timedelta

import pytest
from bson import ObjectId

from db.constants import PARTY_MAX_MEMBERS, PartyCategory, PartyMembershipType
from db.errors import PartyCapacityError
from db.parties.members import add_party_members, create_party_member, promote_party_leaders
from db.parties.move import move_party_member
from db.parties.mutations import create_party
from db.parties.queries import get_party_by_alias, get_party_by_id
from db.parties.types import ExpiredPartyMembers, MovePartyMemberResult
from tests.db.parties.fake_collection import InMemoryPartiesCollection, mock_parties_db


async def test_move_party_member_validation_and_missing_parties():
    col = InMemoryPartiesCollection()
    db = mock_parties_db(col)
    t0 = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)

    p1 = await create_party(
        db=db,
        server_id="111",
        name="Alpha",
        alias="alpha",
        category=PartyCategory.BOSS,
        creator_id="u1",
        now=t0,
    )
    p2 = await create_party(
        db=db,
        server_id="222",
        name="Other Server",
        alias="other",
        category=PartyCategory.BOSS,
        creator_id="u1",
        now=t0,
    )
    assert p1.id is not None and p2.id is not None

    with pytest.raises(ValueError, match="different"):
        await move_party_member(
            db=db,
            from_party_id=p1.id,
            to_party_id=p1.id,
            server_id="111",
            user_id="u1",
            now=t0,
        )
    with pytest.raises(ValueError, match="different"):
        await move_party_member(
            db=db,
            from_party_id=p1.id,
            to_party_id=f" {p1.id} ",
            server_id="111",
            user_id="u1",
            now=t0,
        )
    with pytest.raises(ValueError, match="ObjectId"):
        await move_party_member(
            db=db,
            from_party_id="not-an-oid",
            to_party_id=p2.id,
            server_id="111",
            user_id="u1",
            now=t0,
        )
    with pytest.raises(ValueError, match="server_id"):
        await move_party_member(
            db=db,
            from_party_id=p1.id,
            to_party_id=p2.id,
            server_id="",
            user_id="u1",
            now=t0,
        )
    with pytest.raises(ValueError, match="user_id"):
        await move_party_member(
            db=db,
            from_party_id=p1.id,
            to_party_id=p2.id,
            server_id="111",
            user_id="   ",
            now=t0,
        )
    for bad_attempts in (0, -1, True):
        with pytest.raises(ValueError, match="max_attempts"):
            await move_party_member(
                db=db,
                from_party_id=p1.id,
                to_party_id=p2.id,
                server_id="111",
                user_id="u1",
                now=t0,
                max_attempts=bad_attempts,
            )
    db.client.start_session.assert_not_called()

    col.find_queries.clear()
    missing_from = await move_party_member(
        db=db,
        from_party_id=ObjectId(),
        to_party_id=p1.id,
        server_id="111",
        user_id="u2",
        now=t0,
    )
    assert missing_from is None
    assert len(col.find_queries) == 1

    missing_to = await move_party_member(
        db=db,
        from_party_id=p1.id,
        to_party_id=ObjectId(),
        server_id="111",
        user_id="u1",
        now=t0,
    )
    assert missing_to is None

    cross_server = await move_party_member(
        db=db,
        from_party_id=p1.id,
        to_party_id=p2.id,
        server_id="111",
        user_id="u1",
        now=t0,
    )
    assert cross_server is None
    assert [m.user_id for m in (await get_party_by_id(db=db, party_id=p1.id, now=t0)).members] == ["u1"]


async def test_move_party_member_perm_temp_and_leader_transitions():
    col = InMemoryPartiesCollection()
    db = mock_parties_db(col)
    t0 = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)

    from_party = await create_party(
        db=db,
        server_id="111",
        name="Source Party",
        alias="src",
        category=PartyCategory.BOSS,
        creator_id="u1",
        now=t0,
    )
    to_party = await create_party(
        db=db,
        server_id="111",
        name="Dest Party",
        alias="dst",
        category=PartyCategory.TRAINING,
        creator_id="u9",
        now=t0,
    )
    assert from_party.id is not None and to_party.id is not None

    await create_party_member(
        db=db,
        party_id=from_party.id,
        server_id="111",
        user_id="u2",
        membership_type=PartyMembershipType.PERMANENT,
        bio="Source bio",
        now=t0 + timedelta(minutes=1),
    )
    await promote_party_leaders(
        db=db,
        party_id=from_party.id,
        server_id="111",
        user_ids=["u2"],
        now=t0 + timedelta(minutes=2),
    )
    await create_party_member(
        db=db,
        party_id=from_party.id,
        server_id="111",
        user_id="u3",
        membership_type=PartyMembershipType.TEMPORARY,
        bio="Temp bio",
        expires_at=t0 + timedelta(hours=1),
        now=t0 + timedelta(minutes=3),
    )
    await create_party_member(
        db=db,
        party_id=from_party.id,
        server_id="111",
        user_id="u4",
        membership_type=PartyMembershipType.PERMANENT,
        now=t0 + timedelta(minutes=4),
    )

    col.sessions_seen.clear()
    t_move1 = t0 + timedelta(minutes=10)
    # 1. Leader with co-leader remaining moved to dest -> permanent with empty bio, not a leader in dest
    res1 = await move_party_member(
        db=db,
        from_party_id=from_party.id,
        to_party_id=to_party.id,
        server_id="111",
        user_id="u2",
        now=t_move1,
    )
    assert isinstance(res1, MovePartyMemberResult)
    assert res1.removed_from_source is True
    assert res1.added_to_destination is True
    assert res1.was_source_leader is True
    assert res1.source_became_leaderless is False
    assert res1.expired_entries == ()
    assert res1.from_party.leader_ids == ["u1"]
    assert [m.user_id for m in res1.from_party.members] == ["u1", "u3", "u4"]
    moved_u2 = next(m for m in res1.to_party.members if m.user_id == "u2")
    assert moved_u2.membership_type == PartyMembershipType.PERMANENT
    assert moved_u2.bio is None
    assert moved_u2.expires_at is None
    assert moved_u2.joined_at == t_move1
    assert res1.to_party.leader_ids == ["u9"]
    assert len(col.sessions_seen) == 4

    # 2. Temporary member in source moved to dest -> becomes permanent with empty bio and no expires_at
    t_move2 = t0 + timedelta(minutes=11)
    res2 = await move_party_member(
        db=db,
        from_party_id=from_party.id,
        to_party_id=to_party.id,
        server_id="111",
        user_id="u3",
        now=t_move2,
    )
    assert res2 is not None
    assert res2.removed_from_source is True
    assert res2.added_to_destination is True
    assert res2.was_source_leader is False
    assert res2.source_became_leaderless is False
    moved_u3 = next(m for m in res2.to_party.members if m.user_id == "u3")
    assert moved_u3.membership_type == PartyMembershipType.PERMANENT
    assert moved_u3.bio is None
    assert moved_u3.expires_at is None
    assert moved_u3.joined_at == t_move2

    # 3. Sole remaining leader in source moved to dest -> source becomes leaderless
    t_move3 = t0 + timedelta(minutes=12)
    res3 = await move_party_member(
        db=db,
        from_party_id=from_party.id,
        to_party_id=to_party.id,
        server_id="111",
        user_id="u1",
        now=t_move3,
    )
    assert res3 is not None
    assert res3.was_source_leader is True
    assert res3.source_became_leaderless is True
    assert res3.from_party.leader_ids == []
    assert [m.user_id for m in res3.from_party.members] == ["u4"]

    # 4. Regular member leaving an already-leaderless source -> source_became_leaderless is False
    t_move4 = t0 + timedelta(minutes=13)
    res4 = await move_party_member(
        db=db,
        from_party_id=from_party.id,
        to_party_id=to_party.id,
        server_id="111",
        user_id="u4",
        now=t_move4,
    )
    assert res4 is not None
    assert res4.removed_from_source is True
    assert res4.was_source_leader is False
    assert res4.source_became_leaderless is False
    assert res4.from_party.members == []


async def test_move_party_member_already_in_destination_and_absent_from_source():
    col = InMemoryPartiesCollection()
    db = mock_parties_db(col)
    t0 = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)

    from_party = await create_party(
        db=db,
        server_id="111",
        name="Source",
        alias="src",
        category=PartyCategory.BOSS,
        creator_id="u1",
        now=t0,
    )
    to_party = await create_party(
        db=db,
        server_id="111",
        name="Dest",
        alias="dst",
        category=PartyCategory.BOSS,
        creator_id="u9",
        now=t0,
    )
    assert from_party.id is not None and to_party.id is not None

    # u2 is in source AND permanent in dest with bio & earlier joined_at
    await create_party_member(
        db=db,
        party_id=from_party.id,
        server_id="111",
        user_id="u2",
        now=t0 + timedelta(minutes=1),
    )
    await create_party_member(
        db=db,
        party_id=to_party.id,
        server_id="111",
        user_id="u2",
        membership_type=PartyMembershipType.PERMANENT,
        bio="Keep dest bio",
        now=t0 + timedelta(minutes=2),
    )
    # u3 is in source AND temporary in dest with bio & expires_at
    temp_exp = t0 + timedelta(hours=2)
    await create_party_member(
        db=db,
        party_id=from_party.id,
        server_id="111",
        user_id="u3",
        now=t0 + timedelta(minutes=3),
    )
    await create_party_member(
        db=db,
        party_id=to_party.id,
        server_id="111",
        user_id="u3",
        membership_type=PartyMembershipType.TEMPORARY,
        bio="Keep temp bio",
        expires_at=temp_exp,
        now=t0 + timedelta(minutes=4),
    )

    # Move u2 -> removed from source, dest completely untouched
    to_before_u2 = await get_party_by_id(db=db, party_id=to_party.id, now=t0 + timedelta(minutes=4))
    assert to_before_u2 is not None
    res_u2 = await move_party_member(
        db=db,
        from_party_id=from_party.id,
        to_party_id=to_party.id,
        server_id="111",
        user_id="u2",
        now=t0 + timedelta(minutes=10),
    )
    assert res_u2 is not None
    assert res_u2.removed_from_source is True
    assert res_u2.added_to_destination is False
    assert res_u2.to_party.updated_at == to_before_u2.updated_at
    dest_u2 = next(m for m in res_u2.to_party.members if m.user_id == "u2")
    assert dest_u2.bio == "Keep dest bio"
    assert dest_u2.joined_at == t0 + timedelta(minutes=2)

    # Move u3 -> removed from source, dest temporary membership kept as-is
    res_u3 = await move_party_member(
        db=db,
        from_party_id=from_party.id,
        to_party_id=to_party.id,
        server_id="111",
        user_id="u3",
        now=t0 + timedelta(minutes=11),
    )
    assert res_u3 is not None
    assert res_u3.removed_from_source is True
    assert res_u3.added_to_destination is False
    assert res_u3.to_party.updated_at == to_before_u2.updated_at
    dest_u3 = next(m for m in res_u3.to_party.members if m.user_id == "u3")
    assert dest_u3.membership_type == PartyMembershipType.TEMPORARY
    assert dest_u3.bio == "Keep temp bio"
    assert dest_u3.expires_at == temp_exp

    # u4 absent from both -> treated as add to dest, source untouched
    from_before_u4 = await get_party_by_id(db=db, party_id=from_party.id, now=t0 + timedelta(minutes=11))
    assert from_before_u4 is not None
    t_add = t0 + timedelta(minutes=12)
    res_u4 = await move_party_member(
        db=db,
        from_party_id=from_party.id,
        to_party_id=to_party.id,
        server_id="111",
        user_id="u4",
        now=t_add,
    )
    assert res_u4 is not None
    assert res_u4.removed_from_source is False
    assert res_u4.added_to_destination is True
    assert res_u4.was_source_leader is False
    assert res_u4.source_became_leaderless is False
    assert res_u4.from_party.updated_at == from_before_u4.updated_at
    dest_u4 = next(m for m in res_u4.to_party.members if m.user_id == "u4")
    assert dest_u4.membership_type == PartyMembershipType.PERMANENT
    assert dest_u4.bio is None
    assert dest_u4.joined_at == t_add

    # u4 now absent from source and present in dest -> complete no-op on both parties
    from_before_noop = await get_party_by_id(db=db, party_id=from_party.id, now=t_add)
    to_before_noop = await get_party_by_id(db=db, party_id=to_party.id, now=t_add)
    assert from_before_noop is not None and to_before_noop is not None
    res_noop = await move_party_member(
        db=db,
        from_party_id=from_party.id,
        to_party_id=to_party.id,
        server_id="111",
        user_id="u4",
        now=t0 + timedelta(minutes=13),
    )
    assert res_noop is not None
    assert res_noop.removed_from_source is False
    assert res_noop.added_to_destination is False
    assert res_noop.from_party.updated_at == from_before_noop.updated_at
    assert res_noop.to_party.updated_at == to_before_noop.updated_at


async def test_move_party_member_capacity_and_already_in_full_destination():
    col = InMemoryPartiesCollection()
    db = mock_parties_db(col)
    t0 = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)

    from_party = await create_party(
        db=db,
        server_id="111",
        name="Source",
        alias="src",
        category=PartyCategory.BOSS,
        creator_id="u_move",
        now=t0,
    )
    to_party = await create_party(
        db=db,
        server_id="111",
        name="Full Dest",
        alias="dst",
        category=PartyCategory.BOSS,
        creator_id="u0",
        now=t0,
    )
    assert from_party.id is not None and to_party.id is not None

    await add_party_members(
        db=db,
        party_id=to_party.id,
        server_id="111",
        user_ids=[f"u{i}" for i in range(1, PARTY_MAX_MEMBERS - 1)],
        now=t0 + timedelta(seconds=1),
    )
    await create_party_member(
        db=db,
        party_id=to_party.id,
        server_id="111",
        user_id="temp_slot",
        membership_type=PartyMembershipType.TEMPORARY,
        expires_at=t0 + timedelta(minutes=5),
        now=t0 + timedelta(seconds=2),
    )

    # Full destination blocks move when user is not in dest, leaving source completely intact
    with pytest.raises(PartyCapacityError) as cap_exc:
        await move_party_member(
            db=db,
            from_party_id=from_party.id,
            to_party_id=to_party.id,
            server_id="111",
            user_id="u_move",
            now=t0 + timedelta(minutes=1),
        )
    assert cap_exc.value.max_members == PARTY_MAX_MEMBERS
    assert cap_exc.value.current_count == PARTY_MAX_MEMBERS
    assert cap_exc.value.requested_count == 1
    src_after_err = await get_party_by_id(db=db, party_id=from_party.id, now=t0 + timedelta(minutes=1))
    assert src_after_err is not None and [m.user_id for m in src_after_err.members] == ["u_move"]

    # User already in full destination still succeeds (just removes from source)
    await create_party_member(
        db=db,
        party_id=from_party.id,
        server_id="111",
        user_id="u1",
        now=t0 + timedelta(seconds=3),
    )
    already_in_full = await move_party_member(
        db=db,
        from_party_id=from_party.id,
        to_party_id=to_party.id,
        server_id="111",
        user_id="u1",
        now=t0 + timedelta(minutes=2),
    )
    assert already_in_full is not None
    assert already_in_full.removed_from_source is True
    assert already_in_full.added_to_destination is False
    assert [m.user_id for m in already_in_full.from_party.members] == ["u_move"]

    # Once temp_slot expires, moving u_move prunes temp_slot and succeeds
    after_expiry = await move_party_member(
        db=db,
        from_party_id=from_party.id,
        to_party_id=to_party.id,
        server_id="111",
        user_id="u_move",
        now=t0 + timedelta(minutes=6),
    )
    assert after_expiry is not None
    assert after_expiry.removed_from_source is True
    assert after_expiry.added_to_destination is True
    assert len(after_expiry.to_party.members) == PARTY_MAX_MEMBERS
    assert after_expiry.expired_entries == (
        ExpiredPartyMembers(
            server_id="111",
            party_id=to_party.id,
            alias="dst",
            role_id=None,
            user_ids=("temp_slot",),
        ),
    )


async def test_move_party_member_lazy_expiration_on_target_and_other_members():
    col = InMemoryPartiesCollection()
    db = mock_parties_db(col)
    t0 = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)

    from_party = await create_party(
        db=db,
        server_id="111",
        name="Source",
        alias="src",
        category=PartyCategory.BOSS,
        creator_id="u1",
        now=t0,
    )
    to_party = await create_party(
        db=db,
        server_id="111",
        name="Dest",
        alias="dst",
        category=PartyCategory.BOSS,
        creator_id="u9",
        now=t0,
    )
    assert from_party.id is not None and to_party.id is not None

    # Target user has expired temp membership in BOTH source and dest, plus another expired member in source
    await create_party_member(
        db=db,
        party_id=from_party.id,
        server_id="111",
        user_id="target_u",
        membership_type=PartyMembershipType.TEMPORARY,
        expires_at=t0 + timedelta(minutes=5),
        now=t0 + timedelta(seconds=1),
    )
    await create_party_member(
        db=db,
        party_id=from_party.id,
        server_id="111",
        user_id="other_exp_src",
        membership_type=PartyMembershipType.TEMPORARY,
        expires_at=t0 + timedelta(minutes=5),
        now=t0 + timedelta(seconds=2),
    )
    await create_party_member(
        db=db,
        party_id=to_party.id,
        server_id="111",
        user_id="target_u",
        membership_type=PartyMembershipType.TEMPORARY,
        expires_at=t0 + timedelta(minutes=5),
        now=t0 + timedelta(seconds=3),
    )
    await create_party_member(
        db=db,
        party_id=to_party.id,
        server_id="111",
        user_id="other_exp_dst",
        membership_type=PartyMembershipType.TEMPORARY,
        expires_at=t0 + timedelta(minutes=5),
        now=t0 + timedelta(seconds=4),
    )

    t_move = t0 + timedelta(minutes=10)
    res = await move_party_member(
        db=db,
        from_party_id=from_party.id,
        to_party_id=to_party.id,
        server_id="111",
        user_id="target_u",
        now=t_move,
    )
    assert res is not None
    assert res.removed_from_source is False
    assert res.added_to_destination is True
    assert [m.user_id for m in res.from_party.members] == ["u1"]
    assert [m.user_id for m in res.to_party.members] == ["u9", "target_u"]
    added_target = next(m for m in res.to_party.members if m.user_id == "target_u")
    assert added_target.membership_type == PartyMembershipType.PERMANENT
    assert added_target.expires_at is None
    # target_u reported as expired from source, NOT from dest (since immediately added back to dest)
    assert res.expired_entries == (
        ExpiredPartyMembers(
            server_id="111",
            party_id=from_party.id,
            alias="src",
            role_id=None,
            user_ids=("target_u", "other_exp_src"),
        ),
        ExpiredPartyMembers(
            server_id="111",
            party_id=to_party.id,
            alias="dst",
            role_id=None,
            user_ids=("other_exp_dst",),
        ),
    )


async def test_move_party_member_retries_transient_cas_conflict_and_rolls_back_on_exhaustion():
    col = InMemoryPartiesCollection()
    db = mock_parties_db(col)
    t0 = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)

    from_party = await create_party(
        db=db,
        server_id="111",
        name="Source",
        alias="src",
        category=PartyCategory.BOSS,
        creator_id="u1",
        now=t0,
    )
    to_party = await create_party(
        db=db,
        server_id="111",
        name="Dest",
        alias="dst",
        category=PartyCategory.BOSS,
        creator_id="u9",
        now=t0,
    )
    assert from_party.id is not None and to_party.id is not None

    await create_party_member(
        db=db,
        party_id=from_party.id,
        server_id="111",
        user_id="u2",
        now=t0 + timedelta(minutes=1),
    )

    original_update = col.find_one_and_update
    update_calls = 0

    async def fail_every_second_update(filt, update, *, return_document=None, session=None):
        nonlocal update_calls
        update_calls += 1
        if update_calls % 2 == 0:
            return None
        return await original_update(filt, update, return_document=return_document, session=session)

    col.find_one_and_update = fail_every_second_update  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match="concurrent modifications"):
        await move_party_member(
            db=db,
            from_party_id=from_party.id,
            to_party_id=to_party.id,
            server_id="111",
            user_id="u2",
            now=t0 + timedelta(minutes=5),
            max_attempts=3,
        )

    assert update_calls == 6
    col.find_one_and_update = original_update  # type: ignore[method-assign]

    # All failed attempts rolled back cleanly
    src_after = await get_party_by_alias(db=db, server_id="111", alias="src", now=t0 + timedelta(minutes=5))
    dst_after = await get_party_by_alias(db=db, server_id="111", alias="dst", now=t0 + timedelta(minutes=5))
    assert src_after is not None and [m.user_id for m in src_after.members] == ["u1", "u2"]
    assert dst_after is not None and [m.user_id for m in dst_after.members] == ["u9"]

    # Transient CAS conflict on the 2nd write of attempt 1 rolls back and succeeds on retry
    update_calls = 0

    async def fail_once_on_second_update(filt, update, *, return_document=None, session=None):
        nonlocal update_calls
        update_calls += 1
        if update_calls == 2:
            return None
        return await original_update(filt, update, return_document=return_document, session=session)

    col.find_one_and_update = fail_once_on_second_update  # type: ignore[method-assign]
    retried = await move_party_member(
        db=db,
        from_party_id=from_party.id,
        to_party_id=to_party.id,
        server_id="111",
        user_id="u2",
        now=t0 + timedelta(minutes=6),
    )
    col.find_one_and_update = original_update  # type: ignore[method-assign]
    assert update_calls == 4
    assert retried is not None
    assert retried.removed_from_source is True
    assert retried.added_to_destination is True
    assert [m.user_id for m in retried.from_party.members] == ["u1"]
    assert [m.user_id for m in retried.to_party.members] == ["u9", "u2"]


async def test_move_party_member_reverse_oid_order_leader_in_dest_and_expired_source():
    col = InMemoryPartiesCollection()
    db = mock_parties_db(col)
    t0 = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)

    # Create destination before source so str(from_party.id) > str(to_party.id)
    to_party = await create_party(
        db=db,
        server_id="111",
        name="Dest First",
        alias="dst",
        category=PartyCategory.BOSS,
        creator_id="u_lead_1",
        now=t0,
    )
    from_party = await create_party(
        db=db,
        server_id="111",
        name="Source Second",
        alias="src",
        category=PartyCategory.BOSS,
        creator_id="u_lead_1",
        now=t0,
    )
    assert from_party.id is not None and to_party.id is not None
    assert str(from_party.id) > str(to_party.id)

    await create_party_member(
        db=db,
        party_id=from_party.id,
        server_id="111",
        user_id="u_lead_2",
        now=t0 + timedelta(minutes=1),
    )
    await promote_party_leaders(
        db=db,
        party_id=from_party.id,
        server_id="111",
        user_ids=["u_lead_2"],
        now=t0 + timedelta(minutes=2),
    )
    await create_party_member(
        db=db,
        party_id=to_party.id,
        server_id="111",
        user_id="u_lead_2",
        bio="Keep dest bio",
        now=t0 + timedelta(minutes=3),
    )
    await create_party_member(
        db=db,
        party_id=from_party.id,
        server_id="111",
        user_id="u_move",
        now=t0 + timedelta(minutes=4),
    )
    await create_party_member(
        db=db,
        party_id=from_party.id,
        server_id="111",
        user_id="u_exp_in_dst",
        membership_type=PartyMembershipType.TEMPORARY,
        expires_at=t0 + timedelta(minutes=5),
        now=t0 + timedelta(minutes=4),
    )
    await create_party_member(
        db=db,
        party_id=to_party.id,
        server_id="111",
        user_id="u_exp_in_dst",
        bio="Active in dest",
        now=t0 + timedelta(minutes=4),
    )

    # 1. Reverse OID write order: str(to_party.id) < str(from_party.id), so to_party updates first
    recorded_write_ids: list[ObjectId] = []
    original_update = col.find_one_and_update

    async def recording_update(filt, update, *, return_document=None, session=None):
        recorded_write_ids.append(filt["_id"])
        return await original_update(filt, update, return_document=return_document, session=session)

    col.find_one_and_update = recording_update  # type: ignore[method-assign]
    t_move1 = t0 + timedelta(minutes=6)
    res_reverse = await move_party_member(
        db=db,
        from_party_id=from_party.id,
        to_party_id=to_party.id,
        server_id="111",
        user_id="u_move",
        now=t_move1,
    )
    col.find_one_and_update = original_update  # type: ignore[method-assign]

    assert recorded_write_ids == [to_party.id, from_party.id]
    assert res_reverse is not None
    assert res_reverse.from_party.id == from_party.id
    assert res_reverse.to_party.id == to_party.id
    assert res_reverse.removed_from_source is True
    assert res_reverse.added_to_destination is True
    assert res_reverse.expired_entries == (
        ExpiredPartyMembers(
            server_id="111",
            party_id=from_party.id,
            alias="src",
            role_id=None,
            user_ids=("u_exp_in_dst",),
        ),
    )

    # 2. Target expired in source while already active in dest -> removed_from_source=False, reported expired
    await create_party_member(
        db=db,
        party_id=from_party.id,
        server_id="111",
        user_id="u_exp_2",
        membership_type=PartyMembershipType.TEMPORARY,
        expires_at=t0 + timedelta(minutes=10),
        now=t_move1,
    )
    await create_party_member(
        db=db,
        party_id=to_party.id,
        server_id="111",
        user_id="u_exp_2",
        now=t_move1,
    )
    to_before_exp = await get_party_by_id(db=db, party_id=to_party.id, now=t_move1)
    assert to_before_exp is not None

    res_exp = await move_party_member(
        db=db,
        from_party_id=from_party.id,
        to_party_id=to_party.id,
        server_id="111",
        user_id="u_exp_2",
        now=t0 + timedelta(minutes=11),
    )
    assert res_exp is not None
    assert res_exp.removed_from_source is False
    assert res_exp.added_to_destination is False
    assert res_exp.to_party.updated_at == to_before_exp.updated_at
    assert res_exp.expired_entries == (
        ExpiredPartyMembers(
            server_id="111",
            party_id=from_party.id,
            alias="src",
            role_id=None,
            user_ids=("u_exp_2",),
        ),
    )

    # 3. Co-leader in source already in dest -> removed from source, dest untouched, not leaderless
    res_colead = await move_party_member(
        db=db,
        from_party_id=from_party.id,
        to_party_id=to_party.id,
        server_id="111",
        user_id="u_lead_2",
        now=t0 + timedelta(minutes=12),
    )
    assert res_colead is not None
    assert res_colead.removed_from_source is True
    assert res_colead.added_to_destination is False
    assert res_colead.was_source_leader is True
    assert res_colead.source_became_leaderless is False
    assert res_colead.from_party.leader_ids == ["u_lead_1"]
    assert res_colead.to_party.updated_at == to_before_exp.updated_at

    # 4. Sole leader in source already in dest -> source becomes leaderless, dest untouched
    res_sole = await move_party_member(
        db=db,
        from_party_id=from_party.id,
        to_party_id=to_party.id,
        server_id="111",
        user_id="u_lead_1",
        now=t0 + timedelta(minutes=13),
    )
    assert res_sole is not None
    assert res_sole.removed_from_source is True
    assert res_sole.added_to_destination is False
    assert res_sole.was_source_leader is True
    assert res_sole.source_became_leaderless is True
    assert res_sole.from_party.leader_ids == []
    assert res_sole.from_party.members == []
    assert res_sole.to_party.updated_at == to_before_exp.updated_at
