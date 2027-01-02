"""Command completion / error hooks that record metrics and reply to rejected mention commands.

`MetricsHooksMixin` is mixed into `GrouchiBot` ahead of `commands.Bot`, so these methods override the
`discord.ext.commands.Bot` event hooks and `super().on_command_error` falls through to the stock handler.

Host requirements (provided by `commands.Bot`):

* `tree`: the application command tree; `GrouchiCommandTree` supplies per-command slash durations.
* `on_command_error`: the base implementation invoked for errors this mixin does not classify.
"""

import logging
import time
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from core.command_errors import (
    DatabaseUnavailableCheckFailure,
    RestrictionVerificationCheckFailure,
    UserRestrictedCheckFailure,
)
from core.command_resolution import (
    is_edited_message,
    record_actor_if_guild_human,
    resolve_guild_id,
    resolve_interaction_command_name,
    resolve_mention_command_name,
)
from core.command_tree import GrouchiCommandTree
from data.common.errors import DatabaseUnavailableError, is_database_error
from data.metrics.constants import (
    LATENCY_MENTION_PREFIX,
    LATENCY_SLASH_PREFIX,
    MetricOutcome,
    MetricUserType,
    mention_command_metric_key,
    slash_command_metric_key,
)
from handlers.common import get_command_metric_outcome
from services.common import (
    COLD_START_RESTRICTION_LOOKUP_SECONDS,
    UserRestriction,
    check_user_restriction,
)
from services.errors import RestrictionVerificationError
from services.metrics import resolve_metric_user_type
from utils.constants import GENERIC_ERROR
from utils.discord_text import escape_discord_text
from utils.interactions import send_non_pinging_reply
from utils.metrics import (
    increment_metric,
    normalize_metric_segment,
    observe_latency_ms,
)
from views.formatting import format_user_restriction_notice

logger = logging.getLogger("grouchibot")

MAX_UNKNOWN_COMMAND_DISPLAY_LENGTH = 64
RESTRICTED_REPLY_DELETE_AFTER_SECONDS = 10.0
# Set on the `commands.Context` by `GrouchiBot.invoke` and read by `on_command_completion` for `.ok` latency.
MENTION_STARTED_AT_ATTR = "_grouchibot_mention_started_at"


# Expose commands.Bot attributes (like self.tree and super().on_command_error) to Pyright
# during static analysis, while using object at runtime so GrouchiBot's MRO stays unchanged.
if TYPE_CHECKING:
    _MetricsHooksBase = commands.Bot
else:
    _MetricsHooksBase = object


class MetricsHooksMixin(_MetricsHooksBase):
    """Metrics recording and rejection replies for mention and slash command completion/error events."""

    async def _send_restriction_reply(self, *, context: commands.Context, restriction: UserRestriction) -> None:
        """Sends a non-pinging auto-deleting restriction notice in response to a mention command."""
        await send_non_pinging_reply(
            context=context,
            message=format_user_restriction_notice(restriction=restriction),
            delete_after=RESTRICTED_REPLY_DELETE_AFTER_SECONDS,
        )

    async def on_command_completion(self, context: commands.Context) -> None:
        """Records command outcome, `.ok`-only latency, and daily actor activity for mention commands."""
        # `getattr` keeps this safe for DM contexts (no guild) and partially populated contexts.
        guild = getattr(context, "guild", None)
        guild_id = getattr(guild, "id", None)
        author = getattr(context, "author", None)
        user_type = resolve_metric_user_type(guild_id=guild_id, user=author)
        cmd_name = resolve_mention_command_name(context)
        # Handlers may tag the context with a non-OK outcome (e.g. rejected); untagged completions count as OK.
        outcome = get_command_metric_outcome(target=context) or MetricOutcome.OK
        increment_metric(
            server_id=guild_id,
            metric_key=mention_command_metric_key(command=cmd_name, outcome=outcome),
            user_type=user_type,
        )
        # Latency is only recorded for successful runs so rejections/errors don't skew the distribution.
        if outcome is MetricOutcome.OK:
            started = getattr(context, MENTION_STARTED_AT_ATTR, None)
            if isinstance(started, float):
                observe_latency_ms(
                    server_id=guild_id,
                    metric_prefix=LATENCY_MENTION_PREFIX,
                    duration_ms=max(0.0, (time.perf_counter() - started) * 1000.0),
                    user_type=user_type,
                )
        # Rejected usage (bad args, failed checks) still counts as the user being active today.
        if outcome in (MetricOutcome.OK, MetricOutcome.REJECTED):
            record_actor_if_guild_human(guild_id=guild_id, user=author, user_type=user_type)

    async def on_app_command_completion(
        self,
        interaction: discord.Interaction,
        command: app_commands.Command | app_commands.ContextMenu,
    ) -> None:
        """Records command outcome, `.ok`-only latency, and daily actor activity for slash commands."""
        guild_id = resolve_guild_id(interaction)
        user = getattr(interaction, "user", None)
        user_type = resolve_metric_user_type(guild_id=guild_id, user=user)
        qualified = getattr(command, "qualified_name", None)
        # Prefer the registered command name; fall back to the interaction payload when it is missing or blank.
        cmd_name = (
            normalize_metric_segment(raw=qualified)
            if isinstance(qualified, str) and qualified.strip()
            else resolve_interaction_command_name(interaction)
        )
        outcome = get_command_metric_outcome(target=interaction) or MetricOutcome.OK
        increment_metric(
            server_id=guild_id,
            metric_key=slash_command_metric_key(command=cmd_name, outcome=outcome),
            user_type=user_type,
        )
        # Only `GrouchiCommandTree` tracks per-interaction timings; popping also frees the tracked entry.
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
            record_actor_if_guild_human(guild_id=guild_id, user=user, user_type=user_type)

    async def _handle_unknown_command(
        self,
        context: commands.Context,
        *,
        user_type: MetricUserType,
    ) -> None:
        """Handles a `commands.CommandNotFound` raised for an `@bot <command>` mention.

        Unknown commands never reach the global `_check_user_not_restricted` check (there is no command to
        check), so restricted users are re-verified here to keep them from probing the bot. Outcomes:

        * Blank or non-string `invoked_with` (e.g. a bare `@bot` ping): silent, no metric, no reply.
        * Restriction lookup fails (`DatabaseUnavailableError` / `RestrictionVerificationError`): fails closed
          with `GENERIC_ERROR` and records `cmd.mention.unknown.db_error` or `.error`.
        * User is timed out or holds a blocked role: sends the restriction notice and records
          `cmd.mention.unknown.restricted`.
        * Otherwise (including DMs, where no restriction lookup is possible): records
          `cmd.mention.unknown.not_found` and replies `No command called "<name>" found.` with the name
          truncated to `MAX_UNKNOWN_COMMAND_DISPLAY_LENGTH` and Discord-escaped so it can't ping anyone.

        Args:
            context: The mention command context whose lookup failed.
            user_type: Metric user classification computed by `on_command_error` before any awaits. It is
                re-resolved after the restriction lookup because the server config cache may have been
                populated in the meantime, and the re-resolved value is what the metrics record.
        """
        guild = getattr(context, "guild", None)
        guild_id = getattr(guild, "id", None)
        author = getattr(context, "author", None)

        raw_command = context.invoked_with.strip() if isinstance(context.invoked_with, str) else ""
        if not raw_command:
            return
        # DMs have no guild to scope restrictions to, so they skip straight to the not-found reply.
        if guild is not None and author is not None:
            try:
                restriction = await check_user_restriction(
                    guild_id=guild.id,
                    user=author,
                    guild=guild,
                    refresh_member=is_edited_message(context),
                    timeout=COLD_START_RESTRICTION_LOOKUP_SECONDS,
                )
            except (DatabaseUnavailableError, RestrictionVerificationError) as err:
                # Fail closed: when restrictions can't be verified, don't reveal anything about the command.
                user_type = resolve_metric_user_type(guild_id=guild_id, user=author)
                outcome = MetricOutcome.DB_ERROR if isinstance(err, DatabaseUnavailableError) else MetricOutcome.ERROR
                increment_metric(
                    server_id=guild_id,
                    metric_key=mention_command_metric_key(command="unknown", outcome=outcome),
                    user_type=user_type,
                )
                await send_non_pinging_reply(context=context, message=GENERIC_ERROR)
                return
            # Re-resolve: the lookup above may have populated the server config cache (admin vs. regular).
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
        # Cap and escape the echoed name: it is user-controlled text sent back into the channel.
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

    async def on_command_error(self, context: commands.Context, exception: commands.CommandError, /) -> None:
        """Classifies a mention command failure, records its metric, and sends the user-facing reply.

        Handled in priority order (first match wins):

        1. `UserRestrictedCheckFailure`: records `.restricted` and sends the restriction notice.
        2. `RestrictionVerificationCheckFailure`: records `.error` and replies `GENERIC_ERROR`.
        3. `DatabaseUnavailableCheckFailure` or a database error wrapped in the exception: records `.db_error`
           and replies `GENERIC_ERROR`. Unexpected DB errors are also logged with a traceback; the check
           failure is already a known condition, so it is not.
        4. `commands.CommandNotFound`: delegated to `_handle_unknown_command`.
        5. Anything else: records `.rejected` for `commands.CheckFailure` / `commands.UserInputError` (and
           counts the actor as active) or `.error` otherwise, then defers to `commands.Bot.on_command_error`
           so discord.py's default logging still applies.

        Cases 1-4 fully handle the error and return without calling the base implementation.

        Args:
            context: The failed invocation's context; guild/author may be missing (e.g. DMs).
            exception: The error raised during command lookup, checks, argument parsing, or execution.
        """
        guild = getattr(context, "guild", None)
        guild_id = getattr(guild, "id", None)
        author = getattr(context, "author", None)
        user_type = resolve_metric_user_type(guild_id=guild_id, user=author)
        cmd_name = resolve_mention_command_name(context)

        if isinstance(exception, UserRestrictedCheckFailure):
            increment_metric(
                server_id=guild_id,
                metric_key=mention_command_metric_key(command=cmd_name, outcome=MetricOutcome.RESTRICTED),
                user_type=user_type,
            )
            await self._send_restriction_reply(context=context, restriction=exception.restriction)
            return

        # `CommandInvokeError` wraps the real exception in `.original`; other errors are their own cause.
        original = getattr(exception, "original", exception)
        if isinstance(exception, RestrictionVerificationCheckFailure):
            increment_metric(
                server_id=guild_id,
                metric_key=mention_command_metric_key(command=cmd_name, outcome=MetricOutcome.ERROR),
                user_type=user_type,
            )
            await send_non_pinging_reply(context=context, message=GENERIC_ERROR)
            return
        if isinstance(exception, DatabaseUnavailableCheckFailure) or is_database_error(exc=original):
            increment_metric(
                server_id=guild_id,
                metric_key=mention_command_metric_key(command=cmd_name, outcome=MetricOutcome.DB_ERROR),
                user_type=user_type,
            )
            if not isinstance(exception, DatabaseUnavailableCheckFailure):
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
            await self._handle_unknown_command(context, user_type=user_type)
            return
        # Fallback: user-caused failures (failed checks, bad input) are "rejected"; everything else is an "error".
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
            record_actor_if_guild_human(guild_id=guild_id, user=author, user_type=user_type)
        # Resolves through the MRO to `commands.Bot.on_command_error` on `GrouchiBot`.
        await super().on_command_error(context, exception)
