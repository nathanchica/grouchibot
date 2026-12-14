import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Final

import discord

from data.party.constants import PartyKind
from data.party.types import ExpiredPartyMembers
from services.common import is_role_at_or_above
from services.party.types import PartyRoleWarningCode

logger = logging.getLogger(__name__)

PARTY_ROLE_NAME_PREFIX: Final[str] = "Party-"
ROTATION_ROLE_NAME_PREFIX: Final[str] = "Rotation-"
PARTY_ROLE_SYNC_CONCURRENCY: Final[int] = 5
_DISCORD_UNKNOWN_ROLE_CODE: Final[int] = 10011
_DISCORD_UNKNOWN_MEMBER_CODES: Final[frozenset[int]] = frozenset({10007, 10013})

_EXPIRED_UNASSIGN_WARNING_MAP: Final[dict[PartyRoleWarningCode, PartyRoleWarningCode]] = {
    "role_unassign_missing_permissions": "expired_role_unassign_missing_permissions",
    "role_unassign_failed": "expired_role_unassign_failed",
}


@dataclass(frozen=True, slots=True)
class PartyRoleCreateResult:
    """Outcome of creating and optionally positioning a Discord party role."""

    role_id: int | None
    role: discord.Role | None = None
    warnings: tuple[PartyRoleWarningCode, ...] = ()


def role_prefix_for_party_kind(*, party_kind: PartyKind) -> str:
    """Returns the Discord role name prefix for a party kind."""
    if party_kind is PartyKind.ROTATION:
        return ROTATION_ROLE_NAME_PREFIX
    return PARTY_ROLE_NAME_PREFIX


def format_party_role_name(
    *,
    alias: str,
    role_prefix: str = PARTY_ROLE_NAME_PREFIX,
) -> str:
    """Formats the Discord role name `<role_prefix><alias>` for a party or rotation."""
    return f"{role_prefix}{alias}"


def _has_manage_roles_permission(*, guild: discord.Guild) -> bool:
    """Returns True unless `guild.me.guild_permissions.manage_roles` is explicitly False."""
    bot_member = getattr(guild, "me", None)
    perms = getattr(bot_member, "guild_permissions", None) if bot_member is not None else None
    if perms is None:
        return True
    manage_roles = getattr(perms, "manage_roles", None)
    if isinstance(manage_roles, bool):
        return manage_roles
    return True


def _can_manage_role(*, guild: discord.Guild, role: discord.Role) -> bool:
    """Returns True unless the bot lacks `Manage Roles` or the target role is at/above the bot's top role."""
    if not _has_manage_roles_permission(guild=guild):
        return False
    bot_member = getattr(guild, "me", None)
    bot_top = getattr(bot_member, "top_role", None) if bot_member is not None else None
    if bot_top is None:
        return True
    return not is_role_at_or_above(role=role, other=bot_top)


def _resolve_guild_role(*, guild: discord.Guild, role_id: int | None) -> discord.Role | None:
    if role_id is None:
        return None
    get_role = getattr(guild, "get_role", None)
    if not callable(get_role):
        return None
    return get_role(role_id)


async def _resolve_or_fetch_guild_role(*, guild: discord.Guild, role_id: int | None) -> discord.Role | None:
    """Resolves a role from guild cache, falling back to REST `guild.fetch_role` on cache miss."""
    if role_id is None:
        return None
    get_role = getattr(guild, "get_role", None)
    if callable(get_role):
        cached = get_role(role_id)
        if cached is not None:
            return cached
    fetch_role = getattr(guild, "fetch_role", None)
    if not callable(fetch_role):
        return None
    try:
        fetched = await fetch_role(role_id)
    except discord.NotFound:
        return None
    return fetched if isinstance(fetched, discord.Role) else None


async def _resolve_member(
    *,
    guild: discord.Guild,
    user_id: int,
    members_by_id: Mapping[int, discord.Member] | None = None,
) -> discord.Member | None:
    """Resolves a current guild member from `members_by_id`, cache, or REST (returning None if departed)."""
    if members_by_id is not None and user_id in members_by_id:
        return members_by_id[user_id]
    get_member = getattr(guild, "get_member", None)
    if callable(get_member):
        cached = get_member(user_id)
        if cached is not None:
            return cached
    fetch_member = getattr(guild, "fetch_member", None)
    if not callable(fetch_member):
        return None
    try:
        return await fetch_member(user_id)
    except discord.NotFound:
        return None


def _member_has_role(*, member: discord.Member, role_id: int) -> bool | None:
    """Returns True/False if `member.roles` is populated, or None when unavailable on test doubles."""
    roles = getattr(member, "roles", None)
    if not isinstance(roles, Sequence) or isinstance(roles, str | bytes):
        return None
    return any(getattr(role, "id", None) == role_id for role in roles)


async def create_party_role(
    *,
    guild: discord.Guild,
    alias: str,
    divider_role_id: int | None = None,
    role_prefix: str = PARTY_ROLE_NAME_PREFIX,
    mentionable: bool = True,
    reason: str | None = None,
) -> PartyRoleCreateResult:
    """Creates a `<role_prefix><alias>` Discord role and optionally positions it below `divider_role_id`."""
    if not _has_manage_roles_permission(guild=guild):
        return PartyRoleCreateResult(role_id=None, warnings=("role_create_missing_permissions",))

    role_name = format_party_role_name(alias=alias, role_prefix=role_prefix)
    effective_reason = reason or f"Created party '{alias}'"
    try:
        role = await guild.create_role(
            name=role_name,
            permissions=discord.Permissions.none(),
            colour=discord.Colour.default(),
            hoist=False,
            mentionable=mentionable,
            reason=effective_reason,
        )
    except discord.Forbidden:
        logger.warning(
            "Missing permissions to create party role %r in server %s",
            role_name,
            getattr(guild, "id", None),
        )
        return PartyRoleCreateResult(role_id=None, warnings=("role_create_missing_permissions",))
    except discord.HTTPException:
        logger.warning(
            "Failed to create party role %r in server %s",
            role_name,
            getattr(guild, "id", None),
            exc_info=True,
        )
        return PartyRoleCreateResult(role_id=None, warnings=("role_create_failed",))

    warnings: list[PartyRoleWarningCode] = []
    if divider_role_id is not None:
        try:
            divider_role = await _resolve_or_fetch_guild_role(guild=guild, role_id=divider_role_id)
        except (discord.Forbidden, discord.HTTPException):
            logger.warning(
                "Failed to fetch divider role %s for party role %s in server %s",
                divider_role_id,
                getattr(role, "id", None),
                getattr(guild, "id", None),
                exc_info=True,
            )
            warnings.append("role_position_failed")
        else:
            if divider_role is None:
                warnings.append("divider_role_missing")
            else:
                bot_member = getattr(guild, "me", None)
                bot_top = getattr(bot_member, "top_role", None) if bot_member is not None else None
                if bot_top is not None and is_role_at_or_above(role=divider_role, other=bot_top):
                    warnings.append("divider_role_above_bot")
                else:
                    target_position = max(1, divider_role.position - 1)
                    if target_position > 1:
                        try:
                            await guild.edit_role_positions(
                                positions={role: target_position},
                                reason=f"Position {role_name} under party divider role",
                            )
                        except (discord.Forbidden, discord.HTTPException):
                            logger.warning(
                                "Failed to position party role %s under divider %s in server %s",
                                getattr(role, "id", None),
                                divider_role_id,
                                getattr(guild, "id", None),
                                exc_info=True,
                            )
                            warnings.append("role_position_failed")

    return PartyRoleCreateResult(role_id=role.id, role=role, warnings=tuple(warnings))


async def rename_party_role(
    *,
    guild: discord.Guild,
    role_id: int | None,
    new_alias: str,
    role_prefix: str = PARTY_ROLE_NAME_PREFIX,
    mentionable: bool | None = None,
    reason: str | None = None,
) -> tuple[PartyRoleWarningCode, ...]:
    """Renames an existing Discord role to `<role_prefix><new_alias>` and optionally updates `mentionable`."""
    if role_id is None:
        return ()
    target_name = format_party_role_name(alias=new_alias, role_prefix=role_prefix)
    try:
        role = await _resolve_or_fetch_guild_role(guild=guild, role_id=role_id)
        if role is None:
            return ("role_missing",)
        name_matches = getattr(role, "name", None) == target_name
        current_mentionable = getattr(role, "mentionable", None)
        # Guard with isinstance(bool) so MagicMock attributes do not count as matching.
        mentionable_matches = mentionable is None or (
            isinstance(current_mentionable, bool) and current_mentionable is mentionable
        )
        if name_matches and mentionable_matches:
            return ()
        if not _can_manage_role(guild=guild, role=role):
            return ("role_rename_missing_permissions",)
        edit_reason = reason or f"Party alias updated to '{new_alias}'"
        if mentionable is None:
            await role.edit(name=target_name, reason=edit_reason)
        else:
            await role.edit(name=target_name, mentionable=mentionable, reason=edit_reason)
    except discord.Forbidden:
        return ("role_rename_missing_permissions",)
    except discord.NotFound:
        return ("role_missing",)
    except discord.HTTPException:
        logger.warning(
            "Failed to rename party role %s in server %s",
            role_id,
            getattr(guild, "id", None),
            exc_info=True,
        )
        return ("role_rename_failed",)
    return ()


async def delete_party_role(
    *,
    guild: discord.Guild,
    role_id: int | None,
    role: discord.Role | None = None,
    reason: str | None = None,
) -> tuple[PartyRoleWarningCode, ...]:
    """Deletes an existing party role from `guild` (ignoring already-deleted roles)."""
    if role_id is None and role is None:
        return ()
    try:
        target_role = role if role is not None else await _resolve_or_fetch_guild_role(guild=guild, role_id=role_id)
        if target_role is None:
            return ()
        if not _can_manage_role(guild=guild, role=target_role):
            return ("role_delete_missing_permissions",)
        await target_role.delete(reason=reason or "Party deleted")
    except discord.NotFound:
        return ()
    except discord.Forbidden:
        return ("role_delete_missing_permissions",)
    except discord.HTTPException:
        logger.warning(
            "Failed to delete party role %s in server %s",
            role_id,
            getattr(guild, "id", None),
            exc_info=True,
        )
        return ("role_delete_failed",)
    return ()


async def _sync_role_for_members(
    *,
    guild: discord.Guild,
    role: discord.Role,
    user_ids: Sequence[int],
    members_by_id: Mapping[int, discord.Member] | None,
    should_apply: Callable[[bool | None], bool],
    apply_role: Callable[[discord.Member], Awaitable[None]],
    missing_perm_warning: PartyRoleWarningCode,
    failed_warning: PartyRoleWarningCode,
    missing_role_warning: PartyRoleWarningCode | None,
) -> tuple[PartyRoleWarningCode, ...]:
    deduped_ids = tuple(dict.fromkeys(user_ids))
    if not deduped_ids:
        return ()

    semaphore = asyncio.Semaphore(PARTY_ROLE_SYNC_CONCURRENCY)
    aborted_warning: PartyRoleWarningCode | None = None
    had_failure = False

    async def _process_one(user_id: int) -> None:
        nonlocal aborted_warning, had_failure
        if aborted_warning is not None:
            return
        try:
            async with semaphore:
                if aborted_warning is not None:
                    return
                member = await _resolve_member(guild=guild, user_id=user_id, members_by_id=members_by_id)
                if member is None:
                    return
                has_role = _member_has_role(member=member, role_id=role.id)
                if not should_apply(has_role):
                    return
                await apply_role(member)
        except discord.Forbidden:
            aborted_warning = missing_perm_warning
        except discord.NotFound as err:
            if missing_role_warning is not None and (
                err.code == _DISCORD_UNKNOWN_ROLE_CODE
                or (
                    err.code not in _DISCORD_UNKNOWN_MEMBER_CODES
                    and _resolve_guild_role(guild=guild, role_id=role.id) is None
                )
            ):
                aborted_warning = missing_role_warning
        except discord.HTTPException:
            had_failure = True
            logger.warning(
                "Failed to sync party role %s for user %s in server %s",
                role.id,
                user_id,
                getattr(guild, "id", None),
                exc_info=True,
            )

    await asyncio.gather(*(_process_one(user_id) for user_id in deduped_ids))

    if aborted_warning is not None:
        return (aborted_warning,)
    if had_failure:
        return (failed_warning,)
    return ()


async def assign_party_role_to_members(
    *,
    guild: discord.Guild,
    role_id: int | None,
    user_ids: Sequence[int],
    role: discord.Role | None = None,
    members_by_id: Mapping[int, discord.Member] | None = None,
    reason: str | None = None,
    force: bool = False,
) -> tuple[PartyRoleWarningCode, ...]:
    """Assigns a party's Discord role to one or more members."""
    if (role_id is None and role is None) or not user_ids:
        return ()
    try:
        target_role = role if role is not None else await _resolve_or_fetch_guild_role(guild=guild, role_id=role_id)
    except discord.Forbidden:
        return ("role_assign_missing_permissions",)
    except discord.HTTPException:
        logger.warning(
            "Failed to fetch party role %s in server %s",
            role_id,
            getattr(guild, "id", None),
            exc_info=True,
        )
        return ("role_assign_failed",)
    if target_role is None:
        return ("role_missing",)
    if not _can_manage_role(guild=guild, role=target_role):
        return ("role_assign_missing_permissions",)

    effective_reason = reason or "Joined or added to party"
    should_apply = (lambda _has_role: True) if force else (lambda has_role: has_role is not True)
    return await _sync_role_for_members(
        guild=guild,
        role=target_role,
        user_ids=user_ids,
        members_by_id=members_by_id,
        should_apply=should_apply,
        apply_role=lambda member: member.add_roles(target_role, reason=effective_reason),
        missing_perm_warning="role_assign_missing_permissions",
        failed_warning="role_assign_failed",
        missing_role_warning="role_missing",
    )


async def unassign_party_role_from_members(
    *,
    guild: discord.Guild,
    role_id: int | None,
    user_ids: Sequence[int],
    members_by_id: Mapping[int, discord.Member] | None = None,
    reason: str | None = None,
    force: bool = False,
) -> tuple[PartyRoleWarningCode, ...]:
    """Unassigns a party's Discord role from one or more members (ignoring missing roles/departed users)."""
    if role_id is None or not user_ids:
        return ()
    try:
        role = await _resolve_or_fetch_guild_role(guild=guild, role_id=role_id)
    except discord.Forbidden:
        return ("role_unassign_missing_permissions",)
    except discord.HTTPException:
        logger.warning(
            "Failed to fetch party role %s in server %s",
            role_id,
            getattr(guild, "id", None),
            exc_info=True,
        )
        return ("role_unassign_failed",)
    if role is None:
        return ()
    if not _can_manage_role(guild=guild, role=role):
        return ("role_unassign_missing_permissions",)

    effective_reason = reason or "Left or removed from party"
    should_apply = (lambda _has_role: True) if force else (lambda has_role: has_role is None or has_role)
    return await _sync_role_for_members(
        guild=guild,
        role=role,
        user_ids=user_ids,
        members_by_id=members_by_id,
        should_apply=should_apply,
        apply_role=lambda member: member.remove_roles(role, reason=effective_reason),
        missing_perm_warning="role_unassign_missing_permissions",
        failed_warning="role_unassign_failed",
        missing_role_warning=None,
    )


async def unassign_expired_party_roles(
    *,
    guild: discord.Guild | None,
    expired_entries: Sequence[ExpiredPartyMembers],
    force: bool = False,
) -> tuple[PartyRoleWarningCode, ...]:
    """Best-effort unassigns party roles for temporary members pruned in `guild`."""
    if guild is None or not expired_entries:
        return ()
    warnings: list[PartyRoleWarningCode] = []
    for entry in expired_entries:
        if entry.role_id is None or not entry.user_ids:
            continue
        try:
            entry_warnings = await unassign_party_role_from_members(
                guild=guild,
                role_id=entry.role_id,
                user_ids=entry.user_ids,
                reason=f"Temporary membership expired in party '{entry.alias}'",
                force=force,
            )
            warnings.extend(_EXPIRED_UNASSIGN_WARNING_MAP.get(code, code) for code in entry_warnings)
        except Exception:
            logger.warning(
                "Unexpected error unassigning expired party role %s in server %s",
                entry.role_id,
                entry.server_id,
                exc_info=True,
            )
            warnings.append("expired_role_unassign_failed")
    return tuple(dict.fromkeys(warnings))


async def unassign_expired_party_roles_for_bot(
    *,
    bot: discord.Client | None,
    expired_entries: Sequence[ExpiredPartyMembers],
    force: bool = False,
) -> tuple[PartyRoleWarningCode, ...]:
    """Best-effort unassigns party roles across servers for expired members pruned by the background sweep."""
    if bot is None or not expired_entries:
        return ()
    get_guild = getattr(bot, "get_guild", None)
    if not callable(get_guild):
        return ()
    warnings: list[PartyRoleWarningCode] = []
    for entry in expired_entries:
        if entry.role_id is None or not entry.user_ids:
            continue
        guild = get_guild(entry.server_id)
        if guild is None:
            continue
        entry_warnings = await unassign_expired_party_roles(
            guild=guild,
            expired_entries=(entry,),
            force=force,
        )
        if entry_warnings:
            logger.warning(
                "Failed to unassign expired party role %s for party %r in server %s: %s",
                entry.role_id,
                entry.alias,
                entry.server_id,
                ", ".join(entry_warnings),
            )
            warnings.extend(entry_warnings)
    return tuple(dict.fromkeys(warnings))
