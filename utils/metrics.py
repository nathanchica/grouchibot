import asyncio
import contextlib
import logging
import re
from collections.abc import Awaitable, Callable, Iterable
from datetime import UTC, date, datetime
from typing import Final

from pydantic import ValidationError

from data.common.errors import is_commit_ambiguous_error
from data.metrics.constants import (
    GLOBAL_METRIC_SERVER_ID,
    LATENCY_BUCKETS,
    METRIC_KEY_MAX_LENGTH,
    METRIC_KEY_PATTERN,
    PASSIVE_METRIC_KEYS,
    MetricActorType,
    MetricUserType,
    merge_actor_types,
)
from data.metrics.types import (
    ActorActivityInput,
    CounterIncrementInput,
    FlushUsageMetricsResult,
)

logger = logging.getLogger(__name__)

DEFAULT_FLUSH_INTERVAL_SECONDS: Final[float] = 60.0
DEFAULT_SNAPSHOT_INTERVAL_SECONDS: Final[float] = 3600.0
DEFAULT_MAX_BUFFERED_COUNTERS: Final[int] = 10_000
DEFAULT_MAX_BUFFERED_ACTORS: Final[int] = 10_000
DEFAULT_CLOSE_DRAIN_TIMEOUT_SECONDS: Final[float] = 5.0

_METRIC_KEY_RE: Final[re.Pattern[str]] = re.compile(METRIC_KEY_PATTERN)
_DISALLOWED_SEGMENT_CHARS_RE: Final[re.Pattern[str]] = re.compile(r"[^a-z0-9_.:-]+")
_REPEATED_DOTS_RE: Final[re.Pattern[str]] = re.compile(r"\.{2,}")

type FlushFn = Callable[
    [list[CounterIncrementInput], list[ActorActivityInput], datetime], Awaitable[FlushUsageMetricsResult]
]
type SnapshotFn = Callable[[date, datetime], Awaitable[int | None]]


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _normalize_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def latency_bucket_suffix(*, duration_ms: float) -> str:
    """Maps a non-negative duration in milliseconds to a fixed metric bucket suffix."""
    for threshold_ms, label in LATENCY_BUCKETS:
        if threshold_ms is None or duration_ms < threshold_ms:
            return label
    return LATENCY_BUCKETS[-1][1]


def set_target_metric_metadata(*, target: object, key: str, value: object) -> None:
    """Stores metric metadata on `target` (`extras` dict on slotted interactions, else attribute)."""
    extras = getattr(target, "extras", None)
    if isinstance(extras, dict):
        extras[key] = value
        return
    setattr(target, key, value)


def get_target_metric_metadata(*, target: object, key: str) -> object:
    """Reads metric metadata from `target` (`extras` dict on slotted interactions, else attribute)."""
    extras = getattr(target, "extras", None)
    if isinstance(extras, dict):
        return extras.get(key)
    return getattr(target, key, None)


def normalize_metric_segment(*, raw: str, fallback: str = "unknown") -> str:
    """Normalizes a command or feature name into a safe lowercase metric key segment."""
    if not isinstance(raw, str):
        return fallback
    cleaned = raw.strip().lower().replace(" ", ".").replace("/", ".")
    cleaned = _DISALLOWED_SEGMENT_CHARS_RE.sub("_", cleaned)
    cleaned = _REPEATED_DOTS_RE.sub(".", cleaned).strip("._")
    if not cleaned:
        return fallback
    return cleaned[:64]


class MetricsCollector:
    """Non-blocking, bounded in-memory usage metrics aggregator with periodic DB flushing."""

    def __init__(
        self,
        *,
        flush_fn: FlushFn | None = None,
        snapshot_fn: SnapshotFn | None = None,
        flush_interval_seconds: float = DEFAULT_FLUSH_INTERVAL_SECONDS,
        snapshot_interval_seconds: float = DEFAULT_SNAPSHOT_INTERVAL_SECONDS,
        max_buffered_counters: int = DEFAULT_MAX_BUFFERED_COUNTERS,
        max_buffered_actors: int = DEFAULT_MAX_BUFFERED_ACTORS,
        passive_metric_keys: Iterable[str] = PASSIVE_METRIC_KEYS,
        now_fn: Callable[[], datetime] = _utc_now,
    ) -> None:
        if flush_interval_seconds <= 0:
            raise ValueError("flush_interval_seconds must be positive")
        if snapshot_interval_seconds <= 0:
            raise ValueError("snapshot_interval_seconds must be positive")
        if max_buffered_counters <= 0:
            raise ValueError("max_buffered_counters must be positive")
        if max_buffered_actors <= 0:
            raise ValueError("max_buffered_actors must be positive")

        self._flush_fn = flush_fn
        self._snapshot_fn = snapshot_fn
        self._flush_interval_seconds = flush_interval_seconds
        self._snapshot_interval_seconds = snapshot_interval_seconds
        self._max_buffered_counters = max_buffered_counters
        self._max_buffered_actors = max_buffered_actors
        self._passive_metric_keys: frozenset[str] = frozenset(
            key.strip().lower() for key in passive_metric_keys if isinstance(key, str) and key.strip()
        )
        self._now_fn = now_fn

        self._counters: dict[tuple[date, int, str, MetricUserType], int] = {}
        self._actors: dict[tuple[date, int, int], tuple[MetricActorType, datetime, datetime]] = {}
        self._has_active_activity: bool = False
        self._flush_lock = asyncio.Lock()
        self._snapshot_lock = asyncio.Lock()
        self._stop_event: asyncio.Event | None = None
        self._worker_task: asyncio.Task[None] | None = None
        self._last_snapshot_day: date | None = None
        self._last_snapshot_failure_monotonic: float | None = None
        self._closed: bool = False

    def _resolve_now(self, curr_time: datetime | None = None) -> datetime:
        return _normalize_utc(curr_time if curr_time is not None else self._now_fn())

    def increment(
        self,
        *,
        server_id: int,
        metric_key: str,
        user_type: MetricUserType = MetricUserType.SYSTEM,
        delta: int = 1,
        curr_time: datetime | None = None,
    ) -> None:
        """Buffers an additive counter increment in memory."""
        if (
            self._closed
            or isinstance(delta, bool)
            or not isinstance(delta, int)
            or delta <= 0
            or isinstance(server_id, bool)
            or not isinstance(server_id, int)
            or server_id < 0
        ):
            return
        normalized_key = metric_key.strip().lower()
        if (
            not normalized_key
            or len(normalized_key) > METRIC_KEY_MAX_LENGTH
            or not _METRIC_KEY_RE.fullmatch(normalized_key)
        ):
            return

        curr_time = self._resolve_now(curr_time)
        key = (curr_time.date(), server_id, normalized_key, user_type)
        existing = self._counters.get(key)
        if existing is None:
            if len(self._counters) >= self._max_buffered_counters:
                return
            self._counters[key] = delta
        else:
            self._counters[key] = existing + delta
        if normalized_key not in self._passive_metric_keys:
            self._has_active_activity = True

    def record_actor(
        self,
        *,
        server_id: int,
        user_id: int,
        user_type: MetricActorType,
        curr_time: datetime | None = None,
    ) -> None:
        """Buffers a deduplicated daily server actor record in memory."""
        if (
            self._closed
            or isinstance(server_id, bool)
            or not isinstance(server_id, int)
            or isinstance(user_id, bool)
            or not isinstance(user_id, int)
            or server_id <= 0
            or user_id <= 0
        ):
            return
        curr_time = self._resolve_now(curr_time)
        key = (curr_time.date(), server_id, user_id)
        existing = self._actors.get(key)
        if existing is None:
            if len(self._actors) >= self._max_buffered_actors:
                return
            self._actors[key] = (user_type, curr_time, curr_time)
        else:
            merged_type = merge_actor_types(existing=existing[0], incoming=user_type)
            merged_first = min(existing[1], curr_time)
            merged_last = max(existing[2], curr_time)
            self._actors[key] = (merged_type, merged_first, merged_last)
        self._has_active_activity = True

    def observe_latency_ms(
        self,
        *,
        server_id: int,
        metric_prefix: str,
        duration_ms: float,
        user_type: MetricUserType,
        curr_time: datetime | None = None,
    ) -> None:
        """Records a latency observation into a fixed bucket counter under `metric_prefix`."""
        bucket = latency_bucket_suffix(duration_ms=max(0.0, duration_ms))
        self.increment(
            server_id=server_id,
            metric_key=f"{metric_prefix}.{bucket}",
            user_type=user_type,
            delta=1,
            curr_time=curr_time,
        )

    @property
    def buffered_counter_count(self) -> int:
        """Returns the number of distinct counter keys currently buffered in memory."""
        return len(self._counters)

    @property
    def buffered_actor_count(self) -> int:
        """Returns the number of distinct actor keys currently buffered in memory."""
        return len(self._actors)

    @property
    def has_active_activity(self) -> bool:
        """Returns True when buffered metrics include at least one non-passive counter or actor."""
        return self._has_active_activity

    def _recompute_active_flag(self) -> None:
        if self._actors:
            self._has_active_activity = True
            return
        self._has_active_activity = any(
            metric_key not in self._passive_metric_keys for (_, _, metric_key, _) in self._counters
        )

    def _remerge_counters(self, *, pending: dict[tuple[date, int, str, MetricUserType], int]) -> None:
        for key, delta in pending.items():
            existing = self._counters.get(key)
            if existing is not None:
                self._counters[key] = existing + delta
            elif len(self._counters) < self._max_buffered_counters:
                self._counters[key] = delta

    def _remerge_actors(
        self,
        *,
        pending: dict[tuple[date, int, int], tuple[MetricActorType, datetime, datetime]],
    ) -> None:
        for key, (user_type, first_seen_at, last_seen_at) in pending.items():
            existing = self._actors.get(key)
            if existing is not None:
                self._actors[key] = (
                    merge_actor_types(existing=existing[0], incoming=user_type),
                    min(existing[1], first_seen_at),
                    max(existing[2], last_seen_at),
                )
            elif len(self._actors) < self._max_buffered_actors:
                self._actors[key] = (user_type, first_seen_at, last_seen_at)

    async def flush_once(self, *, only_if_active: bool = False) -> FlushUsageMetricsResult:
        """Swaps out pending buffers and flushes them via `flush_fn`, skipping DB writes when empty or passive-only."""
        async with self._flush_lock:
            if not self._counters and not self._actors:
                return FlushUsageMetricsResult(counters_upserted=0, actors_upserted=0)
            if only_if_active and not self._has_active_activity:
                return FlushUsageMetricsResult(counters_upserted=0, actors_upserted=0)

            pending_counters = self._counters
            pending_actors = self._actors
            self._counters = {}
            self._actors = {}
            self._has_active_activity = False

            if self._flush_fn is None:
                return FlushUsageMetricsResult(counters_upserted=0, actors_upserted=0)

            counter_rows = [
                CounterIncrementInput(
                    day=day,
                    server_id=server_id,
                    metric_key=metric_key,
                    user_type=user_type,
                    delta=delta,
                )
                for (day, server_id, metric_key, user_type), delta in pending_counters.items()
            ]
            actor_rows = [
                ActorActivityInput(
                    day=day,
                    server_id=server_id,
                    user_id=user_id,
                    user_type=user_type,
                    seen_at=last_seen_at,
                    first_seen_at=first_seen_at,
                )
                for (day, server_id, user_id), (user_type, first_seen_at, last_seen_at) in pending_actors.items()
            ]
            curr_time = self._resolve_now()
            try:
                return await self._flush_fn(counter_rows, actor_rows, curr_time)
            except ValidationError:
                logger.error("Dropping invalid buffered usage metrics batch", exc_info=True)
                return FlushUsageMetricsResult(counters_upserted=0, actors_upserted=0)
            except Exception as exc:
                if is_commit_ambiguous_error(exc=exc):
                    logger.warning(
                        "Ambiguous commit outcome flushing usage metrics; dropping additive counters to avoid "
                        "double-counting and re-queuing idempotent actors",
                        exc_info=True,
                    )
                    self._remerge_actors(pending=pending_actors)
                    self._recompute_active_flag()
                    return FlushUsageMetricsResult(counters_upserted=0, actors_upserted=0)
                logger.warning("Failed to flush buffered usage metrics; re-queuing batch", exc_info=True)
                self._remerge_counters(pending=pending_counters)
                self._remerge_actors(pending=pending_actors)
                self._recompute_active_flag()
                return FlushUsageMetricsResult(counters_upserted=0, actors_upserted=0)

    async def capture_snapshot_if_due(self, *, force: bool = False) -> bool:
        """Invokes `snapshot_fn` once per UTC date (or immediately when `force=True`) and drains pending metrics."""
        if self._snapshot_fn is None or self._closed:
            return False

        captured = False
        async with self._snapshot_lock:
            curr_time = self._resolve_now()
            today = curr_time.date()
            if not force and self._last_snapshot_day == today:
                return False
            loop = asyncio.get_running_loop()
            try:
                result = await self._snapshot_fn(today, curr_time)
            except Exception:
                self._last_snapshot_failure_monotonic = loop.time()
                logger.warning("Failed to capture daily guild metrics snapshot", exc_info=True)
                return False
            if result is None:
                return False
            self._last_snapshot_day = today
            self._last_snapshot_failure_monotonic = None
            captured = True

        if captured:
            await self.flush_once()
        return captured

    def start(self) -> None:
        """Starts the periodic background flush/snapshot task on the active event loop."""
        if self._closed:
            raise RuntimeError("Cannot start a closed MetricsCollector.")
        if self._worker_task is not None and not self._worker_task.done():
            return

        loop = asyncio.get_running_loop()
        self._stop_event = asyncio.Event()
        self._worker_task = loop.create_task(self._worker_loop(), name="grouchibot-metrics-flusher")

    async def _worker_loop(self) -> None:
        stop_event = self._stop_event
        if stop_event is None:
            return
        loop = asyncio.get_running_loop()
        while not stop_event.is_set():
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=self._flush_interval_seconds)
                break
            except TimeoutError:
                pass
            snapshot_captured = False
            if (
                self._snapshot_fn is not None
                and self._last_snapshot_day != self._resolve_now().date()
                and (
                    self._last_snapshot_failure_monotonic is None
                    or (loop.time() - self._last_snapshot_failure_monotonic) >= self._snapshot_interval_seconds
                )
            ):
                snapshot_captured = await self.capture_snapshot_if_due()
            if not snapshot_captured:
                await self.flush_once(only_if_active=True)

    async def aclose(self, *, drain_timeout: float = DEFAULT_CLOSE_DRAIN_TIMEOUT_SECONDS) -> None:
        """Stops the background worker and drains pending metrics within `drain_timeout`."""
        if self._closed and self._worker_task is None:
            return
        self._closed = True

        loop = asyncio.get_running_loop()
        bounded_timeout = max(0.0, drain_timeout)
        deadline = loop.time() + bounded_timeout

        stop_event = self._stop_event
        if stop_event is not None:
            stop_event.set()

        worker_task = self._worker_task
        self._worker_task = None
        self._stop_event = None
        if worker_task is not None and not worker_task.done():
            try:
                await asyncio.wait_for(worker_task, timeout=max(0.0, deadline - loop.time()))
            except TimeoutError:
                worker_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await worker_task
            except asyncio.CancelledError:
                current_task = asyncio.current_task()
                if current_task is not None and current_task.cancelling() > 0:
                    raise
            except Exception:
                logger.warning("Metrics background worker exited with error during shutdown", exc_info=True)

        try:
            await asyncio.wait_for(self.flush_once(), timeout=max(0.0, deadline - loop.time()))
        except TimeoutError:
            logger.warning("Timed out draining buffered usage metrics during shutdown")
        except Exception:
            logger.warning("Failed draining buffered usage metrics during shutdown", exc_info=True)


_collector: MetricsCollector | None = None


def set_metrics_collector(collector: MetricsCollector | None) -> None:
    """Sets the process-wide `MetricsCollector` instance (or `None` to disable)."""
    global _collector
    _collector = collector


def get_metrics_collector() -> MetricsCollector | None:
    """Returns the currently active `MetricsCollector`, or `None` when disabled."""
    return _collector


def increment_metric(
    *,
    server_id: int | None,
    metric_key: str,
    user_type: MetricUserType = MetricUserType.SYSTEM,
    delta: int = 1,
    curr_time: datetime | None = None,
) -> None:
    """Safely records a counter increment on the active collector (no-op when disabled)."""
    collector = _collector
    if collector is None:
        return
    resolved_server_id = GLOBAL_METRIC_SERVER_ID if server_id is None else server_id
    try:
        collector.increment(
            server_id=resolved_server_id,
            metric_key=metric_key,
            user_type=user_type,
            delta=delta,
            curr_time=curr_time,
        )
    except Exception:
        logger.debug("Ignored metrics increment failure for key %r", metric_key, exc_info=True)


def record_actor_activity(
    *,
    server_id: int | None,
    user_id: int | None,
    user_type: MetricActorType,
    curr_time: datetime | None = None,
) -> None:
    """Safely records daily server actor activity on the active collector (no-op when disabled)."""
    collector = _collector
    if collector is None or server_id is None or user_id is None:
        return
    try:
        collector.record_actor(
            server_id=server_id,
            user_id=user_id,
            user_type=user_type,
            curr_time=curr_time,
        )
    except Exception:
        logger.debug("Ignored metrics actor recording failure for user %s", user_id, exc_info=True)


def observe_latency_ms(
    *,
    server_id: int | None,
    metric_prefix: str,
    duration_ms: float,
    user_type: MetricUserType,
    curr_time: datetime | None = None,
) -> None:
    """Safely records a command latency bucket on the active collector (no-op when disabled)."""
    collector = _collector
    if collector is None:
        return
    resolved_server_id = GLOBAL_METRIC_SERVER_ID if server_id is None else server_id
    try:
        collector.observe_latency_ms(
            server_id=resolved_server_id,
            metric_prefix=metric_prefix,
            duration_ms=duration_ms,
            user_type=user_type,
            curr_time=curr_time,
        )
    except Exception:
        logger.debug("Ignored latency metric failure for prefix %r", metric_prefix, exc_info=True)
