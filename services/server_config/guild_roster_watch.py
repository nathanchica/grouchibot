import logging
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Final

import discord

from data.classicrank.constants import (
    CLASSICRANK_DEFAULT_WORLD,
    CLASSICRANK_GUILD_NAME_MAX_LENGTH,
    CLASSICRANK_GUILD_NORMALIZED_NAME_MAX_LENGTH,
)
from data.classicrank.types import ClassicRankGuild
from data.classicrank.validators import (
    ClassicRankGuildPathNameError,
    normalize_classicrank_guild_name,
    normalize_classicrank_guild_name_key,
    normalize_classicrank_guild_path_name,
    normalize_classicrank_world,
)
from data.common.errors import DuplicateRecordError, GuildRosterWatchCapacityError
from data.guild_roster_watch.constants import GUILD_ROSTER_WATCH_MAX_GUILDS
from data.guild_roster_watch.models import ServerGuildRosterWatchConfig, ServerGuildRosterWatchGuild
from data.guild_roster_watch.mutations import (
    delete_guild_roster_watch_config,
    update_guild_roster_watch_config,
)
from data.guild_roster_watch.mutations import (
    register_watched_guild as persist_register_watched_guild,
)
from data.guild_roster_watch.mutations import (
    remove_watched_guild as delete_watched_guild,
)
from data.guild_roster_watch.queries import get_guild_roster_watch_config
from services.classicrank.client import (
    ClassicRankClient,
    get_classicrank_api_key,
    get_classicrank_client,
)
from services.classicrank.constants import CLASSICRANK_GUILD_CLOSE_MATCHES_MAX
from services.classicrank.errors import ClassicRankError, ClassicRankErrorCode
from services.common import resolve_now
from services.context import GuildContext
from services.server_config.common import (
    ALLOWED_ANNOUNCEMENT_CHANNEL_TYPES,
    get_cached_missing_channel_permissions,
    resolve_cached_permission_channel,
    resolve_missing_channel_permissions,
)
from services.server_config.errors import ServerConfigError
from utils.discord import validate_guild_channel_selection
from utils.lock import KeyedAsyncLock

logger = logging.getLogger(__name__)

GUILD_ROSTER_WATCH_WORLD: Final[str] = CLASSICRANK_DEFAULT_WORLD
# utils.perms.get_missing_channel_permissions maps send_messages to send_messages_in_threads for threads.
GUILD_ROSTER_WATCH_REQUIRED_PERMISSIONS: Final[tuple[str, ...]] = (
    "view_channel",
    "send_messages",
    "embed_links",
)
# Serialize concurrent guild roster watch mutations per server in-process before hitting DB locks.
DEFAULT_GUILD_ROSTER_WATCH_LOCKS: Final[KeyedAsyncLock[int]] = KeyedAsyncLock()


class GuildRosterWatchConfigStatus(StrEnum):
    """Activation state for a server's guild roster watch configuration."""

    ACTIVE = "active"
    MISSING_GUILDS = "missing_guilds"
    MISSING_CHANNEL = "missing_channel"
    DISABLED = "disabled"


@dataclass(frozen=True, slots=True)
class GuildRosterWatchChannelUpdateResult:
    """Updated guild roster watch config paired with any missing bot permissions on the channel."""

    config: ServerGuildRosterWatchConfig
    missing_permissions: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class FoundWatchedGuildRegistration:
    """Pre-validated guild registration matching a verified Windia guild on ClassicRank."""

    guild: ClassicRankGuild
    fetched_at: datetime


@dataclass(frozen=True, slots=True)
class NotFoundWatchedGuildRegistration:
    """Pre-validated guild registration where ClassicRank returned 404, with optional spelling suggestions."""

    query_name: str
    close_matches: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class UnavailableWatchedGuildRegistration:
    """Pre-validated guild registration where ClassicRank could not verify the guild right now."""

    query_name: str
    error_code: ClassicRankErrorCode


type PrepareRegisterWatchedGuildResult = (
    FoundWatchedGuildRegistration | NotFoundWatchedGuildRegistration | UnavailableWatchedGuildRegistration
)


@dataclass(frozen=True, slots=True)
class RegisterWatchedGuildResult:
    """Outcome of persisting a newly watched guild and its initial baseline snapshot."""

    config: ServerGuildRosterWatchConfig
    registered_guild: ServerGuildRosterWatchGuild


@dataclass(frozen=True, slots=True)
class RemoveWatchedGuildResult:
    """Outcome of removing a watched guild from a server's watch list."""

    config: ServerGuildRosterWatchConfig | None
    removed_guild: ServerGuildRosterWatchGuild | None

    @property
    def was_removed(self) -> bool:
        """Returns True when a matching watched guild was actually deleted."""
        return self.removed_guild is not None


def _check_watched_guild_registration_limits(
    *,
    existing_config: ServerGuildRosterWatchConfig | None,
    normalized_guild_key: str,
) -> None:
    """Rejects duplicate guild names (case-insensitive NFC) and enforces the per-server guild cap."""
    existing_guilds = existing_config.guilds if existing_config is not None else ()
    # Check duplicates before capacity so re-submitting an existing guild at 10/10 reports duplicate clearly.
    for row in existing_guilds:
        if row.world == GUILD_ROSTER_WATCH_WORLD and row.normalized_guild_name == normalized_guild_key:
            raise ServerConfigError.guild_roster_watch_guild_already_registered(guild_name=row.guild_name)
    if len(existing_guilds) >= GUILD_ROSTER_WATCH_MAX_GUILDS:
        raise ServerConfigError.guild_roster_watch_too_many_guilds(max_guilds=GUILD_ROSTER_WATCH_MAX_GUILDS)


async def _fetch_close_matches(
    *,
    client: ClassicRankClient,
    query_name: str,
    server_id: int,
) -> tuple[str, ...]:
    """Queries ClassicRank for up to 5 similar guild names after pacing past the prior 404 lookup."""
    try:
        # Pause between the failed guild fetch and the suggestion search to stay under 60 requests/min.
        await client.sleep_read_pace()
        result = await client.search_guild_matches(name=query_name, world=GUILD_ROSTER_WATCH_WORLD)
    except ClassicRankError as err:
        log_fn = logger.error if err.code is ClassicRankErrorCode.AUTH_FAILED else logger.warning
        log_fn(
            "ClassicRank guild close-match lookup failed (%s) for %r in server %s",
            err.code.value,
            query_name,
            server_id,
        )
        return ()
    return result.close_matches[:CLASSICRANK_GUILD_CLOSE_MATCHES_MAX]


def is_guild_roster_watch_enabled(*, api_key: str | None = None) -> bool:
    """Returns True when a ClassicRank API read key is configured for guild roster watch."""
    return get_classicrank_api_key(api_key=api_key) is not None


def ensure_guild_roster_watch_enabled(*, api_key: str | None = None) -> None:
    """Raises `ServerConfigError` (`GUILD_ROSTER_WATCH_DISABLED`) when no ClassicRank API key is set."""
    if not is_guild_roster_watch_enabled(api_key=api_key):
        raise ServerConfigError.guild_roster_watch_disabled()


def resolve_guild_roster_watch_status(*, config: ServerGuildRosterWatchConfig | None) -> GuildRosterWatchConfigStatus:
    """Returns whether guild roster watch is active, incomplete, or disabled for a server."""
    if config is None:
        return GuildRosterWatchConfigStatus.DISABLED
    has_channel = config.channel_id is not None
    has_guilds = bool(config.guilds)
    if has_channel and has_guilds:
        return GuildRosterWatchConfigStatus.ACTIVE
    if has_channel:
        return GuildRosterWatchConfigStatus.MISSING_GUILDS
    if has_guilds:
        return GuildRosterWatchConfigStatus.MISSING_CHANNEL
    return GuildRosterWatchConfigStatus.DISABLED


def is_guild_roster_watch_channel_cached(*, guild: discord.Guild | None, channel_id: int | None) -> bool:
    """Returns True when `channel_id` is currently available in `guild`'s channel/thread cache."""
    return resolve_cached_permission_channel(guild=guild, channel=None, channel_id=channel_id) is not None


def get_guild_roster_watch_missing_channel_permissions(
    *,
    guild: discord.Guild | None,
    channel_id: int | None,
    channel: object | None = None,
) -> tuple[str, ...]:
    """Returns any required posting permissions the bot lacks in the configured watch channel."""
    return get_cached_missing_channel_permissions(
        guild=guild,
        channel_id=channel_id,
        required_permissions=GUILD_ROSTER_WATCH_REQUIRED_PERMISSIONS,
        channel=channel,
    )


async def resolve_guild_roster_watch_missing_channel_permissions(
    *,
    guild: discord.Guild | None,
    channel_id: int | None,
    channel: object | None = None,
) -> tuple[str, ...]:
    """Resolves missing bot permissions for a watch channel using cache first, then REST."""
    return await resolve_missing_channel_permissions(
        guild=guild,
        channel_id=channel_id,
        required_permissions=GUILD_ROSTER_WATCH_REQUIRED_PERMISSIONS,
        channel=channel,
    )


def validate_guild_roster_watch_channel(*, channel: object | None, guild_id: int) -> int | None:
    """Validates a Discord channel or thread for guild roster watch posts and returns its ID, or None."""
    result = validate_guild_channel_selection(
        channel=channel,
        guild_id=guild_id,
        allowed_types=ALLOWED_ANNOUNCEMENT_CHANNEL_TYPES,
    )
    if not result.is_valid:
        raise ServerConfigError.guild_roster_watch_channel_invalid(channel_id=result.channel_id)
    return result.channel_id


def validate_watched_guild_name(*, raw_name: object) -> str:
    """Validates and NFC-normalizes a Windia guild name for ClassicRank URL-path lookups."""
    if raw_name is None:
        raise ServerConfigError.guild_roster_watch_guild_name_missing()
    if not isinstance(raw_name, str):
        raise TypeError("raw_name must be a string or None")

    try:
        return normalize_classicrank_guild_path_name(raw_name=raw_name)
    except ClassicRankGuildPathNameError as err:
        if err.reason == "empty":
            raise ServerConfigError.guild_roster_watch_guild_name_missing() from err
        if err.reason == "too_long":
            raise ServerConfigError.guild_roster_watch_guild_name_too_long(
                max_length=CLASSICRANK_GUILD_NAME_MAX_LENGTH
            ) from err
        raise ServerConfigError.guild_roster_watch_guild_name_invalid(raw_value=err.name) from err


def validate_removable_watched_guild_name(*, raw_name: object) -> str:
    """Validates a guild name for removal using permissive rules matching `RemoveWatchedGuildInput`."""
    if raw_name is None:
        raise ServerConfigError.guild_roster_watch_guild_name_missing()
    if not isinstance(raw_name, str):
        raise TypeError("raw_name must be a string or None")

    normalized = normalize_classicrank_guild_name(name=raw_name)
    if normalized is None:
        raise ServerConfigError.guild_roster_watch_guild_name_missing()
    if (
        len(normalized) > CLASSICRANK_GUILD_NAME_MAX_LENGTH
        or len(normalize_classicrank_guild_name_key(name=normalized)) > CLASSICRANK_GUILD_NORMALIZED_NAME_MAX_LENGTH
    ):
        raise ServerConfigError.guild_roster_watch_guild_name_too_long(max_length=CLASSICRANK_GUILD_NAME_MAX_LENGTH)
    return normalized


async def get_server_guild_roster_watch_config(*, ctx: GuildContext) -> ServerGuildRosterWatchConfig | None:
    """Loads the server's persisted guild roster watch configuration, or None when unconfigured."""
    return await get_guild_roster_watch_config(server_id=ctx.guild_id)


async def update_guild_roster_watch_channel(
    *,
    ctx: GuildContext,
    channel: object | None,
    locks: KeyedAsyncLock[int] = DEFAULT_GUILD_ROSTER_WATCH_LOCKS,
) -> GuildRosterWatchChannelUpdateResult:
    """Validates and persists the guild roster watch announcement channel, checking bot permissions."""
    ensure_guild_roster_watch_enabled()
    validated_channel_id = validate_guild_roster_watch_channel(channel=channel, guild_id=ctx.guild_id)

    # Lock only around the DB write so REST permission checks never stall other server config edits.
    async with locks.acquire(ctx.guild_id):
        updated_config = await update_guild_roster_watch_config(
            server_id=ctx.guild_id,
            curr_time=resolve_now(curr_time=ctx.curr_time),
            channel_id=validated_channel_id,
        )

    if validated_channel_id is None:
        return GuildRosterWatchChannelUpdateResult(config=updated_config, missing_permissions=())

    missing_permissions = await resolve_guild_roster_watch_missing_channel_permissions(
        guild=ctx.guild,
        channel_id=validated_channel_id,
        channel=channel,
    )
    return GuildRosterWatchChannelUpdateResult(
        config=updated_config,
        missing_permissions=missing_permissions,
    )


async def prepare_register_watched_guild(
    *,
    ctx: GuildContext,
    raw_name: str | None,
    client: ClassicRankClient | None = None,
) -> PrepareRegisterWatchedGuildResult:
    """Validates guild registration eligibility and queries ClassicRank before admin confirmation."""
    # Phase 1: Confirm the API key gate is open and normalize the requested guild name.
    ensure_guild_roster_watch_enabled()
    query_name = validate_watched_guild_name(raw_name=raw_name)

    # Phase 2: Check duplicate membership and the 10-guild cap before spending an API call.
    existing_config = await get_guild_roster_watch_config(server_id=ctx.guild_id)
    _check_watched_guild_registration_limits(
        existing_config=existing_config,
        normalized_guild_key=normalize_classicrank_guild_name_key(name=query_name),
    )

    # Phase 3: Look up the guild on ClassicRank and classify found, 404 (with suggestions), or unavailable.
    cr_client = client if client is not None else get_classicrank_client()
    try:
        guild = await cr_client.fetch_guild(name=query_name, world=GUILD_ROSTER_WATCH_WORLD)
    except ClassicRankError as err:
        if err.code is ClassicRankErrorCode.NOT_FOUND:
            close_matches = await _fetch_close_matches(
                client=cr_client,
                query_name=query_name,
                server_id=ctx.guild_id,
            )
            return NotFoundWatchedGuildRegistration(
                query_name=query_name,
                close_matches=close_matches,
            )
        if err.code is ClassicRankErrorCode.INVALID_NAME:
            raise ServerConfigError.guild_roster_watch_guild_name_invalid(raw_value=query_name) from err
        if err.code is ClassicRankErrorCode.AUTH_FAILED:
            logger.error(
                "ClassicRank authentication failed during guild watch registration (status=%s, reason=%s) "
                "for %r in server %s",
                err.context.status_code,
                err.context.reason,
                query_name,
                ctx.guild_id,
            )
        else:
            logger.warning(
                "ClassicRank guild watch registration lookup unavailable (%s) for %r in server %s",
                err.code.value,
                query_name,
                ctx.guild_id,
            )
        return UnavailableWatchedGuildRegistration(query_name=query_name, error_code=err.code)

    # Reject mismatched world payloads rather than silently storing a non-Windia guild.
    try:
        resolved_world = normalize_classicrank_world(world=guild.world)
    except ValueError:
        resolved_world = ""
    if resolved_world != GUILD_ROSTER_WATCH_WORLD:
        logger.warning(
            "ClassicRank returned unexpected world %r for guild %r in server %s",
            guild.world,
            query_name,
            ctx.guild_id,
        )
        return UnavailableWatchedGuildRegistration(
            query_name=query_name,
            error_code=ClassicRankErrorCode.INVALID_RESPONSE,
        )

    # Reject non-path-safe or empty canonical names from ClassicRank before confirmation or persistence.
    try:
        canonical_name = normalize_classicrank_guild_path_name(raw_name=guild.name)
    except ClassicRankGuildPathNameError as err:
        logger.warning(
            "ClassicRank returned invalid canonical guild name (%s) for %r in server %s",
            err.reason,
            query_name,
            ctx.guild_id,
        )
        return UnavailableWatchedGuildRegistration(
            query_name=query_name,
            error_code=ClassicRankErrorCode.INVALID_RESPONSE,
        )

    # Re-check uniqueness against the normalized canonical name returned by ClassicRank.
    _check_watched_guild_registration_limits(
        existing_config=existing_config,
        normalized_guild_key=normalize_classicrank_guild_name_key(name=canonical_name),
    )
    return FoundWatchedGuildRegistration(
        guild=guild,
        fetched_at=resolve_now(curr_time=ctx.curr_time),
    )


async def confirm_register_watched_guild(
    *,
    ctx: GuildContext,
    guild: ClassicRankGuild,
    locks: KeyedAsyncLock[int] = DEFAULT_GUILD_ROSTER_WATCH_LOCKS,
) -> RegisterWatchedGuildResult:
    """Re-validates limits under a per-server lock and persists the guild with its baseline snapshot."""
    # Phase 1: Enforce feature gate, Windia world restriction, and canonical name safety.
    ensure_guild_roster_watch_enabled()
    resolved_world = normalize_classicrank_world(world=guild.world)
    if resolved_world != GUILD_ROSTER_WATCH_WORLD:
        raise ValueError(f"Expected world '{GUILD_ROSTER_WATCH_WORLD}', got '{guild.world}'")
    canonical_name = validate_watched_guild_name(raw_name=guild.name)
    normalized_key = normalize_classicrank_guild_name_key(name=canonical_name)

    # Phase 2: Serialize writes per server, re-read fresh DB state, and save guild + baseline atomically.
    async with locks.acquire(ctx.guild_id):
        existing_config = await get_guild_roster_watch_config(server_id=ctx.guild_id)
        _check_watched_guild_registration_limits(
            existing_config=existing_config,
            normalized_guild_key=normalized_key,
        )
        try:
            updated_config = await persist_register_watched_guild(
                server_id=ctx.guild_id,
                guild=guild,
                curr_time=resolve_now(curr_time=ctx.curr_time),
            )
        except DuplicateRecordError as err:
            raise ServerConfigError.guild_roster_watch_guild_already_registered(guild_name=canonical_name) from err
        except GuildRosterWatchCapacityError as err:
            raise ServerConfigError.guild_roster_watch_too_many_guilds(max_guilds=err.max_guilds) from err

    registered_guild = next(
        (
            row
            for row in updated_config.guilds
            if row.world == GUILD_ROSTER_WATCH_WORLD and row.normalized_guild_name == normalized_key
        ),
        None,
    )
    if registered_guild is None:
        raise RuntimeError(
            f"Registered guild {GUILD_ROSTER_WATCH_WORLD}/{normalized_key} missing from reloaded config "
            f"for server {ctx.guild_id}"
        )
    return RegisterWatchedGuildResult(config=updated_config, registered_guild=registered_guild)


async def remove_watched_guild(
    *,
    ctx: GuildContext,
    guild_name: str,
    locks: KeyedAsyncLock[int] = DEFAULT_GUILD_ROSTER_WATCH_LOCKS,
) -> RemoveWatchedGuildResult:
    """Immediately removes a watched guild from the server's watch list and reloads the config."""
    ensure_guild_roster_watch_enabled()
    # Use permissive validation so legacy non-URL-path-safe guild rows can still be removed individually.
    normalized_name = validate_removable_watched_guild_name(raw_name=guild_name)

    async with locks.acquire(ctx.guild_id):
        deleted = await delete_watched_guild(
            server_id=ctx.guild_id,
            guild_name=normalized_name,
            curr_time=resolve_now(curr_time=ctx.curr_time),
            world=GUILD_ROSTER_WATCH_WORLD,
        )
        updated_config = await get_guild_roster_watch_config(server_id=ctx.guild_id)

    return RemoveWatchedGuildResult(config=updated_config, removed_guild=deleted)


async def reset_guild_roster_watch_config(
    *,
    ctx: GuildContext,
    locks: KeyedAsyncLock[int] = DEFAULT_GUILD_ROSTER_WATCH_LOCKS,
) -> ServerGuildRosterWatchConfig | None:
    """Deletes only the server's guild roster watch settings without touching other config tables."""
    ensure_guild_roster_watch_enabled()
    async with locks.acquire(ctx.guild_id):
        return await delete_guild_roster_watch_config(server_id=ctx.guild_id)
