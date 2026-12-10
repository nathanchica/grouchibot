from collections.abc import Sequence
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from data.classicrank import executors
from data.classicrank.cache import (
    get_classicrank_cache_token,
    invalidate_classicrank_character_cache,
    put_cached_classicrank_character,
)
from data.classicrank.constants import CLASSICRANK_DEFAULT_WORLD
from data.classicrank.models import ClassicRankCharacterRecord
from data.classicrank.types import ClassicRankCharacter
from data.classicrank.validators import (
    DeleteClassicRankCharacterInput,
    DeleteClassicRankCharactersInput,
    UpsertClassicRankCharacterInput,
    UpsertClassicRankCharactersInput,
    ValidatedClassicRankCharacterUpsert,
)
from data.client import ClientCacheScope
from data.common.retry import run_transaction


def _invalidate_for_characters(
    *,
    items: Sequence[ValidatedClassicRankCharacterUpsert],
    scope: ClientCacheScope,
) -> None:
    for item in items:
        invalidate_classicrank_character_cache(
            world=item.world,
            normalized_name=item.normalized_name,
            scope=scope,
        )


async def handle_upsert_classicrank_character(
    *,
    character: ClassicRankCharacter,
    curr_time: datetime,
    source_as_of: datetime | None = None,
) -> ClassicRankCharacterRecord:
    """Validates and upserts a single ClassicRank character snapshot and updates the L1 cache."""
    params = UpsertClassicRankCharacterInput(character=character, curr_time=curr_time, source_as_of=source_as_of)
    scope, cache_generation = get_classicrank_cache_token()

    async def _write(session: AsyncSession) -> ClassicRankCharacterRecord:
        return await executors.upsert_classicrank_character_row(
            session=session,
            character=params.character,
            curr_time=params.curr_time,
            source_as_of=params.source_as_of,
        )

    try:
        saved = await run_transaction(_write, idempotent=True)
    except Exception:
        _invalidate_for_characters(items=(params.character,), scope=scope)
        raise

    put_cached_classicrank_character(record=saved, scope=scope, cache_generation=cache_generation)
    return saved.clone()


async def handle_upsert_classicrank_characters(
    *,
    characters: Sequence[ClassicRankCharacter],
    curr_time: datetime,
    source_as_of: datetime | None = None,
) -> list[ClassicRankCharacterRecord]:
    """Validates, deduplicates, and bulk-upserts ClassicRank character snapshots and updates the L1 cache."""
    params = UpsertClassicRankCharactersInput(characters=characters, curr_time=curr_time, source_as_of=source_as_of)
    if not params.characters:
        return []
    scope, cache_generation = get_classicrank_cache_token()

    async def _write(session: AsyncSession) -> list[ClassicRankCharacterRecord]:
        return await executors.upsert_classicrank_character_rows(
            session=session,
            characters=params.characters,
            curr_time=params.curr_time,
            source_as_of=params.source_as_of,
        )

    try:
        saved_rows = await run_transaction(_write, idempotent=True)
    except Exception:
        _invalidate_for_characters(items=params.characters, scope=scope)
        raise

    result: list[ClassicRankCharacterRecord] = []
    for row in saved_rows:
        put_cached_classicrank_character(record=row, scope=scope, cache_generation=cache_generation)
        result.append(row.clone())
    return result


async def handle_delete_classicrank_character(
    *,
    name: str,
    world: str = CLASSICRANK_DEFAULT_WORLD,
) -> ClassicRankCharacterRecord | None:
    """Validates inputs, deletes a persisted ClassicRank character snapshot, and invalidates the L1 cache."""
    params = DeleteClassicRankCharacterInput(world=world, name=name)
    scope, _ = get_classicrank_cache_token()

    async def _write(session: AsyncSession) -> ClassicRankCharacterRecord | None:
        return await executors.delete_classicrank_character_row(
            session=session,
            world=params.world,
            normalized_name=params.normalized_name,
        )

    try:
        return await run_transaction(_write, idempotent=False)
    finally:
        invalidate_classicrank_character_cache(
            world=params.world,
            normalized_name=params.normalized_name,
            scope=scope,
        )


async def handle_delete_classicrank_characters(
    *,
    names: Sequence[str],
    world: str = CLASSICRANK_DEFAULT_WORLD,
) -> int:
    """Validates inputs, bulk-deletes persisted ClassicRank character snapshots, and invalidates the L1 cache."""
    params = DeleteClassicRankCharactersInput(world=world, names=names)
    unique_keys = params.normalized_names
    if not unique_keys:
        return 0
    scope, _ = get_classicrank_cache_token()

    async def _write(session: AsyncSession) -> int:
        return await executors.delete_classicrank_character_rows(
            session=session,
            world=params.world,
            normalized_names=unique_keys,
        )

    try:
        return await run_transaction(_write, idempotent=False)
    finally:
        for key in unique_keys:
            invalidate_classicrank_character_cache(
                world=params.world,
                normalized_name=key,
                scope=scope,
            )
