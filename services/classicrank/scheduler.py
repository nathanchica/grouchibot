import asyncio
import inspect
import logging
import math
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from typing import Final

import discord

from core.maintenance import get_next_utc_day_delay_seconds
from data.classicrank.constants import CLASSICRANK_DEFAULT_WORLD
from data.classicrank.models import ClassicRankDailyHistoryRecord
from data.classicrank.queries import (
    get_classicrank_daily_history_for_day,
    get_daily_levelup_post_server_ids,
    get_latest_prior_classicrank_history,
)
from data.classicrank.validators import normalize_classicrank_world
from data.client import is_client_initialized
from data.daily_levelup.models import ServerDailyLevelupConfig
from data.daily_levelup.queries import get_active_daily_levelup_configs
from data.user_characters.models import UserCharacter
from data.user_characters.queries import get_all_user_characters
from services.classicrank.client import ClassicRankClient
from services.classicrank.daily_levelups import (
    DailyHistoryCaptureResult,
    DailyLevelupPostResult,
    DailyLevelupPostStatus,
    capture_daily_character_history,
    collect_registered_character_entries,
    post_guild_daily_levelups,
)
from services.classicrank.errors import ClassicRankErrorCode
from services.common import resolve_now

logger = logging.getLogger(__name__)

# Catch up after a restart only during the first UTC hour so daytime restarts never post stale resets.
DAILY_LEVELUP_GRACE_WINDOW: Final[timedelta] = timedelta(hours=1)
DAILY_LEVELUP_RETRY_BACKOFF_SECONDS: Final[float] = 600.0

_TRANSIENT_CLASSICRANK_ERROR_CODES: Final[frozenset[ClassicRankErrorCode]] = frozenset(
    {
        ClassicRankErrorCode.RATE_LIMITED,
        ClassicRankErrorCode.UPSTREAM_UNAVAILABLE,
        ClassicRankErrorCode.INVALID_RESPONSE,
    }
)


class DailyLevelupPassStatus(StrEnum):
    """Outcome of a single scheduled daily level-up wake."""

    COMPLETED = "completed"
    SKIPPED_OUTSIDE_GRACE_WINDOW = "skipped_outside_grace_window"
    SKIPPED_DB_UNAVAILABLE = "skipped_db_unavailable"
    SKIPPED_BOT_NOT_READY = "skipped_bot_not_ready"
    RETRY_TRANSIENT_FAILURE = "retry_transient_failure"
    FAILED_ERROR = "failed_error"


@dataclass(frozen=True, slots=True)
class DailyLevelupPassResult:
    """Structured summary produced by one `run_daily_levelup_pass` execution."""

    utc_day: date
    curr_time: datetime
    status: DailyLevelupPassStatus
    capture_result: DailyHistoryCaptureResult | None = None
    post_results: tuple[DailyLevelupPostResult, ...] = ()
    skipped_unavailable_guild_ids: tuple[int, ...] = ()
    error: Exception | None = None
    finished_at: datetime | None = None


def _resolve_loop_now(*, now_fn: Callable[[], datetime] | None) -> datetime:
    if now_fn is None:
        return resolve_now()
    return resolve_now(curr_time=now_fn())


async def _sleep_with(*, delay: float, sleep_fn: Callable[[float], Awaitable[None]] | None) -> None:
    if sleep_fn is None:
        await asyncio.sleep(delay)
    else:
        await sleep_fn(delay)


def _validate_positive_float(*, value: float, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be a positive finite number")
    return float(value)


def _validate_grace_window(*, grace_window: timedelta) -> timedelta:
    if not isinstance(grace_window, timedelta) or grace_window <= timedelta(0):
        raise ValueError("grace_window must be a positive timedelta")
    if grace_window > timedelta(days=1):
        raise ValueError("grace_window must not exceed 24 hours")
    return grace_window


def _get_utc_day_start(*, curr_time: datetime) -> datetime:
    utc_time = resolve_now(curr_time=curr_time)
    return datetime(utc_time.year, utc_time.month, utc_time.day, tzinfo=UTC)


def is_within_daily_levelup_grace_window(
    *,
    curr_time: datetime,
    grace_window: timedelta = DAILY_LEVELUP_GRACE_WINDOW,
) -> bool:
    """Returns True when `curr_time` falls within `[00:00:00 UTC, grace_window)` of its UTC date."""
    validated_window = _validate_grace_window(grace_window=grace_window)
    utc_time = resolve_now(curr_time=curr_time)
    day_start = _get_utc_day_start(curr_time=utc_time)
    return day_start <= utc_time < (day_start + validated_window)


def _will_retry_fit_in_grace_window(
    *,
    curr_time: datetime,
    grace_end: datetime,
    retry_backoff_seconds: float,
) -> bool:
    utc_time = resolve_now(curr_time=curr_time)
    return (utc_time + timedelta(seconds=retry_backoff_seconds)) < grace_end


def compute_daily_levelup_sleep_seconds(
    *,
    started_at: datetime,
    finished_at: datetime,
    should_retry: bool,
    retry_backoff_seconds: float = DAILY_LEVELUP_RETRY_BACKOFF_SECONDS,
    grace_window: timedelta = DAILY_LEVELUP_GRACE_WINDOW,
) -> float:
    """Computes sleep duration until either the next grace-window retry or next UTC 00:00:01."""
    validated_backoff = _validate_positive_float(value=retry_backoff_seconds, name="retry_backoff_seconds")
    validated_window = _validate_grace_window(grace_window=grace_window)
    started_utc = resolve_now(curr_time=started_at)
    finished_utc = resolve_now(curr_time=finished_at)

    next_utc_day_delay = get_next_utc_day_delay_seconds(
        started_at=started_utc,
        finished_at=finished_utc,
    )
    if not should_retry:
        return next_utc_day_delay

    grace_end = _get_utc_day_start(curr_time=started_utc) + validated_window
    if _will_retry_fit_in_grace_window(
        curr_time=finished_utc,
        grace_end=grace_end,
        retry_backoff_seconds=validated_backoff,
    ):
        return min(validated_backoff, next_utc_day_delay)
    return next_utc_day_delay


def _is_transient_capture_failure(*, result: DailyHistoryCaptureResult) -> bool:
    """Returns True when `capture_daily_character_history` failed transiently and should retry."""
    if result.is_complete:
        return False
    if result.error is not None:
        return result.error.code in _TRANSIENT_CLASSICRANK_ERROR_CODES
    return bool(result.failed_names)


def _is_retryable_post_result(*, result: DailyLevelupPostResult) -> bool:
    """Returns True when a guild delivery failed transiently before any page was sent."""
    # Never retry if at least one page already went out (would duplicate page 1) or on config/permission skips.
    if result.messages_sent != 0:
        return False
    if result.status is DailyLevelupPostStatus.FAILED_ERROR:
        return True
    if result.status is not DailyLevelupPostStatus.FAILED_SEND:
        return False
    if isinstance(result.error, discord.Forbidden):
        return False
    if isinstance(result.error, discord.HTTPException):
        status = getattr(result.error, "status", None)
        if isinstance(status, int) and status < 500 and status != 429:
            return False
    return True


async def _deliver_pending_guild_posts(
    *,
    bot: discord.Client,
    pending_configs: Sequence[ServerDailyLevelupConfig],
    utc_day: date,
    curr_time: datetime,
    world: str,
    registered_rows: Sequence[UserCharacter],
    char_keys: Sequence[str],
    today_history: Mapping[str, ClassicRankDailyHistoryRecord],
) -> tuple[tuple[DailyLevelupPostResult, ...], tuple[int, ...]]:
    """Pre-fetches shared prior-day history once, then posts level-up announcements per available guild."""
    deliverable: list[tuple[discord.Guild, ServerDailyLevelupConfig]] = []
    unavailable_guild_ids: list[int] = []
    for cfg in pending_configs:
        guild = bot.get_guild(cfg.server_id)
        if guild is None:
            unavailable_guild_ids.append(cfg.server_id)
            continue
        deliverable.append((guild, cfg))

    if unavailable_guild_ids:
        logger.debug(
            "Skipping daily level-up delivery for unavailable guild(s) on %s: %s",
            utc_day.isoformat(),
            ", ".join(str(guild_id) for guild_id in unavailable_guild_ids),
        )

    if not deliverable:
        return (), tuple(unavailable_guild_ids)

    # Batch-read prior snapshots once across all deliverable servers instead of repeating the query per guild.
    present_today_keys = [key for key in char_keys if key in today_history]
    prior_history = (
        await get_latest_prior_classicrank_history(
            normalized_names=present_today_keys,
            before_day=utc_day,
            world=world,
        )
        if present_today_keys
        else {}
    )

    results: list[DailyLevelupPostResult] = []
    for guild, cfg in deliverable:
        try:
            post_result = await post_guild_daily_levelups(
                guild=guild,
                config=cfg,
                utc_day=utc_day,
                curr_time=curr_time,
                world=world,
                registered_rows=registered_rows,
                today_history=today_history,
                prior_history=prior_history,
            )
        except asyncio.CancelledError:
            raise
        except Exception as err:
            logger.exception("Unhandled error delivering daily level-ups for server %s", cfg.server_id)
            post_result = DailyLevelupPostResult(
                server_id=cfg.server_id,
                utc_day=utc_day,
                status=DailyLevelupPostStatus.FAILED_ERROR,
                error=err,
            )
        results.append(post_result)

    return tuple(results), tuple(unavailable_guild_ids)


async def _capture_and_resolve_today_history(
    *,
    utc_time: datetime,
    utc_day: date,
    world: str,
    client: ClassicRankClient | None,
    char_keys: Sequence[str],
    missing_capture_names: Sequence[str],
    today_history: Mapping[str, ClassicRankDailyHistoryRecord],
    grace_end: datetime,
    retry_backoff_seconds: float,
    finish_time_fn: Callable[[], datetime],
) -> tuple[
    Mapping[str, ClassicRankDailyHistoryRecord],
    DailyHistoryCaptureResult,
    DailyLevelupPassStatus | None,
    datetime | None,
]:
    """Captures missing ClassicRank rows and returns `(today_history, capture_result, abort_status, finished_at)`."""
    capture_result = await capture_daily_character_history(
        curr_time=utc_time,
        utc_day=utc_day,
        world=world,
        client=client,
        character_names=missing_capture_names,
    )
    resolved_history = today_history
    if capture_result.persisted_count > 0 and char_keys:
        resolved_history = await get_classicrank_daily_history_for_day(
            normalized_names=char_keys,
            utc_day=utc_day,
            world=world,
        )

    if capture_result.is_complete:
        return resolved_history, capture_result, None, None

    if not _is_transient_capture_failure(result=capture_result):
        return resolved_history, capture_result, DailyLevelupPassStatus.FAILED_ERROR, finish_time_fn()

    # Evaluate the retry deadline against the post-capture clock so pass and loop agree at grace-end boundaries.
    finished_at = finish_time_fn()
    if _will_retry_fit_in_grace_window(
        curr_time=finished_at,
        grace_end=grace_end,
        retry_backoff_seconds=retry_backoff_seconds,
    ):
        # Defer guild posts while a grace-window retry can still recover complete snapshot data.
        return resolved_history, capture_result, DailyLevelupPassStatus.RETRY_TRANSIENT_FAILURE, finished_at

    if not resolved_history:
        # With zero snapshots on the final attempt, skip posting so tomorrow picks up the multi-day diff.
        return resolved_history, capture_result, DailyLevelupPassStatus.FAILED_ERROR, finished_at

    return resolved_history, capture_result, None, finished_at


async def run_daily_levelup_pass(
    *,
    bot: discord.Client,
    connect_db: bool = True,
    curr_time: datetime | None = None,
    world: str = CLASSICRANK_DEFAULT_WORLD,
    client: ClassicRankClient | None = None,
    grace_window: timedelta = DAILY_LEVELUP_GRACE_WINDOW,
    retry_backoff_seconds: float = DAILY_LEVELUP_RETRY_BACKOFF_SECONDS,
    last_completed_capture_day: date | None = None,
    now_fn: Callable[[], datetime] | None = None,
) -> DailyLevelupPassResult:
    """Runs one grace-window daily history capture and pending per-server announcement delivery pass."""
    validated_window = _validate_grace_window(grace_window=grace_window)
    validated_backoff = _validate_positive_float(value=retry_backoff_seconds, name="retry_backoff_seconds")
    normalized_world = normalize_classicrank_world(world=world)

    utc_time = resolve_now(curr_time=curr_time) if curr_time is not None else _resolve_loop_now(now_fn=now_fn)
    utc_day = utc_time.date()
    grace_end = _get_utc_day_start(curr_time=utc_time) + validated_window

    def _resolve_pass_finish_time() -> datetime:
        if now_fn is not None:
            return _resolve_loop_now(now_fn=now_fn)
        if curr_time is not None:
            return utc_time
        return resolve_now()

    if utc_time >= grace_end:
        return DailyLevelupPassResult(
            utc_day=utc_day,
            curr_time=utc_time,
            status=DailyLevelupPassStatus.SKIPPED_OUTSIDE_GRACE_WINDOW,
            finished_at=utc_time,
        )

    if not (connect_db and is_client_initialized()):
        return DailyLevelupPassResult(
            utc_day=utc_day,
            curr_time=utc_time,
            status=DailyLevelupPassStatus.SKIPPED_DB_UNAVAILABLE,
            finished_at=utc_time,
        )

    is_ready_fn = getattr(bot, "is_ready", None)
    if callable(is_ready_fn) and is_ready_fn() is False:
        return DailyLevelupPassResult(
            utc_day=utc_day,
            curr_time=utc_time,
            status=DailyLevelupPassStatus.SKIPPED_BOT_NOT_READY,
            finished_at=utc_time,
        )

    try:
        # Phase 1: Inspect today's existing snapshots and pending servers to make restarts idempotent.
        active_configs = await get_active_daily_levelup_configs()
        posted_server_ids = await get_daily_levelup_post_server_ids(utc_day=utc_day)
        pending_configs = [cfg for cfg in active_configs if cfg.server_id not in posted_server_ids]

        registered_rows = await get_all_user_characters()
        char_entries = collect_registered_character_entries(rows=registered_rows)
        char_keys = [char_key for _, char_key in char_entries]
        today_history: Mapping[str, ClassicRankDailyHistoryRecord] = (
            await get_classicrank_daily_history_for_day(
                normalized_names=char_keys,
                utc_day=utc_day,
                world=normalized_world,
            )
            if char_keys
            else {}
        )
        # Only request ClassicRank snapshots for characters that do not already have a row for today.
        missing_capture_names = [name for name, key in char_entries if key not in today_history]
        already_captured_today = last_completed_capture_day == utc_day
        needs_capture = bool(missing_capture_names) and not already_captured_today

        if not needs_capture and not pending_configs:
            return DailyLevelupPassResult(
                utc_day=utc_day,
                curr_time=utc_time,
                status=DailyLevelupPassStatus.COMPLETED,
                finished_at=_resolve_pass_finish_time(),
            )

        # Phase 2: Capture missing live ClassicRank snapshots before evaluating any guild's level-ups.
        capture_result: DailyHistoryCaptureResult | None = None
        if needs_capture:
            today_history, capture_result, abort_status, capture_finished_at = await _capture_and_resolve_today_history(
                utc_time=utc_time,
                utc_day=utc_day,
                world=normalized_world,
                client=client,
                char_keys=char_keys,
                missing_capture_names=missing_capture_names,
                today_history=today_history,
                grace_end=grace_end,
                retry_backoff_seconds=validated_backoff,
                finish_time_fn=_resolve_pass_finish_time,
            )
            if abort_status is not None:
                return DailyLevelupPassResult(
                    utc_day=utc_day,
                    curr_time=utc_time,
                    status=abort_status,
                    capture_result=capture_result,
                    error=capture_result.error,
                    finished_at=capture_finished_at,
                )

        # Phase 3: Compute and deliver daily level-ups for each active server not yet recorded for today.
        post_results: tuple[DailyLevelupPostResult, ...] = ()
        skipped_unavailable_guild_ids: tuple[int, ...] = ()
        if pending_configs:
            post_results, skipped_unavailable_guild_ids = await _deliver_pending_guild_posts(
                bot=bot,
                pending_configs=pending_configs,
                utc_day=utc_day,
                curr_time=utc_time,
                world=normalized_world,
                registered_rows=registered_rows,
                char_keys=char_keys,
                today_history=today_history,
            )

        finished_at = _resolve_pass_finish_time()
        should_retry_delivery = any(
            _is_retryable_post_result(result=result) for result in post_results
        ) and _will_retry_fit_in_grace_window(
            curr_time=finished_at,
            grace_end=grace_end,
            retry_backoff_seconds=validated_backoff,
        )
        pass_status = (
            DailyLevelupPassStatus.RETRY_TRANSIENT_FAILURE
            if should_retry_delivery
            else DailyLevelupPassStatus.COMPLETED
        )

        return DailyLevelupPassResult(
            utc_day=utc_day,
            curr_time=utc_time,
            status=pass_status,
            capture_result=capture_result,
            post_results=post_results,
            skipped_unavailable_guild_ids=skipped_unavailable_guild_ids,
            finished_at=finished_at,
        )
    except asyncio.CancelledError:
        raise
    except Exception as err:
        logger.exception("Unexpected error during daily level-up scheduler pass for %s", utc_day.isoformat())
        finished_at = _resolve_pass_finish_time()
        status = (
            DailyLevelupPassStatus.RETRY_TRANSIENT_FAILURE
            if _will_retry_fit_in_grace_window(
                curr_time=finished_at,
                grace_end=grace_end,
                retry_backoff_seconds=validated_backoff,
            )
            else DailyLevelupPassStatus.FAILED_ERROR
        )
        return DailyLevelupPassResult(
            utc_day=utc_day,
            curr_time=utc_time,
            status=status,
            error=err,
            finished_at=finished_at,
        )


async def run_daily_levelup_loop(
    *,
    bot: discord.Client,
    connect_db: bool = True,
    world: str = CLASSICRANK_DEFAULT_WORLD,
    client: ClassicRankClient | None = None,
    grace_window: timedelta = DAILY_LEVELUP_GRACE_WINDOW,
    retry_backoff_seconds: float = DAILY_LEVELUP_RETRY_BACKOFF_SECONDS,
    now_fn: Callable[[], datetime] | None = None,
    sleep_fn: Callable[[float], Awaitable[None]] | None = None,
) -> None:
    """Runs daily ClassicRank history capture and level-up posts at 00:00 UTC with startup grace catch-up."""
    validated_window = _validate_grace_window(grace_window=grace_window)
    validated_backoff = _validate_positive_float(value=retry_backoff_seconds, name="retry_backoff_seconds")
    normalized_world = normalize_classicrank_world(world=world)
    last_completed_capture_day: date | None = None
    clock: Callable[[], datetime] = now_fn if now_fn is not None else resolve_now

    while not bot.is_closed():
        # Wait until Discord's guild and member cache is ready before reading member roles/channels.
        wait_until_ready = getattr(bot, "wait_until_ready", None)
        if callable(wait_until_ready):
            ready_awaitable = wait_until_ready()
            if inspect.isawaitable(ready_awaitable):
                await ready_awaitable
        if bot.is_closed():
            break

        started_at = _resolve_loop_now(now_fn=clock)
        pass_result = await run_daily_levelup_pass(
            bot=bot,
            connect_db=connect_db,
            curr_time=started_at,
            world=normalized_world,
            client=client,
            grace_window=validated_window,
            retry_backoff_seconds=validated_backoff,
            last_completed_capture_day=last_completed_capture_day,
            now_fn=clock,
        )
        if pass_result.capture_result is not None and pass_result.capture_result.is_complete:
            last_completed_capture_day = pass_result.utc_day
        if bot.is_closed():
            break

        finished_at = (
            pass_result.finished_at if pass_result.finished_at is not None else _resolve_loop_now(now_fn=clock)
        )
        should_retry = pass_result.status in (
            DailyLevelupPassStatus.RETRY_TRANSIENT_FAILURE,
            DailyLevelupPassStatus.SKIPPED_BOT_NOT_READY,
        ) or (connect_db and pass_result.status is DailyLevelupPassStatus.SKIPPED_DB_UNAVAILABLE)
        delay = compute_daily_levelup_sleep_seconds(
            started_at=started_at,
            finished_at=finished_at,
            should_retry=should_retry,
            retry_backoff_seconds=validated_backoff,
            grace_window=validated_window,
        )
        await _sleep_with(delay=delay, sleep_fn=sleep_fn)
