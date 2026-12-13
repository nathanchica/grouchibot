import asyncio
import logging
import os
import sys
import time
from datetime import UTC, date, datetime, timedelta

import discord
from discord.ext import commands
from dotenv import load_dotenv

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
from data.client import (
    is_configured_database_url,
)
from data.metrics.constants import (
    MetricName,
    MetricUserType,
)
from handlers.common import (
    is_mention_command_succeeded,
)
from services.common import (
    COLD_START_RESTRICTION_LOOKUP_SECONDS,
    check_user_restriction,
)
from services.errors import DatabaseUnavailableError, RestrictionVerificationError
from services.metrics import (
    capture_bot_guild_snapshots,
)
from utils.alerting import (
    DiscordErrorAlertHandler,
    is_configured_alert_webhook_url,
)
from utils.idempotency import IdempotencyGuard, extract_message_idempotency_key
from utils.metrics import (
    MetricsCollector,
    increment_metric,
)

# Load environment variables from .env file
load_dotenv()

TOKEN = os.getenv("DISCORD_TOKEN")
GUILD_ID = os.getenv("DISCORD_GUILD_ID")

# Setup logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("grouchibot")


COMMAND_EDIT_MAX_AGE = timedelta(minutes=15)


class GrouchiBot(MetricsHooksMixin, commands.Bot):
    def __init__(
        self,
        connect_db: bool = True,
        *,
        enable_error_alerts: bool | None = None,
        enable_metrics: bool | None = None,
    ):
        intents = discord.Intents.default()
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

        before_attachment_ids = [attachment.id for attachment in before.attachments]
        after_attachment_ids = [attachment.id for attachment in after.attachments]
        if before.content == after.content and before_attachment_ids == after_attachment_ids:
            return

        created_at = after.created_at if after.created_at.tzinfo is not None else after.created_at.replace(tzinfo=UTC)
        if datetime.now(UTC) - created_at > COMMAND_EDIT_MAX_AGE:
            return

        await self.process_commands(after)

    async def on_ready(self):
        logger.info("Logged in as %s (ID: %s)", self.user, self.user.id)
        logger.info("Grouchibot is online and ready!")
        if self.metrics_collector is not None:
            task = asyncio.create_task(
                self.metrics_collector.capture_snapshot_if_due(),
                name="grouchibot-metrics-startup-snapshot",
            )
            self._background_tasks.add(task)
            task.add_done_callback(self._background_tasks.discard)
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
            self._background_tasks.add(task)
            task.add_done_callback(self._background_tasks.discard)


bot = GrouchiBot()


def main():
    if not TOKEN or TOKEN == "your_bot_token_here":
        logger.error(
            "DISCORD_TOKEN is missing or not set in .env! "
            "Please create a .env file based on .env.example and add your bot token."
        )
        sys.exit(1)

    if not is_configured_database_url():
        logger.error(
            "DATABASE_URL is missing or not set in .env! "
            "Please create a .env file based on .env.example and add your PostgreSQL connection string."
        )
        sys.exit(1)

    if not is_configured_alert_webhook_url():
        logger.error(
            "ALERT_WEBHOOK_URL is missing or invalid in .env! "
            "Please create a .env file based on .env.example and add a valid Discord webhook URL."
        )
        sys.exit(1)

    bot.run(TOKEN)


if __name__ == "__main__":
    main()
