import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from db.constants import PARTY_MAX_MEMBERS, PartyMembershipType
from db.parties.members import add_party_members, create_party_member, demote_party_leaders
from db.parties.move import move_party_member as db_move_party_member
from db.parties.mutations import update_party
from db.parties.queries import get_party_by_alias, get_party_by_id
from services.party.errors import PartyError, PartyErrorCode
from services.party.members import join_server_party
from services.party.move import move_member_between_parties
from services.party.mutations import create_server_party
from services.party.types import CreatePartyInput, JoinPartyInput, MovePartyMemberOutcome, PartyRef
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
    make_fake_db,
    make_member,
    make_party_ctx,
    make_role_obj,
)
from utils.experimentation import FeatureFlag
from utils.lock import KeyedAsyncLock


@pytest.fixture(autouse=True)
def _disable_postgres(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(FeatureFlag.USE_POSTGRES.value, "false")


async def test_move_permissions_same_party_missing_and_target_validation():
    db, _ = make_fake_db()
    now = datetime(2026, 12, 5, 12, 0, 0, tzinfo=UTC)

    src_leader = make_member(user_id=LEADER_ID)
    dst_leader = make_member(user_id=USER_2_ID)
    target = make_member(user_id=USER_3_ID)
    regular = make_member(user_id=USER_4_ID)
    admin = make_member(user_id=ADMIN_ID, role_ids=[ADMIN_ROLE_ID])

    src = await create_server_party(
        ctx=make_party_ctx(db, now=now),
        creator=src_leader,
        data=CreatePartyInput(name="Source", alias="src", category="boss"),
    )
    dst = await create_server_party(
        ctx=make_party_ctx(db, now=now),
        creator=dst_leader,
        data=CreatePartyInput(name="Dest", alias="dst", category="boss"),
    )
    assert src.party.id is not None and dst.party.id is not None

    # Regular member and source-only leader cannot move into dst.
    for actor in (regular, src_leader):
        with pytest.raises(PartyError) as perm_err:
            await move_member_between_parties(
                ctx=make_party_ctx(db, now=now),
                actor=actor,
                from_party=PartyRef.by_alias("src"),
                to_party=PartyRef.by_alias("dst"),
                target=target,
            )
        assert perm_err.value.code is PartyErrorCode.PERMISSION_DENIED
        assert perm_err.value.context.action == "move"
        assert perm_err.value.context.alias == "dst"
        assert perm_err.value.context.is_leaderless is False

    # Same-party rejected via alias, ID, and mixed alias/ID without deadlocking.
    with pytest.raises(PartyError) as same_alias:
        await move_member_between_parties(
            ctx=make_party_ctx(db, now=now),
            actor=dst_leader,
            from_party=PartyRef.by_alias("DST"),
            to_party=PartyRef.by_alias("dst"),
            target=target,
        )
    assert same_alias.value.code is PartyErrorCode.SAME_PARTY
    assert same_alias.value.context.alias == "dst"

    with pytest.raises(PartyError) as same_id:
        await move_member_between_parties(
            ctx=make_party_ctx(db, now=now),
            actor=dst_leader,
            from_party=PartyRef.by_id(dst.party.id),
            to_party=PartyRef.by_id(dst.party.id),
            target=target,
        )
    assert same_id.value.code is PartyErrorCode.SAME_PARTY

    with pytest.raises(PartyError) as same_mixed:
        await move_member_between_parties(
            ctx=make_party_ctx(db, now=now),
            actor=dst_leader,
            from_party=PartyRef.by_id(dst.party.id),
            to_party=PartyRef.by_alias("dst"),
            target=target,
        )
    assert same_mixed.value.code is PartyErrorCode.SAME_PARTY

    # Missing source or destination raises PARTY_NOT_FOUND with expected alias.
    with pytest.raises(PartyError) as missing_src:
        await move_member_between_parties(
            ctx=make_party_ctx(db, now=now),
            actor=dst_leader,
            from_party=PartyRef.by_alias("nope"),
            to_party=PartyRef.by_alias("dst"),
            target=target,
        )
    assert missing_src.value.code is PartyErrorCode.PARTY_NOT_FOUND
    assert missing_src.value.context.alias == "nope"

    with pytest.raises(PartyError) as missing_dst:
        await move_member_between_parties(
            ctx=make_party_ctx(db, now=now),
            actor=dst_leader,
            from_party=PartyRef.by_alias("src"),
            to_party=PartyRef.by_alias("nope"),
            target=target,
        )
    assert missing_dst.value.code is PartyErrorCode.PARTY_NOT_FOUND
    assert missing_dst.value.context.alias == "nope"

    # Bot, system, non-Member, and wrong-guild targets rejected.
    with pytest.raises(PartyError) as bot_err:
        await move_member_between_parties(
            ctx=make_party_ctx(db, now=now),
            actor=dst_leader,
            from_party=PartyRef.by_alias("src"),
            to_party=PartyRef.by_alias("dst"),
            target=make_member(user_id=BOT_ID, bot=True),
        )
    assert bot_err.value.code is PartyErrorCode.BOT_TARGET

    with pytest.raises(PartyError) as sys_err:
        await move_member_between_parties(
            ctx=make_party_ctx(db, now=now),
            actor=dst_leader,
            from_party=PartyRef.by_alias("src"),
            to_party=PartyRef.by_alias("dst"),
            target=make_member(user_id=BOT_ID, system=True),
        )
    assert sys_err.value.code is PartyErrorCode.BOT_TARGET
    assert sys_err.value.context.is_system is True

    departed_user = MagicMock(spec=discord.User, id=DEPARTED_ID, bot=False, system=False)
    with pytest.raises(PartyError) as departed_err:
        await move_member_between_parties(
            ctx=make_party_ctx(db, now=now),
            actor=dst_leader,
            from_party=PartyRef.by_alias("src"),
            to_party=PartyRef.by_alias("dst"),
            target=departed_user,  # type: ignore[arg-type]
        )
    assert departed_err.value.code is PartyErrorCode.MEMBER_NOT_FOUND

    wrong_guild = make_member(user_id=USER_3_ID, guild_id=OTHER_GUILD_ID)
    with pytest.raises(PartyError) as wrong_guild_err:
        await move_member_between_parties(
            ctx=make_party_ctx(db, now=now),
            actor=dst_leader,
            from_party=PartyRef.by_alias("src"),
            to_party=PartyRef.by_alias("dst"),
            target=wrong_guild,
        )
    assert wrong_guild_err.value.code is PartyErrorCode.MEMBER_NOT_FOUND

    # Leaderless dst: regular member gets is_leaderless=True, admin succeeds.
    await demote_party_leaders(
        db=db,
        party_id=dst.party.id,
        server_id=str(GUILD_ID),
        user_ids=[str(USER_2_ID)],
        now=now + timedelta(seconds=1),
    )
    with pytest.raises(PartyError) as leaderless_perm:
        await move_member_between_parties(
            ctx=make_party_ctx(db, now=now + timedelta(seconds=2)),
            actor=dst_leader,
            from_party=PartyRef.by_alias("src"),
            to_party=PartyRef.by_alias("dst"),
            target=target,
        )
    assert leaderless_perm.value.code is PartyErrorCode.PERMISSION_DENIED
    assert leaderless_perm.value.context.is_leaderless is True

    admin_add = await move_member_between_parties(
        ctx=make_party_ctx(db, now=now + timedelta(seconds=3)),
        actor=admin,
        from_party=PartyRef.by_alias("src"),
        to_party=PartyRef.by_alias("dst"),
        target=target,
    )
    assert admin_add.added_to_destination is True
    assert admin_add.removed_from_source is False


async def test_move_four_membership_cases_source_flags_and_capacity():
    db, _ = make_fake_db()
    now = datetime(2026, 12, 5, 12, 0, 0, tzinfo=UTC)

    src_leader = make_member(user_id=LEADER_ID)
    dst_leader = make_member(user_id=USER_2_ID)
    u3 = make_member(user_id=USER_3_ID)
    u4 = make_member(user_id=USER_4_ID)

    src = await create_server_party(
        ctx=make_party_ctx(db, now=now),
        creator=src_leader,
        data=CreatePartyInput(name="Private Src", alias="src", category="boss", access="private"),
    )
    dst = await create_server_party(
        ctx=make_party_ctx(db, now=now),
        creator=dst_leader,
        data=CreatePartyInput(name="Public Dst", alias="dst", category="boss", access="public"),
    )
    assert src.party.id is not None and dst.party.id is not None

    # u3 joins src as temporary with bio.
    await create_party_member(
        db=db,
        party_id=src.party.id,
        server_id=str(GUILD_ID),
        user_id=str(USER_3_ID),
        membership_type=PartyMembershipType.TEMPORARY,
        bio="Temp in src",
        expires_at=now + timedelta(hours=1),
        now=now + timedelta(seconds=1),
    )

    # Case 1 (in src, not in dst): temp in src -> permanent with bio=None in dst.
    res_move = await move_member_between_parties(
        ctx=make_party_ctx(db, now=now + timedelta(minutes=1)),
        actor=dst_leader,
        from_party=PartyRef.by_alias("src"),
        to_party=PartyRef.by_alias("dst"),
        target=u3,
    )
    assert isinstance(res_move, MovePartyMemberOutcome)
    assert res_move.removed_from_source is True
    assert res_move.added_to_destination is True
    assert res_move.source_is_leaderless is False
    assert res_move.source_became_empty is False
    assert res_move.source_is_private is True
    dest_u3 = next(m for m in res_move.to_party.members if m.user_id == str(USER_3_ID))
    assert dest_u3.membership_type == PartyMembershipType.PERMANENT
    assert dest_u3.bio is None
    assert dest_u3.expires_at is None

    # Case 2 (in src, already temporary in dst): dst kept as-is, removed from src (leaving src empty & private).
    await create_party_member(
        db=db,
        party_id=src.party.id,
        server_id=str(GUILD_ID),
        user_id=str(USER_4_ID),
        now=now + timedelta(minutes=2),
    )
    temp_exp = now + timedelta(hours=2)
    await create_party_member(
        db=db,
        party_id=dst.party.id,
        server_id=str(GUILD_ID),
        user_id=str(USER_4_ID),
        membership_type=PartyMembershipType.TEMPORARY,
        bio="Keep dst bio",
        expires_at=temp_exp,
        now=now + timedelta(minutes=3),
    )
    res_already_u4 = await move_member_between_parties(
        ctx=make_party_ctx(db, now=now + timedelta(minutes=4)),
        actor=dst_leader,
        from_party=PartyRef.by_alias("src"),
        to_party=PartyRef.by_alias("dst"),
        target=u4,
    )
    assert res_already_u4.removed_from_source is True
    assert res_already_u4.added_to_destination is False
    dest_u4 = next(m for m in res_already_u4.to_party.members if m.user_id == str(USER_4_ID))
    assert dest_u4.membership_type == PartyMembershipType.TEMPORARY
    assert dest_u4.bio == "Keep dst bio"
    assert dest_u4.expires_at == temp_exp

    # Move leader from private src -> src becomes empty + private, yet retains leader_ids (source_is_leaderless=False).
    res_empty = await move_member_between_parties(
        ctx=make_party_ctx(db, now=now + timedelta(minutes=5)),
        actor=dst_leader,
        from_party=PartyRef.by_alias("src"),
        to_party=PartyRef.by_alias("dst"),
        target=src_leader,
    )
    assert res_empty.removed_from_source is True
    assert res_empty.added_to_destination is True
    assert res_empty.source_is_leaderless is False
    assert res_empty.source_became_empty is True
    assert res_empty.source_is_private is True
    assert res_empty.from_party.leader_ids == [str(LEADER_ID)]

    # Case 3 (absent from empty src, not in dst): treated as add; source_became_empty must be False.
    u5 = make_member(user_id=600000000000000005)
    res_add = await move_member_between_parties(
        ctx=make_party_ctx(db, now=now + timedelta(minutes=6)),
        actor=dst_leader,
        from_party=PartyRef.by_alias("src"),
        to_party=PartyRef.by_alias("dst"),
        target=u5,
    )
    assert res_add.removed_from_source is False
    assert res_add.added_to_destination is True
    assert res_add.source_became_empty is False
    assert res_add.source_is_leaderless is False

    # Demoting src_leader makes source_is_leaderless=True on subsequent moves from src.
    await demote_party_leaders(
        db=db,
        party_id=src.party.id,
        server_id=str(GUILD_ID),
        user_ids=[str(LEADER_ID)],
        now=now + timedelta(minutes=6),
    )
    await create_party_member(
        db=db,
        party_id=src.party.id,
        server_id=str(GUILD_ID),
        user_id=str(u5.id),
        now=now + timedelta(minutes=6),
    )
    res_leaderless_move = await move_member_between_parties(
        ctx=make_party_ctx(db, now=now + timedelta(minutes=7)),
        actor=dst_leader,
        from_party=PartyRef.by_alias("src"),
        to_party=PartyRef.by_alias("dst"),
        target=u5,
    )
    assert res_leaderless_move.removed_from_source is True
    assert res_leaderless_move.added_to_destination is False
    assert res_leaderless_move.source_became_empty is True
    assert res_leaderless_move.source_is_leaderless is True
    assert res_leaderless_move.source_is_private is True

    # Case 4 (absent from src, already in dst): no-op.
    res_noop = await move_member_between_parties(
        ctx=make_party_ctx(db, now=now + timedelta(minutes=7)),
        actor=dst_leader,
        from_party=PartyRef.by_alias("src"),
        to_party=PartyRef.by_alias("dst"),
        target=u5,
    )
    assert res_noop.removed_from_source is False
    assert res_noop.added_to_destination is False

    # Capacity reached on dst raises PartyErrorCode.CAPACITY_REACHED with alias=dst.alias.
    await add_party_members(
        db=db,
        party_id=dst.party.id,
        server_id=str(GUILD_ID),
        user_ids=[f"70000000000000{i:04d}" for i in range(PARTY_MAX_MEMBERS - len(res_noop.to_party.members))],
        now=now + timedelta(minutes=8),
    )
    overflow = make_member(user_id=600000000000000099)
    with pytest.raises(PartyError) as cap_err:
        await move_member_between_parties(
            ctx=make_party_ctx(db, now=now + timedelta(minutes=9)),
            actor=dst_leader,
            from_party=PartyRef.by_alias("src"),
            to_party=PartyRef.by_alias("dst"),
            target=overflow,
        )
    assert cap_err.value.code is PartyErrorCode.CAPACITY_REACHED
    assert cap_err.value.context.alias == "dst"
    assert cap_err.value.context.limit == PARTY_MAX_MEMBERS


async def test_move_role_sync_and_warnings():
    db, _ = make_fake_db()
    src_role = make_role_obj(role_id=888000000000000011, name="Party-src", position=2)
    dst_role = make_role_obj(role_id=888000000000000012, name="Party-dst", position=1)
    bot_top = make_role_obj(role_id=888000000000000099, name="Bot", position=10)

    src_leader = make_member(user_id=LEADER_ID)
    src_leader.add_roles = AsyncMock()
    src_leader.remove_roles = AsyncMock()
    dst_leader = make_member(user_id=USER_2_ID)
    dst_leader.add_roles = AsyncMock()
    u3 = make_member(user_id=USER_3_ID)
    u3.add_roles = AsyncMock()
    u3.remove_roles = AsyncMock()
    u4 = make_member(user_id=USER_4_ID)
    u4.add_roles = AsyncMock()
    u4.remove_roles = AsyncMock()

    roles_by_id = {src_role.id: src_role, dst_role.id: dst_role}
    members_by_id = {LEADER_ID: src_leader, USER_2_ID: dst_leader, USER_3_ID: u3, USER_4_ID: u4}
    guild = MagicMock(spec=discord.Guild)
    guild.id = GUILD_ID
    guild.me = MagicMock(
        spec=discord.Member,
        top_role=bot_top,
        guild_permissions=discord.Permissions(manage_roles=True),
    )
    guild.get_role = MagicMock(side_effect=lambda rid: roles_by_id.get(rid))
    guild.get_member = MagicMock(side_effect=lambda uid: members_by_id.get(uid))
    guild.fetch_member = AsyncMock(side_effect=lambda uid: members_by_id[uid])
    guild.create_role = AsyncMock(side_effect=[src_role, dst_role])

    t0 = datetime(2026, 12, 5, 10, 0, 0, tzinfo=UTC)
    await create_server_party(
        ctx=make_party_ctx(db, guild=guild, now=t0),
        creator=src_leader,
        data=CreatePartyInput(name="Source", alias="src", category="boss"),
    )
    await create_server_party(
        ctx=make_party_ctx(db, guild=guild, now=t0),
        creator=dst_leader,
        data=CreatePartyInput(name="Dest", alias="dst", category="boss"),
    )

    # 0. Moving a source leader out preserves src.leader_ids, unassigns src_role, and assigns dst_role.
    src_leader.roles = [src_role]
    res0 = await move_member_between_parties(
        ctx=make_party_ctx(db, guild=guild, now=t0 + timedelta(seconds=30)),
        actor=dst_leader,
        from_party=PartyRef.by_alias("src"),
        to_party=PartyRef.by_alias("dst"),
        target=src_leader,
    )
    assert res0.role_warnings == ()
    assert res0.from_party.leader_ids == [str(LEADER_ID)]
    assert res0.to_party.leader_ids == [str(USER_2_ID)]
    src_leader.remove_roles.assert_awaited_once_with(src_role, reason="Moved from party 'src' to 'dst'")
    src_leader.add_roles.assert_awaited_with(dst_role, reason="Moved from party 'src' to 'dst'")

    # 1. Normal move: unassigns src_role and assigns dst_role.
    await join_server_party(ctx=make_party_ctx(db, guild=guild, now=t0), actor=u3, party=PartyRef.by_alias("src"))
    u3.roles = [src_role]
    u3.add_roles.reset_mock()
    u3.remove_roles.reset_mock()

    res1 = await move_member_between_parties(
        ctx=make_party_ctx(db, guild=guild, now=t0 + timedelta(minutes=1)),
        actor=dst_leader,
        from_party=PartyRef.by_alias("src"),
        to_party=PartyRef.by_alias("dst"),
        target=u3,
    )
    assert res1.role_warnings == ()
    u3.remove_roles.assert_awaited_once_with(src_role, reason="Moved from party 'src' to 'dst'")
    u3.add_roles.assert_awaited_once_with(dst_role, reason="Moved from party 'src' to 'dst'")

    # 2. Absent from src + already in dst: touches neither role.
    u3.roles = [dst_role]
    u3.add_roles.reset_mock()
    u3.remove_roles.reset_mock()
    res2 = await move_member_between_parties(
        ctx=make_party_ctx(db, guild=guild, now=t0 + timedelta(minutes=2)),
        actor=dst_leader,
        from_party=PartyRef.by_alias("src"),
        to_party=PartyRef.by_alias("dst"),
        target=u3,
    )
    assert res2.role_warnings == ()
    u3.remove_roles.assert_not_awaited()
    u3.add_roles.assert_not_awaited()

    # 3. Already in dst + active in src: unassigns src_role only.
    await join_server_party(ctx=make_party_ctx(db, guild=guild, now=t0), actor=u3, party=PartyRef.by_alias("src"))
    u3.roles = [src_role, dst_role]
    u3.add_roles.reset_mock()
    u3.remove_roles.reset_mock()
    res3 = await move_member_between_parties(
        ctx=make_party_ctx(db, guild=guild, now=t0 + timedelta(minutes=3)),
        actor=dst_leader,
        from_party=PartyRef.by_alias("src"),
        to_party=PartyRef.by_alias("dst"),
        target=u3,
    )
    assert res3.role_warnings == ()
    u3.remove_roles.assert_awaited_once_with(src_role, reason="Moved from party 'src' to 'dst'")
    u3.add_roles.assert_not_awaited()

    # 4. Absent from src + not in dst: assigns dst_role only with "Added to party 'dst'" reason.
    u4.roles = []
    res4 = await move_member_between_parties(
        ctx=make_party_ctx(db, guild=guild, now=t0 + timedelta(minutes=4)),
        actor=dst_leader,
        from_party=PartyRef.by_alias("src"),
        to_party=PartyRef.by_alias("dst"),
        target=u4,
    )
    assert res4.role_warnings == ()
    u4.remove_roles.assert_not_awaited()
    u4.add_roles.assert_awaited_once_with(dst_role, reason="Added to party 'dst'")

    # 5. Expired temp member in src -> lazy prune unassigns src_role AND move assigns dst_role;
    #    role failures surface merged role_warnings without aborting the DB move.
    u4_expired = make_member(user_id=600000000000000044)
    u4_expired.roles = [src_role]
    u4_expired.add_roles = AsyncMock(side_effect=discord.Forbidden(MagicMock(status=403), "Forbidden"))
    u4_expired.remove_roles = AsyncMock()
    members_by_id[u4_expired.id] = u4_expired
    await join_server_party(
        ctx=make_party_ctx(db, guild=guild, now=t0),
        actor=u4_expired,
        party=PartyRef.by_alias("src"),
        data=JoinPartyInput(membership_type="temporary", raw_duration="2m"),
    )
    u4_expired.add_roles.reset_mock()
    u4_expired.remove_roles.reset_mock()
    res5 = await move_member_between_parties(
        ctx=make_party_ctx(db, guild=guild, now=t0 + timedelta(minutes=5)),
        actor=dst_leader,
        from_party=PartyRef.by_alias("src"),
        to_party=PartyRef.by_alias("dst"),
        target=u4_expired,
    )
    assert res5.removed_from_source is False
    assert res5.added_to_destination is True
    u4_expired.remove_roles.assert_awaited_once_with(src_role, reason="Temporary membership expired in party 'src'")
    u4_expired.add_roles.assert_awaited_once_with(dst_role, reason="Added to party 'dst'")
    assert res5.role_warnings == ("role_assign_missing_permissions",)

    # 6. Active in src AND expired temporary member in dst -> expired cleanup in dst must NOT strip dst_role.
    u_dst_exp = make_member(user_id=600000000000000055)
    u_dst_exp.roles = [src_role, dst_role]
    u_dst_exp.add_roles = AsyncMock()
    u_dst_exp.remove_roles = AsyncMock()
    members_by_id[u_dst_exp.id] = u_dst_exp
    await join_server_party(
        ctx=make_party_ctx(db, guild=guild, now=t0),
        actor=u_dst_exp,
        party=PartyRef.by_alias("src"),
    )
    await join_server_party(
        ctx=make_party_ctx(db, guild=guild, now=t0),
        actor=u_dst_exp,
        party=PartyRef.by_alias("dst"),
        data=JoinPartyInput(membership_type="temporary", raw_duration="2m"),
    )
    u_dst_exp.add_roles.reset_mock()
    u_dst_exp.remove_roles.reset_mock()
    res6 = await move_member_between_parties(
        ctx=make_party_ctx(db, guild=guild, now=t0 + timedelta(minutes=5)),
        actor=dst_leader,
        from_party=PartyRef.by_alias("src"),
        to_party=PartyRef.by_alias("dst"),
        target=u_dst_exp,
    )
    assert res6.removed_from_source is True
    assert res6.added_to_destination is True
    assert res6.role_warnings == ()
    moved_dst_member = next(m for m in res6.to_party.members if m.user_id == str(u_dst_exp.id))
    assert moved_dst_member.membership_type == PartyMembershipType.PERMANENT
    assert moved_dst_member.expires_at is None
    assert moved_dst_member.bio is None
    u_dst_exp.remove_roles.assert_awaited_once_with(src_role, reason="Moved from party 'src' to 'dst'")
    u_dst_exp.add_roles.assert_awaited_once_with(dst_role, reason="Moved from party 'src' to 'dst'")

    # 7. Capacity failure while active in src preserves src membership and src_role.
    u_cap = make_member(user_id=600000000000000066)
    u_cap.roles = [src_role]
    u_cap.add_roles = AsyncMock()
    u_cap.remove_roles = AsyncMock()
    members_by_id[u_cap.id] = u_cap
    await join_server_party(
        ctx=make_party_ctx(db, guild=guild, now=t0),
        actor=u_cap,
        party=PartyRef.by_alias("src"),
    )
    dst_loaded = await get_party_by_alias(db=db, server_id=str(GUILD_ID), alias="dst", now=t0 + timedelta(minutes=5))
    assert dst_loaded is not None and dst_loaded.id is not None
    await add_party_members(
        db=db,
        party_id=dst_loaded.id,
        server_id=str(GUILD_ID),
        user_ids=[f"80000000000000{i:04d}" for i in range(PARTY_MAX_MEMBERS - len(dst_loaded.members))],
        now=t0 + timedelta(minutes=6),
    )
    u_cap.add_roles.reset_mock()
    u_cap.remove_roles.reset_mock()
    with pytest.raises(PartyError) as cap_err:
        await move_member_between_parties(
            ctx=make_party_ctx(db, guild=guild, now=t0 + timedelta(minutes=7)),
            actor=dst_leader,
            from_party=PartyRef.by_alias("src"),
            to_party=PartyRef.by_alias("dst"),
            target=u_cap,
        )
    assert cap_err.value.code is PartyErrorCode.CAPACITY_REACHED
    assert cap_err.value.context.alias == "dst"
    src_after = await get_party_by_alias(db=db, server_id=str(GUILD_ID), alias="src", now=t0 + timedelta(minutes=7))
    assert src_after is not None
    assert any(m.user_id == str(u_cap.id) for m in src_after.members)
    u_cap.remove_roles.assert_not_awaited()
    u_cap.add_roles.assert_not_awaited()


async def test_concurrent_opposite_moves_acquire_locks_in_sorted_order_without_deadlock():
    db, _ = make_fake_db()
    locks: KeyedAsyncLock[tuple[str, str]] = KeyedAsyncLock()
    now = datetime(2026, 12, 5, 12, 0, 0, tzinfo=UTC)

    leader_a = make_member(user_id=LEADER_ID)
    leader_b = make_member(user_id=USER_2_ID)
    u3 = make_member(user_id=USER_3_ID)
    u4 = make_member(user_id=USER_4_ID)

    pa = await create_server_party(
        ctx=make_party_ctx(db, now=now, locks=locks),
        creator=leader_a,
        data=CreatePartyInput(name="Party A", alias="pa", category="boss"),
    )
    pb = await create_server_party(
        ctx=make_party_ctx(db, now=now, locks=locks),
        creator=leader_b,
        data=CreatePartyInput(name="Party B", alias="pb", category="boss"),
    )
    assert pa.party.id is not None and pb.party.id is not None
    await create_party_member(
        db=db,
        party_id=pa.party.id,
        server_id=str(GUILD_ID),
        user_id=str(USER_3_ID),
        now=now + timedelta(seconds=1),
    )
    await create_party_member(
        db=db,
        party_id=pb.party.id,
        server_id=str(GUILD_ID),
        user_id=str(USER_4_ID),
        now=now + timedelta(seconds=2),
    )

    entered_order: list[tuple[str, str]] = []
    attempted_while_locked = False
    orig_acquire = locks.acquire

    @asynccontextmanager
    async def recording_acquire(key: tuple[str, str]):
        nonlocal attempted_while_locked
        if locks.is_locked(key):
            attempted_while_locked = True
        async with orig_acquire(key):
            entered_order.append(key)
            await asyncio.sleep(0)
            yield

    locks.acquire = recording_acquire  # type: ignore[method-assign]

    res_a_to_b, res_b_to_a = await asyncio.wait_for(
        asyncio.gather(
            move_member_between_parties(
                ctx=make_party_ctx(db, now=now + timedelta(minutes=1), locks=locks),
                actor=leader_b,
                from_party=PartyRef.by_alias("pa"),
                to_party=PartyRef.by_alias("pb"),
                target=u3,
            ),
            move_member_between_parties(
                ctx=make_party_ctx(db, now=now + timedelta(minutes=1), locks=locks),
                actor=leader_a,
                from_party=PartyRef.by_alias("pb"),
                to_party=PartyRef.by_alias("pa"),
                target=u4,
            ),
        ),
        timeout=2.0,
    )

    assert attempted_while_locked is True
    assert res_a_to_b.removed_from_source is True and res_a_to_b.added_to_destination is True
    assert res_b_to_a.removed_from_source is True and res_b_to_a.added_to_destination is True
    expected_first, expected_second = sorted(((str(GUILD_ID), str(pa.party.id)), (str(GUILD_ID), str(pb.party.id))))
    assert entered_order == [expected_first, expected_second, expected_first, expected_second]
    assert len(locks) == 0


async def test_move_alias_rename_race_and_external_deletion_attribution():
    db, col = make_fake_db()
    now = datetime(2026, 12, 5, 12, 0, 0, tzinfo=UTC)

    src_leader = make_member(user_id=LEADER_ID)
    dst_leader = make_member(user_id=USER_2_ID)
    target = make_member(user_id=USER_3_ID)

    src = await create_server_party(
        ctx=make_party_ctx(db, now=now),
        creator=src_leader,
        data=CreatePartyInput(name="Source", alias="src", category="boss"),
    )
    dst = await create_server_party(
        ctx=make_party_ctx(db, now=now),
        creator=dst_leader,
        data=CreatePartyInput(name="Dest", alias="dst", category="boss"),
    )
    assert src.party.id is not None and dst.party.id is not None

    # 1. Alias rename race between the two _resolve_party_id lookups raises PARTY_NOT_FOUND(alias="src").
    lookup_calls = 0

    async def racing_get_party_by_alias(**kwargs):
        nonlocal lookup_calls
        lookup_calls += 1
        found = await get_party_by_alias(**kwargs)
        if lookup_calls == 1:
            # Simulate dst deleted and src renamed to dst before the second lookup.
            col.docs = [doc for doc in col.docs if doc["_id"] != dst.party.id]
            await update_party(
                db=db,
                party_id=src.party.id,
                server_id=str(GUILD_ID),
                alias="dst",
                now=now + timedelta(seconds=1),
            )
        return found

    with (
        patch("services.party.common.get_party_by_alias", side_effect=racing_get_party_by_alias),
        pytest.raises(PartyError) as rename_race_err,
    ):
        await move_member_between_parties(
            ctx=make_party_ctx(db, now=now + timedelta(seconds=2)),
            actor=dst_leader,
            from_party=PartyRef.by_alias("src"),
            to_party=PartyRef.by_alias("dst"),
            target=target,
        )
    assert rename_race_err.value.code is PartyErrorCode.PARTY_NOT_FOUND
    assert rename_race_err.value.context.alias == "src"

    # Reset DB for external-deletion tests.
    db, col = make_fake_db()
    src = await create_server_party(
        ctx=make_party_ctx(db, now=now),
        creator=src_leader,
        data=CreatePartyInput(name="Source", alias="src", category="boss"),
    )
    dst = await create_server_party(
        ctx=make_party_ctx(db, now=now),
        creator=dst_leader,
        data=CreatePartyInput(name="Dest", alias="dst", category="boss"),
    )
    assert src.party.id is not None and dst.party.id is not None

    # 2. External deletion of from_party during move_party_member attributes src (alias or party_id).
    async def delete_src_before_move(**kwargs):
        col.docs = [doc for doc in col.docs if doc["_id"] != src.party.id]
        return await db_move_party_member(**kwargs)

    with (
        patch("services.party.move.move_party_member", side_effect=delete_src_before_move),
        pytest.raises(PartyError) as del_src_alias_err,
    ):
        await move_member_between_parties(
            ctx=make_party_ctx(db, now=now + timedelta(seconds=1)),
            actor=dst_leader,
            from_party=PartyRef.by_alias("src"),
            to_party=PartyRef.by_alias("dst"),
            target=target,
        )
    assert del_src_alias_err.value.code is PartyErrorCode.PARTY_NOT_FOUND
    assert del_src_alias_err.value.context.alias == "src"
    assert del_src_alias_err.value.context.party_id is None

    # Recreate src and test deletion attribution when from_party was passed by ID.
    src_recreated = await create_server_party(
        ctx=make_party_ctx(db, now=now),
        creator=src_leader,
        data=CreatePartyInput(name="Source", alias="src", category="boss"),
    )
    assert src_recreated.party.id is not None

    async def delete_recreated_src_before_move(**kwargs):
        col.docs = [doc for doc in col.docs if doc["_id"] != src_recreated.party.id]
        return await db_move_party_member(**kwargs)

    with (
        patch("services.party.move.move_party_member", side_effect=delete_recreated_src_before_move),
        pytest.raises(PartyError) as del_src_id_err,
    ):
        await move_member_between_parties(
            ctx=make_party_ctx(db, now=now + timedelta(seconds=2)),
            actor=dst_leader,
            from_party=PartyRef.by_id(src_recreated.party.id),
            to_party=PartyRef.by_alias("dst"),
            target=target,
        )
    assert del_src_id_err.value.code is PartyErrorCode.PARTY_NOT_FOUND
    assert del_src_id_err.value.context.alias is None
    assert del_src_id_err.value.context.party_id == str(src_recreated.party.id)

    # 3. External deletion of to_party during move_party_member attributes dst.
    src_final = await create_server_party(
        ctx=make_party_ctx(db, now=now),
        creator=src_leader,
        data=CreatePartyInput(name="Source", alias="src", category="boss"),
    )
    assert src_final.party.id is not None

    async def delete_dst_before_move(**kwargs):
        col.docs = [doc for doc in col.docs if doc["_id"] != dst.party.id]
        return await db_move_party_member(**kwargs)

    with (
        patch("services.party.move.move_party_member", side_effect=delete_dst_before_move),
        pytest.raises(PartyError) as del_dst_err,
    ):
        await move_member_between_parties(
            ctx=make_party_ctx(db, now=now + timedelta(seconds=3)),
            actor=dst_leader,
            from_party=PartyRef.by_alias("src"),
            to_party=PartyRef.by_alias("dst"),
            target=target,
        )
    assert del_dst_err.value.code is PartyErrorCode.PARTY_NOT_FOUND
    assert del_dst_err.value.context.alias == "dst"
    assert await get_party_by_id(db=db, party_id=src_final.party.id, server_id=str(GUILD_ID)) is not None
