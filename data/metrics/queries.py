from datetime import date, datetime

from data.common.types import SnowflakeInput
from data.metrics.constants import MetricActorType, MetricUserType
from data.metrics.models import UsageDailyActor, UsageDailyCounter, UsageDailySnapshot
from data.metrics.query_handlers import (
    handle_get_domain_usage_totals,
    handle_get_usage_actor_days,
    handle_get_usage_actors,
    handle_get_usage_counter_totals,
    handle_get_usage_counters,
    handle_get_usage_snapshots,
)
from data.metrics.types import ActorDayRecord, DomainUsageTotals


async def get_usage_counters(
    *,
    start_day: date,
    end_day: date,
    server_id: int | str | None = None,
    user_type: MetricUserType | str | None = None,
    metric_prefix: str | None = None,
) -> list[UsageDailyCounter]:
    """Fetches daily usage counter rollups over `[start_day, end_day]`.

    Args:
        start_day: Inclusive start UTC calendar date.
        end_day: Inclusive end UTC calendar date.
        server_id: Optional server filter (`0` for global metrics, or `None` for all servers).
        user_type: Optional `MetricUserType` filter.
        metric_prefix: Optional prefix filter on `metric_key`.

    Returns:
        List of matching `UsageDailyCounter` rows ordered by date, server, metric key, and user type.
    """
    return await handle_get_usage_counters(
        start_day=start_day,
        end_day=end_day,
        server_id=server_id,
        user_type=user_type,
        metric_prefix=metric_prefix,
    )


async def get_usage_counter_totals(
    *,
    start_day: date,
    end_day: date,
    server_id: int | str | None = None,
    user_type: MetricUserType | str | None = None,
    exclude_user_type: MetricUserType | str | None = None,
    metric_prefix: str | None = None,
) -> dict[str, int]:
    """Fetches SQL-aggregated counter totals by `metric_key` over `[start_day, end_day]`.

    Args:
        start_day: Inclusive start UTC calendar date.
        end_day: Inclusive end UTC calendar date.
        server_id: Optional server filter (`0` for global metrics, or `None` for all servers).
        user_type: Optional `MetricUserType` inclusion filter.
        exclude_user_type: Optional `MetricUserType` exclusion filter.
        metric_prefix: Optional prefix filter on `metric_key`.

    Returns:
        Dictionary mapping `metric_key` to summed count over the window.
    """
    return await handle_get_usage_counter_totals(
        start_day=start_day,
        end_day=end_day,
        server_id=server_id,
        user_type=user_type,
        exclude_user_type=exclude_user_type,
        metric_prefix=metric_prefix,
    )


async def get_usage_actor_days(
    *,
    start_day: date,
    end_day: date,
    server_id: SnowflakeInput | None = None,
    user_type: MetricActorType | str | None = None,
) -> list[ActorDayRecord]:
    """Fetches SQL-deduplicated `(day, user_id)` actor records over `[start_day, end_day]`.

    Args:
        start_day: Inclusive start UTC calendar date.
        end_day: Inclusive end UTC calendar date.
        server_id: Optional server Discord snowflake ID filter.
        user_type: Optional `MetricActorType` filter.

    Returns:
        List of `ActorDayRecord` projections ordered by date and user ID.
    """
    return await handle_get_usage_actor_days(
        start_day=start_day,
        end_day=end_day,
        server_id=server_id,
        user_type=user_type,
    )


async def get_usage_actors(
    *,
    start_day: date,
    end_day: date,
    server_id: SnowflakeInput | None = None,
    user_type: MetricActorType | str | None = None,
) -> list[UsageDailyActor]:
    """Fetches deduplicated daily unique server actor rows over `[start_day, end_day]`.

    Args:
        start_day: Inclusive start UTC calendar date.
        end_day: Inclusive end UTC calendar date.
        server_id: Optional server Discord snowflake ID filter.
        user_type: Optional `MetricActorType` filter.

    Returns:
        List of matching `UsageDailyActor` rows ordered by date, server, and user ID.
    """
    return await handle_get_usage_actors(
        start_day=start_day,
        end_day=end_day,
        server_id=server_id,
        user_type=user_type,
    )


async def get_usage_snapshots(
    *,
    start_day: date,
    end_day: date,
    server_id: SnowflakeInput | None = None,
) -> list[UsageDailySnapshot]:
    """Fetches daily guild reach and party activity snapshots over `[start_day, end_day]`.

    Args:
        start_day: Inclusive start UTC calendar date.
        end_day: Inclusive end UTC calendar date.
        server_id: Optional server Discord snowflake ID filter.

    Returns:
        List of matching `UsageDailySnapshot` rows ordered by date and server.
    """
    return await handle_get_usage_snapshots(
        start_day=start_day,
        end_day=end_day,
        server_id=server_id,
    )


async def get_domain_usage_totals(
    *,
    start_time: datetime,
    end_time: datetime,
    curr_time: datetime,
    server_id: SnowflakeInput | None = None,
) -> DomainUsageTotals:
    """Fetches aggregated fame and party domain totals over `[start_time, end_time)`.

    Args:
        start_time: Inclusive UTC start timestamp for fame window queries.
        end_time: Exclusive UTC end timestamp for fame window queries.
        curr_time: Current UTC timestamp used to filter non-expired temporary party members.
        server_id: Optional server Discord snowflake ID filter.

    Returns:
        A `DomainUsageTotals` summary dataclass.
    """
    return await handle_get_domain_usage_totals(
        start_time=start_time,
        end_time=end_time,
        curr_time=curr_time,
        server_id=server_id,
    )
