from collections.abc import Sequence
from datetime import date, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from data.common.retry import run_transaction
from data.metrics import executors
from data.metrics.types import (
    ActorActivityInput,
    CounterIncrementInput,
    FlushUsageMetricsResult,
    GuildSnapshotInput,
)
from data.metrics.validators import (
    FlushUsageMetricsInput,
    RecordDailySnapshotsInput,
)


async def handle_flush_usage_metrics(
    *,
    counters: Sequence[CounterIncrementInput],
    actors: Sequence[ActorActivityInput],
    curr_time: datetime,
) -> FlushUsageMetricsResult:
    """Validates/merges a batch of daily counters and actors and persists them atomically."""
    # Validate dataclass inputs via model_validate so Pydantic converts items using from_attributes in one pass.
    params = FlushUsageMetricsInput.model_validate(
        {
            "counters": tuple(counters),
            "actors": tuple(actors),
            "curr_time": curr_time,
        }
    )
    merged_counters = params.merged_counters()
    merged_actors = params.merged_actors()
    if not merged_counters and not merged_actors:
        return FlushUsageMetricsResult(counters_upserted=0, actors_upserted=0)

    async def _write(session: AsyncSession) -> FlushUsageMetricsResult:
        counters_upserted = await executors.upsert_daily_counter_rows(
            session=session,
            rows=merged_counters,
            curr_time=params.curr_time,
        )
        actors_upserted = await executors.upsert_daily_actor_rows(
            session=session,
            rows=merged_actors,
        )
        return FlushUsageMetricsResult(
            counters_upserted=counters_upserted,
            actors_upserted=actors_upserted,
        )

    # Counter increments are additive, so commit-phase connection ambiguity cannot be retried safely.
    return await run_transaction(_write, idempotent=False)


async def handle_record_daily_guild_snapshots(
    *,
    day: date,
    guilds: Sequence[GuildSnapshotInput],
    curr_time: datetime,
) -> int:
    """Validates guild reach entries and persists daily server snapshots transactionally."""
    params = RecordDailySnapshotsInput.model_validate(
        {
            "day": day,
            "guilds": tuple(guilds),
            "curr_time": curr_time,
        }
    )
    merged_guilds = params.merged_guilds()
    if not merged_guilds:
        return 0

    async def _write(session: AsyncSession) -> int:
        return await executors.upsert_daily_snapshot_rows(
            session=session,
            day=params.day,
            guilds=merged_guilds,
            curr_time=params.curr_time,
        )

    return await run_transaction(_write, idempotent=True)
