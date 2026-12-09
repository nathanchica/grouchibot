from datetime import date, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from data.common.retry import run_read
from data.common.types import SnowflakeInput
from data.metrics import executors
from data.metrics.constants import MetricActorType, MetricUserType
from data.metrics.models import UsageDailyActor, UsageDailyCounter, UsageDailySnapshot
from data.metrics.types import ActorDayRecord, DomainUsageTotals
from data.metrics.validators import (
    GetDomainUsageTotalsInput,
    GetUsageActorsInput,
    GetUsageCountersInput,
    GetUsageSnapshotsInput,
)


async def handle_get_usage_counters(
    *,
    start_day: date,
    end_day: date,
    server_id: int | str | None = None,
    user_type: MetricUserType | str | None = None,
    metric_prefix: str | None = None,
) -> list[UsageDailyCounter]:
    """Validates filters and reads `UsageDailyCounter` rows over `[start_day, end_day]`."""
    params = GetUsageCountersInput(
        start_day=start_day,
        end_day=end_day,
        server_id=server_id,
        user_type=user_type,
        metric_prefix=metric_prefix,
    )

    async def _read(session: AsyncSession) -> list[UsageDailyCounter]:
        return await executors.select_usage_counters(
            session=session,
            start_day=params.start_day,
            end_day=params.end_day,
            server_id=params.server_id,
            user_type=params.user_type,
            metric_prefix=params.metric_prefix,
        )

    return await run_read(_read)


async def handle_get_usage_actors(
    *,
    start_day: date,
    end_day: date,
    server_id: SnowflakeInput | None = None,
    user_type: MetricActorType | str | None = None,
) -> list[UsageDailyActor]:
    """Validates filters and reads `UsageDailyActor` rows over `[start_day, end_day]`."""
    params = GetUsageActorsInput(
        start_day=start_day,
        end_day=end_day,
        server_id=server_id,
        user_type=user_type,
    )

    async def _read(session: AsyncSession) -> list[UsageDailyActor]:
        return await executors.select_usage_actors(
            session=session,
            start_day=params.start_day,
            end_day=params.end_day,
            server_id=params.server_id,
            user_type=params.user_type,
        )

    return await run_read(_read)


async def handle_get_usage_snapshots(
    *,
    start_day: date,
    end_day: date,
    server_id: SnowflakeInput | None = None,
) -> list[UsageDailySnapshot]:
    """Validates filters and reads `UsageDailySnapshot` rows over `[start_day, end_day]`."""
    params = GetUsageSnapshotsInput(
        start_day=start_day,
        end_day=end_day,
        server_id=server_id,
    )

    async def _read(session: AsyncSession) -> list[UsageDailySnapshot]:
        return await executors.select_usage_snapshots(
            session=session,
            start_day=params.start_day,
            end_day=params.end_day,
            server_id=params.server_id,
        )

    return await run_read(_read)


async def handle_get_domain_usage_totals(
    *,
    start_time: datetime,
    end_time: datetime,
    curr_time: datetime,
    server_id: SnowflakeInput | None = None,
) -> DomainUsageTotals:
    """Validates filters and aggregates fame and party domain totals."""
    params = GetDomainUsageTotalsInput(
        start_time=start_time,
        end_time=end_time,
        curr_time=curr_time,
        server_id=server_id,
    )

    async def _read(session: AsyncSession) -> DomainUsageTotals:
        return await executors.select_domain_usage_totals(
            session=session,
            start_time=params.start_time,
            end_time=params.end_time,
            curr_time=params.curr_time,
            server_id=params.server_id,
        )

    return await run_read(_read)


async def handle_get_usage_counter_totals(
    *,
    start_day: date,
    end_day: date,
    server_id: int | str | None = None,
    user_type: MetricUserType | str | None = None,
    exclude_user_type: MetricUserType | str | None = None,
    metric_prefix: str | None = None,
) -> dict[str, int]:
    """Validates filters and aggregates `UsageDailyCounter` sums by `metric_key`."""
    params = GetUsageCountersInput(
        start_day=start_day,
        end_day=end_day,
        server_id=server_id,
        user_type=user_type,
        exclude_user_type=exclude_user_type,
        metric_prefix=metric_prefix,
    )

    async def _read(session: AsyncSession) -> dict[str, int]:
        return await executors.select_usage_counter_totals(
            session=session,
            start_day=params.start_day,
            end_day=params.end_day,
            server_id=params.server_id,
            user_type=params.user_type,
            exclude_user_type=params.exclude_user_type,
            metric_prefix=params.metric_prefix,
        )

    return await run_read(_read)


async def handle_get_usage_actor_days(
    *,
    start_day: date,
    end_day: date,
    server_id: SnowflakeInput | None = None,
    user_type: MetricActorType | str | None = None,
) -> list[ActorDayRecord]:
    """Validates filters and reads deduplicated daily actor projections over `[start_day, end_day]`."""
    params = GetUsageActorsInput(
        start_day=start_day,
        end_day=end_day,
        server_id=server_id,
        user_type=user_type,
    )

    async def _read(session: AsyncSession) -> list[ActorDayRecord]:
        return await executors.select_usage_actor_days(
            session=session,
            start_day=params.start_day,
            end_day=params.end_day,
            server_id=params.server_id,
            user_type=params.user_type,
        )

    return await run_read(_read)
