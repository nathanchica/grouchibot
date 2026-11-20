from unittest.mock import MagicMock

import discord
import pytest

from utils.perms import has_any_role, has_moderate_members_permission, is_server_admin

_DEFAULT_PERMS = object()


def _make_member(
    *,
    role_ids: list[int] | None = None,
    guild_permissions: discord.Permissions | MagicMock | object | None = _DEFAULT_PERMS,
) -> MagicMock:
    member = MagicMock()
    if role_ids is None:
        del member.roles
    else:
        member.roles = [MagicMock(id=role_id) for role_id in role_ids]

    if guild_permissions is _DEFAULT_PERMS:
        member.guild_permissions = discord.Permissions.none()
    elif guild_permissions is None:
        del member.guild_permissions
    else:
        member.guild_permissions = guild_permissions
    return member


def test_has_any_role_matches_configured_role_id():
    member = _make_member(role_ids=[111, 222])
    assert has_any_role(user=member, role_ids=["333", "222"]) is True
    assert has_any_role(user=member, role_ids=(role_id for role_id in ["222"])) is True


@pytest.mark.parametrize(
    ("user_role_ids", "target_role_ids"),
    [
        ([], ["111"]),
        ([222], ["111"]),
        ([111], []),
        (None, ["111"]),
    ],
)
def test_has_any_role_returns_false_when_missing_or_empty(
    user_role_ids: list[int] | None,
    target_role_ids: list[str],
):
    member = _make_member(role_ids=user_role_ids)
    assert has_any_role(user=member, role_ids=target_role_ids) is False


@pytest.mark.parametrize("bad_role_ids", ["111", b"111"])
def test_role_checks_reject_raw_string_or_bytes(bad_role_ids):
    member = _make_member(role_ids=[111])
    with pytest.raises(TypeError, match="role_ids"):
        has_any_role(user=member, role_ids=bad_role_ids)
    with pytest.raises(TypeError, match="role_ids"):
        is_server_admin(user=member, admin_role_ids=bad_role_ids)


@pytest.mark.parametrize(
    ("guild_permissions", "expected"),
    [
        (discord.Permissions(moderate_members=True), True),
        (discord.Permissions(administrator=True), True),
        (discord.Permissions(manage_guild=True), False),
        (discord.Permissions.none(), False),
        (MagicMock(), False),
        (None, False),
    ],
)
def test_has_moderate_members_permission(
    guild_permissions: discord.Permissions | MagicMock | None,
    expected: bool,
):
    member = _make_member(guild_permissions=guild_permissions)
    assert has_moderate_members_permission(user=member) is expected


def test_is_server_admin_uses_configured_roles_without_moderate_members_fallback():
    allowed = _make_member(role_ids=[999], guild_permissions=discord.Permissions.none())
    mod_without_role = _make_member(role_ids=[111], guild_permissions=discord.Permissions(moderate_members=True))

    assert is_server_admin(user=allowed, admin_role_ids=["999"]) is True
    assert is_server_admin(user=mod_without_role, admin_role_ids=["999"]) is False


def test_is_server_admin_falls_back_to_moderate_members_when_no_admin_roles():
    mod_member = _make_member(role_ids=[], guild_permissions=discord.Permissions(moderate_members=True))
    regular_member = _make_member(role_ids=[999], guild_permissions=discord.Permissions.none())

    assert is_server_admin(user=mod_member, admin_role_ids=[]) is True
    assert is_server_admin(user=regular_member, admin_role_ids=[]) is False
