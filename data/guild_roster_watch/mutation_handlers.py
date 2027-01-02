from datetime import date, datetime

from sqlalchemy.exc import IntegrityError, NoResultFound
from sqlalchemy.ext.asyncio import AsyncSession

from data.classicrank import executors as classicrank_executors
from data.common.errors import (
    DuplicateRecordError,
    GuildRosterWatchCapacityError,
    is_unique_violation,
)
from data.common.retry import run_transaction
from data.guild_roster_watch import executors
from data.guild_roster_watch.models import (
    GuildRosterWatchPostRecord,
    ServerGuildRosterWatchConfig,
    ServerGuildRosterWatchGuild,
)
from data.guild_roster_watch.validators import (
    CreateGuildRosterWatchPostInput,
    DeleteGuildRosterWatchConfigInput,
    RegisterWatchedGuildInput,
    RemoveWatchedGuildInput,
    UpdateGuildRosterWatchConfigInput,
)
from domain.classicrank.constants import CLASSICRANK_DEFAULT_WORLD, ClassicRankGuildSnapshotKind
from domain.classicrank.models import ClassicRankGuild
from domain.guild_roster_watch.constants import GUILD_ROSTER_WATCH_MAX_GUILDS
from utils.types import UNSET, UnsetType


async def handle_update_guild_roster_watch_config(
    *,
    server_id: int,
    curr_time: datetime,
    channel_id: int | UnsetType | None = UNSET,
) -> ServerGuildRosterWatchConfig:
    """Validates inputs and atomically upserts or updates a server's guild roster watch config."""
    params = UpdateGuildRosterWatchConfigInput.model_validate(
        {
            "server_id": server_id,
            "curr_time": curr_time,
            "channel_id": channel_id,
        }
    )

    async def _write(session: AsyncSession) -> ServerGuildRosterWatchConfig:
        # Serialize all config mutations per server to avoid lock-order deadlocks with guild removals/deletes.
        await executors.lock_guild_roster_watch_for_update(session=session, server_id=params.server_id)
        return await executors.upsert_guild_roster_watch_config_row(
            session=session,
            server_id=params.server_id,
            curr_time=params.curr_time,
            channel_id=params.channel_id,
        )

    return await run_transaction(_write, idempotent=True)


async def handle_register_watched_guild(
    *,
    server_id: int,
    guild: ClassicRankGuild,
    curr_time: datetime,
) -> ServerGuildRosterWatchConfig:
    """Atomically registers a watched guild, updates ClassicRank guild data, and binds a baseline snapshot."""
    params = RegisterWatchedGuildInput.model_validate(
        {
            "server_id": server_id,
            "guild": guild,
            "curr_time": curr_time,
        }
    )
    guild_data = params.guild

    async def _write(session: AsyncSession) -> ServerGuildRosterWatchConfig:
        # Phase 1: Serialize registrations per server and verify uniqueness and the 10-guild cap.
        await executors.lock_guild_roster_watch_for_update(session=session, server_id=params.server_id)
        existing = await executors.select_guild_roster_watch_config(session=session, server_id=params.server_id)
        existing_guilds = existing.guilds if existing is not None else []
        if any(
            row.world == guild_data.world and row.normalized_guild_name == guild_data.normalized_name
            for row in existing_guilds
        ):
            raise DuplicateRecordError(
                f"Guild '{guild_data.name}' is already registered for server '{params.server_id}'"
            )
        if len(existing_guilds) >= GUILD_ROSTER_WATCH_MAX_GUILDS:
            raise GuildRosterWatchCapacityError(
                max_guilds=GUILD_ROSTER_WATCH_MAX_GUILDS,
                current_count=len(existing_guilds),
                requested_count=1,
            )

        # Phase 2: Ensure the parent config row exists without overwriting any configured channel_id.
        await executors.upsert_guild_roster_watch_config_row(
            session=session,
            server_id=params.server_id,
            curr_time=params.curr_time,
            channel_id=UNSET,
            load_guilds=False,
        )

        # Phase 3: Persist latest ClassicRank guild metadata/roster and create an isolated registration baseline.
        await classicrank_executors.upsert_classicrank_guild_row(
            session=session,
            guild=guild_data,
            curr_time=params.curr_time,
        )
        await classicrank_executors.replace_classicrank_guild_roster_members(
            session=session,
            world=guild_data.world,
            normalized_guild_name=guild_data.normalized_name,
            members=guild_data.roster,
        )
        snapshot = await classicrank_executors.insert_classicrank_guild_roster_snapshot_row(
            session=session,
            world=guild_data.world,
            normalized_guild_name=guild_data.normalized_name,
            snapshot_kind=ClassicRankGuildSnapshotKind.REGISTRATION,
            utc_day=params.curr_time.date(),
            captured_at=params.curr_time,
            member_names=[member.name for member in guild_data.roster],
        )
        if snapshot is None:
            raise NoResultFound(
                f"Registration snapshot missing after insert for {guild_data.world}/{guild_data.normalized_name}"
            )

        # Phase 4: Link the watched guild row to the newly created baseline snapshot and reload config.
        try:
            await executors.insert_watched_guild_row(
                session=session,
                server_id=params.server_id,
                world=guild_data.world,
                normalized_guild_name=guild_data.normalized_name,
                guild_name=guild_data.name,
                baseline_snapshot_id=snapshot.id,
                curr_time=params.curr_time,
            )
        except IntegrityError as err:
            if is_unique_violation(exc=err):
                raise DuplicateRecordError(
                    f"Guild '{guild_data.name}' is already registered for server '{params.server_id}'"
                ) from err
            raise

        session.expire_all()
        reloaded = await executors.select_guild_roster_watch_config(session=session, server_id=params.server_id)
        if reloaded is None:
            raise NoResultFound(f"ServerGuildRosterWatchConfig missing after upsert for server_id={params.server_id}")
        return reloaded

    return await run_transaction(_write, idempotent=False)


async def handle_remove_watched_guild(
    *,
    server_id: int,
    guild_name: str,
    curr_time: datetime,
    world: str = CLASSICRANK_DEFAULT_WORLD,
) -> ServerGuildRosterWatchGuild | None:
    """Atomically removes a watched guild and touches the parent config `updated_at` timestamp."""
    params = RemoveWatchedGuildInput(
        server_id=server_id,
        guild_name=guild_name,
        curr_time=curr_time,
        world=world,
    )

    async def _write(session: AsyncSession) -> ServerGuildRosterWatchGuild | None:
        await executors.lock_guild_roster_watch_for_update(session=session, server_id=params.server_id)
        deleted = await executors.delete_watched_guild_row(
            session=session,
            server_id=params.server_id,
            world=params.world,
            normalized_guild_name=params.normalized_guild_name,
        )
        if deleted is not None:
            await executors.upsert_guild_roster_watch_config_row(
                session=session,
                server_id=params.server_id,
                curr_time=params.curr_time,
                channel_id=UNSET,
                load_guilds=False,
            )
        return deleted

    return await run_transaction(_write, idempotent=False)


async def handle_delete_guild_roster_watch_config(
    *,
    server_id: int,
) -> ServerGuildRosterWatchConfig | None:
    """Validates `server_id` and deletes the server's guild roster watch configuration."""
    params = DeleteGuildRosterWatchConfigInput(server_id=server_id)

    async def _write(session: AsyncSession) -> ServerGuildRosterWatchConfig | None:
        # Acquire the same per-server advisory lock before deleting so cascading child deletes cannot deadlock.
        await executors.lock_guild_roster_watch_for_update(session=session, server_id=params.server_id)
        return await executors.delete_guild_roster_watch_config_row(session=session, server_id=params.server_id)

    return await run_transaction(_write)


async def handle_create_guild_roster_watch_post(
    *,
    server_id: int,
    utc_day: date,
    departed_count: int,
    missing_guild_count: int,
    posted_at: datetime,
) -> GuildRosterWatchPostRecord | None:
    """Validates and idempotently inserts a per-server daily guild roster watch completion entry."""
    params = CreateGuildRosterWatchPostInput(
        server_id=server_id,
        utc_day=utc_day,
        departed_count=departed_count,
        missing_guild_count=missing_guild_count,
        posted_at=posted_at,
    )

    async def _write(session: AsyncSession) -> GuildRosterWatchPostRecord | None:
        return await executors.insert_guild_roster_watch_post_row(
            session=session,
            server_id=params.server_id,
            utc_day=params.utc_day,
            departed_count=params.departed_count,
            missing_guild_count=params.missing_guild_count,
            posted_at=params.posted_at,
        )

    return await run_transaction(_write, idempotent=True)
