from collections.abc import Sequence
from datetime import date, datetime

from data.classicrank.models import (
    ClassicRankCharacterRecord,
    ClassicRankDailyHistoryRecord,
    ClassicRankGuildRecord,
    ClassicRankGuildRosterSnapshotRecord,
    DailyLevelupPostRecord,
)
from data.classicrank.mutation_handlers import (
    handle_create_classicrank_daily_histories,
    handle_create_classicrank_daily_history,
    handle_create_daily_levelup_post,
    handle_delete_classicrank_character,
    handle_delete_classicrank_characters,
    handle_record_classicrank_guild_daily_snapshot,
    handle_upsert_classicrank_character,
    handle_upsert_classicrank_characters,
    handle_upsert_classicrank_daily_history,
    handle_upsert_classicrank_guild,
)
from domain.classicrank.constants import CLASSICRANK_DEFAULT_WORLD
from domain.classicrank.models import ClassicRankCharacter, ClassicRankGuild


async def upsert_classicrank_character(
    *,
    character: ClassicRankCharacter,
    curr_time: datetime,
    source_as_of: datetime | None = None,
) -> ClassicRankCharacterRecord:
    """Inserts or updates a ClassicRank character snapshot in PostgreSQL and refreshes the L1 cache.

    Args:
        character: Character snapshot payload to persist.
        curr_time: Current UTC timestamp written to `fetched_at` and `updated_at`.
        source_as_of: Optional batch `as_of` timestamp reported by the ClassicRank API.

    Returns:
        The persisted `ClassicRankCharacterRecord` row.
    """
    return await handle_upsert_classicrank_character(
        character=character,
        curr_time=curr_time,
        source_as_of=source_as_of,
    )


async def upsert_classicrank_characters(
    *,
    characters: Sequence[ClassicRankCharacter],
    curr_time: datetime,
    source_as_of: datetime | None = None,
) -> list[ClassicRankCharacterRecord]:
    """Inserts or updates multiple ClassicRank character snapshots in PostgreSQL and refreshes the L1 cache.

    Args:
        characters: Sequence of character snapshot payloads to persist.
        curr_time: Current UTC timestamp written to `fetched_at` and `updated_at`.
        source_as_of: Optional batch `as_of` timestamp reported by the ClassicRank API.

    Returns:
        List of persisted `ClassicRankCharacterRecord` rows.
    """
    return await handle_upsert_classicrank_characters(
        characters=characters,
        curr_time=curr_time,
        source_as_of=source_as_of,
    )


async def delete_classicrank_character(
    *,
    name: str,
    world: str = CLASSICRANK_DEFAULT_WORLD,
) -> ClassicRankCharacterRecord | None:
    """Deletes a persisted ClassicRank character snapshot from PostgreSQL and invalidates the L1 cache.

    Args:
        name: Character name to delete (case-insensitive).
        world: ClassicRank world identifier (defaults to `windia`).

    Returns:
        The deleted `ClassicRankCharacterRecord` row, or `None` if no matching row existed.
    """
    return await handle_delete_classicrank_character(
        name=name,
        world=world,
    )


async def delete_classicrank_characters(
    *,
    names: Sequence[str],
    world: str = CLASSICRANK_DEFAULT_WORLD,
) -> int:
    """Deletes multiple persisted ClassicRank character snapshots from PostgreSQL and invalidates the L1 cache.

    Args:
        names: Sequence of character names to delete (case-insensitive).
        world: ClassicRank world identifier (defaults to `windia`).

    Returns:
        Number of deleted rows.
    """
    return await handle_delete_classicrank_characters(
        names=names,
        world=world,
    )


async def upsert_classicrank_daily_history(
    *,
    snapshots: Sequence[ClassicRankCharacter],
    utc_day: date,
    recorded_at: datetime,
) -> list[ClassicRankDailyHistoryRecord]:
    """Inserts or updates daily character history snapshots for `utc_day`.

    Args:
        snapshots: Sequence of character snapshot payloads to persist.
        utc_day: Target UTC calendar date for all rows in the batch.
        recorded_at: UTC timestamp recording when the snapshots were captured.

    Returns:
        List of persisted `ClassicRankDailyHistoryRecord` rows.
    """
    return await handle_upsert_classicrank_daily_history(
        snapshots=snapshots,
        utc_day=utc_day,
        recorded_at=recorded_at,
    )


async def create_classicrank_daily_histories(
    *,
    snapshots: Sequence[ClassicRankCharacter],
    utc_day: date,
    recorded_at: datetime,
) -> list[ClassicRankDailyHistoryRecord]:
    """Inserts daily character history snapshots for `utc_day`, preserving any existing rows.

    Args:
        snapshots: Sequence of character snapshot payloads to insert.
        utc_day: Target UTC calendar date for all rows in the batch.
        recorded_at: UTC timestamp recording when the snapshots were captured.

    Returns:
        List of newly inserted `ClassicRankDailyHistoryRecord` rows.
    """
    return await handle_create_classicrank_daily_histories(
        snapshots=snapshots,
        utc_day=utc_day,
        recorded_at=recorded_at,
    )


async def create_classicrank_daily_history(
    *,
    snapshot: ClassicRankCharacter,
    utc_day: date,
    recorded_at: datetime,
) -> ClassicRankDailyHistoryRecord | None:
    """Creates a daily character history row for `utc_day` only if one does not already exist.

    Args:
        snapshot: Character snapshot payload to insert.
        utc_day: Target UTC calendar date.
        recorded_at: UTC timestamp recording when the snapshot was captured.

    Returns:
        The newly inserted `ClassicRankDailyHistoryRecord`, or `None` if already recorded.
    """
    return await handle_create_classicrank_daily_history(
        snapshot=snapshot,
        utc_day=utc_day,
        recorded_at=recorded_at,
    )


async def create_daily_levelup_post(
    *,
    server_id: int,
    utc_day: date,
    levelup_count: int,
    posted_at: datetime,
) -> DailyLevelupPostRecord | None:
    """Idempotently creates a per-server daily level-up completion entry for `utc_day`.

    Args:
        server_id: Discord server snowflake ID.
        utc_day: Target UTC calendar date.
        levelup_count: Number of level-up entries announced (may be `0`).
        posted_at: UTC timestamp when the announcement run completed.

    Returns:
        The newly inserted `DailyLevelupPostRecord`, or `None` if already logged for `utc_day`.
    """
    return await handle_create_daily_levelup_post(
        server_id=server_id,
        utc_day=utc_day,
        levelup_count=levelup_count,
        posted_at=posted_at,
    )


async def upsert_classicrank_guild(
    *,
    guild: ClassicRankGuild,
    curr_time: datetime,
) -> ClassicRankGuildRecord:
    """Inserts or updates a ClassicRank guild's metadata and replaces its latest roster members.

    Args:
        guild: Guild metadata and roster payload to persist.
        curr_time: Current UTC timestamp written to `fetched_at`, `updated_at`, and `created_at` (on insert).

    Returns:
        The persisted `ClassicRankGuildRecord` with `roster_members` loaded.
    """
    return await handle_upsert_classicrank_guild(
        guild=guild,
        curr_time=curr_time,
    )


async def record_classicrank_guild_daily_snapshot(
    *,
    guild: ClassicRankGuild,
    utc_day: date,
    curr_time: datetime,
) -> ClassicRankGuildRosterSnapshotRecord | None:
    """Persists latest guild metadata/roster and idempotently inserts today's daily roster snapshot.

    Args:
        guild: Guild metadata and roster payload captured for `utc_day`.
        utc_day: Target UTC calendar date for the daily snapshot.
        curr_time: Current UTC timestamp written to guild timestamps and snapshot `captured_at`.

    Returns:
        The newly inserted daily `ClassicRankGuildRosterSnapshotRecord`, or `None` if already recorded.
    """
    return await handle_record_classicrank_guild_daily_snapshot(
        guild=guild,
        utc_day=utc_day,
        curr_time=curr_time,
    )
