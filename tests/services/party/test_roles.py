from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import discord

from data.party.constants import PartyKind
from data.party.types import ExpiredPartyMembers
from services.party.roles import (
    PARTY_ROLE_NAME_PREFIX,
    ROTATION_ROLE_NAME_PREFIX,
    assign_party_role_to_members,
    create_party_role,
    delete_party_role,
    format_party_role_name,
    rename_party_role,
    role_prefix_for_party_kind,
    unassign_expired_party_roles,
    unassign_expired_party_roles_for_bot,
    unassign_party_role_from_members,
)


def _http_exception(status: int = 500) -> discord.HTTPException:
    return discord.HTTPException(SimpleNamespace(status=status, reason="err"), "http error")  # type: ignore[arg-type]


def _forbidden() -> discord.Forbidden:
    return discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "missing perms")  # type: ignore[arg-type]


def _not_found(code: int = 0) -> discord.NotFound:
    return discord.NotFound(
        SimpleNamespace(status=404, reason="Not Found"),  # type: ignore[arg-type]
        {"code": code, "message": "missing"},
    )


def _make_role(
    *,
    role_id: int,
    name: str = "Role",
    position: int = 1,
    is_default: bool = False,
    mentionable: bool = True,
) -> MagicMock:
    role = MagicMock(spec=discord.Role)
    role.id = role_id
    role.name = name
    role.position = position
    role.mentionable = mentionable
    role.is_default = MagicMock(return_value=is_default)
    role.__ge__ = lambda self, other: self.position >= other.position
    role.edit = AsyncMock()
    role.delete = AsyncMock()
    return role


def _make_member(*, user_id: int, role_ids: list[int] | None = None) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.roles = [_make_role(role_id=rid) for rid in (role_ids or [])]
    member.add_roles = AsyncMock()
    member.remove_roles = AsyncMock()
    return member


def _make_guild(
    *,
    guild_id: int = 111,
    manage_roles: bool = True,
    bot_top_position: int = 10,
    roles: list[MagicMock] | None = None,
    members: list[MagicMock] | None = None,
) -> MagicMock:
    guild = MagicMock(spec=discord.Guild)
    guild.id = guild_id
    role_map = {r.id: r for r in (roles or [])}
    member_map = {m.id: m for m in (members or [])}
    bot_top = _make_role(role_id=9999, name="GrouchiBot", position=bot_top_position)
    bot_member = MagicMock(spec=discord.Member)
    bot_member.top_role = bot_top
    bot_member.guild_permissions = discord.Permissions(manage_roles=manage_roles)
    guild.me = bot_member
    guild.get_role = MagicMock(side_effect=lambda rid: role_map.get(rid))
    guild.fetch_role = AsyncMock(side_effect=_not_found())
    guild.get_member = MagicMock(side_effect=lambda uid: member_map.get(uid))
    guild.fetch_member = AsyncMock(side_effect=_not_found())
    guild.edit_role_positions = AsyncMock()
    created_role = _make_role(role_id=888001, name="Party-zak", position=1)
    guild.create_role = AsyncMock(return_value=created_role)
    return guild


async def test_create_party_role_defaults_permissions_errors_and_divider_positioning():
    assert format_party_role_name(alias="zak") == "Party-zak"

    # Missing Manage Roles pre-check
    no_perm_guild = _make_guild(manage_roles=False)
    res_no_perm = await create_party_role(guild=no_perm_guild, alias="zak")
    assert res_no_perm.role_id is None
    assert res_no_perm.warnings == ("role_create_missing_permissions",)
    no_perm_guild.create_role.assert_not_awaited()

    # Forbidden / HTTPException on create_role
    forb_guild = _make_guild()
    forb_guild.create_role = AsyncMock(side_effect=_forbidden())
    assert (await create_party_role(guild=forb_guild, alias="zak")).warnings == ("role_create_missing_permissions",)

    http_guild = _make_guild()
    http_guild.create_role = AsyncMock(side_effect=_http_exception())
    assert (await create_party_role(guild=http_guild, alias="zak")).warnings == ("role_create_failed",)

    # Divider role at pos 6 -> positioned at 5 via guild.edit_role_positions
    divider = _make_role(role_id=500, name="--- Parties ---", position=6)
    guild = _make_guild(bot_top_position=10, roles=[divider])
    created = await create_party_role(guild=guild, alias="zak", divider_role_id=500)
    assert created.role_id == 888001
    assert created.warnings == ()
    guild.create_role.assert_awaited_once_with(
        name="Party-zak",
        permissions=discord.Permissions.none(),
        colour=discord.Colour.default(),
        hoist=False,
        mentionable=True,
        reason="Created party 'zak'",
    )
    created_role_obj = guild.create_role.return_value
    guild.edit_role_positions.assert_awaited_once_with(
        positions={created_role_obj: 5},
        reason="Position Party-zak under party divider role",
    )

    # Divider at pos 2 or 1 -> target_position == 1, no edit_role_positions needed
    low_divider = _make_role(role_id=501, name="Bottom", position=2)
    low_guild = _make_guild(bot_top_position=10, roles=[low_divider])
    low_res = await create_party_role(guild=low_guild, alias="zak", divider_role_id=501)
    assert low_res.role_id == 888001
    assert low_res.warnings == ()
    low_guild.edit_role_positions.assert_not_awaited()

    # Missing divider role -> role still created with warning
    missing_div_guild = _make_guild()
    missing_div_res = await create_party_role(guild=missing_div_guild, alias="zak", divider_role_id=999)
    assert missing_div_res.role_id == 888001
    assert missing_div_res.warnings == ("divider_role_missing",)

    # Divider above bot's top role -> role still created with warning
    high_div = _make_role(role_id=502, name="High", position=15)
    high_guild = _make_guild(bot_top_position=10, roles=[high_div])
    high_res = await create_party_role(guild=high_guild, alias="zak", divider_role_id=502)
    assert high_res.role_id == 888001
    assert high_res.warnings == ("divider_role_above_bot",)

    # edit_role_positions failure -> role still created with warning
    pos_fail_guild = _make_guild(bot_top_position=10, roles=[divider])
    pos_fail_guild.edit_role_positions = AsyncMock(side_effect=_http_exception())
    pos_fail_res = await create_party_role(guild=pos_fail_guild, alias="zak", divider_role_id=500)
    assert pos_fail_res.role_id == 888001
    assert pos_fail_res.warnings == ("role_position_failed",)


async def test_rename_and_delete_party_role_handle_noop_hierarchy_missing_and_errors():
    role = _make_role(role_id=700, name="Party-zak", position=3)
    high_role = _make_role(role_id=701, name="Party-high", position=12)
    guild = _make_guild(bot_top_position=10, roles=[role, high_role])

    # Rename no-ops & successes
    assert await rename_party_role(guild=guild, role_id=None, new_alias="chaos") == ()
    assert await rename_party_role(guild=guild, role_id=700, new_alias="zak") == ()
    role.edit.assert_not_awaited()
    assert await rename_party_role(guild=guild, role_id=700, new_alias="chaos") == ()
    role.edit.assert_awaited_once_with(name="Party-chaos", reason="Party alias updated to 'chaos'")

    # Rename missing, above bot, Forbidden, NotFound, HTTPException
    assert await rename_party_role(guild=guild, role_id=999, new_alias="chaos") == ("role_missing",)
    assert await rename_party_role(guild=guild, role_id=701, new_alias="chaos") == ("role_rename_missing_permissions",)

    role.edit = AsyncMock(side_effect=_forbidden())
    assert await rename_party_role(guild=guild, role_id=700, new_alias="c1") == ("role_rename_missing_permissions",)
    role.edit = AsyncMock(side_effect=_not_found())
    assert await rename_party_role(guild=guild, role_id=700, new_alias="c1") == ("role_missing",)
    role.edit = AsyncMock(side_effect=_http_exception())
    assert await rename_party_role(guild=guild, role_id=700, new_alias="c1") == ("role_rename_failed",)

    # Delete no-ops, success, already deleted (NotFound), above bot, Forbidden, HTTPException
    assert await delete_party_role(guild=guild, role_id=None) == ()
    assert await delete_party_role(guild=guild, role_id=999) == ()
    assert await delete_party_role(guild=guild, role_id=701) == ("role_delete_missing_permissions",)

    assert await delete_party_role(guild=guild, role_id=700) == ()
    role.delete.assert_awaited_once_with(reason="Party deleted")

    role.delete = AsyncMock(side_effect=_not_found())
    assert await delete_party_role(guild=guild, role_id=700) == ()
    role.delete = AsyncMock(side_effect=_forbidden())
    assert await delete_party_role(guild=guild, role_id=700) == ("role_delete_missing_permissions",)
    role.delete = AsyncMock(side_effect=_http_exception())
    assert await delete_party_role(guild=guild, role_id=700) == ("role_delete_failed",)


async def test_assign_and_unassign_party_role_member_resolution_and_errors():
    role = _make_role(role_id=700, name="Party-zak", position=3)
    cached_without_role = _make_member(user_id=101, role_ids=[])
    cached_with_role = _make_member(user_id=102, role_ids=[700])
    fetched_member = _make_member(user_id=103, role_ids=[])
    explicit_member = _make_member(user_id=104, role_ids=[])

    guild = _make_guild(
        bot_top_position=10,
        roles=[role],
        members=[cached_without_role, cached_with_role],
    )
    guild.fetch_member = AsyncMock(
        side_effect=lambda uid: fetched_member if uid == 103 else (_ for _ in ()).throw(_not_found())
    )

    # Assign: skips already-holding 102, ignores departed 999, assigns 104 (passed), 101 (cached), 103 (fetched)
    assign_warnings = await assign_party_role_to_members(
        guild=guild,
        role_id=700,
        user_ids=[104, 101, 102, 103, 999, 101],
        members_by_id={104: explicit_member},
    )
    assert assign_warnings == ()
    explicit_member.add_roles.assert_awaited_once_with(role, reason="Joined or added to party")
    cached_without_role.add_roles.assert_awaited_once_with(role, reason="Joined or added to party")
    fetched_member.add_roles.assert_awaited_once_with(role, reason="Joined or added to party")
    cached_with_role.add_roles.assert_not_awaited()

    # Assign missing role / missing perms / Forbidden
    assert await assign_party_role_to_members(guild=guild, role_id=404, user_ids=[101]) == ("role_missing",)
    no_perm_guild = _make_guild(manage_roles=False, roles=[role], members=[cached_without_role])
    assert await assign_party_role_to_members(guild=no_perm_guild, role_id=700, user_ids=[101]) == (
        "role_assign_missing_permissions",
    )
    cached_without_role.add_roles = AsyncMock(side_effect=_forbidden())
    assert await assign_party_role_to_members(guild=guild, role_id=700, user_ids=[101]) == (
        "role_assign_missing_permissions",
    )

    # Unassign: skips members without role (101), removes from 102, ignores missing role / departed user
    fetched_with_role = _make_member(user_id=105, role_ids=[700])
    guild.fetch_member = AsyncMock(
        side_effect=lambda uid: fetched_with_role if uid == 105 else (_ for _ in ()).throw(_not_found())
    )
    unassign_warnings = await unassign_party_role_from_members(
        guild=guild,
        role_id=700,
        user_ids=[101, 102, 105, 999],
    )
    assert unassign_warnings == ()
    cached_without_role.remove_roles.assert_not_awaited()
    cached_with_role.remove_roles.assert_awaited_once_with(role, reason="Left or removed from party")
    fetched_with_role.remove_roles.assert_awaited_once_with(role, reason="Left or removed from party")

    # Missing role on unassign is a silent no-op
    assert await unassign_party_role_from_members(guild=guild, role_id=404, user_ids=[102]) == ()

    # HTTPException on unassign returns failure warning
    cached_with_role.remove_roles = AsyncMock(side_effect=_http_exception())
    assert await unassign_party_role_from_members(guild=guild, role_id=700, user_ids=[102]) == ("role_unassign_failed",)


async def test_unassign_expired_party_roles_for_guild_and_bot():
    role = _make_role(role_id=700, name="Party-zak", position=3)
    expired_member = _make_member(user_id=200, role_ids=[700])
    guild = _make_guild(guild_id=111, bot_top_position=10, roles=[role], members=[expired_member])
    bot = MagicMock(spec=discord.Client)
    bot.get_guild = MagicMock(side_effect=lambda gid: guild if gid == 111 else None)

    entries = [
        ExpiredPartyMembers(server_id=111, party_id=uuid4(), alias="zak", role_id=None, user_ids=(200,)),
        ExpiredPartyMembers(server_id=111, party_id=uuid4(), alias="zak", role_id=700, user_ids=(200,)),
        ExpiredPartyMembers(server_id=999, party_id=uuid4(), alias="other", role_id=700, user_ids=(300,)),
    ]
    await unassign_expired_party_roles_for_bot(bot=bot, expired_entries=entries)
    expired_member.remove_roles.assert_awaited_once_with(
        role,
        reason="Temporary membership expired in party 'zak'",
    )

    # Unexpected errors in direct guild helper are logged and swallowed
    bad_guild = _make_guild(guild_id=111, roles=[role])
    bad_guild.get_role = MagicMock(side_effect=RuntimeError("unexpected"))
    await unassign_expired_party_roles(guild=bad_guild, expired_entries=entries)


async def test_role_sync_handles_uncached_created_role_and_mid_batch_not_found():
    divider = _make_role(role_id=500, name="--- Parties ---", position=5)
    # Guild cache does NOT immediately return the newly created role yet (HTTP-before-gateway race).
    guild = _make_guild(bot_top_position=10, roles=[divider])
    created = await create_party_role(guild=guild, alias="race", divider_role_id=500)
    created_role = guild.create_role.return_value
    assert created.role is created_role
    assert created.role_id == created_role.id

    member_departed = _make_member(user_id=201, role_ids=[])
    member_present = _make_member(user_id=202, role_ids=[])
    member_departed.add_roles = AsyncMock(side_effect=_not_found(code=10007))
    warnings = await assign_party_role_to_members(
        guild=guild,
        role_id=created.role_id,
        role=created.role,
        user_ids=[201, 202],
        members_by_id={201: member_departed, 202: member_present},
    )
    assert warnings == ()
    member_present.add_roles.assert_awaited_once_with(created.role, reason="Joined or added to party")

    # Deleting with explicit role object works even before guild cache is updated.
    assert await delete_party_role(guild=guild, role_id=created.role_id, role=created.role) == ()
    created_role.delete.assert_awaited_once_with(reason="Party deleted")

    # Unknown Role (code=10011) or evicted cached role aborts batch with role_missing.
    role = _make_role(role_id=700, name="Party-zak", position=3)
    m_missing_role = _make_member(user_id=203, role_ids=[])
    m_missing_role.add_roles = AsyncMock(side_effect=_not_found(code=10011))
    cached_guild = _make_guild(bot_top_position=10, roles=[role], members=[m_missing_role])
    assert await assign_party_role_to_members(
        guild=cached_guild,
        role_id=700,
        user_ids=[203],
    ) == ("role_missing",)

    evicted_member = _make_member(user_id=204, role_ids=[])
    evicted_member.add_roles = AsyncMock(side_effect=_not_found(code=0))
    evicted_guild = _make_guild(bot_top_position=10, roles=[role])
    evicted_guild.get_role = MagicMock(side_effect=[role, None])
    assert await assign_party_role_to_members(
        guild=evicted_guild,
        role_id=700,
        user_ids=[204],
        members_by_id={204: evicted_member},
    ) == ("role_missing",)


async def test_force_role_sync_and_expired_role_warning_propagation(caplog):
    import logging

    role = _make_role(role_id=700, name="Party-zak", position=3)
    # Cached member.roles appears out of date (has role when expecting add, missing role when expecting remove).
    member_cached_has_role = _make_member(user_id=101, role_ids=[700])
    member_cached_no_role = _make_member(user_id=102, role_ids=[])
    guild = _make_guild(
        guild_id=111,
        bot_top_position=10,
        roles=[role],
        members=[member_cached_has_role, member_cached_no_role],
    )

    assert (
        await assign_party_role_to_members(
            guild=guild,
            role_id=700,
            user_ids=[101],
            force=True,
        )
        == ()
    )
    member_cached_has_role.add_roles.assert_awaited_once_with(role, reason="Joined or added to party")

    assert (
        await unassign_party_role_from_members(
            guild=guild,
            role_id=700,
            user_ids=[102],
            force=True,
        )
        == ()
    )
    member_cached_no_role.remove_roles.assert_awaited_once_with(role, reason="Left or removed from party")

    # unassign_expired_party_roles returns dedicated warning codes and best-effort catches unexpected exceptions.
    entries = [ExpiredPartyMembers(server_id=111, party_id=uuid4(), alias="zak", role_id=700, user_ids=(101,))]
    no_perm_guild = _make_guild(guild_id=111, manage_roles=False, roles=[role], members=[member_cached_has_role])
    assert await unassign_expired_party_roles(guild=no_perm_guild, expired_entries=entries) == (
        "expired_role_unassign_missing_permissions",
    )

    member_cached_has_role.remove_roles = AsyncMock(side_effect=_http_exception())
    assert await unassign_expired_party_roles(guild=guild, expired_entries=entries) == ("expired_role_unassign_failed",)

    bad_guild = _make_guild(guild_id=111, roles=[role])
    bad_guild.get_role = MagicMock(side_effect=RuntimeError("unexpected"))
    assert await unassign_expired_party_roles(guild=bad_guild, expired_entries=entries) == (
        "expired_role_unassign_failed",
    )

    bot = MagicMock(spec=discord.Client)
    bot.get_guild = MagicMock(return_value=guild)
    with caplog.at_level(logging.WARNING, logger="services.party.roles"):
        bot_warnings = await unassign_expired_party_roles_for_bot(bot=bot, expired_entries=entries)
    assert bot_warnings == ("expired_role_unassign_failed",)
    assert any("Failed to unassign expired party role" in rec.message for rec in caplog.records)


async def test_role_operations_fallback_to_fetch_role_on_cache_miss():
    uncached_role = _make_role(role_id=777, name="Party-zak", position=3)
    divider = _make_role(role_id=500, name="--- Parties ---", position=5)
    member = _make_member(user_id=101, role_ids=[])

    # 1. delete_party_role fetches & deletes an uncached role; NotFound is silent; HTTPException warns.
    del_guild = _make_guild(bot_top_position=10, roles=[])
    del_guild.fetch_role = AsyncMock(return_value=uncached_role)
    assert await delete_party_role(guild=del_guild, role_id=777) == ()
    del_guild.fetch_role.assert_awaited_once_with(777)
    uncached_role.delete.assert_awaited_once_with(reason="Party deleted")

    del_guild.fetch_role = AsyncMock(side_effect=_not_found(code=10011))
    assert await delete_party_role(guild=del_guild, role_id=777) == ()

    del_guild.fetch_role = AsyncMock(side_effect=_http_exception())
    assert await delete_party_role(guild=del_guild, role_id=777) == ("role_delete_failed",)

    # 2. rename, assign, unassign, and divider positioning resolve uncached roles via fetch_role.
    uncached_role.edit = AsyncMock()
    sync_guild = _make_guild(bot_top_position=10, roles=[], members=[member])
    sync_guild.fetch_role = AsyncMock(side_effect=lambda rid: {777: uncached_role, 500: divider}[rid])
    assert await rename_party_role(guild=sync_guild, role_id=777, new_alias="czak") == ()
    uncached_role.edit.assert_awaited_once_with(name="Party-czak", reason="Party alias updated to 'czak'")

    assert await assign_party_role_to_members(guild=sync_guild, role_id=777, user_ids=[101]) == ()
    member.add_roles.assert_awaited_once_with(uncached_role, reason="Joined or added to party")

    member.roles = [uncached_role]
    assert await unassign_party_role_from_members(guild=sync_guild, role_id=777, user_ids=[101]) == ()
    member.remove_roles.assert_awaited_once_with(uncached_role, reason="Left or removed from party")

    created = await create_party_role(guild=sync_guild, alias="div", divider_role_id=500)
    assert created.role_id == 888001
    assert created.warnings == ()
    sync_guild.edit_role_positions.assert_awaited_once_with(
        positions={sync_guild.create_role.return_value: 4},
        reason="Position Party-div under party divider role",
    )

    # 3. Forbidden / HTTPException on fetch_role returns appropriate warning codes.
    sync_guild.fetch_role = AsyncMock(side_effect=_forbidden())
    assert await rename_party_role(guild=sync_guild, role_id=777, new_alias="x") == ("role_rename_missing_permissions",)
    assert await assign_party_role_to_members(guild=sync_guild, role_id=777, user_ids=[101]) == (
        "role_assign_missing_permissions",
    )
    assert await unassign_party_role_from_members(guild=sync_guild, role_id=777, user_ids=[101]) == (
        "role_unassign_missing_permissions",
    )

    sync_guild.fetch_role = AsyncMock(side_effect=_http_exception())
    pos_warn_res = await create_party_role(guild=sync_guild, alias="div2", divider_role_id=500)
    assert pos_warn_res.role_id == 888001
    assert pos_warn_res.warnings == ("role_position_failed",)


async def test_rotation_role_prefix_and_non_mentionable_create_and_rename():
    assert role_prefix_for_party_kind(party_kind=PartyKind.STANDARD) == PARTY_ROLE_NAME_PREFIX
    assert role_prefix_for_party_kind(party_kind=PartyKind.ROTATION) == ROTATION_ROLE_NAME_PREFIX
    assert format_party_role_name(alias="zak", role_prefix="Rotation-") == "Rotation-zak"

    divider = _make_role(role_id=500, name="--- Parties ---", position=6)
    guild = _make_guild(bot_top_position=10, roles=[divider])
    created = await create_party_role(
        guild=guild,
        alias="zak",
        divider_role_id=500,
        role_prefix="Rotation-",
        mentionable=False,
        reason="Created rotation 'zak'",
    )
    assert created.role_id == 888001
    assert created.warnings == ()
    guild.create_role.assert_awaited_once_with(
        name="Rotation-zak",
        permissions=discord.Permissions.none(),
        colour=discord.Colour.default(),
        hoist=False,
        mentionable=False,
        reason="Created rotation 'zak'",
    )
    guild.edit_role_positions.assert_awaited_once_with(
        positions={guild.create_role.return_value: 5},
        reason="Position Rotation-zak under party divider role",
    )

    # Rename updates name while preserving mentionable=False
    role = _make_role(role_id=700, name="Rotation-zak", position=3, mentionable=False)
    rename_guild = _make_guild(bot_top_position=10, roles=[role])

    # No-op when both name and mentionable already match
    assert (
        await rename_party_role(
            guild=rename_guild,
            role_id=700,
            new_alias="zak",
            role_prefix="Rotation-",
            mentionable=False,
        )
        == ()
    )
    role.edit.assert_not_awaited()

    assert (
        await rename_party_role(
            guild=rename_guild,
            role_id=700,
            new_alias="chaos",
            role_prefix="Rotation-",
            mentionable=False,
            reason="Rotation alias updated to 'chaos'",
        )
        == ()
    )
    role.edit.assert_awaited_once_with(
        name="Rotation-chaos",
        mentionable=False,
        reason="Rotation alias updated to 'chaos'",
    )

    # If mentionable drifted to True, rename_party_role still edits even when name already matches
    drifted_role = _make_role(role_id=701, name="Rotation-zak", position=3, mentionable=True)
    drifted_guild = _make_guild(bot_top_position=10, roles=[drifted_role])
    assert (
        await rename_party_role(
            guild=drifted_guild,
            role_id=701,
            new_alias="zak",
            role_prefix="Rotation-",
            mentionable=False,
            reason="Rotation alias updated to 'zak'",
        )
        == ()
    )
    drifted_role.edit.assert_awaited_once_with(
        name="Rotation-zak",
        mentionable=False,
        reason="Rotation alias updated to 'zak'",
    )


async def test_role_sync_skips_rest_when_chunked_and_propagates_fetch_errors_when_unchunked():
    role = _make_role(role_id=700, name="Party-zak", position=3)
    present_member = _make_member(user_id=101, role_ids=[])

    # Chunked guild: cache miss is treated as departed without calling fetch_member.
    chunked_guild = _make_guild(bot_top_position=10, roles=[role], members=[present_member])
    chunked_guild.chunked = True
    chunked_guild.fetch_member = AsyncMock()
    assert await assign_party_role_to_members(guild=chunked_guild, role_id=700, user_ids=[101, 999]) == ()
    present_member.add_roles.assert_awaited_once_with(role, reason="Joined or added to party")
    chunked_guild.fetch_member.assert_not_awaited()

    # Unchunked guild: Forbidden / HTTPException from fetch_member surface as warnings instead of silent skips.
    unchunked_guild = _make_guild(bot_top_position=10, roles=[role], members=[])
    unchunked_guild.chunked = False
    unchunked_guild.fetch_member = AsyncMock(side_effect=_forbidden())
    assert await assign_party_role_to_members(guild=unchunked_guild, role_id=700, user_ids=[101]) == (
        "role_assign_missing_permissions",
    )
    assert await unassign_party_role_from_members(guild=unchunked_guild, role_id=700, user_ids=[101]) == (
        "role_unassign_missing_permissions",
    )

    unchunked_guild.fetch_member = AsyncMock(side_effect=_http_exception(status=503))
    assert await assign_party_role_to_members(guild=unchunked_guild, role_id=700, user_ids=[101]) == (
        "role_assign_failed",
    )
    assert await unassign_party_role_from_members(guild=unchunked_guild, role_id=700, user_ids=[101]) == (
        "role_unassign_failed",
    )
