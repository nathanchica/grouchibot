from dataclasses import dataclass
from datetime import date, datetime

from data.metrics.constants import MetricActorType, MetricUserType


@dataclass(frozen=True, slots=True)
class CounterIncrementInput:
    """Validated increment payload for a single daily counter bucket."""

    day: date
    server_id: int
    metric_key: str
    user_type: MetricUserType
    delta: int


@dataclass(frozen=True, slots=True)
class ActorActivityInput:
    """Validated activity payload for a single daily unique server actor."""

    day: date
    server_id: int
    user_id: int
    user_type: MetricActorType
    seen_at: datetime
    first_seen_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class ActorDayRecord:
    """Deduplicated actor-day projection with resolved daily `MetricActorType`."""

    day: date
    user_id: int
    user_type: MetricActorType


@dataclass(frozen=True, slots=True)
class GuildSnapshotInput:
    """Validated guild member reach input for a daily snapshot."""

    server_id: int
    member_count: int


@dataclass(frozen=True, slots=True)
class FlushUsageMetricsResult:
    """Counts of counter and actor rows upserted in a metrics flush."""

    counters_upserted: int
    actors_upserted: int


@dataclass(frozen=True, slots=True)
class DomainUsageTotals:
    """Aggregated fame and party domain totals over a reporting window."""

    fame_transactions_by_source: tuple[tuple[str, int], ...]
    unique_fame_givers: int
    unique_fame_receivers: int
    fame_messages_created: int
    avg_fame_message_joins: float
    active_parties_by_category: tuple[tuple[str, int], ...]
    active_party_members: int
