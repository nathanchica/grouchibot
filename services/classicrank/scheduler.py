import asyncio
import inspect
import logging
import math
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Final

import discord

from core.maintenance import get_next_utc_day_delay_seconds
from data.classicrank.constants import CLASSICRANK_DEFAULT_WORLD
from data.classicrank.models import ClassicRankDailyHistoryRecord
from data.classicrank.mutations import create_daily_levelup_post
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
from services.classicrank.daily_levelup_types import (
    DailyHistoryCaptureResult,
    DailyLevelupPostResult,
    DailyLevelupPostStatus,
)
from services.classicrank.daily_levelup_types import (
    DailyLevelupPassResult as DailyLevelupPassResult,
)
from services.classicrank.daily_levelup_types import (
    DailyLevelupPassStatus as DailyLevelupPassStatus,
)
from services.classicrank.daily_levelup_types import (
    UnrecordedDailyLevelupPost as UnrecordedDailyLevelupPost,
)
from services.classicrank.daily_levelups import (
    capture_daily_character_history,
    collect_registered_character_entries,
    post_guild_daily_levelups,
)
from services.common import resolve_now
from utils.discord import GuildLookupStatus, resolve_cached_guild

logger = logging.getLogger(__name__)

# Catch up after a restart only during the first UTC hour so daytime restarts never post stale resets.
DAILY_LEVELUP_GRACE_WINDOW: Final[timedelta] = timedelta(hours=1)
DAILY_LEVELUP_RETRY_BACKOFF_SECONDS: Final[float] = 600.0


@dataclass(frozen=True, slots=True)
class _PendingGuildTarget:
    """Cached Discord guild paired with its active daily level-up configuration."""

    guild: discord.Guild
    config: ServerDailyLevelupConfig


@dataclass(frozen=True, slots=True)
class _PendingGuildPartition:
    """Pending guild configurations partitioned by bot cache availability."""

    deliverable: tuple[_PendingGuildTarget, ...] = ()
    missing_guild_ids: tuple[int, ...] = ()
    unavailable_guild_ids: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class _GuildDeliveryBatchResult:
    """Outcome of delivering daily level-up posts across all pending active guilds."""

    post_results: tuple[DailyLevelupPostResult, ...] = ()
    missing_guild_ids: tuple[int, ...] = ()
    unavailable_guild_ids: tuple[int, ...] = ()

    @property
    def has_retryable_failure(self) -> bool:
        """Returns True when any guild outage or pre-send transient error warrants a grace retry."""
        return bool(self.unavailable_guild_ids) or any(result.is_retryable for result in self.post_results)


@dataclass(frozen=True, slots=True)
class _CapturePhaseResult:
    """Resolved snapshot state and optional early-abort status after daily history capture."""

    today_history: Mapping[str, ClassicRankDailyHistoryRecord]
    capture_result: DailyHistoryCaptureResult
    abort_status: DailyLevelupPassStatus | None = None
    finished_at: datetime | None = None

    @property
    def should_abort(self) -> bool:
        """Returns True when the scheduler pass should stop before guild delivery."""
        return self.abort_status is not None


def _resolve_loop_now(*, now_fn: Callable[[], datetime] | None) -> datetime:
    if now_fn is None or now_fn is resolve_now:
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


async def _reconcile_unrecorded_sent_posts(
    *,
    entries: Sequence[UnrecordedDailyLevelupPost],
) -> list[UnrecordedDailyLevelupPost]:
    """Attempts to persist `daily_levelup_posts` rows for announcements already sent to Discord."""
    remaining: list[UnrecordedDailyLevelupPost] = []
    for entry in entries:
        try:
            await create_daily_levelup_post(
                server_id=entry.server_id,
                utc_day=entry.utc_day,
                levelup_count=entry.levelup_count,
                posted_at=entry.posted_at,
            )
        except Exception as err:
            logger.warning(
                "Failed reconciling unrecorded daily level-up post for server %s on %s (%s)",
                entry.server_id,
                entry.utc_day.isoformat(),
                err,
            )
            remaining.append(entry)
    return remaining


def _partition_pending_guilds(
    *,
    bot: discord.Client,
    pending_configs: Sequence[ServerDailyLevelupConfig],
    utc_day: date,
) -> _PendingGuildPartition:
    """Partitions pending guild configs into cached deliverable targets, missing guilds, and Discord outages."""
    deliverable: list[_PendingGuildTarget] = []
    missing_guild_ids: list[int] = []
    unavailable_guild_ids: list[int] = []

    for cfg in pending_configs:
        lookup = resolve_cached_guild(bot=bot, guild_id=cfg.server_id)
        if lookup.status is GuildLookupStatus.MISSING:
            missing_guild_ids.append(cfg.server_id)
        elif lookup.status is GuildLookupStatus.UNAVAILABLE:
            unavailable_guild_ids.append(cfg.server_id)
        elif lookup.guild is not None:
            deliverable.append(_PendingGuildTarget(guild=lookup.guild, config=cfg))

    if missing_guild_ids:
        logger.debug(
            "Skipping daily level-up delivery for guild(s) not in bot cache on %s: %s",
            utc_day.isoformat(),
            ", ".join(str(guild_id) for guild_id in missing_guild_ids),
        )
    if unavailable_guild_ids:
        logger.warning(
            "Deferring daily level-up delivery for temporarily unavailable guild(s) on %s: %s",
            utc_day.isoformat(),
            ", ".join(str(guild_id) for guild_id in unavailable_guild_ids),
        )

    return _PendingGuildPartition(
        deliverable=tuple(deliverable),
        missing_guild_ids=tuple(missing_guild_ids),
        unavailable_guild_ids=tuple(unavailable_guild_ids),
    )


async def _deliver_single_guild_post(
    *,
    target: _PendingGuildTarget,
    utc_day: date,
    curr_time: datetime,
    world: str,
    registered_rows: Sequence[UserCharacter],
    today_history: Mapping[str, ClassicRankDailyHistoryRecord],
    prior_history: Mapping[str, ClassicRankDailyHistoryRecord],
) -> DailyLevelupPostResult:
    """Delivers one guild's daily level-up announcement while isolating unexpected exceptions."""
    try:
        return await post_guild_daily_levelups(
            guild=target.guild,
            config=target.config,
            utc_day=utc_day,
            curr_time=curr_time,
            world=world,
            registered_rows=registered_rows,
            today_history=today_history,
            prior_history=prior_history,
        )
    except Exception as err:
        logger.exception("Unhandled error delivering daily level-ups for server %s", target.config.server_id)
        return DailyLevelupPostResult(
            server_id=target.config.server_id,
            utc_day=utc_day,
            status=DailyLevelupPostStatus.FAILED_ERROR,
            error=err,
        )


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
) -> _GuildDeliveryBatchResult:
    """Pre-fetches shared prior-day history once, then posts level-up announcements per available guild."""
    partition = _partition_pending_guilds(
        bot=bot,
        pending_configs=pending_configs,
        utc_day=utc_day,
    )
    if not partition.deliverable:
        return _GuildDeliveryBatchResult(
            missing_guild_ids=partition.missing_guild_ids,
            unavailable_guild_ids=partition.unavailable_guild_ids,
        )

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

    results = [
        await _deliver_single_guild_post(
            target=target,
            utc_day=utc_day,
            curr_time=curr_time,
            world=world,
            registered_rows=registered_rows,
            today_history=today_history,
            prior_history=prior_history,
        )
        for target in partition.deliverable
    ]

    return _GuildDeliveryBatchResult(
        post_results=tuple(results),
        missing_guild_ids=partition.missing_guild_ids,
        unavailable_guild_ids=partition.unavailable_guild_ids,
    )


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
) -> _CapturePhaseResult:
    """Captures missing ClassicRank rows and resolves whether delivery can proceed or must abort/retry."""
    capture_result = await capture_daily_character_history(
        curr_time=utc_time,
        utc_day=utc_day,
        world=world,
        client=client,
        character_names=missing_capture_names,
    )
    # Always re-read today's history after a capture attempt because ON CONFLICT DO NOTHING only
    # counts rows newly inserted by this call, so concurrent writers can leave persisted_count at 0.
    resolved_history = (
        await get_classicrank_daily_history_for_day(
            normalized_names=char_keys,
            utc_day=utc_day,
            world=world,
        )
        if char_keys
        else today_history
    )

    if capture_result.is_complete:
        return _CapturePhaseResult(today_history=resolved_history, capture_result=capture_result)

    if not capture_result.is_transient_failure:
        return _CapturePhaseResult(
            today_history=resolved_history,
            capture_result=capture_result,
            abort_status=DailyLevelupPassStatus.FAILED_ERROR,
            finished_at=finish_time_fn(),
        )

    # Evaluate the retry deadline against the post-capture clock so pass and loop agree at grace-end boundaries.
    finished_at = finish_time_fn()
    if _will_retry_fit_in_grace_window(
        curr_time=finished_at,
        grace_end=grace_end,
        retry_backoff_seconds=retry_backoff_seconds,
    ):
        # Defer guild posts while a grace-window retry can still recover complete snapshot data.
        return _CapturePhaseResult(
            today_history=resolved_history,
            capture_result=capture_result,
            abort_status=DailyLevelupPassStatus.RETRY_TRANSIENT_FAILURE,
            finished_at=finished_at,
        )

    if not resolved_history:
        # With zero snapshots on the final attempt, skip posting so tomorrow picks up the multi-day diff.
        return _CapturePhaseResult(
            today_history=resolved_history,
            capture_result=capture_result,
            abort_status=DailyLevelupPassStatus.FAILED_ERROR,
            finished_at=finished_at,
        )

    return _CapturePhaseResult(today_history=resolved_history, capture_result=capture_result)


def _collect_unrecorded_sent_posts(
    *,
    post_results: Sequence[DailyLevelupPostResult],
    existing: Sequence[UnrecordedDailyLevelupPost],
    posted_at: datetime,
) -> tuple[UnrecordedDailyLevelupPost, ...]:
    """Appends sent-but-unrecorded guild deliveries so subsequent passes reconcile DB rows without resending."""
    updated = list(existing)
    # Key by (server_id, utc_day) so entries from different UTC days for the same server can coexist.
    seen_keys = {(item.server_id, item.utc_day) for item in updated}
    for result in post_results:
        key = (result.server_id, result.utc_day)
        if result.needs_record_reconciliation and key not in seen_keys:
            updated.append(
                UnrecordedDailyLevelupPost(
                    server_id=result.server_id,
                    utc_day=result.utc_day,
                    levelup_count=result.levelup_count,
                    posted_at=posted_at,
                )
            )
            seen_keys.add(key)
    return tuple(updated)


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
    unrecorded_sent_posts: Sequence[UnrecordedDailyLevelupPost] = (),
    now_fn: Callable[[], datetime] | None = None,
) -> DailyLevelupPassResult:
    """Runs one grace-window daily history capture and pending per-server announcement delivery pass."""
    validated_window = _validate_grace_window(grace_window=grace_window)
    validated_backoff = _validate_positive_float(value=retry_backoff_seconds, name="retry_backoff_seconds")
    normalized_world = normalize_classicrank_world(world=world)

    utc_time = resolve_now(curr_time=curr_time) if curr_time is not None else _resolve_loop_now(now_fn=now_fn)
    utc_day = utc_time.date()
    grace_end = _get_utc_day_start(curr_time=utc_time) + validated_window
    # Keep older unrecorded entries queued across UTC midnight until their DB rows are persisted.
    remaining_unrecorded: list[UnrecordedDailyLevelupPost] = list(unrecorded_sent_posts)

    def _resolve_pass_finish_time() -> datetime:
        if now_fn is not None:
            return _resolve_loop_now(now_fn=now_fn)
        if curr_time is not None:
            return utc_time
        return resolve_now()

    def _can_retry_at(*, at_time: datetime) -> bool:
        return _will_retry_fit_in_grace_window(
            curr_time=at_time,
            grace_end=grace_end,
            retry_backoff_seconds=validated_backoff,
        )

    def _build_result(
        *,
        status: DailyLevelupPassStatus,
        capture_result: DailyHistoryCaptureResult | None = None,
        post_results: tuple[DailyLevelupPostResult, ...] = (),
        missing_guild_ids: tuple[int, ...] = (),
        unavailable_guild_ids: tuple[int, ...] = (),
        error: Exception | None = None,
        finished_at: datetime | None = None,
        unrecorded: Sequence[UnrecordedDailyLevelupPost] = (),
    ) -> DailyLevelupPassResult:
        return DailyLevelupPassResult(
            utc_day=utc_day,
            started_at=utc_time,
            status=status,
            capture_result=capture_result,
            post_results=post_results,
            missing_guild_ids=missing_guild_ids,
            unavailable_guild_ids=unavailable_guild_ids,
            error=error,
            finished_at=finished_at,
            unrecorded_sent_posts=tuple(unrecorded),
        )

    if utc_time >= grace_end:
        return _build_result(
            status=DailyLevelupPassStatus.SKIPPED_OUTSIDE_GRACE_WINDOW,
            finished_at=utc_time,
            unrecorded=remaining_unrecorded,
        )

    if not (connect_db and is_client_initialized()):
        return _build_result(
            status=DailyLevelupPassStatus.SKIPPED_DB_UNAVAILABLE,
            finished_at=utc_time,
            unrecorded=remaining_unrecorded,
        )

    is_ready_fn = getattr(bot, "is_ready", None)
    if callable(is_ready_fn) and is_ready_fn() is False:
        return _build_result(
            status=DailyLevelupPassStatus.SKIPPED_BOT_NOT_READY,
            finished_at=utc_time,
            unrecorded=remaining_unrecorded,
        )

    try:
        # Reconcile any previously sent-but-unrecorded deliveries before reading posted_server_ids
        # so recovered servers are treated as completed and never re-sent to Discord.
        if remaining_unrecorded:
            remaining_unrecorded = await _reconcile_unrecorded_sent_posts(entries=remaining_unrecorded)
        # Only today's unrecorded deliveries block re-sending today; older entries stay queued
        # for DB reconciliation without blocking today's run for that server.
        today_unrecorded_server_ids = {item.server_id for item in remaining_unrecorded if item.utc_day == utc_day}

        # Phase 1: Inspect today's existing snapshots and pending servers to make restarts idempotent.
        active_configs = await get_active_daily_levelup_configs()
        posted_server_ids = await get_daily_levelup_post_server_ids(utc_day=utc_day)
        pending_configs = [
            cfg
            for cfg in active_configs
            if cfg.server_id not in posted_server_ids and cfg.server_id not in today_unrecorded_server_ids
        ]

        registered_rows = await get_all_user_characters()
        char_entries = collect_registered_character_entries(rows=registered_rows)
        char_keys = [entry.normalized_key for entry in char_entries]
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
        missing_capture_names = [entry.name for entry in char_entries if entry.normalized_key not in today_history]
        already_captured_today = last_completed_capture_day == utc_day
        needs_capture = bool(missing_capture_names) and not already_captured_today

        if not needs_capture and not pending_configs:
            finished_at = _resolve_pass_finish_time()
            should_retry_reconcile = bool(remaining_unrecorded) and _can_retry_at(at_time=finished_at)
            return _build_result(
                status=(
                    DailyLevelupPassStatus.RETRY_TRANSIENT_FAILURE
                    if should_retry_reconcile
                    else DailyLevelupPassStatus.COMPLETED
                ),
                finished_at=finished_at,
                unrecorded=remaining_unrecorded,
            )

        # Phase 2: Capture missing live ClassicRank snapshots before evaluating any guild's level-ups.
        capture_result: DailyHistoryCaptureResult | None = None
        if needs_capture:
            capture_phase = await _capture_and_resolve_today_history(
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
            today_history = capture_phase.today_history
            capture_result = capture_phase.capture_result
            if capture_phase.abort_status is not None:
                return _build_result(
                    status=capture_phase.abort_status,
                    capture_result=capture_result,
                    error=capture_result.error,
                    finished_at=capture_phase.finished_at,
                    unrecorded=remaining_unrecorded,
                )

        # Phase 3: Compute and deliver daily level-ups for each active server not yet recorded for today.
        delivery = (
            await _deliver_pending_guild_posts(
                bot=bot,
                pending_configs=pending_configs,
                utc_day=utc_day,
                curr_time=utc_time,
                world=normalized_world,
                registered_rows=registered_rows,
                char_keys=char_keys,
                today_history=today_history,
            )
            if pending_configs
            else _GuildDeliveryBatchResult()
        )

        # Track servers where all pages were sent to Discord but the completion DB write failed
        # so subsequent grace-window passes reconcile the DB row without re-sending announcements.
        next_unrecorded = _collect_unrecorded_sent_posts(
            post_results=delivery.post_results,
            existing=remaining_unrecorded,
            posted_at=utc_time,
        )

        finished_at = _resolve_pass_finish_time()
        has_retryable_delivery_issue = delivery.has_retryable_failure or bool(next_unrecorded)
        should_retry_delivery = has_retryable_delivery_issue and _can_retry_at(at_time=finished_at)
        pass_status = (
            DailyLevelupPassStatus.RETRY_TRANSIENT_FAILURE
            if should_retry_delivery
            else DailyLevelupPassStatus.COMPLETED
        )

        return _build_result(
            status=pass_status,
            capture_result=capture_result,
            post_results=delivery.post_results,
            missing_guild_ids=delivery.missing_guild_ids,
            unavailable_guild_ids=delivery.unavailable_guild_ids,
            finished_at=finished_at,
            unrecorded=next_unrecorded,
        )
    except Exception as err:
        logger.exception("Unexpected error during daily level-up scheduler pass for %s", utc_day.isoformat())
        finished_at = _resolve_pass_finish_time()
        status = (
            DailyLevelupPassStatus.RETRY_TRANSIENT_FAILURE
            if _can_retry_at(at_time=finished_at)
            else DailyLevelupPassStatus.FAILED_ERROR
        )
        return _build_result(
            status=status,
            error=err,
            finished_at=finished_at,
            unrecorded=remaining_unrecorded,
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
    unrecorded_sent_posts: tuple[UnrecordedDailyLevelupPost, ...] = ()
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
            unrecorded_sent_posts=unrecorded_sent_posts,
            now_fn=clock,
        )
        unrecorded_sent_posts = pass_result.unrecorded_sent_posts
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
