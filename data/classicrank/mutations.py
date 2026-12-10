from collections.abc import Sequence
from datetime import datetime

from data.classicrank.constants import CLASSICRANK_DEFAULT_WORLD
from data.classicrank.models import ClassicRankCharacterRecord
from data.classicrank.mutation_handlers import (
    handle_delete_classicrank_character,
    handle_delete_classicrank_characters,
    handle_upsert_classicrank_character,
    handle_upsert_classicrank_characters,
)
from data.classicrank.types import ClassicRankCharacter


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
