import logging
import time
from typing import Any, assert_never

import discord
from cachetools import LRUCache
from discord import app_commands

from core.command_errors import (
    DatabaseUnavailableCheckFailure,
    RestrictionVerificationCheckFailure,
    UserRestrictedCheckFailure,
)
from core.command_resolution import (
    extract_interaction_option_value,
    interaction_timing_key,
    record_actor_if_guild_human,
    resolve_channel_id,
    resolve_guild_id,
    resolve_interaction_command_name,
)
from data.common.errors import DatabaseUnavailableError, is_database_error
from data.metrics.constants import (
    MetricOutcome,
    MetricUserType,
    autocomplete_metric_key,
    slash_command_metric_key,
)
from data.rotation_v2.cache import get_rotation_channel_cache
from data.rotation_v2.constants import RotationStatus
from data.rotation_v2.types import CachedRotationChannelBinding
from handlers.common import get_command_metric_outcome
from services.common import (
    AUTOCOMPLETE_RESTRICTION_LOOKUP_SECONDS,
    COLD_START_RESTRICTION_LOOKUP_SECONDS,
    check_user_restriction,
)
from services.errors import RestrictionVerificationError
from services.metrics import resolve_metric_user_type
from utils.constants import GENERIC_ERROR
from utils.interactions import (
    SLASH_DEFER_POLICY_EXTRA_KEY,
    SlashDeferPolicy,
    ensure_interaction_deferred,
    get_interaction_deferred_mode,
    send_deferred_ephemeral_notice,
)
from utils.metrics import (
    get_target_metric_metadata,
    increment_metric,
    set_target_metric_metadata,
)
from views.formatting import format_user_restriction_notice

logger = logging.getLogger("grouchibot")

MAX_TRACKED_COMMAND_TIMINGS = 1024
_AUTOCOMPLETE_METRIC_RECORDED_KEY = "_grouchibot_autocomplete_metric_recorded"


class GrouchiCommandTree(app_commands.CommandTree):
    """Application command tree enforcing per-server user restrictions and global DB error handling."""

    def __init__(self, client: discord.Client, *args: Any, **kwargs: Any) -> None:
        super().__init__(client, *args, **kwargs)
        self._command_started_at: LRUCache[int, float] = LRUCache(maxsize=MAX_TRACKED_COMMAND_TIMINGS)

    def _record_command_start(self, *, interaction: discord.Interaction) -> None:
        key = interaction_timing_key(interaction)
        self._command_started_at[key] = time.perf_counter()

    def pop_command_duration_ms(self, *, interaction: discord.Interaction) -> float | None:
        """Removes and returns elapsed milliseconds for `interaction` if tracked."""
        started = self._command_started_at.pop(interaction_timing_key(interaction), None)
        if started is None:
            return None
        return max(0.0, (time.perf_counter() - started) * 1000.0)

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
        resolved_guild_id = resolve_guild_id(interaction) if guild_id is None else guild_id
        resolved_cmd_name = resolve_interaction_command_name(interaction) if cmd_name is None else cmd_name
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
    def _peek_interaction_channel_binding(*, interaction: discord.Interaction) -> CachedRotationChannelBinding | None:
        """Looks up the interaction's channel binding in memory with zero database queries."""
        guild_id = resolve_guild_id(interaction)
        channel_id = resolve_channel_id(interaction)
        if guild_id is None or channel_id is None:
            return None
        return get_rotation_channel_cache().peek_binding(server_id=guild_id, channel_id=channel_id)

    @staticmethod
    def _resolve_defer_policy(*, interaction: discord.Interaction) -> SlashDeferPolicy:
        command = getattr(interaction, "command", None)
        extras = getattr(command, "extras", None)
        if not isinstance(extras, dict):
            return SlashDeferPolicy.NONE
        raw = extras.get(SLASH_DEFER_POLICY_EXTRA_KEY)
        if not isinstance(raw, SlashDeferPolicy):
            return SlashDeferPolicy.NONE

        match raw:
            case SlashDeferPolicy.PUBLIC | SlashDeferPolicy.EPHEMERAL | SlashDeferPolicy.NONE:
                return raw
            case SlashDeferPolicy.EPHEMERAL_UNLESS_PUBLIC:
                is_public = extract_interaction_option_value(interaction=interaction, option_name="public") is True
                return SlashDeferPolicy.PUBLIC if is_public else SlashDeferPolicy.EPHEMERAL
            case SlashDeferPolicy.PUBLIC_IF_USER:
                user_opt = extract_interaction_option_value(interaction=interaction, option_name="user")
                return SlashDeferPolicy.PUBLIC if user_opt is not None else SlashDeferPolicy.NONE
            case SlashDeferPolicy.EPHEMERAL_IF_USER:
                user_opt = extract_interaction_option_value(interaction=interaction, option_name="user")
                return SlashDeferPolicy.EPHEMERAL if user_opt is not None else SlashDeferPolicy.NONE
            case SlashDeferPolicy.PUBLIC_IN_BOUND_ROTATION:
                binding = GrouchiCommandTree._peek_interaction_channel_binding(interaction=interaction)
                return SlashDeferPolicy.PUBLIC if binding is not None else SlashDeferPolicy.EPHEMERAL
            case SlashDeferPolicy.PUBLIC_IN_RUNNING_ROTATION:
                binding = GrouchiCommandTree._peek_interaction_channel_binding(interaction=interaction)
                return (
                    SlashDeferPolicy.PUBLIC
                    if binding is not None and binding.status is RotationStatus.RUNNING
                    else SlashDeferPolicy.EPHEMERAL
                )
            case _:
                assert_never(raw)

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
                resolve_interaction_command_name(interaction),
                resolve_guild_id(interaction),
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
            raise DatabaseUnavailableCheckFailure("Failed to verify user restriction status.") from err
        except RestrictionVerificationError as err:
            raise RestrictionVerificationCheckFailure("Failed to verify user restriction status.") from err

        if restriction is not None:
            raise UserRestrictedCheckFailure(restriction=restriction)

    async def interaction_check(self, interaction: discord.Interaction, /) -> bool:
        """Global gate run before every application command and autocomplete interaction.

        Enforces server-scoped user restrictions (blocked roles and active timeouts) and, for slash commands
        whose `SlashDeferPolicy` requires it, defers the interaction *before* the restriction lookup so a cold
        cache cannot blow Discord's 3-second response window.

        Autocomplete interactions never raise: a restricted user or a failed lookup records an autocomplete
        metric, answers with an empty choice list, and returns False (fail closed).

        Slash commands raise instead of replying here: `UserRestrictedCheckFailure`,
        `DatabaseUnavailableCheckFailure`, or `RestrictionVerificationCheckFailure` propagate to
        `discord.py`, which dispatches them to `on_error`. The only False return for a slash command is a
        failed early defer (the interaction has already expired, so there is nothing to reply to).

        Returns True when the command may run.
        """
        is_autocomplete = interaction.type is discord.InteractionType.autocomplete
        guild_id = resolve_guild_id(interaction)
        if is_autocomplete:
            try:
                restriction = await check_user_restriction(
                    guild_id=guild_id,
                    user=interaction.user,
                    guild=getattr(interaction, "guild", None),
                    timeout=AUTOCOMPLETE_RESTRICTION_LOOKUP_SECONDS,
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

        # Start the latency timer for slash commands; `on_app_command_completion` / `on_error` pop it.
        self._record_command_start(interaction=interaction)
        if guild_id is None:
            # DMs have no server-scoped restrictions to enforce beyond the lookup itself.
            await self._run_app_command_restriction_check(interaction=interaction, guild_id=None)
            return True

        policy = self._resolve_defer_policy(interaction=interaction)
        # PUBLIC/EPHEMERAL commands defer first, then check restrictions with a bounded cold-start timeout
        # (the deferral buys time; any restriction notice is later sent as a followup by `on_error`).
        # NONE-policy commands (e.g. ones that open a modal) must respond themselves, so they check without deferring.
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

    async def _call(self, interaction: discord.Interaction) -> None:
        """Runs `discord.py`'s interaction dispatch and records autocomplete outcome metrics.

        Slash commands are measured elsewhere (`on_app_command_completion` and `on_error`); this wrapper exists
        because `discord.py` has no completion hook for autocomplete. `interaction.command_failed` (set by
        `discord.py` in `_dispatch_error`) marks interactions whose error already went through `on_error`,
        which records its own metric, so they are skipped here to avoid double counting.
        """
        is_autocomplete = interaction.type is discord.InteractionType.autocomplete
        if is_autocomplete:
            # Reset so the checks below only see failures reported during this dispatch.
            interaction.command_failed = False
        try:
            await super()._call(interaction)
        except app_commands.AppCommandError:
            # Reported via `_dispatch_error` -> `on_error`, which records the metric.
            raise
        except Exception as err:
            # Unexpected exception that escaped `discord.py`'s own handling: record it, then let it propagate.
            if is_autocomplete and getattr(interaction, "command_failed", False) is not True:
                outcome = MetricOutcome.DB_ERROR if is_database_error(exc=err) else MetricOutcome.ERROR
                self._record_autocomplete_metric(interaction=interaction, outcome=outcome)
            raise
        if is_autocomplete and getattr(interaction, "command_failed", False) is not True:
            outcome = get_command_metric_outcome(target=interaction)
            if outcome is None:
                # The handler did not tag an outcome: treat answering the autocomplete as OK, silence as an error.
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
        """Handles errors raised while dispatching an application command or autocomplete interaction.

        Handled by category (checked in this order):
        - `UserRestrictedCheckFailure`: records a RESTRICTED metric and sends the restriction notice.
        - `RestrictionVerificationCheckFailure`: records an ERROR metric and sends the generic error.
        - `DatabaseUnavailableCheckFailure` or a wrapped database error: records a DB_ERROR metric and sends the
          generic error. Only wrapped database errors are logged with a traceback; the check failure was
          already logged where it was raised.
        - Anything else: records REJECTED (check failures and transformer errors, which also count the actor as
          active) or ERROR, then defers to `discord.py`'s default handler, which logs it.

        Autocomplete interactions follow the same classification but always answer with an empty choice list
        instead of a message, and record `cmd.autocomplete.*` metrics (once per interaction) instead of
        `cmd.slash.*`.

        Notices go through `send_deferred_ephemeral_notice`, which uses a followup if the interaction was
        already deferred (see `interaction_check`) and an initial response otherwise.
        """
        guild_id = resolve_guild_id(interaction)
        cmd_name = resolve_interaction_command_name(interaction)
        user_type = resolve_metric_user_type(guild_id=guild_id, user=getattr(interaction, "user", None))
        # Drop the pending timer: latency is only recorded for successful (.ok) completions.
        self.pop_command_duration_ms(interaction=interaction)
        # `CommandInvokeError` and similar wrap the real exception in `.original`.
        original = getattr(error, "original", error)

        if interaction.type is discord.InteractionType.autocomplete:
            if isinstance(error, UserRestrictedCheckFailure):
                self._record_autocomplete_metric(
                    interaction=interaction,
                    outcome=MetricOutcome.RESTRICTED,
                    guild_id=guild_id,
                    cmd_name=cmd_name,
                    user_type=user_type,
                )
                await self._send_empty_autocomplete(interaction=interaction)
                return
            if isinstance(error, RestrictionVerificationCheckFailure):
                self._record_autocomplete_metric(
                    interaction=interaction,
                    outcome=MetricOutcome.ERROR,
                    guild_id=guild_id,
                    cmd_name=cmd_name,
                    user_type=user_type,
                )
                await self._send_empty_autocomplete(interaction=interaction)
                return
            if isinstance(error, DatabaseUnavailableCheckFailure) or is_database_error(exc=original):
                self._record_autocomplete_metric(
                    interaction=interaction,
                    outcome=MetricOutcome.DB_ERROR,
                    guild_id=guild_id,
                    cmd_name=cmd_name,
                    user_type=user_type,
                )
                if not isinstance(error, DatabaseUnavailableCheckFailure):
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

        if isinstance(error, UserRestrictedCheckFailure):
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

        if isinstance(error, RestrictionVerificationCheckFailure):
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
        if isinstance(error, DatabaseUnavailableCheckFailure) or is_database_error(exc=original):
            increment_metric(
                server_id=guild_id,
                metric_key=slash_command_metric_key(command=cmd_name, outcome=MetricOutcome.DB_ERROR),
                user_type=user_type,
            )
            if not isinstance(error, DatabaseUnavailableCheckFailure):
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
            record_actor_if_guild_human(
                guild_id=guild_id,
                user=getattr(interaction, "user", None),
                user_type=user_type,
            )
        await super().on_error(interaction, error)
