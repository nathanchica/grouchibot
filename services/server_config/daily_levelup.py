from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Final, assert_never

import discord
from pydantic import TypeAdapter, ValidationError

from data.daily_levelup.constants import (
    DAILY_LEVELUP_MAX_ALLOWED_ROLES,
    DAILY_LEVELUP_MESSAGE_MAX_LENGTH,
)
from data.daily_levelup.models import ServerDailyLevelupConfig
from data.daily_levelup.mutations import delete_daily_levelup_config, update_daily_levelup_config
from data.daily_levelup.queries import get_daily_levelup_config
from data.daily_levelup.validators import ClearableDailyLevelupMessage, DailyLevelupFieldErrorType
from services.classicrank.daily_levelup_types import DailyLevelupPreview
from services.classicrank.daily_levelups import (
    DAILY_LEVELUP_REQUIRED_PERMISSIONS,
    build_daily_levelup_preview,
)
from services.common import (
    extract_int_ctx,
    map_pydantic_validation_error,
    resolve_now,
    validate_field_with_adapter,
)
from services.context import GuildContext
from services.server_config.common import normalize_role_ids
from services.server_config.errors import ServerConfigError
from utils.discord import resolve_guild_channel, validate_guild_channel_selection
from utils.perms import get_missing_channel_permissions
from utils.types import UNSET, UnsetType

ALLOWED_DAILY_LEVELUP_CHANNEL_TYPES: Final[tuple[discord.ChannelType, ...]] = (
    discord.ChannelType.text,
    discord.ChannelType.news,
    discord.ChannelType.public_thread,
    discord.ChannelType.private_thread,
    discord.ChannelType.news_thread,
)
_DAILY_LEVELUP_MESSAGE_ADAPTER: Final[TypeAdapter[str | None]] = TypeAdapter(ClearableDailyLevelupMessage)


class DailyLevelupConfigStatus(StrEnum):
    """Activation state for a server's daily level-up announcement configuration."""

    ACTIVE = "active"
    MISSING_ROLES = "missing_roles"
    MISSING_CHANNEL = "missing_channel"
    DISABLED = "disabled"


@dataclass(frozen=True, slots=True)
class DailyLevelupChannelUpdateResult:
    """Updated daily level-up configuration paired with any missing bot permissions on the channel."""

    config: ServerDailyLevelupConfig
    missing_permissions: tuple[str, ...] = ()


def _resolve_cached_permission_channel(
    *,
    guild: discord.Guild | None,
    channel: object | None,
    channel_id: int | None,
) -> object | None:
    """Resolves a live channel/thread carrying `permissions_for` from `channel` or `guild` cache."""
    if channel is not None:
        if callable(getattr(channel, "permissions_for", None)):
            return channel
        # ChannelSelect returns AppCommandChannel/AppCommandThread stubs; try resolving cached channel first.
        resolve_fn = getattr(channel, "resolve", None)
        if callable(resolve_fn):
            resolved = resolve_fn()
            if resolved is not None and callable(getattr(resolved, "permissions_for", None)):
                return resolved

    if guild is None or channel_id is None:
        return None
    get_channel_or_thread = getattr(guild, "get_channel_or_thread", None)
    if callable(get_channel_or_thread):
        cached = get_channel_or_thread(channel_id)
        if cached is not None:
            return cached
    get_channel = getattr(guild, "get_channel", None)
    return get_channel(channel_id) if callable(get_channel) else None


def resolve_daily_levelup_status(*, config: ServerDailyLevelupConfig | None) -> DailyLevelupConfigStatus:
    """Returns whether daily level-up posting is active, incomplete, or disabled."""
    if config is None:
        return DailyLevelupConfigStatus.DISABLED
    has_channel = config.channel_id is not None
    has_roles = bool(config.allowed_role_ids)
    if has_channel and has_roles:
        return DailyLevelupConfigStatus.ACTIVE
    if has_channel:
        return DailyLevelupConfigStatus.MISSING_ROLES
    if has_roles:
        return DailyLevelupConfigStatus.MISSING_CHANNEL
    return DailyLevelupConfigStatus.DISABLED


def is_daily_levelup_channel_cached(*, guild: discord.Guild | None, channel_id: int | None) -> bool:
    """Returns True when `channel_id` is currently available in `guild`'s channel/thread cache."""
    return _resolve_cached_permission_channel(guild=guild, channel=None, channel_id=channel_id) is not None


def get_daily_levelup_missing_channel_permissions(
    *,
    guild: discord.Guild | None,
    channel_id: int | None,
    channel: object | None = None,
) -> tuple[str, ...]:
    """Returns any required posting permissions the bot lacks in the configured daily level-up channel."""
    if channel_id is None and channel is None:
        return ()
    target = _resolve_cached_permission_channel(guild=guild, channel=channel, channel_id=channel_id)
    if target is None:
        return ()
    return get_missing_channel_permissions(
        guild=guild,
        channel=target,
        required_permissions=DAILY_LEVELUP_REQUIRED_PERMISSIONS,
    )


async def resolve_daily_levelup_missing_channel_permissions(
    *,
    guild: discord.Guild | None,
    channel_id: int | None,
    channel: object | None = None,
) -> tuple[str, ...]:
    """Resolves missing bot permissions for a daily level-up channel using cache first, then REST."""
    if channel_id is None and channel is None:
        return ()

    # Step 1: Check cached channel/thread objects first so normal channels avoid REST calls.
    resolved_channel = _resolve_cached_permission_channel(
        guild=guild,
        channel=channel,
        channel_id=channel_id,
    )
    # Step 2: Fall back to REST resolution for uncached private or archived threads.
    if resolved_channel is None and guild is not None and channel_id is not None:
        resolution = await resolve_guild_channel(
            guild=guild,
            channel_id=channel_id,
            require_messageable=False,
        )
        if resolution.is_ok:
            resolved_channel = resolution.channel

    # Step 3: Evaluate required posting permissions on the resolved channel, if reachable.
    if resolved_channel is None:
        return ()
    return get_missing_channel_permissions(
        guild=guild,
        channel=resolved_channel,
        required_permissions=DAILY_LEVELUP_REQUIRED_PERMISSIONS,
    )


def validate_daily_levelup_channel(*, channel: object | None, guild_id: int) -> int | None:
    """Validates a Discord channel or thread for daily level-up posts and returns its ID, or None."""
    result = validate_guild_channel_selection(
        channel=channel,
        guild_id=guild_id,
        allowed_types=ALLOWED_DAILY_LEVELUP_CHANNEL_TYPES,
    )
    if not result.is_valid:
        raise ServerConfigError.daily_levelup_channel_invalid(channel_id=result.channel_id)
    return result.channel_id


def _map_daily_levelup_field_error(
    *,
    error_type: DailyLevelupFieldErrorType,
    ctx: Mapping[str, object],
) -> ServerConfigError:
    """Maps one structured daily level-up field error type into a `ServerConfigError`."""
    match error_type:
        case DailyLevelupFieldErrorType.MESSAGE_TOO_LONG:
            return ServerConfigError.daily_levelup_message_too_long(
                max_length=extract_int_ctx(ctx=ctx, key="max_length", default=DAILY_LEVELUP_MESSAGE_MAX_LENGTH)
            )
        case _:
            assert_never(error_type)


def _map_daily_levelup_error_entry(raw_type: str, ctx: Mapping[str, object]) -> ServerConfigError | None:
    try:
        field_error_type = DailyLevelupFieldErrorType(raw_type)
    except ValueError:
        return None
    return _map_daily_levelup_field_error(error_type=field_error_type, ctx=ctx)


def map_daily_levelup_validation_error(*, error: ValidationError) -> tuple[ServerConfigError, ...] | None:
    """Translates user-facing daily level-up `ValidationError` entries, or returns `None` on caller bugs."""
    return map_pydantic_validation_error(error=error, map_entry=_map_daily_levelup_error_entry)


def validate_daily_levelup_message(*, raw_message: str | None) -> str | None:
    """Normalizes a custom daily level-up message; blank input clears to None and long input raises."""
    return validate_field_with_adapter(
        adapter=_DAILY_LEVELUP_MESSAGE_ADAPTER,
        value=raw_message,
        map_error=lambda err: map_daily_levelup_validation_error(error=err),
    )


async def get_server_daily_levelup_config(*, ctx: GuildContext) -> ServerDailyLevelupConfig | None:
    """Loads the server's persisted daily level-up configuration, or None when unconfigured."""
    return await get_daily_levelup_config(server_id=ctx.guild_id)


async def update_daily_levelup_channel(
    *,
    ctx: GuildContext,
    channel: object | None,
) -> DailyLevelupChannelUpdateResult:
    """Validates and persists the daily level-up announcement channel, checking bot permissions."""
    validated_channel_id = validate_daily_levelup_channel(channel=channel, guild_id=ctx.guild_id)
    updated_config = await update_daily_levelup_config(
        server_id=ctx.guild_id,
        curr_time=resolve_now(curr_time=ctx.curr_time),
        channel_id=validated_channel_id,
    )
    if validated_channel_id is None:
        return DailyLevelupChannelUpdateResult(config=updated_config, missing_permissions=())

    missing_permissions = await resolve_daily_levelup_missing_channel_permissions(
        guild=ctx.guild,
        channel_id=validated_channel_id,
        channel=channel,
    )
    return DailyLevelupChannelUpdateResult(
        config=updated_config,
        missing_permissions=missing_permissions,
    )


async def update_daily_levelup_allowed_roles(
    *,
    ctx: GuildContext,
    proposed_role_ids: Iterable[int | str],
) -> ServerDailyLevelupConfig:
    """Validates and persists the allowlisted role IDs for daily level-up announcements."""
    # @everyone is intentionally permitted here so servers can opt in all guild members.
    role_ids = normalize_role_ids(role_ids=proposed_role_ids)
    if len(role_ids) > DAILY_LEVELUP_MAX_ALLOWED_ROLES:
        raise ServerConfigError.daily_levelup_too_many_roles(max_roles=DAILY_LEVELUP_MAX_ALLOWED_ROLES)
    return await update_daily_levelup_config(
        server_id=ctx.guild_id,
        curr_time=resolve_now(curr_time=ctx.curr_time),
        allowed_role_ids=role_ids,
    )


async def update_daily_levelup_message(
    *,
    ctx: GuildContext,
    message: str | None,
) -> ServerDailyLevelupConfig:
    """Validates and persists the custom daily level-up announcement message (or clears to default)."""
    cleaned_message = validate_daily_levelup_message(raw_message=message)
    return await update_daily_levelup_config(
        server_id=ctx.guild_id,
        curr_time=resolve_now(curr_time=ctx.curr_time),
        message=cleaned_message,
    )


async def reset_daily_levelup_config(*, ctx: GuildContext) -> ServerDailyLevelupConfig | None:
    """Deletes the server's daily level-up configuration without touching core `server_configs`."""
    return await delete_daily_levelup_config(server_id=ctx.guild_id)


async def preview_daily_levelup_config(
    *,
    ctx: GuildContext,
    member: object,
    config: ServerDailyLevelupConfig | UnsetType | None = UNSET,
) -> DailyLevelupPreview | None:
    """Renders an admin-only ephemeral daily level-up preview without recording a daily post."""
    if ctx.guild is None:
        raise ValueError("GuildContext.guild is required to preview daily level-up announcements")
    resolved_config = (
        await get_daily_levelup_config(server_id=ctx.guild_id) if isinstance(config, UnsetType) else config
    )
    return await build_daily_levelup_preview(
        guild=ctx.guild,
        member=member,
        config=resolved_config,
        curr_time=resolve_now(curr_time=ctx.curr_time),
    )
