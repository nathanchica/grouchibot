import asyncio
import logging
import time
from datetime import UTC, date, datetime, timedelta

import discord
from discord.ext import commands

from core.command_errors import (
    DatabaseUnavailableCheckFailure,
    RestrictionVerificationCheckFailure,
    UserRestrictedCheckFailure,
)
from core.command_resolution import is_edited_message
from core.command_tree import GrouchiCommandTree
from core.lifecycle import run_shutdown, run_startup
from core.maintenance import run_daily_maintenance, run_daily_maintenance_loop
from core.metrics_hooks import MENTION_STARTED_AT_ATTR, MetricsHooksMixin
from data.common.errors import DatabaseUnavailableError
from data.metrics.constants import MetricName, MetricUserType
from handlers.common import is_mention_command_succeeded
from services.classicrank.guild_roster_watch_scheduler import run_guild_roster_watch_loop
from services.classicrank.scheduler import run_daily_levelup_loop
from services.common import COLD_START_RESTRICTION_LOOKUP_SECONDS, check_user_restriction
from services.errors import RestrictionVerificationError
from services.metrics import capture_bot_guild_snapshots
from utils.alerting import DiscordErrorAlertHandler
from utils.idempotency import IdempotencyGuard, extract_message_idempotency_key
from utils.metrics import MetricsCollector, increment_metric

logger = logging.getLogger("grouchibot")

COMMAND_EDIT_MAX_AGE = timedelta(minutes=15)


class GrouchiBot(MetricsHooksMixin, commands.Bot):
    """Discord bot client configuring the command tree, mention restriction checks, and runtime lifecycle."""

    def __init__(
        self,
        connect_db: bool = True,
        *,
        enable_error_alerts: bool | None = None,
        enable_metrics: bool | None = None,
    ):
        intents = discord.Intents.default()
        # Server Members Intent must be enabled in the Discord Developer Portal for dev and prod apps.
        intents.members = True
        # Message Content Intent must be enabled in the Discord Developer Portal so thread.history()
        # can read applicant answers inside private application threads.
        intents.message_content = True
        super().__init__(
            command_prefix=commands.when_mentioned,
            help_command=None,
            intents=intents,
            strip_after_prefix=True,
            case_insensitive=True,
            tree_cls=GrouchiCommandTree,
        )
        self.connect_db = connect_db
        self.enable_error_alerts: bool = connect_db if enable_error_alerts is None else enable_error_alerts
        self.enable_metrics: bool = connect_db if enable_metrics is None else enable_metrics
        self.error_alert_handler: DiscordErrorAlertHandler | None = None
        self.metrics_collector: MetricsCollector | None = None
        self._background_tasks: set[asyncio.Task[object]] = set()
        self._daily_availability_maintenance_task: asyncio.Task[object] | None = None
        self._daily_levelup_task: asyncio.Task[object] | None = None
        self._guild_roster_watch_task: asyncio.Task[object] | None = None
        self.mention_idempotency: IdempotencyGuard[tuple[str, str]] = IdempotencyGuard()
        self.add_check(self._check_user_not_restricted)

    async def _check_user_not_restricted(self, context: commands.Context) -> bool:
        """Global mention command check blocking users with a blocked role or active server timeout."""
        guild = getattr(context, "guild", None)
        author = getattr(context, "author", None)
        if guild is None or author is None:
            return True
        try:
            restriction = await check_user_restriction(
                guild_id=guild.id,
                user=author,
                guild=guild,
                refresh_member=is_edited_message(context),
                timeout=COLD_START_RESTRICTION_LOOKUP_SECONDS,
            )
        except DatabaseUnavailableError as err:
            raise DatabaseUnavailableCheckFailure("Failed to verify user restriction status.") from err
        except RestrictionVerificationError as err:
            raise RestrictionVerificationCheckFailure("Failed to verify user restriction status.") from err
        if restriction is not None:
            raise UserRestrictedCheckFailure(restriction=restriction)
        return True

    async def _run_daily_snapshot_and_maintenance(
        self,
        *,
        day: date,
        curr_time: datetime,
    ) -> int | None:
        """Captures daily UTC guild snapshots and piggybacks expired availability cleanup on the same DB wake."""
        snapshot_count = await capture_bot_guild_snapshots(
            bot=self,
            day=day,
            curr_time=curr_time,
        )
        if snapshot_count is None:
            return None
        # Consolidate expired special-date override cleanup onto the daily UTC snapshot wake so
        # idle days stay at a single housekeeping DB wake, and prune expired in-memory timeouts.
        await run_daily_maintenance(curr_time=curr_time, connect_db=self.connect_db)
        return snapshot_count

    def _has_bot_mention_prefix(self, *, content: str) -> bool:
        """Returns True when `content` starts with a bot mention prefix matching `when_mentioned`."""
        bot_user = self.user
        if bot_user is None:
            return False
        return content.startswith((f"<@{bot_user.id}> ", f"<@!{bot_user.id}> "))

    async def setup_hook(self):
        await run_startup(self)

    async def close(self):
        try:
            await super().close()
        finally:
            await run_shutdown(self)

    async def invoke(self, context: commands.Context, /) -> None:
        """Deduplicates edited mention commands once a command invocation succeeds on that message."""
        setattr(context, MENTION_STARTED_AT_ATTR, time.perf_counter())
        if context.command is None and not context.invoked_with:
            await super().invoke(context)
            return

        key = extract_message_idempotency_key(message=context.message, guild=context.guild)
        if key is None:
            await super().invoke(context)
            return

        async with self.mention_idempotency.acquire(key):
            if self.mention_idempotency.contains(key):
                guild = getattr(context, "guild", None)
                increment_metric(
                    server_id=getattr(guild, "id", None),
                    metric_key=MetricName.SAFETY_MENTION_IDEMPOTENCY_DEDUPLICATED,
                    user_type=MetricUserType.SYSTEM,
                )
                return
            await super().invoke(context)
            if is_mention_command_succeeded(context=context):
                self.mention_idempotency.mark(key)

    async def on_message_edit(self, before: discord.Message, after: discord.Message) -> None:
        """Re-processes commands when a user edits a recent message's content or attachments."""
        if after.author.bot:
            return

        # Skip normal chat edits early to avoid attachment inspection and commands.Context allocation across servers.
        if not self._has_bot_mention_prefix(content=after.content):
            return

        before_attachment_ids = [attachment.id for attachment in before.attachments]
        after_attachment_ids = [attachment.id for attachment in after.attachments]
        if before.content == after.content and before_attachment_ids == after_attachment_ids:
            return

        created_at = after.created_at if after.created_at.tzinfo is not None else after.created_at.replace(tzinfo=UTC)
        if datetime.now(UTC) - created_at > COMMAND_EDIT_MAX_AGE:
            return

        await self.process_commands(after)

    def _track_background_task(self, *, task: asyncio.Task[object]) -> None:
        """Registers a managed background task for clean cancellation on shutdown."""
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    async def on_ready(self) -> None:
        user_id = self.user.id if self.user is not None else None
        logger.info("Logged in as %s (ID: %s)", self.user, user_id)
        logger.info("Grouchibot is online and ready!")

        if self.metrics_collector is not None:
            task = asyncio.create_task(
                self.metrics_collector.capture_snapshot_if_due(),
                name="grouchibot-metrics-startup-snapshot",
            )
            self._track_background_task(task=task)
        elif (
            self.connect_db
            and not self.enable_metrics
            and (self._daily_availability_maintenance_task is None or self._daily_availability_maintenance_task.done())
        ):
            task = asyncio.create_task(
                run_daily_maintenance_loop(is_closed=self.is_closed, connect_db=self.connect_db),
                name="grouchibot-daily-availability-maintenance",
            )
            self._daily_availability_maintenance_task = task
            self._track_background_task(task=task)

        # Guard against duplicate scheduler tasks across Discord gateway reconnects.
        if self.connect_db and (self._daily_levelup_task is None or self._daily_levelup_task.done()):
            levelup_task = asyncio.create_task(
                run_daily_levelup_loop(bot=self, connect_db=self.connect_db),
                name="grouchibot-daily-levelup-scheduler",
            )
            self._daily_levelup_task = levelup_task
            self._track_background_task(task=levelup_task)

        if self.connect_db and (self._guild_roster_watch_task is None or self._guild_roster_watch_task.done()):
            guild_watch_task = asyncio.create_task(
                run_guild_roster_watch_loop(bot=self, connect_db=self.connect_db),
                name="grouchibot-guild-roster-watch-scheduler",
            )
            self._guild_roster_watch_task = guild_watch_task
            self._track_background_task(task=guild_watch_task)
