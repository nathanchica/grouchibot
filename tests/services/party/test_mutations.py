import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from pydantic import ValidationError

from data.common.errors import PartyChannelAlreadyAssignedError
from data.party.constants import PartyAccess, PartyCategory, PartyMembershipType
from services.party.errors import PartyError, PartyErrorCode
from services.party.members import (
    add_members_to_party,
    demote_leaders_from_party,
    join_server_party,
    leave_server_party,
)
from services.party.mutations import (
    create_server_party,
    delete_server_party,
    edit_server_party,
    prepare_party_channel_edit,
    prepare_party_delete,
    prepare_party_edit,
    update_party_channel,
)
from services.party.queries import load_party_info_card, load_party_members_page
from services.party.scheduler import PartyExpirationScheduler, set_party_expiration_scheduler
from services.party.types import (
    DEFAULT_PARTY_LOCKS,
    AddPartyMembersInput,
    CreatePartyInput,
    EditPartyInput,
    JoinPartyInput,
    PartyByAlias,
    PartyById,
    PartyRef,
)
from services.party.validation import map_party_validation_error
from tests.services.party.helpers import (
    ADMIN_ID,
    ADMIN_ROLE_ID,
    GUILD_ID,
    LEADER_ID,
    OTHER_GUILD_ID,
    USER_2_ID,
    USER_3_ID,
    assert_party_error_context,
    make_member,
    make_party_ctx,
    make_role_obj,
    patch_party_data_store,
)
from utils.types import UNSET


async def test_create_and_edit_server_party_rules_and_permissions(monkeypatch: pytest.MonkeyPatch):
    patch_party_data_store(monkeypatch)
    leader = make_member(user_id=LEADER_ID)
    admin = make_member(user_id=ADMIN_ID, role_ids=[ADMIN_ROLE_ID])
    outsider = make_member(user_id=USER_2_ID)
    curr_time = datetime(2026, 12, 4, 10, 0, 0, tzinfo=UTC)

    with pytest.raises(ValidationError) as reserved_exc:
        CreatePartyInput(name="Lucid", alias="CREATE", category=PartyCategory.BOSS)
    mapped_reserved = map_party_validation_error(error=reserved_exc.value)
    assert mapped_reserved is not None
    assert mapped_reserved[0].code is PartyErrorCode.ALIAS_RESERVED

    created = await create_server_party(
        ctx=make_party_ctx(curr_time=curr_time),
        creator=LEADER_ID,
        data=CreatePartyInput(
            name="  Hard   Lucid\nRun ",
            alias="  Lucid_1 ",
            category=PartyCategory.BOSS,
            access=PartyAccess.PUBLIC,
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
            data=CreatePartyInput(name="Other", alias="LUCID_1", category=PartyCategory.BOSS),
        )
    assert dup_exc.value.code is PartyErrorCode.ALREADY_EXISTS
    assert assert_party_error_context(dup_exc.value).alias == "lucid_1"

    await create_server_party(
        ctx=make_party_ctx(curr_time=curr_time),
        creator=USER_2_ID,
        data=CreatePartyInput(name="Will Run", alias="will", category=PartyCategory.BOSS),
    )

    with pytest.raises(PartyError) as perm_exc:
        await prepare_party_edit(ctx=make_party_ctx(), actor=outsider, party=PartyByAlias("lucid_1"))
    assert perm_exc.value.code is PartyErrorCode.PERMISSION_DENIED
    perm_ctx = assert_party_error_context(perm_exc.value)
    assert perm_ctx.action == "edit"
    assert perm_ctx.is_leaderless is False

    with pytest.raises(PartyError) as edit_perm_exc:
        await edit_server_party(
            ctx=make_party_ctx(),
            actor=outsider,
            party_id=created.party.id,
            changes=EditPartyInput(name="Hijacked"),
        )
    assert edit_perm_exc.value.code is PartyErrorCode.PERMISSION_DENIED

    # Leader can keep same normalized alias and clear description.
    edit_ctx = await prepare_party_edit(ctx=make_party_ctx(), actor=leader, party=PartyByAlias("LUCID_1"))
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
    assert assert_party_error_context(rename_dup.value).alias == "will"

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
        data=CreatePartyInput(name="Quest Party", alias="quest", category=PartyCategory.QUEST),
    )
    assert created.party.id is not None
    await add_members_to_party(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(seconds=1)),
        actor=leader,
        party=PartyById(created.party.id),
        targets=[member],
    )

    with pytest.raises(PartyError) as prep_del_perm:
        await prepare_party_delete(ctx=make_party_ctx(curr_time=curr_time), actor=member, party=PartyByAlias("quest"))
    assert prep_del_perm.value.code is PartyErrorCode.PERMISSION_DENIED
    with pytest.raises(PartyError) as del_perm_exc:
        await delete_server_party(ctx=make_party_ctx(curr_time=curr_time), actor=member, party=PartyByAlias("quest"))
    assert del_perm_exc.value.code is PartyErrorCode.PERMISSION_DENIED

    del_ctx = await prepare_party_delete(
        ctx=make_party_ctx(curr_time=curr_time), actor=admin, party=PartyByAlias("quest")
    )
    assert del_ctx.party.alias == "quest"
    assert del_ctx.party.id is not None
    deleted = await delete_server_party(
        ctx=make_party_ctx(curr_time=curr_time),
        actor=admin,
        party=PartyById(del_ctx.party.id),
    )
    assert deleted.party.alias == "quest"

    with pytest.raises(PartyError) as info_nf:
        await load_party_info_card(ctx=make_party_ctx(curr_time=curr_time), party=PartyByAlias("quest"))
    assert info_nf.value.code is PartyErrorCode.PARTY_NOT_FOUND
    with pytest.raises(PartyError) as members_nf:
        await load_party_members_page(ctx=make_party_ctx(curr_time=curr_time), party=PartyByAlias("quest"))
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
            data=CreatePartyInput(name="Deleted Mid Create", alias="gone", category=PartyCategory.OTHER),
        )
    assert exc_info.value.code is PartyErrorCode.PARTY_NOT_FOUND
    exc_ctx = assert_party_error_context(exc_info.value)
    assert exc_ctx.alias is None
    assert exc_ctx.party_id is not None
    created_role.delete.assert_awaited_once_with(reason="Cleanup role for deleted party 'gone'")

    # 2. Normal create followed by immediate delete with uncached role still deletes via guild.fetch_role.
    created_role.delete.reset_mock()
    leader.add_roles = AsyncMock()
    created = await create_server_party(
        ctx=make_party_ctx(guild=guild, curr_time=t0 + timedelta(seconds=1)),
        creator=leader,
        data=CreatePartyInput(name="Quick Delete", alias="qdel", category=PartyCategory.OTHER),
    )
    assert created.party.id is not None
    del_res = await delete_server_party(
        ctx=make_party_ctx(guild=guild, curr_time=t0 + timedelta(seconds=2)),
        actor=leader,
        party=PartyById(created.party.id),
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
        data=CreatePartyInput(name="Perm Only", alias="permdel", category=PartyCategory.BOSS),
    )
    await create_server_party(
        ctx=make_party_ctx(curr_time=curr_time),
        creator=leader,
        data=CreatePartyInput(name="With Temps", alias="tempdel", category=PartyCategory.BOSS),
    )
    await join_server_party(
        ctx=make_party_ctx(curr_time=curr_time),
        actor=u2,
        party=PartyByAlias("tempdel"),
        data=JoinPartyInput(membership_type=PartyMembershipType.TEMPORARY, raw_duration="30m"),
    )
    await add_members_to_party(
        ctx=make_party_ctx(curr_time=curr_time),
        actor=leader,
        party=PartyByAlias("tempdel"),
        targets=[u3],
        data=AddPartyMembersInput(membership_type=PartyMembershipType.TEMPORARY, raw_duration="10m"),
    )

    mock_scheduler = MagicMock(spec=PartyExpirationScheduler)
    set_party_expiration_scheduler(mock_scheduler)

    # Deleting a party with only permanent members does not invalidate
    await delete_server_party(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(minutes=1)),
        actor=leader,
        party=PartyByAlias("permdel"),
    )
    mock_scheduler.invalidate_expiry.assert_not_called()

    # Deleting a party with temporary members invalidates with their earliest expires_at
    await delete_server_party(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(minutes=1)),
        actor=leader,
        party=PartyByAlias("tempdel"),
    )
    mock_scheduler.invalidate_expiry.assert_called_once_with(cleared_expires_at=curr_time + timedelta(minutes=10))


async def test_prepare_and_update_party_channel_permissions_validation_and_conflicts(
    monkeypatch: pytest.MonkeyPatch,
):
    store = patch_party_data_store(monkeypatch)
    curr_time = datetime(2026, 12, 6, 12, 0, 0, tzinfo=UTC)
    leader = make_member(user_id=LEADER_ID)
    member = make_member(user_id=USER_2_ID)
    outsider = make_member(user_id=USER_3_ID)
    admin = make_member(user_id=ADMIN_ID, role_ids=[ADMIN_ROLE_ID])

    p1 = await create_server_party(
        ctx=make_party_ctx(curr_time=curr_time),
        creator=leader,
        data=CreatePartyInput(name="Alpha", alias="alpha", category=PartyCategory.BOSS),
    )
    assert p1.party.id is not None
    await add_members_to_party(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(seconds=1)),
        actor=leader,
        party=PartyById(p1.party.id),
        targets=[member],
    )
    p2 = await create_server_party(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(seconds=2)),
        creator=member,
        data=CreatePartyInput(name="Beta", alias="beta", category=PartyCategory.BOSS),
    )
    assert p2.party.id is not None

    text_chan = SimpleNamespace(id=700001, guild_id=GUILD_ID, guild=None, type=discord.ChannelType.text)
    public_thread = SimpleNamespace(id=700002, guild_id=GUILD_ID, guild=None, type=discord.ChannelType.public_thread)
    private_thread = SimpleNamespace(id=700003, guild_id=GUILD_ID, guild=None, type=discord.ChannelType.private_thread)
    voice_chan = SimpleNamespace(id=700004, guild_id=GUILD_ID, guild=None, type=discord.ChannelType.voice)
    other_guild_chan = SimpleNamespace(id=700005, guild_id=OTHER_GUILD_ID, guild=None, type=discord.ChannelType.text)

    # Regular members and outsiders cannot prepare or update party channels.
    for unauthorized in (member, outsider):
        with pytest.raises(PartyError) as prep_perm:
            await prepare_party_channel_edit(
                ctx=make_party_ctx(curr_time=curr_time + timedelta(seconds=3)),
                actor=unauthorized,
                party=PartyByAlias("alpha"),
            )
        assert prep_perm.value.code is PartyErrorCode.PERMISSION_DENIED
        prep_perm_ctx = assert_party_error_context(prep_perm.value)
        assert prep_perm_ctx.action == "channel"
        assert prep_perm_ctx.alias == "alpha"
        assert prep_perm_ctx.is_leaderless is False

        with pytest.raises(PartyError) as upd_perm:
            await update_party_channel(
                ctx=make_party_ctx(curr_time=curr_time + timedelta(seconds=3)),
                actor=unauthorized,
                party=PartyById(p1.party.id),
                channel=text_chan,
            )
        assert upd_perm.value.code is PartyErrorCode.PERMISSION_DENIED
        assert assert_party_error_context(upd_perm.value).action == "channel"

    # Missing party returns PARTY_NOT_FOUND.
    with pytest.raises(PartyError) as missing_exc:
        await prepare_party_channel_edit(
            ctx=make_party_ctx(curr_time=curr_time),
            actor=leader,
            party=PartyByAlias("missing"),
        )
    assert missing_exc.value.code is PartyErrorCode.PARTY_NOT_FOUND

    # Invalid channel type or cross-guild channel is rejected before touching the store.
    for bad_chan in (voice_chan, other_guild_chan):
        with pytest.raises(PartyError) as bad_exc:
            await update_party_channel(
                ctx=make_party_ctx(curr_time=curr_time + timedelta(seconds=4)),
                actor=leader,
                party=PartyById(p1.party.id),
                channel=bad_chan,
            )
        assert bad_exc.value.code is PartyErrorCode.CHANNEL_INVALID_TYPE
        assert assert_party_error_context(bad_exc.value).channel_id == str(bad_chan.id)

    # Leader can prepare and attach a text channel.
    prep = await prepare_party_channel_edit(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(seconds=5)),
        actor=leader,
        party=PartyByAlias("alpha"),
    )
    assert prep.party.channel_id is None
    assert prep.role_warnings == ()

    res_attach = await update_party_channel(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(seconds=6)),
        actor=leader,
        party=PartyById(p1.party.id),
        channel=text_chan,
    )
    assert res_attach.changed is True
    assert res_attach.previous_channel_id is None
    assert res_attach.party.channel_id == text_chan.id
    assert res_attach.role_warnings == ()

    # Re-selecting the already attached channel short-circuits cleanly without calling update_party.
    with patch("services.party.mutations.update_party", new=AsyncMock()) as mock_update:
        res_noop = await update_party_channel(
            ctx=make_party_ctx(curr_time=curr_time + timedelta(seconds=7)),
            actor=leader,
            party=PartyById(p1.party.id),
            channel=text_chan,
        )
    mock_update.assert_not_awaited()
    assert res_noop.changed is False
    assert res_noop.previous_channel_id == text_chan.id
    assert res_noop.party.channel_id == text_chan.id

    # Non-member party leader retains access after leaving the party.
    await leave_server_party(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(seconds=8)),
        actor=leader,
        party=PartyById(p1.party.id),
    )
    non_member_prep = await prepare_party_channel_edit(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(seconds=9)),
        actor=leader,
        party=PartyById(p1.party.id),
    )
    assert non_member_prep.party.channel_id == text_chan.id
    res_thread = await update_party_channel(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(seconds=10)),
        actor=leader,
        party=PartyById(p1.party.id),
        channel=public_thread,
    )
    assert res_thread.changed is True
    assert res_thread.previous_channel_id == text_chan.id
    assert res_thread.party.channel_id == public_thread.id

    # Server admin can replace with an uncached private thread without being a member or leader.
    res_private_thread = await update_party_channel(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(seconds=11)),
        actor=admin,
        party=PartyById(p1.party.id),
        channel=private_thread,
    )
    assert res_private_thread.changed is True
    assert res_private_thread.previous_channel_id == public_thread.id
    assert res_private_thread.party.channel_id == private_thread.id

    # 1:1 per-server conflict rejects without stealing the link, naming the owning party alias.
    with pytest.raises(PartyError) as conflict_exc:
        await update_party_channel(
            ctx=make_party_ctx(curr_time=curr_time + timedelta(seconds=12)),
            actor=member,
            party=PartyById(p2.party.id),
            channel=private_thread,
        )
    assert conflict_exc.value.code is PartyErrorCode.CHANNEL_ALREADY_ATTACHED
    conflict_ctx = assert_party_error_context(conflict_exc.value)
    assert conflict_ctx.channel_id == str(private_thread.id)
    assert conflict_ctx.conflict_alias == "alpha"
    assert store.parties[p1.party.id].channel_id == private_thread.id
    assert store.parties[p2.party.id].channel_id is None

    # Different server can attach the same numeric channel ID independently.
    other_ctx = make_party_ctx(guild_id=OTHER_GUILD_ID, curr_time=curr_time + timedelta(seconds=12))
    other_party = await create_server_party(
        ctx=other_ctx,
        creator=outsider,
        data=CreatePartyInput(name="Other Server", alias="other", category=PartyCategory.BOSS),
    )
    assert other_party.party.id is not None
    other_server_chan = SimpleNamespace(
        id=private_thread.id,
        guild_id=OTHER_GUILD_ID,
        guild=None,
        type=discord.ChannelType.private_thread,
    )
    other_res = await update_party_channel(
        ctx=other_ctx,
        actor=outsider,
        party=PartyById(other_party.party.id),
        channel=other_server_chan,
    )
    assert other_res.party.channel_id == private_thread.id

    # Concurrent unique-index race without owner_alias maps cleanly to CHANNEL_ALREADY_ATTACHED.
    with (
        patch(
            "services.party.mutations.update_party",
            new=AsyncMock(side_effect=PartyChannelAlreadyAssignedError(channel_id=private_thread.id, owner_alias=None)),
        ),
        pytest.raises(PartyError) as race_exc,
    ):
        await update_party_channel(
            ctx=make_party_ctx(curr_time=curr_time + timedelta(seconds=13)),
            actor=member,
            party=PartyById(p2.party.id),
            channel=private_thread,
        )
    assert race_exc.value.code is PartyErrorCode.CHANNEL_ALREADY_ATTACHED
    race_ctx = assert_party_error_context(race_exc.value)
    assert race_ctx.channel_id == str(private_thread.id)
    assert race_ctx.conflict_alias is None

    # Clearing sets channel_id=None and frees the channel for another party in the server.
    res_clear = await update_party_channel(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(seconds=14)),
        actor=leader,
        party=PartyById(p1.party.id),
        channel=None,
    )
    assert res_clear.changed is True
    assert res_clear.previous_channel_id == private_thread.id
    assert res_clear.party.channel_id is None

    # Re-clearing when already None is a clean no-op.
    with patch("services.party.mutations.update_party", new=AsyncMock()) as mock_clear_noop:
        res_clear_noop = await update_party_channel(
            ctx=make_party_ctx(curr_time=curr_time + timedelta(seconds=15)),
            actor=admin,
            party=PartyById(p1.party.id),
            channel=None,
        )
    mock_clear_noop.assert_not_awaited()
    assert res_clear_noop.changed is False
    assert res_clear_noop.previous_channel_id is None

    # Now Beta can attach the freed private thread.
    res_beta = await update_party_channel(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(seconds=16)),
        actor=member,
        party=PartyById(p2.party.id),
        channel=private_thread,
    )
    assert res_beta.party.channel_id == private_thread.id

    # Leaderless party rejects regular members with is_leaderless=True while allowing admins.
    await demote_leaders_from_party(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(seconds=17)),
        actor=admin,
        party=PartyById(p1.party.id),
        targets=[leader],
    )
    with pytest.raises(PartyError) as leaderless_exc:
        await prepare_party_channel_edit(
            ctx=make_party_ctx(curr_time=curr_time + timedelta(seconds=18)),
            actor=member,
            party=PartyById(p1.party.id),
        )
    assert leaderless_exc.value.code is PartyErrorCode.PERMISSION_DENIED
    assert assert_party_error_context(leaderless_exc.value).is_leaderless is True

    admin_prep = await prepare_party_channel_edit(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(seconds=18)),
        actor=admin,
        party=PartyById(p1.party.id),
    )
    assert admin_prep.party.id == p1.party.id

    # Concurrent demotion while waiting for the party lock fails the locked permission re-check.
    async with DEFAULT_PARTY_LOCKS.acquire((GUILD_ID, str(p2.party.id))):
        pending_update = asyncio.create_task(
            update_party_channel(
                ctx=make_party_ctx(curr_time=curr_time + timedelta(seconds=20)),
                actor=member,
                party=PartyById(p2.party.id),
                channel=None,
            )
        )
        await asyncio.sleep(0)
        await store.delete_party_leaders(
            party_id=p2.party.id,
            server_id=GUILD_ID,
            user_ids=[member.id],
            curr_time=curr_time + timedelta(seconds=19),
        )

    with pytest.raises(PartyError) as demoted_exc:
        await pending_update
    assert demoted_exc.value.code is PartyErrorCode.PERMISSION_DENIED
    assert assert_party_error_context(demoted_exc.value).is_leaderless is True
    assert store.parties[p2.party.id].channel_id == private_thread.id


async def test_update_party_channel_reconciles_expired_member_roles_and_survives_rename(
    monkeypatch: pytest.MonkeyPatch,
):
    store = patch_party_data_store(monkeypatch)
    curr_time = datetime(2026, 12, 6, 15, 0, 0, tzinfo=UTC)
    leader = make_member(user_id=LEADER_ID)
    temp_member = make_member(user_id=USER_2_ID)

    party_role = make_role_obj(role_id=888000000000000055, name="Party-rnm", position=1)
    guild = MagicMock(spec=discord.Guild, id=GUILD_ID)
    guild.me = MagicMock(
        spec=discord.Member,
        top_role=make_role_obj(role_id=888000000000000099, name="Bot", position=10),
        guild_permissions=discord.Permissions(manage_roles=False),
    )
    guild.get_role = MagicMock(return_value=party_role)
    guild.get_member = MagicMock(side_effect=lambda uid: leader if uid == LEADER_ID else temp_member)

    created = await create_server_party(
        ctx=make_party_ctx(curr_time=curr_time),
        creator=leader,
        data=CreatePartyInput(name="Role Party", alias="rnm", category=PartyCategory.BOSS),
    )
    assert created.party.id is not None
    store.parties[created.party.id].role_id = party_role.id

    await join_server_party(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(seconds=1)),
        actor=temp_member,
        party=PartyById(created.party.id),
        data=JoinPartyInput(membership_type=PartyMembershipType.TEMPORARY, raw_duration="5m"),
    )

    # Concurrent rename does not break PartyById updates, and expired member roles are reconciled on no-op too.
    await edit_server_party(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(seconds=2)),
        actor=leader,
        party_id=created.party.id,
        changes=EditPartyInput(alias="rnm2"),
    )

    # No-op clear (channel_id is already None) still reconciles pruned expired member roles outside the lock.
    noop_res = await update_party_channel(
        ctx=make_party_ctx(guild=guild, curr_time=curr_time + timedelta(minutes=6)),
        actor=leader,
        party=PartyById(created.party.id),
        channel=None,
    )
    assert noop_res.changed is False
    assert noop_res.party.alias == "rnm2"
    assert noop_res.role_warnings == ("expired_role_unassign_missing_permissions",)

    # Concurrent deletion inside update_party raises PARTY_NOT_FOUND.
    channel_obj = SimpleNamespace(id=700099, guild_id=GUILD_ID, guild=None, type=discord.ChannelType.text)
    with (
        patch("services.party.mutations.update_party", new=AsyncMock(return_value=None)),
        pytest.raises(PartyError) as del_exc,
    ):
        await update_party_channel(
            ctx=make_party_ctx(guild=guild, curr_time=curr_time + timedelta(minutes=7)),
            actor=leader,
            party=PartyById(created.party.id),
            channel=channel_obj,
        )
    assert del_exc.value.code is PartyErrorCode.PARTY_NOT_FOUND


async def test_party_mutations_reject_rotation_parties(monkeypatch: pytest.MonkeyPatch):
    from data.party.constants import PartyKind
    from tests.factories import make_party
    from tests.services.party.helpers import GUILD_ID

    store = patch_party_data_store(monkeypatch)
    curr_time = datetime(2026, 12, 4, 18, 0, 0, tzinfo=UTC)
    leader = make_member(user_id=LEADER_ID)

    rot_party = make_party(
        server_id=GUILD_ID,
        name="Grind Rotation",
        alias="grind",
        party_kind=PartyKind.ROTATION,
        channel_id=888003,
        leader_ids=(LEADER_ID,),
    )
    store.parties[rot_party.id] = rot_party

    refs: tuple[PartyRef, ...] = (PartyByAlias("grind"), PartyById(rot_party.id))
    for ref in refs:
        for action, coro_fn in (
            ("edit", lambda r=ref: prepare_party_edit(ctx=make_party_ctx(curr_time=curr_time), actor=leader, party=r)),
            (
                "channel",
                lambda r=ref: prepare_party_channel_edit(
                    ctx=make_party_ctx(curr_time=curr_time), actor=leader, party=r
                ),
            ),
            (
                "channel",
                lambda r=ref: update_party_channel(
                    ctx=make_party_ctx(curr_time=curr_time), actor=leader, party=r, channel=None
                ),
            ),
            (
                "delete",
                lambda r=ref: prepare_party_delete(ctx=make_party_ctx(curr_time=curr_time), actor=leader, party=r),
            ),
            (
                "delete",
                lambda r=ref: delete_server_party(ctx=make_party_ctx(curr_time=curr_time), actor=leader, party=r),
            ),
        ):
            with pytest.raises(PartyError) as exc:
                await coro_fn()
            assert exc.value.code is PartyErrorCode.ROTATION_PARTY
            exc_ctx = assert_party_error_context(exc.value)
            assert exc_ctx.action == action
            assert exc_ctx.channel_id == "888003"

    with pytest.raises(PartyError) as edit_exc:
        await edit_server_party(
            ctx=make_party_ctx(curr_time=curr_time),
            actor=leader,
            party_id=rot_party.id,
            changes=EditPartyInput(name="Renamed"),
        )
    assert edit_exc.value.code is PartyErrorCode.ROTATION_PARTY
    assert assert_party_error_context(edit_exc.value).action == "edit"
    assert rot_party.id in store.parties
    assert store.parties[rot_party.id].name == "Grind Rotation"
