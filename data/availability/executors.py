from collections.abc import Sequence
from datetime import date, datetime

from sqlalchemy import delete, exists, insert, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from data.availability.constants import AvailabilityOverrideMode
from data.availability.models import (
    UserAvailabilityOverride,
    UserAvailabilityOverrideWindow,
    UserAvailabilityProfile,
    UserAvailabilityWindow,
)
from data.availability.types import (
    AvailabilityOverride,
    UserAvailabilityBatchEntry,
    UserAvailabilitySnapshot,
    WeeklyAvailabilityWindow,
)
from data.user_settings.models import UserSettings


async def select_user_availability_profile(
    *,
    session: AsyncSession,
    user_id: int,
) -> UserAvailabilityProfile | None:
    """Selects a `UserAvailabilityProfile` with ordered `windows` and `overrides` loaded.

    Args:
        session: Active SQLAlchemy async session.
        user_id: Normalized user Discord snowflake ID.

    Returns:
        The matching `UserAvailabilityProfile` with child collections loaded, or `None` if missing.
    """
    statement = (
        select(UserAvailabilityProfile)
        .where(UserAvailabilityProfile.user_id == user_id)
        .options(
            selectinload(UserAvailabilityProfile.windows),
            selectinload(UserAvailabilityProfile.overrides).selectinload(UserAvailabilityOverride.windows),
        )
        .execution_options(populate_existing=True)
    )
    return await session.scalar(statement)


async def _select_profile_windows_and_overrides(
    *,
    session: AsyncSession,
    profile_user_ids: Sequence[int],
    override_start_date: date | None = None,
    override_end_date: date | None = None,
) -> tuple[dict[int, list[WeeklyAvailabilityWindow]], dict[int, list[AvailabilityOverride]]]:
    if not profile_user_ids:
        return {}, {}

    windows_by_user: dict[int, list[WeeklyAvailabilityWindow]] = {}
    overrides_by_user: dict[int, list[AvailabilityOverride]] = {}

    windows_statement = (
        select(
            UserAvailabilityWindow.user_id,
            UserAvailabilityWindow.day_of_week,
            UserAvailabilityWindow.start_minute,
            UserAvailabilityWindow.end_minute,
        )
        .where(UserAvailabilityWindow.user_id.in_(profile_user_ids))
        .order_by(
            UserAvailabilityWindow.user_id.asc(),
            UserAvailabilityWindow.day_of_week.asc(),
            UserAvailabilityWindow.start_minute.asc(),
        )
    )
    window_rows = (await session.execute(windows_statement)).all()
    for row in window_rows:
        windows_by_user.setdefault(row.user_id, []).append(
            WeeklyAvailabilityWindow(
                day_of_week=row.day_of_week,
                start_minute=row.start_minute,
                end_minute=row.end_minute,
            )
        )

    override_filters: list[object] = [UserAvailabilityOverride.user_id.in_(profile_user_ids)]
    if override_start_date is not None:
        override_filters.append(UserAvailabilityOverride.override_date >= override_start_date)
    if override_end_date is not None:
        override_filters.append(UserAvailabilityOverride.override_date <= override_end_date)

    overrides_statement = (
        select(UserAvailabilityOverride)
        .where(*override_filters)
        .options(selectinload(UserAvailabilityOverride.windows))
        .order_by(
            UserAvailabilityOverride.user_id.asc(),
            UserAvailabilityOverride.override_date.asc(),
            UserAvailabilityOverride.id.asc(),
        )
        .execution_options(populate_existing=True)
    )
    override_rows = (await session.scalars(overrides_statement)).all()
    for override in override_rows:
        overrides_by_user.setdefault(override.user_id, []).append(override.to_override())

    return windows_by_user, overrides_by_user


async def select_users_availability(
    *,
    session: AsyncSession,
    user_ids: Sequence[int],
    override_start_date: date | None = None,
    override_end_date: date | None = None,
) -> list[UserAvailabilityBatchEntry]:
    """Batch-selects timezones, weekly windows, and bounded overrides for multiple users.

    Args:
        session: Active SQLAlchemy async session.
        user_ids: Sequence of normalized user Discord snowflake IDs.
        override_start_date: Optional inclusive lower bound for override dates.
        override_end_date: Optional inclusive upper bound for override dates.

    Returns:
        List of `UserAvailabilityBatchEntry` items in deduplicated `user_ids` order.
    """
    ordered_ids = list(dict.fromkeys(user_ids))
    if not ordered_ids:
        return []

    meta_statement = (
        select(
            UserSettings.user_id,
            UserSettings.timezone,
            UserAvailabilityProfile.created_at,
            UserAvailabilityProfile.updated_at,
        )
        .outerjoin(
            UserAvailabilityProfile,
            UserAvailabilityProfile.user_id == UserSettings.user_id,
        )
        .where(UserSettings.user_id.in_(ordered_ids))
    )
    meta_rows = (await session.execute(meta_statement)).all()
    meta_by_user = {row.user_id: row for row in meta_rows}
    profile_user_ids = [row.user_id for row in meta_rows if row.updated_at is not None]

    windows_by_user, overrides_by_user = await _select_profile_windows_and_overrides(
        session=session,
        profile_user_ids=profile_user_ids,
        override_start_date=override_start_date,
        override_end_date=override_end_date,
    )

    entries: list[UserAvailabilityBatchEntry] = []
    for user_id in ordered_ids:
        meta = meta_by_user.get(user_id)
        if meta is None or meta.updated_at is None:
            snapshot = UserAvailabilitySnapshot(user_id=user_id)
        else:
            snapshot = UserAvailabilitySnapshot(
                user_id=user_id,
                created_at=meta.created_at,
                updated_at=meta.updated_at,
                weekly_windows=tuple(windows_by_user.get(user_id, ())),
                overrides=tuple(overrides_by_user.get(user_id, ())),
            )
        entries.append(
            UserAvailabilityBatchEntry(
                user_id=user_id,
                timezone=None if meta is None else meta.timezone,
                availability=snapshot,
            )
        )
    return entries


async def select_all_users_availability(
    *,
    session: AsyncSession,
    override_start_date: date | None = None,
    override_end_date: date | None = None,
) -> list[UserAvailabilityBatchEntry]:
    """Batch-selects timezones, weekly windows, and bounded overrides for all users with saved availability.

    Args:
        session: Active SQLAlchemy async session.
        override_start_date: Optional inclusive lower bound for override dates.
        override_end_date: Optional inclusive upper bound for override dates.

    Returns:
        List of `UserAvailabilityBatchEntry` items ordered by `user_id` ascending.
    """
    meta_statement = (
        select(
            UserAvailabilityProfile.user_id,
            UserSettings.timezone,
            UserAvailabilityProfile.created_at,
            UserAvailabilityProfile.updated_at,
        )
        .join(
            UserSettings,
            UserSettings.user_id == UserAvailabilityProfile.user_id,
        )
        .where(UserSettings.timezone.is_not(None))
        .order_by(UserAvailabilityProfile.user_id.asc())
    )
    meta_rows = (await session.execute(meta_statement)).all()
    if not meta_rows:
        return []

    profile_user_ids = [row.user_id for row in meta_rows]
    windows_by_user, overrides_by_user = await _select_profile_windows_and_overrides(
        session=session,
        profile_user_ids=profile_user_ids,
        override_start_date=override_start_date,
        override_end_date=override_end_date,
    )

    return [
        UserAvailabilityBatchEntry(
            user_id=row.user_id,
            timezone=row.timezone,
            availability=UserAvailabilitySnapshot(
                user_id=row.user_id,
                created_at=row.created_at,
                updated_at=row.updated_at,
                weekly_windows=tuple(windows_by_user.get(row.user_id, ())),
                overrides=tuple(overrides_by_user.get(row.user_id, ())),
            ),
        )
        for row in meta_rows
    ]


async def upsert_user_availability_profile_row(
    *,
    session: AsyncSession,
    user_id: int,
    curr_time: datetime,
) -> UserAvailabilityProfile:
    """Inserts or touches a `user_availability_profiles` row for `user_id`.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        user_id: Normalized user Discord snowflake ID.
        curr_time: Current UTC timestamp written to `created_at` (on insert) and `updated_at`.

    Returns:
        The persisted `UserAvailabilityProfile` row.
    """
    insert_statement = pg_insert(UserAvailabilityProfile).values(
        user_id=user_id,
        created_at=curr_time,
        updated_at=curr_time,
    )
    upsert_statement = insert_statement.on_conflict_do_update(
        index_elements=[UserAvailabilityProfile.user_id],
        set_={"updated_at": insert_statement.excluded.updated_at},
    ).returning(UserAvailabilityProfile)
    statement = (
        select(UserAvailabilityProfile).from_statement(upsert_statement).execution_options(populate_existing=True)
    )
    result = await session.execute(statement)
    return result.scalar_one()


async def delete_user_availability_profile_row(
    *,
    session: AsyncSession,
    user_id: int,
) -> bool:
    """Deletes a `user_availability_profiles` row for `user_id` if present.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        user_id: Normalized user Discord snowflake ID.

    Returns:
        `True` if a profile row was deleted, `False` otherwise.
    """
    statement = (
        delete(UserAvailabilityProfile)
        .where(UserAvailabilityProfile.user_id == user_id)
        .execution_options(synchronize_session=False)
    )
    result = await session.execute(statement)
    return int(result.rowcount or 0) > 0


async def delete_user_availability_window_rows(
    *,
    session: AsyncSession,
    user_id: int,
) -> int:
    """Deletes all `user_availability_windows` rows for `user_id`.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        user_id: Normalized user Discord snowflake ID.

    Returns:
        Number of deleted weekly window rows.
    """
    statement = (
        delete(UserAvailabilityWindow)
        .where(UserAvailabilityWindow.user_id == user_id)
        .execution_options(synchronize_session=False)
    )
    result = await session.execute(statement)
    return int(result.rowcount or 0)


async def insert_user_availability_window_rows(
    *,
    session: AsyncSession,
    user_id: int,
    windows: Sequence[WeeklyAvailabilityWindow],
) -> None:
    """Bulk-inserts recurring weekly window rows for `user_id`.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        user_id: Normalized user Discord snowflake ID.
        windows: Validated recurring weekly windows to insert.

    Returns:
        `None`.
    """
    if not windows:
        return None
    rows = [
        {
            "user_id": user_id,
            "day_of_week": window.day_of_week,
            "start_minute": window.start_minute,
            "end_minute": window.end_minute,
        }
        for window in windows
    ]
    await session.execute(insert(UserAvailabilityWindow).values(rows))


async def delete_user_availability_override_rows(
    *,
    session: AsyncSession,
    user_id: int,
    override_dates: Sequence[date] | None = None,
    before_date: date | None = None,
) -> int:
    """Deletes matching `user_availability_overrides` rows for `user_id`.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        user_id: Normalized user Discord snowflake ID.
        override_dates: Optional specific local dates to delete.
        before_date: Optional exclusive upper date bound (`override_date < before_date`).

    Returns:
        Number of deleted override rows.
    """
    filters: list[object] = [UserAvailabilityOverride.user_id == user_id]
    if override_dates is not None:
        ordered_dates = list(dict.fromkeys(override_dates))
        if not ordered_dates:
            return 0
        filters.append(UserAvailabilityOverride.override_date.in_(ordered_dates))
    if before_date is not None:
        filters.append(UserAvailabilityOverride.override_date < before_date)

    statement = delete(UserAvailabilityOverride).where(*filters).execution_options(synchronize_session=False)
    result = await session.execute(statement)
    return int(result.rowcount or 0)


async def upsert_user_availability_override_rows(
    *,
    session: AsyncSession,
    user_id: int,
    overrides: Sequence[AvailabilityOverride],
) -> None:
    """Bulk-upserts special-date overrides and replaces their child window rows.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        user_id: Normalized user Discord snowflake ID.
        overrides: Validated special-date overrides (with unique `override_date` values).

    Returns:
        `None`.
    """
    if not overrides:
        return None

    insert_statement = pg_insert(UserAvailabilityOverride).values(
        [
            {
                "user_id": user_id,
                "override_date": override.override_date,
                "override_mode": override.override_mode,
            }
            for override in overrides
        ]
    )
    upsert_statement = insert_statement.on_conflict_do_update(
        index_elements=[UserAvailabilityOverride.user_id, UserAvailabilityOverride.override_date],
        set_={"override_mode": insert_statement.excluded.override_mode},
    ).returning(UserAvailabilityOverride.id, UserAvailabilityOverride.override_date)
    rows = (await session.execute(upsert_statement)).all()

    override_id_by_date = {row.override_date: row.id for row in rows}
    override_ids = list(override_id_by_date.values())
    if override_ids:
        await session.execute(
            delete(UserAvailabilityOverrideWindow)
            .where(UserAvailabilityOverrideWindow.override_id.in_(override_ids))
            .execution_options(synchronize_session=False)
        )

    window_rows = [
        {
            "override_id": override_id_by_date[override.override_date],
            "start_minute": window.start_minute,
            "end_minute": window.end_minute,
        }
        for override in overrides
        for window in override.windows
    ]
    if window_rows:
        await session.execute(insert(UserAvailabilityOverrideWindow).values(window_rows))


async def update_user_availability_override_mode_rows(
    *,
    session: AsyncSession,
    user_id: int,
    override_dates: Sequence[date],
    override_mode: AvailabilityOverrideMode,
) -> list[date]:
    """Updates `override_mode` for existing override dates belonging to `user_id`.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        user_id: Normalized user Discord snowflake ID.
        override_dates: Local calendar dates whose `override_mode` should be updated.
        override_mode: Target `AvailabilityOverrideMode` value.

    Returns:
        List of `override_date` values that existed and were updated.
    """
    ordered_dates = list(dict.fromkeys(override_dates))
    if not ordered_dates:
        return []

    statement = (
        update(UserAvailabilityOverride)
        .where(
            UserAvailabilityOverride.user_id == user_id,
            UserAvailabilityOverride.override_date.in_(ordered_dates),
        )
        .values(override_mode=override_mode)
        .execution_options(synchronize_session=False)
        .returning(UserAvailabilityOverride.override_date)
    )
    result = await session.scalars(statement)
    return list(result.all())


async def select_expired_availability_override_user_ids(
    *,
    session: AsyncSession,
    cutoff_date: date,
) -> list[int]:
    """Selects distinct user IDs with overrides strictly before `cutoff_date`.

    Args:
        session: Active SQLAlchemy async session.
        cutoff_date: Exclusive upper date bound (`override_date < cutoff_date`).

    Returns:
        Sorted list of distinct `user_id` values with expired overrides.
    """
    statement = (
        select(UserAvailabilityOverride.user_id)
        .distinct()
        .where(UserAvailabilityOverride.override_date < cutoff_date)
        .order_by(UserAvailabilityOverride.user_id.asc())
    )
    result = await session.scalars(statement)
    return list(result.all())


async def delete_expired_availability_override_rows(
    *,
    session: AsyncSession,
    user_ids: Sequence[int],
    cutoff_date: date,
) -> list[int]:
    """Deletes overrides strictly before `cutoff_date` for `user_ids`.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        user_ids: Normalized user Discord snowflake IDs to prune.
        cutoff_date: Exclusive upper date bound (`override_date < cutoff_date`).

    Returns:
        List of `user_id` values for each deleted override row.
    """
    ordered_user_ids = list(dict.fromkeys(user_ids))
    if not ordered_user_ids:
        return []

    statement = (
        delete(UserAvailabilityOverride)
        .where(
            UserAvailabilityOverride.user_id.in_(ordered_user_ids),
            UserAvailabilityOverride.override_date < cutoff_date,
        )
        .execution_options(synchronize_session=False)
        .returning(UserAvailabilityOverride.user_id)
    )
    result = await session.scalars(statement)
    return list(result.all())


async def delete_empty_availability_profile_rows(
    *,
    session: AsyncSession,
    user_ids: Sequence[int],
) -> int:
    """Deletes `user_availability_profiles` rows for `user_ids` that have neither windows nor overrides.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        user_ids: Normalized user Discord snowflake IDs to inspect for emptiness.

    Returns:
        Number of empty profile rows deleted.
    """
    ordered_user_ids = list(dict.fromkeys(user_ids))
    if not ordered_user_ids:
        return 0

    has_windows = exists().where(UserAvailabilityWindow.user_id == UserAvailabilityProfile.user_id)
    has_overrides = exists().where(UserAvailabilityOverride.user_id == UserAvailabilityProfile.user_id)
    statement = (
        delete(UserAvailabilityProfile)
        .where(
            UserAvailabilityProfile.user_id.in_(ordered_user_ids),
            ~has_windows,
            ~has_overrides,
        )
        .execution_options(synchronize_session=False)
    )
    result = await session.execute(statement)
    return int(result.rowcount or 0)
