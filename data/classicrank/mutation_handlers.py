from collections.abc import Sequence
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from data.classicrank import executors
from data.classicrank.cache import (
    clone_classicrank_character,
    get_classicrank_cache_scope,
    invalidate_classicrank_character_cache_for_scope,
    put_cached_classicrank_character,
)
from data.classicrank.constants import CLASSICRANK_DEFAULT_WORLD
from data.classicrank.models import ClassicRankCharacterRecord
from data.classicrank.types import ClassicRankCharacterUpsertInput
from data.classicrank.validators import (
    DeleteClassicRankCharacterInput,
    UpsertClassicRankCharacterInput,
    UpsertClassicRankCharactersInput,
)
from data.common.retry import run_transaction


async def handle_upsert_classicrank_character(
    *,
    record: ClassicRankCharacterUpsertInput,
    curr_time: datetime,
) -> ClassicRankCharacterRecord:
    """Validates and upserts a single ClassicRank character snapshot and updates the L1 cache.

    Args:
        record: Character snapshot payload to persist.
        curr_time: Current UTC timestamp written to `fetched_at` and `updated_at`.

    Returns:
        Detached copy of the persisted `ClassicRankCharacterRecord`.
    """
    params = UpsertClassicRankCharacterInput(record=record, curr_time=curr_time)
    scope = get_classicrank_cache_scope()

    async def _write(session: AsyncSession) -> ClassicRankCharacterRecord:
        return await executors.upsert_classicrank_character_row(
            session=session,
            record=params.record,
            curr_time=params.curr_time,
        )

    try:
        saved = await run_transaction(_write, idempotent=True)
    except Exception:
        invalidate_classicrank_character_cache_for_scope(
            scope=scope,
            world=params.record.world,
            normalized_name=params.record.normalized_name,
        )
        raise

    put_cached_classicrank_character(record=saved, scope=scope)
    return clone_classicrank_character(record=saved)


async def handle_upsert_classicrank_characters(
    *,
    records: Sequence[ClassicRankCharacterUpsertInput],
    curr_time: datetime,
) -> list[ClassicRankCharacterRecord]:
    """Validates, deduplicates, and bulk-upserts ClassicRank character snapshots and updates the L1 cache.

    Args:
        records: Sequence of character snapshot payloads to persist.
        curr_time: Current UTC timestamp written to `fetched_at` and `updated_at`.

    Returns:
        List of detached copies of the persisted `ClassicRankCharacterRecord` rows.
    """
    params = UpsertClassicRankCharactersInput(records=records, curr_time=curr_time)
    if not params.records:
        return []
    scope = get_classicrank_cache_scope()

    async def _write(session: AsyncSession) -> list[ClassicRankCharacterRecord]:
        return await executors.upsert_classicrank_character_rows(
            session=session,
            records=params.records,
            curr_time=params.curr_time,
        )

    try:
        saved_rows = await run_transaction(_write, idempotent=True)
    except Exception:
        for item in params.records:
            invalidate_classicrank_character_cache_for_scope(
                scope=scope,
                world=item.world,
                normalized_name=item.normalized_name,
            )
        raise

    result: list[ClassicRankCharacterRecord] = []
    for row in saved_rows:
        put_cached_classicrank_character(record=row, scope=scope)
        result.append(clone_classicrank_character(record=row))
    return result


async def handle_delete_classicrank_character(
    *,
    name: str,
    world: str = CLASSICRANK_DEFAULT_WORLD,
) -> ClassicRankCharacterRecord | None:
    """Validates inputs, deletes a persisted ClassicRank character snapshot, and invalidates the L1 cache.

    Args:
        name: Character name to delete (normalized case-insensitively).
        world: ClassicRank world identifier.

    Returns:
        The deleted `ClassicRankCharacterRecord`, or `None` if no matching row existed.
    """
    params = DeleteClassicRankCharacterInput(world=world, name=name)
    scope = get_classicrank_cache_scope()

    async def _write(session: AsyncSession) -> ClassicRankCharacterRecord | None:
        return await executors.delete_classicrank_character_row(
            session=session,
            world=params.world,
            normalized_name=params.normalized_name,
        )

    try:
        return await run_transaction(_write, idempotent=False)
    finally:
        invalidate_classicrank_character_cache_for_scope(
            scope=scope,
            world=params.world,
            normalized_name=params.normalized_name,
        )
