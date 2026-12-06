from datetime import UTC, datetime, timedelta

import pytest
from bson import ObjectId

from db.constants import PartyAccess, PartyCategory, PartyMembershipType
from db.parties.members import (
    add_party_members,
    create_party_member,
    delete_party_member,
    demote_party_leaders,
    promote_party_leaders,
)
from db.parties.mutations import create_party
from db.parties.queries import (
    build_party_info_summary,
    get_party_autocomplete_candidates,
    get_party_by_alias,
    get_party_by_id,
    get_party_info,
    get_party_members_page,
    get_party_role_ids_in,
    get_party_role_sync_state,
    get_server_parties_page,
)
from db.parties.types import (
    DEFAULT_PARTY_PAGE_SIZE,
    MAX_PARTY_AUTOCOMPLETE_RESULTS,
    ExpiredPartyMembers,
    PartyInfoSummary,
    PartyListEntry,
    PartyListPage,
    PartyMembersPage,
)
from tests.db.parties.fake_collection import InMemoryPartiesCollection, mock_parties_db


async def test_get_party_by_id_and_alias():
    col = InMemoryPartiesCollection()
    db = mock_parties_db(col)
    t0 = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)

    created = await create_party(
        db=db,
        server_id="111",
        name="Hard Lucid",
        alias="lucid1",
        category=PartyCategory.BOSS,
        creator_id="222",
        now=t0,
    )
    assert created.id is not None

    assert await get_party_by_alias(db=db, server_id=" 111 ", alias="  LuCiD1 ") == created
    assert await get_party_by_alias(db=db, server_id="111", alias="create") is None
    assert await get_party_by_alias(db=db, server_id="999", alias="lucid1") is None
    assert await get_party_by_id(db=db, party_id=created.id, server_id="111") == created
    assert await get_party_by_id(db=db, party_id=str(created.id)) == created
    assert await get_party_by_id(db=db, party_id=str(created.id), server_id="999") is None

    with pytest.raises(ValueError, match="party_id"):
        await get_party_by_id(db=db, party_id="not-an-objectid")


async def test_get_server_parties_page_alphabetical_active_counts_and_clamping():
    col = InMemoryPartiesCollection()
    db = mock_parties_db(col)
    t0 = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)

    empty_page = await get_server_parties_page(db=db, server_id="111", page=3, now=t0)
    assert empty_page == PartyListPage(
        entries=(),
        page=0,
        page_size=DEFAULT_PARTY_PAGE_SIZE,
        total_count=0,
        total_pages=1,
    )

    with pytest.raises(ValueError, match="page_size"):
        await get_server_parties_page(db=db, server_id="111", page_size=0)

    # Create 27 parties in reverse alphabetical order plus 1 on another server
    for idx in range(27, 0, -1):
        alias = f"p{idx:02d}"
        p = await create_party(
            db=db,
            server_id="111",
            name=f"Party {idx}",
            alias=alias,
            category=PartyCategory.BOSS if idx % 2 == 0 else PartyCategory.OTHER,
            access=PartyAccess.PRIVATE if idx == 1 else PartyAccess.PUBLIC,
            creator_id="u1",
            now=t0,
        )
        if idx == 1:
            assert p.id is not None
            await create_party_member(
                db=db,
                party_id=p.id,
                server_id="111",
                user_id="temp_expired",
                membership_type=PartyMembershipType.TEMPORARY,
                expires_at=t0 + timedelta(minutes=5),
                now=t0 + timedelta(minutes=1),
            )
    await create_party(
        db=db,
        server_id="999",
        name="Other Guild",
        alias="other1",
        category=PartyCategory.MOVIE,
        creator_id="u9",
        now=t0,
    )

    page0 = await get_server_parties_page(db=db, server_id="111", page=-2, now=t0 + timedelta(minutes=10))
    assert page0.page == 0
    assert page0.page_size == 25
    assert page0.total_count == 27
    assert page0.total_pages == 2
    assert len(page0.entries) == 25
    assert [entry.alias for entry in page0.entries] == [f"p{i:02d}" for i in range(1, 26)]
    assert page0.entries[0] == PartyListEntry(
        party_id=page0.entries[0].party_id,
        server_id="111",
        name="Party 1",
        alias="p01",
        category=PartyCategory.BOSS if 1 % 2 == 0 else PartyCategory.OTHER,
        access=PartyAccess.PRIVATE,
        member_count=1,
        leader_ids=("u1",),
    )

    page1 = await get_server_parties_page(db=db, server_id="111", page=99, now=t0 + timedelta(minutes=10))
    assert page1.page == 1
    assert [entry.alias for entry in page1.entries] == ["p26", "p27"]


async def test_get_server_parties_page_filters_by_categories_member_and_combined():
    col = InMemoryPartiesCollection()
    db = mock_parties_db(col)
    t0 = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)

    p_boss = await create_party(
        db=db,
        server_id="111",
        name="Boss One",
        alias="b1",
        category=PartyCategory.BOSS,
        creator_id="u1",
        now=t0,
    )
    p_train = await create_party(
        db=db,
        server_id="111",
        name="Train One",
        alias="t1",
        category=PartyCategory.TRAINING,
        creator_id="u2",
        now=t0,
    )
    p_quest = await create_party(
        db=db,
        server_id="111",
        name="Quest One",
        alias="q1",
        category=PartyCategory.QUEST,
        creator_id="u1",
        now=t0,
    )
    p_movie = await create_party(
        db=db,
        server_id="111",
        name="Movie One",
        alias="m1",
        category=PartyCategory.MOVIE,
        creator_id="u2",
        now=t0,
    )
    assert p_boss.id is not None and p_train.id is not None and p_quest.id is not None and p_movie.id is not None

    # Add u2 permanently to p_boss, and temporarily (already expired at check time) to p_quest.
    await add_party_members(db=db, party_id=p_boss.id, server_id="111", user_ids=["u2"], now=t0)
    await create_party_member(
        db=db,
        party_id=p_quest.id,
        server_id="111",
        user_id="u2",
        membership_type=PartyMembershipType.TEMPORARY,
        expires_at=t0 + timedelta(minutes=5),
        now=t0 + timedelta(minutes=1),
    )

    check_now = t0 + timedelta(minutes=10)

    # Single category filter
    boss_only = await get_server_parties_page(
        db=db,
        server_id="111",
        categories=[PartyCategory.BOSS],
        now=check_now,
    )
    assert [e.alias for e in boss_only.entries] == ["b1"]
    assert boss_only.total_count == 1

    # Multiple categories ($in) + deduplication + pagination clamping
    multi_cat_p0 = await get_server_parties_page(
        db=db,
        server_id="111",
        page=0,
        page_size=2,
        categories=[PartyCategory.QUEST, PartyCategory.BOSS, "quest"],
        now=check_now,
    )
    assert [e.alias for e in multi_cat_p0.entries] == ["b1", "q1"]
    assert multi_cat_p0.total_count == 2
    assert multi_cat_p0.total_pages == 1

    multi_cat_clamped = await get_server_parties_page(
        db=db,
        server_id="111",
        page=5,
        page_size=1,
        categories=[PartyCategory.QUEST, PartyCategory.BOSS],
        now=check_now,
    )
    assert multi_cat_clamped.page == 1
    assert [e.alias for e in multi_cat_clamped.entries] == ["q1"]

    # Empty categories sequence behaves as unfiltered
    unfiltered = await get_server_parties_page(db=db, server_id="111", categories=[], now=check_now)
    assert [e.alias for e in unfiltered.entries] == ["b1", "m1", "q1", "t1"]

    # member_user_id excludes expired temporary memberships
    u2_member_page = await get_server_parties_page(
        db=db,
        server_id="111",
        member_user_id="u2",
        now=check_now,
    )
    assert [e.alias for e in u2_member_page.entries] == ["b1", "m1", "t1"]

    # Before expiration, p_quest is included for u2
    u2_before_exp = await get_server_parties_page(
        db=db,
        server_id="111",
        member_user_id="u2",
        now=t0 + timedelta(minutes=2),
    )
    assert [e.alias for e in u2_before_exp.entries] == ["b1", "m1", "q1", "t1"]

    # Combined member_user_id + categories (intersection)
    combined = await get_server_parties_page(
        db=db,
        server_id="111",
        categories=[PartyCategory.BOSS, PartyCategory.QUEST],
        member_user_id="u2",
        now=check_now,
    )
    assert [e.alias for e in combined.entries] == ["b1"]

    # leader_user_id includes non-member leaders; member_user_id + leader_user_id returns union ($or)
    await delete_party_member(db=db, party_id=p_boss.id, server_id="111", user_id="u1", now=check_now)
    u1_leader_page = await get_server_parties_page(
        db=db,
        server_id="111",
        leader_user_id="u1",
        now=check_now,
    )
    assert [e.alias for e in u1_leader_page.entries] == ["b1", "q1"]

    await add_party_members(db=db, party_id=p_movie.id, server_id="111", user_ids=["u1"], now=check_now)
    u1_union_page = await get_server_parties_page(
        db=db,
        server_id="111",
        member_user_id="u1",
        leader_user_id="u1",
        now=check_now,
    )
    assert [e.alias for e in u1_union_page.entries] == ["b1", "m1", "q1"]

    u1_union_boss = await get_server_parties_page(
        db=db,
        server_id="111",
        categories=[PartyCategory.BOSS, PartyCategory.MOVIE],
        member_user_id="u1",
        leader_user_id="u1",
        now=check_now,
    )
    assert [e.alias for e in u1_union_boss.entries] == ["b1", "m1"]

    # Unpruned expired temporary leader is excluded from member_user_id but still included in leader_user_id & union
    await promote_party_leaders(
        db=db,
        party_id=p_quest.id,
        server_id="111",
        user_ids=["u2"],
        now=t0 + timedelta(minutes=2),
    )
    u2_exp_member = await get_server_parties_page(
        db=db,
        server_id="111",
        member_user_id="u2",
        now=check_now,
    )
    assert [e.alias for e in u2_exp_member.entries] == ["b1", "m1", "t1"]
    u2_exp_leader = await get_server_parties_page(
        db=db,
        server_id="111",
        leader_user_id="u2",
        now=check_now,
    )
    assert [e.alias for e in u2_exp_leader.entries] == ["m1", "q1", "t1"]
    u2_exp_union = await get_server_parties_page(
        db=db,
        server_id="111",
        member_user_id="u2",
        leader_user_id="u2",
        now=check_now,
    )
    assert [e.alias for e in u2_exp_union.entries] == ["b1", "m1", "q1", "t1"]

    # Validation errors
    with pytest.raises(TypeError, match="not a string"):
        await get_server_parties_page(db=db, server_id="111", categories="boss")
    with pytest.raises(ValueError, match="category"):
        await get_server_parties_page(db=db, server_id="111", categories=["invalid"])


async def test_get_party_info_uses_size_and_cleans_expired_members():
    col = InMemoryPartiesCollection()
    db = mock_parties_db(col)
    t0 = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)

    assert await get_party_info(db=db, party_id=ObjectId(), server_id="111", now=t0) is None

    party = await create_party(
        db=db,
        server_id="111",
        name="Big Raid",
        alias="raid",
        category=PartyCategory.BOSS,
        creator_id="m00",
        description="Bring pots",
        role_id="555000",
        now=t0,
    )
    assert party.id is not None

    await add_party_members(
        db=db,
        party_id=party.id,
        server_id="111",
        user_ids=["m01", "m02"],
        now=t0 + timedelta(minutes=1),
    )
    await promote_party_leaders(
        db=db,
        party_id=party.id,
        server_id="111",
        user_ids=["m02"],
        now=t0 + timedelta(minutes=1),
    )

    summary = await get_party_info(db=db, party_id=party.id, server_id="111", now=t0 + timedelta(minutes=2))
    assert summary == PartyInfoSummary(
        party_id=party.id,
        server_id="111",
        name="Big Raid",
        alias="raid",
        category=PartyCategory.BOSS,
        access=PartyAccess.PUBLIC,
        description="Bring pots",
        leader_ids=("m00", "m02"),
        member_count=3,
        role_id="555000",
    )
    last_project = col.aggregate_pipelines[-1][1]["$project"]
    assert last_project["total_members"] == {"$size": "$members"}
    assert "members" not in last_project

    # Add expiring temp member, advance time past expiry, and verify expired-member cleanup triggers + reports IDs
    await create_party_member(
        db=db,
        party_id=party.id,
        server_id="111",
        user_id="temp_last",
        membership_type=PartyMembershipType.TEMPORARY,
        expires_at=t0 + timedelta(minutes=10),
        now=t0 + timedelta(minutes=3),
    )
    expired_info: list[ExpiredPartyMembers] = []
    cleaned_summary = await get_party_info(
        db=db,
        party_id=party.id,
        server_id="111",
        now=t0 + timedelta(minutes=15),
        expired_out=expired_info,
    )
    assert cleaned_summary is not None
    assert cleaned_summary.member_count == 3
    assert cleaned_summary.role_id == "555000"
    assert cleaned_summary.leader_ids == ("m00", "m02")
    assert expired_info == [
        ExpiredPartyMembers(
            server_id="111",
            party_id=party.id,
            alias="raid",
            role_id="555000",
            user_ids=("temp_last",),
        )
    ]

    # Empty party with retained leader returns member_count=0 and leader_ids=("solo",);
    # demoting solo yields leader_ids=().
    empty_p = await create_party(
        db=db,
        server_id="111",
        name="Empty",
        alias="empty",
        category=PartyCategory.OTHER,
        creator_id="solo",
        now=t0,
    )
    assert empty_p.id is not None
    await delete_party_member(
        db=db,
        party_id=empty_p.id,
        server_id="111",
        user_id="solo",
        now=t0 + timedelta(minutes=1),
    )
    empty_with_leader = await get_party_info(db=db, party_id=empty_p.id, server_id="111", now=t0 + timedelta(minutes=2))
    assert empty_with_leader is not None
    assert empty_with_leader.member_count == 0
    assert empty_with_leader.leader_ids == ("solo",)

    await demote_party_leaders(
        db=db,
        party_id=empty_p.id,
        server_id="111",
        user_ids=["solo"],
        now=t0 + timedelta(minutes=3),
    )
    empty_res = await get_party_info(db=db, party_id=empty_p.id, server_id="111", now=t0 + timedelta(minutes=4))
    assert empty_res is not None
    assert empty_res.member_count == 0
    assert empty_res.leader_ids == ()


async def test_get_party_members_page_uses_size_and_slice_leaders_first_and_cleans_expired():
    col = InMemoryPartiesCollection()
    db = mock_parties_db(col)
    t0 = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)

    assert await get_party_members_page(db=db, server_id="111", party_id=ObjectId(), now=t0) is None
    assert await get_party_members_page(db=db, server_id="111", alias="missing", now=t0) is None
    with pytest.raises(ValueError, match="page_size"):
        await get_party_members_page(db=db, server_id="111", party_id=ObjectId(), page_size=0)
    with pytest.raises(ValueError, match="party_id or alias"):
        await get_party_members_page(db=db, server_id="111")

    party = await create_party(
        db=db,
        server_id="111",
        name="Big Raid",
        alias="raid",
        category=PartyCategory.BOSS,
        creator_id="m00",
        role_id="555000",
        now=t0,
    )
    assert party.id is not None

    await add_party_members(
        db=db,
        party_id=party.id,
        server_id="111",
        user_ids=[f"m{i:02d}" for i in range(1, 30)],
        now=t0 + timedelta(minutes=1),
    )
    # Promote a later-joined member (m20) to verify leaders partition ahead of regular members in DB slicing.
    await promote_party_leaders(
        db=db,
        party_id=party.id,
        server_id="111",
        user_ids=["m20"],
        now=t0 + timedelta(minutes=1),
    )

    p0 = await get_party_members_page(
        db=db,
        server_id="111",
        party_id=party.id,
        page=0,
        page_size=15,
        now=t0 + timedelta(minutes=2),
    )
    assert isinstance(p0, PartyMembersPage)
    assert p0.role_id == "555000"
    assert p0.page == 0
    assert p0.page_size == 15
    assert p0.total_count == 30
    assert p0.total_pages == 2
    assert p0.leader_ids == ("m00", "m20")
    assert [m.user_id for m in p0.members] == [
        "m00",
        "m20",
        *(f"m{i:02d}" for i in range(1, 14)),
    ]

    p1 = await get_party_members_page(
        db=db,
        server_id="111",
        alias="raid",
        page=5,
        page_size=15,
        now=t0 + timedelta(minutes=2),
    )
    assert p1 is not None
    assert p1.page == 1
    assert p1.total_count == 30
    assert p1.total_pages == 2
    assert [m.user_id for m in p1.members] == [
        *(f"m{i:02d}" for i in range(14, 20)),
        *(f"m{i:02d}" for i in range(21, 30)),
    ]

    # Verify $size and $slice were emitted in the aggregation pipeline.
    last_project = col.aggregate_pipelines[-1][1]["$project"]
    assert last_project["total_members"] == {"$size": "$members"}
    assert "$slice" in last_project["members"]
    assert last_project["members"]["$slice"][1:] == [15, 15]

    # Expired temporary member triggers lazy cleanup and is excluded from the returned slice.
    await create_party_member(
        db=db,
        party_id=party.id,
        server_id="111",
        user_id="temp_last",
        membership_type=PartyMembershipType.TEMPORARY,
        expires_at=t0 + timedelta(minutes=10),
        now=t0 + timedelta(minutes=3),
    )
    expired_page: list[ExpiredPartyMembers] = []
    cleaned_page = await get_party_members_page(
        db=db,
        server_id="111",
        party_id=party.id,
        page=1,
        page_size=15,
        now=t0 + timedelta(minutes=15),
        expired_out=expired_page,
    )
    assert cleaned_page is not None
    assert cleaned_page.total_count == 30
    assert cleaned_page.role_id == "555000"
    assert all(m.user_id != "temp_last" for m in cleaned_page.members)
    assert expired_page == [
        ExpiredPartyMembers(
            server_id="111",
            party_id=party.id,
            alias="raid",
            role_id="555000",
            user_ids=("temp_last",),
        )
    ]

    # Empty party returns 0 members, 1 page.
    empty_p = await create_party(
        db=db,
        server_id="111",
        name="Empty",
        alias="empty",
        category=PartyCategory.OTHER,
        creator_id="solo",
        now=t0,
    )
    assert empty_p.id is not None
    await delete_party_member(
        db=db,
        party_id=empty_p.id,
        server_id="111",
        user_id="solo",
        now=t0 + timedelta(minutes=1),
    )
    empty_res = await get_party_members_page(db=db, server_id="111", party_id=empty_p.id, now=t0 + timedelta(minutes=2))
    assert empty_res is not None
    assert empty_res.members == ()
    assert empty_res.total_count == 0
    assert empty_res.total_pages == 1


async def test_get_party_autocomplete_candidates_scopes_prefix_and_cap():
    col = InMemoryPartiesCollection()
    db = mock_parties_db(col)
    t0 = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)

    # 30 parties starting with "ra" where user "u2" is member of 3 (ra02 creator/leader, ra04 promoted leader, ra05 reg)
    for idx in range(30, 0, -1):
        alias = f"ra{idx:02d}"
        p = await create_party(
            db=db,
            server_id="111",
            name=f"Raid {idx}",
            alias=alias,
            category=PartyCategory.BOSS,
            creator_id="u2" if idx == 2 else "u1",
            now=t0,
        )
        assert p.id is not None
        if idx == 4:
            await add_party_members(db=db, party_id=p.id, server_id="111", user_ids=["u2"], now=t0)
            await promote_party_leaders(db=db, party_id=p.id, server_id="111", user_ids=["u2"], now=t0)
        if idx == 5:
            await add_party_members(db=db, party_id=p.id, server_id="111", user_ids=["u2"], now=t0)
        if idx == 6:
            await create_party_member(
                db=db,
                party_id=p.id,
                server_id="111",
                user_id="u2",
                membership_type=PartyMembershipType.TEMPORARY,
                expires_at=t0 + timedelta(minutes=5),
                now=t0 + timedelta(minutes=1),
            )
    await create_party(
        db=db,
        server_id="111",
        name="Movie Night",
        alias="movie1",
        category=PartyCategory.MOVIE,
        creator_id="u2",
        now=t0,
    )

    now_after_exp = t0 + timedelta(minutes=10)
    all_ra = await get_party_autocomplete_candidates(
        db=db,
        server_id="111",
        prefix="  RA ",
        scope="all",
        limit=100,
        now=now_after_exp,
    )
    assert len(all_ra) == MAX_PARTY_AUTOCOMPLETE_RESULTS == 25
    assert [c.alias for c in all_ra] == [f"ra{i:02d}" for i in range(1, 26)]

    # exclude_alias filters before applying the 25-item cap so 25 eligible aliases are still returned.
    excluded_ra01 = await get_party_autocomplete_candidates(
        db=db,
        server_id="111",
        prefix="  RA ",
        scope="all",
        limit=100,
        exclude_alias="  RA01  ",
        now=now_after_exp,
    )
    assert len(excluded_ra01) == MAX_PARTY_AUTOCOMPLETE_RESULTS == 25
    assert [c.alias for c in excluded_ra01] == [f"ra{i:02d}" for i in range(2, 27)]

    blank_excluded = await get_party_autocomplete_candidates(
        db=db,
        server_id="111",
        prefix="ra",
        scope="all",
        exclude_alias="   ",
        now=now_after_exp,
    )
    assert [c.alias for c in blank_excluded] == [f"ra{i:02d}" for i in range(1, 26)]

    member_ra = await get_party_autocomplete_candidates(
        db=db,
        server_id="111",
        prefix="ra",
        scope="member",
        user_id="u2",
        now=now_after_exp,
    )
    assert [c.alias for c in member_ra] == ["ra02", "ra04", "ra05"]

    leader_all = await get_party_autocomplete_candidates(
        db=db,
        server_id="111",
        prefix="",
        scope="leader",
        user_id="u2",
        now=now_after_exp,
    )
    assert [c.alias for c in leader_all] == ["movie1", "ra02", "ra04"]

    leader_excluded = await get_party_autocomplete_candidates(
        db=db,
        server_id="111",
        prefix="",
        scope="leader",
        user_id="u2",
        exclude_alias="ra02",
        now=now_after_exp,
    )
    assert [c.alias for c in leader_excluded] == ["movie1", "ra04"]

    # Non-member leader (after leaving ra02 or promoted without membership on ra03) still appears in scope="leader"
    ra02 = await get_party_by_alias(db=db, server_id="111", alias="ra02", now=now_after_exp)
    ra03 = await get_party_by_alias(db=db, server_id="111", alias="ra03", now=now_after_exp)
    assert ra02 is not None and ra02.id is not None and ra03 is not None and ra03.id is not None
    await delete_party_member(db=db, party_id=ra02.id, server_id="111", user_id="u2", now=now_after_exp)
    await promote_party_leaders(db=db, party_id=ra03.id, server_id="111", user_ids=["u2"], now=now_after_exp)

    member_after_leave = await get_party_autocomplete_candidates(
        db=db,
        server_id="111",
        prefix="ra",
        scope="member",
        user_id="u2",
        now=now_after_exp,
    )
    assert [c.alias for c in member_after_leave] == ["ra04", "ra05"]

    leader_with_non_member = await get_party_autocomplete_candidates(
        db=db,
        server_id="111",
        prefix="",
        scope="leader",
        user_id="u2",
        now=now_after_exp,
    )
    assert [c.alias for c in leader_with_non_member] == ["movie1", "ra02", "ra03", "ra04"]

    # Unpruned expired temporary leader (ra06) is excluded from scope="member" but included in scope="leader"
    ra06 = await get_party_by_alias(db=db, server_id="111", alias="ra06", delete_expired=False, now=now_after_exp)
    assert ra06 is not None and ra06.id is not None
    await promote_party_leaders(
        db=db,
        party_id=ra06.id,
        server_id="111",
        user_ids=["u2"],
        now=t0 + timedelta(minutes=2),
    )
    # At t0 + 2m, expires_at is t0 + 5m so u2 is still active; at now_after_exp (t0 + 10m) u2 is expired and unpruned.
    member_with_expired_leader = await get_party_autocomplete_candidates(
        db=db,
        server_id="111",
        prefix="ra",
        scope="member",
        user_id="u2",
        now=now_after_exp,
    )
    assert [c.alias for c in member_with_expired_leader] == ["ra04", "ra05"]
    leader_with_expired_leader = await get_party_autocomplete_candidates(
        db=db,
        server_id="111",
        prefix="ra",
        scope="leader",
        user_id="u2",
        now=now_after_exp,
    )
    assert [c.alias for c in leader_with_expired_leader] == ["ra02", "ra03", "ra04", "ra06"]

    # Invalid prefix characters short-circuit without touching MongoDB
    query_count_before = len(col.find_queries)
    assert (
        await get_party_autocomplete_candidates(
            db=db,
            server_id="111",
            prefix="bad prefix!",
            now=now_after_exp,
        )
        == []
    )
    assert len(col.find_queries) == query_count_before

    with pytest.raises(ValueError, match="limit must be positive"):
        await get_party_autocomplete_candidates(db=db, server_id="111", limit=0)
    with pytest.raises(ValueError, match="Unsupported autocomplete scope"):
        await get_party_autocomplete_candidates(db=db, server_id="111", scope="invalid")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="user_id is required"):
        await get_party_autocomplete_candidates(db=db, server_id="111", scope="member")


async def test_party_info_and_members_page_sort_leaders_first_oldest_join_date():
    col = InMemoryPartiesCollection()
    db = mock_parties_db(col)
    t0 = datetime(2026, 4, 1, 12, 0, tzinfo=UTC)

    party = await create_party(
        db=db,
        server_id="111",
        name="Order Guild",
        alias="order",
        category=PartyCategory.BOSS,
        creator_id="creator",
        now=t0,
    )
    assert party.id is not None

    await add_party_members(
        db=db,
        party_id=party.id,
        server_id="111",
        user_ids=["u_early_member"],
        now=t0 + timedelta(seconds=1),
    )
    await add_party_members(
        db=db,
        party_id=party.id,
        server_id="111",
        user_ids=["u_early_leader"],
        now=t0 + timedelta(seconds=2),
    )
    await add_party_members(
        db=db,
        party_id=party.id,
        server_id="111",
        user_ids=["u_late_member"],
        now=t0 + timedelta(seconds=3),
    )
    await add_party_members(
        db=db,
        party_id=party.id,
        server_id="111",
        user_ids=["u_late_leader"],
        now=t0 + timedelta(seconds=4),
    )
    # Promote in reverse join-date order + a non-member leader to verify leader_ids preserves promotion order
    # while members page still partitions member-leaders oldest-first and excludes non-member leaders.
    await promote_party_leaders(
        db=db,
        party_id=party.id,
        server_id="111",
        user_ids=["u_late_leader", "u_early_leader", "non_member_leader"],
        now=t0 + timedelta(seconds=5),
    )

    # Reverse stored members order in MongoDB to verify explicit joined_at sort for members page.
    col.docs[0]["members"] = list(reversed(col.docs[0]["members"]))

    info = await get_party_info(db=db, server_id="111", party_id=party.id, now=t0 + timedelta(seconds=6))
    assert info is not None
    assert info.leader_ids == ("creator", "u_late_leader", "u_early_leader", "non_member_leader")

    full_party = await get_party_by_id(db=db, party_id=party.id, server_id="111", now=t0 + timedelta(seconds=6))
    assert full_party is not None
    assert build_party_info_summary(party=full_party).leader_ids == (
        "creator",
        "u_late_leader",
        "u_early_leader",
        "non_member_leader",
    )

    page = await get_party_members_page(db=db, server_id="111", party_id=party.id, now=t0 + timedelta(seconds=6))
    assert page is not None
    assert page.leader_ids == ("creator", "u_late_leader", "u_early_leader", "non_member_leader")
    assert [m.user_id for m in page.members] == [
        "creator",
        "u_early_leader",
        "u_late_leader",
        "u_early_member",
        "u_late_member",
    ]

    # Add an expiring member and verify post-cleanup Python partition preserves oldest-first order for members
    # and stored promotion order for leader_ids.
    await create_party_member(
        db=db,
        party_id=party.id,
        server_id="111",
        user_id="u_temp",
        membership_type=PartyMembershipType.TEMPORARY,
        now=t0 + timedelta(seconds=7),
        expires_at=t0 + timedelta(minutes=1),
    )
    col.docs[0]["members"] = list(reversed(col.docs[0]["members"]))

    cleaned_page = await get_party_members_page(
        db=db,
        server_id="111",
        party_id=party.id,
        now=t0 + timedelta(minutes=2),
    )
    assert cleaned_page is not None
    assert cleaned_page.leader_ids == ("creator", "u_late_leader", "u_early_leader", "non_member_leader")
    assert [m.user_id for m in cleaned_page.members] == [
        "creator",
        "u_early_leader",
        "u_late_leader",
        "u_early_member",
        "u_late_member",
    ]

    # When only non-member leaders exist, members page returns regular members sorted by joined_at
    # while keeping non-member leaders in leader_ids and excluding them from members & total_count.
    non_member_only_party = await create_party(
        db=db,
        server_id="111",
        name="Non-Member Leaders Only",
        alias="nmlo",
        category=PartyCategory.BOSS,
        creator_id="creator_nm",
        now=t0,
    )
    assert non_member_only_party.id is not None
    await add_party_members(
        db=db,
        party_id=non_member_only_party.id,
        server_id="111",
        user_ids=["reg_1"],
        now=t0 + timedelta(seconds=1),
    )
    await add_party_members(
        db=db,
        party_id=non_member_only_party.id,
        server_id="111",
        user_ids=["reg_2"],
        now=t0 + timedelta(seconds=2),
    )
    await delete_party_member(
        db=db,
        party_id=non_member_only_party.id,
        server_id="111",
        user_id="creator_nm",
        now=t0 + timedelta(seconds=3),
    )
    nmlo_doc = next(d for d in col.docs if d["_id"] == non_member_only_party.id)
    nmlo_doc["members"] = list(reversed(nmlo_doc["members"]))
    nmlo_page = await get_party_members_page(
        db=db,
        server_id="111",
        party_id=non_member_only_party.id,
        now=t0 + timedelta(seconds=4),
    )
    assert nmlo_page is not None
    assert nmlo_page.leader_ids == ("creator_nm",)
    assert nmlo_page.total_count == 2
    assert [m.user_id for m in nmlo_page.members] == ["reg_1", "reg_2"]


async def test_get_party_role_sync_state_projects_metadata_and_active_members():
    col = InMemoryPartiesCollection()
    db = mock_parties_db(col)
    t0 = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)

    party = await create_party(
        db=db,
        server_id="111",
        name="Zakum Run",
        alias="zak",
        category=PartyCategory.BOSS,
        creator_id="100",
        role_id="555000",
        now=t0,
    )
    assert party.id is not None

    await create_party_member(
        db=db,
        party_id=party.id,
        server_id="111",
        user_id="200",
        membership_type=PartyMembershipType.TEMPORARY,
        expires_at=t0 + timedelta(minutes=5),
        now=t0 + timedelta(seconds=1),
    )

    # Metadata-only snapshot omits members and active_member_ids stays empty.
    meta = await get_party_role_sync_state(db=db, party_id=party.id, server_id="111")
    assert meta is not None
    assert meta.alias == "zak"
    assert meta.role_id == "555000"
    assert meta.active_member_ids == frozenset()

    # Checking user_ids before temp expiration includes both active members; after expiration excludes 200.
    active_before = await get_party_role_sync_state(
        db=db,
        party_id=party.id,
        server_id="111",
        user_ids=("100", "200", "300"),
        now=t0 + timedelta(minutes=2),
    )
    assert active_before is not None
    assert active_before.active_member_ids == frozenset({"100", "200"})

    active_after = await get_party_role_sync_state(
        db=db,
        party_id=party.id,
        server_id="111",
        user_ids=("100", "200", "300"),
        now=t0 + timedelta(minutes=6),
    )
    assert active_after is not None
    assert active_after.active_member_ids == frozenset({"100"})

    # Missing party returns None.
    assert await get_party_role_sync_state(db=db, party_id=ObjectId(), server_id="111") is None


async def test_get_party_info_and_members_page_refetch_full_doc_on_expired_cleanup():
    col = InMemoryPartiesCollection()
    db = mock_parties_db(col)
    t0 = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)

    party = await create_party(
        db=db,
        server_id="111",
        name="Zakum Run",
        alias="zak",
        category=PartyCategory.BOSS,
        creator_id="100",
        role_id="555000",
        now=t0,
    )
    assert party.id is not None
    await create_party_member(
        db=db,
        party_id=party.id,
        server_id="111",
        user_id="200",
        membership_type=PartyMembershipType.TEMPORARY,
        expires_at=t0 + timedelta(minutes=5),
        now=t0 + timedelta(seconds=1),
    )

    col.find_queries.clear()
    expired_info: list[ExpiredPartyMembers] = []
    info = await get_party_info(
        db=db,
        server_id="111",
        alias="zak",
        now=t0 + timedelta(minutes=10),
        expired_out=expired_info,
    )
    assert info is not None
    assert info.member_count == 1
    assert len(expired_info) == 1
    assert expired_info[0].user_ids == ("200",)
    assert col.find_queries[-1] == {"_id": party.id, "server_id": "111"}


async def test_get_party_role_ids_in_matches_server_party_roles():
    col = InMemoryPartiesCollection()
    db = mock_parties_db(col)
    t0 = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)

    await create_party(
        db=db,
        server_id="111",
        name="Alpha",
        alias="alpha",
        category=PartyCategory.BOSS,
        creator_id="100",
        role_id="555001",
        now=t0,
    )
    await create_party(
        db=db,
        server_id="111",
        name="Beta",
        alias="beta",
        category=PartyCategory.QUEST,
        creator_id="100",
        role_id="555002",
        now=t0,
    )
    await create_party(
        db=db,
        server_id="999",
        name="Other Server",
        alias="other",
        category=PartyCategory.OTHER,
        creator_id="100",
        role_id="555003",
        now=t0,
    )

    assert await get_party_role_ids_in(db=db, server_id="111", role_ids=[]) == []
    assert await get_party_role_ids_in(
        db=db,
        server_id=" 111 ",
        role_ids=["555002", "555003", "555001", "555002", "999999"],
    ) == ["555002", "555001"]
