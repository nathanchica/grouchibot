from datetime import date

from sqlalchemy.ext.asyncio import AsyncSession

from data.common.retry import run_read
from data.guild_roster_watch import executors
from data.guild_roster_watch.models import ServerGuildRosterWatchConfig
from data.guild_roster_watch.validators import (
    GetGuildRosterWatchConfigInput,
    GetGuildRosterWatchPostServerIdsInput,
)


async def handle_get_guild_roster_watch_config(
    *,
    server_id: int,
) -> ServerGuildRosterWatchConfig | None:
    """Validates `server_id` and returns the server's guild roster watch configuration from PostgreSQL."""
    params = GetGuildRosterWatchConfigInput(server_id=server_id)

    async def _read(session: AsyncSession) -> ServerGuildRosterWatchConfig | None:
        return await executors.select_guild_roster_watch_config(session=session, server_id=params.server_id)

    return await run_read(_read)


async def handle_get_active_guild_roster_watch_configs() -> list[ServerGuildRosterWatchConfig]:
    """Returns all guild roster watch configurations that have a channel and at least one watched guild."""

    async def _read(session: AsyncSession) -> list[ServerGuildRosterWatchConfig]:
        return await executors.select_active_guild_roster_watch_configs(session=session)

    return await run_read(_read)


async def handle_get_guild_roster_watch_post_server_ids(*, utc_day: date) -> set[int]:
    """Validates `utc_day` and returns server IDs that have already completed today's check."""
    params = GetGuildRosterWatchPostServerIdsInput(utc_day=utc_day)

    async def _read(session: AsyncSession) -> set[int]:
        return await executors.select_guild_roster_watch_post_server_ids(session=session, utc_day=params.utc_day)

    return await run_read(_read)
