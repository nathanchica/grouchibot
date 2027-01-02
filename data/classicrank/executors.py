from collections.abc import Sequence
from datetime import date, datetime
from typing import Final, cast

from sqlalchemy import delete, insert, select, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects.postgresql import Insert
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from sqlalchemy.sql.selectable import TypedReturnsRows

from data.classicrank.models import (
    ClassicRankCharacterRecord,
    ClassicRankDailyHistoryRecord,
    ClassicRankGuildRecord,
    ClassicRankGuildRosterMemberRecord,
    ClassicRankGuildRosterSnapshotRecord,
    DailyLevelupPostRecord,
)
from data.classicrank.validators import (
    ValidatedClassicRankCharacterUpsert,
    ValidatedClassicRankGuildRosterMemberUpsert,
    ValidatedClassicRankGuildUpsert,
)
from domain.classicrank.constants import ClassicRankGuildSnapshotKind

CLASSICRANK_UPSERT_BATCH_SIZE: Final[int] = 500

_UPSERT_UPDATE_COLUMNS: Final[tuple[str, ...]] = (
    "name",
    "display_name",
    "level",
    "job",
    "job_tier",
    "job_tier_label",
    "family",
    "fame",
    "overall_rank",
    "job_rank",
    "fame_rank",
    "photo_url",
    "verified",
    "last_checked",
    "level_updated",
    "profile_url",
    "guild_name",
    "source_as_of",
    "fetched_at",
    "updated_at",
)

_GUILD_UPSERT_UPDATE_COLUMNS: Final[tuple[str, ...]] = (
    "name",
    "display_name",
    "classicrank_id",
    "game_guild_id",
    "emblem_image_url",
    "guild_masters",
    "guild_type",
    "claimed",
    "verified",
    "capacity",
    "members",
    "active_7d",
    "total_level",
    "average_level",
    "top15_average_level",
    "levels_7d",
    "guild_power_score",
    "guild_power_rank",
    "guild_power_world_rank",
    "guild_power_rank_yesterday",
    "url",
    "source_updated_at",
    "fetched_at",
    "updated_at",
)


def _build_upsert_values(
    *,
    character: ValidatedClassicRankCharacterUpsert,
    curr_time: datetime,
    source_as_of: datetime | None = None,
) -> dict[str, object]:
    return {
        "world": character.world,
        "normalized_name": character.normalized_name,
        "name": character.name,
        "display_name": character.display_name,
        "level": character.level,
        "job": character.job,
        "job_tier": character.job_tier,
        "job_tier_label": character.job_tier_label,
        "family": character.family,
        "fame": character.fame,
        "overall_rank": character.overall_rank,
        "job_rank": character.job_rank,
        "fame_rank": character.fame_rank,
        "photo_url": character.photo_url,
        "verified": character.verified,
        "last_checked": character.last_checked,
        "level_updated": character.level_updated,
        "profile_url": character.profile_url,
        "guild_name": character.guild_name,
        "source_as_of": source_as_of,
        "fetched_at": curr_time,
        "created_at": curr_time,
        "updated_at": curr_time,
    }


def _build_guild_upsert_values(
    *,
    guild: ValidatedClassicRankGuildUpsert,
    curr_time: datetime,
) -> dict[str, object]:
    power = guild.guild_power
    return {
        "world": guild.world,
        "normalized_name": guild.normalized_name,
        "name": guild.name,
        "display_name": guild.display_name,
        "classicrank_id": guild.classicrank_id,
        "game_guild_id": guild.game_guild_id,
        "emblem_image_url": guild.emblem_image_url,
        "guild_masters": list(guild.guild_masters),
        "guild_type": guild.guild_type,
        "claimed": guild.claimed,
        "verified": guild.verified,
        "capacity": guild.capacity,
        "members": guild.members,
        "active_7d": guild.active_7d,
        "total_level": guild.total_level,
        "average_level": guild.average_level,
        "top15_average_level": guild.top15_average_level,
        "levels_7d": guild.levels_7d,
        "guild_power_score": power.score if power is not None else None,
        "guild_power_rank": power.rank if power is not None else None,
        "guild_power_world_rank": power.world_rank if power is not None else None,
        "guild_power_rank_yesterday": power.rank_yesterday if power is not None else None,
        "url": guild.url,
        "source_updated_at": guild.updated_at,
        "fetched_at": curr_time,
        "created_at": curr_time,
        "updated_at": curr_time,
    }


def _build_conflict_update_set(*, insert_stmt: Insert) -> dict[str, object]:
    excluded = insert_stmt.excluded
    return {column: getattr(excluded, column) for column in _UPSERT_UPDATE_COLUMNS}


def _build_upsert_statement(
    *,
    values: dict[str, object] | list[dict[str, object]],
) -> TypedReturnsRows[ClassicRankCharacterRecord]:
    insert_statement = pg_insert(ClassicRankCharacterRecord).values(values)
    upsert_statement = insert_statement.on_conflict_do_update(
        index_elements=[ClassicRankCharacterRecord.world, ClassicRankCharacterRecord.normalized_name],
        set_=_build_conflict_update_set(insert_stmt=insert_statement),
    ).returning(ClassicRankCharacterRecord)
    # Select.from_statement is typed as ExecutableReturnsRows in SQLAlchemy stubs, so cast to preserve row typing.
    return cast(
        TypedReturnsRows[ClassicRankCharacterRecord],
        select(ClassicRankCharacterRecord).from_statement(upsert_statement).execution_options(populate_existing=True),
    )


async def select_classicrank_character(
    *,
    session: AsyncSession,
    world: str,
    normalized_name: str,
) -> ClassicRankCharacterRecord | None:
    """Selects a cached `ClassicRankCharacterRecord` by `(world, normalized_name)`.

    Args:
        session: Active SQLAlchemy async session.
        world: Lowercase ClassicRank world identifier.
        normalized_name: Case-insensitive NFC-normalized character key.

    Returns:
        The matching `ClassicRankCharacterRecord`, or `None` if not stored.
    """
    statement = (
        select(ClassicRankCharacterRecord)
        .where(
            ClassicRankCharacterRecord.world == world,
            ClassicRankCharacterRecord.normalized_name == normalized_name,
        )
        .execution_options(populate_existing=True)
    )
    return await session.scalar(statement)


async def select_classicrank_characters(
    *,
    session: AsyncSession,
    world: str,
    normalized_names: Sequence[str],
) -> list[ClassicRankCharacterRecord]:
    """Selects cached `ClassicRankCharacterRecord` rows for a batch of normalized character keys.

    Args:
        session: Active SQLAlchemy async session.
        world: Lowercase ClassicRank world identifier.
        normalized_names: Deduplicated case-insensitive NFC-normalized character keys.

    Returns:
        Matching `ClassicRankCharacterRecord` rows ordered by `normalized_name` ascending.
    """
    unique_names = list(dict.fromkeys(normalized_names))
    if not unique_names:
        return []

    statement = (
        select(ClassicRankCharacterRecord)
        .where(
            ClassicRankCharacterRecord.world == world,
            ClassicRankCharacterRecord.normalized_name.in_(unique_names),
        )
        .order_by(ClassicRankCharacterRecord.normalized_name.asc())
        .execution_options(populate_existing=True)
    )
    result = await session.scalars(statement)
    return list(result.all())


async def upsert_classicrank_character_row(
    *,
    session: AsyncSession,
    character: ValidatedClassicRankCharacterUpsert,
    curr_time: datetime,
    source_as_of: datetime | None = None,
) -> ClassicRankCharacterRecord:
    """Inserts or updates a single `classicrank_characters` row and returns the persisted record.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        character: Validated character snapshot payload.
        curr_time: Current UTC timestamp written to `fetched_at`, `updated_at`, and `created_at` (on insert).
        source_as_of: Optional batch `as_of` timestamp reported by the ClassicRank API.

    Returns:
        The persisted `ClassicRankCharacterRecord` row.
    """
    statement = _build_upsert_statement(
        values=_build_upsert_values(character=character, curr_time=curr_time, source_as_of=source_as_of)
    )
    result = await session.execute(statement)
    return result.scalar_one()


async def upsert_classicrank_character_rows(
    *,
    session: AsyncSession,
    characters: Sequence[ValidatedClassicRankCharacterUpsert],
    curr_time: datetime,
    source_as_of: datetime | None = None,
) -> list[ClassicRankCharacterRecord]:
    """Atomically inserts or updates a deduplicated batch of `classicrank_characters` rows.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        characters: Validated and deduplicated character snapshot payloads.
        curr_time: Current UTC timestamp written to `fetched_at`, `updated_at`, and `created_at` (on insert).
        source_as_of: Optional batch `as_of` timestamp reported by the ClassicRank API.

    Returns:
        List of persisted `ClassicRankCharacterRecord` rows.
    """
    if not characters:
        return []

    sorted_characters = sorted(characters, key=lambda item: (item.world, item.normalized_name))
    persisted: list[ClassicRankCharacterRecord] = []
    for start in range(0, len(sorted_characters), CLASSICRANK_UPSERT_BATCH_SIZE):
        chunk = sorted_characters[start : start + CLASSICRANK_UPSERT_BATCH_SIZE]
        values = [
            _build_upsert_values(character=item, curr_time=curr_time, source_as_of=source_as_of) for item in chunk
        ]
        statement = _build_upsert_statement(values=values)
        result = await session.scalars(statement)
        persisted.extend(result.all())
    return persisted


async def delete_classicrank_character_row(
    *,
    session: AsyncSession,
    world: str,
    normalized_name: str,
) -> ClassicRankCharacterRecord | None:
    """Deletes a `classicrank_characters` row matching `(world, normalized_name)` and returns it.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        world: Lowercase ClassicRank world identifier.
        normalized_name: Case-insensitive NFC-normalized character key.

    Returns:
        The deleted `ClassicRankCharacterRecord`, or `None` if no matching row existed.
    """
    returning_statement = (
        delete(ClassicRankCharacterRecord)
        .where(
            ClassicRankCharacterRecord.world == world,
            ClassicRankCharacterRecord.normalized_name == normalized_name,
        )
        .execution_options(synchronize_session=False)
        .returning(*ClassicRankCharacterRecord.__table__.columns)
    )
    row = (await session.execute(returning_statement)).one_or_none()
    if row is None:
        return None
    return ClassicRankCharacterRecord(**dict(row._mapping))


async def delete_classicrank_character_rows(
    *,
    session: AsyncSession,
    world: str,
    normalized_names: Sequence[str],
) -> int:
    """Deletes `classicrank_characters` rows matching `(world, normalized_name)` in one statement.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        world: Lowercase ClassicRank world identifier.
        normalized_names: Case-insensitive NFC-normalized character keys to delete.

    Returns:
        Number of deleted rows.
    """
    unique_names = list(dict.fromkeys(normalized_names))
    if not unique_names:
        return 0

    statement = (
        delete(ClassicRankCharacterRecord)
        .where(
            ClassicRankCharacterRecord.world == world,
            ClassicRankCharacterRecord.normalized_name.in_(unique_names),
        )
        .execution_options(synchronize_session=False)
        .returning(ClassicRankCharacterRecord.normalized_name)
    )
    deleted = await session.scalars(statement)
    return len(list(deleted.all()))


def _build_daily_history_values(
    *,
    snapshot: ValidatedClassicRankCharacterUpsert,
    utc_day: date,
    recorded_at: datetime,
) -> dict[str, object]:
    return {
        "world": snapshot.world,
        "normalized_name": snapshot.normalized_name,
        "utc_day": utc_day,
        "level": snapshot.level,
        "fame": snapshot.fame,
        "overall_rank": snapshot.overall_rank,
        "recorded_at": recorded_at,
    }


def _build_daily_history_write_statement(
    *,
    values: dict[str, object] | list[dict[str, object]],
    update_on_conflict: bool,
) -> TypedReturnsRows[ClassicRankDailyHistoryRecord]:
    # Target the composite primary key so each character can have at most one row per UTC day and world.
    insert_statement = pg_insert(ClassicRankDailyHistoryRecord).values(values)
    conflict_columns = [
        ClassicRankDailyHistoryRecord.world,
        ClassicRankDailyHistoryRecord.normalized_name,
        ClassicRankDailyHistoryRecord.utc_day,
    ]
    if update_on_conflict:
        excluded = insert_statement.excluded
        write_statement = insert_statement.on_conflict_do_update(
            index_elements=conflict_columns,
            set_={
                "level": excluded.level,
                "fame": excluded.fame,
                "overall_rank": excluded.overall_rank,
                "recorded_at": excluded.recorded_at,
            },
        )
    else:
        write_statement = insert_statement.on_conflict_do_nothing(index_elements=conflict_columns)

    # Select.from_statement is typed as ExecutableReturnsRows in SQLAlchemy stubs, so cast to preserve row typing.
    return cast(
        TypedReturnsRows[ClassicRankDailyHistoryRecord],
        select(ClassicRankDailyHistoryRecord)
        .from_statement(write_statement.returning(ClassicRankDailyHistoryRecord))
        .execution_options(populate_existing=True),
    )


async def select_classicrank_daily_history_for_day(
    *,
    session: AsyncSession,
    world: str,
    normalized_names: Sequence[str],
    utc_day: date,
) -> dict[str, ClassicRankDailyHistoryRecord]:
    """Selects daily history snapshots for `normalized_names` on `utc_day`.

    Args:
        session: Active SQLAlchemy async session.
        world: Lowercase ClassicRank world identifier.
        normalized_names: Case-insensitive NFC-normalized character keys.
        utc_day: Target UTC calendar date.

    Returns:
        Mapping of `normalized_name` to `ClassicRankDailyHistoryRecord` for `utc_day`.
    """
    unique_names = list(dict.fromkeys(normalized_names))
    if not unique_names:
        return {}

    statement = (
        select(ClassicRankDailyHistoryRecord)
        .where(
            ClassicRankDailyHistoryRecord.world == world,
            ClassicRankDailyHistoryRecord.normalized_name.in_(unique_names),
            ClassicRankDailyHistoryRecord.utc_day == utc_day,
        )
        .execution_options(populate_existing=True)
    )
    rows = (await session.scalars(statement)).all()
    return {row.normalized_name: row for row in rows}


async def select_latest_prior_classicrank_history(
    *,
    session: AsyncSession,
    world: str,
    normalized_names: Sequence[str],
    before_day: date,
) -> dict[str, ClassicRankDailyHistoryRecord]:
    """Selects each character's most recent daily history snapshot strictly before `before_day`.

    Args:
        session: Active SQLAlchemy async session.
        world: Lowercase ClassicRank world identifier.
        normalized_names: Case-insensitive NFC-normalized character keys.
        before_day: Exclusive upper-bound UTC calendar date.

    Returns:
        Mapping of `normalized_name` to the latest prior `ClassicRankDailyHistoryRecord`.
    """
    unique_names = list(dict.fromkeys(normalized_names))
    if not unique_names:
        return {}

    # PostgreSQL DISTINCT ON picks the first row per character when ordered by utc_day DESC,
    # so missed days still fall back to the character's most recent recorded snapshot.
    statement = (
        select(ClassicRankDailyHistoryRecord)
        .where(
            ClassicRankDailyHistoryRecord.world == world,
            ClassicRankDailyHistoryRecord.normalized_name.in_(unique_names),
            ClassicRankDailyHistoryRecord.utc_day < before_day,
        )
        .order_by(
            ClassicRankDailyHistoryRecord.normalized_name.asc(),
            ClassicRankDailyHistoryRecord.utc_day.desc(),
        )
        .ext(postgresql.distinct_on(ClassicRankDailyHistoryRecord.normalized_name))
        .execution_options(populate_existing=True)
    )
    rows = (await session.scalars(statement)).all()
    return {row.normalized_name: row for row in rows}


async def select_classicrank_daily_history_in_range(
    *,
    session: AsyncSession,
    world: str,
    normalized_names: Sequence[str],
    start_day: date,
    end_day: date,
) -> dict[str, list[ClassicRankDailyHistoryRecord]]:
    """Selects daily history snapshots for `normalized_names` within `[start_day, end_day]`.

    Args:
        session: Active SQLAlchemy async session.
        world: Lowercase ClassicRank world identifier.
        normalized_names: Case-insensitive NFC-normalized character keys.
        start_day: Inclusive lower-bound UTC calendar date.
        end_day: Inclusive upper-bound UTC calendar date.

    Returns:
        Mapping of `normalized_name` to `ClassicRankDailyHistoryRecord` rows ordered by `utc_day` descending.
    """
    unique_names = list(dict.fromkeys(normalized_names))
    if not unique_names:
        return {}

    # Uses ix_classicrank_daily_history_lookup (world, normalized_name, utc_day DESC) directly.
    statement = (
        select(ClassicRankDailyHistoryRecord)
        .where(
            ClassicRankDailyHistoryRecord.world == world,
            ClassicRankDailyHistoryRecord.normalized_name.in_(unique_names),
            ClassicRankDailyHistoryRecord.utc_day >= start_day,
            ClassicRankDailyHistoryRecord.utc_day <= end_day,
        )
        .order_by(
            ClassicRankDailyHistoryRecord.normalized_name.asc(),
            ClassicRankDailyHistoryRecord.utc_day.desc(),
        )
        .execution_options(populate_existing=True)
    )
    rows = (await session.scalars(statement)).all()
    history_by_name: dict[str, list[ClassicRankDailyHistoryRecord]] = {}
    for row in rows:
        history_by_name.setdefault(row.normalized_name, []).append(row)
    return history_by_name


async def select_daily_levelup_post_server_ids(
    *,
    session: AsyncSession,
    utc_day: date,
) -> set[int]:
    """Selects server IDs that have already recorded a daily level-up post for `utc_day`.

    Args:
        session: Active SQLAlchemy async session.
        utc_day: Target UTC calendar date.

    Returns:
        Set of Discord server IDs with a logged post record for `utc_day`.
    """
    statement = select(DailyLevelupPostRecord.server_id).where(DailyLevelupPostRecord.utc_day == utc_day)
    rows = (await session.scalars(statement)).all()
    return set(rows)


async def _write_classicrank_daily_history_batches(
    *,
    session: AsyncSession,
    snapshots: Sequence[ValidatedClassicRankCharacterUpsert],
    utc_day: date,
    recorded_at: datetime,
    update_on_conflict: bool,
) -> list[ClassicRankDailyHistoryRecord]:
    if not snapshots:
        return []

    # Sort by primary key before batching so concurrent writes acquire row locks in one order.
    sorted_snapshots = sorted(snapshots, key=lambda item: (item.world, item.normalized_name))
    persisted: list[ClassicRankDailyHistoryRecord] = []
    for start in range(0, len(sorted_snapshots), CLASSICRANK_UPSERT_BATCH_SIZE):
        chunk = sorted_snapshots[start : start + CLASSICRANK_UPSERT_BATCH_SIZE]
        values = [
            _build_daily_history_values(snapshot=item, utc_day=utc_day, recorded_at=recorded_at) for item in chunk
        ]
        statement = _build_daily_history_write_statement(values=values, update_on_conflict=update_on_conflict)
        result = await session.scalars(statement)
        persisted.extend(result.all())
    return persisted


async def upsert_classicrank_daily_history_rows(
    *,
    session: AsyncSession,
    snapshots: Sequence[ValidatedClassicRankCharacterUpsert],
    utc_day: date,
    recorded_at: datetime,
) -> list[ClassicRankDailyHistoryRecord]:
    """Atomically inserts or updates daily character history rows for `utc_day`.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        snapshots: Validated and deduplicated character snapshot payloads.
        utc_day: Target UTC calendar date for all rows in the batch.
        recorded_at: UTC timestamp recording when the snapshot was captured.

    Returns:
        List of persisted `ClassicRankDailyHistoryRecord` rows.
    """
    return await _write_classicrank_daily_history_batches(
        session=session,
        snapshots=snapshots,
        utc_day=utc_day,
        recorded_at=recorded_at,
        update_on_conflict=True,
    )


async def insert_classicrank_daily_history_rows(
    *,
    session: AsyncSession,
    snapshots: Sequence[ValidatedClassicRankCharacterUpsert],
    utc_day: date,
    recorded_at: datetime,
) -> list[ClassicRankDailyHistoryRecord]:
    """Atomically inserts daily character history rows for `utc_day`, skipping any already recorded.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        snapshots: Validated and deduplicated character snapshot payloads.
        utc_day: Target UTC calendar date for all rows in the batch.
        recorded_at: UTC timestamp recording when the snapshots were captured.

    Returns:
        List of newly inserted `ClassicRankDailyHistoryRecord` rows.
    """
    return await _write_classicrank_daily_history_batches(
        session=session,
        snapshots=snapshots,
        utc_day=utc_day,
        recorded_at=recorded_at,
        update_on_conflict=False,
    )


async def insert_classicrank_daily_history_row(
    *,
    session: AsyncSession,
    snapshot: ValidatedClassicRankCharacterUpsert,
    utc_day: date,
    recorded_at: datetime,
) -> ClassicRankDailyHistoryRecord | None:
    """Inserts a daily history row only if `(world, normalized_name, utc_day)` does not yet exist.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        snapshot: Validated character snapshot payload.
        utc_day: Target UTC calendar date.
        recorded_at: UTC timestamp recording when the snapshot was captured.

    Returns:
        The newly inserted `ClassicRankDailyHistoryRecord`, or `None` if a row already existed.
    """
    # Use ON CONFLICT DO NOTHING so character registration never overwrites an existing day's baseline.
    statement = _build_daily_history_write_statement(
        values=_build_daily_history_values(snapshot=snapshot, utc_day=utc_day, recorded_at=recorded_at),
        update_on_conflict=False,
    )
    return await session.scalar(statement)


async def insert_daily_levelup_post_row(
    *,
    session: AsyncSession,
    server_id: int,
    utc_day: date,
    levelup_count: int,
    posted_at: datetime,
) -> DailyLevelupPostRecord | None:
    """Records a per-server daily level-up completion log entry if not already logged for `utc_day`.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        server_id: Normalized server Discord snowflake ID.
        utc_day: Target UTC calendar date.
        levelup_count: Total number of level-up entries announced (may be `0`).
        posted_at: UTC timestamp when the announcement run completed.

    Returns:
        The newly inserted `DailyLevelupPostRecord`, or `None` if `utc_day` was already logged.
    """
    # Conflict handling makes grace-window retries idempotent across bot restarts.
    insert_statement = (
        pg_insert(DailyLevelupPostRecord)
        .values(
            {
                "server_id": server_id,
                "utc_day": utc_day,
                "levelup_count": levelup_count,
                "posted_at": posted_at,
            }
        )
        .on_conflict_do_nothing(index_elements=[DailyLevelupPostRecord.server_id, DailyLevelupPostRecord.utc_day])
        .returning(DailyLevelupPostRecord)
    )
    statement = (
        select(DailyLevelupPostRecord).from_statement(insert_statement).execution_options(populate_existing=True)
    )
    return await session.scalar(statement)


async def select_classicrank_guild(
    *,
    session: AsyncSession,
    world: str,
    normalized_name: str,
    include_roster: bool = False,
) -> ClassicRankGuildRecord | None:
    """Selects a stored `ClassicRankGuildRecord` by `(world, normalized_name)`.

    Args:
        session: Active SQLAlchemy async session.
        world: Lowercase ClassicRank world identifier.
        normalized_name: Case-insensitive NFC-normalized guild key.
        include_roster: Whether to eagerly load `roster_members`.

    Returns:
        The matching `ClassicRankGuildRecord`, or `None` if not stored.
    """
    statement = (
        select(ClassicRankGuildRecord)
        .where(
            ClassicRankGuildRecord.world == world,
            ClassicRankGuildRecord.normalized_name == normalized_name,
        )
        .execution_options(populate_existing=True)
    )
    if include_roster:
        statement = statement.options(selectinload(ClassicRankGuildRecord.roster_members))
    return await session.scalar(statement)


async def upsert_classicrank_guild_row(
    *,
    session: AsyncSession,
    guild: ValidatedClassicRankGuildUpsert,
    curr_time: datetime,
) -> ClassicRankGuildRecord:
    """Inserts or updates a `classicrank_guilds` row and returns the persisted record.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        guild: Validated ClassicRank guild payload.
        curr_time: Current UTC timestamp written to `fetched_at`, `updated_at`, and `created_at` (on insert).

    Returns:
        The persisted `ClassicRankGuildRecord` row.
    """
    insert_statement = pg_insert(ClassicRankGuildRecord).values(
        _build_guild_upsert_values(guild=guild, curr_time=curr_time)
    )
    excluded = insert_statement.excluded
    upsert_statement = insert_statement.on_conflict_do_update(
        index_elements=[ClassicRankGuildRecord.world, ClassicRankGuildRecord.normalized_name],
        set_={column: getattr(excluded, column) for column in _GUILD_UPSERT_UPDATE_COLUMNS},
    ).returning(ClassicRankGuildRecord)
    statement = (
        select(ClassicRankGuildRecord).from_statement(upsert_statement).execution_options(populate_existing=True)
    )
    result = await session.execute(statement)
    return result.scalar_one()


async def replace_classicrank_guild_roster_members(
    *,
    session: AsyncSession,
    world: str,
    normalized_guild_name: str,
    members: Sequence[ValidatedClassicRankGuildRosterMemberUpsert],
) -> None:
    """Replaces all latest roster member rows for `(world, normalized_guild_name)`.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        world: Lowercase ClassicRank world identifier.
        normalized_guild_name: Case-insensitive NFC-normalized guild key.
        members: Validated and deduplicated roster member entries to persist.

    Returns:
        `None`.
    """
    # Delete existing rows first so members who left the guild are removed from the latest roster snapshot.
    await session.execute(
        delete(ClassicRankGuildRosterMemberRecord)
        .where(
            ClassicRankGuildRosterMemberRecord.world == world,
            ClassicRankGuildRosterMemberRecord.normalized_guild_name == normalized_guild_name,
        )
        .execution_options(synchronize_session=False)
    )
    if not members:
        return None

    sorted_members = sorted(members, key=lambda item: item.normalized_name)
    for start in range(0, len(sorted_members), CLASSICRANK_UPSERT_BATCH_SIZE):
        chunk = sorted_members[start : start + CLASSICRANK_UPSERT_BATCH_SIZE]
        rows = [
            {
                "world": world,
                "normalized_guild_name": normalized_guild_name,
                "normalized_name": member.normalized_name,
                "name": member.name,
                "level": member.level,
                "job": member.job,
                "role": member.role,
                "guild_master": member.guild_master,
                "joined_at": member.joined_at,
                "seen_in_game": member.seen_in_game,
                "last_seen": member.last_seen,
                "levels_7d": member.levels_7d,
                "probably_left": member.probably_left,
            }
            for member in chunk
        ]
        await session.execute(insert(ClassicRankGuildRosterMemberRecord).values(rows))


async def insert_classicrank_guild_roster_snapshot_row(
    *,
    session: AsyncSession,
    world: str,
    normalized_guild_name: str,
    snapshot_kind: ClassicRankGuildSnapshotKind,
    utc_day: date,
    captured_at: datetime,
    member_names: Sequence[str],
) -> ClassicRankGuildRosterSnapshotRecord | None:
    """Inserts an immutable guild roster snapshot row.

    Daily snapshots use `ON CONFLICT DO NOTHING` against the partial unique index so a shared
    daily snapshot is never overwritten during grace-window retries.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        world: Lowercase ClassicRank world identifier.
        normalized_guild_name: Case-insensitive NFC-normalized guild key.
        snapshot_kind: Whether this is a shared `daily` or per-server `registration` snapshot.
        utc_day: UTC calendar date associated with the snapshot.
        captured_at: UTC timestamp recording when the snapshot was captured.
        member_names: Canonical character names present in the guild roster.

    Returns:
        The newly inserted `ClassicRankGuildRosterSnapshotRecord`, or `None` if a daily snapshot
        already existed for `(world, normalized_guild_name, utc_day)`.
    """
    # Coerce StrEnum inputs so raw strings like "daily" still hit the ON CONFLICT branch.
    resolved_kind = ClassicRankGuildSnapshotKind(snapshot_kind)
    names_list = list(member_names)
    insert_statement = pg_insert(ClassicRankGuildRosterSnapshotRecord).values(
        {
            "world": world,
            "normalized_guild_name": normalized_guild_name,
            "snapshot_kind": resolved_kind,
            "utc_day": utc_day,
            "captured_at": captured_at,
            "member_count": len(names_list),
            "member_names": names_list,
        }
    )
    if resolved_kind is ClassicRankGuildSnapshotKind.DAILY:
        # Target the partial unique index so only one daily snapshot exists per guild and UTC day.
        write_statement = insert_statement.on_conflict_do_nothing(
            index_elements=[
                ClassicRankGuildRosterSnapshotRecord.world,
                ClassicRankGuildRosterSnapshotRecord.normalized_guild_name,
                ClassicRankGuildRosterSnapshotRecord.utc_day,
            ],
            index_where=text("snapshot_kind = 'daily'"),
        ).returning(ClassicRankGuildRosterSnapshotRecord)
    else:
        write_statement = insert_statement.returning(ClassicRankGuildRosterSnapshotRecord)

    statement = (
        select(ClassicRankGuildRosterSnapshotRecord)
        .from_statement(write_statement)
        .execution_options(populate_existing=True)
    )
    return await session.scalar(statement)


async def select_classicrank_guild_daily_snapshots_for_day(
    *,
    session: AsyncSession,
    world: str,
    normalized_guild_names: Sequence[str],
    utc_day: date,
) -> dict[str, ClassicRankGuildRosterSnapshotRecord]:
    """Selects shared daily roster snapshots on `utc_day` keyed by `normalized_guild_name`.

    Args:
        session: Active SQLAlchemy async session.
        world: Lowercase ClassicRank world identifier.
        normalized_guild_names: Case-insensitive NFC-normalized guild keys.
        utc_day: Target UTC calendar date.

    Returns:
        Mapping of `normalized_guild_name` to `ClassicRankGuildRosterSnapshotRecord`.
    """
    unique_names = list(dict.fromkeys(normalized_guild_names))
    if not unique_names:
        return {}

    statement = (
        select(ClassicRankGuildRosterSnapshotRecord)
        .where(
            ClassicRankGuildRosterSnapshotRecord.world == world,
            ClassicRankGuildRosterSnapshotRecord.normalized_guild_name.in_(unique_names),
            ClassicRankGuildRosterSnapshotRecord.snapshot_kind == ClassicRankGuildSnapshotKind.DAILY,
            ClassicRankGuildRosterSnapshotRecord.utc_day == utc_day,
        )
        .execution_options(populate_existing=True)
    )
    rows = (await session.scalars(statement)).all()
    return {row.normalized_guild_name: row for row in rows}


async def select_latest_prior_classicrank_guild_daily_snapshots(
    *,
    session: AsyncSession,
    world: str,
    normalized_guild_names: Sequence[str],
    before_day: date,
) -> dict[str, ClassicRankGuildRosterSnapshotRecord]:
    """Selects each guild's most recent daily roster snapshot strictly before `before_day`.

    Args:
        session: Active SQLAlchemy async session.
        world: Lowercase ClassicRank world identifier.
        normalized_guild_names: Case-insensitive NFC-normalized guild keys.
        before_day: Exclusive upper-bound UTC calendar date.

    Returns:
        Mapping of `normalized_guild_name` to the latest prior `ClassicRankGuildRosterSnapshotRecord`.
    """
    unique_names = list(dict.fromkeys(normalized_guild_names))
    if not unique_names:
        return {}

    # PostgreSQL DISTINCT ON selects the newest prior daily snapshot per guild in one query.
    statement = (
        select(ClassicRankGuildRosterSnapshotRecord)
        .where(
            ClassicRankGuildRosterSnapshotRecord.world == world,
            ClassicRankGuildRosterSnapshotRecord.normalized_guild_name.in_(unique_names),
            ClassicRankGuildRosterSnapshotRecord.snapshot_kind == ClassicRankGuildSnapshotKind.DAILY,
            ClassicRankGuildRosterSnapshotRecord.utc_day < before_day,
        )
        .order_by(
            ClassicRankGuildRosterSnapshotRecord.normalized_guild_name.asc(),
            ClassicRankGuildRosterSnapshotRecord.utc_day.desc(),
        )
        .ext(postgresql.distinct_on(ClassicRankGuildRosterSnapshotRecord.normalized_guild_name))
        .execution_options(populate_existing=True)
    )
    rows = (await session.scalars(statement)).all()
    return {row.normalized_guild_name: row for row in rows}


async def select_classicrank_guild_roster_snapshots_by_ids(
    *,
    session: AsyncSession,
    snapshot_ids: Sequence[int],
) -> dict[int, ClassicRankGuildRosterSnapshotRecord]:
    """Selects guild roster snapshots by primary key ID.

    Args:
        session: Active SQLAlchemy async session.
        snapshot_ids: Sequence of snapshot primary key IDs.

    Returns:
        Mapping of snapshot `id` to `ClassicRankGuildRosterSnapshotRecord`.
    """
    unique_ids = list(dict.fromkeys(snapshot_ids))
    if not unique_ids:
        return {}

    statement = (
        select(ClassicRankGuildRosterSnapshotRecord)
        .where(ClassicRankGuildRosterSnapshotRecord.id.in_(unique_ids))
        .execution_options(populate_existing=True)
    )
    rows = (await session.scalars(statement)).all()
    return {row.id: row for row in rows}
