from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from data.party.constants import PartyCategory, PartyMembershipType
from services.party.members import (
    add_members_to_party,
    join_server_party,
    leave_server_party,
    promote_members_to_leaders,
)
from services.party.mutations import create_server_party, update_party_channel
from services.party.queries import (
    build_party_summary,
    load_party_autocomplete_candidates,
    load_party_info_card,
    load_party_members_page,
    load_server_parties_page,
)
from services.party.types import CreatePartyInput, JoinPartyInput, PartyByAlias, PartyById, PartyRef
from tests.factories import make_party
from tests.services.party.helpers import (
    ADMIN_ID,
    ADMIN_ROLE_ID,
    LEADER_ID,
    USER_2_ID,
    USER_3_ID,
    USER_4_ID,
    assert_party_error_context,
    make_member,
    make_party_ctx,
    patch_party_data_store,
)


async def test_sorted_info_members_pagination_and_autocomplete(monkeypatch: pytest.MonkeyPatch):
    store = patch_party_data_store(monkeypatch)
    leader = make_member(user_id=LEADER_ID)
    regular = make_member(user_id=USER_2_ID)
    admin = make_member(user_id=ADMIN_ID, role_ids=[ADMIN_ROLE_ID])
    curr_time = datetime(2026, 12, 4, 18, 0, 0, tzinfo=UTC)

    p_beta = await create_server_party(
        ctx=make_party_ctx(curr_time=curr_time),
        creator=LEADER_ID,
        data=CreatePartyInput(name="Beta", alias="beta", category=PartyCategory.BOSS),
    )
    assert p_beta.party.id is not None
    await create_server_party(
        ctx=make_party_ctx(curr_time=curr_time),
        creator=USER_2_ID,
        data=CreatePartyInput(name="Alpha", alias="alpha", category=PartyCategory.TRAINING),
    )

    u3 = make_member(user_id=USER_3_ID)
    u4 = make_member(user_id=USER_4_ID)
    extra_members = [make_member(user_id=700000000000000000 + i) for i in range(16)]
    await add_members_to_party(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(seconds=1)),
        actor=leader,
        party=PartyById(p_beta.party.id),
        targets=[u3, u4, *extra_members],
    )
    await promote_members_to_leaders(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(seconds=2)),
        actor=leader,
        party=PartyById(p_beta.party.id),
        targets=[u3],
    )

    list_page = await load_server_parties_page(ctx=make_party_ctx(curr_time=curr_time), page=0, page_size=1)
    assert list_page.page.total_count == 2
    assert list_page.page.total_pages == 2
    assert [e.alias for e in list_page.page.entries] == ["alpha"]

    filtered_cat_page = await load_server_parties_page(
        ctx=make_party_ctx(curr_time=curr_time),
        categories=[PartyCategory.TRAINING],
    )
    assert filtered_cat_page.page.total_count == 1
    assert [e.alias for e in filtered_cat_page.page.entries] == ["alpha"]

    filtered_member_page = await load_server_parties_page(
        ctx=make_party_ctx(curr_time=curr_time),
        member_user_id=USER_2_ID,
    )
    assert [e.alias for e in filtered_member_page.page.entries] == ["alpha"]

    # Info card calls get_party_summary (never full get_party or get_party_members) and resolves ONLY leader names.
    beta_names = {
        str(LEADER_ID): "Zed",
        str(USER_3_ID): "Aaron",
        str(USER_4_ID): "Aardvark",
        **{str(700000000000000000 + i): f"Member{i:02d}" for i in range(16)},
    }
    get_party_before = len(store.get_party_calls)
    summary_calls_before = len(store.get_party_summary_calls)
    members_calls_before = len(store.get_party_members_calls)
    with patch(
        "services.party.queries.resolve_display_names",
        new=AsyncMock(side_effect=lambda *, user_ids, **_: {str(uid): beta_names[str(uid)] for uid in user_ids}),
    ) as mock_info_names:
        info_data = await load_party_info_card(
            ctx=make_party_ctx(curr_time=curr_time + timedelta(seconds=3)),
            party=PartyByAlias("beta"),
        )
    assert len(store.get_party_calls) == get_party_before
    assert len(store.get_party_summary_calls) == summary_calls_before + 1
    assert len(store.get_party_members_calls) == members_calls_before
    assert mock_info_names.await_args is not None
    assert set(mock_info_names.await_args.kwargs["user_ids"]) == {LEADER_ID, USER_3_ID}
    assert info_data.summary.leader_ids == (LEADER_ID, USER_3_ID)
    assert info_data.summary.member_count == 19

    # Members view slices 15 members at the DB layer (leaders first, then regular members)
    # and resolves display names ONLY for the current page's members (never the entire roster).
    get_party_before = len(store.get_party_calls)
    members_calls_before = len(store.get_party_members_calls)
    with patch(
        "services.party.queries.resolve_display_names",
        new=AsyncMock(side_effect=lambda *, user_ids, **_: {str(uid): beta_names[str(uid)] for uid in user_ids}),
    ) as mock_member_names:
        page0 = await load_party_members_page(
            ctx=make_party_ctx(curr_time=curr_time + timedelta(seconds=3)),
            party=PartyByAlias("beta"),
            page=0,
        )
        assert mock_member_names.await_args is not None
        page0_user_ids = list(mock_member_names.await_args.kwargs["user_ids"])
        page1 = await load_party_members_page(
            ctx=make_party_ctx(curr_time=curr_time + timedelta(seconds=3)),
            party=PartyById(p_beta.party.id),
            page=1,
        )
        assert mock_member_names.await_args is not None
        page1_user_ids = list(mock_member_names.await_args.kwargs["user_ids"])

    assert len(store.get_party_calls) == get_party_before
    assert len(store.get_party_members_calls) == members_calls_before + 2
    assert store.get_party_members_calls[-2]["page"] == 0
    assert store.get_party_members_calls[-2]["page_size"] == 15
    assert store.get_party_members_calls[-1]["page"] == 1
    assert store.get_party_members_calls[-1]["page_size"] == 15

    assert page0.page.page == 0
    assert page0.page.page_size == 15
    assert page0.page.total_pages == 2
    assert page0.page.total_count == 19
    assert [m.user_id for m in page0.page.members] == [
        LEADER_ID,
        USER_3_ID,
        USER_4_ID,
        *(700000000000000000 + i for i in range(12)),
    ]
    assert page0_user_ids == [m.user_id for m in page0.page.members]
    assert len(page0_user_ids) == 15
    assert set(page0.display_names) == {str(uid) for uid in page0_user_ids}

    assert len(page1.page.members) == 4
    assert [m.user_id for m in page1.page.members] == [700000000000000000 + i for i in range(12, 16)]
    assert page1_user_ids == [m.user_id for m in page1.page.members]
    assert len(page1_user_ids) == 4
    assert set(page1.display_names) == {str(uid) for uid in page1_user_ids}

    # Autocomplete scopes: all, member, leader_or_admin + expired temp member exclusion.
    await join_server_party(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(seconds=4)),
        actor=regular,
        party=PartyByAlias("beta"),
        data=JoinPartyInput(membership_type=PartyMembershipType.TEMPORARY, raw_duration="5m"),
    )
    member_candidates = await load_party_autocomplete_candidates(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(minutes=1)),
        user=regular,
        scope="member",
    )
    assert [c.alias for c in member_candidates] == ["alpha", "beta"]

    member_candidates_after = await load_party_autocomplete_candidates(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(minutes=6)),
        user=regular,
        scope="member",
    )
    assert [c.alias for c in member_candidates_after] == ["alpha"]

    leader_only = await load_party_autocomplete_candidates(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(minutes=1)),
        user=regular,
        scope="leader_or_admin",
    )
    assert [c.alias for c in leader_only] == ["alpha"]

    admin_all = await load_party_autocomplete_candidates(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(minutes=1)),
        user=admin,
        scope="leader_or_admin",
    )
    assert [c.alias for c in admin_all] == ["alpha", "beta"]

    admin_excluded = await load_party_autocomplete_candidates(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(minutes=1)),
        user=admin,
        scope="leader_or_admin",
        exclude_alias="  ALPHA ",
    )
    assert [c.alias for c in admin_excluded] == ["beta"]

    # member_user_id override filters to the specified target user's active memberships.
    target_before_exp = await load_party_autocomplete_candidates(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(minutes=1)),
        user=admin,
        scope="member",
        member_user_id=USER_2_ID,
    )
    assert [c.alias for c in target_before_exp] == ["alpha", "beta"]

    target_after_exp = await load_party_autocomplete_candidates(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(minutes=6)),
        user=admin,
        scope="member",
        member_user_id=USER_2_ID,
    )
    assert [c.alias for c in target_after_exp] == ["alpha"]

    for unsupported_scope in ("all", "leader_or_admin"):
        with pytest.raises(ValueError, match="member_user_id"):
            await load_party_autocomplete_candidates(
                ctx=make_party_ctx(curr_time=curr_time + timedelta(minutes=1)),
                user=admin,
                scope=unsupported_scope,
                member_user_id=USER_2_ID,
            )

    # load_server_parties_page member_user_id respects temporary expiration and category intersection.
    member_list_before_exp = await load_server_parties_page(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(minutes=1)),
        member_user_id=USER_2_ID,
        categories=[PartyCategory.BOSS],
    )
    assert [e.alias for e in member_list_before_exp.page.entries] == ["beta"]

    member_list_after_exp = await load_server_parties_page(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(minutes=6)),
        member_user_id=USER_2_ID,
        categories=[PartyCategory.BOSS],
    )
    assert member_list_after_exp.page.entries == ()
    assert member_list_after_exp.page.total_count == 0

    # Non-member leader coverage: leader_user_id filter, leader_or_admin autocomplete, info card vs members page.
    await leave_server_party(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(minutes=7)),
        actor=LEADER_ID,
        party=PartyById(p_beta.party.id),
    )
    leader_page = await load_server_parties_page(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(minutes=8)),
        leader_user_id=LEADER_ID,
    )
    assert [e.alias for e in leader_page.page.entries] == ["beta"]

    non_member_leader_ac = await load_party_autocomplete_candidates(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(minutes=8)),
        user=leader,
        scope="leader_or_admin",
    )
    assert [c.alias for c in non_member_leader_ac] == ["beta"]

    with patch(
        "services.party.queries.resolve_display_names",
        new=AsyncMock(side_effect=lambda *, user_ids, **_: {str(uid): beta_names[str(uid)] for uid in user_ids}),
    ) as mock_non_member_info:
        non_member_info = await load_party_info_card(
            ctx=make_party_ctx(curr_time=curr_time + timedelta(minutes=8)),
            party=PartyById(p_beta.party.id),
        )
    assert mock_non_member_info.await_args is not None
    assert set(mock_non_member_info.await_args.kwargs["user_ids"]) == {LEADER_ID, USER_3_ID}
    assert non_member_info.summary.leader_ids == (LEADER_ID, USER_3_ID)
    assert non_member_info.summary.member_count == 18

    with patch(
        "services.party.queries.resolve_display_names",
        new=AsyncMock(side_effect=lambda *, user_ids, **_: {str(uid): beta_names[str(uid)] for uid in user_ids}),
    ):
        non_member_roster = await load_party_members_page(
            ctx=make_party_ctx(curr_time=curr_time + timedelta(minutes=8)),
            party=PartyById(p_beta.party.id),
            page=0,
            page_size=25,
        )
    assert all(m.user_id != LEADER_ID for m in non_member_roster.page.members)
    assert non_member_roster.page.members[0].user_id == USER_3_ID


async def test_build_party_summary_and_info_card_include_channel_id(monkeypatch: pytest.MonkeyPatch):
    patch_party_data_store(monkeypatch)
    curr_time = datetime(2026, 12, 4, 18, 0, 0, tzinfo=UTC)
    leader = make_member(user_id=LEADER_ID)

    created = await create_server_party(
        ctx=make_party_ctx(curr_time=curr_time),
        creator=leader,
        data=CreatePartyInput(name="Channel Party", alias="chanp", category=PartyCategory.BOSS),
    )
    assert build_party_summary(party=created.party).channel_id is None

    party_with_channel = make_party(
        id=created.party.id,
        server_id=created.party.server_id,
        name=created.party.name,
        alias=created.party.alias,
        category=created.party.category,
        access=created.party.access,
        role_id=9001,
        channel_id=777001,
        leader_ids=created.party.leader_ids,
        members=created.party.members,
    )
    built = build_party_summary(party=party_with_channel)
    assert built.channel_id == 777001
    assert built.role_id == 9001

    channel_obj = MagicMock(spec=discord.TextChannel)
    channel_obj.id = 777001
    channel_obj.guild = MagicMock(spec=discord.Guild, id=created.party.server_id)
    channel_obj.type = discord.ChannelType.text
    await update_party_channel(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(seconds=1)),
        actor=leader,
        party=PartyByAlias("chanp"),
        channel=channel_obj,
    )

    with patch(
        "services.party.queries.resolve_display_names",
        new=AsyncMock(return_value={str(LEADER_ID): "Leader"}),
    ):
        info = await load_party_info_card(
            ctx=make_party_ctx(curr_time=curr_time + timedelta(seconds=2)),
            party=PartyByAlias("chanp"),
        )
        members_view = await load_party_members_page(
            ctx=make_party_ctx(curr_time=curr_time + timedelta(seconds=2)),
            party=PartyByAlias("chanp"),
        )
    assert info.summary.channel_id == 777001
    assert members_view.summary.channel_id == 777001


async def test_party_queries_isolate_rotation_parties(monkeypatch: pytest.MonkeyPatch):
    from data.party.constants import PartyKind
    from services.party.errors import PartyError, PartyErrorCode
    from tests.factories import make_party_member
    from tests.services.party.helpers import GUILD_ID

    store = patch_party_data_store(monkeypatch)
    curr_time = datetime(2026, 12, 4, 18, 0, 0, tzinfo=UTC)
    leader = make_member(user_id=LEADER_ID)
    admin = make_member(user_id=ADMIN_ID, role_ids=[ADMIN_ROLE_ID])

    await create_server_party(
        ctx=make_party_ctx(curr_time=curr_time),
        creator=leader,
        data=CreatePartyInput(name="Standard", alias="std", category=PartyCategory.TRAINING),
    )
    rot_party = make_party(
        server_id=GUILD_ID,
        name="Grind Rotation",
        alias="grind",
        category=PartyCategory.TRAINING,
        party_kind=PartyKind.ROTATION,
        channel_id=888001,
        leader_ids=(LEADER_ID,),
        members=(make_party_member(user_id=LEADER_ID),),
    )
    store.parties[rot_party.id] = rot_party

    list_page = await load_server_parties_page(ctx=make_party_ctx(curr_time=curr_time))
    assert [entry.alias for entry in list_page.page.entries] == ["std"]

    for scope in ("all", "member", "leader_or_admin"):
        actor = admin if scope == "leader_or_admin" else leader
        candidates = await load_party_autocomplete_candidates(
            ctx=make_party_ctx(curr_time=curr_time),
            user=actor,
            scope=scope,
        )
        assert [c.alias for c in candidates] == ["std"]

    refs: tuple[PartyRef, ...] = (PartyByAlias("grind"), PartyById(rot_party.id))
    for ref in refs:
        with pytest.raises(PartyError) as info_exc:
            await load_party_info_card(ctx=make_party_ctx(curr_time=curr_time), party=ref)
        assert info_exc.value.code is PartyErrorCode.ROTATION_PARTY
        info_ctx = assert_party_error_context(info_exc.value)
        assert info_ctx.action == "view"
        assert info_ctx.channel_id == "888001"

        with pytest.raises(PartyError) as members_exc:
            await load_party_members_page(ctx=make_party_ctx(curr_time=curr_time), party=ref)
        assert members_exc.value.code is PartyErrorCode.ROTATION_PARTY
        members_ctx = assert_party_error_context(members_exc.value)
        assert members_ctx.action == "view"
        assert members_ctx.channel_id == "888001"
