import asyncio
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import discord
import pytest

from data.party.constants import PartyKind
from data.party.types import PartyRoleSnapshot
from services.party import queries as party_queries
from services.party import role_sync
from services.party.errors import PartyError, PartyErrorCode
from services.party.members import (
    add_members_to_party,
    demote_leaders_from_party,
    join_server_party,
    leave_server_party,
    prepare_party_join,
    promote_members_to_leaders,
    remove_member_from_party,
    sweep_expired_party_members,
    update_party_self_info,
)
from services.party.mutations import create_server_party, delete_server_party, edit_server_party
from services.party.queries import load_party_info_card, load_party_members_page
from services.party.types import CreatePartyInput, EditPartyInput, JoinPartyInput, PartyRef
from tests.services.party.helpers import (
    GUILD_ID,
    LEADER_ID,
    USER_2_ID,
    USER_3_ID,
    USER_4_ID,
    make_member,
    make_party_ctx,
    make_role_obj,
    patch_party_data_store,
)
from utils.lock import KeyedAsyncLock


async def test_party_role_lifecycle_across_actions_lazy_prune_and_sweep(monkeypatch: pytest.MonkeyPatch):
    divider_role_id = 888000000000000001
    patch_party_data_store(monkeypatch, party_divider_role_id=divider_role_id)

    divider_role = make_role_obj(role_id=divider_role_id, name="--- Parties ---", position=6)
    party_role = make_role_obj(role_id=888000000000000010, name="Party-zak", position=1)
    bot_top = make_role_obj(role_id=888000000000000099, name="GrouchiBot", position=10)

    leader = make_member(user_id=LEADER_ID)
    leader.add_roles = AsyncMock()
    leader.remove_roles = AsyncMock()
    joiner = make_member(user_id=USER_2_ID)
    joiner.add_roles = AsyncMock()
    joiner.remove_roles = AsyncMock()
    added = make_member(user_id=USER_3_ID)
    added.add_roles = AsyncMock()
    added.remove_roles = AsyncMock()
    temp_lazy = make_member(user_id=USER_4_ID)
    temp_lazy.add_roles = AsyncMock()
    temp_lazy.remove_roles = AsyncMock()
    temp_sweep = make_member(user_id=600000000000000001)
    temp_sweep.add_roles = AsyncMock()
    temp_sweep.remove_roles = AsyncMock()

    roles_by_id = {divider_role_id: divider_role}
    members_by_id = {
        LEADER_ID: leader,
        USER_2_ID: joiner,
        USER_3_ID: added,
        USER_4_ID: temp_lazy,
        temp_sweep.id: temp_sweep,
    }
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
    guild.edit_role_positions = AsyncMock()

    # Simulate HTTP-before-gateway race on create_role: party_role is NOT in roles_by_id until after creation.
    guild.create_role = AsyncMock(return_value=party_role)
    t0 = datetime(2026, 12, 5, 10, 0, 0, tzinfo=UTC)

    created = await create_server_party(
        ctx=make_party_ctx(guild=guild, curr_time=t0),
        creator=leader,
        data=CreatePartyInput(name="Zakum Run", alias="zak", category="boss"),
    )
    assert created.party.role_id == party_role.id
    assert created.role_warnings == ()
    guild.edit_role_positions.assert_awaited_once_with(
        positions={party_role: 5},
        reason="Position Party-zak under party divider role",
    )
    leader.add_roles.assert_awaited_once_with(party_role, reason="Created party 'zak'")
    party_id = created.party.id
    assert party_id is not None

    # Cache role in guild for subsequent sync operations.
    roles_by_id[party_role.id] = party_role
    leader.roles = [party_role]

    # Join assigns role; Add assigns role (skipped members don't get re-assigned); Remove & Leave unassign role.
    join_res = await join_server_party(
        ctx=make_party_ctx(guild=guild, curr_time=t0 + timedelta(seconds=1)),
        actor=joiner,
        party=PartyRef.by_id(party_id),
    )
    assert join_res.role_warnings == ()
    joiner.add_roles.assert_awaited_once_with(party_role, reason="Joined party 'zak'")
    joiner.roles = [party_role]

    add_res = await add_members_to_party(
        ctx=make_party_ctx(guild=guild, curr_time=t0 + timedelta(seconds=2)),
        actor=leader,
        party=PartyRef.by_id(party_id),
        targets=[added, joiner],
    )
    assert add_res.added_user_ids == (USER_3_ID,)
    assert add_res.role_warnings == ()
    added.add_roles.assert_awaited_once_with(party_role, reason="Added to party 'zak'")
    added.roles = [party_role]

    # Temporary members expire -> one via lazy prune on load_party_info_card, another via background sweep.
    await join_server_party(
        ctx=make_party_ctx(guild=guild, curr_time=t0 + timedelta(seconds=3)),
        actor=temp_lazy,
        party=PartyRef.by_id(party_id),
        data=JoinPartyInput(membership_type="temporary", raw_duration="5m"),
    )
    temp_lazy.roles = [party_role]
    info_after_expiry = await load_party_info_card(
        ctx=make_party_ctx(guild=guild, curr_time=t0 + timedelta(minutes=6)),
        party=PartyRef.by_id(party_id),
    )
    assert info_after_expiry.summary.role_id == party_role.id
    temp_lazy.remove_roles.assert_awaited_once_with(
        party_role,
        reason="Temporary membership expired in party 'zak'",
    )

    await join_server_party(
        ctx=make_party_ctx(guild=guild, curr_time=t0 + timedelta(minutes=7)),
        actor=temp_sweep,
        party=PartyRef.by_id(party_id),
        data=JoinPartyInput(membership_type="temporary", raw_duration="5m"),
    )
    temp_sweep.roles = [party_role]
    bot = SimpleNamespace(get_guild=MagicMock(side_effect=lambda gid: guild if gid == GUILD_ID else None))
    sweep_res = await sweep_expired_party_members(bot=bot, curr_time=t0 + timedelta(minutes=13))  # type: ignore[arg-type]
    assert sweep_res.members_deleted == 1
    temp_sweep.remove_roles.assert_awaited_once_with(
        party_role,
        reason="Temporary membership expired in party 'zak'",
    )

    # Alias edit renames role; non-alias edit does not call role.edit.
    await edit_server_party(
        ctx=make_party_ctx(guild=guild, curr_time=t0 + timedelta(minutes=14)),
        actor=leader,
        party_id=party_id,
        changes=EditPartyInput(name="Chaos Zakum"),
    )
    party_role.edit.assert_not_awaited()

    edit_alias_res = await edit_server_party(
        ctx=make_party_ctx(guild=guild, curr_time=t0 + timedelta(minutes=15)),
        actor=leader,
        party_id=party_id,
        changes=EditPartyInput(alias="czak"),
    )
    assert edit_alias_res.role_warnings == ()
    party_role.edit.assert_awaited_once_with(name="Party-czak", reason="Party alias updated to 'czak'")
    party_role.name = "Party-czak"

    # Remove & Leave unassign role.
    rem_res = await remove_member_from_party(
        ctx=make_party_ctx(guild=guild, curr_time=t0 + timedelta(minutes=16)),
        actor=leader,
        party=PartyRef.by_id(party_id),
        target=added,
    )
    assert rem_res.role_warnings == ()
    added.remove_roles.assert_awaited_once_with(party_role, reason="Removed from party 'czak'")

    leave_res = await leave_server_party(
        ctx=make_party_ctx(guild=guild, curr_time=t0 + timedelta(minutes=17)),
        actor=joiner,
        party=PartyRef.by_id(party_id),
    )
    assert leave_res.role_warnings == ()
    joiner.remove_roles.assert_awaited_once_with(party_role, reason="Left party 'czak'")

    # Delete deletes the Discord role.
    del_res = await delete_server_party(
        ctx=make_party_ctx(guild=guild, curr_time=t0 + timedelta(minutes=18)),
        actor=leader,
        party=PartyRef.by_id(party_id),
    )
    assert del_res.role_warnings == ()
    party_role.delete.assert_awaited_once_with(reason="Deleted party 'czak'")

    # Missing Manage Roles on create still creates party without role and returns warning.
    no_perm_guild = MagicMock(spec=discord.Guild)
    no_perm_guild.id = GUILD_ID
    no_perm_guild.me = MagicMock(
        spec=discord.Member,
        top_role=bot_top,
        guild_permissions=discord.Permissions(manage_roles=False),
    )
    no_perm_guild.create_role = AsyncMock()
    fallback_res = await create_server_party(
        ctx=make_party_ctx(guild=no_perm_guild, curr_time=t0 + timedelta(minutes=19)),
        creator=leader,
        data=CreatePartyInput(name="Fallback", alias="fbk", category="other"),
    )
    assert fallback_res.party.role_id is None
    assert fallback_res.role_warnings == ("role_create_missing_permissions",)
    no_perm_guild.create_role.assert_not_awaited()

    # Rollback deletes created role if update_party raises during create_server_party.
    rb_role = make_role_obj(role_id=888000000000000020, name="Party-rbk", position=1)
    rb_guild = MagicMock(spec=discord.Guild)
    rb_guild.id = GUILD_ID
    rb_guild.me = MagicMock(
        spec=discord.Member,
        top_role=bot_top,
        guild_permissions=discord.Permissions(manage_roles=True),
    )
    rb_guild.get_role = MagicMock(return_value=None)
    rb_guild.create_role = AsyncMock(return_value=rb_role)
    with (
        patch("services.party.mutations.update_party", new=AsyncMock(side_effect=RuntimeError("db write failed"))),
        pytest.raises(RuntimeError, match="db write failed"),
    ):
        await create_server_party(
            ctx=make_party_ctx(guild=rb_guild, curr_time=t0 + timedelta(minutes=20)),
            creator=LEADER_ID,
            data=CreatePartyInput(name="Rollback", alias="rbk", category="other"),
        )
    rb_role.delete.assert_awaited_once_with(reason="Rollback after failed role_id save for party 'rbk'")


async def test_concurrent_alias_edits_serialize_role_renames_and_converge(monkeypatch: pytest.MonkeyPatch):
    patch_party_data_store(monkeypatch)
    t0 = datetime(2026, 12, 5, 11, 0, 0, tzinfo=UTC)
    locks: KeyedAsyncLock[tuple[int, str]] = KeyedAsyncLock()

    bot_top = make_role_obj(role_id=888000000000000099, name="GrouchiBot", position=10)
    party_role = make_role_obj(role_id=888000000000000011, name="Party-alpha", position=1)
    leader = make_member(user_id=LEADER_ID)
    leader.add_roles = AsyncMock()

    roles_by_id: dict[int, MagicMock] = {}
    guild = MagicMock(spec=discord.Guild)
    guild.id = GUILD_ID
    guild.me = MagicMock(
        spec=discord.Member,
        top_role=bot_top,
        guild_permissions=discord.Permissions(manage_roles=True),
    )
    guild.get_role = MagicMock(side_effect=lambda rid: roles_by_id.get(rid))
    guild.get_member = MagicMock(return_value=leader)
    guild.create_role = AsyncMock(return_value=party_role)

    created = await create_server_party(
        ctx=make_party_ctx(guild=guild, locks=locks, curr_time=t0),
        creator=leader,
        data=CreatePartyInput(name="Alpha Party", alias="alpha", category="boss"),
    )
    party_id = created.party.id
    assert party_id is not None
    roles_by_id[party_role.id] = party_role

    rename_started = asyncio.Event()
    allow_first_rename = asyncio.Event()
    observed_names: list[str] = []

    async def _blocking_role_edit(*, name: str, reason: str | None = None) -> None:
        observed_names.append(name)
        party_role.name = name
        if len(observed_names) == 1:
            rename_started.set()
            await allow_first_rename.wait()

    party_role.edit = AsyncMock(side_effect=_blocking_role_edit)

    edit_b_task = asyncio.create_task(
        edit_server_party(
            ctx=make_party_ctx(guild=guild, locks=locks, curr_time=t0 + timedelta(seconds=1)),
            actor=leader,
            party_id=party_id,
            changes=EditPartyInput(alias="beta"),
        )
    )
    await rename_started.wait()

    # DB lock is released while Discord rename is in flight, so edit -> gamma commits immediately
    # and waits on role-meta lock instead of completing out of order.
    assert locks.is_locked((GUILD_ID, f"role-meta:{party_id}"))
    assert not locks.is_locked((GUILD_ID, str(party_id)))

    edit_c_task = asyncio.create_task(
        edit_server_party(
            ctx=make_party_ctx(guild=guild, locks=locks, curr_time=t0 + timedelta(seconds=2)),
            actor=leader,
            party_id=party_id,
            changes=EditPartyInput(alias="gamma"),
        )
    )
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert party_role.edit.await_count == 1
    assert not edit_c_task.done()

    allow_first_rename.set()
    await asyncio.gather(edit_b_task, edit_c_task)
    assert party_role.name == "Party-gamma"
    assert observed_names[-1] == "Party-gamma"


async def test_concurrent_join_leave_and_prune_reconcile_membership_with_db(monkeypatch: pytest.MonkeyPatch):
    patch_party_data_store(monkeypatch)
    t0 = datetime(2026, 12, 5, 12, 0, 0, tzinfo=UTC)
    locks: KeyedAsyncLock[tuple[int, str]] = KeyedAsyncLock()

    bot_top = make_role_obj(role_id=888000000000000099, name="GrouchiBot", position=10)
    party_role = make_role_obj(role_id=888000000000000012, name="Party-zak", position=1)
    leader = make_member(user_id=LEADER_ID)
    leader.add_roles = AsyncMock()
    actor = make_member(user_id=USER_2_ID)
    actor.add_roles = AsyncMock()
    actor.remove_roles = AsyncMock()

    roles_by_id: dict[int, MagicMock] = {}
    members_by_id = {LEADER_ID: leader, USER_2_ID: actor}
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
    guild.create_role = AsyncMock(return_value=party_role)

    created = await create_server_party(
        ctx=make_party_ctx(guild=guild, locks=locks, curr_time=t0),
        creator=leader,
        data=CreatePartyInput(name="Zakum Run", alias="zak", category="boss"),
    )
    party_id = created.party.id
    assert party_id is not None
    roles_by_id[party_role.id] = party_role

    # Case 1: Leave commits & finishes before paused Join enters its role-member sync -> Join skips add_roles.
    join_paused = asyncio.Event()
    allow_join_role_sync = asyncio.Event()
    original_sync = role_sync.sync_party_role_for_users

    async def _pause_first_expected_add(**kwargs):
        spec = kwargs["spec"]
        if spec.expected_member is True and USER_2_ID in spec.user_ids:
            join_paused.set()
            await allow_join_role_sync.wait()
        return await original_sync(**kwargs)

    with patch("services.party.members.sync_party_role_for_users", side_effect=_pause_first_expected_add):
        join_task = asyncio.create_task(
            join_server_party(
                ctx=make_party_ctx(guild=guild, locks=locks, curr_time=t0 + timedelta(seconds=1)),
                actor=actor,
                party=PartyRef.by_id(party_id),
            )
        )
        await join_paused.wait()

        leave_res = await leave_server_party(
            ctx=make_party_ctx(guild=guild, locks=locks, curr_time=t0 + timedelta(seconds=2)),
            actor=actor,
            party=PartyRef.by_id(party_id),
        )
        assert leave_res.role_warnings == ()

        allow_join_role_sync.set()
        await join_task

    actor.add_roles.assert_not_awaited()
    actor.remove_roles.assert_awaited_once_with(party_role, reason="Left party 'zak'")

    # Case 2: Join holds role-member lock inside add_roles; concurrent Leave commits DB and removes role after
    # Join finishes, using force=True even though actor.roles still appears empty.
    actor.add_roles.reset_mock()
    actor.remove_roles.reset_mock()
    actor.roles = []

    add_started = asyncio.Event()
    allow_add_finish = asyncio.Event()

    async def _slow_add_roles(*_args, **_kwargs) -> None:
        add_started.set()
        await allow_add_finish.wait()

    actor.add_roles = AsyncMock(side_effect=_slow_add_roles)
    join2_task = asyncio.create_task(
        join_server_party(
            ctx=make_party_ctx(guild=guild, locks=locks, curr_time=t0 + timedelta(seconds=3)),
            actor=actor,
            party=PartyRef.by_id(party_id),
        )
    )
    await add_started.wait()
    assert not locks.is_locked((GUILD_ID, str(party_id)))

    leave2_task = asyncio.create_task(
        leave_server_party(
            ctx=make_party_ctx(guild=guild, locks=locks, curr_time=t0 + timedelta(seconds=4)),
            actor=actor,
            party=PartyRef.by_id(party_id),
        )
    )
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert not leave2_task.done()

    allow_add_finish.set()
    await asyncio.gather(join2_task, leave2_task)
    actor.remove_roles.assert_awaited_once_with(party_role, reason="Left party 'zak'")

    # Case 3: Concurrent expired prune & rejoin -> if user rejoined in DB before cleanup sync runs, skip remove_roles.
    actor.add_roles = AsyncMock()
    actor.remove_roles = AsyncMock()
    await join_server_party(
        ctx=make_party_ctx(guild=guild, locks=locks, curr_time=t0 + timedelta(seconds=5)),
        actor=actor,
        party=PartyRef.by_id(party_id),
        data=JoinPartyInput(membership_type="temporary", raw_duration="5m"),
    )

    rejoin_done = False
    original_unassign = party_queries.unassign_expired_entries_reconciled

    async def _rejoin_after_prune(**kwargs):
        nonlocal rejoin_done
        if not rejoin_done:
            rejoin_done = True
            await join_server_party(
                ctx=make_party_ctx(guild=guild, locks=locks, curr_time=t0 + timedelta(minutes=7)),
                actor=actor,
                party=PartyRef.by_id(party_id),
            )
        return await original_unassign(**kwargs)

    with patch("services.party.queries.unassign_expired_entries_reconciled", side_effect=_rejoin_after_prune):
        info_after_rejoin = await load_party_info_card(
            ctx=make_party_ctx(guild=guild, locks=locks, curr_time=t0 + timedelta(minutes=6)),
            party=PartyRef.by_id(party_id),
        )
    assert info_after_rejoin.role_warnings == ()
    actor.remove_roles.assert_not_awaited()


async def test_lazy_prune_expired_role_warnings_propagate_and_log(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
):
    patch_party_data_store(monkeypatch)
    t0 = datetime(2026, 12, 5, 13, 0, 0, tzinfo=UTC)

    bot_top = make_role_obj(role_id=888000000000000099, name="GrouchiBot", position=10)
    party_role = make_role_obj(role_id=888000000000000013, name="Party-exp", position=1)
    leader = make_member(user_id=LEADER_ID)
    leader.add_roles = AsyncMock()
    temp_user = make_member(user_id=USER_2_ID)
    temp_user.add_roles = AsyncMock()
    temp_user.remove_roles = AsyncMock(
        side_effect=discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "missing")  # type: ignore[arg-type]
    )
    joiner = make_member(user_id=USER_3_ID)
    joiner.add_roles = AsyncMock()

    roles_by_id: dict[int, MagicMock] = {}
    members_by_id = {LEADER_ID: leader, USER_2_ID: temp_user, USER_3_ID: joiner}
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
    guild.create_role = AsyncMock(return_value=party_role)

    created = await create_server_party(
        ctx=make_party_ctx(guild=guild, curr_time=t0),
        creator=leader,
        data=CreatePartyInput(name="Expiry Warnings", alias="exp", category="boss"),
    )
    party_id = created.party.id
    assert party_id is not None
    roles_by_id[party_role.id] = party_role

    async def _seed_temp(offset_min: int) -> datetime:
        start = t0 + timedelta(minutes=offset_min)
        await join_server_party(
            ctx=make_party_ctx(guild=guild, curr_time=start),
            actor=temp_user,
            party=PartyRef.by_id(party_id),
            data=JoinPartyInput(membership_type="temporary", raw_duration="5m"),
        )
        return start + timedelta(minutes=6)

    # 1. load_party_info_card & load_party_members_page propagate expired warnings.
    expired_at_1 = await _seed_temp(0)
    info_data = await load_party_info_card(
        ctx=make_party_ctx(guild=guild, curr_time=expired_at_1),
        party=PartyRef.by_id(party_id),
    )
    assert info_data.role_warnings == ("expired_role_unassign_missing_permissions",)

    expired_at_2 = await _seed_temp(10)
    members_data = await load_party_members_page(
        ctx=make_party_ctx(guild=guild, curr_time=expired_at_2),
        party=PartyRef.by_id(party_id),
    )
    assert members_data.role_warnings == ("expired_role_unassign_missing_permissions",)

    # 2. prepare_party_join logs expired warning on pre-modal lookup without aborting.
    expired_at_3 = await _seed_temp(20)
    with caplog.at_level(logging.WARNING, logger="services.party.common"):
        prep = await prepare_party_join(
            ctx=make_party_ctx(guild=guild, curr_time=expired_at_3),
            actor=joiner,
            party=PartyRef.by_id(party_id),
        )
    assert prep.party.id == party_id
    assert any("expired_role_unassign_missing_permissions" in rec.message for rec in caplog.records)

    # 3. join_server_party, update_party_self_info, promote_members_to_leaders, demote_leaders_from_party propagate.
    expired_at_4 = await _seed_temp(30)
    await add_members_to_party(
        ctx=make_party_ctx(guild=guild, curr_time=t0 + timedelta(minutes=31)),
        actor=leader,
        party=PartyRef.by_id(party_id),
        targets=[joiner],
    )
    promote_res = await promote_members_to_leaders(
        ctx=make_party_ctx(guild=guild, curr_time=expired_at_4),
        actor=leader,
        party=PartyRef.by_id(party_id),
        targets=[joiner],
    )
    assert promote_res.role_warnings == ("expired_role_unassign_missing_permissions",)

    expired_at_5 = await _seed_temp(40)
    demote_res = await demote_leaders_from_party(
        ctx=make_party_ctx(guild=guild, curr_time=expired_at_5),
        actor=leader,
        party=PartyRef.by_id(party_id),
        targets=[joiner],
    )
    assert demote_res.role_warnings == ("expired_role_unassign_missing_permissions",)

    expired_at_6 = await _seed_temp(50)
    self_res = await update_party_self_info(
        ctx=make_party_ctx(guild=guild, curr_time=expired_at_6),
        actor=USER_3_ID,
        party_id=party_id,
        bio="NL",
    )
    assert self_res.role_warnings == ("expired_role_unassign_missing_permissions",)

    expired_at_7 = await _seed_temp(60)
    other = make_member(user_id=USER_4_ID)
    other.add_roles = AsyncMock()
    members_by_id[USER_4_ID] = other
    join_res = await join_server_party(
        ctx=make_party_ctx(guild=guild, curr_time=expired_at_7),
        actor=other,
        party=PartyRef.by_id(party_id),
    )
    assert join_res.role_warnings == ("expired_role_unassign_missing_permissions",)

    # 4. Failing locked mutation still cleans up & logs expired role warning.
    caplog.clear()
    expired_at_8 = await _seed_temp(70)
    with (
        caplog.at_level(logging.WARNING, logger="services.party.common"),
        pytest.raises(PartyError) as err_exc,
    ):
        await join_server_party(
            ctx=make_party_ctx(guild=guild, curr_time=expired_at_8),
            actor=other,
            party=PartyRef.by_id(party_id),
        )
    assert err_exc.value.code is PartyErrorCode.ALREADY_MEMBER
    assert any("Failed to unassign expired party role" in rec.message for rec in caplog.records)

    # 5. Background sweep logs warnings when role unassign fails.
    caplog.clear()
    expired_at_9 = await _seed_temp(80)
    bot = SimpleNamespace(get_guild=MagicMock(return_value=guild))
    with caplog.at_level(logging.WARNING, logger="services.party.members"):
        sweep_res = await sweep_expired_party_members(bot=bot, curr_time=expired_at_9)  # type: ignore[arg-type]
    assert sweep_res.members_deleted == 1
    assert any("expired_role_unassign_missing_permissions" in rec.message for rec in caplog.records)


async def test_party_roles_stay_attached_to_membership_across_non_member_leadership(
    monkeypatch: pytest.MonkeyPatch,
):
    patch_party_data_store(monkeypatch)
    t0 = datetime(2026, 12, 5, 14, 0, 0, tzinfo=UTC)

    bot_top = make_role_obj(role_id=888000000000000099, name="GrouchiBot", position=10)
    party_role = make_role_obj(role_id=888000000000000014, name="Party-ldr", position=1)
    leader = make_member(user_id=LEADER_ID)
    leader.add_roles = AsyncMock()
    leader.remove_roles = AsyncMock()
    non_member = make_member(user_id=USER_2_ID)
    non_member.add_roles = AsyncMock()
    non_member.remove_roles = AsyncMock()
    temp_leader = make_member(user_id=USER_3_ID)
    temp_leader.add_roles = AsyncMock()
    temp_leader.remove_roles = AsyncMock()

    roles_by_id = {party_role.id: party_role}
    members_by_id = {LEADER_ID: leader, USER_2_ID: non_member, USER_3_ID: temp_leader}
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
    guild.create_role = AsyncMock(return_value=party_role)

    created = await create_server_party(
        ctx=make_party_ctx(guild=guild, curr_time=t0),
        creator=leader,
        data=CreatePartyInput(name="Leader Role Test", alias="ldr", category="boss"),
    )
    party_id = created.party.id
    assert party_id is not None
    leader.roles = [party_role]

    # Promoting a non-member does NOT assign the party role.
    prom_non_member = await promote_members_to_leaders(
        ctx=make_party_ctx(guild=guild, curr_time=t0 + timedelta(seconds=1)),
        actor=leader,
        party=PartyRef.by_id(party_id),
        targets=[non_member],
    )
    assert USER_2_ID in prom_non_member.party.leader_ids
    non_member.add_roles.assert_not_awaited()

    # Non-member leader joining DOES assign the party role; leaving unassigns while keeping leadership.
    await join_server_party(
        ctx=make_party_ctx(guild=guild, curr_time=t0 + timedelta(seconds=2)),
        actor=non_member,
        party=PartyRef.by_id(party_id),
    )
    non_member.add_roles.assert_awaited_once_with(party_role, reason="Joined party 'ldr'")
    non_member.roles = [party_role]

    leave_res = await leave_server_party(
        ctx=make_party_ctx(guild=guild, curr_time=t0 + timedelta(seconds=3)),
        actor=non_member,
        party=PartyRef.by_id(party_id),
    )
    non_member.remove_roles.assert_awaited_once_with(party_role, reason="Left party 'ldr'")
    assert USER_2_ID in leave_res.party.leader_ids

    # Re-joining assigns the role again; being kicked unassigns the role while keeping leadership.
    non_member.add_roles.reset_mock()
    non_member.remove_roles.reset_mock()
    non_member.roles = []
    await join_server_party(
        ctx=make_party_ctx(guild=guild, curr_time=t0 + timedelta(seconds=4)),
        actor=non_member,
        party=PartyRef.by_id(party_id),
    )
    non_member.add_roles.assert_awaited_once_with(party_role, reason="Joined party 'ldr'")
    non_member.roles = [party_role]

    kick_res = await remove_member_from_party(
        ctx=make_party_ctx(guild=guild, curr_time=t0 + timedelta(seconds=5)),
        actor=leader,
        party=PartyRef.by_id(party_id),
        target=non_member,
    )
    non_member.remove_roles.assert_awaited_once_with(party_role, reason="Removed from party 'ldr'")
    assert USER_2_ID in kick_res.party.leader_ids

    # Temporary member promoted to leader loses role on expiration while keeping leadership.
    await join_server_party(
        ctx=make_party_ctx(guild=guild, curr_time=t0 + timedelta(seconds=6)),
        actor=temp_leader,
        party=PartyRef.by_id(party_id),
        data=JoinPartyInput(membership_type="temporary", raw_duration="5m"),
    )
    temp_leader.roles = [party_role]
    await promote_members_to_leaders(
        ctx=make_party_ctx(guild=guild, curr_time=t0 + timedelta(seconds=7)),
        actor=leader,
        party=PartyRef.by_id(party_id),
        targets=[temp_leader],
    )
    bot = SimpleNamespace(get_guild=MagicMock(return_value=guild))
    sweep_res = await sweep_expired_party_members(bot=bot, curr_time=t0 + timedelta(minutes=6))  # type: ignore[arg-type]
    assert sweep_res.members_deleted == 1
    temp_leader.remove_roles.assert_awaited_once_with(
        party_role,
        reason="Temporary membership expired in party 'ldr'",
    )
    info = await load_party_info_card(
        ctx=make_party_ctx(guild=guild, curr_time=t0 + timedelta(minutes=6)),
        party=PartyRef.by_id(party_id),
    )
    assert USER_3_ID in info.summary.leader_ids


async def test_sync_party_role_rename_and_delete_support_rotation_defaults_and_overrides():
    t0 = datetime(2026, 12, 5, 15, 0, 0, tzinfo=UTC)
    rotation_id = uuid4()
    bot_top = make_role_obj(role_id=888000000000000099, name="GrouchiBot", position=10)
    rotation_role = make_role_obj(role_id=888000000000000030, name="Rotation-old", position=2)
    rotation_role.mentionable = True

    guild = MagicMock(spec=discord.Guild)
    guild.id = GUILD_ID
    guild.me = MagicMock(
        spec=discord.Member,
        top_role=bot_top,
        guild_permissions=discord.Permissions(manage_roles=True),
    )
    guild.get_role = MagicMock(side_effect=lambda rid: rotation_role if rid == rotation_role.id else None)

    ctx = make_party_ctx(guild=guild, locks=KeyedAsyncLock(), curr_time=t0)
    rotation_snapshot = PartyRoleSnapshot(
        alias="chaos",
        role_id=rotation_role.id,
        party_kind=PartyKind.ROTATION,
    )

    with patch("services.party.role_sync.get_party_role_snapshot", new=AsyncMock(return_value=rotation_snapshot)):
        warnings = await role_sync.sync_party_role_rename(ctx=ctx, party_id=rotation_id)
    assert warnings == ()
    rotation_role.edit.assert_awaited_once_with(
        name="Rotation-chaos",
        mentionable=False,
        reason="Rotation alias updated to 'chaos'",
    )

    # No-op when name and mentionable already match rotation defaults
    rotation_role.edit.reset_mock()
    rotation_role.name = "Rotation-chaos"
    rotation_role.mentionable = False
    with patch("services.party.role_sync.get_party_role_snapshot", new=AsyncMock(return_value=rotation_snapshot)):
        warnings = await role_sync.sync_party_role_rename(ctx=ctx, party_id=rotation_id)
    assert warnings == ()
    rotation_role.edit.assert_not_awaited()

    # Explicit overrides take precedence over snapshot defaults
    with patch("services.party.role_sync.get_party_role_snapshot", new=AsyncMock(return_value=rotation_snapshot)):
        warnings = await role_sync.sync_party_role_rename(
            ctx=ctx,
            party_id=rotation_id,
            role_prefix="Custom-",
            mentionable=True,
            reason="Custom rename reason",
        )
    assert warnings == ()
    rotation_role.edit.assert_awaited_once_with(
        name="Custom-chaos",
        mentionable=True,
        reason="Custom rename reason",
    )

    # sync_party_role_delete forwards custom reason
    delete_warnings = await role_sync.sync_party_role_delete(
        ctx=ctx,
        party_id=rotation_id,
        role_id=rotation_role.id,
        alias="chaos",
        reason="Deleted rotation 'chaos'",
    )
    assert delete_warnings == ()
    rotation_role.delete.assert_awaited_once_with(reason="Deleted rotation 'chaos'")
