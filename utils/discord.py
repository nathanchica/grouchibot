from collections.abc import Collection
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol, cast

import discord

from utils.constants import MAX_BIGINT
from utils.validation import is_strict_int


class MessageableChannel(Protocol):
    """Minimal protocol for a Discord channel capable of sending messages."""

    async def send(self, *args: Any, **kwargs: Any) -> Any: ...


def is_transient_discord_http_error(*, err: Exception | None) -> bool:
    """Returns True when a Discord HTTP error represents a temporary 429/5xx outage rather than a permanent failure."""
    if isinstance(err, discord.Forbidden | discord.NotFound):
        return False
    if not isinstance(err, discord.HTTPException):
        return False
    status = getattr(err, "status", None)
    if isinstance(status, bool) or not isinstance(status, int):
        return True
    return status == 429 or status >= 500


class GuildLookupStatus(StrEnum):
    """Availability status for a cached Discord guild lookup."""

    AVAILABLE = "available"
    MISSING = "missing"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True, slots=True)
class GuildLookupResult:
    """Result of looking up a guild in `bot`'s local cache."""

    guild_id: int
    status: GuildLookupStatus
    guild: discord.Guild | None = None

    @property
    def is_available(self) -> bool:
        """Returns True when the guild is cached and not marked unavailable by Discord."""
        return self.status is GuildLookupStatus.AVAILABLE and self.guild is not None


def resolve_cached_guild(*, bot: discord.Client, guild_id: int) -> GuildLookupResult:
    """Looks up `guild_id` in `bot`'s cache, distinguishing missing guilds from temporary Discord outages."""
    guild = bot.get_guild(guild_id)
    if guild is None:
        return GuildLookupResult(guild_id=guild_id, status=GuildLookupStatus.MISSING)
    # Treat guilds marked unavailable by Discord as temporary outages instead of reading empty caches.
    if getattr(guild, "unavailable", False) is True:
        return GuildLookupResult(guild_id=guild_id, status=GuildLookupStatus.UNAVAILABLE, guild=guild)
    return GuildLookupResult(guild_id=guild_id, status=GuildLookupStatus.AVAILABLE, guild=guild)


def is_thread_channel(*, channel: object) -> bool:
    """Returns True when `channel` represents a Discord thread rather than a base guild channel."""
    if isinstance(channel, discord.Thread):
        return True
    return getattr(channel, "type", None) in (
        discord.ChannelType.public_thread,
        discord.ChannelType.private_thread,
        discord.ChannelType.news_thread,
    )


def extract_channel_guild_ids(*, channel: object) -> tuple[int, ...]:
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


def channel_belongs_to_guild(
    *,
    channel: object,
    guild_id: int,
    require_guild_id: bool = False,
) -> bool:
    """Returns False when `channel` is private, reports a mismatched guild ID, or lacks one when required."""
    if isinstance(channel, discord.abc.PrivateChannel):
        return False
    guild_ids = extract_channel_guild_ids(channel=channel)
    if require_guild_id and not guild_ids:
        return False
    return all(gid == guild_id for gid in guild_ids)


@dataclass(frozen=True, slots=True)
class GuildChannelSelectionResult:
    """Outcome of validating a Discord channel or thread selection against guild and type rules."""

    is_valid: bool
    channel_id: int | None = None


def validate_guild_channel_selection(
    *,
    channel: object | None,
    guild_id: int,
    allowed_types: Collection[discord.ChannelType],
) -> GuildChannelSelectionResult:
    """Validates a Discord channel or thread against guild ownership and allowed channel types."""
    if not is_strict_int(guild_id) or guild_id <= 0 or guild_id > MAX_BIGINT:
        raise ValueError(f"guild_id must be a positive Discord snowflake, got {guild_id!r}")
    if channel is None:
        return GuildChannelSelectionResult(is_valid=True, channel_id=None)

    channel_id = getattr(channel, "id", None)
    if not is_strict_int(channel_id) or channel_id <= 0 or channel_id > MAX_BIGINT:
        return GuildChannelSelectionResult(is_valid=False, channel_id=None)

    # Interaction payloads give `guild_id` even when `guild` is uncached; live channel objects give `guild.id`.
    if not channel_belongs_to_guild(channel=channel, guild_id=guild_id, require_guild_id=True):
        return GuildChannelSelectionResult(is_valid=False, channel_id=channel_id)

    channel_type = getattr(channel, "type", None)
    if not isinstance(channel_type, discord.ChannelType) or channel_type not in allowed_types:
        return GuildChannelSelectionResult(is_valid=False, channel_id=channel_id)

    return GuildChannelSelectionResult(is_valid=True, channel_id=channel_id)


class GuildChannelStatus(StrEnum):
    """Outcome status for resolving a Discord guild channel from cache or REST API."""

    OK = "ok"
    NOT_FOUND = "not_found"
    FORBIDDEN = "forbidden"
    INVALID_DATA = "invalid_data"
    TRANSIENT_ERROR = "transient_error"
    HTTP_ERROR = "http_error"
    NOT_MESSAGEABLE = "not_messageable"
    WRONG_GUILD = "wrong_guild"


@dataclass(frozen=True, slots=True)
class GuildChannelResolution:
    """Structured result of resolving a Discord channel or thread for a guild."""

    channel_id: int
    status: GuildChannelStatus
    channel: object | None = None
    error: Exception | None = None

    @property
    def is_ok(self) -> bool:
        """Returns True when the channel resolved and passed all requested validation checks."""
        return self.status is GuildChannelStatus.OK and self.channel is not None

    @property
    def is_transient_error(self) -> bool:
        """Returns True when channel resolution failed due to a temporary Discord 429/5xx HTTP error."""
        return self.status is GuildChannelStatus.TRANSIENT_ERROR

    @property
    def messageable_channel(self) -> MessageableChannel | None:
        """Returns the resolved channel cast to `MessageableChannel` when OK and send-capable."""
        if not self.is_ok or not callable(getattr(self.channel, "send", None)):
            return None
        return cast(MessageableChannel, self.channel)


async def resolve_guild_channel(
    *,
    guild: discord.Guild | None,
    channel_id: int,
    bot: discord.Client | None = None,
    guild_id: int | None = None,
    require_messageable: bool = True,
    require_guild_id: bool = False,
) -> GuildChannelResolution:
    """Resolves a guild channel or thread from cache first, falling back to Discord REST API."""
    # Phase 1: Check guild cache first, preferring get_channel_or_thread so cached threads skip REST calls.
    channel: object | None = None
    if guild is not None:
        get_channel_or_thread = getattr(guild, "get_channel_or_thread", None)
        if callable(get_channel_or_thread):
            channel = get_channel_or_thread(channel_id)
        else:
            get_channel = getattr(guild, "get_channel", None)
            if callable(get_channel):
                channel = get_channel(channel_id)

    # Phase 2: Fall back to REST fetch (preferring bot.fetch_channel when provided, else guild.fetch_channel).
    if channel is None:
        fetch_target: discord.Client | discord.Guild | None = None
        if bot is not None and callable(getattr(bot, "fetch_channel", None)):
            fetch_target = bot
        elif guild is not None and callable(getattr(guild, "fetch_channel", None)):
            fetch_target = guild

        if fetch_target is not None:
            try:
                channel = await fetch_target.fetch_channel(channel_id)
            except discord.NotFound as err:
                return GuildChannelResolution(
                    channel_id=channel_id,
                    status=GuildChannelStatus.NOT_FOUND,
                    error=err,
                )
            except discord.Forbidden as err:
                return GuildChannelResolution(
                    channel_id=channel_id,
                    status=GuildChannelStatus.FORBIDDEN,
                    error=err,
                )
            except discord.InvalidData as err:
                return GuildChannelResolution(
                    channel_id=channel_id,
                    status=GuildChannelStatus.INVALID_DATA,
                    error=err,
                )
            except discord.HTTPException as err:
                status = (
                    GuildChannelStatus.TRANSIENT_ERROR
                    if is_transient_discord_http_error(err=err)
                    else GuildChannelStatus.HTTP_ERROR
                )
                return GuildChannelResolution(
                    channel_id=channel_id,
                    status=status,
                    error=err,
                )

    # Phase 3: Validate presence, messageability, and guild ownership on the resolved channel.
    if channel is None:
        return GuildChannelResolution(channel_id=channel_id, status=GuildChannelStatus.NOT_FOUND)

    if require_messageable and not callable(getattr(channel, "send", None)):
        return GuildChannelResolution(channel_id=channel_id, status=GuildChannelStatus.NOT_MESSAGEABLE)

    raw_guild_id = getattr(guild, "id", None) if guild is not None else None
    expected_guild_id = (
        guild_id
        if guild_id is not None
        else (raw_guild_id if isinstance(raw_guild_id, int) and not isinstance(raw_guild_id, bool) else None)
    )
    if expected_guild_id is not None and not channel_belongs_to_guild(
        channel=channel,
        guild_id=expected_guild_id,
        require_guild_id=require_guild_id,
    ):
        return GuildChannelResolution(channel_id=channel_id, status=GuildChannelStatus.WRONG_GUILD)

    return GuildChannelResolution(
        channel_id=channel_id,
        status=GuildChannelStatus.OK,
        channel=channel,
    )


def extract_reaction_emoji(*, payload: discord.RawReactionActionEvent) -> str | None:
    """Extracts a custom emoji ID string or standard Unicode emoji from a reaction payload."""
    reaction_emoji = getattr(payload, "emoji", None)
    if reaction_emoji is None:
        return None
    if isinstance(reaction_emoji, str):
        stripped = reaction_emoji.strip()
        return stripped or None
    emoji_id = getattr(reaction_emoji, "id", None)
    if emoji_id is not None:
        return str(emoji_id)
    emoji_name = getattr(reaction_emoji, "name", None)
    if isinstance(emoji_name, str):
        stripped = emoji_name.strip()
        return stripped or None
    return None
