from collections.abc import Sequence
from datetime import datetime

from data.classicrank.constants import CLASSICRANK_DEFAULT_WORLD
from data.classicrank.models import ClassicRankCharacterRecord
from data.classicrank.mutation_handlers import (
    handle_delete_classicrank_character,
    handle_upsert_classicrank_character,
    handle_upsert_classicrank_characters,
)
from data.classicrank.types import ClassicRankCharacterUpsertInput


async def upsert_classicrank_character(
    *,
    record: ClassicRankCharacterUpsertInput,
    curr_time: datetime,
) -> ClassicRankCharacterRecord:
    """Inserts or updates a ClassicRank character snapshot in PostgreSQL and refreshes the L1 cache.

    Args:
        record: Character snapshot payload to persist.
        curr_time: Current UTC timestamp written to `fetched_at` and `updated_at`.

    Returns:
        The persisted `ClassicRankCharacterRecord` row.
    """
    return await handle_upsert_classicrank_character(
        record=record,
        curr_time=curr_time,
    )


async def upsert_classicrank_characters(
    *,
    records: Sequence[ClassicRankCharacterUpsertInput],
    curr_time: datetime,
) -> list[ClassicRankCharacterRecord]:
    """Inserts or updates multiple ClassicRank character snapshots in PostgreSQL and refreshes the L1 cache.

    Args:
        records: Sequence of character snapshot payloads to persist.
        curr_time: Current UTC timestamp written to `fetched_at` and `updated_at`.

    Returns:
        List of persisted `ClassicRankCharacterRecord` rows.
    """
    return await handle_upsert_classicrank_characters(
        records=records,
        curr_time=curr_time,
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
