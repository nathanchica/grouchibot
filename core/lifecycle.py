"""Startup and shutdown sequencing for `GrouchiBot`.

`run_startup` is invoked from `GrouchiBot.setup_hook` and `run_shutdown` from `GrouchiBot.close`.
Ordering is intentional and must be preserved:

* Startup: alert webhook validation -> database init + cache preload -> cog loading -> error alerting -> metrics.
* Shutdown: background tasks -> metrics collector -> error alert handler -> ClassicRank warmups
  -> ClassicRank client -> database client -> in-memory caches. Every step runs even if an earlier one raises.
"""

import asyncio
import logging
import os
from contextlib import AsyncExitStack
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from data.client import (
    close_client,
    init_client,
    is_configured_database_url,
    ping_database,
)
from data.guild_applications.cache.config import load_guild_applications_config_cache
from data.guild_applications.cache.lifecycle import (
    clear_guild_applications_caches,
    load_guild_applications_indexes,
)
from data.metrics.mutations import flush_usage_metrics
from data.rotation_v2.cache import (
    clear_rotation_channel_cache,
    load_rotation_channel_cache,
)
from data.server_config.cache import clear_server_config_cache, load_server_config_cache
from data.timeout.cache import (
    clear_user_timeout_cache,
    load_user_timeout_cache,
)
from services.classicrank.client import close_classicrank_client
from services.classicrank.warmup import aclose_classicrank_warmups
from services.rotation_v2.sticky import clear_sticky_board_store
from utils.alerting import DiscordErrorAlertHandler, require_alert_webhook_url
from utils.metrics import MetricsCollector, SnapshotFn, get_metrics_collector, set_metrics_collector

if TYPE_CHECKING:
    from core.bot import GrouchiBot

logger = logging.getLogger("grouchibot")

_COGS_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "cogs")


def _utc_now() -> datetime:
    return datetime.now(UTC)


async def init_database() -> None:
    """Validates `DATABASE_URL`, connects, and preloads authoritative caches concurrently."""
    if not is_configured_database_url():
        raise ValueError(
            "DATABASE_URL is missing or not set in .env! "
            "Please add your PostgreSQL connection string to .env before starting the bot."
        )
    try:
        init_client()
        await ping_database()
        logger.info("PostgreSQL connected and initialized.")
        (
            config_count,
            timeout_count,
            channel_binding_count,
            application_config_count,
            application_index_counts,
        ) = await asyncio.gather(
            load_server_config_cache(),
            load_user_timeout_cache(curr_time=_utc_now()),
            load_rotation_channel_cache(),
            load_guild_applications_config_cache(),
            load_guild_applications_indexes(),
        )
        logger.info(
            "Preloaded authoritative caches (%d server configs, %d active user timeouts, "
            "%d channel bindings, %d guild application configs, %d tracked application threads, "
            "%d indexed applications).",
            config_count,
            timeout_count,
            channel_binding_count,
            application_config_count,
            application_index_counts.tracked_threads,
            application_index_counts.indexed_applications,
        )
    except Exception as e:
        logger.error("Failed to connect/initialize PostgreSQL: %s", e, exc_info=True)
        raise


async def load_cogs(bot: "GrouchiBot") -> None:
    """Loads every non-private `.py` module in `cogs/` as an extension; re-raises on the first failure."""
    if not os.path.exists(_COGS_DIR):
        return
    for filename in os.listdir(_COGS_DIR):
        if filename.endswith(".py") and not filename.startswith("_"):
            extension = f"cogs.{filename[:-3]}"
            try:
                await bot.load_extension(extension)
                logger.info("Loaded cog: %s", extension)
            except Exception as e:
                logger.error("Failed to load cog %s: %s", extension, e, exc_info=True)
                raise


def start_error_alerting(webhook_url: str) -> DiscordErrorAlertHandler:
    """Starts and returns the Discord runtime error webhook alert handler."""
    handler = DiscordErrorAlertHandler(webhook_url=webhook_url)
    handler.start()
    logger.info("Discord runtime error webhook alerting enabled.")
    return handler


def start_metrics_collector(
    *,
    snapshot_fn: SnapshotFn,
) -> MetricsCollector:
    """Starts the usage metrics collector and registers it as the process-wide collector."""
    collector = MetricsCollector(
        flush_fn=lambda counters, actors, curr_time: flush_usage_metrics(
            counters=counters,
            actors=actors,
            curr_time=curr_time,
        ),
        snapshot_fn=snapshot_fn,
    )
    collector.start()
    set_metrics_collector(collector)
    logger.info("Usage metrics collector enabled.")
    return collector


async def run_startup(bot: "GrouchiBot") -> None:
    """Runs the full startup sequence for `GrouchiBot.setup_hook`."""
    alert_webhook_url: str | None = None
    if bot.enable_error_alerts:
        alert_webhook_url = require_alert_webhook_url()

    # Require a live database connection on bot startup (sync.py passes connect_db=False).
    if bot.connect_db:
        await init_database()

    await load_cogs(bot)

    if bot.enable_error_alerts and alert_webhook_url is not None:
        bot.error_alert_handler = start_error_alerting(alert_webhook_url)

    if bot.enable_metrics:
        # When metrics are enabled, expired availability cleanup rides on this same daily
        # UTC snapshot wake; when `connect_db=True` and `enable_metrics=False`, `on_ready`
        # starts `run_daily_maintenance_loop` instead.
        bot.metrics_collector = start_metrics_collector(
            snapshot_fn=lambda day, curr_time: bot._run_daily_snapshot_and_maintenance(
                day=day,
                curr_time=curr_time,
            ),
        )


async def _cancel_background_tasks(bot: "GrouchiBot") -> None:
    bot._daily_availability_maintenance_task = None
    bot._daily_levelup_task = None
    bot._guild_roster_watch_task = None
    if bot._background_tasks:
        tasks = list(bot._background_tasks)
        bot._background_tasks.clear()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def _close_metrics_collector(bot: "GrouchiBot") -> None:
    if bot.metrics_collector is None:
        return
    collector = bot.metrics_collector
    bot.metrics_collector = None
    try:
        await collector.aclose()
    finally:
        if get_metrics_collector() is collector:
            set_metrics_collector(None)


async def _close_error_alerting(bot: "GrouchiBot") -> None:
    if bot.error_alert_handler is None:
        return
    handler = bot.error_alert_handler
    bot.error_alert_handler = None
    await handler.aclose()


async def run_shutdown(bot: "GrouchiBot") -> None:
    """Releases bot-owned runtime resources in order; later steps still run if an earlier one raises."""
    async with AsyncExitStack() as stack:
        # Callbacks run in reverse registration order (LIFO), so register the last step first.
        if bot.connect_db:
            stack.callback(clear_guild_applications_caches)
            stack.callback(clear_sticky_board_store)
            stack.callback(clear_rotation_channel_cache)
            stack.callback(clear_user_timeout_cache)
            stack.callback(clear_server_config_cache)
            stack.push_async_callback(close_client)
        stack.push_async_callback(close_classicrank_client)
        stack.push_async_callback(aclose_classicrank_warmups)
        stack.push_async_callback(_close_error_alerting, bot)
        stack.push_async_callback(_close_metrics_collector, bot)
        stack.push_async_callback(_cancel_background_tasks, bot)
