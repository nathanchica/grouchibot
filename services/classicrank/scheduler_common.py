import asyncio
import inspect
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Final

import discord

from data.common.validators import validate_positive_float
from services.common import resolve_now
from utils.discord import GuildLookupStatus, resolve_cached_guild

logger = logging.getLogger(__name__)

# Catch up after a restart only during the first UTC hour so daytime restarts never post stale resets.
DAILY_UTC_GRACE_WINDOW: Final[timedelta] = timedelta(hours=1)
DAILY_UTC_RETRY_BACKOFF_SECONDS: Final[float] = 600.0


@dataclass(frozen=True, slots=True)
class PendingGuildTarget[ConfigT]:
    """Cached Discord guild paired with its active per-server scheduler configuration."""

    guild: discord.Guild
    config: ConfigT


@dataclass(frozen=True, slots=True)
class PendingGuildPartition[ConfigT]:
    """Pending guild configurations partitioned by Discord bot cache availability."""

    deliverable: tuple[PendingGuildTarget[ConfigT], ...] = ()
    missing_guild_ids: tuple[int, ...] = ()
    unavailable_guild_ids: tuple[int, ...] = ()
    unavailable_configs: tuple[ConfigT, ...] = ()


def validate_grace_window(*, grace_window: timedelta) -> timedelta:
    """Validates that `grace_window` is strictly positive and at most 24 hours."""
    if grace_window <= timedelta(0):
        raise ValueError("grace_window must be a positive timedelta")
    if grace_window > timedelta(days=1):
        raise ValueError("grace_window must not exceed 24 hours")
    return grace_window


def get_utc_day_start(*, curr_time: datetime) -> datetime:
    """Returns 00:00:00 UTC on the UTC calendar date of `curr_time`."""
    utc_time = resolve_now(curr_time=curr_time)
    return datetime(utc_time.year, utc_time.month, utc_time.day, tzinfo=UTC)


def get_next_utc_day_delay_seconds(*, started_at: datetime, finished_at: datetime) -> float:
    """Returns seconds to sleep until 00:00:01 UTC of the UTC day following `started_at`."""
    started_utc = resolve_now(curr_time=started_at)
    finished_utc = resolve_now(curr_time=finished_at)
    next_utc_day = get_utc_day_start(curr_time=started_utc) + timedelta(days=1)
    return max(1.0, (next_utc_day - finished_utc).total_seconds() + 1.0)


def resolve_loop_now(*, now_fn: Callable[[], datetime] | None) -> datetime:
    """Returns the current UTC timestamp using `now_fn` when provided."""
    if now_fn is None or now_fn is resolve_now:
        return resolve_now()
    return resolve_now(curr_time=now_fn())


async def sleep_with(*, delay: float, sleep_fn: Callable[[float], Awaitable[None]] | None) -> None:
    """Sleeps for `delay` seconds using `sleep_fn` when injected, otherwise `asyncio.sleep`."""
    if sleep_fn is None:
        await asyncio.sleep(delay)
    else:
        await sleep_fn(delay)


async def wait_for_bot_ready(*, bot: discord.Client) -> None:
    """Awaits `bot.wait_until_ready()` when available and awaitable."""
    wait_until_ready = getattr(bot, "wait_until_ready", None)
    if callable(wait_until_ready):
        ready_awaitable = wait_until_ready()
        if inspect.isawaitable(ready_awaitable):
            await ready_awaitable


def is_within_utc_grace_window(
    *,
    curr_time: datetime,
    grace_window: timedelta = DAILY_UTC_GRACE_WINDOW,
) -> bool:
    """Returns True when `curr_time` falls within `[00:00:00 UTC, grace_window)` of its UTC date."""
    validated_window = validate_grace_window(grace_window=grace_window)
    utc_time = resolve_now(curr_time=curr_time)
    day_start = get_utc_day_start(curr_time=utc_time)
    return day_start <= utc_time < (day_start + validated_window)


def will_retry_fit_in_grace_window(
    *,
    curr_time: datetime,
    grace_end: datetime,
    retry_backoff_seconds: float,
) -> bool:
    """Returns True when sleeping `retry_backoff_seconds` from `curr_time` finishes before `grace_end`."""
    validated_backoff = validate_positive_float(value=retry_backoff_seconds, name="retry_backoff_seconds")
    utc_time = resolve_now(curr_time=curr_time)
    grace_end_utc = resolve_now(curr_time=grace_end)
    return (utc_time + timedelta(seconds=validated_backoff)) < grace_end_utc


def compute_utc_grace_sleep_seconds(
    *,
    started_at: datetime,
    finished_at: datetime,
    should_retry: bool,
    retry_backoff_seconds: float = DAILY_UTC_RETRY_BACKOFF_SECONDS,
    grace_window: timedelta = DAILY_UTC_GRACE_WINDOW,
) -> float:
    """Computes sleep duration until either the next grace-window retry or next UTC 00:00:01."""
    validated_backoff = validate_positive_float(value=retry_backoff_seconds, name="retry_backoff_seconds")
    validated_window = validate_grace_window(grace_window=grace_window)
    started_utc = resolve_now(curr_time=started_at)
    finished_utc = resolve_now(curr_time=finished_at)

    next_utc_day_delay = get_next_utc_day_delay_seconds(
        started_at=started_utc,
        finished_at=finished_utc,
    )
    if not should_retry:
        return next_utc_day_delay

    grace_end = get_utc_day_start(curr_time=started_utc) + validated_window
    if will_retry_fit_in_grace_window(
        curr_time=finished_utc,
        grace_end=grace_end,
        retry_backoff_seconds=validated_backoff,
    ):
        return min(validated_backoff, next_utc_day_delay)
    return next_utc_day_delay


def partition_pending_guilds[ConfigT](
    *,
    bot: discord.Client,
    pending_configs: Sequence[ConfigT],
    utc_day: date,
    feature_label: str,
    get_server_id: Callable[[ConfigT], int],
) -> PendingGuildPartition[ConfigT]:
    """Partitions pending guild configs into cached deliverable targets, missing guilds, and Discord outages."""
    deliverable: list[PendingGuildTarget[ConfigT]] = []
    missing_guild_ids: list[int] = []
    unavailable_guild_ids: list[int] = []
    unavailable_configs: list[ConfigT] = []

    for cfg in pending_configs:
        server_id = get_server_id(cfg)
        lookup = resolve_cached_guild(bot=bot, guild_id=server_id)
        if lookup.status is GuildLookupStatus.MISSING:
            missing_guild_ids.append(server_id)
        elif lookup.status is GuildLookupStatus.UNAVAILABLE:
            unavailable_guild_ids.append(server_id)
            unavailable_configs.append(cfg)
        elif lookup.guild is not None:
            deliverable.append(PendingGuildTarget(guild=lookup.guild, config=cfg))

    if missing_guild_ids:
        logger.debug(
            "Skipping %s delivery for guild(s) not in bot cache on %s: %s",
            feature_label,
            utc_day.isoformat(),
            ", ".join(str(guild_id) for guild_id in missing_guild_ids),
        )
    if unavailable_guild_ids:
        logger.warning(
            "Deferring %s delivery for temporarily unavailable guild(s) on %s: %s",
            feature_label,
            utc_day.isoformat(),
            ", ".join(str(guild_id) for guild_id in unavailable_guild_ids),
        )

    return PendingGuildPartition(
        deliverable=tuple(deliverable),
        missing_guild_ids=tuple(missing_guild_ids),
        unavailable_guild_ids=tuple(unavailable_guild_ids),
        unavailable_configs=tuple(unavailable_configs),
    )
