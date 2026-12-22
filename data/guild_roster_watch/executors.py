from datetime import date, datetime

from sqlalchemy import BigInteger, Text, cast, delete, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from data.guild_roster_watch.models import (
    GuildRosterWatchPostRecord,
    ServerGuildRosterWatchConfig,
    ServerGuildRosterWatchGuild,
)
from utils.types import UNSET, UnsetType


async def select_guild_roster_watch_config(
    *,
    session: AsyncSession,
    server_id: int,
) -> ServerGuildRosterWatchConfig | None:
    """Selects a `ServerGuildRosterWatchConfig` row with its ordered `guilds` relationship loaded.

    Args:
        session: Active SQLAlchemy async session.
        server_id: Normalized server Discord snowflake ID.

    Returns:
        The matching `ServerGuildRosterWatchConfig` with `guilds` loaded, or `None` if no row exists.
    """
    statement = (
        select(ServerGuildRosterWatchConfig)
        .where(ServerGuildRosterWatchConfig.server_id == server_id)
        .options(selectinload(ServerGuildRosterWatchConfig.guilds))
        .execution_options(populate_existing=True)
    )
    return await session.scalar(statement)


async def select_active_guild_roster_watch_configs(
    *,
    session: AsyncSession,
) -> list[ServerGuildRosterWatchConfig]:
    """Selects all active `ServerGuildRosterWatchConfig` rows (channel set and at least one guild).

    Args:
        session: Active SQLAlchemy async session.

    Returns:
        List of active `ServerGuildRosterWatchConfig` rows with `guilds` loaded, ordered by `server_id`.
    """
    statement = (
        select(ServerGuildRosterWatchConfig)
        .where(
            ServerGuildRosterWatchConfig.channel_id.is_not(None),
            ServerGuildRosterWatchConfig.guilds.any(),
        )
        .order_by(ServerGuildRosterWatchConfig.server_id.asc())
        .options(selectinload(ServerGuildRosterWatchConfig.guilds))
        .execution_options(populate_existing=True)
    )
    result = await session.scalars(statement)
    return list(result.all())


async def lock_guild_roster_watch_for_update(
    *,
    session: AsyncSession,
    server_id: int,
) -> None:
    """Acquires a transaction-scoped PostgreSQL advisory lock for `server_id`'s watched guild list.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        server_id: Normalized server Discord snowflake ID.

    Returns:
        `None`.
    """
    # Serialize concurrent registrations and removals per server to enforce the 10-guild cap cleanly.
    statement = select(
        func.pg_advisory_xact_lock(
            func.hashtextextended(
                cast(f"guild_roster_watch:{server_id}", Text),
                cast(0, BigInteger),
            )
        )
    )
    await session.execute(statement)


async def upsert_guild_roster_watch_config_row(
    *,
    session: AsyncSession,
    server_id: int,
    curr_time: datetime,
    channel_id: int | UnsetType | None = UNSET,
    load_guilds: bool = True,
) -> ServerGuildRosterWatchConfig:
    """Inserts or partially updates a `server_guild_roster_watch_configs` row for `server_id`.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        server_id: Normalized server Discord snowflake ID.
        curr_time: Current UTC timestamp written to `created_at` (on insert) and `updated_at`.
        channel_id: Target Discord channel ID, `None` to clear, or `UNSET` to leave unchanged on update.
        load_guilds: Whether to eagerly load the `guilds` relationship on the returned row.

    Returns:
        The persisted `ServerGuildRosterWatchConfig` row (with `guilds` loaded when `load_guilds=True`).
    """
    # Only include channel_id when explicitly provided so UNSET preserves existing config on update.
    optional_updates: dict[str, object] = {}
    if not isinstance(channel_id, UnsetType):
        optional_updates["channel_id"] = channel_id

    insert_values: dict[str, object] = {
        "server_id": server_id,
        "created_at": curr_time,
        "updated_at": curr_time,
        **optional_updates,
    }
    insert_statement = pg_insert(ServerGuildRosterWatchConfig).values(**insert_values)
    update_values: dict[str, object] = {
        "updated_at": insert_statement.excluded.updated_at,
        **{col_name: insert_statement.excluded[col_name] for col_name in optional_updates},
    }
    upsert_statement = insert_statement.on_conflict_do_update(
        index_elements=[ServerGuildRosterWatchConfig.server_id],
        set_=update_values,
    ).returning(ServerGuildRosterWatchConfig)
    statement = (
        select(ServerGuildRosterWatchConfig).from_statement(upsert_statement).execution_options(populate_existing=True)
    )
    if load_guilds:
        statement = statement.options(selectinload(ServerGuildRosterWatchConfig.guilds))
    result = await session.execute(statement)
    return result.scalar_one()


async def insert_watched_guild_row(
    *,
    session: AsyncSession,
    server_id: int,
    world: str,
    normalized_guild_name: str,
    guild_name: str,
    baseline_snapshot_id: int,
    curr_time: datetime,
) -> ServerGuildRosterWatchGuild:
    """Inserts a `server_guild_roster_watch_guilds` row bound to `baseline_snapshot_id`.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        server_id: Normalized server Discord snowflake ID.
        world: Lowercase ClassicRank world identifier.
        normalized_guild_name: Case-insensitive NFC-normalized guild key.
        guild_name: Canonical in-game guild name from ClassicRank.
        baseline_snapshot_id: Primary key of the registration baseline snapshot.
        curr_time: Current UTC timestamp written to `created_at`.

    Returns:
        The persisted `ServerGuildRosterWatchGuild` row.
    """
    insert_statement = (
        pg_insert(ServerGuildRosterWatchGuild)
        .values(
            server_id=server_id,
            world=world,
            normalized_guild_name=normalized_guild_name,
            guild_name=guild_name,
            baseline_snapshot_id=baseline_snapshot_id,
            created_at=curr_time,
        )
        .returning(ServerGuildRosterWatchGuild)
    )
    statement = (
        select(ServerGuildRosterWatchGuild).from_statement(insert_statement).execution_options(populate_existing=True)
    )
    result = await session.execute(statement)
    return result.scalar_one()


async def delete_watched_guild_row(
    *,
    session: AsyncSession,
    server_id: int,
    world: str,
    normalized_guild_name: str,
) -> ServerGuildRosterWatchGuild | None:
    """Deletes a watched guild row matching `(server_id, world, normalized_guild_name)` and returns it.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        server_id: Normalized server Discord snowflake ID.
        world: Lowercase ClassicRank world identifier.
        normalized_guild_name: Case-insensitive NFC-normalized guild key.

    Returns:
        The deleted `ServerGuildRosterWatchGuild`, or `None` if no matching row existed.
    """
    returning_statement = (
        delete(ServerGuildRosterWatchGuild)
        .where(
            ServerGuildRosterWatchGuild.server_id == server_id,
            ServerGuildRosterWatchGuild.world == world,
            ServerGuildRosterWatchGuild.normalized_guild_name == normalized_guild_name,
        )
        .execution_options(synchronize_session=False)
        .returning(*ServerGuildRosterWatchGuild.__table__.columns)
    )
    row = (await session.execute(returning_statement)).one_or_none()
    if row is None:
        return None
    return ServerGuildRosterWatchGuild(**dict(row._mapping))


async def delete_guild_roster_watch_config_row(
    *,
    session: AsyncSession,
    server_id: int,
) -> ServerGuildRosterWatchConfig | None:
    """Deletes a `server_guild_roster_watch_configs` row (cascading to watched guilds) and returns it.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        server_id: Normalized server Discord snowflake ID.

    Returns:
        The deleted `ServerGuildRosterWatchConfig` with `guilds` loaded, or `None` if no row existed.
    """
    # Phase 1: Lock the parent row and load its watched guilds before deleting so callers can inspect them.
    statement = (
        select(ServerGuildRosterWatchConfig)
        .where(ServerGuildRosterWatchConfig.server_id == server_id)
        .with_for_update()
        .options(selectinload(ServerGuildRosterWatchConfig.guilds))
        .execution_options(populate_existing=True)
    )
    existing = await session.scalar(statement)
    if existing is None:
        return None

    # Phase 2: Detach the snapshot before issuing the cascading DELETE.
    session.expunge(existing)
    await session.execute(
        delete(ServerGuildRosterWatchConfig)
        .where(ServerGuildRosterWatchConfig.server_id == server_id)
        .execution_options(synchronize_session=False)
    )
    return existing


async def select_guild_roster_watch_post_server_ids(
    *,
    session: AsyncSession,
    utc_day: date,
) -> set[int]:
    """Selects server IDs that have already recorded a guild roster watch completion for `utc_day`.

    Args:
        session: Active SQLAlchemy async session.
        utc_day: Target UTC calendar date.

    Returns:
        Set of Discord server IDs with a logged post record for `utc_day`.
    """
    statement = select(GuildRosterWatchPostRecord.server_id).where(GuildRosterWatchPostRecord.utc_day == utc_day)
    rows = (await session.scalars(statement)).all()
    return set(rows)


async def insert_guild_roster_watch_post_row(
    *,
    session: AsyncSession,
    server_id: int,
    utc_day: date,
    departed_count: int,
    missing_guild_count: int,
    posted_at: datetime,
) -> GuildRosterWatchPostRecord | None:
    """Records a per-server daily guild roster watch completion entry if not already logged for `utc_day`.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        server_id: Normalized server Discord snowflake ID.
        utc_day: Target UTC calendar date.
        departed_count: Total number of departed character entries announced (may be `0`).
        missing_guild_count: Total number of watched guilds returning `404` (may be `0`).
        posted_at: UTC timestamp when the run completed.

    Returns:
        The newly inserted `GuildRosterWatchPostRecord`, or `None` if `utc_day` was already logged.
    """
    insert_statement = (
        pg_insert(GuildRosterWatchPostRecord)
        .values(
            {
                "server_id": server_id,
                "utc_day": utc_day,
                "departed_count": departed_count,
                "missing_guild_count": missing_guild_count,
                "posted_at": posted_at,
            }
        )
        .on_conflict_do_nothing(
            index_elements=[GuildRosterWatchPostRecord.server_id, GuildRosterWatchPostRecord.utc_day]
        )
        .returning(GuildRosterWatchPostRecord)
    )
    statement = (
        select(GuildRosterWatchPostRecord).from_statement(insert_statement).execution_options(populate_existing=True)
    )
    return await session.scalar(statement)
