from collections.abc import Iterable, Sequence

import discord

from utils.discord import is_thread_channel
from utils.validation import is_strict_int


def _materialize_role_ids(role_ids: Iterable[int | str]) -> set[str]:
    """Converts an iterable of role IDs into a set of strings, rejecting raw strings/bytes."""
    if isinstance(role_ids, str | bytes):
        raise TypeError("role_ids must be an iterable of role ID strings, not a single string or bytes")
    return {str(role_id) for role_id in role_ids}


def has_member_role_data(*, user: object) -> bool:
    """Returns True when `user` carries guild role data (`roles` or `_roles`)."""
    if getattr(user, "roles", None) is not None:
        return True
    return isinstance(getattr(user, "_roles", None), discord.utils.SnowflakeList)


def _user_has_role_id(*, user: object, role_id_set: set[str]) -> bool:
    if not role_id_set:
        return False
    roles = getattr(user, "roles", None) or ()
    if any(str(role.id) in role_id_set for role in roles):
        return True
    raw_roles = getattr(user, "_roles", None)
    if isinstance(raw_roles, discord.utils.SnowflakeList):
        return any(str(role_id) in role_id_set for role_id in raw_roles)
    return False


def has_any_role(*, user: object, role_ids: Iterable[int | str]) -> bool:
    """Returns True if the user holds at least one of the given role IDs."""
    return _user_has_role_id(user=user, role_id_set=_materialize_role_ids(role_ids))


def has_role(*, user: object, role_id: int) -> bool:
    """Returns True if the user holds `role_id`, avoiding sorted `member.roles` allocation when possible."""
    if not is_strict_int(role_id):
        raise TypeError("role_id must be an int")
    raw_roles = getattr(user, "_roles", None)
    if isinstance(raw_roles, discord.utils.SnowflakeList):
        if raw_roles.has(role_id):
            return True
        # Real discord.Member._roles omits the default @everyone role (id == guild.id).
        guild_id = getattr(getattr(user, "guild", None), "id", None)
        return is_strict_int(guild_id) and role_id == guild_id
    return _user_has_role_id(user=user, role_id_set={str(role_id)})


def is_role_blocked(*, user: object, blocked_role_ids: Iterable[int | str]) -> bool:
    """Returns True if the user holds at least one configured blocked role ID."""
    return _user_has_role_id(user=user, role_id_set=_materialize_role_ids(blocked_role_ids))


def has_moderate_members_permission(*, user: object) -> bool:
    """Returns True if the member holds Discord's moderate_members (or administrator) guild permission."""
    guild_permissions = getattr(user, "guild_permissions", None)
    return (
        getattr(guild_permissions, "moderate_members", False) is True
        or getattr(guild_permissions, "administrator", False) is True
    )


def is_server_admin(*, user: object, admin_role_ids: Iterable[int | str]) -> bool:
    """Returns True if the user is authorized as a server admin.

    When `admin_role_ids` is non-empty, the user must hold at least one configured role.
    When `admin_role_ids` is empty, falls back to Discord's `moderate_members` permission.
    """
    role_id_set = _materialize_role_ids(admin_role_ids)
    if role_id_set:
        return _user_has_role_id(user=user, role_id_set=role_id_set)
    return has_moderate_members_permission(user=user)


def get_missing_channel_permissions(
    *,
    guild: discord.Guild | None,
    channel: object,
    required_permissions: Sequence[str],
) -> tuple[str, ...]:
    """Returns required Discord permission names missing for the bot in `channel`."""
    if isinstance(required_permissions, str | bytes):
        raise TypeError("required_permissions must be a sequence of permission names, not a string or bytes")

    resolved_guild = guild if guild is not None else getattr(channel, "guild", None)
    bot_member = getattr(resolved_guild, "me", None) or getattr(getattr(channel, "guild", None), "me", None)
    permissions_for = getattr(channel, "permissions_for", None)
    if bot_member is None or not callable(permissions_for):
        return ()

    perms = permissions_for(bot_member)
    if getattr(perms, "administrator", None) is True:
        return ()

    # Threads gate posting behind send_messages_in_threads rather than send_messages.
    in_thread = is_thread_channel(channel=channel)
    effective_permissions = tuple(
        dict.fromkeys(
            ("send_messages_in_threads" if in_thread and perm == "send_messages" else perm)
            for perm in required_permissions
        )
    )
    return tuple(perm for perm in effective_permissions if getattr(perms, perm, None) is False)
