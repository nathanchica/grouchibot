import re
from datetime import date, datetime
from typing import Annotated, Final

from pydantic import BeforeValidator, ConfigDict, Field, model_validator

from data.common.validators import (
    MAX_BIGINT,
    DataInputModel,
    NonNegativeBigInt,
    PositiveBigInt,
    SnowflakeId,
    UtcDatetime,
    str_enum_validator,
)
from data.metrics.constants import (
    METRIC_KEY_MAX_LENGTH,
    METRIC_KEY_PATTERN,
    MetricActorType,
    MetricUserType,
    merge_actor_types,
)
from data.metrics.types import (
    ActorActivityInput,
    CounterIncrementInput,
    GuildSnapshotInput,
)

_METRIC_KEY_RE: Final[re.Pattern[str]] = re.compile(METRIC_KEY_PATTERN)


class _FromAttributesInputModel(DataInputModel):
    """Strict frozen Pydantic input model accepting matching dataclass attributes."""

    model_config = ConfigDict(
        strict=True,
        arbitrary_types_allowed=True,
        extra="forbid",
        frozen=True,
        from_attributes=True,
    )


def _validate_plain_date(value: object) -> date:
    if isinstance(value, datetime) or not isinstance(value, date):
        raise ValueError("must be a date (not a datetime)")
    return value


def _coerce_non_negative_server_id(value: object) -> int:
    if isinstance(value, bool) or value is None:
        raise ValueError("server_id must be a non-negative integer")
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        stripped = value.strip()
        if stripped and stripped.isascii() and stripped.isdigit():
            return int(stripped)
        raise ValueError(f"server_id must be a non-negative integer, got {value!r}")
    raise ValueError(f"server_id must be a non-negative integer, got {value!r}")


def _validate_metric_key(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("metric_key must be a string")
    normalized = value.strip().lower()
    if not normalized or len(normalized) > METRIC_KEY_MAX_LENGTH:
        raise ValueError(f"metric_key must be between 1 and {METRIC_KEY_MAX_LENGTH} characters")
    if not _METRIC_KEY_RE.fullmatch(normalized):
        raise ValueError(f"metric_key {value!r} contains invalid characters")
    return normalized


def _validate_metric_prefix(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("metric_prefix must be a string")
    normalized = value.strip().lower()
    if not normalized or len(normalized) > METRIC_KEY_MAX_LENGTH:
        raise ValueError(f"metric_prefix must be between 1 and {METRIC_KEY_MAX_LENGTH} characters")
    return normalized


PlainDate = Annotated[date, BeforeValidator(_validate_plain_date)]
MetricServerId = Annotated[int, BeforeValidator(_coerce_non_negative_server_id), Field(ge=0, le=MAX_BIGINT)]
MetricKey = Annotated[str, BeforeValidator(_validate_metric_key)]
MetricPrefix = Annotated[str, BeforeValidator(_validate_metric_prefix)]
MetricUserTypeInput = Annotated[MetricUserType, str_enum_validator(MetricUserType)]
MetricActorTypeInput = Annotated[MetricActorType, str_enum_validator(MetricActorType)]


class CounterIncrementItemInput(_FromAttributesInputModel):
    """Validated counter increment entry."""

    day: PlainDate
    server_id: MetricServerId
    metric_key: MetricKey
    user_type: MetricUserTypeInput
    delta: PositiveBigInt


class ActorActivityItemInput(_FromAttributesInputModel):
    """Validated actor activity entry."""

    day: PlainDate
    server_id: SnowflakeId
    user_id: SnowflakeId
    user_type: MetricActorTypeInput
    seen_at: UtcDatetime
    first_seen_at: UtcDatetime | None = None

    @model_validator(mode="after")
    def _validate_seen_order(self) -> "ActorActivityItemInput":
        if self.first_seen_at is not None and self.first_seen_at > self.seen_at:
            raise ValueError("first_seen_at must be on or before seen_at")
        return self


class FlushUsageMetricsInput(DataInputModel):
    """Validated input for flushing counter and actor batches."""

    counters: tuple[CounterIncrementItemInput, ...]
    actors: tuple[ActorActivityItemInput, ...]
    curr_time: UtcDatetime

    def merged_counters(self) -> list[CounterIncrementInput]:
        """Merges duplicate counter keys within the batch and returns sorted rows."""
        merged: dict[tuple[date, int, str, MetricUserType], int] = {}
        for item in self.counters:
            key = (item.day, item.server_id, item.metric_key, item.user_type)
            new_delta = merged.get(key, 0) + item.delta
            if new_delta > MAX_BIGINT:
                raise ValueError(f"merged counter delta {new_delta} exceeds signed 64-bit BIGINT bounds")
            merged[key] = new_delta
        return [
            CounterIncrementInput(
                day=day,
                server_id=server_id,
                metric_key=metric_key,
                user_type=user_type,
                delta=delta,
            )
            for (day, server_id, metric_key, user_type), delta in sorted(
                merged.items(),
                key=lambda entry: (entry[0][0], entry[0][1], entry[0][2], entry[0][3].value),
            )
        ]

    def merged_actors(self) -> list[ActorActivityInput]:
        """Merges duplicate actor keys within the batch and returns sorted rows."""
        merged: dict[tuple[date, int, int], tuple[MetricActorType, datetime, datetime]] = {}
        for item in self.actors:
            key = (item.day, item.server_id, item.user_id)
            item_first = item.first_seen_at if item.first_seen_at is not None else item.seen_at
            existing = merged.get(key)
            if existing is None:
                merged[key] = (item.user_type, item_first, item.seen_at)
            else:
                merged_type = merge_actor_types(existing=existing[0], incoming=item.user_type)
                merged_first = min(existing[1], item_first)
                merged_seen = max(existing[2], item.seen_at)
                merged[key] = (merged_type, merged_first, merged_seen)
        return [
            ActorActivityInput(
                day=day,
                server_id=server_id,
                user_id=user_id,
                user_type=user_type,
                seen_at=seen_at,
                first_seen_at=first_seen_at,
            )
            for (day, server_id, user_id), (user_type, first_seen_at, seen_at) in sorted(merged.items())
        ]


class GuildSnapshotItemInput(_FromAttributesInputModel):
    """Validated guild reach entry for daily snapshots."""

    server_id: SnowflakeId
    member_count: NonNegativeBigInt


class RecordDailySnapshotsInput(DataInputModel):
    """Validated input for recording daily guild snapshots."""

    day: PlainDate
    guilds: tuple[GuildSnapshotItemInput, ...]
    curr_time: UtcDatetime

    def merged_guilds(self) -> list[GuildSnapshotInput]:
        """Deduplicates guild snapshots by `server_id` and returns sorted entries."""
        by_server: dict[int, int] = {}
        for item in self.guilds:
            by_server[item.server_id] = item.member_count
        return [
            GuildSnapshotInput(server_id=server_id, member_count=member_count)
            for server_id, member_count in sorted(by_server.items())
        ]


class GetUsageCountersInput(DataInputModel):
    """Validated query parameters for reading daily usage counters."""

    start_day: PlainDate
    end_day: PlainDate
    server_id: MetricServerId | None = None
    user_type: MetricUserTypeInput | None = None
    exclude_user_type: MetricUserTypeInput | None = None
    metric_prefix: MetricPrefix | None = None

    @model_validator(mode="after")
    def _validate_range(self) -> "GetUsageCountersInput":
        if self.start_day > self.end_day:
            raise ValueError("start_day must be on or before end_day")
        return self


class GetUsageActorsInput(DataInputModel):
    """Validated query parameters for reading daily unique actors."""

    start_day: PlainDate
    end_day: PlainDate
    server_id: SnowflakeId | None = None
    user_type: MetricActorTypeInput | None = None

    @model_validator(mode="after")
    def _validate_range(self) -> "GetUsageActorsInput":
        if self.start_day > self.end_day:
            raise ValueError("start_day must be on or before end_day")
        return self


class GetUsageSnapshotsInput(DataInputModel):
    """Validated query parameters for reading daily guild snapshots."""

    start_day: PlainDate
    end_day: PlainDate
    server_id: SnowflakeId | None = None

    @model_validator(mode="after")
    def _validate_range(self) -> "GetUsageSnapshotsInput":
        if self.start_day > self.end_day:
            raise ValueError("start_day must be on or before end_day")
        return self


class GetDomainUsageTotalsInput(DataInputModel):
    """Validated query parameters for reading fame & party domain totals."""

    start_time: UtcDatetime
    end_time: UtcDatetime
    curr_time: UtcDatetime
    server_id: SnowflakeId | None = None

    @model_validator(mode="after")
    def _validate_range(self) -> "GetDomainUsageTotalsInput":
        if self.start_time > self.end_time:
            raise ValueError("start_time must be on or before end_time")
        return self
