from types import SimpleNamespace

import pytest

from utils.perms import has_any_role, has_moderate_members_permission, is_server_admin


def _make_member(
    *,
    role_ids: list[int] | None = None,
    moderate_members: object = False,
    administrator: object = False,
) -> SimpleNamespace:
    roles = [SimpleNamespace(id=role_id) for role_id in (role_ids or [])]
    perms = SimpleNamespace(moderate_members=moderate_members, administrator=administrator)
    return SimpleNamespace(roles=roles, guild_permissions=perms)


def test_has_any_role_matches_member_role_ids() -> None:
    member = _make_member(role_ids=[111, 222])

    assert has_any_role(user=member, role_ids=("999", "222")) is True
    assert has_any_role(user=member, role_ids=(str(id_) for id_ in [111])) is True
    assert has_any_role(user=member, role_ids=["333", "444"]) is False
    assert has_any_role(user=member, role_ids=[]) is False


def test_has_any_role_handles_user_without_roles_attribute() -> None:
    user = SimpleNamespace(id=100)

    assert has_any_role(user=user, role_ids=["111"]) is False


@pytest.mark.parametrize("bad_role_ids", ["111", b"111"])
def test_has_any_role_rejects_string_or_bytes_iterable(bad_role_ids: str | bytes) -> None:
    member = _make_member(role_ids=[111])

    with pytest.raises(TypeError, match="iterable of role ID strings"):
        has_any_role(user=member, role_ids=bad_role_ids)  # type: ignore[arg-type]


def test_has_moderate_members_permission_checks_strict_boolean_flags() -> None:
    assert has_moderate_members_permission(user=_make_member(moderate_members=True)) is True
    assert has_moderate_members_permission(user=_make_member(administrator=True)) is True
    assert has_moderate_members_permission(user=_make_member(moderate_members=False, administrator=False)) is False
    assert has_moderate_members_permission(user=_make_member(moderate_members=1, administrator="yes")) is False
    assert has_moderate_members_permission(user=SimpleNamespace()) is False
    assert has_moderate_members_permission(user=SimpleNamespace(guild_permissions=None)) is False


def test_is_server_admin_uses_roles_only_when_configured() -> None:
    admin_by_perm_only = _make_member(role_ids=[999], administrator=True, moderate_members=True)
    admin_by_role_only = _make_member(role_ids=[555], administrator=False, moderate_members=False)

    assert is_server_admin(user=admin_by_perm_only, admin_role_ids=["555"]) is False
    assert is_server_admin(user=admin_by_role_only, admin_role_ids=(r for r in ["555"])) is True


def test_is_server_admin_falls_back_to_moderation_perms_when_roles_empty() -> None:
    mod_member = _make_member(moderate_members=True)
    regular_member = _make_member(role_ids=[555])

    assert is_server_admin(user=mod_member, admin_role_ids=[]) is True
    assert is_server_admin(user=regular_member, admin_role_ids=(r for r in ())) is False


def test_is_server_admin_rejects_string_admin_role_ids() -> None:
    member = _make_member(role_ids=[111])

    with pytest.raises(TypeError, match="iterable of role ID strings"):
        is_server_admin(user=member, admin_role_ids="111")  # type: ignore[arg-type]
