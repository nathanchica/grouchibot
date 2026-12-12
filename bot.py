import asyncio
import logging
import os
import sys
import time
from datetime import UTC, date, datetime, timedelta

import discord
from cachetools import LRUCache
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv

from data.client import (
    close_client,
    init_client,
    is_client_initialized,
    is_configured_database_url,
    ping_database,
)
from data.config.cache import preload_server_configs_cache
from data.metrics.constants import (
    LATENCY_MENTION_PREFIX,
    LATENCY_SLASH_PREFIX,
    MetricName,
    MetricOutcome,
    MetricUserType,
    autocomplete_metric_key,
    mention_command_metric_key,
    slash_command_metric_key,
)
from data.metrics.mutations import flush_usage_metrics
from data.timeout.cache import preload_server_timeouts_cache
from handlers.common import (
    get_command_metric_outcome,
    get_mention_metric_command,
    is_mention_command_succeeded,
)
from services.availability.actions import sweep_expired_special_availability
from services.classicrank.client import close_classicrank_client
from services.common import (
    COLD_START_RESTRICTION_LOOKUP_SECONDS,
    UserRestriction,
    check_user_restriction,
    peek_user_restriction,
    warm_user_restriction_cache,
)
from services.errors import DatabaseUnavailableError, RestrictionVerificationError, is_database_error
from services.metrics import (
    capture_bot_guild_snapshots,
    resolve_metric_user_type,
    to_metric_actor_type,
)
from utils.alerting import (
    DiscordErrorAlertHandler,
    is_configured_alert_webhook_url,
    require_alert_webhook_url,
)
from utils.constants import GENERIC_ERROR
from utils.idempotency import IdempotencyGuard, extract_message_idempotency_key
from utils.interactions import (
    SLASH_DEFER_POLICY_EXTRA_KEY,
    SlashDeferPolicy,
    ensure_interaction_deferred,
    get_interaction_deferred_mode,
    send_deferred_ephemeral_notice,
    send_non_pinging_reply,
)
from utils.metrics import (
    MetricsCollector,
    get_metrics_collector,
    get_target_metric_metadata,
    increment_metric,
    normalize_metric_segment,
    observe_latency_ms,
    record_actor_activity,
    set_metrics_collector,
    set_target_metric_metadata,
)
from utils.text import escape_discord_text
from views.common import format_user_restriction_notice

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


MAX_UNKNOWN_COMMAND_DISPLAY_LENGTH = 64
COMMAND_EDIT_MAX_AGE = timedelta(minutes=15)
RESTRICTED_REPLY_DELETE_AFTER_SECONDS = 10.0
MAX_TRACKED_COMMAND_TIMINGS = 1024
DAILY_MAINTENANCE_RETRY_SECONDS = 3600.0
_MENTION_STARTED_AT_ATTR = "_grouchibot_mention_started_at"
_AUTOCOMPLETE_METRIC_RECORDED_KEY = "_grouchibot_autocomplete_metric_recorded"


def _utc_now() -> datetime:
    return datetime.now(UTC)


async def _sleep(delay: float) -> None:
    await asyncio.sleep(delay)


def _next_utc_day_delay_seconds(*, started_at: datetime, finished_at: datetime) -> float:
    """Returns seconds to sleep until 00:00:01 UTC of the UTC day following `started_at`."""
    next_utc_day = datetime(started_at.year, started_at.month, started_at.day, tzinfo=UTC) + timedelta(days=1)
    return max(1.0, (next_utc_day - finished_at).total_seconds() + 1.0)


def _interaction_timing_key(interaction: discord.Interaction) -> int:
    raw_id = getattr(interaction, "id", None)
    if isinstance(raw_id, int) and not isinstance(raw_id, bool):
        return raw_id
    return id(interaction)


def _resolve_interaction_command_name(interaction: discord.Interaction) -> str:
    qualified = getattr(getattr(interaction, "command", None), "qualified_name", None)
    if isinstance(qualified, str) and qualified.strip():
        return normalize_metric_segment(raw=qualified)
    data = getattr(interaction, "data", None)
    if isinstance(data, dict):
        parts: list[str] = []
        top_name = data.get("name")
        if isinstance(top_name, str) and top_name.strip():
            parts.append(top_name.strip())
            options = data.get("options")
            while isinstance(options, list) and options:
                first = options[0]
                if not isinstance(first, dict) or first.get("type") not in (1, 2):
                    break
                sub_name = first.get("name")
                if isinstance(sub_name, str) and sub_name.strip():
                    parts.append(sub_name.strip())
                options = first.get("options")
        if parts:
            return normalize_metric_segment(raw=".".join(parts))
    return "unknown"


def _extract_interaction_option_value(*, interaction: discord.Interaction, option_name: str) -> object | None:
    """Returns the leaf option value named `option_name` from `interaction.data`, or `None`."""
    data = getattr(interaction, "data", None)
    if not isinstance(data, dict):
        return None
    options = data.get("options")
    while isinstance(options, list) and options:
        first = options[0]
        if isinstance(first, dict) and first.get("type") in (1, 2):
            options = first.get("options")
            continue
        for option in options:
            if isinstance(option, dict) and option.get("name") == option_name:
                return option.get("value")
        break
    return None


def _resolve_mention_command_name(context: commands.Context) -> str:
    custom = get_mention_metric_command(context=context)
    if custom is not None:
        return normalize_metric_segment(raw=custom)
    qualified = getattr(getattr(context, "command", None), "qualified_name", None)
    if isinstance(qualified, str) and qualified.strip():
        return normalize_metric_segment(raw=qualified)
    return "unknown"


def _record_actor_if_guild_human(*, guild_id: int | None, user: object, user_type: MetricUserType) -> None:
    if guild_id is None or user is None or getattr(user, "bot", False) is True:
        return
    user_id = getattr(user, "id", None)
    if isinstance(user_id, int) and not isinstance(user_id, bool) and user_id > 0:
        record_actor_activity(
            server_id=guild_id,
            user_id=user_id,
            user_type=to_metric_actor_type(user_type=user_type),
        )


class UserRestrictedCommandError(commands.CheckFailure):
    """Raised when a restricted user (blocked role or active timeout) attempts to invoke a mention command."""

    def __init__(self, *, restriction: UserRestriction):
        self.restriction = restriction
        super().__init__(f"User is restricted from bot commands ({restriction.kind.value})")


class UserRestrictedAppError(app_commands.CheckFailure):
    """Raised when a restricted user (blocked role or active timeout) attempts to invoke an application command."""

    def __init__(self, *, restriction: UserRestriction):
        self.restriction = restriction
        super().__init__(f"User is restricted from bot commands ({restriction.kind.value})")


class DatabaseUnavailableCommandError(commands.CheckFailure):
    """Raised when a mention command cannot run because the database is unavailable or unreachable."""


class DatabaseUnavailableAppError(app_commands.CheckFailure):
    """Raised when an application command cannot run because the database is unavailable or unreachable."""


class RestrictionVerificationCommandError(commands.CheckFailure):
    """Raised when a mention command cannot verify member roles against a configured role blocklist."""


class RestrictionVerificationAppError(app_commands.CheckFailure):
    """Raised when an application command cannot verify member roles against a configured role blocklist."""


class GrouchiCommandTree(app_commands.CommandTree):
    """Application command tree enforcing per-server user restrictions and global DB error handling."""

    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)
        self._command_started_at: LRUCache[int, float] = LRUCache(maxsize=MAX_TRACKED_COMMAND_TIMINGS)

    def _record_command_start(self, *, interaction: discord.Interaction) -> None:
        key = _interaction_timing_key(interaction)
        self._command_started_at[key] = time.perf_counter()

    def pop_command_duration_ms(self, *, interaction: discord.Interaction) -> float | None:
        """Removes and returns elapsed milliseconds for `interaction` if tracked."""
        started = self._command_started_at.pop(_interaction_timing_key(interaction), None)
        if started is None:
            return None
        return max(0.0, (time.perf_counter() - started) * 1000.0)

    @staticmethod
    def _resolve_guild_id(interaction: discord.Interaction) -> int | None:
        guild = getattr(interaction, "guild", None)
        guild_id = getattr(guild, "id", None)
        if guild_id is not None:
            return guild_id
        raw_guild_id = getattr(interaction, "guild_id", None)
        if isinstance(raw_guild_id, int) and not isinstance(raw_guild_id, bool):
            return raw_guild_id
        return None

    @staticmethod
    async def _send_empty_autocomplete(*, interaction: discord.Interaction) -> None:
        is_done_fn = getattr(getattr(interaction, "response", None), "is_done", None)
        if callable(is_done_fn) and is_done_fn() is True:
            return
        try:
            await interaction.response.autocomplete([])
        except discord.HTTPException:
            logger.debug("Failed to respond to blocked autocomplete interaction", exc_info=True)

    def _record_autocomplete_metric(
        self,
        *,
        interaction: discord.Interaction,
        outcome: MetricOutcome,
        guild_id: int | None = None,
        cmd_name: str | None = None,
        user_type: MetricUserType | None = None,
    ) -> None:
        if get_target_metric_metadata(target=interaction, key=_AUTOCOMPLETE_METRIC_RECORDED_KEY) is True:
            return
        set_target_metric_metadata(target=interaction, key=_AUTOCOMPLETE_METRIC_RECORDED_KEY, value=True)
        resolved_guild_id = self._resolve_guild_id(interaction) if guild_id is None else guild_id
        resolved_cmd_name = _resolve_interaction_command_name(interaction) if cmd_name is None else cmd_name
        resolved_user_type = (
            resolve_metric_user_type(guild_id=resolved_guild_id, user=getattr(interaction, "user", None))
            if user_type is None
            else user_type
        )
        increment_metric(
            server_id=resolved_guild_id,
            metric_key=autocomplete_metric_key(command=resolved_cmd_name, outcome=outcome),
            user_type=resolved_user_type,
        )

    @staticmethod
    def _resolve_defer_policy(*, interaction: discord.Interaction) -> SlashDeferPolicy:
        command = getattr(interaction, "command", None)
        extras = getattr(command, "extras", None)
        if isinstance(extras, dict):
            raw = extras.get(SLASH_DEFER_POLICY_EXTRA_KEY)
            if isinstance(raw, SlashDeferPolicy):
                if raw is SlashDeferPolicy.AVAILABILITY_VIEW:
                    is_public = _extract_interaction_option_value(interaction=interaction, option_name="public") is True
                    return SlashDeferPolicy.PUBLIC if is_public else SlashDeferPolicy.EPHEMERAL
                if raw is SlashDeferPolicy.PARTY_ADD:
                    user_opt = _extract_interaction_option_value(interaction=interaction, option_name="user")
                    return SlashDeferPolicy.PUBLIC if user_opt is not None else SlashDeferPolicy.NONE
                return raw
        return SlashDeferPolicy.NONE

    @staticmethod
    async def _defer_before_restriction_check(
        *,
        interaction: discord.Interaction,
        ephemeral: bool | None,
    ) -> bool:
        try:
            await ensure_interaction_deferred(interaction=interaction, ephemeral=ephemeral)
            return True
        except discord.HTTPException:
            logger.warning(
                "Failed to defer app command %r in server %s",
                _resolve_interaction_command_name(interaction),
                GrouchiCommandTree._resolve_guild_id(interaction),
                exc_info=True,
            )
            return False

    @staticmethod
    async def _run_app_command_restriction_check(
        *,
        interaction: discord.Interaction,
        guild_id: int | None,
        timeout: float | None = None,
    ) -> None:
        try:
            if timeout is None:
                restriction = await check_user_restriction(
                    guild_id=guild_id,
                    user=interaction.user,
                    guild=getattr(interaction, "guild", None),
                )
            else:
                restriction = await check_user_restriction(
                    guild_id=guild_id,
                    user=interaction.user,
                    guild=getattr(interaction, "guild", None),
                    timeout=timeout,
                )
        except DatabaseUnavailableError as err:
            raise DatabaseUnavailableAppError("Failed to verify user restriction status.") from err
        except RestrictionVerificationError as err:
            raise RestrictionVerificationAppError("Failed to verify user restriction status.") from err

        if restriction is not None:
            raise UserRestrictedAppError(restriction=restriction)

    async def interaction_check(self, interaction: discord.Interaction, /) -> bool:
        is_autocomplete = interaction.type is discord.InteractionType.autocomplete
        guild_id = self._resolve_guild_id(interaction)
        if is_autocomplete:
            found, restriction = peek_user_restriction(guild_id=guild_id, user=interaction.user)
            if not found:
                try:
                    restriction = await check_user_restriction(
                        guild_id=guild_id,
                        user=interaction.user,
                        guild=getattr(interaction, "guild", None),
                        log_timeout_as_warning=True,
                    )
                except DatabaseUnavailableError:
                    self._record_autocomplete_metric(
                        interaction=interaction,
                        outcome=MetricOutcome.DB_ERROR,
                        guild_id=guild_id,
                    )
                    await self._send_empty_autocomplete(interaction=interaction)
                    return False
                except RestrictionVerificationError:
                    self._record_autocomplete_metric(
                        interaction=interaction,
                        outcome=MetricOutcome.ERROR,
                        guild_id=guild_id,
                    )
                    await self._send_empty_autocomplete(interaction=interaction)
                    return False

            if restriction is not None:
                self._record_autocomplete_metric(
                    interaction=interaction,
                    outcome=MetricOutcome.RESTRICTED,
                    guild_id=guild_id,
                )
                await self._send_empty_autocomplete(interaction=interaction)
                return False
            return True

        self._record_command_start(interaction=interaction)
        if guild_id is None:
            await self._run_app_command_restriction_check(interaction=interaction, guild_id=None)
            return True

        policy = self._resolve_defer_policy(interaction=interaction)
        if policy is SlashDeferPolicy.OPTIMISTIC_MODAL:
            found, restriction = peek_user_restriction(guild_id=guild_id, user=interaction.user)
            if found:
                if restriction is not None:
                    raise UserRestrictedAppError(restriction=restriction)
                return True
            schedule_fn = getattr(self.client, "schedule_restriction_cache_warm", None)
            if callable(schedule_fn):
                schedule_fn(guild_id=guild_id)
            return True

        if policy is SlashDeferPolicy.PUBLIC_IF_COLD:
            found, restriction = peek_user_restriction(guild_id=guild_id, user=interaction.user)
            if found:
                if restriction is not None:
                    raise UserRestrictedAppError(restriction=restriction)
                return True
            if not await self._defer_before_restriction_check(interaction=interaction, ephemeral=None):
                return False
            await self._run_app_command_restriction_check(
                interaction=interaction,
                guild_id=guild_id,
                timeout=COLD_START_RESTRICTION_LOOKUP_SECONDS,
            )
            return True

        if policy in (SlashDeferPolicy.PUBLIC, SlashDeferPolicy.EPHEMERAL):
            ephemeral = True if policy is SlashDeferPolicy.EPHEMERAL else None
            if not await self._defer_before_restriction_check(interaction=interaction, ephemeral=ephemeral):
                return False
            await self._run_app_command_restriction_check(
                interaction=interaction,
                guild_id=guild_id,
                timeout=COLD_START_RESTRICTION_LOOKUP_SECONDS,
            )
            return True

        await self._run_app_command_restriction_check(
            interaction=interaction,
            guild_id=guild_id,
        )
        return True

    async def _call(self, interaction: discord.Interaction, /) -> None:
        is_autocomplete = interaction.type is discord.InteractionType.autocomplete
        if is_autocomplete:
            interaction.command_failed = False
        try:
            await super()._call(interaction)
        except app_commands.AppCommandError:
            raise
        except Exception as err:
            if is_autocomplete and getattr(interaction, "command_failed", False) is not True:
                outcome = MetricOutcome.DB_ERROR if is_database_error(exc=err) else MetricOutcome.ERROR
                self._record_autocomplete_metric(interaction=interaction, outcome=outcome)
            raise
        if is_autocomplete and getattr(interaction, "command_failed", False) is not True:
            outcome = get_command_metric_outcome(target=interaction)
            if outcome is None:
                is_done_fn = getattr(getattr(interaction, "response", None), "is_done", None)
                responded = is_done_fn() is True if callable(is_done_fn) else True
                outcome = MetricOutcome.OK if responded else MetricOutcome.ERROR
            self._record_autocomplete_metric(interaction=interaction, outcome=outcome)

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: app_commands.AppCommandError,
        /,
    ) -> None:
        guild_id = self._resolve_guild_id(interaction)
        cmd_name = _resolve_interaction_command_name(interaction)
        user_type = resolve_metric_user_type(guild_id=guild_id, user=getattr(interaction, "user", None))
        self.pop_command_duration_ms(interaction=interaction)
        original = getattr(error, "original", error)

        if interaction.type is discord.InteractionType.autocomplete:
            if isinstance(error, UserRestrictedAppError):
                self._record_autocomplete_metric(
                    interaction=interaction,
                    outcome=MetricOutcome.RESTRICTED,
                    guild_id=guild_id,
                    cmd_name=cmd_name,
                    user_type=user_type,
                )
                await self._send_empty_autocomplete(interaction=interaction)
                return
            if isinstance(error, RestrictionVerificationAppError):
                self._record_autocomplete_metric(
                    interaction=interaction,
                    outcome=MetricOutcome.ERROR,
                    guild_id=guild_id,
                    cmd_name=cmd_name,
                    user_type=user_type,
                )
                await self._send_empty_autocomplete(interaction=interaction)
                return
            if isinstance(error, DatabaseUnavailableAppError) or is_database_error(exc=original):
                self._record_autocomplete_metric(
                    interaction=interaction,
                    outcome=MetricOutcome.DB_ERROR,
                    guild_id=guild_id,
                    cmd_name=cmd_name,
                    user_type=user_type,
                )
                if not isinstance(error, DatabaseUnavailableAppError):
                    logger.exception(
                        "Database error during autocomplete %r in server %s",
                        getattr(getattr(interaction, "command", None), "qualified_name", None),
                        guild_id,
                        exc_info=original,
                    )
                await self._send_empty_autocomplete(interaction=interaction)
                return
            self._record_autocomplete_metric(
                interaction=interaction,
                outcome=MetricOutcome.ERROR,
                guild_id=guild_id,
                cmd_name=cmd_name,
                user_type=user_type,
            )
            await self._send_empty_autocomplete(interaction=interaction)
            await super().on_error(interaction, error)
            return

        deferred_mode = get_interaction_deferred_mode(interaction=interaction)

        if isinstance(error, UserRestrictedAppError):
            increment_metric(
                server_id=guild_id,
                metric_key=slash_command_metric_key(command=cmd_name, outcome=MetricOutcome.RESTRICTED),
                user_type=user_type,
            )
            await send_deferred_ephemeral_notice(
                interaction=interaction,
                message=format_user_restriction_notice(restriction=error.restriction),
                deferred_mode=deferred_mode,
            )
            return

        if isinstance(error, RestrictionVerificationAppError):
            increment_metric(
                server_id=guild_id,
                metric_key=slash_command_metric_key(command=cmd_name, outcome=MetricOutcome.ERROR),
                user_type=user_type,
            )
            await send_deferred_ephemeral_notice(
                interaction=interaction,
                message=GENERIC_ERROR,
                deferred_mode=deferred_mode,
            )
            return
        if isinstance(error, DatabaseUnavailableAppError) or is_database_error(exc=original):
            increment_metric(
                server_id=guild_id,
                metric_key=slash_command_metric_key(command=cmd_name, outcome=MetricOutcome.DB_ERROR),
                user_type=user_type,
            )
            if not isinstance(error, DatabaseUnavailableAppError):
                logger.exception(
                    "Database error during app command %r in server %s",
                    getattr(getattr(interaction, "command", None), "qualified_name", None),
                    guild_id,
                    exc_info=original,
                )
            await send_deferred_ephemeral_notice(
                interaction=interaction,
                message=GENERIC_ERROR,
                deferred_mode=deferred_mode,
            )
            return

        is_rejected = isinstance(error, app_commands.CheckFailure | app_commands.TransformerError)
        increment_metric(
            server_id=guild_id,
            metric_key=slash_command_metric_key(
                command=cmd_name,
                outcome=MetricOutcome.REJECTED if is_rejected else MetricOutcome.ERROR,
            ),
            user_type=user_type,
        )
        if is_rejected:
            _record_actor_if_guild_human(
                guild_id=guild_id,
                user=getattr(interaction, "user", None),
                user_type=user_type,
            )
        await super().on_error(interaction, error)


class GrouchiBot(commands.Bot):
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

    @staticmethod
    def _is_edited_message(context: commands.Context) -> bool:
        return isinstance(getattr(getattr(context, "message", None), "edited_at", None), datetime)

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
                refresh_member=self._is_edited_message(context),
                timeout=COLD_START_RESTRICTION_LOOKUP_SECONDS,
            )
        except DatabaseUnavailableError as err:
            raise DatabaseUnavailableCommandError("Failed to verify user restriction status.") from err
        except RestrictionVerificationError as err:
            raise RestrictionVerificationCommandError("Failed to verify user restriction status.") from err
        if restriction is not None:
            raise UserRestrictedCommandError(restriction=restriction)
        return True

    def schedule_restriction_cache_warm(self, *, guild_id: int) -> None:
        """Schedules a one-shot background warmup of restriction caches after a cold optimistic modal open."""
        if not (self.connect_db and is_client_initialized()):
            return
        task = asyncio.create_task(
            warm_user_restriction_cache(guild_id=guild_id),
            name=f"grouchibot-warm-restriction-cache-{guild_id}",
        )
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    async def _run_restriction_cache_preload(self, *, curr_time: datetime) -> None:
        """Preloads server configs and active timeouts for joined guilds during an existing DB wake."""
        if not (self.connect_db and is_client_initialized()):
            return
        guild_ids = [
            guild.id
            for guild in getattr(self, "guilds", ())
            if isinstance(getattr(guild, "id", None), int) and not isinstance(guild.id, bool) and guild.id > 0
        ]
        if not guild_ids:
            return
        try:
            await asyncio.gather(
                preload_server_configs_cache(server_ids=guild_ids),
                preload_server_timeouts_cache(server_ids=guild_ids, curr_time=curr_time),
            )
        except Exception:
            logger.warning("Background restriction cache preload failed", exc_info=True)

    async def _run_availability_expiration_sweep(self, *, curr_time: datetime) -> bool:
        """Sweeps expired special-date overrides when DB is enabled and initialized."""
        if not (self.connect_db and is_client_initialized()):
            return False
        try:
            await sweep_expired_special_availability(now=curr_time)
        except Exception:
            logger.exception("Background availability override expiration sweep failed")
            return False
        return True

    async def _daily_availability_maintenance_loop(self) -> None:
        """Fallback startup + daily UTC availability sweep when `connect_db=True` and `enable_metrics=False`."""
        while not self.is_closed():
            started_at = _utc_now()
            swept = await self._run_availability_expiration_sweep(curr_time=started_at)
            if self.is_closed():
                break
            if swept:
                # Best-effort preload rides on the same daily wake; preload failures do not trigger
                # hourly retries so an idle Neon instance is not woken repeatedly (matching snapshots).
                await self._run_restriction_cache_preload(curr_time=started_at)
                if self.is_closed():
                    break
            delay_to_next_utc_day = _next_utc_day_delay_seconds(
                started_at=started_at,
                finished_at=_utc_now(),
            )
            delay = delay_to_next_utc_day if swept else min(delay_to_next_utc_day, DAILY_MAINTENANCE_RETRY_SECONDS)
            await _sleep(delay)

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
        # Consolidate expired special-date override cleanup and restriction cache preloading onto the
        # daily UTC snapshot wake so idle days stay at a single housekeeping DB wake. Expired overrides
        # are already ignored on read, so a transient sweep error safely retries on the next UTC day.
        await self._run_availability_expiration_sweep(curr_time=curr_time)
        await self._run_restriction_cache_preload(curr_time=curr_time)
        return snapshot_count

    async def setup_hook(self):
        alert_webhook_url: str | None = None
        if self.enable_error_alerts:
            alert_webhook_url = require_alert_webhook_url()

        # Require a live database connection on bot startup (sync.py passes connect_db=False).
        if self.connect_db:
            if not is_configured_database_url():
                raise ValueError(
                    "DATABASE_URL is missing or not set in .env! "
                    "Please add your PostgreSQL connection string to .env before starting the bot."
                )
            try:
                init_client()
                await ping_database()
                logger.info("PostgreSQL connected and initialized.")
            except Exception as e:
                logger.error("Failed to connect/initialize PostgreSQL: %s", e, exc_info=True)
                raise

        # Dynamically load all cogs from the cogs/ directory
        cogs_dir = os.path.join(os.path.dirname(__file__), "cogs")
        if os.path.exists(cogs_dir):
            for filename in os.listdir(cogs_dir):
                if filename.endswith(".py") and not filename.startswith("_"):
                    extension = f"cogs.{filename[:-3]}"
                    try:
                        await self.load_extension(extension)
                        logger.info("Loaded cog: %s", extension)
                    except Exception as e:
                        logger.error("Failed to load cog %s: %s", extension, e, exc_info=True)
                        raise

        if self.enable_error_alerts and alert_webhook_url is not None:
            handler = DiscordErrorAlertHandler(webhook_url=alert_webhook_url)
            handler.start()
            self.error_alert_handler = handler
            logger.info("Discord runtime error webhook alerting enabled.")

        if self.enable_metrics:
            collector = MetricsCollector(
                flush_fn=lambda counters, actors, curr_time: flush_usage_metrics(
                    counters=counters,
                    actors=actors,
                    curr_time=curr_time,
                ),
                # When metrics are enabled, expired availability cleanup rides on this same daily
                # UTC snapshot wake; when `connect_db=True` and `enable_metrics=False`, `on_ready`
                # starts `_daily_availability_maintenance_loop` instead.
                snapshot_fn=lambda day, curr_time: self._run_daily_snapshot_and_maintenance(
                    day=day,
                    curr_time=curr_time,
                ),
            )
            collector.start()
            self.metrics_collector = collector
            set_metrics_collector(collector)
            logger.info("Usage metrics collector enabled.")

    async def close(self):
        try:
            await super().close()
        finally:
            try:
                self._daily_availability_maintenance_task = None
                if self._background_tasks:
                    tasks = list(self._background_tasks)
                    self._background_tasks.clear()
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                if self.metrics_collector is not None:
                    collector = self.metrics_collector
                    self.metrics_collector = None
                    try:
                        await collector.aclose()
                    finally:
                        if get_metrics_collector() is collector:
                            set_metrics_collector(None)
            finally:
                try:
                    if self.error_alert_handler is not None:
                        handler = self.error_alert_handler
                        self.error_alert_handler = None
                        await handler.aclose()
                finally:
                    try:
                        await close_classicrank_client()
                    finally:
                        if self.connect_db:
                            await close_client()

    async def invoke(self, context: commands.Context, /) -> None:
        """Deduplicates edited mention commands once a command invocation succeeds on that message."""
        setattr(context, _MENTION_STARTED_AT_ATTR, time.perf_counter())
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

    async def on_command_completion(self, context: commands.Context) -> None:
        """Records command outcome, `.ok`-only latency, and daily actor activity for mention commands."""
        guild = getattr(context, "guild", None)
        guild_id = getattr(guild, "id", None)
        author = getattr(context, "author", None)
        user_type = resolve_metric_user_type(guild_id=guild_id, user=author)
        cmd_name = _resolve_mention_command_name(context)
        outcome = get_command_metric_outcome(target=context) or MetricOutcome.OK
        increment_metric(
            server_id=guild_id,
            metric_key=mention_command_metric_key(command=cmd_name, outcome=outcome),
            user_type=user_type,
        )
        if outcome is MetricOutcome.OK:
            started = getattr(context, _MENTION_STARTED_AT_ATTR, None)
            if isinstance(started, float):
                observe_latency_ms(
                    server_id=guild_id,
                    metric_prefix=LATENCY_MENTION_PREFIX,
                    duration_ms=max(0.0, (time.perf_counter() - started) * 1000.0),
                    user_type=user_type,
                )
        if outcome in (MetricOutcome.OK, MetricOutcome.REJECTED):
            _record_actor_if_guild_human(guild_id=guild_id, user=author, user_type=user_type)

    async def on_app_command_completion(
        self,
        interaction: discord.Interaction,
        command: app_commands.Command | app_commands.ContextMenu,
    ) -> None:
        """Records command outcome, `.ok`-only latency, and daily actor activity for slash commands."""
        guild_id = GrouchiCommandTree._resolve_guild_id(interaction)
        user = getattr(interaction, "user", None)
        user_type = resolve_metric_user_type(guild_id=guild_id, user=user)
        qualified = getattr(command, "qualified_name", None)
        cmd_name = (
            normalize_metric_segment(raw=qualified)
            if isinstance(qualified, str) and qualified.strip()
            else _resolve_interaction_command_name(interaction)
        )
        outcome = get_command_metric_outcome(target=interaction) or MetricOutcome.OK
        increment_metric(
            server_id=guild_id,
            metric_key=slash_command_metric_key(command=cmd_name, outcome=outcome),
            user_type=user_type,
        )
        duration_ms = (
            self.tree.pop_command_duration_ms(interaction=interaction)
            if isinstance(self.tree, GrouchiCommandTree)
            else None
        )
        if outcome is MetricOutcome.OK and duration_ms is not None:
            observe_latency_ms(
                server_id=guild_id,
                metric_prefix=LATENCY_SLASH_PREFIX,
                duration_ms=duration_ms,
                user_type=user_type,
            )
        if outcome in (MetricOutcome.OK, MetricOutcome.REJECTED):
            _record_actor_if_guild_human(guild_id=guild_id, user=user, user_type=user_type)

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

    async def _send_restriction_reply(self, *, context: commands.Context, restriction: UserRestriction) -> None:
        """Sends a non-pinging auto-deleting restriction notice in response to a mention command."""
        await send_non_pinging_reply(
            context=context,
            message=format_user_restriction_notice(restriction=restriction),
            delete_after=RESTRICTED_REPLY_DELETE_AFTER_SECONDS,
        )

    async def on_command_error(self, context: commands.Context, exception: commands.CommandError, /) -> None:
        guild = getattr(context, "guild", None)
        guild_id = getattr(guild, "id", None)
        author = getattr(context, "author", None)
        user_type = resolve_metric_user_type(guild_id=guild_id, user=author)
        cmd_name = _resolve_mention_command_name(context)

        if isinstance(exception, UserRestrictedCommandError):
            increment_metric(
                server_id=guild_id,
                metric_key=mention_command_metric_key(command=cmd_name, outcome=MetricOutcome.RESTRICTED),
                user_type=user_type,
            )
            await self._send_restriction_reply(context=context, restriction=exception.restriction)
            return

        original = getattr(exception, "original", exception)
        if isinstance(exception, RestrictionVerificationCommandError):
            increment_metric(
                server_id=guild_id,
                metric_key=mention_command_metric_key(command=cmd_name, outcome=MetricOutcome.ERROR),
                user_type=user_type,
            )
            await send_non_pinging_reply(context=context, message=GENERIC_ERROR)
            return
        if isinstance(exception, DatabaseUnavailableCommandError) or is_database_error(exc=original):
            increment_metric(
                server_id=guild_id,
                metric_key=mention_command_metric_key(command=cmd_name, outcome=MetricOutcome.DB_ERROR),
                user_type=user_type,
            )
            if not isinstance(exception, DatabaseUnavailableCommandError):
                logger.exception(
                    "Database error during command %s in server %s",
                    getattr(getattr(context, "command", None), "qualified_name", None),
                    guild_id,
                    exc_info=original,
                )
            await send_non_pinging_reply(context=context, message=GENERIC_ERROR)
            return

        # Reply cleanly on unknown @bot commands instead of silently ignoring or logging CommandNotFound tracebacks.
        if isinstance(exception, commands.CommandNotFound):
            raw_command = context.invoked_with.strip() if isinstance(context.invoked_with, str) else ""
            if not raw_command:
                return
            if guild is not None and author is not None:
                try:
                    restriction = await check_user_restriction(
                        guild_id=guild.id,
                        user=author,
                        guild=guild,
                        refresh_member=self._is_edited_message(context),
                        timeout=COLD_START_RESTRICTION_LOOKUP_SECONDS,
                    )
                except (DatabaseUnavailableError, RestrictionVerificationError) as err:
                    user_type = resolve_metric_user_type(guild_id=guild_id, user=author)
                    outcome = (
                        MetricOutcome.DB_ERROR if isinstance(err, DatabaseUnavailableError) else MetricOutcome.ERROR
                    )
                    increment_metric(
                        server_id=guild_id,
                        metric_key=mention_command_metric_key(command="unknown", outcome=outcome),
                        user_type=user_type,
                    )
                    await send_non_pinging_reply(context=context, message=GENERIC_ERROR)
                    return
                user_type = resolve_metric_user_type(guild_id=guild_id, user=author)
                if restriction is not None:
                    increment_metric(
                        server_id=guild_id,
                        metric_key=mention_command_metric_key(command="unknown", outcome=MetricOutcome.RESTRICTED),
                        user_type=user_type,
                    )
                    await self._send_restriction_reply(context=context, restriction=restriction)
                    return
            increment_metric(
                server_id=guild_id,
                metric_key=mention_command_metric_key(command="unknown", outcome=MetricOutcome.NOT_FOUND),
                user_type=user_type,
            )
            truncated_command = (
                f"{raw_command[:MAX_UNKNOWN_COMMAND_DISPLAY_LENGTH]}..."
                if len(raw_command) > MAX_UNKNOWN_COMMAND_DISPLAY_LENGTH
                else raw_command
            )
            safe_command = escape_discord_text(text=truncated_command)
            await send_non_pinging_reply(
                context=context,
                message=f'No command called "{safe_command}" found.',
            )
            return
        is_rejected = isinstance(exception, commands.CheckFailure | commands.UserInputError)
        increment_metric(
            server_id=guild_id,
            metric_key=mention_command_metric_key(
                command=cmd_name,
                outcome=MetricOutcome.REJECTED if is_rejected else MetricOutcome.ERROR,
            ),
            user_type=user_type,
        )
        if is_rejected:
            _record_actor_if_guild_human(guild_id=guild_id, user=author, user_type=user_type)
        await super().on_command_error(context, exception)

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
                self._daily_availability_maintenance_loop(),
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
