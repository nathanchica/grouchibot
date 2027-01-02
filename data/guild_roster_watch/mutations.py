from datetime import date, datetime

from data.guild_roster_watch.models import (
    GuildRosterWatchPostRecord,
    ServerGuildRosterWatchConfig,
    ServerGuildRosterWatchGuild,
)
from data.guild_roster_watch.mutation_handlers import (
    handle_create_guild_roster_watch_post,
    handle_delete_guild_roster_watch_config,
    handle_register_watched_guild,
    handle_remove_watched_guild,
    handle_update_guild_roster_watch_config,
)
from domain.classicrank.constants import CLASSICRANK_DEFAULT_WORLD
from domain.classicrank.models import ClassicRankGuild
from utils.types import UNSET, UnsetType


async def update_guild_roster_watch_config(
    *,
    server_id: int,
    curr_time: datetime,
    channel_id: int | UnsetType | None = UNSET,
) -> ServerGuildRosterWatchConfig:
    """Creates or partially updates a server's guild roster watch configuration.

    Args:
        server_id: Server Discord snowflake ID.
        curr_time: Current UTC timestamp written to config `created_at`/`updated_at` fields.
        channel_id: Target Discord channel ID for daily announcements, `None` to clear,
            or `UNSET` to leave unchanged.

    Returns:
        The persisted `ServerGuildRosterWatchConfig` with loaded `guilds`.
    """
    return await handle_update_guild_roster_watch_config(
        server_id=server_id,
        curr_time=curr_time,
        channel_id=channel_id,
    )


async def register_watched_guild(
    *,
    server_id: int,
    guild: ClassicRankGuild,
    curr_time: datetime,
) -> ServerGuildRosterWatchConfig:
    """Registers a watched guild for a server and captures its initial baseline snapshot.

    Args:
        server_id: Server Discord snowflake ID.
        guild: ClassicRank guild metadata and full roster snapshot to persist.
        curr_time: Current UTC timestamp written to config, guild, and baseline snapshot records.

    Returns:
        The updated `ServerGuildRosterWatchConfig` with reloaded `guilds`.
    """
    return await handle_register_watched_guild(
        server_id=server_id,
        guild=guild,
        curr_time=curr_time,
    )


async def remove_watched_guild(
    *,
    server_id: int,
    guild_name: str,
    curr_time: datetime,
    world: str = CLASSICRANK_DEFAULT_WORLD,
) -> ServerGuildRosterWatchGuild | None:
    """Removes a watched guild from a server's watch list.

    Args:
        server_id: Server Discord snowflake ID.
        guild_name: Guild name to remove (case-insensitive NFC).
        curr_time: Current UTC timestamp written to config `updated_at` when a guild is removed.
        world: ClassicRank world identifier (defaults to `windia`).

    Returns:
        The deleted `ServerGuildRosterWatchGuild`, or `None` if no matching row existed.
    """
    return await handle_remove_watched_guild(
        server_id=server_id,
        guild_name=guild_name,
        curr_time=curr_time,
        world=world,
    )


async def delete_guild_roster_watch_config(
    *,
    server_id: int,
) -> ServerGuildRosterWatchConfig | None:
    """Deletes a server's guild roster watch configuration record and its watched guilds.

    Args:
        server_id: Server Discord snowflake ID.

    Returns:
        The deleted `ServerGuildRosterWatchConfig` with loaded `guilds`, or `None` if unconfigured.
    """
    return await handle_delete_guild_roster_watch_config(server_id=server_id)


async def create_guild_roster_watch_post(
    *,
    server_id: int,
    utc_day: date,
    departed_count: int,
    missing_guild_count: int,
    posted_at: datetime,
) -> GuildRosterWatchPostRecord | None:
    """Idempotently creates a per-server daily guild roster watch completion entry for `utc_day`.

    Args:
        server_id: Discord server snowflake ID.
        utc_day: Target UTC calendar date.
        departed_count: Number of departed character entries announced (may be `0`).
        missing_guild_count: Number of watched guilds returning `404` (may be `0`).
        posted_at: UTC timestamp when the announcement run completed.

    Returns:
        The newly inserted `GuildRosterWatchPostRecord`, or `None` if already logged for `utc_day`.
    """
    return await handle_create_guild_roster_watch_post(
        server_id=server_id,
        utc_day=utc_day,
        departed_count=departed_count,
        missing_guild_count=missing_guild_count,
        posted_at=posted_at,
    )
