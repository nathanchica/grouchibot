import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from data.party.constants import PARTY_MAX_LEADERS, PARTY_MAX_MEMBERS, PartyMembershipType
from services.party import common as party_common
from services.party.errors import PartyError, PartyErrorCode
from services.party.members import (
    add_members_to_party,
    demote_leaders_from_party,
    get_party_self_info,
    join_server_party,
    leave_server_party,
    prepare_party_add,
    prepare_party_join,
    promote_members_to_leaders,
    remove_member_from_party,
    sweep_expired_party_members,
    update_party_self_info,
)
from services.party.mutations import create_server_party, edit_server_party, prepare_party_delete, prepare_party_edit
from services.party.queries import load_party_members_page
from services.party.scheduler import PartyExpirationScheduler, set_party_expiration_scheduler
from services.party.types import AddPartyMembersInput, CreatePartyInput, EditPartyInput, JoinPartyInput, PartyRef
from tests.factories import make_party, make_party_member
from tests.services.party.helpers import (
    ADMIN_ID,
    ADMIN_ROLE_ID,
    BOT_ID,
    DEPARTED_ID,
    GUILD_ID,
    LEADER_ID,
    OTHER_GUILD_ID,
    USER_2_ID,
    USER_3_ID,
    USER_4_ID,
    make_member,
    make_party_ctx,
    make_role_obj,
    patch_party_data_store,
)
from utils.duration import DurationErrorCode
from utils.lock import KeyedAsyncLock


async def test_join_self_and_private_admin_access_workflows(monkeypatch: pytest.MonkeyPatch):
    store = patch_party_data_store(monkeypatch)
    member = make_member(user_id=USER_2_ID)
    non_admin = make_member(user_id=USER_3_ID)
    admin = make_member(user_id=ADMIN_ID, role_ids=[ADMIN_ROLE_ID])
    curr_time = datetime(2026, 12, 4, 12, 0, 0, tzinfo=UTC)

    pub = await create_server_party(
        ctx=make_party_ctx(curr_time=curr_time),
        creator=LEADER_ID,
        data=CreatePartyInput(
            name="Public Train",
            alias="train",
            category="training",
            access="public",
        ),
    )
    assert pub.party.id is not None

    prep = await prepare_party_join(
        ctx=make_party_ctx(curr_time=curr_time), actor=member, party=PartyRef.by_alias("train")
    )
    assert prep.party.alias == "train"

    perm_join = await join_server_party(
        ctx=make_party_ctx(curr_time=curr_time),
        actor=member,
        party=PartyRef.by_id(pub.party.id),
        data=JoinPartyInput(
            membership_type="permanent",
            raw_duration="not a duration",
            bio="  NL 260  ",
        ),
    )
    assert perm_join.member.membership_type == PartyMembershipType.PERMANENT
    assert perm_join.member.expires_at is None
    assert perm_join.member.bio == "NL 260"

    with pytest.raises(PartyError) as prep_dup:
        await prepare_party_join(
            ctx=make_party_ctx(curr_time=curr_time), actor=member, party=PartyRef.by_alias("train")
        )
    assert prep_dup.value.code is PartyErrorCode.ALREADY_MEMBER
    with pytest.raises(PartyError) as join_dup:
        await join_server_party(ctx=make_party_ctx(curr_time=curr_time), actor=member, party=PartyRef.by_alias("train"))
    assert join_dup.value.code is PartyErrorCode.ALREADY_MEMBER

    with pytest.raises(PartyError) as bad_dur:
        await join_server_party(
            ctx=make_party_ctx(curr_time=curr_time),
            actor=non_admin,
            party=PartyRef.by_alias("train"),
            data=JoinPartyInput(membership_type="temporary", raw_duration="30s"),
        )
    assert bad_dur.value.code is DurationErrorCode.TOO_SHORT

    temp_join = await join_server_party(
        ctx=make_party_ctx(curr_time=curr_time),
        actor=non_admin,
        party=PartyRef.by_alias("train"),
        data=JoinPartyInput(membership_type="temporary", raw_duration="   ", bio="Leech"),
    )
    assert temp_join.member.membership_type == PartyMembershipType.TEMPORARY
    assert temp_join.member.expires_at == curr_time + timedelta(minutes=30)

    # Self info & upgrade-only self update.
    leader_self = await get_party_self_info(
        ctx=make_party_ctx(curr_time=curr_time), actor=LEADER_ID, party=PartyRef.by_alias("train")
    )
    assert leader_self.is_leader is True

    self_info = await get_party_self_info(
        ctx=make_party_ctx(curr_time=curr_time), actor=USER_3_ID, party=PartyRef.by_alias("train")
    )
    assert self_info.is_leader is False
    assert self_info.member.bio == "Leech"

    no_op = await update_party_self_info(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(minutes=1)),
        actor=USER_3_ID,
        party_id=pub.party.id,
        bio="Leech",
        upgrade_to_permanent=False,
    )
    assert no_op.changed is False
    assert no_op.upgraded is False
    assert no_op.bio_changed is False

    upgraded = await update_party_self_info(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(minutes=2)),
        actor=USER_3_ID,
        party_id=pub.party.id,
        bio="",
        upgrade_to_permanent=True,
    )
    assert upgraded.changed is True
    assert upgraded.upgraded is True
    assert upgraded.bio_changed is True
    assert upgraded.member.membership_type == PartyMembershipType.PERMANENT
    assert upgraded.member.expires_at is None
    assert upgraded.member.bio is None

    # Private party blocks regular self-join but permits party leaders and server admins to self-join.
    priv = await create_server_party(
        ctx=make_party_ctx(curr_time=curr_time),
        creator=LEADER_ID,
        data=CreatePartyInput(
            name="Secret Boss",
            alias="secret",
            category="boss",
            access="private",
        ),
    )
    assert priv.party.leader_ids == [LEADER_ID]
    with pytest.raises(PartyError) as prep_priv:
        await prepare_party_join(
            ctx=make_party_ctx(curr_time=curr_time), actor=non_admin, party=PartyRef.by_alias("secret")
        )
    assert prep_priv.value.code is PartyErrorCode.PRIVATE_JOIN
    with pytest.raises(PartyError) as join_priv:
        await join_server_party(
            ctx=make_party_ctx(curr_time=curr_time), actor=non_admin, party=PartyRef.by_alias("secret")
        )
    assert join_priv.value.code is PartyErrorCode.PRIVATE_JOIN

    # Non-member leader can self-join their own private party (even as temporary).
    await leave_server_party(
        ctx=make_party_ctx(curr_time=curr_time), actor=LEADER_ID, party=PartyRef.by_alias("secret")
    )
    leader_prep = await prepare_party_join(
        ctx=make_party_ctx(curr_time=curr_time),
        actor=make_member(user_id=LEADER_ID),
        party=PartyRef.by_alias("secret"),
    )
    assert leader_prep.party.alias == "secret"
    leader_rejoin = await join_server_party(
        ctx=make_party_ctx(curr_time=curr_time),
        actor=make_member(user_id=LEADER_ID),
        party=PartyRef.by_alias("secret"),
        data=JoinPartyInput(membership_type="temporary", raw_duration="2h"),
    )
    assert leader_rejoin.member.user_id == LEADER_ID
    assert leader_rejoin.member.membership_type == PartyMembershipType.TEMPORARY

    admin_join = await join_server_party(
        ctx=make_party_ctx(curr_time=curr_time),
        actor=admin,
        party=PartyRef.by_alias("secret"),
        data=JoinPartyInput(membership_type="temporary", raw_duration="1h"),
    )
    assert admin_join.member.user_id == ADMIN_ID
    assert admin_join.member.expires_at == curr_time + timedelta(hours=1)

    # Full party capacity rejection.
    pub_stored = store.parties[pub.party.id]
    store.parties[pub.party.id] = make_party(
        id=pub_stored.id,
        server_id=pub_stored.server_id,
        name=pub_stored.name,
        alias=pub_stored.alias,
        category=pub_stored.category,
        access=pub_stored.access,
        description=pub_stored.description,
        role_id=pub_stored.role_id,
        created_by=pub_stored.created_by,
        leader_ids=(800000000000000000,),
        members=tuple(
            make_party_member(party_id=pub_stored.id, user_id=800000000000000000 + i, joined_at=curr_time)
            for i in range(PARTY_MAX_MEMBERS)
        ),
        created_at=pub_stored.created_at,
        updated_at=pub_stored.updated_at,
    )
    with pytest.raises(PartyError) as prep_cap:
        await prepare_party_join(ctx=make_party_ctx(curr_time=curr_time), actor=admin, party=PartyRef.by_alias("train"))
    assert prep_cap.value.code is PartyErrorCode.CAPACITY_REACHED
    with pytest.raises(PartyError) as join_cap:
        await join_server_party(ctx=make_party_ctx(curr_time=curr_time), actor=admin, party=PartyRef.by_alias("train"))
    assert join_cap.value.code is PartyErrorCode.CAPACITY_REACHED


async def test_leaderless_persistence_and_admin_only_recovery(monkeypatch: pytest.MonkeyPatch):
    patch_party_data_store(monkeypatch, admin_role_ids=[])
    leader = make_member(user_id=LEADER_ID)
    temp_user = make_member(user_id=USER_2_ID)
    perm_user = make_member(user_id=USER_3_ID)
    mod_admin = make_member(user_id=ADMIN_ID, moderate_members=True)
    curr_time = datetime(2026, 12, 4, 14, 0, 0, tzinfo=UTC)

    pub = await create_server_party(
        ctx=make_party_ctx(curr_time=curr_time),
        creator=LEADER_ID,
        data=CreatePartyInput(name="Public Movie", alias="movie", category="movie"),
    )
    assert pub.party.id is not None
    await join_server_party(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(seconds=1)),
        actor=temp_user,
        party=PartyRef.by_alias("movie"),
        data=JoinPartyInput(membership_type="temporary", raw_duration="2h"),
    )
    await join_server_party(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(seconds=2)),
        actor=perm_user,
        party=PartyRef.by_alias("movie"),
        data=JoinPartyInput(membership_type="permanent"),
    )

    # Leader leaves while members remain -> leader keeps leadership and management permissions!
    left_leader = await leave_server_party(
        ctx=make_party_ctx(curr_time=curr_time), actor=LEADER_ID, party=PartyRef.by_alias("movie")
    )
    assert left_leader.is_leaderless is False
    assert left_leader.became_empty is False
    assert left_leader.party.leader_ids == [LEADER_ID]

    edit_as_non_member_leader = await prepare_party_edit(
        ctx=make_party_ctx(curr_time=curr_time), actor=leader, party=PartyRef.by_alias("movie")
    )
    assert edit_as_non_member_leader.party.alias == "movie"

    # Regular members cannot manage the party; only leaders or server admins can.
    with pytest.raises(PartyError) as perm_edit:
        await prepare_party_edit(
            ctx=make_party_ctx(curr_time=curr_time), actor=perm_user, party=PartyRef.by_alias("movie")
        )
    assert perm_edit.value.code is PartyErrorCode.PERMISSION_DENIED
    assert perm_edit.value.context.is_leaderless is False

    # Demoting the non-member leader makes the party leaderless.
    demoted_movie = await demote_leaders_from_party(
        ctx=make_party_ctx(curr_time=curr_time),
        actor=leader,
        party=PartyRef.by_alias("movie"),
        targets=[leader],
    )
    assert demoted_movie.became_leaderless is True
    assert demoted_movie.party.leader_ids == []

    with pytest.raises(PartyError) as leaderless_edit:
        await prepare_party_edit(
            ctx=make_party_ctx(curr_time=curr_time), actor=perm_user, party=PartyRef.by_alias("movie")
        )
    assert leaderless_edit.value.code is PartyErrorCode.PERMISSION_DENIED
    assert leaderless_edit.value.context.is_leaderless is True

    # Remaining members leave -> empty party stays alive with leader_ids=[].
    await leave_server_party(ctx=make_party_ctx(curr_time=curr_time), actor=USER_3_ID, party=PartyRef.by_alias("movie"))
    left_last = await leave_server_party(
        ctx=make_party_ctx(curr_time=curr_time), actor=USER_2_ID, party=PartyRef.by_alias("movie")
    )
    assert left_last.became_empty is True
    assert left_last.is_leaderless is True
    assert left_last.is_private is False
    assert left_last.party.leader_ids == []

    # Joining an empty public party does NOT auto-promote the joiner.
    rejoined = await join_server_party(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(minutes=1)),
        actor=perm_user,
        party=PartyRef.by_id(pub.party.id),
        data=JoinPartyInput(membership_type="permanent"),
    )
    assert rejoined.party.leader_ids == []

    # Admin promotes perm_user to leader even though admin isn't in the party.
    promoted = await promote_members_to_leaders(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(minutes=2)),
        actor=mod_admin,
        party=PartyRef.by_id(pub.party.id),
        targets=[perm_user],
    )
    assert promoted.promoted_user_ids == (USER_3_ID,)
    assert promoted.party.leader_ids == [USER_3_ID]

    # Empty private party with remaining leader retains leader access (is_leaderless=False);
    # demoting the last leader makes recovery strictly admin-only (is_leaderless=True).
    priv = await create_server_party(
        ctx=make_party_ctx(curr_time=curr_time),
        creator=LEADER_ID,
        data=CreatePartyInput(
            name="Private",
            alias="priv",
            category="other",
            access="private",
        ),
    )
    assert priv.party.id is not None
    priv_left = await leave_server_party(
        ctx=make_party_ctx(curr_time=curr_time), actor=LEADER_ID, party=PartyRef.by_alias("priv")
    )
    assert priv_left.became_empty is True
    assert priv_left.is_leaderless is False
    assert priv_left.is_private is True
    assert priv_left.party.leader_ids == [LEADER_ID]

    # Non-member leader can still manage and rejoin their empty private party, and demote themselves.
    priv_demote = await demote_leaders_from_party(
        ctx=make_party_ctx(curr_time=curr_time),
        actor=leader,
        party=PartyRef.by_alias("priv"),
        targets=[leader],
    )
    assert priv_demote.became_leaderless is True
    assert priv_demote.party.leader_ids == []

    with pytest.raises(PartyError) as not_member_exc:
        await leave_server_party(
            ctx=make_party_ctx(curr_time=curr_time), actor=LEADER_ID, party=PartyRef.by_alias("priv")
        )
    assert not_member_exc.value.code is PartyErrorCode.NOT_MEMBER
    with pytest.raises(PartyError) as priv_join_exc:
        await join_server_party(ctx=make_party_ctx(curr_time=curr_time), actor=leader, party=PartyRef.by_alias("priv"))
    assert priv_join_exc.value.code is PartyErrorCode.PRIVATE_JOIN
    with pytest.raises(PartyError) as add_perm:
        await add_members_to_party(
            ctx=make_party_ctx(curr_time=curr_time),
            actor=leader,
            party=PartyRef.by_alias("priv"),
            targets=[leader],
        )
    assert add_perm.value.code is PartyErrorCode.PERMISSION_DENIED
    assert add_perm.value.context.is_leaderless is True
    with pytest.raises(PartyError) as del_perm:
        await prepare_party_delete(
            ctx=make_party_ctx(curr_time=curr_time), actor=leader, party=PartyRef.by_alias("priv")
        )
    assert del_perm.value.code is PartyErrorCode.PERMISSION_DENIED
    assert del_perm.value.context.is_leaderless is True

    # Server admin can recover empty private party via add without auto-promoting anyone.
    recovered = await add_members_to_party(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(minutes=1)),
        actor=mod_admin,
        party=PartyRef.by_id(priv.party.id),
        targets=[leader, temp_user],
    )
    assert recovered.added_user_ids == (LEADER_ID, USER_2_ID)
    assert recovered.party.leader_ids == []


async def test_add_promote_demote_remove_workflows(monkeypatch: pytest.MonkeyPatch):
    patch_party_data_store(monkeypatch)
    leader1 = make_member(user_id=LEADER_ID)
    u2 = make_member(user_id=USER_2_ID)
    u3 = make_member(user_id=USER_3_ID)
    u4 = make_member(user_id=USER_4_ID)
    admin = make_member(user_id=ADMIN_ID, role_ids=[ADMIN_ROLE_ID])
    bot_user = make_member(user_id=BOT_ID, bot=True)
    curr_time = datetime(2026, 12, 4, 15, 0, 0, tzinfo=UTC)

    created = await create_server_party(
        ctx=make_party_ctx(curr_time=curr_time),
        creator=LEADER_ID,
        data=CreatePartyInput(name="Quest Party", alias="quest", category="quest"),
    )
    assert created.party.id is not None

    with pytest.raises(PartyError) as bot_exc:
        await add_members_to_party(
            ctx=make_party_ctx(curr_time=curr_time),
            actor=leader1,
            party=PartyRef.by_alias("quest"),
            targets=[bot_user],
        )
    assert bot_exc.value.code is PartyErrorCode.BOT_TARGET

    non_member_user = MagicMock(spec=discord.User)
    non_member_user.id = USER_4_ID
    non_member_user.bot = False
    non_member_user.system = False
    with pytest.raises(PartyError) as non_member_exc:
        await add_members_to_party(
            ctx=make_party_ctx(curr_time=curr_time),
            actor=leader1,
            party=PartyRef.by_alias("quest"),
            targets=[u2, non_member_user],  # type: ignore[list-item]
        )
    assert non_member_exc.value.code is PartyErrorCode.MEMBER_NOT_FOUND
    assert non_member_exc.value.context.user_id == str(USER_4_ID)

    other_guild_member = make_member(user_id=USER_4_ID, guild_id=OTHER_GUILD_ID)
    with pytest.raises(PartyError) as other_guild_exc:
        await add_members_to_party(
            ctx=make_party_ctx(curr_time=curr_time),
            actor=leader1,
            party=PartyRef.by_alias("quest"),
            targets=[other_guild_member],
        )
    assert other_guild_exc.value.code is PartyErrorCode.MEMBER_NOT_FOUND
    assert other_guild_exc.value.context.user_id == str(USER_4_ID)

    with pytest.raises(PartyError) as add_perm_exc:
        await add_members_to_party(
            ctx=make_party_ctx(curr_time=curr_time),
            actor=u2,
            party=PartyRef.by_alias("quest"),
            targets=[u3],
        )
    assert add_perm_exc.value.code is PartyErrorCode.PERMISSION_DENIED

    # Partial overlap + deduplication skips already-present members cleanly.
    added = await add_members_to_party(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(seconds=1)),
        actor=leader1,
        party=PartyRef.by_alias("quest"),
        targets=[leader1, u2, u2, u3],
    )
    assert added.added_user_ids == (USER_2_ID, USER_3_ID)
    assert added.skipped_user_ids == (LEADER_ID,)

    # Temporary member u4 CAN be promoted to leader, and non-member stranger CAN also be promoted.
    await join_server_party(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(seconds=2)),
        actor=u4,
        party=PartyRef.by_alias("quest"),
        data=JoinPartyInput(membership_type="temporary", raw_duration="1h"),
    )
    stranger = make_member(user_id=777000000000000001)
    promoted_temp_and_nonmember = await promote_members_to_leaders(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(seconds=3)),
        actor=leader1,
        party=PartyRef.by_alias("quest"),
        targets=[u4, stranger],
    )
    assert promoted_temp_and_nonmember.promoted_user_ids == (USER_4_ID, stranger.id)
    assert stranger.id in promoted_temp_and_nonmember.party.leader_ids
    assert all(m.user_id != stranger.id for m in promoted_temp_and_nonmember.party.members)

    # Demoting non-member leader and non-leader skips non-leaders cleanly.
    dem_nonmember = await demote_leaders_from_party(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(seconds=3)),
        actor=leader1,
        party=PartyRef.by_alias("quest"),
        targets=[u4, stranger, u2],
    )
    assert dem_nonmember.demoted_user_ids == (USER_4_ID, stranger.id)
    assert dem_nonmember.skipped_non_leader_ids == (USER_2_ID,)
    assert dem_nonmember.party.leader_ids == [LEADER_ID]

    with pytest.raises(PartyError) as prom_bot_exc:
        await promote_members_to_leaders(
            ctx=make_party_ctx(curr_time=curr_time),
            actor=leader1,
            party=PartyRef.by_alias("quest"),
            targets=[bot_user],
        )
    assert prom_bot_exc.value.code is PartyErrorCode.BOT_TARGET

    # Multi-target promote skips already-leader leader1 and promotes u2 and u3.
    promoted = await promote_members_to_leaders(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(seconds=4)),
        actor=leader1,
        party=PartyRef.by_alias("quest"),
        targets=[leader1, u2, u3, u2],
    )
    assert promoted.promoted_user_ids == (USER_2_ID, USER_3_ID)
    assert promoted.skipped_leader_ids == (LEADER_ID,)
    assert promoted.party.leader_ids == [LEADER_ID, USER_2_ID, USER_3_ID]

    # Leaders can demote other leaders (u2 demotes leader1) and skip non-leaders (u4).
    demoted = await demote_leaders_from_party(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(seconds=5)),
        actor=u2,
        party=PartyRef.by_alias("quest"),
        targets=[leader1, u4],
    )
    assert demoted.demoted_user_ids == (LEADER_ID,)
    assert demoted.skipped_non_leader_ids == (USER_4_ID,)
    assert demoted.became_leaderless is False
    assert demoted.party.leader_ids == [USER_2_ID, USER_3_ID]

    # Demoted leader1 is no longer a leader, so cannot kick or demote anymore.
    with pytest.raises(PartyError) as kick_perm:
        await remove_member_from_party(
            ctx=make_party_ctx(curr_time=curr_time),
            actor=leader1,
            party=PartyRef.by_alias("quest"),
            target=u3,
        )
    assert kick_perm.value.code is PartyErrorCode.PERMISSION_DENIED
    with pytest.raises(PartyError) as demote_perm:
        await demote_leaders_from_party(
            ctx=make_party_ctx(curr_time=curr_time),
            actor=leader1,
            party=PartyRef.by_alias("quest"),
            targets=[u2],
        )
    assert demote_perm.value.code is PartyErrorCode.PERMISSION_DENIED

    # Kicking a leader (u3 kicks u2) removes membership only; u2 remains a leader until demoted!
    kicked_leader = await remove_member_from_party(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(seconds=6)),
        actor=u3,
        party=PartyRef.by_alias("quest"),
        target=u2,
    )
    assert kicked_leader.is_leaderless is False
    assert kicked_leader.party.leader_ids == [USER_2_ID, USER_3_ID]
    assert all(m.user_id != USER_2_ID for m in kicked_leader.party.members)

    # Kicked leader u2 can still manage (e.g., demote themselves and u3), leaving party leaderless.
    self_demoted = await demote_leaders_from_party(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(seconds=7)),
        actor=u2,
        party=PartyRef.by_alias("quest"),
        targets=[u2, u3],
    )
    assert self_demoted.demoted_user_ids == (USER_2_ID, USER_3_ID)
    assert self_demoted.became_leaderless is True
    assert self_demoted.party.leader_ids == []

    # Departed leader can be demoted by raw user ID without being a party member.
    departed_member = make_member(user_id=DEPARTED_ID)
    await promote_members_to_leaders(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(seconds=7)),
        actor=admin,
        party=PartyRef.by_alias("quest"),
        targets=[departed_member],
    )
    dem_departed = await demote_leaders_from_party(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(seconds=8)),
        actor=admin,
        party=PartyRef.by_alias("quest"),
        targets=[DEPARTED_ID],
    )
    assert dem_departed.demoted_user_ids == (DEPARTED_ID,)
    assert dem_departed.became_leaderless is True

    # Server admin retains full privileges on leaderless party & can promote/demote themselves too.
    await add_members_to_party(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(seconds=8)),
        actor=admin,
        party=PartyRef.by_alias("quest"),
        targets=[admin],
    )
    admin_prom = await promote_members_to_leaders(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(seconds=9)),
        actor=admin,
        party=PartyRef.by_alias("quest"),
        targets=[admin],
    )
    assert admin_prom.party.leader_ids == [ADMIN_ID]
    admin_dem = await demote_leaders_from_party(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(seconds=10)),
        actor=admin,
        party=PartyRef.by_alias("quest"),
        targets=[admin],
    )
    assert admin_dem.party.leader_ids == []

    # Admin removes departed member by raw user ID.
    await add_members_to_party(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(seconds=11)),
        actor=admin,
        party=PartyRef.by_alias("quest"),
        targets=[departed_member],
    )
    removed_departed = await remove_member_from_party(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(seconds=12)),
        actor=admin,
        party=PartyRef.by_alias("quest"),
        target=DEPARTED_ID,
    )
    assert removed_departed.removed_user_id == DEPARTED_ID
    assert removed_departed.self_removed is False

    # 25-leader capacity check maps PartyLeaderCapacityError -> PartyError(LEADER_CAPACITY_REACHED) without membership.
    extra = [make_member(user_id=720000000000000000 + i) for i in range(PARTY_MAX_LEADERS + 1)]
    await promote_members_to_leaders(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(seconds=14)),
        actor=admin,
        party=PartyRef.by_alias("quest"),
        targets=extra[:PARTY_MAX_LEADERS],
    )
    with pytest.raises(PartyError) as leader_cap_exc:
        await promote_members_to_leaders(
            ctx=make_party_ctx(curr_time=curr_time + timedelta(seconds=15)),
            actor=admin,
            party=PartyRef.by_alias("quest"),
            targets=[extra[PARTY_MAX_LEADERS]],
        )
    assert leader_cap_exc.value.code is PartyErrorCode.LEADER_CAPACITY_REACHED
    assert leader_cap_exc.value.context.limit == PARTY_MAX_LEADERS


async def test_per_party_lock_serializes_concurrent_mutations(monkeypatch: pytest.MonkeyPatch):
    patch_party_data_store(monkeypatch)
    curr_time = datetime(2026, 12, 4, 19, 0, 0, tzinfo=UTC)
    created = await create_server_party(
        ctx=make_party_ctx(curr_time=curr_time),
        creator=LEADER_ID,
        data=CreatePartyInput(name="Lock Test", alias="lock", category="boss"),
    )
    party_id = created.party.id
    assert party_id is not None

    locks: KeyedAsyncLock[tuple[int, str]] = KeyedAsyncLock()
    active_holders = 0
    max_concurrent = 0
    original_acquire = locks.acquire

    class _TrackingLock:
        def acquire(self, key: tuple[int, str]):
            cm = original_acquire(key)

            class _Wrapper:
                async def __aenter__(self_inner):
                    nonlocal active_holders, max_concurrent
                    await cm.__aenter__()
                    active_holders += 1
                    max_concurrent = max(max_concurrent, active_holders)

                async def __aexit__(self_inner, exc_type, exc, tb):
                    nonlocal active_holders
                    active_holders -= 1
                    return await cm.__aexit__(exc_type, exc, tb)

            return _Wrapper()

    tracking_lock = _TrackingLock()
    joiners = [make_member(user_id=710000000000000000 + i) for i in range(10)]
    await asyncio.gather(
        *(
            join_server_party(
                ctx=make_party_ctx(locks=tracking_lock, curr_time=curr_time + timedelta(seconds=idx + 1)),  # type: ignore[arg-type]
                actor=member,
                party=PartyRef.by_id(party_id),
            )
            for idx, member in enumerate(joiners)
        )
    )
    assert max_concurrent == 1
    assert len(locks) == 0

    page = await load_party_members_page(ctx=make_party_ctx(), party=PartyRef.by_id(party_id), page_size=25)
    assert page.page.total_count == 11
    member_ids = {m.user_id for m in page.page.members}
    assert member_ids == {LEADER_ID, *(m.id for m in joiners)}


async def test_sweep_and_mutations_serialize_under_default_party_locks(monkeypatch: pytest.MonkeyPatch):
    store = patch_party_data_store(monkeypatch)
    t0 = datetime(2026, 12, 4, 20, 0, 0, tzinfo=UTC)
    leader = make_member(user_id=LEADER_ID)
    temp_member = make_member(user_id=USER_2_ID)

    created = await create_server_party(
        ctx=make_party_ctx(curr_time=t0),
        creator=LEADER_ID,
        data=CreatePartyInput(name="Sweep Lock Party", alias="swplck", category="boss"),
    )
    party_id = created.party.id
    assert party_id is not None

    await join_server_party(
        ctx=make_party_ctx(curr_time=t0 + timedelta(seconds=1)),
        actor=temp_member,
        party=PartyRef.by_id(party_id),
        data=JoinPartyInput(membership_type="temporary", raw_duration="5m"),
    )

    entered_auth = asyncio.Event()
    allow_commit = asyncio.Event()
    original_ensure = party_common.ensure_leader_or_admin

    async def _paused_ensure(**kwargs):
        await original_ensure(**kwargs)
        entered_auth.set()
        await allow_commit.wait()

    with patch("services.party.mutations.ensure_leader_or_admin", side_effect=_paused_ensure):
        edit_task = asyncio.create_task(
            edit_server_party(
                ctx=make_party_ctx(curr_time=t0 + timedelta(minutes=4)),
                actor=leader,
                party_id=party_id,
                changes=EditPartyInput(name="Edited Before Sweep"),
            )
        )
        await entered_auth.wait()

        sweep_res = await sweep_expired_party_members(curr_time=t0 + timedelta(minutes=6))
        allow_commit.set()
        edit_res = await edit_task

    assert edit_res.party.name == "Edited Before Sweep"
    assert sweep_res.parties_updated == 1
    assert sweep_res.members_deleted == 1

    # Reconciled role unassignment on sweep acquires party_locks and rejects subsequent leave for pruned user.
    party_role = make_role_obj(role_id=888000000000000019, name="Party-swplck", position=1)
    temp_member_2 = make_member(user_id=USER_4_ID, role_ids=[party_role.id])
    temp_member_2.remove_roles = AsyncMock()
    guild = MagicMock(spec=discord.Guild, id=GUILD_ID)
    guild.me = MagicMock(
        spec=discord.Member,
        top_role=make_role_obj(role_id=888000000000000099, name="Bot", position=10),
        guild_permissions=discord.Permissions(manage_roles=True),
    )
    guild.get_role = MagicMock(side_effect=lambda rid: party_role if rid == party_role.id else None)
    guild.get_member = MagicMock(side_effect=lambda uid: temp_member_2 if uid == USER_4_ID else None)
    bot = MagicMock(spec=discord.Client)
    bot.get_guild = MagicMock(side_effect=lambda gid: guild if gid == GUILD_ID else None)

    store.parties[party_id].role_id = party_role.id
    await join_server_party(
        ctx=make_party_ctx(curr_time=t0 + timedelta(minutes=7)),
        actor=temp_member_2,
        party=PartyRef.by_id(party_id),
        data=JoinPartyInput(membership_type="temporary", raw_duration="5m"),
    )

    acquired_keys: list[tuple[int, str]] = []
    sweep_locks: KeyedAsyncLock[tuple[int, str]] = KeyedAsyncLock()
    orig_acquire = sweep_locks.acquire

    class _RecordingLock:
        def acquire(self, key: tuple[int, str]):
            acquired_keys.append(key)
            return orig_acquire(key)

    sweep_done = await sweep_expired_party_members(
        bot=bot,
        party_locks=_RecordingLock(),  # type: ignore[arg-type]
        curr_time=t0 + timedelta(minutes=13),
    )
    assert sweep_done.members_deleted == 1
    assert acquired_keys == [(GUILD_ID, f"role-member:{party_id}:{USER_4_ID}")]
    temp_member_2.remove_roles.assert_awaited_once_with(
        party_role,
        reason="Temporary membership expired in party 'swplck'",
    )

    with pytest.raises(PartyError) as leave_exc:
        await leave_server_party(
            ctx=make_party_ctx(curr_time=t0 + timedelta(minutes=13)),
            actor=USER_4_ID,
            party=PartyRef.by_id(party_id),
        )
    assert leave_exc.value.code is PartyErrorCode.NOT_MEMBER


async def test_locked_action_uses_consistent_now_between_auth_check_and_cas(monkeypatch: pytest.MonkeyPatch):
    patch_party_data_store(monkeypatch)
    t0 = datetime(2026, 12, 4, 21, 0, 0, tzinfo=UTC)
    temp_member = make_member(user_id=USER_2_ID)

    created = await create_server_party(
        ctx=make_party_ctx(curr_time=t0),
        creator=LEADER_ID,
        data=CreatePartyInput(name="Clock Consistency", alias="clk", category="boss"),
    )
    party_id = created.party.id
    assert party_id is not None

    await join_server_party(
        ctx=make_party_ctx(curr_time=t0 + timedelta(seconds=1)),
        actor=temp_member,
        party=PartyRef.by_id(party_id),
        data=JoinPartyInput(membership_type="temporary", raw_duration="5m"),
    )

    timestamps = iter(
        [
            t0 + timedelta(minutes=4),
            t0 + timedelta(minutes=6),
        ]
    )
    with patch(
        "services.party.common.resolve_now",
        side_effect=lambda *, curr_time=None: next(timestamps) if curr_time is None else curr_time,
    ):
        res = await update_party_self_info(
            ctx=make_party_ctx(),
            actor=USER_2_ID,
            party_id=party_id,
            bio="Saved in time",
            upgrade_to_permanent=True,
        )

    assert res.upgraded is True
    assert res.member.bio == "Saved in time"
    assert res.member.membership_type == PartyMembershipType.PERMANENT


async def test_temporary_leader_expiration_preserves_leadership_without_membership(monkeypatch: pytest.MonkeyPatch):
    patch_party_data_store(monkeypatch)
    t0 = datetime(2026, 12, 4, 22, 0, 0, tzinfo=UTC)
    leader = make_member(user_id=LEADER_ID)
    temp_leader = make_member(user_id=USER_2_ID)

    created = await create_server_party(
        ctx=make_party_ctx(curr_time=t0),
        creator=leader,
        data=CreatePartyInput(name="Temp Leader Party", alias="tmpldr", category="boss"),
    )
    assert created.party.id is not None

    await join_server_party(
        ctx=make_party_ctx(curr_time=t0 + timedelta(seconds=1)),
        actor=temp_leader,
        party=PartyRef.by_id(created.party.id),
        data=JoinPartyInput(membership_type="temporary", raw_duration="5m"),
    )
    await promote_members_to_leaders(
        ctx=make_party_ctx(curr_time=t0 + timedelta(seconds=2)),
        actor=leader,
        party=PartyRef.by_id(created.party.id),
        targets=[temp_leader],
    )

    self_before_expiry = await get_party_self_info(
        ctx=make_party_ctx(curr_time=t0 + timedelta(seconds=3)),
        actor=temp_leader,
        party=PartyRef.by_id(created.party.id),
    )
    assert self_before_expiry.is_leader is True
    assert self_before_expiry.member.membership_type == PartyMembershipType.TEMPORARY

    sweep_res = await sweep_expired_party_members(curr_time=t0 + timedelta(minutes=6))
    assert sweep_res.members_deleted == 1

    with pytest.raises(PartyError) as self_exc:
        await get_party_self_info(
            ctx=make_party_ctx(curr_time=t0 + timedelta(minutes=6)),
            actor=temp_leader,
            party=PartyRef.by_id(created.party.id),
        )
    assert self_exc.value.code is PartyErrorCode.NOT_MEMBER

    edit_ctx = await prepare_party_edit(
        ctx=make_party_ctx(curr_time=t0 + timedelta(minutes=6)),
        actor=temp_leader,
        party=PartyRef.by_id(created.party.id),
    )
    assert USER_2_ID in edit_ctx.party.leader_ids


async def test_prepare_party_add_and_temporary_add_members_workflows(monkeypatch: pytest.MonkeyPatch):
    store = patch_party_data_store(monkeypatch)
    leader = make_member(user_id=LEADER_ID)
    u2 = make_member(user_id=USER_2_ID)
    u3 = make_member(user_id=USER_3_ID)
    u4 = make_member(user_id=USER_4_ID)
    admin = make_member(user_id=ADMIN_ID, role_ids=[ADMIN_ROLE_ID])
    curr_time = datetime(2026, 12, 4, 23, 0, 0, tzinfo=UTC)

    created = await create_server_party(
        ctx=make_party_ctx(curr_time=curr_time),
        creator=LEADER_ID,
        data=CreatePartyInput(name="Temp Add Party", alias="tmpadd", category="boss"),
    )
    party_id = created.party.id
    assert party_id is not None

    # Leader and server admin pass prepare_party_add; regular non-leader member is denied.
    prep_leader = await prepare_party_add(
        ctx=make_party_ctx(curr_time=curr_time), actor=leader, party=PartyRef.by_alias("tmpadd")
    )
    assert prep_leader.party.alias == "tmpadd"
    prep_admin = await prepare_party_add(
        ctx=make_party_ctx(curr_time=curr_time), actor=admin, party=PartyRef.by_id(party_id)
    )
    assert prep_admin.party.id == party_id

    with pytest.raises(PartyError) as perm_exc:
        await prepare_party_add(ctx=make_party_ctx(curr_time=curr_time), actor=u2, party=PartyRef.by_alias("tmpadd"))
    assert perm_exc.value.code is PartyErrorCode.PERMISSION_DENIED
    assert perm_exc.value.context.is_leaderless is False

    with pytest.raises(PartyError) as missing_exc:
        await prepare_party_add(ctx=make_party_ctx(curr_time=curr_time), actor=leader, party=PartyRef.by_alias("nope"))
    assert missing_exc.value.code is PartyErrorCode.PARTY_NOT_FOUND

    # Leaderless party reports is_leaderless=True on non-admin prepare_party_add.
    await demote_leaders_from_party(
        ctx=make_party_ctx(curr_time=curr_time),
        actor=admin,
        party=PartyRef.by_id(party_id),
        targets=[leader],
    )
    with pytest.raises(PartyError) as leaderless_exc:
        await prepare_party_add(ctx=make_party_ctx(curr_time=curr_time), actor=leader, party=PartyRef.by_id(party_id))
    assert leaderless_exc.value.code is PartyErrorCode.PERMISSION_DENIED
    assert leaderless_exc.value.context.is_leaderless is True

    # Invalid duration on temporary add raises DurationError; permanent add ignores raw_duration.
    with pytest.raises(PartyError) as short_exc:
        await add_members_to_party(
            ctx=make_party_ctx(curr_time=curr_time),
            actor=admin,
            party=PartyRef.by_alias("tmpadd"),
            targets=[u2],
            data=AddPartyMembersInput(membership_type=PartyMembershipType.TEMPORARY, raw_duration="30s"),
        )
    assert short_exc.value.code is DurationErrorCode.TOO_SHORT

    with pytest.raises(PartyError) as bad_dur_exc:
        await add_members_to_party(
            ctx=make_party_ctx(curr_time=curr_time),
            actor=admin,
            party=PartyRef.by_alias("tmpadd"),
            targets=[u2],
            data=AddPartyMembersInput(membership_type=PartyMembershipType.TEMPORARY, raw_duration="nonsense"),
        )
    assert bad_dur_exc.value.code is DurationErrorCode.UNPARSEABLE

    perm_ignored = await add_members_to_party(
        ctx=make_party_ctx(curr_time=curr_time),
        actor=admin,
        party=PartyRef.by_alias("tmpadd"),
        targets=[u2],
        data=AddPartyMembersInput(membership_type=PartyMembershipType.PERMANENT, raw_duration="nonsense"),
    )
    assert perm_ignored.membership_type == PartyMembershipType.PERMANENT
    assert perm_ignored.expires_at is None
    u2_member = next(m for m in perm_ignored.party.members if m.user_id == USER_2_ID)
    assert u2_member.membership_type == PartyMembershipType.PERMANENT
    assert u2_member.expires_at is None

    # Temporary add with blank duration defaults to 30m; partial skip leaves existing member untouched.
    temp_default = await add_members_to_party(
        ctx=make_party_ctx(curr_time=curr_time),
        actor=admin,
        party=PartyRef.by_alias("tmpadd"),
        targets=[u2, u3],
        data=AddPartyMembersInput(membership_type=PartyMembershipType.TEMPORARY, raw_duration="   "),
    )
    assert temp_default.membership_type == PartyMembershipType.TEMPORARY
    assert temp_default.expires_at == curr_time + timedelta(minutes=30)
    assert temp_default.added_user_ids == (USER_3_ID,)
    assert temp_default.skipped_user_ids == (USER_2_ID,)
    u2_still_perm = next(m for m in temp_default.party.members if m.user_id == USER_2_ID)
    u3_temp = next(m for m in temp_default.party.members if m.user_id == USER_3_ID)
    assert u2_still_perm.membership_type == PartyMembershipType.PERMANENT
    assert u3_temp.membership_type == PartyMembershipType.TEMPORARY
    assert u3_temp.expires_at == curr_time + timedelta(minutes=30)

    # Explicit temporary duration (2h).
    temp_custom = await add_members_to_party(
        ctx=make_party_ctx(curr_time=curr_time),
        actor=admin,
        party=PartyRef.by_alias("tmpadd"),
        targets=[u4],
        data=AddPartyMembersInput(membership_type="temporary", raw_duration="2h"),
    )
    assert temp_custom.membership_type == PartyMembershipType.TEMPORARY
    assert temp_custom.expires_at == curr_time + timedelta(hours=2)
    u4_temp = next(m for m in temp_custom.party.members if m.user_id == USER_4_ID)
    assert u4_temp.expires_at == curr_time + timedelta(hours=2)

    # Full capacity blocks prepare_party_add, while lazy expiration frees a slot first.
    stored = store.parties[party_id]
    expired_member = make_party_member(
        party_id=party_id,
        user_id=800000000000000000,
        membership_type=PartyMembershipType.TEMPORARY,
        joined_at=curr_time - timedelta(hours=1),
        expires_at=curr_time - timedelta(minutes=1),
    )
    active_fill = tuple(
        make_party_member(party_id=party_id, user_id=800000000000000001 + i, joined_at=curr_time)
        for i in range(PARTY_MAX_MEMBERS - 1)
    )
    store.parties[party_id] = make_party(
        id=stored.id,
        server_id=stored.server_id,
        name=stored.name,
        alias=stored.alias,
        category=stored.category,
        access=stored.access,
        description=stored.description,
        role_id=stored.role_id,
        created_by=stored.created_by,
        leader_ids=(LEADER_ID,),
        members=(expired_member, *active_fill),
        created_at=stored.created_at,
        updated_at=stored.updated_at,
    )
    prep_after_prune = await prepare_party_add(
        ctx=make_party_ctx(curr_time=curr_time),
        actor=leader,
        party=PartyRef.by_id(party_id),
    )
    assert len(prep_after_prune.party.members) == PARTY_MAX_MEMBERS - 1

    store.parties[party_id] = make_party(
        id=stored.id,
        server_id=stored.server_id,
        name=stored.name,
        alias=stored.alias,
        category=stored.category,
        access=stored.access,
        description=stored.description,
        role_id=stored.role_id,
        created_by=stored.created_by,
        leader_ids=(LEADER_ID,),
        members=tuple(
            make_party_member(party_id=party_id, user_id=800000000000000000 + i, joined_at=curr_time)
            for i in range(PARTY_MAX_MEMBERS)
        ),
        created_at=stored.created_at,
        updated_at=stored.updated_at,
    )
    with pytest.raises(PartyError) as full_exc:
        await prepare_party_add(ctx=make_party_ctx(curr_time=curr_time), actor=leader, party=PartyRef.by_id(party_id))
    assert full_exc.value.code is PartyErrorCode.CAPACITY_REACHED


async def test_temp_party_joins_and_adds_notify_expiration_scheduler(monkeypatch: pytest.MonkeyPatch):
    patch_party_data_store(monkeypatch)
    curr_time = datetime(2026, 12, 4, 23, 30, 0, tzinfo=UTC)
    leader = make_member(user_id=LEADER_ID)
    u2 = make_member(user_id=USER_2_ID)
    u3 = make_member(user_id=USER_3_ID)
    u4 = make_member(user_id=USER_4_ID)

    mock_scheduler = MagicMock(spec=PartyExpirationScheduler)
    set_party_expiration_scheduler(mock_scheduler)

    created = await create_server_party(
        ctx=make_party_ctx(curr_time=curr_time),
        creator=leader,
        data=CreatePartyInput(name="Notify Test", alias="ntfy", category="boss"),
    )
    assert created.party.id is not None

    # Permanent join does not notify scheduler
    await join_server_party(
        ctx=make_party_ctx(curr_time=curr_time),
        actor=u2,
        party=PartyRef.by_alias("ntfy"),
        data=JoinPartyInput(membership_type="permanent"),
    )
    mock_scheduler.notify_expiry.assert_not_called()

    # Temporary join notifies scheduler with expires_at
    temp_join = await join_server_party(
        ctx=make_party_ctx(curr_time=curr_time),
        actor=u3,
        party=PartyRef.by_alias("ntfy"),
        data=JoinPartyInput(membership_type="temporary", raw_duration="15m"),
    )
    assert temp_join.member.expires_at == curr_time + timedelta(minutes=15)
    mock_scheduler.notify_expiry.assert_called_once_with(expires_at=curr_time + timedelta(minutes=15))

    # Fully-skipped temporary add (already a member) does not notify scheduler
    mock_scheduler.notify_expiry.reset_mock()
    skipped_add = await add_members_to_party(
        ctx=make_party_ctx(curr_time=curr_time),
        actor=leader,
        party=PartyRef.by_alias("ntfy"),
        targets=[u2],
        data=AddPartyMembersInput(membership_type="temporary", raw_duration="5m"),
    )
    assert skipped_add.added_user_ids == ()
    mock_scheduler.notify_expiry.assert_not_called()

    # Permanent add does not notify scheduler
    await add_members_to_party(
        ctx=make_party_ctx(curr_time=curr_time),
        actor=leader,
        party=PartyRef.by_alias("ntfy"),
        targets=[u4],
        data=AddPartyMembersInput(membership_type="permanent"),
    )
    mock_scheduler.notify_expiry.assert_not_called()

    # Temporary add for new member notifies scheduler
    departed_like = make_member(user_id=900000000000000001)
    added_temp = await add_members_to_party(
        ctx=make_party_ctx(curr_time=curr_time),
        actor=leader,
        party=PartyRef.by_alias("ntfy"),
        targets=[departed_like],
        data=AddPartyMembersInput(membership_type="temporary", raw_duration="10m"),
    )
    assert added_temp.added_user_ids == (900000000000000001,)
    mock_scheduler.notify_expiry.assert_called_once_with(expires_at=curr_time + timedelta(minutes=10))


async def test_temp_party_upgrades_leaves_and_removals_invalidate_scheduler(monkeypatch: pytest.MonkeyPatch):
    patch_party_data_store(monkeypatch)
    curr_time = datetime(2026, 12, 4, 23, 45, 0, tzinfo=UTC)
    leader = make_member(user_id=LEADER_ID)
    u2 = make_member(user_id=USER_2_ID)
    u3 = make_member(user_id=USER_3_ID)
    u4 = make_member(user_id=USER_4_ID)
    u5 = make_member(user_id=900000000000000005)

    created = await create_server_party(
        ctx=make_party_ctx(curr_time=curr_time),
        creator=leader,
        data=CreatePartyInput(name="Invalidate Test", alias="inv", category="boss"),
    )
    party_id = created.party.id
    assert party_id is not None

    await join_server_party(
        ctx=make_party_ctx(curr_time=curr_time),
        actor=u2,
        party=PartyRef.by_id(party_id),
        data=JoinPartyInput(membership_type="temporary", raw_duration="10m"),
    )
    await join_server_party(
        ctx=make_party_ctx(curr_time=curr_time),
        actor=u3,
        party=PartyRef.by_id(party_id),
        data=JoinPartyInput(membership_type="temporary", raw_duration="20m"),
    )
    await join_server_party(
        ctx=make_party_ctx(curr_time=curr_time),
        actor=u4,
        party=PartyRef.by_id(party_id),
        data=JoinPartyInput(membership_type="temporary", raw_duration="30m"),
    )
    await join_server_party(
        ctx=make_party_ctx(curr_time=curr_time),
        actor=u5,
        party=PartyRef.by_id(party_id),
        data=JoinPartyInput(membership_type="permanent"),
    )

    mock_scheduler = MagicMock(spec=PartyExpirationScheduler)
    set_party_expiration_scheduler(mock_scheduler)

    # Bio-only update on temp member does not invalidate
    await update_party_self_info(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(minutes=1)),
        actor=u2,
        party_id=party_id,
        bio="still temp",
    )
    mock_scheduler.invalidate_expiry.assert_not_called()

    # Temp -> permanent upgrade invalidates with the member's old expires_at
    await update_party_self_info(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(minutes=1)),
        actor=u2,
        party_id=party_id,
        upgrade_to_permanent=True,
    )
    mock_scheduler.invalidate_expiry.assert_called_once_with(cleared_expires_at=curr_time + timedelta(minutes=10))

    # Permanent upgrade / bio edit on already-permanent member does not invalidate
    mock_scheduler.invalidate_expiry.reset_mock()
    await update_party_self_info(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(minutes=1)),
        actor=u5,
        party_id=party_id,
        upgrade_to_permanent=True,
    )
    mock_scheduler.invalidate_expiry.assert_not_called()

    # Permanent leave does not invalidate; temporary leave invalidates with expires_at
    await leave_server_party(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(minutes=2)),
        actor=u5,
        party=PartyRef.by_id(party_id),
    )
    mock_scheduler.invalidate_expiry.assert_not_called()

    await leave_server_party(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(minutes=2)),
        actor=u3,
        party=PartyRef.by_id(party_id),
    )
    mock_scheduler.invalidate_expiry.assert_called_once_with(cleared_expires_at=curr_time + timedelta(minutes=20))

    # Permanent remove does not invalidate; temporary remove invalidates with expires_at
    mock_scheduler.invalidate_expiry.reset_mock()
    await remove_member_from_party(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(minutes=3)),
        actor=leader,
        party=PartyRef.by_id(party_id),
        target=u2,
    )
    mock_scheduler.invalidate_expiry.assert_not_called()

    await remove_member_from_party(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(minutes=3)),
        actor=leader,
        party=PartyRef.by_id(party_id),
        target=u4,
    )
    mock_scheduler.invalidate_expiry.assert_called_once_with(cleared_expires_at=curr_time + timedelta(minutes=30))


async def test_party_member_operations_reject_rotation_parties(monkeypatch: pytest.MonkeyPatch):
    from data.party.constants import PartyKind
    from tests.factories import make_party, make_party_member
    from tests.services.party.helpers import GUILD_ID

    store = patch_party_data_store(monkeypatch)
    curr_time = datetime(2026, 12, 4, 18, 0, 0, tzinfo=UTC)
    leader = make_member(user_id=LEADER_ID)
    u2 = make_member(user_id=USER_2_ID)

    rot_party = make_party(
        server_id=GUILD_ID,
        name="Grind Rotation",
        alias="grind",
        party_kind=PartyKind.ROTATION,
        channel_id=888002,
        leader_ids=(LEADER_ID,),
        members=(make_party_member(user_id=LEADER_ID),),
    )
    store.parties[rot_party.id] = rot_party

    for ref in (PartyRef.by_alias("grind"), PartyRef.by_id(rot_party.id)):
        for action, coro_fn in (
            ("join", lambda r=ref: prepare_party_join(ctx=make_party_ctx(curr_time=curr_time), actor=u2, party=r)),
            ("join", lambda r=ref: join_server_party(ctx=make_party_ctx(curr_time=curr_time), actor=u2, party=r)),
            ("self", lambda r=ref: get_party_self_info(ctx=make_party_ctx(curr_time=curr_time), actor=leader, party=r)),
            ("leave", lambda r=ref: leave_server_party(ctx=make_party_ctx(curr_time=curr_time), actor=leader, party=r)),
            ("add", lambda r=ref: prepare_party_add(ctx=make_party_ctx(curr_time=curr_time), actor=leader, party=r)),
            (
                "add",
                lambda r=ref: add_members_to_party(
                    ctx=make_party_ctx(curr_time=curr_time), actor=leader, party=r, targets=[u2]
                ),
            ),
            (
                "remove",
                lambda r=ref: remove_member_from_party(
                    ctx=make_party_ctx(curr_time=curr_time), actor=leader, party=r, target=leader
                ),
            ),
            (
                "promote",
                lambda r=ref: promote_members_to_leaders(
                    ctx=make_party_ctx(curr_time=curr_time), actor=leader, party=r, targets=[u2]
                ),
            ),
            (
                "demote",
                lambda r=ref: demote_leaders_from_party(
                    ctx=make_party_ctx(curr_time=curr_time), actor=leader, party=r, targets=[leader]
                ),
            ),
        ):
            with pytest.raises(PartyError) as exc:
                await coro_fn()
            assert exc.value.code is PartyErrorCode.ROTATION_PARTY
            assert exc.value.context.action == action
            assert exc.value.context.channel_id == "888002"

    with pytest.raises(PartyError) as self_update_exc:
        await update_party_self_info(
            ctx=make_party_ctx(curr_time=curr_time),
            actor=leader,
            party_id=rot_party.id,
            bio="hi",
        )
    assert self_update_exc.value.code is PartyErrorCode.ROTATION_PARTY
    assert self_update_exc.value.context.action == "self"
    assert [m.user_id for m in store.parties[rot_party.id].members] == [LEADER_ID]
    assert list(store.parties[rot_party.id].leader_ids) == [LEADER_ID]
