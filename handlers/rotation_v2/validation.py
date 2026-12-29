"""Discord channel, thread, permission, and member-target validation for rotation v2 handlers."""

from typing import Final

import discord

from data.common.validators import validate_positive_snowflake
from data.rotation_v2.cache import get_rotation_channel_cache
from data.rotation_v2.protocols import RotationChannelCacheProtocol
from data.rotation_v2.types import CachedRotationChannelBinding
from data.server_config.cache import peek_cached_server_config
from services.errors import AdminPermissionError
from services.party.types import ALLOWED_PARTY_CHANNEL_TYPES
from services.rotation_v2.constants import RotationStopReason
from services.rotation_v2.errors import RotationV2ServiceError
from utils.discord import GuildChannelStatus, channel_belongs_to_guild, is_thread_channel, resolve_guild_channel
from utils.perms import get_missing_channel_permissions, is_server_admin
from utils.user import is_bot_or_system_user
from utils.validation import is_strict_int
from views.rotation_v2.formatting.errors import format_rotation_missing_permissions

DISCORD_UNKNOWN_CHANNEL_CODE: Final[int] = 10003
DISCORD_MISSING_ACCESS_CODE: Final[int] = 50001
DISCORD_MISSING_PERMISSIONS_CODE: Final[int] = 50013
DISCORD_THREAD_LOCKED_CODE: Final[int] = 50083
UNREACHABLE_CHANNEL_ERROR_CODES: Final[frozenset[int]] = frozenset(
    {
        DISCORD_UNKNOWN_CHANNEL_CODE,
        DISCORD_MISSING_ACCESS_CODE,
        DISCORD_MISSING_PERMISSIONS_CODE,
        DISCORD_THREAD_LOCKED_CODE,
    }
)


class RotationDiscordValidationError(Exception):
    """User-facing validation error raised for Discord channel, permission, or target checks."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


def _unwrap_channel(*, channel: object) -> object:
    """Resolves `AppCommandChannel` / `AppCommandThread` wrappers to cached full channels when available."""
    resolve_fn = getattr(channel, "resolve", None)
    if callable(resolve_fn):
        resolved = resolve_fn()
        if resolved is not None:
            return resolved
    return channel


def _check_bot_channel_permissions(
    *,
    channel: object,
    channel_id: int,
    guild: discord.Guild | None,
) -> None:
    """Verifies the bot can view and send messages (or thread messages) when permission data is available."""
    missing = get_missing_channel_permissions(
        guild=guild,
        channel=channel,
        required_permissions=("view_channel", "send_messages"),
    )
    if missing:
        labels = format_rotation_missing_permissions(permissions=missing)
        raise RotationDiscordValidationError(f"I need the following permissions in <#{channel_id}>: {labels}.")


def _format_missing_view_permission_error(*, channel_id: int) -> RotationDiscordValidationError:
    labels = format_rotation_missing_permissions(permissions=("view_channel",))
    return RotationDiscordValidationError(f"I need the following permissions in <#{channel_id}>: {labels}.")


def _resolve_channel_cache(
    *,
    channel_cache: RotationChannelCacheProtocol | None,
) -> RotationChannelCacheProtocol:
    return channel_cache if channel_cache is not None else get_rotation_channel_cache()


def validate_rotation_channel(
    *,
    channel: object | None,
    guild_id: int,
    guild: discord.Guild | None = None,
) -> int:
    """Validates a Discord text channel or unlocked thread for a rotation and returns its ID."""
    validate_positive_snowflake(value=guild_id, field_name="guild_id")
    if channel is None:
        raise RotationDiscordValidationError("Please choose a text channel or unlocked thread in this server.")

    resolved = _unwrap_channel(channel=channel)
    channel_id = getattr(resolved, "id", None)
    if not is_strict_int(channel_id) or channel_id <= 0:
        raise RotationDiscordValidationError("Please choose a text channel or unlocked thread in this server.")

    if not channel_belongs_to_guild(channel=resolved, guild_id=guild_id, require_guild_id=True):
        raise RotationDiscordValidationError("Please choose a text channel or unlocked thread in this server.")

    channel_type = getattr(resolved, "type", None)
    if not isinstance(channel_type, discord.ChannelType) or channel_type not in ALLOWED_PARTY_CHANNEL_TYPES:
        raise RotationDiscordValidationError(f"<#{channel_id}> must be a text channel or unlocked thread.")

    if is_thread_channel(channel=resolved) and getattr(resolved, "locked", False) is True:
        raise RotationDiscordValidationError(f"<#{channel_id}> is locked. Unlock the thread or choose another channel.")

    _check_bot_channel_permissions(
        channel=resolved,
        channel_id=channel_id,
        guild=guild,
    )
    return channel_id


async def resolve_rotation_channel(
    *,
    bot: discord.Client | None,
    guild: discord.Guild | None,
    guild_id: int,
    channel_id: int,
) -> discord.abc.GuildChannel | discord.Thread:
    """Resolves a bound rotation channel or thread from cache first, falling back to REST for archived threads."""
    validate_positive_snowflake(value=guild_id, field_name="guild_id")
    if not is_strict_int(channel_id) or channel_id <= 0:
        raise RotationDiscordValidationError("Please choose a text channel or unlocked thread in this server.")

    resolution = await resolve_guild_channel(
        guild=guild,
        channel_id=channel_id,
        bot=bot,
        guild_id=guild_id,
        require_messageable=False,
        require_guild_id=True,
    )
    if resolution.status is GuildChannelStatus.OK and resolution.channel is not None:
        validate_rotation_channel(channel=resolution.channel, guild_id=guild_id, guild=guild)
        return resolution.channel  # type: ignore[return-value]

    if resolution.status is GuildChannelStatus.NOT_FOUND:
        raise RotationDiscordValidationError(f"Channel <#{channel_id}> no longer exists.") from resolution.error
    if resolution.status is GuildChannelStatus.FORBIDDEN:
        raise _format_missing_view_permission_error(channel_id=channel_id) from resolution.error
    if resolution.status in (GuildChannelStatus.WRONG_GUILD, GuildChannelStatus.NOT_MESSAGEABLE):
        raise RotationDiscordValidationError(
            f"<#{channel_id}> must be a text channel or unlocked thread in this server."
        )
    if resolution.status is GuildChannelStatus.INVALID_DATA:
        assert resolution.error is not None
        raise resolution.error

    err = resolution.error
    if isinstance(err, discord.HTTPException):
        if err.code == DISCORD_UNKNOWN_CHANNEL_CODE:
            raise RotationDiscordValidationError(f"Channel <#{channel_id}> no longer exists.") from err
        if err.code in (DISCORD_MISSING_ACCESS_CODE, DISCORD_MISSING_PERMISSIONS_CODE):
            raise _format_missing_view_permission_error(channel_id=channel_id) from err
        if err.code == DISCORD_THREAD_LOCKED_CODE:
            raise RotationDiscordValidationError(
                f"<#{channel_id}> is locked. Unlock the thread or choose another channel."
            ) from err
        raise err
    raise RotationDiscordValidationError(f"Channel <#{channel_id}> no longer exists.")


async def validate_or_resolve_rotation_channel(
    *,
    bot: discord.Client | None,
    guild: discord.Guild | None,
    guild_id: int,
    channel: object | None,
) -> int:
    """Validates `channel`, falling back to REST when local permission inspection is unavailable."""
    unwrapped = _unwrap_channel(channel=channel) if channel is not None else None
    channel_id = validate_rotation_channel(channel=unwrapped, guild_id=guild_id, guild=guild)
    if not callable(getattr(unwrapped, "permissions_for", None)) and (guild is not None or bot is not None):
        await resolve_rotation_channel(bot=bot, guild=guild, guild_id=guild_id, channel_id=channel_id)
    return channel_id


def validate_rotation_create_precheck(
    *,
    guild_id: int,
    actor: discord.User | discord.Member,
    channel: object | None,
    guild: discord.Guild | None = None,
    channel_cache: RotationChannelCacheProtocol | None = None,
) -> int:
    """Performs zero-DB admin, channel, and cached binding checks before opening `CreateRotationModal`."""
    validate_positive_snowflake(value=guild_id, field_name="guild_id")
    # Fast-reject non-admins when server config is already cached; the service re-checks authoritatively on submit.
    cached_config = peek_cached_server_config(server_id=guild_id)
    if cached_config is not None and not is_server_admin(user=actor, admin_role_ids=cached_config.admin_role_ids):
        raise AdminPermissionError()

    channel_id = validate_rotation_channel(channel=channel, guild_id=guild_id, guild=guild)
    cache = _resolve_channel_cache(channel_cache=channel_cache)
    found, binding = cache.lookup_binding(server_id=guild_id, channel_id=channel_id)
    if found and binding is not None:
        raise RotationV2ServiceError.channel_already_bound(
            channel_id=channel_id,
            conflict_alias=binding.alias,
        )
    return channel_id


def validate_rotation_bound_channel_precheck(
    *,
    guild_id: int,
    channel_id: int | None,
    action: str,
    channel_cache: RotationChannelCacheProtocol | None = None,
) -> CachedRotationChannelBinding | None:
    """Performs a zero-DB check against the v2 channel cache before opening a bound-channel modal."""
    validate_positive_snowflake(value=guild_id, field_name="guild_id")
    if not is_strict_int(channel_id) or channel_id <= 0:
        raise RotationDiscordValidationError("Could not determine which channel this command was run in.")

    cache = _resolve_channel_cache(channel_cache=channel_cache)
    found, binding = cache.lookup_binding(server_id=guild_id, channel_id=channel_id)
    if found:
        if binding is None:
            raise RotationV2ServiceError.channel_not_bound(channel_id=channel_id, action=action)
        return binding
    return None


def validate_rotation_member_target(
    *,
    target: object,
    guild_id: int,
    action: str,
) -> int:
    """Ensures `target` is a non-bot `discord.Member` belonging to `guild_id` and returns its ID."""
    if not isinstance(target, discord.Member):
        raise RotationDiscordValidationError("That user is not currently a member of this server.")
    target_guild_id = getattr(getattr(target, "guild", None), "id", None)
    if not is_strict_int(target_guild_id) or target_guild_id != guild_id:
        raise RotationDiscordValidationError("That user is not currently a member of this server.")
    if is_bot_or_system_user(target):
        action_label = action.replace("_", " ")
        raise RotationDiscordValidationError(f"Bots and system accounts cannot be used with `{action_label}`.")
    return target.id


def classify_channel_stop_reason(*, error: discord.HTTPException) -> RotationStopReason | None:
    """Maps a Discord channel HTTP failure into the corresponding auto-stop reason, if applicable."""
    if error.code == DISCORD_UNKNOWN_CHANNEL_CODE:
        return RotationStopReason.CHANNEL_DELETED
    if error.code == DISCORD_THREAD_LOCKED_CODE:
        return RotationStopReason.CHANNEL_LOCKED
    if error.code in (DISCORD_MISSING_ACCESS_CODE, DISCORD_MISSING_PERMISSIONS_CODE):
        return RotationStopReason.MISSING_PERMISSIONS
    if isinstance(error, discord.NotFound):
        return RotationStopReason.CHANNEL_DELETED
    if isinstance(error, discord.Forbidden):
        return RotationStopReason.MISSING_PERMISSIONS
    return None
