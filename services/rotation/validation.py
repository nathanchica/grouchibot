import re
from collections.abc import Sequence
from typing import Final

import discord

from data.common.validators import MAX_BIGINT
from data.config.cache import peek_cached_server_config
from data.party.constants import (
    PARTY_ALIAS_MAX_LENGTH,
    PARTY_ALIAS_PATTERN,
    PARTY_DESCRIPTION_MAX_LENGTH,
    PARTY_NAME_MAX_LENGTH,
    PARTY_RESERVED_ALIASES,
    PartyAccess,
)
from data.rotation.cache import CachedChannelBinding, lookup_cached_channel_binding
from services.context import GuildContext
from services.errors import AdminPermissionError
from services.party.types import ALLOWED_PARTY_CHANNEL_TYPES
from services.party.validation import validate_party_access
from services.rotation.errors import RotationError
from utils.perms import is_server_admin
from utils.text import normalize_single_line
from utils.user import is_bot_or_system_user

_ROTATION_ALIAS_RE: Final[re.Pattern[str]] = re.compile(PARTY_ALIAS_PATTERN)
_DISCORD_UNKNOWN_CHANNEL_CODE: Final[int] = 10003
_DISCORD_MISSING_ACCESS_CODE: Final[int] = 50001
_DISCORD_MISSING_PERMISSIONS_CODE: Final[int] = 50013
_DISCORD_THREAD_LOCKED_CODE: Final[int] = 50083


def validate_rotation_name(*, name: object) -> str:
    """Validates and single-line normalizes a required rotation display name (1-50 chars)."""
    if not isinstance(name, str):
        raise RotationError.name_missing()
    normalized = normalize_single_line(text=name)
    if normalized is None:
        raise RotationError.name_missing()
    if len(normalized) > PARTY_NAME_MAX_LENGTH:
        raise RotationError.name_too_long(max_length=PARTY_NAME_MAX_LENGTH)
    return normalized


def validate_rotation_alias(*, alias: object, allow_reserved: bool = False) -> str:
    """Validates and lowercases a rotation alias (`^[a-z0-9_-]{1,8}$`), rejecting reserved keywords by default."""
    if not isinstance(alias, str):
        raise RotationError.alias_missing(max_length=PARTY_ALIAS_MAX_LENGTH)
    normalized = alias.strip().lower()
    if not normalized:
        raise RotationError.alias_missing(max_length=PARTY_ALIAS_MAX_LENGTH)
    if not _ROTATION_ALIAS_RE.fullmatch(normalized):
        raise RotationError.alias_invalid_format(alias=normalized, max_length=PARTY_ALIAS_MAX_LENGTH)
    if not allow_reserved and normalized in PARTY_RESERVED_ALIASES:
        raise RotationError.alias_reserved(alias=normalized)
    return normalized


def validate_rotation_access(*, access: object) -> PartyAccess:
    """Validates and normalizes a rotation access mode string or enum."""
    return validate_party_access(access=access)


def validate_rotation_description(*, description: object) -> str | None:
    """Validates and single-line normalizes an optional rotation description (max 50 chars)."""
    if description is None:
        return None
    if not isinstance(description, str):
        raise ValueError("description must be a string or None")
    normalized = normalize_single_line(text=description)
    if normalized is None:
        return None
    if len(normalized) > PARTY_DESCRIPTION_MAX_LENGTH:
        raise RotationError.description_too_long(max_length=PARTY_DESCRIPTION_MAX_LENGTH)
    return normalized


def _validate_guild_id(*, guild_id: int) -> None:
    """Checks that `guild_id` is a valid positive Discord snowflake."""
    if isinstance(guild_id, bool) or not isinstance(guild_id, int) or guild_id <= 0 or guild_id > MAX_BIGINT:
        raise ValueError(f"guild_id must be a positive Discord snowflake, got {guild_id!r}")


def _unwrap_channel(*, channel: object) -> object:
    """Resolves `AppCommandChannel` / `AppCommandThread` wrappers to full cached channels when available."""
    resolve_fn = getattr(channel, "resolve", None)
    if callable(resolve_fn):
        resolved = resolve_fn()
        if resolved is not None:
            return resolved
    return channel


def _extract_channel_guild_ids(*, channel: object) -> tuple[int, ...]:
    """Reads available integer guild IDs from `channel.guild_id` and `channel.guild.id`."""
    guild_ids: list[int] = []
    raw_guild_id = getattr(channel, "guild_id", None)
    if isinstance(raw_guild_id, int) and not isinstance(raw_guild_id, bool):
        guild_ids.append(raw_guild_id)
    guild_obj = getattr(channel, "guild", None)
    guild_obj_id = getattr(guild_obj, "id", None) if guild_obj is not None else None
    if isinstance(guild_obj_id, int) and not isinstance(guild_obj_id, bool):
        guild_ids.append(guild_obj_id)
    return tuple(guild_ids)


def _is_thread_channel_type(*, channel_type: discord.ChannelType) -> bool:
    """Returns True for public or private Discord thread types."""
    return channel_type in (discord.ChannelType.public_thread, discord.ChannelType.private_thread)


def _check_bot_channel_permissions(
    *,
    channel: object,
    channel_id: int,
    channel_type: discord.ChannelType,
    guild: discord.Guild | None,
) -> None:
    """Verifies the bot can view and send messages (or thread messages) in `channel` when role data is available."""
    resolved_guild = guild if guild is not None else getattr(channel, "guild", None)
    bot_member = getattr(resolved_guild, "me", None) if resolved_guild is not None else None
    permissions_for = getattr(channel, "permissions_for", None)
    if bot_member is None or not callable(permissions_for):
        return

    perms = permissions_for(bot_member)
    missing: list[str] = []
    if getattr(perms, "view_channel", None) is False:
        missing.append("view_channel")
    if channel_type is discord.ChannelType.text:
        if getattr(perms, "send_messages", None) is False:
            missing.append("send_messages")
    elif getattr(perms, "send_messages_in_threads", None) is False:
        missing.append("send_messages_in_threads")

    if missing:
        raise RotationError.channel_missing_permissions(
            channel_id=channel_id,
            missing_permissions=tuple(missing),
        )


def validate_rotation_channel(
    *,
    channel: object | None,
    guild_id: int,
    guild: discord.Guild | None = None,
) -> int:
    """Validates a Discord text channel or unlocked thread for a rotation and returns its ID."""
    _validate_guild_id(guild_id=guild_id)
    if channel is None:
        raise RotationError.channel_invalid_type()

    resolved = _unwrap_channel(channel=channel)
    channel_id = getattr(resolved, "id", None)
    if isinstance(channel_id, bool) or not isinstance(channel_id, int) or channel_id <= 0 or channel_id > MAX_BIGINT:
        raise RotationError.channel_invalid_type()

    channel_guild_ids = _extract_channel_guild_ids(channel=resolved)
    if not channel_guild_ids or any(gid != guild_id for gid in channel_guild_ids):
        raise RotationError.channel_invalid_type(channel_id=channel_id)

    channel_type = getattr(resolved, "type", None)
    if not isinstance(channel_type, discord.ChannelType) or channel_type not in ALLOWED_PARTY_CHANNEL_TYPES:
        raise RotationError.channel_invalid_type(channel_id=channel_id)

    if _is_thread_channel_type(channel_type=channel_type) and getattr(resolved, "locked", False) is True:
        raise RotationError.channel_locked(channel_id=channel_id)

    _check_bot_channel_permissions(
        channel=resolved,
        channel_id=channel_id,
        channel_type=channel_type,
        guild=guild,
    )
    return channel_id


async def resolve_rotation_channel(
    *,
    ctx: GuildContext,
    channel_id: int,
) -> discord.abc.GuildChannel | discord.Thread:
    """Resolves a bound rotation channel or thread from cache first, falling back to REST for archived threads."""
    _validate_guild_id(guild_id=ctx.guild_id)
    if isinstance(channel_id, bool) or not isinstance(channel_id, int) or channel_id <= 0 or channel_id > MAX_BIGINT:
        raise RotationError.channel_invalid_type()

    guild = ctx.guild if ctx.guild is not None else (ctx.bot.get_guild(ctx.guild_id) if ctx.bot is not None else None)

    resolved: object | None = None
    get_channel_or_thread = getattr(guild, "get_channel_or_thread", None) if guild is not None else None
    if callable(get_channel_or_thread):
        resolved = get_channel_or_thread(channel_id)

    if resolved is None:
        fetch_channel = getattr(ctx.bot, "fetch_channel", None) if ctx.bot is not None else None
        if not callable(fetch_channel) and guild is not None:
            fetch_channel = getattr(guild, "fetch_channel", None)

        if callable(fetch_channel):
            try:
                resolved = await fetch_channel(channel_id)
            except discord.NotFound as err:
                raise RotationError.channel_not_found(channel_id=channel_id) from err
            except discord.Forbidden as err:
                raise RotationError.channel_missing_permissions(
                    channel_id=channel_id,
                    missing_permissions=("view_channel",),
                ) from err
            except discord.HTTPException as err:
                if err.code == _DISCORD_UNKNOWN_CHANNEL_CODE:
                    raise RotationError.channel_not_found(channel_id=channel_id) from err
                if err.code in (_DISCORD_MISSING_ACCESS_CODE, _DISCORD_MISSING_PERMISSIONS_CODE):
                    raise RotationError.channel_missing_permissions(
                        channel_id=channel_id,
                        missing_permissions=("view_channel",),
                    ) from err
                if err.code == _DISCORD_THREAD_LOCKED_CODE:
                    raise RotationError.channel_locked(channel_id=channel_id) from err
                raise

    if resolved is None:
        raise RotationError.channel_not_found(channel_id=channel_id)

    validate_rotation_channel(channel=resolved, guild_id=ctx.guild_id, guild=guild)
    return resolved  # type: ignore[return-value]


async def validate_or_resolve_rotation_channel(
    *,
    ctx: GuildContext,
    channel: object | None,
) -> int:
    """Validates `channel`, fetching uncached/archived threads via REST when permissions cannot be checked locally."""
    unwrapped = _unwrap_channel(channel=channel) if channel is not None else None
    channel_id = validate_rotation_channel(channel=unwrapped, guild_id=ctx.guild_id, guild=ctx.guild)
    if not callable(getattr(unwrapped, "permissions_for", None)) and (ctx.guild is not None or ctx.bot is not None):
        await resolve_rotation_channel(ctx=ctx, channel_id=channel_id)
    return channel_id


def validate_rotation_create_precheck(
    *,
    guild_id: int,
    actor: discord.User | discord.Member,
    channel: object | None,
    guild: discord.Guild | None = None,
) -> int:
    """Performs zero-DB admin, channel/thread, and cached channel-binding checks before `CreateRotationModal`."""
    _validate_guild_id(guild_id=guild_id)
    cached_config = peek_cached_server_config(server_id=guild_id)
    if cached_config is not None and not is_server_admin(user=actor, admin_role_ids=cached_config.admin_role_ids):
        raise AdminPermissionError()

    channel_id = validate_rotation_channel(channel=channel, guild_id=guild_id, guild=guild)
    found, binding = lookup_cached_channel_binding(server_id=guild_id, channel_id=channel_id)
    if found and binding is not None:
        raise RotationError.channel_already_bound(
            channel_id=channel_id,
            conflict_alias=binding.alias,
            conflict_party_kind=binding.party_kind,
        )
    return channel_id


def validate_rotation_bound_channel_precheck(
    *,
    guild_id: int,
    channel_id: int | None,
    action: str,
) -> CachedChannelBinding | None:
    """Performs a zero-DB check against the channel-binding cache before opening a bound-channel modal."""
    _validate_guild_id(guild_id=guild_id)
    if channel_id is None or isinstance(channel_id, bool) or not isinstance(channel_id, int) or channel_id <= 0:
        raise RotationError.channel_not_bound(channel_id=None, action=action)
    if channel_id > MAX_BIGINT:
        raise RotationError.channel_not_bound(channel_id=None, action=action)

    found, binding = lookup_cached_channel_binding(server_id=guild_id, channel_id=channel_id)
    if found:
        if binding is None or not binding.is_rotation:
            raise RotationError.channel_not_bound(channel_id=channel_id, action=action)
        return binding
    return None


def _ensure_guild_member_target(*, target: object, guild_id: int) -> int:
    """Verifies `target` is a `discord.Member` belonging to `guild_id` and returns its user ID."""
    if not isinstance(target, discord.Member):
        raw_id = getattr(target, "id", None)
        if isinstance(raw_id, int) and not isinstance(raw_id, bool):
            raise RotationError.member_not_found(user_id=raw_id)
        raise TypeError("targets must contain discord.Member instances")
    target_guild_id = getattr(getattr(target, "guild", None), "id", None)
    if isinstance(target_guild_id, int) and not isinstance(target_guild_id, bool) and target_guild_id != guild_id:
        raise RotationError.member_not_found(user_id=target.id)
    return target.id


def resolve_rotation_guild_member_targets(
    *,
    targets: Sequence[discord.Member],
    guild_id: int,
    action: str,
) -> tuple[tuple[int, ...], dict[int, discord.Member]]:
    """Validates and deduplicates non-bot `discord.Member` targets belonging to `guild_id`."""
    if not targets:
        raise ValueError("targets must contain at least one target")

    deduped_ids: list[int] = []
    targets_by_id: dict[int, discord.Member] = {}
    seen_ids: set[int] = set()
    for target in targets:
        target_id = _ensure_guild_member_target(target=target, guild_id=guild_id)
        if is_bot_or_system_user(target):
            raise RotationError.bot_target(user=target, action=action)
        if target_id not in seen_ids:
            seen_ids.add(target_id)
            deduped_ids.append(target_id)
            targets_by_id[target_id] = target
    return tuple(deduped_ids), targets_by_id
