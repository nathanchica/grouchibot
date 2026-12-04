import asyncio
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from db.constants import (
    COLLECTION_PARTIES,
    COLLECTION_SERVER_CONFIGS,
    PARTY_MAX_MEMBERS,
    EmbedColor,
    PartyAccess,
    PartyCategory,
    PartyMembershipType,
)
from db.errors import DatabaseUnavailableError
from db.models import PartyMember
from db.parties.types import UNSET
from db.server_config import clear_server_config_cache
from services.party.actions import (
    add_members_to_party,
    create_server_party,
    delete_server_party,
    edit_server_party,
    get_party_self_info,
    join_server_party,
    leave_server_party,
    load_party_autocomplete_candidates,
    load_party_members_page,
    load_server_parties_page,
    prepare_party_announce,
    prepare_party_delete,
    prepare_party_edit,
    prepare_party_join,
    reassign_party_host,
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
    PartyMemberNotFoundError,
    PartyNotFoundError,
    PartyPermissionError,
    PartyTargetNotMemberError,
    PrivatePartyJoinError,
)
from tests.db.parties.fake_collection import InMemoryPartiesCollection
from utils.lock import KeyedAsyncLock

GUILD_ID = 111000000000000001
OTHER_GUILD_ID = 111000000000000002
ADMIN_ROLE_ID = 999000000000000001
HOST_ID = 200000000000000001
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
    embed_color: EmbedColor = EmbedColor.PINK,
    admin_role_ids: list[str] | None = None,
) -> tuple[MagicMock, InMemoryPartiesCollection]:
    parties_col = InMemoryPartiesCollection()
    config_doc = {
        "server_id": str(GUILD_ID),
        "embed_color": embed_color.value,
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
    db, _ = _make_fake_db(embed_color=EmbedColor.GOLD)
    host = _make_member(user_id=HOST_ID)
    admin = _make_member(user_id=ADMIN_ID, role_ids=[ADMIN_ROLE_ID])
    outsider = _make_member(user_id=USER_2_ID)
    now = datetime(2026, 12, 4, 10, 0, 0, tzinfo=UTC)

    with pytest.raises(DatabaseUnavailableError):
        await create_server_party(
            db=None,
            guild_id=GUILD_ID,
            creator_id=HOST_ID,
            name="Lucid",
            alias="lucid",
            category="boss",
        )

    with pytest.raises(InvalidPartyAliasError) as reserved_exc:
        await create_server_party(
            db=db,
            guild_id=GUILD_ID,
            creator_id=HOST_ID,
            name="Lucid",
            alias="CREATE",
            category="boss",
        )
    assert reserved_exc.value.reason == "reserved"

    created = await create_server_party(
        db=db,
        guild_id=GUILD_ID,
        creator_id=HOST_ID,
        name="  Hard   Lucid\nRun ",
        alias="  Lucid_1 ",
        category="boss",
        access="public",
        description="  Min clear\nrun ",
        creator_bio="  Bishop\n270 ",
        now=now,
    )
    assert created.embed_color == EmbedColor.GOLD.hex_value
    assert created.party.name == "Hard Lucid Run"
    assert created.party.alias == "lucid_1"
    assert created.party.description == "Min clear run"
    assert created.party.host_id == str(HOST_ID)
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

    with pytest.raises(PartyPermissionError):
        await edit_server_party(
            db=db,
            guild_id=GUILD_ID,
            actor=outsider,
            party_id=created.party.id,  # type: ignore[arg-type]
            name="Hijacked",
        )

    # Host can keep same normalized alias and clear description.
    edit_ctx = await prepare_party_edit(db=db, guild_id=GUILD_ID, actor=host, alias="LUCID_1")
    assert edit_ctx.party.alias == "lucid_1"
    edited_host = await edit_server_party(
        db=db,
        guild_id=GUILD_ID,
        actor=host,
        party_id=created.party.id,  # type: ignore[arg-type]
        name="Chaos Lucid",
        alias="LUCID_1",
        category=PartyCategory.OTHER,
        access=PartyAccess.PRIVATE,
        description="   ",
        now=now + timedelta(minutes=1),
    )
    assert edited_host.previous.alias == "lucid_1"
    assert edited_host.party.name == "Chaos Lucid"
    assert edited_host.party.alias == "lucid_1"
    assert edited_host.party.category == PartyCategory.OTHER
    assert edited_host.party.access == PartyAccess.PRIVATE
    assert edited_host.party.description is None
    assert edited_host.embed_color == EmbedColor.GOLD.hex_value

    # Renaming to an existing server alias fails cleanly.
    with pytest.raises(PartyAlreadyExistsError) as rename_dup:
        await edit_server_party(
            db=db,
            guild_id=GUILD_ID,
            actor=host,
            party_id=created.party.id,  # type: ignore[arg-type]
            alias="will",
        )
    assert rename_dup.value.alias == "will"

    # Server admin can edit too.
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
    host = _make_member(user_id=HOST_ID)
    member = _make_member(user_id=USER_2_ID)
    non_admin = _make_member(user_id=USER_3_ID)
    admin = _make_member(user_id=ADMIN_ID, role_ids=[ADMIN_ROLE_ID])
    now = datetime(2026, 12, 4, 12, 0, 0, tzinfo=UTC)

    pub = await create_server_party(
        db=db,
        guild_id=GUILD_ID,
        creator_id=HOST_ID,
        name="Public Train",
        alias="train",
        category="training",
        access="public",
        now=now,
    )

    prep = await prepare_party_join(db=db, guild_id=GUILD_ID, actor=member, alias="train", now=now)
    assert prep.party.alias == "train"

    # Permanent join ignores invalid/unused raw_duration string.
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
    assert perm_join.became_host is False

    # Already-joined user rejected in both prepare and join.
    with pytest.raises(AlreadyPartyMemberError):
        await prepare_party_join(db=db, guild_id=GUILD_ID, actor=member, alias="train", now=now)
    with pytest.raises(AlreadyPartyMemberError):
        await join_server_party(db=db, guild_id=GUILD_ID, actor=member, alias="train", now=now)

    # Temporary join defaults to 30m when duration omitted and validates bounds.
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
    self_info = await get_party_self_info(db=db, guild_id=GUILD_ID, actor_id=USER_3_ID, alias="train", now=now)
    assert self_info.is_host is False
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
        creator_id=HOST_ID,
        name="Secret Boss",
        alias="secret",
        category="boss",
        access="private",
        now=now,
    )
    assert priv.party.host_id == host.id if False else priv.party.host_id == str(HOST_ID)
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
    col.docs[0]["host_id"] = str(800000000000000000)
    with pytest.raises(PartyCapacityReachedError):
        await prepare_party_join(db=db, guild_id=GUILD_ID, actor=admin, alias="train", now=now)
    with pytest.raises(PartyCapacityReachedError):
        await join_server_party(db=db, guild_id=GUILD_ID, actor=admin, alias="train", now=now)


async def test_leave_empty_party_recovery_and_private_lockout():
    db, _ = _make_fake_db(admin_role_ids=[])
    host = _make_member(user_id=HOST_ID)
    temp_user = _make_member(user_id=USER_2_ID)
    perm_user = _make_member(user_id=USER_3_ID)
    mod_admin = _make_member(user_id=ADMIN_ID, moderate_members=True)
    now = datetime(2026, 12, 4, 14, 0, 0, tzinfo=UTC)

    pub = await create_server_party(
        db=db,
        guild_id=GUILD_ID,
        creator_id=HOST_ID,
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

    # Host leaves -> earliest permanent member becomes host even though temp joined earlier.
    left_host = await leave_server_party(db=db, guild_id=GUILD_ID, actor_id=HOST_ID, alias="movie", now=now)
    assert left_host.host_reassigned is True
    assert left_host.new_host_id == str(USER_3_ID)
    assert left_host.became_empty is False

    # Permanent host leaves -> fallback to temporary member.
    left_perm = await leave_server_party(db=db, guild_id=GUILD_ID, actor_id=USER_3_ID, alias="movie", now=now)
    assert left_perm.host_reassigned is True
    assert left_perm.new_host_id == str(USER_2_ID)

    # Last member leaves -> empty party stays alive with host_id=None.
    left_last = await leave_server_party(db=db, guild_id=GUILD_ID, actor_id=USER_2_ID, alias="movie", now=now)
    assert left_last.became_empty is True
    assert left_last.is_private is False
    assert left_last.party.host_id is None

    # Next joiner recovers host on empty public party.
    rejoined = await join_server_party(
        db=db,
        guild_id=GUILD_ID,
        actor=temp_user,
        party_id=pub.party.id,
        membership_type="temporary",
        raw_duration="10m",
        now=now + timedelta(minutes=1),
    )
    assert rejoined.became_host is True
    assert rejoined.party.host_id == str(USER_2_ID)

    # Private empty party recovery is strictly admin-only.
    priv = await create_server_party(
        db=db,
        guild_id=GUILD_ID,
        creator_id=HOST_ID,
        name="Private",
        alias="priv",
        category="other",
        access="private",
        now=now,
    )
    priv_left = await leave_server_party(db=db, guild_id=GUILD_ID, actor_id=HOST_ID, alias="priv", now=now)
    assert priv_left.became_empty is True
    assert priv_left.is_private is True
    assert priv_left.party.host_id is None

    with pytest.raises(NotPartyMemberError):
        await leave_server_party(db=db, guild_id=GUILD_ID, actor_id=HOST_ID, alias="priv", now=now)
    with pytest.raises(PrivatePartyJoinError):
        await join_server_party(db=db, guild_id=GUILD_ID, actor=host, alias="priv", now=now)
    with pytest.raises(PartyPermissionError) as add_perm:
        await add_members_to_party(db=db, guild_id=GUILD_ID, actor=host, alias="priv", targets=[host], now=now)
    assert add_perm.value.is_private_empty is True
    with pytest.raises(PartyPermissionError) as edit_perm:
        await prepare_party_edit(db=db, guild_id=GUILD_ID, actor=host, alias="priv", now=now)
    assert edit_perm.value.is_private_empty is True
    with pytest.raises(PartyPermissionError) as del_perm:
        await prepare_party_delete(db=db, guild_id=GUILD_ID, actor=host, alias="priv", now=now)
    assert del_perm.value.is_private_empty is True

    # Server admin can recover empty private party via add or join or delete.
    recovered = await add_members_to_party(
        db=db,
        guild_id=GUILD_ID,
        actor=mod_admin,
        party_id=priv.party.id,
        targets=[host, temp_user],
        now=now + timedelta(minutes=1),
    )
    assert recovered.host_assigned is True
    assert recovered.new_host_id == str(HOST_ID)
    assert recovered.added_user_ids == (str(HOST_ID), str(USER_2_ID))


async def test_add_remove_host_and_delete_workflows():
    db, _ = _make_fake_db()
    host = _make_member(user_id=HOST_ID)
    u2 = _make_member(user_id=USER_2_ID)
    u3 = _make_member(user_id=USER_3_ID)
    u4 = _make_member(user_id=USER_4_ID)
    admin = _make_member(user_id=ADMIN_ID, role_ids=[ADMIN_ROLE_ID])
    bot_user = _make_member(user_id=BOT_ID, bot=True)
    now = datetime(2026, 12, 4, 15, 0, 0, tzinfo=UTC)

    await create_server_party(
        db=db,
        guild_id=GUILD_ID,
        creator_id=HOST_ID,
        name="Quest Party",
        alias="quest",
        category="quest",
        now=now,
    )

    with pytest.raises(PartyBotTargetError):
        await add_members_to_party(db=db, guild_id=GUILD_ID, actor=host, alias="quest", targets=[bot_user], now=now)

    non_member_user = MagicMock(spec=discord.User)
    non_member_user.id = USER_4_ID
    non_member_user.bot = False
    non_member_user.system = False
    with pytest.raises(PartyMemberNotFoundError) as non_member_exc:
        await add_members_to_party(
            db=db,
            guild_id=GUILD_ID,
            actor=host,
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
            actor=host,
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
        actor=host,
        alias="quest",
        targets=[host, u2, u2, u3],
        now=now + timedelta(seconds=1),
    )
    assert added.added_user_ids == (str(USER_2_ID), str(USER_3_ID))
    assert added.skipped_user_ids == (str(HOST_ID),)
    assert added.host_assigned is False

    # Host reassignment: no-op when targeting current host; fails for non-member.
    noop_host = await reassign_party_host(
        db=db,
        guild_id=GUILD_ID,
        actor=host,
        alias="quest",
        target=host,
        now=now + timedelta(seconds=2),
    )
    assert noop_host.changed is False
    assert noop_host.new_host_id == str(HOST_ID)

    with pytest.raises(PartyTargetNotMemberError) as host_nonmember:
        await reassign_party_host(db=db, guild_id=GUILD_ID, actor=host, alias="quest", target=u4, now=now)
    assert host_nonmember.value.action == "host"

    with pytest.raises(PartyBotTargetError):
        await reassign_party_host(db=db, guild_id=GUILD_ID, actor=host, alias="quest", target=bot_user, now=now)

    reassigned = await reassign_party_host(
        db=db,
        guild_id=GUILD_ID,
        actor=host,
        alias="quest",
        target=u2,
        now=now + timedelta(seconds=3),
    )
    assert reassigned.changed is True
    assert reassigned.previous_host_id == str(HOST_ID)
    assert reassigned.new_host_id == str(USER_2_ID)

    # Old host is no longer host, so cannot remove/host anymore.
    with pytest.raises(PartyPermissionError):
        await remove_member_from_party(db=db, guild_id=GUILD_ID, actor=host, alias="quest", target=u3, now=now)

    # Admin removes departed member by raw target_user_id (first inject departed member).
    departed_member = _make_member(user_id=DEPARTED_ID)
    await add_members_to_party(
        db=db,
        guild_id=GUILD_ID,
        actor=admin,
        alias="quest",
        targets=[departed_member],
        now=now + timedelta(seconds=4),
    )
    removed_departed = await remove_member_from_party(
        db=db,
        guild_id=GUILD_ID,
        actor=admin,
        alias="quest",
        target_user_id=DEPARTED_ID,
        now=now + timedelta(seconds=5),
    )
    assert removed_departed.removed_user_id == str(DEPARTED_ID)
    assert removed_departed.self_removed is False

    # remove @self by current host behaves like leave and auto-reassigns host.
    self_removed = await remove_member_from_party(
        db=db,
        guild_id=GUILD_ID,
        actor=u2,
        alias="quest",
        target=u2,
        now=now + timedelta(seconds=6),
    )
    assert self_removed.self_removed is True
    assert self_removed.host_reassigned is True
    assert self_removed.new_host_id == str(HOST_ID)

    with pytest.raises(PartyTargetNotMemberError) as rem_nonmember:
        await remove_member_from_party(db=db, guild_id=GUILD_ID, actor=host, alias="quest", target=u4, now=now)
    assert rem_nonmember.value.action == "remove"

    # Delete confirmation prep & deletion.
    with pytest.raises(PartyPermissionError):
        await prepare_party_delete(db=db, guild_id=GUILD_ID, actor=u3, alias="quest", now=now)
    with pytest.raises(PartyPermissionError):
        await delete_server_party(db=db, guild_id=GUILD_ID, actor=u3, alias="quest", now=now)

    del_ctx = await prepare_party_delete(db=db, guild_id=GUILD_ID, actor=host, alias="quest", now=now)
    assert del_ctx.party.alias == "quest"
    deleted = await delete_server_party(db=db, guild_id=GUILD_ID, actor=host, party_id=del_ctx.party.id, now=now)
    assert deleted.party.alias == "quest"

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
        creator_id=HOST_ID,
        name="Raid",
        alias="raid",
        category="boss",
        now=t0,
    )
    await add_members_to_party(
        db=db,
        guild_id=GUILD_ID,
        actor=_make_member(user_id=HOST_ID),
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
            actor_id=HOST_ID,
            alias="raid",
            message="   ",
            now=t0,
        )

    await join_server_party(db=db, guild_id=GUILD_ID, actor=u3, alias="raid", now=t0 + timedelta(seconds=3))
    # Temp member u4 expires before t0 + 3 minutes, so they are lazily pruned before collecting pings.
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
    assert prepared.member_user_ids == (str(HOST_ID), str(USER_2_ID), str(USER_3_ID))

    # Expired actor is rejected once temp membership expires.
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
        creator_id=HOST_ID,
        name="Locked Announce",
        alias="lckann",
        category="boss",
        now=t0,
    )
    await add_members_to_party(
        db=db,
        guild_id=GUILD_ID,
        actor=_make_member(user_id=HOST_ID),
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

    # Interleaving A: prepare_party_announce holds party lock across load, _find_member, and member_user_ids snapshot;
    # concurrent leave must wait until the announcement payload snapshot completes.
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
                actor_id=HOST_ID,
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
    assert announced.member_user_ids == (str(HOST_ID), str(USER_2_ID), str(USER_3_ID))
    assert str(USER_2_ID) not in {m.user_id for m in left.party.members}

    # Interleaving B: expiration sweep runs first while holding _DEFAULT_PARTY_LOCKS;
    # prepare_party_announce waits on the party lock and rejects the newly expired actor.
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


async def test_paginated_lookups_autocomplete_and_silent_expiration_sweep():
    db, _ = _make_fake_db(embed_color=EmbedColor.TEAL)
    host = _make_member(user_id=HOST_ID)
    regular = _make_member(user_id=USER_2_ID)
    admin = _make_member(user_id=ADMIN_ID, role_ids=[ADMIN_ROLE_ID])
    now = datetime(2026, 12, 4, 18, 0, 0, tzinfo=UTC)

    p_beta = await create_server_party(
        db=db,
        guild_id=GUILD_ID,
        creator_id=HOST_ID,
        name="Beta",
        alias="beta",
        category="boss",
        now=now,
    )
    p_alpha = await create_server_party(
        db=db,
        guild_id=GUILD_ID,
        creator_id=USER_2_ID,
        name="Alpha",
        alias="alpha",
        category="training",
        now=now,
    )
    # Add 30 members to beta so page 1 tests page-scoped display name resolution + host resolution.
    extra_members = [_make_member(user_id=700000000000000000 + i) for i in range(29)]
    await add_members_to_party(
        db=db,
        guild_id=GUILD_ID,
        actor=host,
        party_id=p_beta.party.id,
        targets=extra_members,
        now=now + timedelta(seconds=1),
    )

    list_page = await load_server_parties_page(db=db, guild_id=GUILD_ID, page=0, page_size=1, now=now)
    assert list_page.embed_color == EmbedColor.TEAL.hex_value
    assert list_page.page.total_count == 2
    assert list_page.page.total_pages == 2
    assert [e.alias for e in list_page.page.entries] == ["alpha"]

    with patch("services.party.actions.resolve_display_names", new=AsyncMock(return_value={"ok": "yes"})) as mock_names:
        page1 = await load_party_members_page(
            db=db,
            guild_id=GUILD_ID,
            alias="beta",
            page=1,
            page_size=25,
            now=now + timedelta(seconds=2),
        )
    assert page1.page.page == 1
    assert len(page1.page.members) == 5
    resolved_ids = mock_names.await_args.kwargs["user_ids"]
    assert resolved_ids == [*(m.user_id for m in page1.page.members), str(HOST_ID)]

    # Autocomplete scopes: all, member, host_or_admin + expired temp member exclusion.
    await join_server_party(
        db=db,
        guild_id=GUILD_ID,
        actor=regular,
        alias="beta",
        membership_type="temporary",
        raw_duration="5m",
        now=now + timedelta(seconds=3),
    )
    # Before expiration: regular is member of both alpha (host) and beta (temp).
    member_candidates = await load_party_autocomplete_candidates(
        db=db,
        guild_id=GUILD_ID,
        user=regular,
        scope="member",
        now=now + timedelta(minutes=1),
    )
    assert [c.alias for c in member_candidates] == ["alpha", "beta"]

    # After 5m expiration: regular is only active in alpha.
    member_candidates_after = await load_party_autocomplete_candidates(
        db=db,
        guild_id=GUILD_ID,
        user=regular,
        scope="member",
        now=now + timedelta(minutes=6),
    )
    assert [c.alias for c in member_candidates_after] == ["alpha"]

    host_only = await load_party_autocomplete_candidates(
        db=db,
        guild_id=GUILD_ID,
        user=regular,
        scope="host_or_admin",
        now=now + timedelta(minutes=1),
    )
    assert [c.alias for c in host_only] == ["alpha"]

    admin_all = await load_party_autocomplete_candidates(
        db=db,
        guild_id=GUILD_ID,
        user=admin,
        scope="host_or_admin",
        now=now + timedelta(minutes=1),
    )
    assert [c.alias for c in admin_all] == ["alpha", "beta"]

    # Silent expiration sweep prunes expired temp member and reassigns host when expired host leaves.
    p_temp_host = await create_server_party(
        db=db,
        guild_id=GUILD_ID,
        creator_id=HOST_ID,
        name="Temp Host Party",
        alias="temph",
        category="quest",
        now=now,
    )
    await join_server_party(
        db=db,
        guild_id=GUILD_ID,
        actor=admin,
        party_id=p_temp_host.party.id,
        membership_type="temporary",
        raw_duration="2m",
        now=now + timedelta(seconds=1),
    )
    # Transfer host to temp member admin, then remove permanent creator so temp member is sole host.
    await reassign_party_host(
        db=db,
        guild_id=GUILD_ID,
        actor=host,
        party_id=p_temp_host.party.id,
        target=admin,
        now=now + timedelta(seconds=2),
    )
    await join_server_party(
        db=db,
        guild_id=GUILD_ID,
        actor=regular,
        party_id=p_temp_host.party.id,
        membership_type="permanent",
        now=now + timedelta(seconds=3),
    )
    await leave_server_party(
        db=db,
        guild_id=GUILD_ID,
        actor_id=HOST_ID,
        party_id=p_temp_host.party.id,
        now=now + timedelta(seconds=4),
    )
    sweep_res = await sweep_expired_party_members(db=db, now=now + timedelta(minutes=6))
    assert sweep_res.parties_updated == 2
    assert sweep_res.members_deleted == 2

    refreshed_temph = await load_party_members_page(db=db, guild_id=GUILD_ID, party_id=p_temp_host.party.id)
    assert refreshed_temph.page.host_id == str(USER_2_ID)
    assert [m.user_id for m in refreshed_temph.page.members] == [str(USER_2_ID)]
    assert p_alpha.party.alias == "alpha"


async def test_per_party_lock_serializes_concurrent_mutations():
    db, _ = _make_fake_db()
    now = datetime(2026, 12, 4, 19, 0, 0, tzinfo=UTC)
    created = await create_server_party(
        db=db,
        guild_id=GUILD_ID,
        creator_id=HOST_ID,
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
    assert member_ids == {str(HOST_ID), *(str(m.id) for m in joiners)}


async def test_sweep_and_mutations_serialize_under_default_party_locks():
    db, _ = _make_fake_db()
    t0 = datetime(2026, 12, 4, 20, 0, 0, tzinfo=UTC)
    host = _make_member(user_id=HOST_ID)
    temp_host = _make_member(user_id=USER_2_ID)
    perm_backup = _make_member(user_id=USER_3_ID)

    created = await create_server_party(
        db=db,
        guild_id=GUILD_ID,
        creator_id=HOST_ID,
        name="Sweep Lock Party",
        alias="swplck",
        category="boss",
        now=t0,
    )
    party_id = created.party.id
    assert party_id is not None

    # Make temp_host (5m TTL) the current host, with perm_backup as fallback.
    await join_server_party(
        db=db,
        guild_id=GUILD_ID,
        actor=temp_host,
        party_id=party_id,
        membership_type="temporary",
        raw_duration="5m",
        now=t0 + timedelta(seconds=1),
    )
    await join_server_party(
        db=db,
        guild_id=GUILD_ID,
        actor=perm_backup,
        party_id=party_id,
        membership_type="permanent",
        now=t0 + timedelta(seconds=2),
    )
    await reassign_party_host(
        db=db,
        guild_id=GUILD_ID,
        actor=host,
        party_id=party_id,
        target=temp_host,
        now=t0 + timedelta(seconds=3),
    )
    await leave_server_party(
        db=db,
        guild_id=GUILD_ID,
        actor_id=HOST_ID,
        party_id=party_id,
        now=t0 + timedelta(seconds=4),
    )

    # Interleaving A: edit holds _DEFAULT_PARTY_LOCKS between _ensure_host_or_admin and update_party.
    # Sweep must wait on _DEFAULT_PARTY_LOCKS rather than expiring temp_host mid-action.
    from services.party import actions as party_actions

    entered_auth = asyncio.Event()
    allow_commit = asyncio.Event()
    original_ensure = party_actions._ensure_host_or_admin

    async def _paused_ensure(**kwargs):
        await original_ensure(**kwargs)
        entered_auth.set()
        await allow_commit.wait()

    with patch("services.party.actions._ensure_host_or_admin", side_effect=_paused_ensure):
        edit_task = asyncio.create_task(
            edit_server_party(
                db=db,
                guild_id=GUILD_ID,
                actor=temp_host,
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

    after_sweep = await load_party_members_page(db=db, guild_id=GUILD_ID, party_id=party_id)
    assert after_sweep.page.name == "Edited Before Sweep"
    assert after_sweep.page.host_id == str(USER_3_ID)

    # Interleaving B: sweep acquires lock first; waiting action by expired temp_host sees post-sweep host and rejects.
    temp_host_2 = _make_member(user_id=USER_4_ID)
    await join_server_party(
        db=db,
        guild_id=GUILD_ID,
        actor=temp_host_2,
        party_id=party_id,
        membership_type="temporary",
        raw_duration="5m",
        now=t0 + timedelta(minutes=7),
    )
    await reassign_party_host(
        db=db,
        guild_id=GUILD_ID,
        actor=perm_backup,
        party_id=party_id,
        target=temp_host_2,
        now=t0 + timedelta(minutes=7, seconds=1),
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

        # Even if action's clock was slightly earlier, waiting for sweep means DB already reassigned host away.
        blocked_delete = asyncio.create_task(
            delete_server_party(
                db=db,
                guild_id=GUILD_ID,
                actor=temp_host_2,
                party_id=party_id,
                now=t0 + timedelta(minutes=11),
            )
        )
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not blocked_delete.done()

        allow_sweep_finish.set()
        sweep_done = await sweep_first
        assert sweep_done.members_deleted == 1

        with pytest.raises(PartyPermissionError):
            await blocked_delete


async def test_locked_action_uses_consistent_now_between_auth_check_and_cas():
    db, _ = _make_fake_db()
    t0 = datetime(2026, 12, 4, 21, 0, 0, tzinfo=UTC)
    host = _make_member(user_id=HOST_ID)
    temp_host = _make_member(user_id=USER_2_ID)

    created = await create_server_party(
        db=db,
        guild_id=GUILD_ID,
        creator_id=HOST_ID,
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
        actor=temp_host,
        party_id=party_id,
        membership_type="temporary",
        raw_duration="5m",
        now=t0 + timedelta(seconds=1),
    )
    await reassign_party_host(
        db=db,
        guild_id=GUILD_ID,
        actor=host,
        party_id=party_id,
        target=temp_host,
        now=t0 + timedelta(seconds=2),
    )
    await leave_server_party(
        db=db,
        guild_id=GUILD_ID,
        actor_id=HOST_ID,
        party_id=party_id,
        now=t0 + timedelta(seconds=3),
    )

    # Simulate wall clock crossing expiry while _ensure_host_or_admin runs.
    timestamps = iter(
        [
            t0 + timedelta(minutes=4),  # _acquire_locked_party samples locked_now once
            t0 + timedelta(minutes=6),  # any unpinned resolve_now(now=None) would be past expiry
        ]
    )
    with patch(
        "services.party.actions.resolve_now", side_effect=lambda *, now=None: next(timestamps) if now is None else now
    ):
        res = await edit_server_party(
            db=db,
            guild_id=GUILD_ID,
            actor=temp_host,
            party_id=party_id,
            name="Consistent Timestamp",
        )

    assert res.party.name == "Consistent Timestamp"
    assert res.party.host_id == str(USER_2_ID)
