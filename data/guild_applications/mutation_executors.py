"""Pure SQLAlchemy async mutation executors and advisory lock helpers for guild applications."""

from collections.abc import Mapping, Sequence
from datetime import datetime

from sqlalchemy import BigInteger, Text, case, cast, delete, func, insert, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from data.guild_applications import executors
from data.guild_applications.constants import (
    ACTIVE_GUILD_APPLICATION_STATUSES,
    WAITLIST_GUILD_APPLICATION_STATUSES,
    GuildApplicationResolutionReason,
    GuildApplicationRoleAction,
    GuildApplicationStatus,
)
from data.guild_applications.models import (
    GuildApplication,
    ServerApplicationConfig,
    ServerApplicationGuild,
    ServerApplicationGuildQuestion,
    ServerApplicationGuildRole,
)
from data.guild_applications.types import (
    GuildApplicationKey,
    WaitlistPositionRow,
    WaitlistPositionShift,
)
from utils.types import UNSET, UnsetType


def _clone_detached_guild_application(
    *,
    application: GuildApplication,
    guild_config_id: int | None,
) -> GuildApplication:
    """Copies scalar columns into a detached `GuildApplication` snapshot (avoiding expired attributes)."""
    values = {column.name: getattr(application, column.name) for column in GuildApplication.__table__.columns}
    values["guild_config_id"] = guild_config_id
    return GuildApplication(**values)


async def lock_application_config_for_update(
    *,
    session: AsyncSession,
    server_id: int,
) -> None:
    """Acquires the transaction-scoped server config advisory lock (outer DB lock in hierarchy)."""
    statement = select(
        func.pg_advisory_xact_lock(
            func.hashtextextended(
                cast(f"guild_applications_config:{server_id}", Text),
                cast(0, BigInteger),
            )
        )
    )
    await session.execute(statement)


async def lock_guild_applications_for_update(
    *,
    session: AsyncSession,
    server_id: int,
    world: str,
    normalized_guild_name: str,
) -> None:
    """Acquires the transaction-scoped per-guild advisory lock (always after server config lock when paired)."""
    lock_key = f"guild_applications_guild:{server_id}:{world}:{normalized_guild_name}"
    statement = select(
        func.pg_advisory_xact_lock(
            func.hashtextextended(
                cast(lock_key, Text),
                cast(0, BigInteger),
            )
        )
    )
    await session.execute(statement)


async def upsert_server_application_config_row(
    *,
    session: AsyncSession,
    server_id: int,
    curr_time: datetime,
    landing_channel_id: int | UnsetType | None = UNSET,
    waitlist_status_channel_id: int | UnsetType | None = UNSET,
    waitlist_status_message_id: int | UnsetType | None = UNSET,
    waitlist_role_id: int | UnsetType | None = UNSET,
    load_guilds: bool = True,
) -> ServerApplicationConfig:
    """Inserts or partially updates a `server_application_configs` row for `server_id`."""
    optional_updates: dict[str, object] = {}
    if not isinstance(landing_channel_id, UnsetType):
        optional_updates["landing_channel_id"] = landing_channel_id
    if not isinstance(waitlist_status_channel_id, UnsetType):
        optional_updates["waitlist_status_channel_id"] = waitlist_status_channel_id
    if not isinstance(waitlist_status_message_id, UnsetType):
        optional_updates["waitlist_status_message_id"] = waitlist_status_message_id
    if not isinstance(waitlist_role_id, UnsetType):
        optional_updates["waitlist_role_id"] = waitlist_role_id

    insert_values: dict[str, object] = {
        "server_id": server_id,
        "created_at": curr_time,
        "updated_at": curr_time,
        **optional_updates,
    }
    insert_statement = pg_insert(ServerApplicationConfig).values(**insert_values)
    update_values: dict[str, object] = {
        "updated_at": insert_statement.excluded.updated_at,
        **{col_name: insert_statement.excluded[col_name] for col_name in optional_updates},
    }
    upsert_statement = insert_statement.on_conflict_do_update(
        index_elements=[ServerApplicationConfig.server_id],
        set_=update_values,
    ).returning(ServerApplicationConfig)
    statement = (
        select(ServerApplicationConfig).from_statement(upsert_statement).execution_options(populate_existing=True)
    )
    if load_guilds:
        statement = statement.options(
            selectinload(ServerApplicationConfig.guilds).selectinload(ServerApplicationGuild.roles),
            selectinload(ServerApplicationConfig.guilds).selectinload(ServerApplicationGuild.questions),
        )
    result = await session.execute(statement)
    return result.scalar_one()


async def insert_application_guild_row(
    *,
    session: AsyncSession,
    server_id: int,
    world: str,
    normalized_guild_name: str,
    guild_name: str,
    sort_order: int,
    curr_time: datetime,
) -> ServerApplicationGuild:
    """Inserts a new `server_application_guilds` row and returns the persisted record."""
    insert_statement = (
        pg_insert(ServerApplicationGuild)
        .values(
            server_id=server_id,
            world=world,
            normalized_guild_name=normalized_guild_name,
            guild_name=guild_name,
            sort_order=sort_order,
            created_at=curr_time,
            updated_at=curr_time,
        )
        .returning(ServerApplicationGuild)
    )
    statement = (
        select(ServerApplicationGuild).from_statement(insert_statement).execution_options(populate_existing=True)
    )
    result = await session.execute(statement)
    return result.scalar_one()


async def update_application_guild_row(
    *,
    session: AsyncSession,
    guild_config_id: int,
    server_id: int,
    values: Mapping[str, object],
    curr_time: datetime,
    reload: bool = True,
) -> ServerApplicationGuild | None:
    """Updates scalar columns on one guild config row, optionally reloading roles and questions."""
    update_values = dict(values)
    update_values["updated_at"] = curr_time
    update_stmt = (
        update(ServerApplicationGuild)
        .where(
            ServerApplicationGuild.id == guild_config_id,
            ServerApplicationGuild.server_id == server_id,
        )
        .values(**update_values)
        .returning(ServerApplicationGuild.id)
        .execution_options(synchronize_session=False)
    )
    updated_id = await session.scalar(update_stmt)
    if updated_id is None or not reload:
        return None
    return await executors.select_application_guild_by_id(
        session=session,
        server_id=server_id,
        guild_config_id=updated_id,
    )


async def replace_application_guild_roles_rows(
    *,
    session: AsyncSession,
    guild_config_id: int,
    role_ids_by_action: Mapping[GuildApplicationRoleAction, Sequence[int]],
    curr_time: datetime,
) -> None:
    """Replaces role rows for the specified `action_kind` buckets while preserving caller order."""
    if not role_ids_by_action:
        return
    target_actions = tuple(role_ids_by_action.keys())
    # Delete only the target action buckets first so untouched outcome lists stay intact.
    await session.execute(
        delete(ServerApplicationGuildRole)
        .where(
            ServerApplicationGuildRole.guild_config_id == guild_config_id,
            ServerApplicationGuildRole.action_kind.in_(target_actions),
        )
        .execution_options(synchronize_session=False)
    )
    rows = [
        {
            "guild_config_id": guild_config_id,
            "action_kind": action_kind,
            "role_id": role_id,
            "created_at": curr_time,
        }
        for action_kind, role_ids in role_ids_by_action.items()
        for role_id in role_ids
    ]
    if rows:
        await session.execute(insert(ServerApplicationGuildRole), rows)


async def replace_application_guild_questions_rows(
    *,
    session: AsyncSession,
    guild_config_id: int,
    prompts: Sequence[str],
    curr_time: datetime,
) -> None:
    """Replaces all ordered question rows for a guild with contiguous `1..N` positions."""
    await session.execute(
        delete(ServerApplicationGuildQuestion)
        .where(ServerApplicationGuildQuestion.guild_config_id == guild_config_id)
        .execution_options(synchronize_session=False)
    )
    if not prompts:
        return
    rows = [
        {
            "guild_config_id": guild_config_id,
            "position": position,
            "prompt": prompt,
            "created_at": curr_time,
            "updated_at": curr_time,
        }
        for position, prompt in enumerate(prompts, start=1)
    ]
    await session.execute(insert(ServerApplicationGuildQuestion), rows)


async def delete_application_guild_row(
    *,
    session: AsyncSession,
    server_id: int,
    guild_config_id: int,
) -> None:
    """Deletes a `server_application_guilds` row matching `(guild_config_id, server_id)`."""
    await session.execute(
        delete(ServerApplicationGuild)
        .where(
            ServerApplicationGuild.id == guild_config_id,
            ServerApplicationGuild.server_id == server_id,
        )
        .execution_options(synchronize_session=False)
    )


async def delete_server_application_config_row(
    *,
    session: AsyncSession,
    server_id: int,
) -> None:
    """Deletes a `server_application_configs` row for `server_id`."""
    await session.execute(
        delete(ServerApplicationConfig)
        .where(ServerApplicationConfig.server_id == server_id)
        .execution_options(synchronize_session=False)
    )


async def select_application_guild_exists_matching(
    *,
    session: AsyncSession,
    guild_config_id: int,
    server_id: int,
    world: str,
    normalized_guild_name: str,
) -> bool:
    """Returns True when `guild_config_id` exists and matches `(server_id, world, normalized_guild_name)`."""
    statement = select(ServerApplicationGuild.id).where(
        ServerApplicationGuild.id == guild_config_id,
        ServerApplicationGuild.server_id == server_id,
        ServerApplicationGuild.world == world,
        ServerApplicationGuild.normalized_guild_name == normalized_guild_name,
    )
    return (await session.scalar(statement)) is not None


async def select_application_guild_identity(
    *,
    session: AsyncSession,
    application_id: int,
    server_id: int,
) -> GuildApplicationKey | None:
    """Reads the immutable `(world, normalized_guild_name)` key without locking so advisory locks run first."""
    statement = select(
        GuildApplication.world,
        GuildApplication.normalized_guild_name,
    ).where(
        GuildApplication.id == application_id,
        GuildApplication.server_id == server_id,
    )
    row = (await session.execute(statement)).one_or_none()
    if row is None:
        return None
    return GuildApplicationKey(world=row.world, normalized_guild_name=row.normalized_guild_name)


async def select_active_guild_applications_for_update(
    *,
    session: AsyncSession,
    server_id: int,
    world: str | None = None,
    normalized_guild_name: str | None = None,
) -> list[GuildApplication]:
    """Locks active applications (`draft`, `open`, `waitlist_pending`, `waitlisted`) ordered by `id ASC`."""
    predicates = [
        GuildApplication.server_id == server_id,
        GuildApplication.status.in_(ACTIVE_GUILD_APPLICATION_STATUSES),
    ]
    if world is not None:
        predicates.append(GuildApplication.world == world)
    if normalized_guild_name is not None:
        predicates.append(GuildApplication.normalized_guild_name == normalized_guild_name)
    statement = (
        select(GuildApplication)
        .where(*predicates)
        .order_by(GuildApplication.id.asc())
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    result = await session.scalars(statement)
    return list(result.all())


async def count_guild_waitlist_rows(
    *,
    session: AsyncSession,
    server_id: int,
    world: str,
    normalized_guild_name: str,
) -> int:
    """Counts waitlisted (`waitlist_pending` and `waitlisted`) rows for a guild."""
    statement = select(func.count(GuildApplication.id)).where(
        GuildApplication.server_id == server_id,
        GuildApplication.world == world,
        GuildApplication.normalized_guild_name == normalized_guild_name,
        GuildApplication.status.in_(WAITLIST_GUILD_APPLICATION_STATUSES),
    )
    return int(await session.scalar(statement) or 0)


async def select_guild_waitlist_positions_for_update(
    *,
    session: AsyncSession,
    server_id: int,
    world: str,
    normalized_guild_name: str,
) -> list[WaitlistPositionRow]:
    """Locks all waitlisted rows for a guild ordered by position, projecting only scalar columns."""
    statement = (
        select(
            GuildApplication.id,
            GuildApplication.status,
            GuildApplication.waitlist_position,
            GuildApplication.thread_id,
            GuildApplication.thread_status_message_id,
            GuildApplication.waitlist_prompt_message_id,
        )
        .where(
            GuildApplication.server_id == server_id,
            GuildApplication.world == world,
            GuildApplication.normalized_guild_name == normalized_guild_name,
            GuildApplication.status.in_(WAITLIST_GUILD_APPLICATION_STATUSES),
        )
        .order_by(GuildApplication.waitlist_position.asc(), GuildApplication.id.asc())
        .with_for_update()
    )
    rows = (await session.execute(statement)).all()
    return [
        WaitlistPositionRow(
            application_id=row.id,
            status=row.status,
            waitlist_position=row.waitlist_position,
            thread_id=row.thread_id,
            thread_status_message_id=row.thread_status_message_id,
            waitlist_prompt_message_id=row.waitlist_prompt_message_id,
        )
        for row in rows
        if row.waitlist_position is not None
    ]


async def insert_guild_application_row(
    *,
    session: AsyncSession,
    values: Mapping[str, object],
) -> GuildApplication:
    """Inserts a new `guild_applications` row and returns the persisted ORM record."""
    insert_statement = pg_insert(GuildApplication).values(**dict(values)).returning(GuildApplication)
    statement = select(GuildApplication).from_statement(insert_statement).execution_options(populate_existing=True)
    result = await session.execute(statement)
    return result.scalar_one()


async def apply_waitlist_positions_update(
    *,
    session: AsyncSession,
    positions_by_app_id: Mapping[int, int],
    curr_time: datetime,
) -> None:
    """Updates waitlist positions in a single `CASE` statement (relies on deferrable unique constraint)."""
    if not positions_by_app_id:
        return
    position_expr = case(
        *((GuildApplication.id == app_id, new_pos) for app_id, new_pos in positions_by_app_id.items()),
        else_=GuildApplication.waitlist_position,
    )
    await session.execute(
        update(GuildApplication)
        .where(GuildApplication.id.in_(tuple(positions_by_app_id.keys())))
        .values(waitlist_position=position_expr, updated_at=curr_time)
        .execution_options(synchronize_session=False)
    )


async def compact_waitlist_after_removal(
    *,
    session: AsyncSession,
    server_id: int,
    world: str,
    normalized_guild_name: str,
    removed_position: int,
    curr_time: datetime,
) -> tuple[WaitlistPositionShift, ...]:
    """Shifts waitlist rows above `removed_position` down by one inside the active transaction."""
    # Project only scalar columns so compaction avoids loading large JSONB answer snapshots.
    statement = (
        select(
            GuildApplication.id,
            GuildApplication.status,
            GuildApplication.waitlist_position,
            GuildApplication.thread_id,
            GuildApplication.thread_status_message_id,
            GuildApplication.waitlist_prompt_message_id,
        )
        .where(
            GuildApplication.server_id == server_id,
            GuildApplication.world == world,
            GuildApplication.normalized_guild_name == normalized_guild_name,
            GuildApplication.status.in_(WAITLIST_GUILD_APPLICATION_STATUSES),
            GuildApplication.waitlist_position > removed_position,
        )
        .order_by(GuildApplication.waitlist_position.asc(), GuildApplication.id.asc())
        .with_for_update()
    )
    rows_to_shift = (await session.execute(statement)).all()
    if not rows_to_shift:
        return ()

    shifts = tuple(
        WaitlistPositionShift(
            application_id=row.id,
            status=row.status,
            old_position=row.waitlist_position,
            new_position=row.waitlist_position - 1,
            thread_id=row.thread_id,
            thread_status_message_id=row.thread_status_message_id,
            waitlist_prompt_message_id=row.waitlist_prompt_message_id,
        )
        for row in rows_to_shift
        if row.waitlist_position is not None
    )
    # Flush the removed row's NULL position first or rely on the deferrable unique constraint at commit.
    await session.execute(
        update(GuildApplication)
        .where(GuildApplication.id.in_(tuple(row.id for row in rows_to_shift)))
        .values(waitlist_position=GuildApplication.waitlist_position - 1, updated_at=curr_time)
        .execution_options(synchronize_session=False)
    )
    return shifts


async def transition_applications_to_guild_removed(
    *,
    session: AsyncSession,
    applications: Sequence[GuildApplication],
    archive_channel_by_guild_key: Mapping[GuildApplicationKey, int | None],
    curr_time: datetime,
) -> tuple[GuildApplication, ...]:
    """Transitions locked active rows to `guild_removed` and returns detached post-delete snapshots."""
    if not applications:
        return ()

    snapshots: list[GuildApplication] = []
    for app in applications:
        guild_key = GuildApplicationKey(world=app.world, normalized_guild_name=app.normalized_guild_name)
        archive_channel_id = archive_channel_by_guild_key.get(guild_key)
        previous_status = app.status
        # Coerce with bool() because unsaved ORM instances leave is_manual_waitlist as None before INSERT flush.
        has_card = bool(app.submitted_at is not None or app.is_manual_waitlist)
        needs_waitlist_role_cleanup = (
            previous_status == GuildApplicationStatus.WAITLISTED and app.assigned_waitlist_role_id is not None
        )

        app.status = GuildApplicationStatus.GUILD_REMOVED
        app.draft_step = None
        app.waitlist_position = None
        app.edit_prompt_message_id = None
        app.thread_delete_after = None
        app.card_resend_pending = False
        app.resolved_at = curr_time
        app.resolution_reason = GuildApplicationResolutionReason.GUILD_REMOVED
        app.card_revision += 1
        app.removal_card_cleanup_pending = has_card
        app.removal_thread_cleanup_pending = app.thread_id is not None
        app.removal_archive_channel_id = archive_channel_id if has_card else None
        app.removal_waitlist_role_id = app.assigned_waitlist_role_id if needs_waitlist_role_cleanup else None
        app.removal_waitlist_role_cleanup_pending = needs_waitlist_role_cleanup
        app.updated_at = curr_time
        snapshots.append(_clone_detached_guild_application(application=app, guild_config_id=None))

    # Flush BEFORE deleting parent server_application_guilds rows so ON DELETE SET NULL
    # satisfies the active_requires_guild_config CHECK constraint.
    await session.flush()
    return tuple(snapshots)
