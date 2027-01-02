from collections.abc import Sequence
from datetime import date

from data.classicrank.models import (
    ClassicRankCharacterRecord,
    ClassicRankDailyHistoryRecord,
    ClassicRankGuildRecord,
    ClassicRankGuildRosterSnapshotRecord,
)
from data.classicrank.query_handlers import (
    handle_get_classicrank_character,
    handle_get_classicrank_characters,
    handle_get_classicrank_daily_history_for_day,
    handle_get_classicrank_daily_history_in_range,
    handle_get_classicrank_guild,
    handle_get_classicrank_guild_daily_snapshots_for_day,
    handle_get_classicrank_guild_roster_snapshots_by_ids,
    handle_get_daily_levelup_post_server_ids,
    handle_get_latest_prior_classicrank_guild_daily_snapshots,
    handle_get_latest_prior_classicrank_history,
)
from domain.classicrank.constants import CLASSICRANK_DEFAULT_WORLD


async def get_classicrank_character(
    *,
    name: str,
    world: str = CLASSICRANK_DEFAULT_WORLD,
    use_cache: bool = True,
) -> ClassicRankCharacterRecord | None:
    """Returns a cached ClassicRank character snapshot from L1 cache or PostgreSQL.

    Args:
        name: Character name to look up (case-insensitive).
        world: ClassicRank world identifier (defaults to `windia`).
        use_cache: Whether to read from the in-memory L1 TTL cache when available.

    Returns:
        The matching `ClassicRankCharacterRecord`, or `None` if no snapshot is stored.
    """
    return await handle_get_classicrank_character(
        name=name,
        world=world,
        use_cache=use_cache,
    )


async def get_classicrank_characters(
    *,
    names: Sequence[str],
    world: str = CLASSICRANK_DEFAULT_WORLD,
    use_cache: bool = True,
) -> list[ClassicRankCharacterRecord]:
    """Returns cached ClassicRank character snapshots for multiple character names.

    Args:
        names: Sequence of character names to look up (case-insensitive).
        world: ClassicRank world identifier (defaults to `windia`).
        use_cache: Whether to read from the in-memory L1 TTL cache when available.

    Returns:
        List of stored `ClassicRankCharacterRecord` rows ordered by `normalized_name` ascending.
    """
    return await handle_get_classicrank_characters(
        names=names,
        world=world,
        use_cache=use_cache,
    )


async def get_classicrank_daily_history_for_day(
    *,
    normalized_names: Sequence[str],
    utc_day: date,
    world: str = CLASSICRANK_DEFAULT_WORLD,
) -> dict[str, ClassicRankDailyHistoryRecord]:
    """Returns daily character history snapshots on `utc_day` keyed by `normalized_name`.

    Args:
        normalized_names: Sequence of character names or normalized lookup keys.
        utc_day: Target UTC calendar date.
        world: ClassicRank world identifier (defaults to `windia`).

    Returns:
        Mapping of `normalized_name` to `ClassicRankDailyHistoryRecord` for `utc_day`.
    """
    return await handle_get_classicrank_daily_history_for_day(
        normalized_names=normalized_names,
        utc_day=utc_day,
        world=world,
    )


async def get_latest_prior_classicrank_history(
    *,
    normalized_names: Sequence[str],
    before_day: date,
    world: str = CLASSICRANK_DEFAULT_WORLD,
) -> dict[str, ClassicRankDailyHistoryRecord]:
    """Returns each character's latest daily history snapshot strictly before `before_day`.

    Args:
        normalized_names: Sequence of character names or normalized lookup keys.
        before_day: Exclusive upper-bound UTC calendar date.
        world: ClassicRank world identifier (defaults to `windia`).

    Returns:
        Mapping of `normalized_name` to the most recent prior `ClassicRankDailyHistoryRecord`.
    """
    return await handle_get_latest_prior_classicrank_history(
        normalized_names=normalized_names,
        before_day=before_day,
        world=world,
    )


async def get_classicrank_daily_history_in_range(
    *,
    normalized_names: Sequence[str],
    start_day: date,
    end_day: date,
    world: str = CLASSICRANK_DEFAULT_WORLD,
) -> dict[str, list[ClassicRankDailyHistoryRecord]]:
    """Returns daily character history snapshots within `[start_day, end_day]` keyed by `normalized_name`.

    Args:
        normalized_names: Sequence of character names or normalized lookup keys.
        start_day: Inclusive lower-bound UTC calendar date.
        end_day: Inclusive upper-bound UTC calendar date.
        world: ClassicRank world identifier (defaults to `windia`).

    Returns:
        Mapping of `normalized_name` to `ClassicRankDailyHistoryRecord` rows ordered by `utc_day` descending.
    """
    return await handle_get_classicrank_daily_history_in_range(
        normalized_names=normalized_names,
        start_day=start_day,
        end_day=end_day,
        world=world,
    )


async def get_daily_levelup_post_server_ids(*, utc_day: date) -> set[int]:
    """Returns Discord server IDs that have already logged a daily level-up post for `utc_day`.

    Args:
        utc_day: Target UTC calendar date.

    Returns:
        Set of Discord server IDs with a `DailyLevelupPostRecord` for `utc_day`.
    """
    return await handle_get_daily_levelup_post_server_ids(utc_day=utc_day)


async def get_classicrank_guild(
    *,
    name: str,
    world: str = CLASSICRANK_DEFAULT_WORLD,
    include_roster: bool = False,
) -> ClassicRankGuildRecord | None:
    """Returns a stored ClassicRank guild snapshot with optional latest roster members.

    Args:
        name: Guild name to look up (case-insensitive).
        world: ClassicRank world identifier (defaults to `windia`).
        include_roster: Whether to eagerly load `roster_members`.

    Returns:
        The matching `ClassicRankGuildRecord`, or `None` if no snapshot is stored.
    """
    return await handle_get_classicrank_guild(
        name=name,
        world=world,
        include_roster=include_roster,
    )


async def get_classicrank_guild_daily_snapshots_for_day(
    *,
    normalized_guild_names: Sequence[str],
    utc_day: date,
    world: str = CLASSICRANK_DEFAULT_WORLD,
) -> dict[str, ClassicRankGuildRosterSnapshotRecord]:
    """Returns shared daily guild roster snapshots for `utc_day` keyed by `normalized_guild_name`.

    Args:
        normalized_guild_names: Sequence of guild names or normalized lookup keys.
        utc_day: Target UTC calendar date.
        world: ClassicRank world identifier (defaults to `windia`).

    Returns:
        Mapping of `normalized_guild_name` to `ClassicRankGuildRosterSnapshotRecord`.
    """
    return await handle_get_classicrank_guild_daily_snapshots_for_day(
        normalized_guild_names=normalized_guild_names,
        utc_day=utc_day,
        world=world,
    )


async def get_latest_prior_classicrank_guild_daily_snapshots(
    *,
    normalized_guild_names: Sequence[str],
    before_day: date,
    world: str = CLASSICRANK_DEFAULT_WORLD,
) -> dict[str, ClassicRankGuildRosterSnapshotRecord]:
    """Returns each guild's most recent daily roster snapshot strictly before `before_day`.

    Args:
        normalized_guild_names: Sequence of guild names or normalized lookup keys.
        before_day: Exclusive upper-bound UTC calendar date.
        world: ClassicRank world identifier (defaults to `windia`).

    Returns:
        Mapping of `normalized_guild_name` to the latest prior `ClassicRankGuildRosterSnapshotRecord`.
    """
    return await handle_get_latest_prior_classicrank_guild_daily_snapshots(
        normalized_guild_names=normalized_guild_names,
        before_day=before_day,
        world=world,
    )


async def get_classicrank_guild_roster_snapshots_by_ids(
    *,
    snapshot_ids: Sequence[int],
) -> dict[int, ClassicRankGuildRosterSnapshotRecord]:
    """Returns guild roster snapshot rows keyed by primary key ID.

    Args:
        snapshot_ids: Sequence of snapshot primary key IDs to fetch.

    Returns:
        Mapping of snapshot `id` to `ClassicRankGuildRosterSnapshotRecord`.
    """
    return await handle_get_classicrank_guild_roster_snapshots_by_ids(snapshot_ids=snapshot_ids)
