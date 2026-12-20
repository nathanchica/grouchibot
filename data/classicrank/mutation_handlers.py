from collections.abc import Sequence
from datetime import date, datetime
from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncSession

from data.classicrank import executors
from data.classicrank.cache import (
    get_classicrank_cache_token,
    invalidate_classicrank_character_cache,
    put_cached_classicrank_character,
)
from data.classicrank.constants import CLASSICRANK_DEFAULT_WORLD
from data.classicrank.models import (
    ClassicRankCharacterRecord,
    ClassicRankDailyHistoryRecord,
    DailyLevelupPostRecord,
)
from data.classicrank.types import ClassicRankCharacter
from data.classicrank.validators import (
    CreateClassicRankDailyHistoriesInput,
    CreateClassicRankDailyHistoryInput,
    CreateDailyLevelupPostInput,
    DeleteClassicRankCharacterInput,
    DeleteClassicRankCharactersInput,
    UpsertClassicRankCharacterInput,
    UpsertClassicRankCharactersInput,
    UpsertClassicRankDailyHistoryInput,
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
    # Validate via model_validate so Pydantic coerces ClassicRankCharacter into ValidatedClassicRankCharacterUpsert.
    params = UpsertClassicRankCharacterInput.model_validate(
        {
            "character": character,
            "curr_time": curr_time,
            "source_as_of": source_as_of,
        }
    )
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
    params = UpsertClassicRankCharactersInput.model_validate(
        {
            "characters": characters,
            "curr_time": curr_time,
            "source_as_of": source_as_of,
        }
    )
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
    params = DeleteClassicRankCharactersInput.model_validate({"world": world, "names": names})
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


class _DailyHistoryBatchExecutor(Protocol):
    async def __call__(
        self,
        *,
        session: AsyncSession,
        snapshots: Sequence[ValidatedClassicRankCharacterUpsert],
        utc_day: date,
        recorded_at: datetime,
    ) -> list[ClassicRankDailyHistoryRecord]: ...


async def _run_daily_history_batch_write(
    *,
    params: UpsertClassicRankDailyHistoryInput | CreateClassicRankDailyHistoriesInput,
    executor: _DailyHistoryBatchExecutor,
) -> list[ClassicRankDailyHistoryRecord]:
    if not params.snapshots:
        return []

    async def _write(session: AsyncSession) -> list[ClassicRankDailyHistoryRecord]:
        return await executor(
            session=session,
            snapshots=params.snapshots,
            utc_day=params.utc_day,
            recorded_at=params.recorded_at,
        )

    return await run_transaction(_write, idempotent=True)


async def handle_upsert_classicrank_daily_history(
    *,
    snapshots: Sequence[ClassicRankCharacter],
    utc_day: date,
    recorded_at: datetime,
) -> list[ClassicRankDailyHistoryRecord]:
    """Validates, deduplicates, and bulk-upserts daily character history rows for `utc_day`."""
    params = UpsertClassicRankDailyHistoryInput.model_validate(
        {
            "snapshots": snapshots,
            "utc_day": utc_day,
            "recorded_at": recorded_at,
        }
    )
    return await _run_daily_history_batch_write(
        params=params,
        executor=executors.upsert_classicrank_daily_history_rows,
    )


async def handle_create_classicrank_daily_histories(
    *,
    snapshots: Sequence[ClassicRankCharacter],
    utc_day: date,
    recorded_at: datetime,
) -> list[ClassicRankDailyHistoryRecord]:
    """Validates, deduplicates, and bulk-inserts missing daily character history rows for `utc_day`."""
    params = CreateClassicRankDailyHistoriesInput.model_validate(
        {
            "snapshots": snapshots,
            "utc_day": utc_day,
            "recorded_at": recorded_at,
        }
    )
    return await _run_daily_history_batch_write(
        params=params,
        executor=executors.insert_classicrank_daily_history_rows,
    )


async def handle_create_classicrank_daily_history(
    *,
    snapshot: ClassicRankCharacter,
    utc_day: date,
    recorded_at: datetime,
) -> ClassicRankDailyHistoryRecord | None:
    """Validates and inserts an initial daily character history row if not yet recorded for `utc_day`."""
    params = CreateClassicRankDailyHistoryInput.model_validate(
        {
            "snapshot": snapshot,
            "utc_day": utc_day,
            "recorded_at": recorded_at,
        }
    )

    async def _write(session: AsyncSession) -> ClassicRankDailyHistoryRecord | None:
        return await executors.insert_classicrank_daily_history_row(
            session=session,
            snapshot=params.snapshot,
            utc_day=params.utc_day,
            recorded_at=params.recorded_at,
        )

    return await run_transaction(_write, idempotent=True)


async def handle_create_daily_levelup_post(
    *,
    server_id: int,
    utc_day: date,
    levelup_count: int,
    posted_at: datetime,
) -> DailyLevelupPostRecord | None:
    """Validates and idempotently inserts a per-server daily level-up completion entry."""
    params = CreateDailyLevelupPostInput(
        server_id=server_id,
        utc_day=utc_day,
        levelup_count=levelup_count,
        posted_at=posted_at,
    )

    async def _write(session: AsyncSession) -> DailyLevelupPostRecord | None:
        return await executors.insert_daily_levelup_post_row(
            session=session,
            server_id=params.server_id,
            utc_day=params.utc_day,
            levelup_count=params.levelup_count,
            posted_at=params.posted_at,
        )

    return await run_transaction(_write, idempotent=True)
