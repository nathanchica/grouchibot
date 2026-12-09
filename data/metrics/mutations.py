from collections.abc import Sequence
from datetime import date, datetime

from data.metrics.mutation_handlers import (
    handle_flush_usage_metrics,
    handle_record_daily_guild_snapshots,
)
from data.metrics.types import (
    ActorActivityInput,
    CounterIncrementInput,
    FlushUsageMetricsResult,
    GuildSnapshotInput,
)


async def flush_usage_metrics(
    *,
    counters: Sequence[CounterIncrementInput],
    actors: Sequence[ActorActivityInput],
    curr_time: datetime,
) -> FlushUsageMetricsResult:
    """Atomically persists a batch of daily usage counters and unique daily actor records.

    Args:
        counters: Sequence of daily counter increment payloads to upsert.
        actors: Sequence of daily unique server actor activity payloads to upsert.
        curr_time: Current UTC timestamp written to counter `updated_at`.

    Returns:
        A `FlushUsageMetricsResult` reporting the number of counter and actor rows upserted.
    """
    return await handle_flush_usage_metrics(
        counters=counters,
        actors=actors,
        curr_time=curr_time,
    )


async def record_daily_guild_snapshots(
    *,
    day: date,
    guilds: Sequence[GuildSnapshotInput],
    curr_time: datetime,
) -> int:
    """Captures and upserts daily guild reach, party activity, and custom-config snapshots.

    Args:
        day: UTC calendar date for the snapshot rows.
        guilds: Sequence of guild member-count snapshots to record.
        curr_time: Current UTC timestamp used for non-expired party checks and `captured_at`.

    Returns:
        Number of `UsageDailySnapshot` rows upserted.
    """
    return await handle_record_daily_guild_snapshots(
        day=day,
        guilds=guilds,
        curr_time=curr_time,
    )
