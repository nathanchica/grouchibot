from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest

from db.constants import PartyCategory
from services.party.members import (
    add_members_to_party,
    join_server_party,
    leave_server_party,
    promote_members_to_leaders,
)
from services.party.mutations import create_server_party
from services.party.queries import (
    load_party_autocomplete_candidates,
    load_party_info_card,
    load_party_members_page,
    load_server_parties_page,
)
from services.party.types import CreatePartyInput, JoinPartyInput, PartyRef
from tests.services.party.helpers import (
    ADMIN_ID,
    ADMIN_ROLE_ID,
    LEADER_ID,
    USER_2_ID,
    USER_3_ID,
    USER_4_ID,
    make_fake_db,
    make_member,
    make_party_ctx,
)
from utils.experimentation import FeatureFlag


@pytest.fixture(autouse=True)
def _disable_postgres(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(FeatureFlag.USE_POSTGRES.value, "false")


async def test_sorted_info_members_pagination_and_autocomplete():
    db, col = make_fake_db()
    leader = make_member(user_id=LEADER_ID)
    regular = make_member(user_id=USER_2_ID)
    admin = make_member(user_id=ADMIN_ID, role_ids=[ADMIN_ROLE_ID])
    now = datetime(2026, 12, 4, 18, 0, 0, tzinfo=UTC)

    p_beta = await create_server_party(
        ctx=make_party_ctx(db, now=now),
        creator=LEADER_ID,
        data=CreatePartyInput(name="Beta", alias="beta", category="boss"),
    )
    assert p_beta.party.id is not None
    await create_server_party(
        ctx=make_party_ctx(db, now=now),
        creator=USER_2_ID,
        data=CreatePartyInput(name="Alpha", alias="alpha", category="training"),
    )

    u3 = make_member(user_id=USER_3_ID)
    u4 = make_member(user_id=USER_4_ID)
    extra_members = [make_member(user_id=700000000000000000 + i) for i in range(16)]
    await add_members_to_party(
        ctx=make_party_ctx(db, now=now + timedelta(seconds=1)),
        actor=leader,
        party=PartyRef.by_id(p_beta.party.id),
        targets=[u3, u4, *extra_members],
    )
    await promote_members_to_leaders(
        ctx=make_party_ctx(db, now=now + timedelta(seconds=2)),
        actor=leader,
        party=PartyRef.by_id(p_beta.party.id),
        targets=[u3],
    )

    list_page = await load_server_parties_page(ctx=make_party_ctx(db, now=now), page=0, page_size=1)
    assert list_page.page.total_count == 2
    assert list_page.page.total_pages == 2
    assert [e.alias for e in list_page.page.entries] == ["alpha"]

    filtered_cat_page = await load_server_parties_page(
        ctx=make_party_ctx(db, now=now),
        categories=[PartyCategory.TRAINING],
    )
    assert filtered_cat_page.page.total_count == 1
    assert [e.alias for e in filtered_cat_page.page.entries] == ["alpha"]

    filtered_member_page = await load_server_parties_page(
        ctx=make_party_ctx(db, now=now),
        member_user_id=USER_2_ID,
    )
    assert [e.alias for e in filtered_member_page.page.entries] == ["alpha"]

    # Info card resolves display names ONLY for leaders and sorts them alphabetically.
    beta_names = {
        str(LEADER_ID): "Zed",
        str(USER_3_ID): "Aaron",
        str(USER_4_ID): "Aardvark",
        **{str(700000000000000000 + i): f"Member{i:02d}" for i in range(16)},
    }
    find_queries_before = len(col.find_queries)
    pipelines_before = len(col.aggregate_pipelines)
    with patch(
        "services.party.queries.resolve_display_names",
        new=AsyncMock(side_effect=lambda *, user_ids, **_: {uid: beta_names[uid] for uid in user_ids}),
    ) as mock_info_names:
        info_data = await load_party_info_card(
            ctx=make_party_ctx(db, now=now + timedelta(seconds=3)),
            party=PartyRef.by_alias("beta"),
        )
    assert len(col.find_queries) == find_queries_before
    assert len(col.aggregate_pipelines) == pipelines_before + 1
    info_project = col.aggregate_pipelines[-1][1]["$project"]
    assert info_project["total_members"] == {"$size": "$members"}
    assert "members" not in info_project
    assert set(mock_info_names.await_args.kwargs["user_ids"]) == {str(LEADER_ID), str(USER_3_ID)}
    assert info_data.summary.leader_ids == (str(LEADER_ID), str(USER_3_ID))
    assert info_data.summary.member_count == 19

    # Members view slices 15 members at the DB layer (leaders first, then regular members)
    # and resolves display names ONLY for the current page's members (never the entire roster).
    find_queries_before = len(col.find_queries)
    pipelines_before = len(col.aggregate_pipelines)
    with patch(
        "services.party.queries.resolve_display_names",
        new=AsyncMock(side_effect=lambda *, user_ids, **_: {uid: beta_names[uid] for uid in user_ids}),
    ) as mock_member_names:
        page0 = await load_party_members_page(
            ctx=make_party_ctx(db, now=now + timedelta(seconds=3)),
            party=PartyRef.by_alias("beta"),
            page=0,
        )
        page0_user_ids = list(mock_member_names.await_args.kwargs["user_ids"])
        page1 = await load_party_members_page(
            ctx=make_party_ctx(db, now=now + timedelta(seconds=3)),
            party=PartyRef.by_id(p_beta.party.id),
            page=1,
        )
        page1_user_ids = list(mock_member_names.await_args.kwargs["user_ids"])

    assert len(col.find_queries) == find_queries_before
    assert len(col.aggregate_pipelines) == pipelines_before + 2
    page0_project = col.aggregate_pipelines[-2][1]["$project"]
    assert page0_project["total_members"] == {"$size": "$members"}
    assert "$slice" in page0_project["members"]
    assert page0_project["members"]["$slice"][1:] == [0, 15]
    page1_project = col.aggregate_pipelines[-1][1]["$project"]
    assert page1_project["total_members"] == {"$size": "$members"}
    assert "$slice" in page1_project["members"]
    assert page1_project["members"]["$slice"][1:] == [15, 15]

    assert page0.page.page == 0
    assert page0.page.page_size == 15
    assert page0.page.total_pages == 2
    assert page0.page.total_count == 19
    assert [m.user_id for m in page0.page.members] == [
        str(LEADER_ID),
        str(USER_3_ID),
        str(USER_4_ID),
        *(str(700000000000000000 + i) for i in range(12)),
    ]
    assert page0_user_ids == [m.user_id for m in page0.page.members]
    assert len(page0_user_ids) == 15
    assert set(page0.display_names) == set(page0_user_ids)

    assert len(page1.page.members) == 4
    assert [m.user_id for m in page1.page.members] == [str(700000000000000000 + i) for i in range(12, 16)]
    assert page1_user_ids == [m.user_id for m in page1.page.members]
    assert len(page1_user_ids) == 4
    assert set(page1.display_names) == set(page1_user_ids)

    # Autocomplete scopes: all, member, leader_or_admin + expired temp member exclusion.
    await join_server_party(
        ctx=make_party_ctx(db, now=now + timedelta(seconds=4)),
        actor=regular,
        party=PartyRef.by_alias("beta"),
        data=JoinPartyInput(membership_type="temporary", raw_duration="5m"),
    )
    member_candidates = await load_party_autocomplete_candidates(
        ctx=make_party_ctx(db, now=now + timedelta(minutes=1)),
        user=regular,
        scope="member",
    )
    assert [c.alias for c in member_candidates] == ["alpha", "beta"]

    member_candidates_after = await load_party_autocomplete_candidates(
        ctx=make_party_ctx(db, now=now + timedelta(minutes=6)),
        user=regular,
        scope="member",
    )
    assert [c.alias for c in member_candidates_after] == ["alpha"]

    leader_only = await load_party_autocomplete_candidates(
        ctx=make_party_ctx(db, now=now + timedelta(minutes=1)),
        user=regular,
        scope="leader_or_admin",
    )
    assert [c.alias for c in leader_only] == ["alpha"]

    admin_all = await load_party_autocomplete_candidates(
        ctx=make_party_ctx(db, now=now + timedelta(minutes=1)),
        user=admin,
        scope="leader_or_admin",
    )
    assert [c.alias for c in admin_all] == ["alpha", "beta"]

    admin_excluded = await load_party_autocomplete_candidates(
        ctx=make_party_ctx(db, now=now + timedelta(minutes=1)),
        user=admin,
        scope="leader_or_admin",
        exclude_alias="  ALPHA ",
    )
    assert [c.alias for c in admin_excluded] == ["beta"]

    # member_user_id override filters to the specified target user's active memberships.
    target_before_exp = await load_party_autocomplete_candidates(
        ctx=make_party_ctx(db, now=now + timedelta(minutes=1)),
        user=admin,
        scope="member",
        member_user_id=USER_2_ID,
    )
    assert [c.alias for c in target_before_exp] == ["alpha", "beta"]

    target_after_exp = await load_party_autocomplete_candidates(
        ctx=make_party_ctx(db, now=now + timedelta(minutes=6)),
        user=admin,
        scope="member",
        member_user_id=USER_2_ID,
    )
    assert [c.alias for c in target_after_exp] == ["alpha"]

    for unsupported_scope in ("all", "leader_or_admin"):
        with pytest.raises(ValueError, match="member_user_id"):
            await load_party_autocomplete_candidates(
                ctx=make_party_ctx(db, now=now + timedelta(minutes=1)),
                user=admin,
                scope=unsupported_scope,
                member_user_id=USER_2_ID,
            )

    # load_server_parties_page member_user_id respects temporary expiration and category intersection.
    member_list_before_exp = await load_server_parties_page(
        ctx=make_party_ctx(db, now=now + timedelta(minutes=1)),
        member_user_id=USER_2_ID,
        categories=[PartyCategory.BOSS],
    )
    assert [e.alias for e in member_list_before_exp.page.entries] == ["beta"]

    member_list_after_exp = await load_server_parties_page(
        ctx=make_party_ctx(db, now=now + timedelta(minutes=6)),
        member_user_id=USER_2_ID,
        categories=[PartyCategory.BOSS],
    )
    assert member_list_after_exp.page.entries == ()
    assert member_list_after_exp.page.total_count == 0

    # Non-member leader coverage: leader_user_id filter, leader_or_admin autocomplete, info card vs members page.
    await leave_server_party(
        ctx=make_party_ctx(db, now=now + timedelta(minutes=7)),
        actor=LEADER_ID,
        party=PartyRef.by_id(p_beta.party.id),
    )
    leader_page = await load_server_parties_page(
        ctx=make_party_ctx(db, now=now + timedelta(minutes=8)),
        leader_user_id=LEADER_ID,
    )
    assert [e.alias for e in leader_page.page.entries] == ["beta"]

    non_member_leader_ac = await load_party_autocomplete_candidates(
        ctx=make_party_ctx(db, now=now + timedelta(minutes=8)),
        user=leader,
        scope="leader_or_admin",
    )
    assert [c.alias for c in non_member_leader_ac] == ["beta"]

    with patch(
        "services.party.queries.resolve_display_names",
        new=AsyncMock(side_effect=lambda *, user_ids, **_: {uid: beta_names[uid] for uid in user_ids}),
    ) as mock_non_member_info:
        non_member_info = await load_party_info_card(
            ctx=make_party_ctx(db, now=now + timedelta(minutes=8)),
            party=PartyRef.by_id(p_beta.party.id),
        )
    assert set(mock_non_member_info.await_args.kwargs["user_ids"]) == {str(LEADER_ID), str(USER_3_ID)}
    assert non_member_info.summary.leader_ids == (str(LEADER_ID), str(USER_3_ID))
    assert non_member_info.summary.member_count == 18

    with patch(
        "services.party.queries.resolve_display_names",
        new=AsyncMock(side_effect=lambda *, user_ids, **_: {uid: beta_names[uid] for uid in user_ids}),
    ):
        non_member_roster = await load_party_members_page(
            ctx=make_party_ctx(db, now=now + timedelta(minutes=8)),
            party=PartyRef.by_id(p_beta.party.id),
            page=0,
            page_size=25,
        )
    assert all(m.user_id != str(LEADER_ID) for m in non_member_roster.page.members)
    assert non_member_roster.page.members[0].user_id == str(USER_3_ID)
