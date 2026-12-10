from collections.abc import Sequence
from datetime import datetime
from typing import Final

from sqlalchemy import Select, delete, select
from sqlalchemy.dialects.postgresql import Insert
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from data.classicrank.constants import CLASSICRANK_UPSERT_BATCH_SIZE
from data.classicrank.models import ClassicRankCharacterRecord
from data.classicrank.validators import ValidatedClassicRankCharacterUpsert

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
    "source_as_of",
    "fetched_at",
    "updated_at",
)


def _build_upsert_values(
    *,
    record: ValidatedClassicRankCharacterUpsert,
    curr_time: datetime,
) -> dict[str, object]:
    return {
        "world": record.world,
        "normalized_name": record.normalized_name,
        "name": record.name,
        "display_name": record.display_name,
        "level": record.level,
        "job": record.job,
        "job_tier": record.job_tier,
        "job_tier_label": record.job_tier_label,
        "family": record.family,
        "fame": record.fame,
        "overall_rank": record.overall_rank,
        "job_rank": record.job_rank,
        "fame_rank": record.fame_rank,
        "photo_url": record.photo_url,
        "verified": record.verified,
        "last_checked": record.last_checked,
        "level_updated": record.level_updated,
        "profile_url": record.profile_url,
        "source_as_of": record.source_as_of,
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
) -> Select[tuple[ClassicRankCharacterRecord]]:
    insert_statement = pg_insert(ClassicRankCharacterRecord).values(values)
    upsert_statement = insert_statement.on_conflict_do_update(
        index_elements=[ClassicRankCharacterRecord.world, ClassicRankCharacterRecord.normalized_name],
        set_=_build_conflict_update_set(insert_stmt=insert_statement),
    ).returning(ClassicRankCharacterRecord)
    return select(ClassicRankCharacterRecord).from_statement(upsert_statement).execution_options(populate_existing=True)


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
    record: ValidatedClassicRankCharacterUpsert,
    curr_time: datetime,
) -> ClassicRankCharacterRecord:
    """Inserts or updates a single `classicrank_characters` row and returns the persisted record.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        record: Validated character snapshot payload.
        curr_time: Current UTC timestamp written to `fetched_at`, `updated_at`, and `created_at` (on insert).

    Returns:
        The persisted `ClassicRankCharacterRecord` row.
    """
    statement = _build_upsert_statement(values=_build_upsert_values(record=record, curr_time=curr_time))
    result = await session.execute(statement)
    return result.scalar_one()


async def upsert_classicrank_character_rows(
    *,
    session: AsyncSession,
    records: Sequence[ValidatedClassicRankCharacterUpsert],
    curr_time: datetime,
) -> list[ClassicRankCharacterRecord]:
    """Atomically inserts or updates a deduplicated batch of `classicrank_characters` rows.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        records: Validated and deduplicated character snapshot payloads.
        curr_time: Current UTC timestamp written to `fetched_at`, `updated_at`, and `created_at` (on insert).

    Returns:
        List of persisted `ClassicRankCharacterRecord` rows.
    """
    if not records:
        return []

    sorted_records = sorted(records, key=lambda item: (item.world, item.normalized_name))
    persisted: list[ClassicRankCharacterRecord] = []
    for start in range(0, len(sorted_records), CLASSICRANK_UPSERT_BATCH_SIZE):
        chunk = sorted_records[start : start + CLASSICRANK_UPSERT_BATCH_SIZE]
        values = [_build_upsert_values(record=item, curr_time=curr_time) for item in chunk]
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
