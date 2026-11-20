from collections.abc import Iterable

import discord


def _materialize_role_ids(role_ids: Iterable[str]) -> set[str]:
    """Converts an iterable of role IDs into a set of strings, rejecting raw strings/bytes."""
    if isinstance(role_ids, str | bytes):
        raise TypeError("role_ids must be an iterable of role ID strings, not a single string or bytes")
    return {str(role_id) for role_id in role_ids}


def _user_has_role_id(*, user: discord.User | discord.Member, role_id_set: set[str]) -> bool:
    if not role_id_set:
        return False
    roles = getattr(user, "roles", None) or ()
    return any(str(role.id) in role_id_set for role in roles)


def has_any_role(*, user: discord.User | discord.Member, role_ids: Iterable[str]) -> bool:
    """Returns True if the user holds at least one of the given role IDs."""
    return _user_has_role_id(user=user, role_id_set=_materialize_role_ids(role_ids))


def has_moderate_members_permission(*, user: discord.User | discord.Member) -> bool:
    """Returns True if the member holds Discord's moderate_members (or administrator) guild permission."""
    guild_permissions = getattr(user, "guild_permissions", None)
    return (
        getattr(guild_permissions, "moderate_members", False) is True
        or getattr(guild_permissions, "administrator", False) is True
    )


def is_server_admin(*, user: discord.User | discord.Member, admin_role_ids: Iterable[str]) -> bool:
    """Returns True if the user is authorized as a server admin.

    When `admin_role_ids` is non-empty, the user must hold at least one configured role.
    When `admin_role_ids` is empty, falls back to Discord's `moderate_members` permission.
    """
    role_id_set = _materialize_role_ids(admin_role_ids)
    if role_id_set:
        return _user_has_role_id(user=user, role_id_set=role_id_set)
    return has_moderate_members_permission(user=user)
