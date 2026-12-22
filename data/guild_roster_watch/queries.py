from datetime import date

from data.guild_roster_watch.models import ServerGuildRosterWatchConfig
from data.guild_roster_watch.query_handlers import (
    handle_get_active_guild_roster_watch_configs,
    handle_get_guild_roster_watch_config,
    handle_get_guild_roster_watch_post_server_ids,
)


async def get_guild_roster_watch_config(
    *,
    server_id: int,
) -> ServerGuildRosterWatchConfig | None:
    """Returns the guild roster watch configuration for a server, or `None` when unconfigured.

    Args:
        server_id: Server Discord snowflake ID.

    Returns:
        The persisted `ServerGuildRosterWatchConfig` with `guilds` loaded, or `None` if no row exists.
    """
    return await handle_get_guild_roster_watch_config(server_id=server_id)


async def get_active_guild_roster_watch_configs() -> list[ServerGuildRosterWatchConfig]:
    """Returns all server guild roster watch configurations that are active for daily checks.

    Returns:
        List of `ServerGuildRosterWatchConfig` rows (with `guilds` loaded) where `channel_id` is set
        and at least one guild is registered.
    """
    return await handle_get_active_guild_roster_watch_configs()


async def get_guild_roster_watch_post_server_ids(*, utc_day: date) -> set[int]:
    """Returns Discord server IDs that have already logged a guild roster watch completion for `utc_day`.

    Args:
        utc_day: Target UTC calendar date.

    Returns:
        Set of Discord server IDs with a `GuildRosterWatchPostRecord` for `utc_day`.
    """
    return await handle_get_guild_roster_watch_post_server_ids(utc_day=utc_day)
