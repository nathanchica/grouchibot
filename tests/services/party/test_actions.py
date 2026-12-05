import asyncio
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from db.constants import (
    COLLECTION_PARTIES,
    COLLECTION_SERVER_CONFIGS,
    PARTY_MAX_LEADERS,
    PARTY_MAX_MEMBERS,
    EmbedColor,
    PartyAccess,
    PartyCategory,
    PartyMembershipType,
)
from db.models import PartyMember
from db.parties.types import UNSET
from db.server_config import clear_server_config_cache
from services.party.actions import (
    add_members_to_party,
    create_server_party,
    delete_server_party,
    demote_leaders_from_party,
    edit_server_party,
    get_party_self_info,
    join_server_party,
    leave_server_party,
    load_party_autocomplete_candidates,
    load_party_info_card,
    load_party_members_page,
    load_server_parties_page,
    prepare_party_announce,
    prepare_party_delete,
    prepare_party_edit,
    prepare_party_join,
    promote_members_to_leaders,
    remove_member_from_party,
    sweep_expired_party_members,
    update_party_self_info,
)
from services.party.errors import (
    AlreadyPartyMemberError,
    InvalidPartyAliasError,
    InvalidPartyAnnouncementError,
    InvalidPartyDurationError,
    NotPartyMemberError,
    PartyAlreadyExistsError,
    PartyBotTargetError,
    PartyCapacityReachedError,
    PartyLeaderCapacityReachedError,
    PartyMemberNotFoundError,
    PartyNotFoundError,
    PartyPermissionError,
    PartyTargetNotMemberError,
    PartyTemporaryLeaderError,
    PrivatePartyJoinError,
)
from tests.db.parties.fake_collection import InMemoryPartiesCollection
from utils.lock import KeyedAsyncLock

GUILD_ID = 111000000000000001
OTHER_GUILD_ID = 111000000000000002
ADMIN_ROLE_ID = 999000000000000001
LEADER_ID = 200000000000000001
USER_2_ID = 200000000000000002
USER_3_ID = 200000000000000003
USER_4_ID = 200000000000000004
ADMIN_ID = 300000000000000001
BOT_ID = 400000000000000001
DEPARTED_ID = 500000000000000001


@pytest.fixture(autouse=True)
def _clear_caches() -> Iterator[None]:
    clear_server_config_cache()
    yield
    clear_server_config_cache()


def _make_member(
    *,
    user_id: int,
    guild_id: int = GUILD_ID,
    role_ids: list[int] | None = None,
    moderate_members: bool = False,
    administrator: bool = False,
    bot: bool = False,
    system: bool = False,
) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.guild = MagicMock(spec=discord.Guild, id=guild_id)
    member.bot = bot
    member.system = system
    member.display_name = f"User{user_id}"
    roles = []
    for rid in role_ids or []:
        role = MagicMock(spec=discord.Role)
        role.id = rid
        roles.append(role)
    member.roles = roles
    perms = MagicMock(spec=discord.Permissions)
    perms.moderate_members = moderate_members
    perms.administrator = administrator
    member.guild_permissions = perms
    return member


def _make_fake_db(
    *,
    admin_role_ids: list[str] | None = None,
) -> tuple[MagicMock, InMemoryPartiesCollection]:
    parties_col = InMemoryPartiesCollection()
    config_doc = {
        "server_id": str(GUILD_ID),
        "embed_color": EmbedColor.PINK.value,
        "admin_role_ids": admin_role_ids if admin_role_ids is not None else [str(ADMIN_ROLE_ID)],
    }
    config_col = MagicMock()
    config_col.find_one = AsyncMock(
        side_effect=lambda filt: config_doc if filt.get("server_id") == str(GUILD_ID) else None
    )

    mock_db = MagicMock()
    mock_db.__getitem__.side_effect = lambda name: (
        parties_col if name == COLLECTION_PARTIES else config_col if name == COLLECTION_SERVER_CONFIGS else MagicMock()
    )
    return mock_db, parties_col


async def test_create_and_edit_server_party_rules_and_permissions():
    db, _ = _make_fake_db()
    leader = _make_member(user_id=LEADER_ID)
    admin = _make_member(user_id=ADMIN_ID, role_ids=[ADMIN_ROLE_ID])
    outsider = _make_member(user_id=USER_2_ID)
    now = datetime(2026, 12, 4, 10, 0, 0, tzinfo=UTC)

    with pytest.raises(InvalidPartyAliasError) as reserved_exc:
        await create_server_party(
            db=db,
            guild_id=GUILD_ID,
            creator_id=LEADER_ID,
            name="Lucid",
            alias="CREATE",
            category="boss",
        )
    assert reserved_exc.value.reason == "reserved"

    created = await create_server_party(
        db=db,
        guild_id=GUILD_ID,
        creator_id=LEADER_ID,
        name="  Hard   Lucid\nRun ",
        alias="  Lucid_1 ",
        category="boss",
        access="public",
        description="  Min clear\nrun ",
        creator_bio="  Bishop\n270 ",
        now=now,
    )
    assert created.party.name == "Hard Lucid Run"
    assert created.party.alias == "lucid_1"
    assert created.party.description == "Min clear run"
    assert created.party.leader_ids == [str(LEADER_ID)]
    assert created.party.members[0].bio == "Bishop 270"
    assert created.party.members[0].membership_type == PartyMembershipType.PERMANENT

    with pytest.raises(PartyAlreadyExistsError) as dup_exc:
        await create_server_party(
            db=db,
            guild_id=GUILD_ID,
            creator_id=USER_2_ID,
            name="Other",
            alias="LUCID_1",
            category="boss",
        )
    assert dup_exc.value.alias == "lucid_1"

    await create_server_party(
        db=db,
        guild_id=GUILD_ID,
        creator_id=USER_2_ID,
        name="Will Run",
        alias="will",
        category="boss",
        now=now,
    )

    with pytest.raises(PartyPermissionError) as perm_exc:
        await prepare_party_edit(db=db, guild_id=GUILD_ID, actor=outsider, alias="lucid_1")
    assert perm_exc.value.action == "edit"
    assert perm_exc.value.is_leaderless is False

    with pytest.raises(PartyPermissionError):
        await edit_server_party(
            db=db,
            guild_id=GUILD_ID,
            actor=outsider,
            party_id=created.party.id,  # type: ignore[arg-type]
            name="Hijacked",
        )

    # Leader can keep same normalized alias and clear description.
    edit_ctx = await prepare_party_edit(db=db, guild_id=GUILD_ID, actor=leader, alias="LUCID_1")
    assert edit_ctx.party.alias == "lucid_1"
    edited_leader = await edit_server_party(
        db=db,
        guild_id=GUILD_ID,
        actor=leader,
        party_id=created.party.id,  # type: ignore[arg-type]
        name="Chaos Lucid",
        alias="LUCID_1",
        category=PartyCategory.OTHER,
        access=PartyAccess.PRIVATE,
        description="   ",
        now=now + timedelta(minutes=1),
    )
    assert edited_leader.previous.alias == "lucid_1"
    assert edited_leader.party.name == "Chaos Lucid"
    assert edited_leader.party.alias == "lucid_1"
    assert edited_leader.party.category == PartyCategory.OTHER
    assert edited_leader.party.access == PartyAccess.PRIVATE
    assert edited_leader.party.description is None

    # Renaming to an existing server alias fails cleanly.
    with pytest.raises(PartyAlreadyExistsError) as rename_dup:
        await edit_server_party(
            db=db,
            guild_id=GUILD_ID,
            actor=leader,
            party_id=created.party.id,  # type: ignore[arg-type]
            alias="will",
        )
    assert rename_dup.value.alias == "will"

    # Server admin can edit too even without being a party leader.
    edited_admin = await edit_server_party(
        db=db,
        guild_id=GUILD_ID,
        actor=admin,
        party_id=created.party.id,  # type: ignore[arg-type]
        alias="lucid2",
        name=UNSET,
    )
    assert edited_admin.party.alias == "lucid2"
    assert edited_admin.party.name == "Chaos Lucid"


async def test_join_self_and_private_admin_access_workflows():
    db, col = _make_fake_db()
    member = _make_member(user_id=USER_2_ID)
    non_admin = _make_member(user_id=USER_3_ID)
    admin = _make_member(user_id=ADMIN_ID, role_ids=[ADMIN_ROLE_ID])
    now = datetime(2026, 12, 4, 12, 0, 0, tzinfo=UTC)

    pub = await create_server_party(
        db=db,
        guild_id=GUILD_ID,
        creator_id=LEADER_ID,
        name="Public Train",
        alias="train",
        category="training",
        access="public",
        now=now,
    )

    prep = await prepare_party_join(db=db, guild_id=GUILD_ID, actor=member, alias="train", now=now)
    assert prep.party.alias == "train"

    perm_join = await join_server_party(
        db=db,
        guild_id=GUILD_ID,
        actor=member,
        party_id=pub.party.id,
        membership_type="permanent",
        raw_duration="not a duration",
        bio="  NL 260  ",
        now=now,
    )
    assert perm_join.member.membership_type == PartyMembershipType.PERMANENT
    assert perm_join.member.expires_at is None
    assert perm_join.member.bio == "NL 260"

    with pytest.raises(AlreadyPartyMemberError):
        await prepare_party_join(db=db, guild_id=GUILD_ID, actor=member, alias="train", now=now)
    with pytest.raises(AlreadyPartyMemberError):
        await join_server_party(db=db, guild_id=GUILD_ID, actor=member, alias="train", now=now)

    with pytest.raises(InvalidPartyDurationError):
        await join_server_party(
            db=db,
            guild_id=GUILD_ID,
            actor=non_admin,
            alias="train",
            membership_type="temporary",
            raw_duration="30s",
            now=now,
        )

    temp_join = await join_server_party(
        db=db,
        guild_id=GUILD_ID,
        actor=non_admin,
        alias="train",
        membership_type="temporary",
        raw_duration="   ",
        bio="Leech",
        now=now,
    )
    assert temp_join.member.membership_type == PartyMembershipType.TEMPORARY
    assert temp_join.member.expires_at == now + timedelta(minutes=30)

    # Self info & upgrade-only self update.
    leader_self = await get_party_self_info(db=db, guild_id=GUILD_ID, actor_id=LEADER_ID, alias="train", now=now)
    assert leader_self.is_leader is True

    self_info = await get_party_self_info(db=db, guild_id=GUILD_ID, actor_id=USER_3_ID, alias="train", now=now)
    assert self_info.is_leader is False
    assert self_info.member.bio == "Leech"

    no_op = await update_party_self_info(
        db=db,
        guild_id=GUILD_ID,
        actor_id=USER_3_ID,
        party_id=pub.party.id,  # type: ignore[arg-type]
        bio="Leech",
        upgrade_to_permanent=False,
        now=now + timedelta(minutes=1),
    )
    assert no_op.changed is False
    assert no_op.upgraded is False
    assert no_op.bio_changed is False

    upgraded = await update_party_self_info(
        db=db,
        guild_id=GUILD_ID,
        actor_id=USER_3_ID,
        party_id=pub.party.id,  # type: ignore[arg-type]
        bio="",
        upgrade_to_permanent=True,
        now=now + timedelta(minutes=2),
    )
    assert upgraded.changed is True
    assert upgraded.upgraded is True
    assert upgraded.bio_changed is True
    assert upgraded.member.membership_type == PartyMembershipType.PERMANENT
    assert upgraded.member.expires_at is None
    assert upgraded.member.bio is None

    # Private party blocks regular self-join but permits server admin self-join.
    priv = await create_server_party(
        db=db,
        guild_id=GUILD_ID,
        creator_id=LEADER_ID,
        name="Secret Boss",
        alias="secret",
        category="boss",
        access="private",
        now=now,
    )
    assert priv.party.leader_ids == [str(LEADER_ID)]
    with pytest.raises(PrivatePartyJoinError):
        await prepare_party_join(db=db, guild_id=GUILD_ID, actor=non_admin, alias="secret", now=now)
    with pytest.raises(PrivatePartyJoinError):
        await join_server_party(db=db, guild_id=GUILD_ID, actor=non_admin, alias="secret", now=now)

    admin_join = await join_server_party(
        db=db,
        guild_id=GUILD_ID,
        actor=admin,
        alias="secret",
        membership_type="temporary",
        raw_duration="1h",
        now=now,
    )
    assert admin_join.member.user_id == str(ADMIN_ID)
    assert admin_join.member.expires_at == now + timedelta(hours=1)

    # Full party capacity rejection.
    col.docs[0]["members"] = [
        PartyMember(user_id=str(800000000000000000 + i), joined_at=now).to_dict() for i in range(PARTY_MAX_MEMBERS)
    ]
    col.docs[0]["leader_ids"] = [str(800000000000000000)]
    with pytest.raises(PartyCapacityReachedError):
        await prepare_party_join(db=db, guild_id=GUILD_ID, actor=admin, alias="train", now=now)
    with pytest.raises(PartyCapacityReachedError):
        await join_server_party(db=db, guild_id=GUILD_ID, actor=admin, alias="train", now=now)


async def test_leaderless_persistence_and_admin_only_recovery():
    db, _ = _make_fake_db(admin_role_ids=[])
    leader = _make_member(user_id=LEADER_ID)
    temp_user = _make_member(user_id=USER_2_ID)
    perm_user = _make_member(user_id=USER_3_ID)
    mod_admin = _make_member(user_id=ADMIN_ID, moderate_members=True)
    now = datetime(2026, 12, 4, 14, 0, 0, tzinfo=UTC)

    pub = await create_server_party(
        db=db,
        guild_id=GUILD_ID,
        creator_id=LEADER_ID,
        name="Public Movie",
        alias="movie",
        category="movie",
        now=now,
    )
    await join_server_party(
        db=db,
        guild_id=GUILD_ID,
        actor=temp_user,
        alias="movie",
        membership_type="temporary",
        raw_duration="2h",
        now=now + timedelta(seconds=1),
    )
    await join_server_party(
        db=db,
        guild_id=GUILD_ID,
        actor=perm_user,
        alias="movie",
        membership_type="permanent",
        now=now + timedelta(seconds=2),
    )

    # Sole leader leaves while members remain -> party stays leaderless (no auto-reassignment).
    left_leader = await leave_server_party(db=db, guild_id=GUILD_ID, actor_id=LEADER_ID, alias="movie", now=now)
    assert left_leader.was_leader is True
    assert left_leader.became_leaderless is True
    assert left_leader.became_empty is False
    assert left_leader.party.leader_ids == []

    # Regular members cannot manage a leaderless party; only server admins can.
    with pytest.raises(PartyPermissionError) as perm_edit:
        await prepare_party_edit(db=db, guild_id=GUILD_ID, actor=perm_user, alias="movie", now=now)
    assert perm_edit.value.is_leaderless is True

    # Remaining members leave -> empty party stays alive with leader_ids=[].
    await leave_server_party(db=db, guild_id=GUILD_ID, actor_id=USER_3_ID, alias="movie", now=now)
    left_last = await leave_server_party(db=db, guild_id=GUILD_ID, actor_id=USER_2_ID, alias="movie", now=now)
    assert left_last.became_empty is True
    assert left_last.became_leaderless is False
    assert left_last.is_private is False
    assert left_last.party.leader_ids == []

    # Joining an empty public party does NOT auto-promote the joiner.
    rejoined = await join_server_party(
        db=db,
        guild_id=GUILD_ID,
        actor=perm_user,
        party_id=pub.party.id,
        membership_type="permanent",
        now=now + timedelta(minutes=1),
    )
    assert rejoined.party.leader_ids == []

    # Admin promotes perm_user to leader even though admin isn't in the party.
    promoted = await promote_members_to_leaders(
        db=db,
        guild_id=GUILD_ID,
        actor=mod_admin,
        party_id=pub.party.id,
        targets=[perm_user],
        now=now + timedelta(minutes=2),
    )
    assert promoted.promoted_user_ids == (str(USER_3_ID),)
    assert promoted.party.leader_ids == [str(USER_3_ID)]

    # Private empty party recovery is strictly admin-only.
    priv = await create_server_party(
        db=db,
        guild_id=GUILD_ID,
        creator_id=LEADER_ID,
        name="Private",
        alias="priv",
        category="other",
        access="private",
        now=now,
    )
    priv_left = await leave_server_party(db=db, guild_id=GUILD_ID, actor_id=LEADER_ID, alias="priv", now=now)
    assert priv_left.became_empty is True
    assert priv_left.became_leaderless is True
    assert priv_left.is_private is True
    assert priv_left.party.leader_ids == []

    with pytest.raises(NotPartyMemberError):
        await leave_server_party(db=db, guild_id=GUILD_ID, actor_id=LEADER_ID, alias="priv", now=now)
    with pytest.raises(PrivatePartyJoinError):
        await join_server_party(db=db, guild_id=GUILD_ID, actor=leader, alias="priv", now=now)
    with pytest.raises(PartyPermissionError) as add_perm:
        await add_members_to_party(db=db, guild_id=GUILD_ID, actor=leader, alias="priv", targets=[leader], now=now)
    assert add_perm.value.is_leaderless is True
    with pytest.raises(PartyPermissionError) as del_perm:
        await prepare_party_delete(db=db, guild_id=GUILD_ID, actor=leader, alias="priv", now=now)
    assert del_perm.value.is_leaderless is True

    # Server admin can recover empty private party via add without auto-promoting anyone.
    recovered = await add_members_to_party(
        db=db,
        guild_id=GUILD_ID,
        actor=mod_admin,
        party_id=priv.party.id,
        targets=[leader, temp_user],
        now=now + timedelta(minutes=1),
    )
    assert recovered.added_user_ids == (str(LEADER_ID), str(USER_2_ID))
    assert recovered.party.leader_ids == []


async def test_add_promote_demote_remove_and_delete_workflows():
    db, _ = _make_fake_db()
    leader1 = _make_member(user_id=LEADER_ID)
    u2 = _make_member(user_id=USER_2_ID)
    u3 = _make_member(user_id=USER_3_ID)
    u4 = _make_member(user_id=USER_4_ID)
    admin = _make_member(user_id=ADMIN_ID, role_ids=[ADMIN_ROLE_ID])
    bot_user = _make_member(user_id=BOT_ID, bot=True)
    now = datetime(2026, 12, 4, 15, 0, 0, tzinfo=UTC)

    created = await create_server_party(
        db=db,
        guild_id=GUILD_ID,
        creator_id=LEADER_ID,
        name="Quest Party",
        alias="quest",
        category="quest",
        now=now,
    )
    assert created.party.id is not None

    with pytest.raises(PartyBotTargetError):
        await add_members_to_party(db=db, guild_id=GUILD_ID, actor=leader1, alias="quest", targets=[bot_user], now=now)

    non_member_user = MagicMock(spec=discord.User)
    non_member_user.id = USER_4_ID
    non_member_user.bot = False
    non_member_user.system = False
    with pytest.raises(PartyMemberNotFoundError) as non_member_exc:
        await add_members_to_party(
            db=db,
            guild_id=GUILD_ID,
            actor=leader1,
            alias="quest",
            targets=[u2, non_member_user],  # type: ignore[list-item]
            now=now,
        )
    assert non_member_exc.value.user_id == USER_4_ID

    other_guild_member = _make_member(user_id=USER_4_ID, guild_id=OTHER_GUILD_ID)
    with pytest.raises(PartyMemberNotFoundError) as other_guild_exc:
        await add_members_to_party(
            db=db,
            guild_id=GUILD_ID,
            actor=leader1,
            alias="quest",
            targets=[other_guild_member],
            now=now,
        )
    assert other_guild_exc.value.user_id == USER_4_ID

    with pytest.raises(PartyPermissionError):
        await add_members_to_party(db=db, guild_id=GUILD_ID, actor=u2, alias="quest", targets=[u3], now=now)

    # Partial overlap + deduplication skips already-present members cleanly.
    added = await add_members_to_party(
        db=db,
        guild_id=GUILD_ID,
        actor=leader1,
        alias="quest",
        targets=[leader1, u2, u2, u3],
        now=now + timedelta(seconds=1),
    )
    assert added.added_user_ids == (str(USER_2_ID), str(USER_3_ID))
    assert added.skipped_user_ids == (str(LEADER_ID),)

    # Temporary member u4 cannot be promoted to leader.
    await join_server_party(
        db=db,
        guild_id=GUILD_ID,
        actor=u4,
        alias="quest",
        membership_type="temporary",
        raw_duration="1h",
        now=now + timedelta(seconds=2),
    )
    with pytest.raises(PartyTemporaryLeaderError) as temp_prom_exc:
        await promote_members_to_leaders(
            db=db,
            guild_id=GUILD_ID,
            actor=leader1,
            alias="quest",
            targets=[u2, u4],
            now=now + timedelta(seconds=3),
        )
    assert temp_prom_exc.value.user_ids == (str(USER_4_ID),)

    # Non-member cannot be promoted.
    stranger = _make_member(user_id=777000000000000001)
    with pytest.raises(PartyTargetNotMemberError) as prom_nonmember:
        await promote_members_to_leaders(
            db=db,
            guild_id=GUILD_ID,
            actor=leader1,
            alias="quest",
            targets=[stranger],
            now=now + timedelta(seconds=3),
        )
    assert prom_nonmember.value.action == "promote"

    with pytest.raises(PartyBotTargetError):
        await promote_members_to_leaders(
            db=db,
            guild_id=GUILD_ID,
            actor=leader1,
            alias="quest",
            targets=[bot_user],
            now=now,
        )

    # Multi-target promote skips already-leader leader1 and promotes u2 and u3.
    promoted = await promote_members_to_leaders(
        db=db,
        guild_id=GUILD_ID,
        actor=leader1,
        alias="quest",
        targets=[leader1, u2, u3, u2],
        now=now + timedelta(seconds=4),
    )
    assert promoted.promoted_user_ids == (str(USER_2_ID), str(USER_3_ID))
    assert promoted.skipped_leader_ids == (str(LEADER_ID),)
    assert promoted.party.leader_ids == [str(LEADER_ID), str(USER_2_ID), str(USER_3_ID)]

    # Leaders can demote other leaders (u2 demotes leader1) and skip non-leaders (u4).
    demoted = await demote_leaders_from_party(
        db=db,
        guild_id=GUILD_ID,
        actor=u2,
        alias="quest",
        targets=[leader1, u4],
        now=now + timedelta(seconds=5),
    )
    assert demoted.demoted_user_ids == (str(LEADER_ID),)
    assert demoted.skipped_non_leader_ids == (str(USER_4_ID),)
    assert demoted.became_leaderless is False
    assert demoted.party.leader_ids == [str(USER_2_ID), str(USER_3_ID)]

    # Demoted leader1 is no longer a leader, so cannot kick or demote anymore.
    with pytest.raises(PartyPermissionError):
        await remove_member_from_party(db=db, guild_id=GUILD_ID, actor=leader1, alias="quest", target=u3, now=now)
    with pytest.raises(PartyPermissionError):
        await demote_leaders_from_party(db=db, guild_id=GUILD_ID, actor=leader1, alias="quest", targets=[u2], now=now)

    # Leaders can kick other leaders (u3 kicks u2).
    kicked_leader = await remove_member_from_party(
        db=db,
        guild_id=GUILD_ID,
        actor=u3,
        alias="quest",
        target=u2,
        now=now + timedelta(seconds=6),
    )
    assert kicked_leader.was_leader is True
    assert kicked_leader.became_leaderless is False
    assert kicked_leader.party.leader_ids == [str(USER_3_ID)]

    # Leader can demote themselves, leaving party leaderless.
    self_demoted = await demote_leaders_from_party(
        db=db,
        guild_id=GUILD_ID,
        actor=u3,
        alias="quest",
        targets=[u3],
        now=now + timedelta(seconds=7),
    )
    assert self_demoted.demoted_user_ids == (str(USER_3_ID),)
    assert self_demoted.became_leaderless is True
    assert self_demoted.party.leader_ids == []

    # Server admin retains full privileges on leaderless party & can promote/demote themselves too.
    await add_members_to_party(
        db=db,
        guild_id=GUILD_ID,
        actor=admin,
        alias="quest",
        targets=[admin],
        now=now + timedelta(seconds=8),
    )
    admin_prom = await promote_members_to_leaders(
        db=db,
        guild_id=GUILD_ID,
        actor=admin,
        alias="quest",
        targets=[admin],
        now=now + timedelta(seconds=9),
    )
    assert admin_prom.party.leader_ids == [str(ADMIN_ID)]
    admin_dem = await demote_leaders_from_party(
        db=db,
        guild_id=GUILD_ID,
        actor=admin,
        alias="quest",
        targets=[admin],
        now=now + timedelta(seconds=10),
    )
    assert admin_dem.party.leader_ids == []

    # Admin removes departed member by raw target_user_id.
    departed_member = _make_member(user_id=DEPARTED_ID)
    await add_members_to_party(
        db=db,
        guild_id=GUILD_ID,
        actor=admin,
        alias="quest",
        targets=[departed_member],
        now=now + timedelta(seconds=11),
    )
    removed_departed = await remove_member_from_party(
        db=db,
        guild_id=GUILD_ID,
        actor=admin,
        alias="quest",
        target_user_id=DEPARTED_ID,
        now=now + timedelta(seconds=12),
    )
    assert removed_departed.removed_user_id == str(DEPARTED_ID)
    assert removed_departed.self_removed is False

    # 25-leader capacity check maps PartyLeaderCapacityError -> PartyLeaderCapacityReachedError.
    extra = [_make_member(user_id=720000000000000000 + i) for i in range(PARTY_MAX_LEADERS + 1)]
    await add_members_to_party(
        db=db,
        guild_id=GUILD_ID,
        actor=admin,
        alias="quest",
        targets=extra,
        now=now + timedelta(seconds=13),
    )
    await promote_members_to_leaders(
        db=db,
        guild_id=GUILD_ID,
        actor=admin,
        alias="quest",
        targets=extra[:PARTY_MAX_LEADERS],
        now=now + timedelta(seconds=14),
    )
    with pytest.raises(PartyLeaderCapacityReachedError) as leader_cap_exc:
        await promote_members_to_leaders(
            db=db,
            guild_id=GUILD_ID,
            actor=admin,
            alias="quest",
            targets=[extra[PARTY_MAX_LEADERS]],
            now=now + timedelta(seconds=15),
        )
    assert leader_cap_exc.value.max_leaders == PARTY_MAX_LEADERS

    # Delete confirmation prep & deletion.
    with pytest.raises(PartyPermissionError):
        await prepare_party_delete(db=db, guild_id=GUILD_ID, actor=u3, alias="quest", now=now)
    with pytest.raises(PartyPermissionError):
        await delete_server_party(db=db, guild_id=GUILD_ID, actor=u3, alias="quest", now=now)

    del_ctx = await prepare_party_delete(db=db, guild_id=GUILD_ID, actor=admin, alias="quest", now=now)
    assert del_ctx.party.alias == "quest"
    deleted = await delete_server_party(db=db, guild_id=GUILD_ID, actor=admin, party_id=del_ctx.party.id, now=now)
    assert deleted.party.alias == "quest"

    with pytest.raises(PartyNotFoundError):
        await load_party_info_card(db=db, guild_id=GUILD_ID, alias="quest", now=now)
    with pytest.raises(PartyNotFoundError):
        await load_party_members_page(db=db, guild_id=GUILD_ID, alias="quest", now=now)


async def test_prepare_party_announce_validates_membership_sanitization_and_expired_pruning():
    t0 = datetime(2026, 12, 4, 16, 0, 0, tzinfo=UTC)
    db, _ = _make_fake_db()
    u2 = _make_member(user_id=USER_2_ID)
    u3 = _make_member(user_id=USER_3_ID)
    u4 = _make_member(user_id=USER_4_ID)
    await create_server_party(
        db=db,
        guild_id=GUILD_ID,
        creator_id=LEADER_ID,
        name="Raid",
        alias="raid",
        category="boss",
        now=t0,
    )
    await add_members_to_party(
        db=db,
        guild_id=GUILD_ID,
        actor=_make_member(user_id=LEADER_ID),
        alias="raid",
        targets=[u2],
        now=t0 + timedelta(seconds=1),
    )
    await join_server_party(
        db=db,
        guild_id=GUILD_ID,
        actor=u4,
        alias="raid",
        membership_type="temporary",
        raw_duration="2m",
        now=t0 + timedelta(seconds=2),
    )

    with pytest.raises(NotPartyMemberError):
        await prepare_party_announce(
            db=db,
            guild_id=GUILD_ID,
            actor_id=USER_3_ID,
            alias="raid",
            message="hi",
            now=t0,
        )

    with pytest.raises(InvalidPartyAnnouncementError):
        await prepare_party_announce(
            db=db,
            guild_id=GUILD_ID,
            actor_id=LEADER_ID,
            alias="raid",
            message="   ",
            now=t0,
        )

    await join_server_party(db=db, guild_id=GUILD_ID, actor=u3, alias="raid", now=t0 + timedelta(seconds=3))
    prepared = await prepare_party_announce(
        db=db,
        guild_id=GUILD_ID,
        actor_id=USER_3_ID,
        alias="raid",
        message="Starting @everyone!",
        now=t0 + timedelta(minutes=3),
    )
    assert prepared.actor_id == str(USER_3_ID)
    assert prepared.message == "Starting @\u200beveryone!"
    assert prepared.member_user_ids == (str(LEADER_ID), str(USER_2_ID), str(USER_3_ID))

    with pytest.raises(NotPartyMemberError):
        await prepare_party_announce(
            db=db,
            guild_id=GUILD_ID,
            actor_id=USER_4_ID,
            alias="raid",
            message="Too late!",
            now=t0 + timedelta(minutes=3),
        )


async def test_prepare_party_announce_serializes_with_sweep_and_membership_mutations():
    db, _ = _make_fake_db()
    t0 = datetime(2026, 12, 4, 17, 0, 0, tzinfo=UTC)
    u2 = _make_member(user_id=USER_2_ID)
    temp_actor = _make_member(user_id=USER_3_ID)

    await create_server_party(
        db=db,
        guild_id=GUILD_ID,
        creator_id=LEADER_ID,
        name="Locked Announce",
        alias="lckann",
        category="boss",
        now=t0,
    )
    await add_members_to_party(
        db=db,
        guild_id=GUILD_ID,
        actor=_make_member(user_id=LEADER_ID),
        alias="lckann",
        targets=[u2],
        now=t0 + timedelta(seconds=1),
    )
    await join_server_party(
        db=db,
        guild_id=GUILD_ID,
        actor=temp_actor,
        alias="lckann",
        membership_type="temporary",
        raw_duration="5m",
        now=t0 + timedelta(seconds=2),
    )

    from services.party import actions as party_actions

    original_get_party_by_id = party_actions.get_party_by_id
    original_find_member = party_actions._find_member
    entered_locked_read = asyncio.Event()
    allow_snapshot = asyncio.Event()
    read_calls = 0
    lock_held_at_auth = False

    async def _paused_get_party_by_id(**kwargs):
        nonlocal read_calls
        read_calls += 1
        party = await original_get_party_by_id(**kwargs)
        if read_calls == 1:
            entered_locked_read.set()
            await allow_snapshot.wait()
        return party

    def _checked_find_member(*, party, user_id):
        nonlocal lock_held_at_auth
        lock_held_at_auth = party_actions._DEFAULT_PARTY_LOCKS.is_locked((str(GUILD_ID), str(party.id)))
        return original_find_member(party=party, user_id=user_id)

    with (
        patch("services.party.actions.get_party_by_id", side_effect=_paused_get_party_by_id),
        patch("services.party.actions._find_member", side_effect=_checked_find_member),
    ):
        announce_task = asyncio.create_task(
            prepare_party_announce(
                db=db,
                guild_id=GUILD_ID,
                actor_id=LEADER_ID,
                alias="lckann",
                message="Pulling!",
                now=t0 + timedelta(minutes=2),
            )
        )
        await entered_locked_read.wait()

        leave_task = asyncio.create_task(
            leave_server_party(
                db=db,
                guild_id=GUILD_ID,
                actor_id=USER_2_ID,
                alias="lckann",
                now=t0 + timedelta(minutes=2, seconds=1),
            )
        )
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not leave_task.done()

        allow_snapshot.set()
        announced = await announce_task
        left = await leave_task

    assert read_calls == 2
    assert lock_held_at_auth is True
    assert party_actions._DEFAULT_PARTY_LOCKS.is_locked((str(GUILD_ID), str(announced.party.id))) is False
    assert announced.member_user_ids == (str(LEADER_ID), str(USER_2_ID), str(USER_3_ID))
    assert str(USER_2_ID) not in {m.user_id for m in left.party.members}

    from db.parties import members as db_party_members

    sweep_entered = asyncio.Event()
    allow_sweep_finish = asyncio.Event()
    original_cleanup = db_party_members.delete_expired_members_in_doc

    async def _paused_cleanup(**kwargs):
        sweep_entered.set()
        await allow_sweep_finish.wait()
        return await original_cleanup(**kwargs)

    with patch("db.parties.members.delete_expired_members_in_doc", side_effect=_paused_cleanup):
        sweep_task = asyncio.create_task(sweep_expired_party_members(db=db, now=t0 + timedelta(minutes=6)))
        await sweep_entered.wait()

        blocked_announce = asyncio.create_task(
            prepare_party_announce(
                db=db,
                guild_id=GUILD_ID,
                actor_id=USER_3_ID,
                alias="lckann",
                message="Still here?",
                now=t0 + timedelta(minutes=4),
            )
        )
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not blocked_announce.done()

        allow_sweep_finish.set()
        sweep_done = await sweep_task
        assert sweep_done.members_deleted == 1

        with pytest.raises(NotPartyMemberError):
            await blocked_announce


async def test_sorted_info_members_pagination_autocomplete_and_sweep():
    db, _ = _make_fake_db()
    leader = _make_member(user_id=LEADER_ID)
    regular = _make_member(user_id=USER_2_ID)
    admin = _make_member(user_id=ADMIN_ID, role_ids=[ADMIN_ROLE_ID])
    now = datetime(2026, 12, 4, 18, 0, 0, tzinfo=UTC)

    p_beta = await create_server_party(
        db=db,
        guild_id=GUILD_ID,
        creator_id=LEADER_ID,
        name="Beta",
        alias="beta",
        category="boss",
        now=now,
    )
    await create_server_party(
        db=db,
        guild_id=GUILD_ID,
        creator_id=USER_2_ID,
        name="Alpha",
        alias="alpha",
        category="training",
        now=now,
    )

    u3 = _make_member(user_id=USER_3_ID)
    u4 = _make_member(user_id=USER_4_ID)
    extra_members = [_make_member(user_id=700000000000000000 + i) for i in range(16)]
    await add_members_to_party(
        db=db,
        guild_id=GUILD_ID,
        actor=leader,
        party_id=p_beta.party.id,
        targets=[u3, u4, *extra_members],
        now=now + timedelta(seconds=1),
    )
    await promote_members_to_leaders(
        db=db,
        guild_id=GUILD_ID,
        actor=leader,
        party_id=p_beta.party.id,
        targets=[u3],
        now=now + timedelta(seconds=2),
    )

    list_page = await load_server_parties_page(db=db, guild_id=GUILD_ID, page=0, page_size=1, now=now)
    assert list_page.page.total_count == 2
    assert list_page.page.total_pages == 2
    assert [e.alias for e in list_page.page.entries] == ["alpha"]

    filtered_cat_page = await load_server_parties_page(
        db=db,
        guild_id=GUILD_ID,
        categories=[PartyCategory.TRAINING],
        now=now,
    )
    assert filtered_cat_page.page.total_count == 1
    assert [e.alias for e in filtered_cat_page.page.entries] == ["alpha"]

    filtered_member_page = await load_server_parties_page(
        db=db,
        guild_id=GUILD_ID,
        member_user_id=USER_2_ID,
        now=now,
    )
    assert [e.alias for e in filtered_member_page.page.entries] == ["alpha"]

    # Info card resolves display names ONLY for leaders and sorts them alphabetically.
    beta_names = {
        str(LEADER_ID): "Zed",
        str(USER_3_ID): "Aaron",
        str(USER_4_ID): "Aardvark",
        **{str(700000000000000000 + i): f"Member{i:02d}" for i in range(16)},
    }
    with (
        patch(
            "services.party.actions.resolve_display_names",
            new=AsyncMock(side_effect=lambda *, user_ids, **_: {uid: beta_names[uid] for uid in user_ids}),
        ) as mock_info_names,
        patch(
            "services.party.actions.get_party_by_alias",
            side_effect=AssertionError("should not load full party doc for info card"),
        ),
    ):
        info_data = await load_party_info_card(
            db=db,
            guild_id=GUILD_ID,
            alias="beta",
            now=now + timedelta(seconds=3),
        )
    assert set(mock_info_names.await_args.kwargs["user_ids"]) == {str(LEADER_ID), str(USER_3_ID)}
    assert info_data.summary.leader_ids == (str(LEADER_ID), str(USER_3_ID))
    assert info_data.summary.member_count == 19

    # Members view slices 15 members at the DB layer (leaders first, then regular members)
    # and resolves display names ONLY for the current page's members (never the entire roster).
    with (
        patch(
            "services.party.actions.resolve_display_names",
            new=AsyncMock(side_effect=lambda *, user_ids, **_: {uid: beta_names[uid] for uid in user_ids}),
        ) as mock_member_names,
        patch(
            "services.party.actions.get_party_by_id",
            side_effect=AssertionError("should not load full party doc when paginating"),
        ),
        patch(
            "services.party.actions.get_party_by_alias",
            side_effect=AssertionError("should not load full party doc when paginating"),
        ),
    ):
        page0 = await load_party_members_page(
            db=db,
            guild_id=GUILD_ID,
            alias="beta",
            page=0,
            now=now + timedelta(seconds=3),
        )
        page0_user_ids = list(mock_member_names.await_args.kwargs["user_ids"])
        page1 = await load_party_members_page(
            db=db,
            guild_id=GUILD_ID,
            party_id=p_beta.party.id,
            page=1,
            now=now + timedelta(seconds=3),
        )
        page1_user_ids = list(mock_member_names.await_args.kwargs["user_ids"])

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
        db=db,
        guild_id=GUILD_ID,
        actor=regular,
        alias="beta",
        membership_type="temporary",
        raw_duration="5m",
        now=now + timedelta(seconds=4),
    )
    member_candidates = await load_party_autocomplete_candidates(
        db=db,
        guild_id=GUILD_ID,
        user=regular,
        scope="member",
        now=now + timedelta(minutes=1),
    )
    assert [c.alias for c in member_candidates] == ["alpha", "beta"]

    member_candidates_after = await load_party_autocomplete_candidates(
        db=db,
        guild_id=GUILD_ID,
        user=regular,
        scope="member",
        now=now + timedelta(minutes=6),
    )
    assert [c.alias for c in member_candidates_after] == ["alpha"]

    leader_only = await load_party_autocomplete_candidates(
        db=db,
        guild_id=GUILD_ID,
        user=regular,
        scope="leader_or_admin",
        now=now + timedelta(minutes=1),
    )
    assert [c.alias for c in leader_only] == ["alpha"]

    admin_all = await load_party_autocomplete_candidates(
        db=db,
        guild_id=GUILD_ID,
        user=admin,
        scope="leader_or_admin",
        now=now + timedelta(minutes=1),
    )
    assert [c.alias for c in admin_all] == ["alpha", "beta"]

    # load_server_parties_page member_user_id respects temporary expiration and category intersection.
    member_list_before_exp = await load_server_parties_page(
        db=db,
        guild_id=GUILD_ID,
        member_user_id=USER_2_ID,
        categories=[PartyCategory.BOSS],
        now=now + timedelta(minutes=1),
    )
    assert [e.alias for e in member_list_before_exp.page.entries] == ["beta"]

    member_list_after_exp = await load_server_parties_page(
        db=db,
        guild_id=GUILD_ID,
        member_user_id=USER_2_ID,
        categories=[PartyCategory.BOSS],
        now=now + timedelta(minutes=6),
    )
    assert member_list_after_exp.page.entries == ()
    assert member_list_after_exp.page.total_count == 0

    # Silent expiration sweep prunes expired temp member while leaving permanent members/leaders intact.
    sweep_res = await sweep_expired_party_members(db=db, now=now + timedelta(minutes=6))
    assert sweep_res.parties_updated == 1
    assert sweep_res.members_deleted == 1


async def test_per_party_lock_serializes_concurrent_mutations():
    db, _ = _make_fake_db()
    now = datetime(2026, 12, 4, 19, 0, 0, tzinfo=UTC)
    created = await create_server_party(
        db=db,
        guild_id=GUILD_ID,
        creator_id=LEADER_ID,
        name="Lock Test",
        alias="lock",
        category="boss",
        now=now,
    )
    party_id = created.party.id
    assert party_id is not None

    locks: KeyedAsyncLock[tuple[str, str]] = KeyedAsyncLock()
    active_holders = 0
    max_concurrent = 0
    original_acquire = locks.acquire

    class _TrackingLock:
        def acquire(self, key: tuple[str, str]):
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
    joiners = [_make_member(user_id=710000000000000000 + i) for i in range(10)]
    await asyncio.gather(
        *(
            join_server_party(
                db=db,
                guild_id=GUILD_ID,
                actor=member,
                party_id=party_id,
                party_locks=tracking_lock,  # type: ignore[arg-type]
                now=now + timedelta(seconds=idx + 1),
            )
            for idx, member in enumerate(joiners)
        )
    )
    assert max_concurrent == 1
    assert len(locks) == 0

    page = await load_party_members_page(db=db, guild_id=GUILD_ID, party_id=party_id, page_size=25)
    assert page.page.total_count == 11
    member_ids = {m.user_id for m in page.page.members}
    assert member_ids == {str(LEADER_ID), *(str(m.id) for m in joiners)}


async def test_sweep_and_mutations_serialize_under_default_party_locks():
    db, _ = _make_fake_db()
    t0 = datetime(2026, 12, 4, 20, 0, 0, tzinfo=UTC)
    leader = _make_member(user_id=LEADER_ID)
    temp_member = _make_member(user_id=USER_2_ID)

    created = await create_server_party(
        db=db,
        guild_id=GUILD_ID,
        creator_id=LEADER_ID,
        name="Sweep Lock Party",
        alias="swplck",
        category="boss",
        now=t0,
    )
    party_id = created.party.id
    assert party_id is not None

    await join_server_party(
        db=db,
        guild_id=GUILD_ID,
        actor=temp_member,
        party_id=party_id,
        membership_type="temporary",
        raw_duration="5m",
        now=t0 + timedelta(seconds=1),
    )

    from services.party import actions as party_actions

    entered_auth = asyncio.Event()
    allow_commit = asyncio.Event()
    original_ensure = party_actions._ensure_leader_or_admin

    async def _paused_ensure(**kwargs):
        await original_ensure(**kwargs)
        entered_auth.set()
        await allow_commit.wait()

    with patch("services.party.actions._ensure_leader_or_admin", side_effect=_paused_ensure):
        edit_task = asyncio.create_task(
            edit_server_party(
                db=db,
                guild_id=GUILD_ID,
                actor=leader,
                party_id=party_id,
                name="Edited Before Sweep",
                now=t0 + timedelta(minutes=4),
            )
        )
        await entered_auth.wait()

        sweep_task = asyncio.create_task(sweep_expired_party_members(db=db, now=t0 + timedelta(minutes=6)))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not sweep_task.done()

        allow_commit.set()
        edit_res = await edit_task
        sweep_res = await sweep_task

    assert edit_res.party.name == "Edited Before Sweep"
    assert sweep_res.parties_updated == 1
    assert sweep_res.members_deleted == 1

    # Interleaving B: sweep acquires lock first; waiting action by expired temp_member rejects.
    temp_member_2 = _make_member(user_id=USER_4_ID)
    await join_server_party(
        db=db,
        guild_id=GUILD_ID,
        actor=temp_member_2,
        party_id=party_id,
        membership_type="temporary",
        raw_duration="5m",
        now=t0 + timedelta(minutes=7),
    )

    from db.parties import members as db_party_members

    sweep_entered_cleanup = asyncio.Event()
    allow_sweep_finish = asyncio.Event()
    original_cleanup = db_party_members.delete_expired_members_in_doc

    async def _paused_cleanup(**kwargs):
        sweep_entered_cleanup.set()
        await allow_sweep_finish.wait()
        return await original_cleanup(**kwargs)

    with patch("db.parties.members.delete_expired_members_in_doc", side_effect=_paused_cleanup):
        sweep_first = asyncio.create_task(sweep_expired_party_members(db=db, now=t0 + timedelta(minutes=13)))
        await sweep_entered_cleanup.wait()

        blocked_leave = asyncio.create_task(
            leave_server_party(
                db=db,
                guild_id=GUILD_ID,
                actor_id=USER_4_ID,
                party_id=party_id,
                now=t0 + timedelta(minutes=11),
            )
        )
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not blocked_leave.done()

        allow_sweep_finish.set()
        sweep_done = await sweep_first
        assert sweep_done.members_deleted == 1

        with pytest.raises(NotPartyMemberError):
            await blocked_leave


async def test_locked_action_uses_consistent_now_between_auth_check_and_cas():
    db, _ = _make_fake_db()
    t0 = datetime(2026, 12, 4, 21, 0, 0, tzinfo=UTC)
    temp_member = _make_member(user_id=USER_2_ID)

    created = await create_server_party(
        db=db,
        guild_id=GUILD_ID,
        creator_id=LEADER_ID,
        name="Clock Consistency",
        alias="clk",
        category="boss",
        now=t0,
    )
    party_id = created.party.id
    assert party_id is not None

    await join_server_party(
        db=db,
        guild_id=GUILD_ID,
        actor=temp_member,
        party_id=party_id,
        membership_type="temporary",
        raw_duration="5m",
        now=t0 + timedelta(seconds=1),
    )

    timestamps = iter(
        [
            t0 + timedelta(minutes=4),
            t0 + timedelta(minutes=6),
        ]
    )
    with patch(
        "services.party.actions.resolve_now", side_effect=lambda *, now=None: next(timestamps) if now is None else now
    ):
        res = await update_party_self_info(
            db=db,
            guild_id=GUILD_ID,
            actor_id=USER_2_ID,
            party_id=party_id,
            bio="Saved in time",
            upgrade_to_permanent=True,
        )

    assert res.upgraded is True
    assert res.member.bio == "Saved in time"
    assert res.member.membership_type == PartyMembershipType.PERMANENT
