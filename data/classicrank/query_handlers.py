from collections.abc import Sequence
from datetime import date

from sqlalchemy.ext.asyncio import AsyncSession

from data.classicrank import executors
from data.classicrank.cache import (
    get_cached_classicrank_character,
    get_cached_classicrank_characters,
)
from data.classicrank.models import (
    ClassicRankCharacterRecord,
    ClassicRankDailyHistoryRecord,
    ClassicRankGuildRecord,
    ClassicRankGuildRosterSnapshotRecord,
)
from data.classicrank.validators import (
    GetClassicRankCharacterInput,
    GetClassicRankCharactersInput,
    GetClassicRankDailyHistoryForDayInput,
    GetClassicRankDailyHistoryInRangeInput,
    GetClassicRankGuildDailySnapshotsForDayInput,
    GetClassicRankGuildInput,
    GetClassicRankGuildRosterSnapshotsByIdsInput,
    GetDailyLevelupPostServerIdsInput,
    GetLatestPriorClassicRankGuildDailySnapshotsInput,
    GetLatestPriorClassicRankHistoryInput,
)
from data.common.retry import run_read
from domain.classicrank.constants import CLASSICRANK_DEFAULT_WORLD


async def handle_get_classicrank_character(
    *,
    name: str,
    world: str = CLASSICRANK_DEFAULT_WORLD,
    use_cache: bool = True,
) -> ClassicRankCharacterRecord | None:
    """Validates inputs and returns a cached or DB-loaded ClassicRank character snapshot.

    Args:
        name: Character name to look up (normalized case-insensitively).
        world: ClassicRank world identifier.
        use_cache: Whether to read through the in-memory L1 TTL cache.

    Returns:
        The matching `ClassicRankCharacterRecord`, or `None` if absent.
    """
    params = GetClassicRankCharacterInput(world=world, name=name, use_cache=use_cache)

    if params.use_cache:
        return await get_cached_classicrank_character(
            world=params.world,
            normalized_name=params.normalized_name,
        )

    async def _read(session: AsyncSession) -> ClassicRankCharacterRecord | None:
        return await executors.select_classicrank_character(
            session=session,
            world=params.world,
            normalized_name=params.normalized_name,
        )

    return await run_read(_read)


async def handle_get_classicrank_characters(
    *,
    names: Sequence[str],
    world: str = CLASSICRANK_DEFAULT_WORLD,
    use_cache: bool = True,
) -> list[ClassicRankCharacterRecord]:
    """Validates inputs and returns cached or DB-loaded ClassicRank character snapshots for a batch of names.

    Args:
        names: Sequence of character names to look up.
        world: ClassicRank world identifier.
        use_cache: Whether to read through the in-memory L1 TTL cache.

    Returns:
        List of matching `ClassicRankCharacterRecord` rows ordered by `normalized_name` ascending.
    """
    # Validate through model_validate so raw strings still fail the sequence check in _coerce_names_iterable.
    params = GetClassicRankCharactersInput.model_validate(
        {
            "world": world,
            "names": names,
            "use_cache": use_cache,
        }
    )
    unique_keys = params.normalized_names
    if not unique_keys:
        return []

    if params.use_cache:
        return await get_cached_classicrank_characters(
            world=params.world,
            normalized_names=unique_keys,
        )

    async def _read(session: AsyncSession) -> list[ClassicRankCharacterRecord]:
        return await executors.select_classicrank_characters(
            session=session,
            world=params.world,
            normalized_names=unique_keys,
        )

    return await run_read(_read)


async def handle_get_classicrank_daily_history_for_day(
    *,
    normalized_names: Sequence[str],
    utc_day: date,
    world: str = CLASSICRANK_DEFAULT_WORLD,
) -> dict[str, ClassicRankDailyHistoryRecord]:
    """Validates inputs and reads daily character snapshots for `utc_day`."""
    params = GetClassicRankDailyHistoryForDayInput.model_validate(
        {
            "world": world,
            "normalized_names": normalized_names,
            "utc_day": utc_day,
        }
    )
    if not params.normalized_names:
        return {}

    async def _read(session: AsyncSession) -> dict[str, ClassicRankDailyHistoryRecord]:
        return await executors.select_classicrank_daily_history_for_day(
            session=session,
            world=params.world,
            normalized_names=params.normalized_names,
            utc_day=params.utc_day,
        )

    return await run_read(_read)


async def handle_get_latest_prior_classicrank_history(
    *,
    normalized_names: Sequence[str],
    before_day: date,
    world: str = CLASSICRANK_DEFAULT_WORLD,
) -> dict[str, ClassicRankDailyHistoryRecord]:
    """Validates inputs and reads each character's latest daily snapshot before `before_day`."""
    params = GetLatestPriorClassicRankHistoryInput.model_validate(
        {
            "world": world,
            "normalized_names": normalized_names,
            "before_day": before_day,
        }
    )
    if not params.normalized_names:
        return {}

    async def _read(session: AsyncSession) -> dict[str, ClassicRankDailyHistoryRecord]:
        return await executors.select_latest_prior_classicrank_history(
            session=session,
            world=params.world,
            normalized_names=params.normalized_names,
            before_day=params.before_day,
        )

    return await run_read(_read)


async def handle_get_classicrank_daily_history_in_range(
    *,
    normalized_names: Sequence[str],
    start_day: date,
    end_day: date,
    world: str = CLASSICRANK_DEFAULT_WORLD,
) -> dict[str, list[ClassicRankDailyHistoryRecord]]:
    """Validates inputs and reads daily character snapshots within `[start_day, end_day]`."""
    params = GetClassicRankDailyHistoryInRangeInput.model_validate(
        {
            "world": world,
            "normalized_names": normalized_names,
            "start_day": start_day,
            "end_day": end_day,
        }
    )
    if not params.normalized_names:
        return {}

    async def _read(session: AsyncSession) -> dict[str, list[ClassicRankDailyHistoryRecord]]:
        return await executors.select_classicrank_daily_history_in_range(
            session=session,
            world=params.world,
            normalized_names=params.normalized_names,
            start_day=params.start_day,
            end_day=params.end_day,
        )

    return await run_read(_read)


async def handle_get_daily_levelup_post_server_ids(*, utc_day: date) -> set[int]:
    """Validates `utc_day` and returns server IDs that have already completed today's post."""
    params = GetDailyLevelupPostServerIdsInput(utc_day=utc_day)

    async def _read(session: AsyncSession) -> set[int]:
        return await executors.select_daily_levelup_post_server_ids(
            session=session,
            utc_day=params.utc_day,
        )

    return await run_read(_read)


async def handle_get_classicrank_guild(
    *,
    name: str,
    world: str = CLASSICRANK_DEFAULT_WORLD,
    include_roster: bool = False,
) -> ClassicRankGuildRecord | None:
    """Validates inputs and returns a stored ClassicRank guild snapshot."""
    params = GetClassicRankGuildInput(world=world, name=name, include_roster=include_roster)

    async def _read(session: AsyncSession) -> ClassicRankGuildRecord | None:
        return await executors.select_classicrank_guild(
            session=session,
            world=params.world,
            normalized_name=params.normalized_name,
            include_roster=params.include_roster,
        )

    return await run_read(_read)


async def handle_get_classicrank_guild_daily_snapshots_for_day(
    *,
    normalized_guild_names: Sequence[str],
    utc_day: date,
    world: str = CLASSICRANK_DEFAULT_WORLD,
) -> dict[str, ClassicRankGuildRosterSnapshotRecord]:
    """Validates inputs and reads daily guild roster snapshots for `utc_day`."""
    params = GetClassicRankGuildDailySnapshotsForDayInput.model_validate(
        {
            "world": world,
            "normalized_guild_names": normalized_guild_names,
            "utc_day": utc_day,
        }
    )
    if not params.normalized_guild_names:
        return {}

    async def _read(session: AsyncSession) -> dict[str, ClassicRankGuildRosterSnapshotRecord]:
        return await executors.select_classicrank_guild_daily_snapshots_for_day(
            session=session,
            world=params.world,
            normalized_guild_names=params.normalized_guild_names,
            utc_day=params.utc_day,
        )

    return await run_read(_read)


async def handle_get_latest_prior_classicrank_guild_daily_snapshots(
    *,
    normalized_guild_names: Sequence[str],
    before_day: date,
    world: str = CLASSICRANK_DEFAULT_WORLD,
) -> dict[str, ClassicRankGuildRosterSnapshotRecord]:
    """Validates inputs and reads each guild's latest daily snapshot strictly before `before_day`."""
    params = GetLatestPriorClassicRankGuildDailySnapshotsInput.model_validate(
        {
            "world": world,
            "normalized_guild_names": normalized_guild_names,
            "before_day": before_day,
        }
    )
    if not params.normalized_guild_names:
        return {}

    async def _read(session: AsyncSession) -> dict[str, ClassicRankGuildRosterSnapshotRecord]:
        return await executors.select_latest_prior_classicrank_guild_daily_snapshots(
            session=session,
            world=params.world,
            normalized_guild_names=params.normalized_guild_names,
            before_day=params.before_day,
        )

    return await run_read(_read)


async def handle_get_classicrank_guild_roster_snapshots_by_ids(
    *,
    snapshot_ids: Sequence[int],
) -> dict[int, ClassicRankGuildRosterSnapshotRecord]:
    """Validates IDs and reads guild roster snapshot records keyed by snapshot ID."""
    params = GetClassicRankGuildRosterSnapshotsByIdsInput.model_validate({"snapshot_ids": snapshot_ids})
    if not params.snapshot_ids:
        return {}

    async def _read(session: AsyncSession) -> dict[int, ClassicRankGuildRosterSnapshotRecord]:
        return await executors.select_classicrank_guild_roster_snapshots_by_ids(
            session=session,
            snapshot_ids=params.snapshot_ids,
        )

    return await run_read(_read)
