from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from data.common.types import UNSET
from data.party.constants import PartyAccess, PartyCategory, PartyMembershipType
from services.party.errors import PartyError, PartyErrorCode
from services.party.members import add_members_to_party, join_server_party
from services.party.mutations import (
    create_server_party,
    delete_server_party,
    edit_server_party,
    prepare_party_delete,
    prepare_party_edit,
)
from services.party.queries import load_party_info_card, load_party_members_page
from services.party.scheduler import PartyExpirationScheduler, set_party_expiration_scheduler
from services.party.types import AddPartyMembersInput, CreatePartyInput, EditPartyInput, JoinPartyInput, PartyRef
from tests.services.party.helpers import (
    ADMIN_ID,
    ADMIN_ROLE_ID,
    GUILD_ID,
    LEADER_ID,
    USER_2_ID,
    USER_3_ID,
    make_member,
    make_party_ctx,
    make_role_obj,
    patch_party_data_store,
)


async def test_create_and_edit_server_party_rules_and_permissions(monkeypatch: pytest.MonkeyPatch):
    patch_party_data_store(monkeypatch)
    leader = make_member(user_id=LEADER_ID)
    admin = make_member(user_id=ADMIN_ID, role_ids=[ADMIN_ROLE_ID])
    outsider = make_member(user_id=USER_2_ID)
    curr_time = datetime(2026, 12, 4, 10, 0, 0, tzinfo=UTC)

    with pytest.raises(PartyError) as reserved_exc:
        await create_server_party(
            ctx=make_party_ctx(),
            creator=LEADER_ID,
            data=CreatePartyInput(name="Lucid", alias="CREATE", category="boss"),
        )
    assert reserved_exc.value.code is PartyErrorCode.ALIAS_RESERVED

    created = await create_server_party(
        ctx=make_party_ctx(curr_time=curr_time),
        creator=LEADER_ID,
        data=CreatePartyInput(
            name="  Hard   Lucid\nRun ",
            alias="  Lucid_1 ",
            category="boss",
            access="public",
            description="  Min clear\nrun ",
            creator_bio="  Bishop\n270 ",
        ),
    )
    assert created.party.name == "Hard Lucid Run"
    assert created.party.alias == "lucid_1"
    assert created.party.description == "Min clear run"
    assert created.party.leader_ids == [LEADER_ID]
    assert created.party.members[0].bio == "Bishop 270"
    assert created.party.members[0].membership_type == PartyMembershipType.PERMANENT

    with pytest.raises(PartyError) as dup_exc:
        await create_server_party(
            ctx=make_party_ctx(),
            creator=USER_2_ID,
            data=CreatePartyInput(name="Other", alias="LUCID_1", category="boss"),
        )
    assert dup_exc.value.code is PartyErrorCode.ALREADY_EXISTS
    assert dup_exc.value.context.alias == "lucid_1"

    await create_server_party(
        ctx=make_party_ctx(curr_time=curr_time),
        creator=USER_2_ID,
        data=CreatePartyInput(name="Will Run", alias="will", category="boss"),
    )

    with pytest.raises(PartyError) as perm_exc:
        await prepare_party_edit(ctx=make_party_ctx(), actor=outsider, party=PartyRef.by_alias("lucid_1"))
    assert perm_exc.value.code is PartyErrorCode.PERMISSION_DENIED
    assert perm_exc.value.context.action == "edit"
    assert perm_exc.value.context.is_leaderless is False

    with pytest.raises(PartyError) as edit_perm_exc:
        await edit_server_party(
            ctx=make_party_ctx(),
            actor=outsider,
            party_id=created.party.id,
            changes=EditPartyInput(name="Hijacked"),
        )
    assert edit_perm_exc.value.code is PartyErrorCode.PERMISSION_DENIED

    # Leader can keep same normalized alias and clear description.
    edit_ctx = await prepare_party_edit(ctx=make_party_ctx(), actor=leader, party=PartyRef.by_alias("LUCID_1"))
    assert edit_ctx.party.alias == "lucid_1"
    edited_leader = await edit_server_party(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(minutes=1)),
        actor=leader,
        party_id=created.party.id,
        changes=EditPartyInput(
            name="Chaos Lucid",
            alias="LUCID_1",
            category=PartyCategory.OTHER,
            access=PartyAccess.PRIVATE,
            description="   ",
        ),
    )
    assert edited_leader.previous.alias == "lucid_1"
    assert edited_leader.party.name == "Chaos Lucid"
    assert edited_leader.party.alias == "lucid_1"
    assert edited_leader.party.category == PartyCategory.OTHER
    assert edited_leader.party.access == PartyAccess.PRIVATE
    assert edited_leader.party.description is None

    # Renaming to an existing server alias fails cleanly.
    with pytest.raises(PartyError) as rename_dup:
        await edit_server_party(
            ctx=make_party_ctx(),
            actor=leader,
            party_id=created.party.id,
            changes=EditPartyInput(alias="will"),
        )
    assert rename_dup.value.code is PartyErrorCode.ALREADY_EXISTS
    assert rename_dup.value.context.alias == "will"

    # Server admin can edit too even without being a party leader.
    edited_admin = await edit_server_party(
        ctx=make_party_ctx(),
        actor=admin,
        party_id=created.party.id,
        changes=EditPartyInput(alias="lucid2", name=UNSET),
    )
    assert edited_admin.party.alias == "lucid2"
    assert edited_admin.party.name == "Chaos Lucid"


async def test_delete_server_party_permissions_and_cleanup(monkeypatch: pytest.MonkeyPatch):
    patch_party_data_store(monkeypatch)
    leader = make_member(user_id=LEADER_ID)
    member = make_member(user_id=USER_3_ID)
    admin = make_member(user_id=ADMIN_ID, role_ids=[ADMIN_ROLE_ID])
    curr_time = datetime(2026, 12, 4, 15, 0, 0, tzinfo=UTC)

    created = await create_server_party(
        ctx=make_party_ctx(curr_time=curr_time),
        creator=LEADER_ID,
        data=CreatePartyInput(name="Quest Party", alias="quest", category="quest"),
    )
    assert created.party.id is not None
    await add_members_to_party(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(seconds=1)),
        actor=leader,
        party=PartyRef.by_id(created.party.id),
        targets=[member],
    )

    with pytest.raises(PartyError) as prep_del_perm:
        await prepare_party_delete(
            ctx=make_party_ctx(curr_time=curr_time), actor=member, party=PartyRef.by_alias("quest")
        )
    assert prep_del_perm.value.code is PartyErrorCode.PERMISSION_DENIED
    with pytest.raises(PartyError) as del_perm_exc:
        await delete_server_party(
            ctx=make_party_ctx(curr_time=curr_time), actor=member, party=PartyRef.by_alias("quest")
        )
    assert del_perm_exc.value.code is PartyErrorCode.PERMISSION_DENIED

    del_ctx = await prepare_party_delete(
        ctx=make_party_ctx(curr_time=curr_time), actor=admin, party=PartyRef.by_alias("quest")
    )
    assert del_ctx.party.alias == "quest"
    assert del_ctx.party.id is not None
    deleted = await delete_server_party(
        ctx=make_party_ctx(curr_time=curr_time),
        actor=admin,
        party=PartyRef.by_id(del_ctx.party.id),
    )
    assert deleted.party.alias == "quest"

    with pytest.raises(PartyError) as info_nf:
        await load_party_info_card(ctx=make_party_ctx(curr_time=curr_time), party=PartyRef.by_alias("quest"))
    assert info_nf.value.code is PartyErrorCode.PARTY_NOT_FOUND
    with pytest.raises(PartyError) as members_nf:
        await load_party_members_page(ctx=make_party_ctx(curr_time=curr_time), party=PartyRef.by_alias("quest"))
    assert members_nf.value.code is PartyErrorCode.PARTY_NOT_FOUND


async def test_create_raises_party_not_found_on_concurrent_delete_and_delete_fetches_uncached_role(
    monkeypatch: pytest.MonkeyPatch,
):
    patch_party_data_store(monkeypatch)
    t0 = datetime(2026, 12, 5, 14, 0, 0, tzinfo=UTC)
    leader = make_member(user_id=LEADER_ID)
    bot_top = make_role_obj(role_id=888000000000000099, name="GrouchiBot", position=10)
    created_role = make_role_obj(role_id=888000000000000030, name="Party-gone", position=1)

    guild = MagicMock(spec=discord.Guild)
    guild.id = GUILD_ID
    guild.me = MagicMock(
        spec=discord.Member,
        top_role=bot_top,
        guild_permissions=discord.Permissions(manage_roles=True),
    )
    guild.get_role = MagicMock(return_value=None)
    guild.fetch_role = AsyncMock(return_value=created_role)
    guild.create_role = AsyncMock(return_value=created_role)
    guild.get_member = MagicMock(return_value=leader)

    # 1. Concurrent delete during create_server_party (update_party returns None) cleans up role & raises.
    with (
        patch("services.party.mutations.update_party", new=AsyncMock(return_value=None)),
        pytest.raises(PartyError) as exc_info,
    ):
        await create_server_party(
            ctx=make_party_ctx(guild=guild, curr_time=t0),
            creator=leader,
            data=CreatePartyInput(name="Deleted Mid Create", alias="gone", category="other"),
        )
    assert exc_info.value.code is PartyErrorCode.PARTY_NOT_FOUND
    assert exc_info.value.context.alias is None
    assert exc_info.value.context.party_id is not None
    created_role.delete.assert_awaited_once_with(reason="Cleanup role for deleted party 'gone'")

    # 2. Normal create followed by immediate delete with uncached role still deletes via guild.fetch_role.
    created_role.delete.reset_mock()
    leader.add_roles = AsyncMock()
    created = await create_server_party(
        ctx=make_party_ctx(guild=guild, curr_time=t0 + timedelta(seconds=1)),
        creator=leader,
        data=CreatePartyInput(name="Quick Delete", alias="qdel", category="other"),
    )
    assert created.party.id is not None
    del_res = await delete_server_party(
        ctx=make_party_ctx(guild=guild, curr_time=t0 + timedelta(seconds=2)),
        actor=leader,
        party=PartyRef.by_id(created.party.id),
    )
    assert del_res.role_warnings == ()
    guild.fetch_role.assert_awaited_with(created_role.id)
    created_role.delete.assert_awaited_once_with(reason="Deleted party 'qdel'")


async def test_delete_party_invalidates_scheduler_with_earliest_temp_expiry(monkeypatch: pytest.MonkeyPatch):
    patch_party_data_store(monkeypatch)
    curr_time = datetime(2026, 12, 4, 15, 0, 0, tzinfo=UTC)
    leader = make_member(user_id=LEADER_ID)
    u2 = make_member(user_id=USER_2_ID)
    u3 = make_member(user_id=USER_3_ID)

    await create_server_party(
        ctx=make_party_ctx(curr_time=curr_time),
        creator=leader,
        data=CreatePartyInput(name="Perm Only", alias="permdel", category="boss"),
    )
    await create_server_party(
        ctx=make_party_ctx(curr_time=curr_time),
        creator=leader,
        data=CreatePartyInput(name="With Temps", alias="tempdel", category="boss"),
    )
    await join_server_party(
        ctx=make_party_ctx(curr_time=curr_time),
        actor=u2,
        party=PartyRef.by_alias("tempdel"),
        data=JoinPartyInput(membership_type="temporary", raw_duration="30m"),
    )
    await add_members_to_party(
        ctx=make_party_ctx(curr_time=curr_time),
        actor=leader,
        party=PartyRef.by_alias("tempdel"),
        targets=[u3],
        data=AddPartyMembersInput(membership_type="temporary", raw_duration="10m"),
    )

    mock_scheduler = MagicMock(spec=PartyExpirationScheduler)
    set_party_expiration_scheduler(mock_scheduler)

    # Deleting a party with only permanent members does not invalidate
    await delete_server_party(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(minutes=1)),
        actor=leader,
        party=PartyRef.by_alias("permdel"),
    )
    mock_scheduler.invalidate_expiry.assert_not_called()

    # Deleting a party with temporary members invalidates with their earliest expires_at
    await delete_server_party(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(minutes=1)),
        actor=leader,
        party=PartyRef.by_alias("tempdel"),
    )
    mock_scheduler.invalidate_expiry.assert_called_once_with(cleared_expires_at=curr_time + timedelta(minutes=10))
