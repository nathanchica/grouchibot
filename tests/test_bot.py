import asyncio
import logging
from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import discord
import pytest
from discord import app_commands
from discord.ext import commands
from sqlalchemy.exc import OperationalError

import bot as bot_module
from bot import (
    COMMAND_EDIT_MAX_AGE,
    DAILY_MAINTENANCE_RETRY_SECONDS,
    MAX_UNKNOWN_COMMAND_DISPLAY_LENGTH,
    RESTRICTED_REPLY_DELETE_AFTER_SECONDS,
    DatabaseUnavailableAppError,
    DatabaseUnavailableCommandError,
    GrouchiBot,
    GrouchiCommandTree,
    RestrictionVerificationAppError,
    RestrictionVerificationCommandError,
    UserRestrictedAppError,
    UserRestrictedCommandError,
)
from cogs.config import ConfigCog
from cogs.help import HelpCog
from data.timeout.models import UserTimeout
from handlers.common import mark_mention_command_succeeded
from services.common import COLD_START_RESTRICTION_LOOKUP_SECONDS, UserRestriction
from services.errors import (
    DatabaseUnavailableError,
    RestrictionVerificationError,
    ServerConfigLookupError,
    TimeoutLookupError,
)
from tests.factories import make_server_config, make_user_timeout
from utils.constants import BOT_ACCESS_DENIED_ERROR, GENERIC_ERROR
from utils.idempotency import IdempotencyGuard
from views.common import format_timeout_notice


def _make_interaction(
    *,
    bot: GrouchiBot,
    guild: MagicMock | None = None,
    guild_id: int | None = None,
    user_id: int = 222,
    interaction_type: discord.InteractionType = discord.InteractionType.application_command,
    command: app_commands.Command | None = None,
    response_done: bool = False,
) -> MagicMock:
    interaction = MagicMock(spec=discord.Interaction)
    interaction.client = bot
    interaction.guild = guild
    interaction.guild_id = guild_id
    interaction.user = MagicMock(spec=discord.Member)
    interaction.user.id = user_id
    interaction.type = interaction_type
    interaction.command = command
    interaction.response = MagicMock()
    interaction.response.is_done = MagicMock(return_value=response_done)
    interaction.response.send_message = AsyncMock()
    interaction.response.autocomplete = AsyncMock()
    interaction.followup = MagicMock()
    interaction.followup.send = AsyncMock()
    return interaction


def _make_timeout(*, expires_at: datetime | None = None) -> UserTimeout:
    return make_user_timeout(
        server_id=111,
        user_id=222,
        moderator_id=333,
        expires_at=expires_at or datetime(2026, 12, 1, 15, 30, 0, tzinfo=UTC),
    )


def _make_guild(*, guild_id: int = 111) -> MagicMock:
    guild = MagicMock(spec=discord.Guild)
    guild.id = guild_id
    guild.me = MagicMock(spec=discord.Member)
    guild.me.display_name = "grouchibot"
    return guild


def _make_context(
    *,
    guild: MagicMock | None = None,
    author_id: int | None = 222,
    invoked_with: object = "unknowncmd",
) -> MagicMock:
    ctx = MagicMock(spec=commands.Context)
    ctx.guild = guild
    if author_id is None:
        ctx.author = None
    else:
        ctx.author = MagicMock(spec=discord.Member)
        ctx.author.id = author_id
    ctx.channel = MagicMock(id=555)
    ctx.command = None
    ctx.invoked_with = invoked_with
    ctx.reply = AsyncMock()
    return ctx


def test_grouchibot_initialization_configures_tree_and_global_check():
    bot = GrouchiBot(connect_db=False)

    assert isinstance(bot.tree, GrouchiCommandTree)
    assert bot.help_command is None
    assert bot.strip_after_prefix is True
    assert bot.case_insensitive is True
    assert bot.connect_db is False
    assert bot.enable_error_alerts is False
    assert bot.error_alert_handler is None
    assert isinstance(bot.mention_idempotency, IdempotencyGuard)
    assert bot._check_user_not_restricted in bot._checks

    bot_with_alerts = GrouchiBot(connect_db=True)
    assert bot_with_alerts.enable_error_alerts is True
    assert bot_with_alerts.error_alert_handler is None


@pytest.mark.parametrize(
    ("guild_id_attr", "raw_guild_id", "expected"),
    [
        (111, 999, 111),
        (None, 222, 222),
        (None, True, None),
        (None, "222", None),
        (None, None, None),
    ],
)
def test_command_tree_resolve_guild_id(guild_id_attr: int | None, raw_guild_id: object, expected: int | None):
    interaction = MagicMock(spec=discord.Interaction)
    if guild_id_attr is None:
        interaction.guild = None
    else:
        interaction.guild = MagicMock(spec=discord.Guild)
        interaction.guild.id = guild_id_attr
    interaction.guild_id = raw_guild_id

    assert GrouchiCommandTree._resolve_guild_id(interaction) == expected


async def test_command_tree_interaction_check_allows_blocks_and_handles_autocomplete():
    bot = GrouchiBot(connect_db=False)
    guild = _make_guild()
    active_timeout = _make_timeout()
    timeout_restriction = UserRestriction.timeout(expires_at=active_timeout.expires_at)
    blocked_restriction = UserRestriction.blocked_role()

    # Allowed when unrestricted
    app_interaction = _make_interaction(bot=bot, guild=guild, user_id=222)
    with patch("bot.check_user_restriction", new=AsyncMock(return_value=None)) as mock_check:
        assert await bot.tree.interaction_check(app_interaction) is True
    mock_check.assert_awaited_once_with(guild_id=111, user=app_interaction.user, guild=guild)

    # Uncached guild falls back to guild_id; DM passes guild_id=None
    dm_interaction = _make_interaction(bot=bot, guild=None, guild_id=None, user_id=222)
    with patch("bot.check_user_restriction", new=AsyncMock(return_value=None)) as mock_check:
        assert await bot.tree.interaction_check(dm_interaction) is True
    mock_check.assert_awaited_once_with(guild_id=None, user=dm_interaction.user, guild=None)

    # Timed out application command raises UserRestrictedAppError
    uncached_interaction = _make_interaction(bot=bot, guild=None, guild_id=333, user_id=222)
    with (
        patch("bot.check_user_restriction", new=AsyncMock(return_value=timeout_restriction)) as mock_check,
        pytest.raises(UserRestrictedAppError) as exc_info,
    ):
        await bot.tree.interaction_check(uncached_interaction)
    assert exc_info.value.restriction == timeout_restriction
    mock_check.assert_awaited_once_with(guild_id=333, user=uncached_interaction.user, guild=None)

    # Blocked role application command raises UserRestrictedAppError
    with (
        patch("bot.check_user_restriction", new=AsyncMock(return_value=blocked_restriction)),
        pytest.raises(UserRestrictedAppError) as blocked_exc,
    ):
        await bot.tree.interaction_check(app_interaction)
    assert blocked_exc.value.restriction == blocked_restriction

    # Restricted autocomplete responds with empty list and returns False (swallowing HTTPException)
    ac_interaction = _make_interaction(
        bot=bot,
        guild=guild,
        interaction_type=discord.InteractionType.autocomplete,
    )
    for restriction in (timeout_restriction, blocked_restriction):
        ac_interaction.response.autocomplete.reset_mock()
        with patch("bot.check_user_restriction", new=AsyncMock(return_value=restriction)):
            assert await bot.tree.interaction_check(ac_interaction) is False
        ac_interaction.response.autocomplete.assert_awaited_once_with([])

    ac_interaction.response.autocomplete = AsyncMock(
        side_effect=discord.HTTPException(MagicMock(status=400), "expired")
    )
    with patch("bot.check_user_restriction", new=AsyncMock(return_value=timeout_restriction)):
        assert await bot.tree.interaction_check(ac_interaction) is False

    # Lookup / verification error fails closed: DatabaseUnavailableAppError or RestrictionVerificationAppError
    # for commands, empty list for autocomplete
    for lookup_err, expected_exc in (
        (TimeoutLookupError("db down"), DatabaseUnavailableAppError),
        (ServerConfigLookupError("cfg down"), DatabaseUnavailableAppError),
        (RestrictionVerificationError("fetch failed"), RestrictionVerificationAppError),
    ):
        with (
            patch("bot.check_user_restriction", new=AsyncMock(side_effect=lookup_err)),
            pytest.raises(expected_exc),
        ):
            await bot.tree.interaction_check(app_interaction)

        ac_err_interaction = _make_interaction(
            bot=bot,
            guild=guild,
            interaction_type=discord.InteractionType.autocomplete,
        )
        with patch("bot.check_user_restriction", new=AsyncMock(side_effect=lookup_err)):
            assert await bot.tree.interaction_check(ac_err_interaction) is False
        ac_err_interaction.response.autocomplete.assert_awaited_once_with([])


async def test_command_tree_on_error_routes_restrictions_db_errors_and_other_errors(caplog: pytest.LogCaptureFixture):
    bot = GrouchiBot(connect_db=False)
    guild = _make_guild()
    expires_at = datetime(2026, 12, 1, 15, 30, 0, tzinfo=UTC)
    timeout_restriction = UserRestriction.timeout(expires_at=expires_at)

    # Timeout error before response.is_done() -> ephemeral response
    interaction = _make_interaction(bot=bot, guild=guild, response_done=False)
    await bot.tree.on_error(interaction, UserRestrictedAppError(restriction=timeout_restriction))
    interaction.response.send_message.assert_awaited_once_with(
        format_timeout_notice(expires_at=expires_at),
        ephemeral=True,
    )

    # Blocked role error before response.is_done() -> generic ephemeral denial
    blocked_interaction = _make_interaction(bot=bot, guild=guild, response_done=False)
    await bot.tree.on_error(blocked_interaction, UserRestrictedAppError(restriction=UserRestriction.blocked_role()))
    blocked_interaction.response.send_message.assert_awaited_once_with(
        BOT_ACCESS_DENIED_ERROR,
        ephemeral=True,
    )

    # Timeout error after response.is_done() -> followup
    done_interaction = _make_interaction(bot=bot, guild=guild, response_done=True)
    await bot.tree.on_error(done_interaction, UserRestrictedAppError(restriction=timeout_restriction))
    done_interaction.followup.send.assert_awaited_once_with(
        format_timeout_notice(expires_at=expires_at),
        ephemeral=True,
    )

    # DatabaseUnavailableAppError or RestrictionVerificationAppError -> generic ephemeral error without traceback log
    for app_err in (
        DatabaseUnavailableAppError("lookup failed"),
        RestrictionVerificationAppError("member fetch failed"),
    ):
        err_interaction = _make_interaction(bot=bot, guild=guild)
        with caplog.at_level(logging.ERROR, logger="grouchibot"):
            await bot.tree.on_error(err_interaction, app_err)
        err_interaction.response.send_message.assert_awaited_once_with(GENERIC_ERROR, ephemeral=True)
        assert caplog.records == []

    # Wrapped DB error -> logs exception + generic ephemeral error
    cmd = MagicMock(spec=app_commands.Command)
    cmd.name = "check"
    cmd.qualified_name = "fame check"
    invoke_interaction = _make_interaction(bot=bot, guild=guild, command=cmd, response_done=True)
    invoke_err = app_commands.CommandInvokeError(cmd, OperationalError("SELECT 1", {}, Exception("unreachable")))
    with caplog.at_level(logging.ERROR, logger="grouchibot"):
        await bot.tree.on_error(invoke_interaction, invoke_err)
    invoke_interaction.followup.send.assert_awaited_once_with(GENERIC_ERROR, ephemeral=True)
    assert any("Database error during app command 'fame check' in server 111" in rec.message for rec in caplog.records)

    # Other app errors delegate to super().on_error
    other_interaction = _make_interaction(bot=bot, guild=guild)
    other_err = app_commands.CheckFailure("other")
    with patch.object(app_commands.CommandTree, "on_error", new=AsyncMock()) as mock_super:
        await bot.tree.on_error(other_interaction, other_err)
    mock_super.assert_awaited_once_with(other_interaction, other_err)


async def test_check_user_not_restricted_paths():
    bot = GrouchiBot(connect_db=False)

    # Missing guild or author skips DB lookup
    with patch("bot.check_user_restriction", new=AsyncMock()) as mock_check:
        assert await bot._check_user_not_restricted(_make_context(guild=None, author_id=222)) is True
        assert await bot._check_user_not_restricted(_make_context(guild=_make_guild(), author_id=None)) is True
    mock_check.assert_not_awaited()

    guild = _make_guild()
    ctx = _make_context(guild=guild, author_id=222)

    with patch("bot.check_user_restriction", new=AsyncMock(return_value=None)) as mock_check:
        assert await bot._check_user_not_restricted(ctx) is True
    mock_check.assert_awaited_once_with(
        guild_id=111,
        user=ctx.author,
        guild=guild,
        refresh_member=False,
        timeout=COLD_START_RESTRICTION_LOOKUP_SECONDS,
    )

    edited_ctx = _make_context(guild=guild, author_id=222)
    edited_ctx.message = MagicMock(spec=discord.Message, edited_at=datetime.now(UTC))
    with patch("bot.check_user_restriction", new=AsyncMock(return_value=None)) as mock_check:
        assert await bot._check_user_not_restricted(edited_ctx) is True
    mock_check.assert_awaited_once_with(
        guild_id=111,
        user=edited_ctx.author,
        guild=guild,
        refresh_member=True,
        timeout=COLD_START_RESTRICTION_LOOKUP_SECONDS,
    )

    timeout = _make_timeout()
    timeout_restriction = UserRestriction.timeout(expires_at=timeout.expires_at)
    with (
        patch("bot.check_user_restriction", new=AsyncMock(return_value=timeout_restriction)),
        pytest.raises(UserRestrictedCommandError) as exc_info,
    ):
        await bot._check_user_not_restricted(ctx)
    assert exc_info.value.restriction == timeout_restriction

    blocked_restriction = UserRestriction.blocked_role()
    with (
        patch("bot.check_user_restriction", new=AsyncMock(return_value=blocked_restriction)),
        pytest.raises(UserRestrictedCommandError) as blocked_exc,
    ):
        await bot._check_user_not_restricted(ctx)
    assert blocked_exc.value.restriction == blocked_restriction

    for lookup_err, expected_exc in (
        (TimeoutLookupError("db down"), DatabaseUnavailableCommandError),
        (ServerConfigLookupError("cfg down"), DatabaseUnavailableCommandError),
        (RestrictionVerificationError("fetch failed"), RestrictionVerificationCommandError),
    ):
        with (
            patch("bot.check_user_restriction", new=AsyncMock(side_effect=lookup_err)),
            pytest.raises(expected_exc),
        ):
            await bot._check_user_not_restricted(ctx)


async def test_setup_hook_connect_db_false_loads_only_non_private_py_cogs():
    bot = GrouchiBot(connect_db=False)

    with (
        patch("bot.require_alert_webhook_url") as mock_require_webhook,
        patch("bot.init_client") as mock_init_client,
        patch("bot.ping_database") as mock_ping,
        patch("bot.os.listdir", return_value=["_admin.py", "README.md", "config.py", "fame.py"]),
        patch.object(bot, "load_extension", new=AsyncMock()) as mock_load_ext,
    ):
        await bot.setup_hook()

    mock_require_webhook.assert_not_called()
    mock_init_client.assert_not_called()
    mock_ping.assert_not_awaited()
    assert bot.error_alert_handler is None
    assert [call.args[0] for call in mock_load_ext.await_args_list] == ["cogs.config", "cogs.fame"]


async def test_setup_hook_connect_db_true_validates_database_and_propagates_cog_errors():
    bot = GrouchiBot(connect_db=True)
    webhook_url = "https://discord.com/api/webhooks/123456/token"

    # Missing/invalid ALERT_WEBHOOK_URL fails fast before DB or cogs
    with (
        patch("bot.require_alert_webhook_url", side_effect=ValueError("ALERT_WEBHOOK_URL is missing or invalid")),
        patch("bot.init_client") as mock_init_client,
        patch.object(bot, "load_extension", new=AsyncMock()) as mock_load_ext,
        pytest.raises(ValueError, match="ALERT_WEBHOOK_URL is missing or invalid"),
    ):
        await bot.setup_hook()
    mock_init_client.assert_not_called()
    mock_load_ext.assert_not_awaited()
    assert bot.error_alert_handler is None

    # Unconfigured DATABASE_URL fails fast
    with (
        patch("bot.require_alert_webhook_url", return_value=webhook_url),
        patch("bot.is_configured_database_url", return_value=False),
        patch("bot.init_client") as mock_init_client,
        patch.object(bot, "load_extension", new=AsyncMock()) as mock_load_ext,
        pytest.raises(ValueError, match="DATABASE_URL is missing or not set"),
    ):
        await bot.setup_hook()
    mock_init_client.assert_not_called()
    mock_load_ext.assert_not_awaited()
    assert bot.error_alert_handler is None

    # Ping failure aborts cog loading without starting error alerter
    with (
        patch("bot.require_alert_webhook_url", return_value=webhook_url),
        patch("bot.is_configured_database_url", return_value=True),
        patch("bot.init_client") as mock_init_client,
        patch("bot.ping_database", new=AsyncMock(side_effect=RuntimeError("ping failed"))),
        patch.object(bot, "load_extension", new=AsyncMock()) as mock_load_ext,
        pytest.raises(RuntimeError, match="ping failed"),
    ):
        await bot.setup_hook()
    mock_init_client.assert_called_once_with()
    mock_load_ext.assert_not_awaited()
    assert bot.error_alert_handler is None

    # Cog load failure propagates without starting error alerter
    with (
        patch("bot.require_alert_webhook_url", return_value=webhook_url),
        patch("bot.is_configured_database_url", return_value=True),
        patch("bot.init_client"),
        patch("bot.ping_database", new=AsyncMock()),
        patch("bot.os.listdir", return_value=["config.py"]),
        patch.object(bot, "load_extension", new=AsyncMock(side_effect=RuntimeError("bad cog"))),
        pytest.raises(RuntimeError, match="bad cog"),
    ):
        await bot.setup_hook()
    assert bot.error_alert_handler is None


async def test_setup_hook_and_close_manage_db_lifecycle():
    webhook_url = "https://discord.com/api/webhooks/123456/token"
    mock_handler = MagicMock()
    mock_handler.start = MagicMock()
    mock_handler.aclose = AsyncMock()

    bot_with_db = GrouchiBot(connect_db=True)
    with (
        patch("bot.require_alert_webhook_url", return_value=webhook_url) as mock_require_webhook,
        patch("bot.DiscordErrorAlertHandler", return_value=mock_handler) as mock_handler_cls,
        patch("bot.is_configured_database_url", return_value=True),
        patch("bot.init_client") as mock_init_client,
        patch("bot.ping_database", new=AsyncMock()) as mock_ping,
        patch("bot.os.listdir", return_value=["time.py"]),
        patch.object(bot_with_db, "load_extension", new=AsyncMock()) as mock_load_ext,
    ):
        await bot_with_db.setup_hook()
    mock_require_webhook.assert_called_once_with()
    mock_handler_cls.assert_called_once_with(webhook_url=webhook_url)
    mock_handler.start.assert_called_once_with()
    mock_init_client.assert_called_once_with()
    mock_ping.assert_awaited_once_with()
    mock_load_ext.assert_awaited_once_with("cogs.time")
    assert bot_with_db.error_alert_handler is mock_handler

    with (
        patch("bot.close_client", new=AsyncMock()) as mock_close_client,
        patch("bot.close_classicrank_client", new=AsyncMock()) as mock_close_classicrank,
    ):
        await bot_with_db.close()
    mock_handler.aclose.assert_awaited_once_with()
    mock_close_classicrank.assert_awaited_once_with()
    mock_close_client.assert_awaited_once_with()
    assert bot_with_db.error_alert_handler is None

    bot_no_db = GrouchiBot(connect_db=False)
    with (
        patch("bot.close_client", new=AsyncMock()) as mock_close_client,
        patch("bot.close_classicrank_client", new=AsyncMock()) as mock_close_classicrank,
    ):
        await bot_no_db.close()
    mock_close_classicrank.assert_awaited_once_with()
    mock_close_client.assert_not_awaited()


async def test_close_still_closes_client_and_clears_state_when_alert_handler_aclose_raises():
    bot = GrouchiBot(connect_db=True)
    failing_handler = MagicMock()
    failing_handler.aclose = AsyncMock(side_effect=RuntimeError("alert close failed"))
    bot.error_alert_handler = failing_handler

    with (
        patch("bot.close_client", new=AsyncMock()) as mock_close_client,
        patch("bot.close_classicrank_client", new=AsyncMock()) as mock_close_classicrank,
        pytest.raises(RuntimeError, match="alert close failed"),
    ):
        await bot.close()

    failing_handler.aclose.assert_awaited_once_with()
    mock_close_classicrank.assert_awaited_once_with()
    mock_close_client.assert_awaited_once_with()
    assert bot.error_alert_handler is None


async def test_daily_snapshot_and_maintenance_consolidates_availability_sweep_and_handles_guards(
    caplog: pytest.LogCaptureFixture,
):
    day = date(2026, 12, 11)
    curr_time = datetime(2026, 12, 11, 0, 5, 0, tzinfo=UTC)

    # 1. Bot not ready -> capture_bot_guild_snapshots returns None -> skips availability sweep
    bot = GrouchiBot(connect_db=True)
    with (
        patch("bot.capture_bot_guild_snapshots", new=AsyncMock(return_value=None)) as mock_snapshot,
        patch("bot.is_client_initialized", return_value=True),
        patch("bot.sweep_expired_special_availability", new=AsyncMock()) as mock_sweep,
    ):
        result = await bot._run_daily_snapshot_and_maintenance(day=day, curr_time=curr_time)
    assert result is None
    mock_snapshot.assert_awaited_once_with(bot=bot, day=day, curr_time=curr_time)
    mock_sweep.assert_not_awaited()

    # 2. connect_db=False or uninitialized DB client -> captures snapshot count, skips availability sweep
    bot_no_db = GrouchiBot(connect_db=False)
    with (
        patch("bot.capture_bot_guild_snapshots", new=AsyncMock(return_value=3)) as mock_snapshot,
        patch("bot.is_client_initialized", return_value=True),
        patch("bot.sweep_expired_special_availability", new=AsyncMock()) as mock_sweep,
    ):
        assert await bot_no_db._run_daily_snapshot_and_maintenance(day=day, curr_time=curr_time) == 3
    mock_snapshot.assert_awaited_once_with(bot=bot_no_db, day=day, curr_time=curr_time)
    mock_sweep.assert_not_awaited()

    with (
        patch("bot.capture_bot_guild_snapshots", new=AsyncMock(return_value=3)) as mock_snapshot,
        patch("bot.is_client_initialized", return_value=False),
        patch("bot.sweep_expired_special_availability", new=AsyncMock()) as mock_sweep,
    ):
        assert await bot._run_daily_snapshot_and_maintenance(day=day, curr_time=curr_time) == 3
    mock_snapshot.assert_awaited_once_with(bot=bot, day=day, curr_time=curr_time)
    mock_sweep.assert_not_awaited()

    # 3. Ready and DB initialized -> runs snapshot then availability sweep in order
    call_order: list[str] = []

    async def _snapshot_side_effect(**_kwargs) -> int:
        call_order.append("snapshot")
        return 4

    async def _sweep_side_effect(**_kwargs) -> MagicMock:
        call_order.append("sweep")
        return MagicMock()

    with (
        patch("bot.capture_bot_guild_snapshots", new=AsyncMock(side_effect=_snapshot_side_effect)) as mock_snapshot,
        patch("bot.is_client_initialized", return_value=True),
        patch("bot.sweep_expired_special_availability", new=AsyncMock(side_effect=_sweep_side_effect)) as mock_sweep,
    ):
        assert await bot._run_daily_snapshot_and_maintenance(day=day, curr_time=curr_time) == 4
    assert call_order == ["snapshot", "sweep"]
    mock_snapshot.assert_awaited_once_with(bot=bot, day=day, curr_time=curr_time)
    mock_sweep.assert_awaited_once_with(now=curr_time)

    # 4. Sweep failure is logged and suppressed so daily snapshot still completes
    with (
        caplog.at_level(logging.ERROR, logger="grouchibot"),
        patch("bot.capture_bot_guild_snapshots", new=AsyncMock(return_value=2)),
        patch("bot.is_client_initialized", return_value=True),
        patch("bot.sweep_expired_special_availability", new=AsyncMock(side_effect=RuntimeError("sweep failed"))),
    ):
        assert await bot._run_daily_snapshot_and_maintenance(day=day, curr_time=curr_time) == 2
    assert any("Background availability override expiration sweep failed" in rec.message for rec in caplog.records)

    # 5. Snapshot failure propagates without running sweep (MetricsCollector retries both together)
    with (
        patch("bot.capture_bot_guild_snapshots", new=AsyncMock(side_effect=RuntimeError("db down"))),
        patch("bot.is_client_initialized", return_value=True),
        patch("bot.sweep_expired_special_availability", new=AsyncMock()) as mock_sweep,
        pytest.raises(RuntimeError, match="db down"),
    ):
        await bot._run_daily_snapshot_and_maintenance(day=day, curr_time=curr_time)
    mock_sweep.assert_not_awaited()


async def test_setup_hook_daily_snapshot_flushes_swept_and_passive_metrics_in_single_wake():
    from data.metrics.constants import GLOBAL_METRIC_SERVER_ID, MetricName, MetricUserType
    from data.metrics.types import FlushUsageMetricsResult
    from utils.metrics import increment_metric

    async def _sweep_and_record(*, now: datetime) -> MagicMock:
        assert now.tzinfo is UTC
        increment_metric(
            server_id=GLOBAL_METRIC_SERVER_ID,
            metric_key=MetricName.USER_AVAILABILITY_OVERRIDES_EXPIRED_SWEPT,
            user_type=MetricUserType.SYSTEM,
            delta=3,
        )
        return MagicMock()

    bot = GrouchiBot(connect_db=True, enable_error_alerts=False, enable_metrics=True)
    mock_snapshot = AsyncMock(return_value=2)
    mock_flush = AsyncMock(return_value=FlushUsageMetricsResult(0, 0))
    mock_sweep = AsyncMock(side_effect=_sweep_and_record)

    with (
        patch("bot.is_configured_database_url", return_value=True),
        patch("bot.init_client"),
        patch("bot.ping_database", new=AsyncMock()),
        patch("bot.os.listdir", return_value=[]),
        patch("bot.close_client", new=AsyncMock()),
        patch("bot.close_classicrank_client", new=AsyncMock()),
        patch("bot.is_client_initialized", return_value=True),
        patch("bot.capture_bot_guild_snapshots", new=mock_snapshot),
        patch("bot.flush_usage_metrics", new=mock_flush),
        patch("bot.sweep_expired_special_availability", new=mock_sweep),
    ):
        try:
            await bot.setup_hook()
            assert bot.metrics_collector is not None

            increment_metric(
                server_id=123,
                metric_key=MetricName.REACTION_FAST_PATH_DROPPED,
                user_type=MetricUserType.SYSTEM,
            )

            captured = await bot.metrics_collector.capture_snapshot_if_due()
            assert captured is True
            mock_snapshot.assert_awaited_once()
            mock_sweep.assert_awaited_once()
            assert mock_sweep.await_args.kwargs["now"] == mock_snapshot.await_args.kwargs["curr_time"]

            mock_flush.assert_awaited_once()
            counters = mock_flush.await_args.kwargs["counters"]
            counter_map = {(c.server_id, c.metric_key, c.user_type): c.delta for c in counters}
            assert (
                counter_map[
                    (
                        GLOBAL_METRIC_SERVER_ID,
                        MetricName.USER_AVAILABILITY_OVERRIDES_EXPIRED_SWEPT,
                        MetricUserType.SYSTEM,
                    )
                ]
                == 3
            )
            assert counter_map[(123, MetricName.REACTION_FAST_PATH_DROPPED, MetricUserType.SYSTEM)] == 1
        finally:
            await bot.close()

    assert mock_flush.await_count == 1


async def test_daily_availability_maintenance_fallback_loop_schedule_and_retry(
    caplog: pytest.LogCaptureFixture,
):
    bot = GrouchiBot(connect_db=True, enable_error_alerts=False, enable_metrics=False)

    timestamps = iter(
        [
            datetime(2026, 12, 11, 10, 0, 0, tzinfo=UTC),
            datetime(2026, 12, 11, 10, 0, 0, tzinfo=UTC),
            datetime(2026, 12, 12, 0, 0, 1, tzinfo=UTC),
            datetime(2026, 12, 12, 0, 0, 1, tzinfo=UTC),
            datetime(2026, 12, 12, 1, 0, 1, tzinfo=UTC),
            datetime(2026, 12, 12, 1, 0, 1, tzinfo=UTC),
        ]
    )
    sleep_delays: list[float] = []

    async def _sleep_side_effect(delay: float) -> None:
        sleep_delays.append(delay)
        if len(sleep_delays) == 3:
            raise asyncio.CancelledError

    sweep_outcomes = iter([MagicMock(), RuntimeError("db down"), MagicMock()])

    async def _sweep_side_effect(*, now: datetime) -> MagicMock:
        assert now.tzinfo is UTC
        outcome = next(sweep_outcomes)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    with (
        caplog.at_level(logging.ERROR, logger="grouchibot"),
        patch("bot._utc_now", side_effect=lambda: next(timestamps)),
        patch("bot.is_client_initialized", return_value=True),
        patch("bot.sweep_expired_special_availability", new=AsyncMock(side_effect=_sweep_side_effect)),
        patch("bot._sleep", new=AsyncMock(side_effect=_sleep_side_effect)),
        pytest.raises(asyncio.CancelledError),
    ):
        await bot._daily_availability_maintenance_loop()

    assert sleep_delays == [50401.0, DAILY_MAINTENANCE_RETRY_SECONDS, 82800.0]
    assert any("Background availability override expiration sweep failed" in rec.message for rec in caplog.records)

    # Failure near midnight caps retry delay at time until 00:00:01 UTC rather than sleeping full retry interval.
    near_midnight_timestamps = iter(
        [
            datetime(2026, 12, 12, 23, 45, 0, tzinfo=UTC),
            datetime(2026, 12, 12, 23, 45, 0, tzinfo=UTC),
        ]
    )
    near_midnight_delays: list[float] = []

    async def _stop_after_sleep(delay: float) -> None:
        near_midnight_delays.append(delay)
        raise asyncio.CancelledError

    with (
        patch("bot._utc_now", side_effect=lambda: next(near_midnight_timestamps)),
        patch("bot.is_client_initialized", return_value=True),
        patch("bot.sweep_expired_special_availability", new=AsyncMock(side_effect=RuntimeError("db still down"))),
        patch("bot._sleep", new=AsyncMock(side_effect=_stop_after_sleep)),
        pytest.raises(asyncio.CancelledError),
    ):
        await bot._daily_availability_maintenance_loop()

    assert near_midnight_delays == [901.0]

    # Best-effort preload failures after a successful sweep still sleep until next UTC day (no hourly Neon wakes).
    preload_fail_timestamps = iter(
        [
            datetime(2026, 12, 11, 10, 0, 0, tzinfo=UTC),
            datetime(2026, 12, 11, 10, 0, 0, tzinfo=UTC),
        ]
    )
    preload_fail_delays: list[float] = []

    async def _stop_after_preload_fail_sleep(delay: float) -> None:
        preload_fail_delays.append(delay)
        raise asyncio.CancelledError

    with (
        patch("bot._utc_now", side_effect=lambda: next(preload_fail_timestamps)),
        patch("bot.is_client_initialized", return_value=True),
        patch.object(GrouchiBot, "guilds", new_callable=PropertyMock, return_value=[_make_guild(guild_id=111)]),
        patch("bot.sweep_expired_special_availability", new=AsyncMock()),
        patch("bot.preload_server_configs_cache", new=AsyncMock(side_effect=RuntimeError("preload down"))),
        patch("bot.preload_server_timeouts_cache", new=AsyncMock(return_value=1)),
        patch("bot._sleep", new=AsyncMock(side_effect=_stop_after_preload_fail_sleep)),
        pytest.raises(asyncio.CancelledError),
    ):
        await bot._daily_availability_maintenance_loop()

    assert preload_fail_delays == [50401.0]


async def test_on_ready_schedules_fallback_availability_maintenance_only_when_metrics_disabled():
    fake_user = MagicMock(id=999)
    fake_user.__str__ = MagicMock(return_value="GrouchiBot#0001")

    # 1. connect_db=True, enable_metrics=False -> starts single fallback loop and cancels it on close()
    bot = GrouchiBot(connect_db=True, enable_error_alerts=False, enable_metrics=False)
    sweep_ran = asyncio.Event()
    sleep_blocker = asyncio.Event()

    async def _sweep_once(*, now: datetime) -> MagicMock:
        assert now.tzinfo is UTC
        sweep_ran.set()
        return MagicMock()

    async def _block_sleep(_delay: float) -> None:
        await sleep_blocker.wait()

    mock_sweep = AsyncMock(side_effect=_sweep_once)

    with (
        patch.object(GrouchiBot, "user", new_callable=PropertyMock, return_value=fake_user),
        patch("bot.is_client_initialized", return_value=True),
        patch("bot.sweep_expired_special_availability", new=mock_sweep),
        patch("bot._sleep", new=AsyncMock(side_effect=_block_sleep)),
        patch("bot.close_client", new=AsyncMock()),
        patch("bot.close_classicrank_client", new=AsyncMock()),
    ):
        try:
            await bot.on_ready()
            await asyncio.wait_for(sweep_ran.wait(), timeout=2.0)

            task = bot._daily_availability_maintenance_task
            assert task is not None
            assert task in bot._background_tasks
            assert not task.done()
            assert mock_sweep.await_count == 1

            # Subsequent reconnect on_ready does not spawn a duplicate maintenance task
            await bot.on_ready()
            assert bot._daily_availability_maintenance_task is task
            assert mock_sweep.await_count == 1
        finally:
            await bot.close()

        assert task.done()
        assert bot._daily_availability_maintenance_task is None
        assert len(bot._background_tasks) == 0

    # 2. connect_db=False, enable_metrics=False -> schedules nothing
    bot_no_db = GrouchiBot(connect_db=False, enable_error_alerts=False, enable_metrics=False)
    with (
        patch.object(GrouchiBot, "user", new_callable=PropertyMock, return_value=fake_user),
        patch("bot.sweep_expired_special_availability", new=AsyncMock()) as mock_no_db_sweep,
    ):
        await bot_no_db.on_ready()
    assert bot_no_db._daily_availability_maintenance_task is None
    assert len(bot_no_db._background_tasks) == 0
    mock_no_db_sweep.assert_not_awaited()

    # 3. enable_metrics=True with MetricsCollector -> delegates to snapshot_fn instead of fallback loop
    bot_metrics = GrouchiBot(connect_db=True, enable_error_alerts=False, enable_metrics=True)
    collector = MagicMock()
    collector.capture_snapshot_if_due = AsyncMock(return_value=True)
    bot_metrics.metrics_collector = collector
    with patch.object(GrouchiBot, "user", new_callable=PropertyMock, return_value=fake_user):
        await bot_metrics.on_ready()
        await asyncio.gather(*list(bot_metrics._background_tasks))
    collector.capture_snapshot_if_due.assert_awaited_once_with()
    assert bot_metrics._daily_availability_maintenance_task is None


async def test_on_message_edit_filters_bots_unchanged_stale_and_processes_recent_edits():
    bot = GrouchiBot(connect_db=False)

    def make_msg(
        *,
        content: str = "hi",
        attachment_ids: tuple[int, ...] = (),
        created_at: datetime | None = None,
        is_bot: bool = False,
    ) -> MagicMock:
        msg = MagicMock(spec=discord.Message)
        msg.content = content
        msg.author = MagicMock(spec=discord.Member)
        msg.author.bot = is_bot
        msg.attachments = [MagicMock(id=att_id) for att_id in attachment_ids]
        msg.created_at = created_at if created_at is not None else datetime.now(UTC)
        return msg

    with patch.object(bot, "process_commands", new=AsyncMock()) as mock_process:
        # Bot edits ignored
        await bot.on_message_edit(make_msg(), make_msg(content="edited", is_bot=True))
        mock_process.assert_not_awaited()

        # Unchanged content & attachments (e.g. embed unfurl) ignored
        await bot.on_message_edit(
            make_msg(content="same", attachment_ids=(1, 2)),
            make_msg(content="same", attachment_ids=(1, 2)),
        )
        mock_process.assert_not_awaited()

        # Stale edit (> COMMAND_EDIT_MAX_AGE) ignored
        stale_time = datetime.now(UTC) - COMMAND_EDIT_MAX_AGE - timedelta(seconds=1)
        await bot.on_message_edit(
            make_msg(content="before"),
            make_msg(content="after", created_at=stale_time),
        )
        mock_process.assert_not_awaited()

        # Recent content edit re-processed
        edited = make_msg(content="after", created_at=datetime.now(UTC) - timedelta(minutes=5))
        await bot.on_message_edit(make_msg(content="before"), edited)
        mock_process.assert_awaited_once_with(edited)

        # Naive UTC timestamp within 15 minutes and attachment change re-processed
        mock_process.reset_mock()
        naive_recent = (datetime.now(UTC) - timedelta(minutes=2)).replace(tzinfo=None)
        att_changed = make_msg(content="same", attachment_ids=(99,), created_at=naive_recent)
        await bot.on_message_edit(make_msg(content="same", attachment_ids=()), att_changed)
        mock_process.assert_awaited_once_with(att_changed)


async def test_on_command_error_handles_timeouts_db_errors_command_not_found_and_fallback(
    caplog: pytest.LogCaptureFixture,
):
    bot = GrouchiBot(connect_db=False)
    guild = _make_guild()
    expires_at = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)
    timeout_restriction = UserRestriction.timeout(expires_at=expires_at)

    # UserRestrictedCommandError (timeout) -> non-pinging auto-deleting notice
    timeout_ctx = _make_context(guild=guild)
    await bot.on_command_error(timeout_ctx, UserRestrictedCommandError(restriction=timeout_restriction))
    timeout_ctx.reply.assert_awaited_once()
    assert timeout_ctx.reply.await_args.args == (format_timeout_notice(expires_at=expires_at),)
    assert timeout_ctx.reply.await_args.kwargs["mention_author"] is False
    assert timeout_ctx.reply.await_args.kwargs["delete_after"] == RESTRICTED_REPLY_DELETE_AFTER_SECONDS

    # UserRestrictedCommandError (blocked role) -> generic non-pinging auto-deleting notice
    blocked_ctx = _make_context(guild=guild)
    await bot.on_command_error(blocked_ctx, UserRestrictedCommandError(restriction=UserRestriction.blocked_role()))
    blocked_ctx.reply.assert_awaited_once()
    assert blocked_ctx.reply.await_args.args == (BOT_ACCESS_DENIED_ERROR,)
    assert blocked_ctx.reply.await_args.kwargs["mention_author"] is False
    assert blocked_ctx.reply.await_args.kwargs["delete_after"] == RESTRICTED_REPLY_DELETE_AFTER_SECONDS

    # DatabaseUnavailableCommandError / RestrictionVerificationCommandError -> generic error without extra traceback log
    for cmd_err in (
        DatabaseUnavailableCommandError("down"),
        RestrictionVerificationCommandError("fetch failed"),
    ):
        err_ctx = _make_context(guild=guild)
        with caplog.at_level(logging.ERROR, logger="grouchibot"):
            await bot.on_command_error(err_ctx, cmd_err)
        assert err_ctx.reply.await_args.args == (GENERIC_ERROR,)
        assert caplog.records == []

    # Wrapped DB error -> logs exception and replies generic error
    cmd_ctx = _make_context(guild=guild)
    cmd_ctx.command = MagicMock(qualified_name="config show")
    invoke_err = commands.CommandInvokeError(OperationalError("SELECT 1", {}, Exception("unreachable")))
    with caplog.at_level(logging.ERROR, logger="grouchibot"):
        await bot.on_command_error(cmd_ctx, invoke_err)
    assert cmd_ctx.reply.await_args.args == (GENERIC_ERROR,)
    assert any("Database error during command config show in server 111" in rec.message for rec in caplog.records)

    # CommandNotFound with blank or non-str invoked_with -> silent
    for blank_val in ("", "   ", None):
        blank_ctx = _make_context(guild=guild, invoked_with=blank_val)
        await bot.on_command_error(blank_ctx, commands.CommandNotFound("blank"))
        blank_ctx.reply.assert_not_awaited()

    # CommandNotFound for timed-out or role-blocked user -> restriction reply instead of unknown command
    timed_out_nf_ctx = _make_context(guild=guild, invoked_with="unknowncmd")
    with patch("bot.check_user_restriction", new=AsyncMock(return_value=timeout_restriction)) as mock_nf_check:
        await bot.on_command_error(timed_out_nf_ctx, commands.CommandNotFound("unknowncmd"))
    assert mock_nf_check.await_args.kwargs["timeout"] == COLD_START_RESTRICTION_LOOKUP_SECONDS
    assert timed_out_nf_ctx.reply.await_args.args == (format_timeout_notice(expires_at=expires_at),)
    assert timed_out_nf_ctx.reply.await_args.kwargs["delete_after"] == RESTRICTED_REPLY_DELETE_AFTER_SECONDS

    blocked_nf_ctx = _make_context(guild=guild, invoked_with="unknowncmd")
    with patch("bot.check_user_restriction", new=AsyncMock(return_value=UserRestriction.blocked_role())):
        await bot.on_command_error(blocked_nf_ctx, commands.CommandNotFound("unknowncmd"))
    assert blocked_nf_ctx.reply.await_args.args == (BOT_ACCESS_DENIED_ERROR,)
    assert blocked_nf_ctx.reply.await_args.kwargs["delete_after"] == RESTRICTED_REPLY_DELETE_AFTER_SECONDS

    # CommandNotFound when restriction lookup / member verification fails -> fails closed with GENERIC_ERROR
    for lookup_err in (TimeoutLookupError("db err"), RestrictionVerificationError("fetch failed")):
        err_nf_ctx = _make_context(guild=guild, invoked_with="unknowncmd")
        with patch("bot.check_user_restriction", new=AsyncMock(side_effect=lookup_err)):
            await bot.on_command_error(err_nf_ctx, commands.CommandNotFound("unknowncmd"))
        assert err_nf_ctx.reply.await_args.args == (GENERIC_ERROR,)

    # CommandNotFound when unrestricted -> escapes & truncates command name
    long_cmd = "a" * (MAX_UNKNOWN_COMMAND_DISPLAY_LENGTH + 10)
    for raw_cmd, expected_display in (
        ("  @everyone  ", "@\u200beveryone"),
        (long_cmd, f"{'a' * MAX_UNKNOWN_COMMAND_DISPLAY_LENGTH}..."),
    ):
        nf_ctx = _make_context(guild=guild, invoked_with=raw_cmd)
        with patch("bot.check_user_restriction", new=AsyncMock(return_value=None)):
            await bot.on_command_error(nf_ctx, commands.CommandNotFound(raw_cmd))
        assert nf_ctx.reply.await_args.args == (f'No command called "{expected_display}" found.',)
        assert nf_ctx.reply.await_args.kwargs["mention_author"] is False

    # CommandNotFound in DM skips restriction lookup and replies directly
    dm_nf_ctx = _make_context(guild=None, invoked_with="test")
    with patch("bot.check_user_restriction", new=AsyncMock()) as mock_check:
        await bot.on_command_error(dm_nf_ctx, commands.CommandNotFound("test"))
    mock_check.assert_not_awaited()
    assert dm_nf_ctx.reply.await_args.args == ('No command called "test" found.',)

    # Other CommandError delegates to super().on_command_error
    other_ctx = _make_context(guild=guild)
    other_err = commands.CheckFailure("other")
    with patch("discord.ext.commands.Bot.on_command_error", new=AsyncMock()) as mock_super:
        await bot.on_command_error(other_ctx, other_err)
    mock_super.assert_awaited_once_with(other_ctx, other_err)


async def test_process_commands_enforces_global_timeout_and_dispatches_on_edit():
    bot = GrouchiBot(connect_db=False)
    bot.loop = asyncio.get_running_loop()
    await bot.add_cog(ConfigCog(bot))

    fake_bot_user = MagicMock(id=777777777777777777)
    bot._connection.user = fake_bot_user
    guild = _make_guild()
    member = MagicMock(spec=discord.Member)
    member.id = 222
    member.bot = False
    member.roles = [MagicMock(id=999)]
    member.guild_permissions = discord.Permissions.none()

    def make_msg(content: str) -> MagicMock:
        msg = MagicMock(spec=discord.Message)
        msg.content = content
        msg.author = member
        msg.guild = guild
        msg.channel = MagicMock(spec=discord.TextChannel)
        msg.attachments = []
        msg.created_at = datetime.now(UTC)
        msg._state = bot._connection
        return msg

    expires_at = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)
    timeout_restriction = UserRestriction.timeout(expires_at=expires_at)

    with (
        patch("bot.check_user_restriction", new=AsyncMock(return_value=timeout_restriction)),
        patch("cogs.config.handle_show_config", new=AsyncMock()) as mock_show,
        patch.object(commands.Context, "reply", new=AsyncMock()) as mock_reply,
    ):
        await bot.process_commands(make_msg(f"<@{fake_bot_user.id}> config show"))
        await asyncio.sleep(0)
        assert mock_reply.await_args.args == (format_timeout_notice(expires_at=expires_at),)

        mock_reply.reset_mock()
        await bot.on_message_edit(
            make_msg(f"<@{fake_bot_user.id}> config"),
            make_msg(f"<@{fake_bot_user.id}> config show"),
        )
        await asyncio.sleep(0)
        assert mock_reply.await_args.args == (format_timeout_notice(expires_at=expires_at),)
    mock_show.assert_not_awaited()

    with (
        patch("bot.check_user_restriction", new=AsyncMock(return_value=UserRestriction.blocked_role())),
        patch("cogs.config.handle_show_config", new=AsyncMock()) as mock_show,
        patch.object(commands.Context, "reply", new=AsyncMock()) as mock_reply,
    ):
        await bot.process_commands(make_msg(f"<@{fake_bot_user.id}> config show"))
        await asyncio.sleep(0)
        assert mock_reply.await_args.args == (BOT_ACCESS_DENIED_ERROR,)
        assert mock_reply.await_args.kwargs["delete_after"] == RESTRICTED_REPLY_DELETE_AFTER_SECONDS
    mock_show.assert_not_awaited()

    with (
        patch("bot.check_user_restriction", new=AsyncMock(return_value=None)),
        patch("cogs.config.handle_show_config", new=AsyncMock()) as mock_show,
    ):
        await bot.on_message_edit(
            make_msg(f"<@{fake_bot_user.id}> config"),
            make_msg(f"<@{fake_bot_user.id}> config show"),
        )
        await asyncio.sleep(0)
    mock_show.assert_awaited_once()

    # Regression: edited messages where Discord omits `member` (after.author is a plain discord.User without roles)
    # still resolve fresh member roles via guild.fetch_member and block access.
    plain_user = MagicMock(spec=discord.User)
    plain_user.id = 222
    plain_user.bot = False
    blocked_role = MagicMock(spec=discord.Role)
    blocked_role.id = 999
    fetched_blocked_member = MagicMock(spec=discord.Member)
    fetched_blocked_member.id = 222
    fetched_blocked_member.roles = [blocked_role]
    guild.fetch_member = AsyncMock(return_value=fetched_blocked_member)

    before_msg = make_msg(f"<@{fake_bot_user.id}> hello")
    before_msg.author = plain_user
    after_msg = make_msg(f"<@{fake_bot_user.id}> config show")
    after_msg.author = plain_user
    after_msg.edited_at = datetime.now(UTC)

    blocked_cfg = make_server_config(server_id=111, blocked_role_ids=[999])
    with (
        patch("services.common.get_server_config", new=AsyncMock(return_value=blocked_cfg)),
        patch("services.common.get_user_timeout", new=AsyncMock(return_value=None)),
        patch("cogs.config.handle_show_config", new=AsyncMock()) as mock_show,
        patch.object(commands.Context, "reply", new=AsyncMock()) as mock_reply,
    ):
        await bot.on_message_edit(before_msg, after_msg)
        await asyncio.sleep(0)
    guild.fetch_member.assert_awaited_once_with(222)
    mock_show.assert_not_awaited()
    assert mock_reply.await_args.args == (BOT_ACCESS_DENIED_ERROR,)
    assert mock_reply.await_args.kwargs["delete_after"] == RESTRICTED_REPLY_DELETE_AFTER_SECONDS


async def test_mention_idempotency_allows_retries_until_success_then_deduplicates_edits():
    bot = GrouchiBot(connect_db=False)
    bot.loop = asyncio.get_running_loop()
    await bot.add_cog(ConfigCog(bot))
    await bot.add_cog(HelpCog(bot))

    fake_bot_user = MagicMock(id=777777777777777777)
    bot._connection.user = fake_bot_user
    guild = _make_guild()
    member = MagicMock(spec=discord.Member)
    member.id = 222
    member.bot = False
    member.roles = [MagicMock(id=999)]
    member.guild_permissions = discord.Permissions.none()

    def make_msg(content: str, *, message_id: int = 9001, msg_guild: MagicMock | None = guild) -> MagicMock:
        msg = MagicMock(spec=discord.Message)
        msg.id = message_id
        msg.content = content
        msg.author = member
        msg.guild = msg_guild
        msg.channel = MagicMock(spec=discord.TextChannel)
        msg.attachments = []
        msg.created_at = datetime.now(UTC)
        msg._state = bot._connection
        return msg

    # 1. Unknown command does not mark message processed -> editing to bare `config` usage runs.
    # 2. Bare `config` usage does not mark processed -> editing to `config show` succeeds and marks processed.
    # 3. Subsequent edit to `help` or unknown command on same message ID is silently ignored.
    async def succeed_show(*, context):
        mark_mention_command_succeeded(context=context)

    with (
        patch("bot.check_user_restriction", new=AsyncMock(return_value=None)) as mock_timeout,
        patch("cogs.config.handle_config_usage", new=AsyncMock()) as mock_usage,
        patch("cogs.config.handle_show_config", new=AsyncMock(side_effect=succeed_show)) as mock_show,
        patch("cogs.help.handle_help", new=AsyncMock()) as mock_help,
        patch.object(commands.Context, "reply", new=AsyncMock()) as mock_reply,
    ):
        await bot.process_commands(make_msg(f"<@{fake_bot_user.id}> badcmd"))
        await asyncio.sleep(0)
        assert mock_reply.await_args.args == ('No command called "badcmd" found.',)
        assert len(bot.mention_idempotency) == 0

        await bot.on_message_edit(
            make_msg(f"<@{fake_bot_user.id}> badcmd"),
            make_msg(f"<@{fake_bot_user.id}> config"),
        )
        await asyncio.sleep(0)
        mock_usage.assert_awaited_once()
        assert len(bot.mention_idempotency) == 0

        await bot.on_message_edit(
            make_msg(f"<@{fake_bot_user.id}> config"),
            make_msg(f"<@{fake_bot_user.id}> config show"),
        )
        await asyncio.sleep(0)
        mock_show.assert_awaited_once()
        assert bot.mention_idempotency.contains(("111", "9001")) is True

        mock_timeout.reset_mock()
        mock_reply.reset_mock()
        await bot.on_message_edit(
            make_msg(f"<@{fake_bot_user.id}> config show"),
            make_msg(f"<@{fake_bot_user.id}> help"),
        )
        await bot.on_message_edit(
            make_msg(f"<@{fake_bot_user.id}> help"),
            make_msg(f"<@{fake_bot_user.id}> stillbad"),
        )
        await asyncio.sleep(0)
        mock_help.assert_not_awaited()
        mock_timeout.assert_not_awaited()
        mock_reply.assert_not_awaited()

    # Non-command chat edits bypass the lock/cache cleanly.
    await bot.on_message_edit(
        make_msg("hello", message_id=9002),
        make_msg("hello!", message_id=9002),
    )
    assert bot.mention_idempotency.contains(("111", "9002")) is False

    # DM commands track ("dm", message_id) and ignore follow-up edits once succeeded.
    async def succeed_help(*, bot, context):
        mark_mention_command_succeeded(context=context)

    with (
        patch("bot.check_user_restriction", new=AsyncMock(return_value=None)),
        patch("cogs.help.handle_help", new=AsyncMock(side_effect=succeed_help)) as mock_help,
    ):
        await bot.process_commands(make_msg(f"<@{fake_bot_user.id}> help", message_id=9003, msg_guild=None))
        await bot.on_message_edit(
            make_msg(f"<@{fake_bot_user.id}> help", message_id=9003, msg_guild=None),
            make_msg(f"<@{fake_bot_user.id}> help again", message_id=9003, msg_guild=None),
        )
        await asyncio.sleep(0)
    mock_help.assert_awaited_once()
    assert bot.mention_idempotency.contains(("dm", "9003")) is True


async def test_mention_idempotency_serializes_concurrent_invocations_and_leaves_errors_unmarked():
    bot = GrouchiBot(connect_db=False)
    bot.loop = asyncio.get_running_loop()
    await bot.add_cog(ConfigCog(bot))

    fake_bot_user = MagicMock(id=777777777777777777)
    bot._connection.user = fake_bot_user
    guild = _make_guild()
    member = MagicMock(spec=discord.Member)
    member.id = 222
    member.bot = False
    member.roles = [MagicMock(id=999)]
    member.guild_permissions = discord.Permissions.none()

    def make_msg(content: str, *, message_id: int) -> MagicMock:
        msg = MagicMock(spec=discord.Message)
        msg.id = message_id
        msg.content = content
        msg.author = member
        msg.guild = guild
        msg.channel = MagicMock(spec=discord.TextChannel)
        msg.attachments = []
        msg.created_at = datetime.now(UTC)
        msg._state = bot._connection
        return msg

    # Unhandled DB error leaves message unmarked so editing can retry.
    with (
        patch("bot.check_user_restriction", new=AsyncMock(return_value=None)),
        patch(
            "cogs.config.handle_show_config",
            new=AsyncMock(side_effect=OperationalError("SELECT 1", {}, Exception("db down"))),
        ),
        patch.object(commands.Context, "reply", new=AsyncMock()),
    ):
        await bot.process_commands(make_msg(f"<@{fake_bot_user.id}> config show", message_id=9100))
        await asyncio.sleep(0)
    assert bot.mention_idempotency.contains(("111", "9100")) is False

    # Concurrent edits on the same message_id execute once and deduplicate the second call.
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_show(*, context):
        started.set()
        await release.wait()
        mark_mention_command_succeeded(context=context)

    with (
        patch("bot.check_user_restriction", new=AsyncMock(return_value=None)),
        patch("cogs.config.handle_show_config", new=AsyncMock(side_effect=slow_show)) as mock_show,
    ):
        t1 = asyncio.create_task(bot.process_commands(make_msg(f"<@{fake_bot_user.id}> config show", message_id=9101)))
        await started.wait()
        t2 = asyncio.create_task(
            bot.on_message_edit(
                make_msg(f"<@{fake_bot_user.id}> config show", message_id=9101),
                make_msg(f"<@{fake_bot_user.id}> config view", message_id=9101),
            )
        )
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(t1, t2)

    mock_show.assert_awaited_once()
    assert bot.mention_idempotency.contains(("111", "9101")) is True


def test_main_validates_token_database_url_and_alert_webhook_before_running(
    monkeypatch: pytest.MonkeyPatch,
):
    for bad_token in (None, "", "your_bot_token_here"):
        monkeypatch.setattr(bot_module, "TOKEN", bad_token)
        with (
            patch("bot.is_configured_database_url", return_value=True),
            patch("bot.is_configured_alert_webhook_url", return_value=True),
            patch.object(bot_module.bot, "run") as mock_run,
            pytest.raises(SystemExit) as exc_info,
        ):
            bot_module.main()
        assert exc_info.value.code == 1
        mock_run.assert_not_called()

    monkeypatch.setattr(bot_module, "TOKEN", "valid_discord_token")
    with (
        patch("bot.is_configured_database_url", return_value=False),
        patch("bot.is_configured_alert_webhook_url", return_value=True),
        patch.object(bot_module.bot, "run") as mock_run,
        pytest.raises(SystemExit) as exc_info,
    ):
        bot_module.main()
    assert exc_info.value.code == 1
    mock_run.assert_not_called()

    with (
        patch("bot.is_configured_database_url", return_value=True),
        patch("bot.is_configured_alert_webhook_url", return_value=False),
        patch.object(bot_module.bot, "run") as mock_run,
        pytest.raises(SystemExit) as exc_info,
    ):
        bot_module.main()
    assert exc_info.value.code == 1
    mock_run.assert_not_called()

    with (
        patch("bot.is_configured_database_url", return_value=True),
        patch("bot.is_configured_alert_webhook_url", return_value=True),
        patch.object(bot_module.bot, "run") as mock_run,
    ):
        bot_module.main()
    mock_run.assert_called_once_with("valid_discord_token")


async def test_bot_database_error_handling_in_checks():
    bot = bot_module.GrouchiBot(connect_db=True, enable_error_alerts=False)

    interaction = MagicMock(spec=discord.Interaction)
    interaction.client = bot
    interaction.guild = MagicMock(id=111)
    interaction.guild_id = 111
    interaction.user = MagicMock(id=222)
    interaction.type = discord.InteractionType.application_command
    with (
        patch("bot.check_user_restriction", new=AsyncMock(side_effect=DatabaseUnavailableError("pg down"))),
        pytest.raises(bot_module.DatabaseUnavailableAppError),
    ):
        await bot.tree.interaction_check(interaction)

    context = MagicMock(spec=commands.Context)
    context.guild = MagicMock(id=111)
    context.author = MagicMock(id=222)
    context.message = MagicMock(edited_at=None)
    with (
        patch("bot.check_user_restriction", new=AsyncMock(side_effect=DatabaseUnavailableError("pg down"))),
        pytest.raises(bot_module.DatabaseUnavailableCommandError),
    ):
        await bot._check_user_not_restricted(context)


async def test_bot_records_slash_mention_and_autocomplete_metrics():
    from data.metrics.constants import MetricActorType, MetricOutcome, MetricUserType
    from data.metrics.types import FlushUsageMetricsResult
    from handlers.common import mark_command_error_outcome, set_command_metric_outcome
    from utils.metrics import MetricsCollector, set_metrics_collector

    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    flush_mock = AsyncMock(return_value=FlushUsageMetricsResult(0, 0))
    collector = MetricsCollector(flush_fn=flush_mock, now_fn=lambda: t0)
    set_metrics_collector(collector)

    bot = GrouchiBot(connect_db=False)
    guild = _make_guild()
    cmd = MagicMock(spec=app_commands.Command)
    cmd.qualified_name = "fame raise"

    # Admin vs regular user classification on slash completion
    admin_interaction = _make_interaction(bot=bot, guild=guild, user_id=101, command=cmd)
    admin_interaction.user.bot = False
    admin_interaction.user.roles = []
    admin_interaction.user.guild_permissions = discord.Permissions(moderate_members=True)
    assert await _run_slash_with_timing(bot=bot, interaction=admin_interaction, command=cmd) is True

    reg_interaction = _make_interaction(bot=bot, guild=guild, user_id=202, command=cmd)
    reg_interaction.user.bot = False
    reg_interaction.user.roles = []
    reg_interaction.user.guild_permissions = discord.Permissions.none()
    await bot.on_app_command_completion(reg_interaction, cmd)

    # Caught handler rejection & caught DB error on slash commands
    rejected_interaction = _make_interaction(bot=bot, guild=guild, user_id=202, command=cmd)
    rejected_interaction.user.bot = False
    rejected_interaction.user.roles = []
    rejected_interaction.user.guild_permissions = discord.Permissions.none()
    set_command_metric_outcome(target=rejected_interaction, outcome=MetricOutcome.REJECTED)
    assert await _run_slash_with_timing(bot=bot, interaction=rejected_interaction, command=cmd) is True

    db_err_interaction = _make_interaction(bot=bot, guild=guild, user_id=303, command=cmd)
    db_err_interaction.user.bot = False
    db_err_interaction.user.roles = []
    db_err_interaction.user.guild_permissions = discord.Permissions.none()
    mark_command_error_outcome(target=db_err_interaction, exc=OperationalError("stmt", {}, Exception("down")))
    assert await _run_slash_with_timing(bot=bot, interaction=db_err_interaction, command=cmd) is True

    # Autocomplete ok (executed end-to-end through tree._call)
    from cogs.party import PartyCog

    await bot.add_cog(PartyCog(bot))
    ac_interaction = _make_interaction(
        bot=bot,
        guild=guild,
        guild_id=guild.id,
        user_id=202,
        interaction_type=discord.InteractionType.autocomplete,
    )
    ac_interaction.extras = {}
    ac_interaction.user.roles = []
    ac_interaction.user.guild_permissions = discord.Permissions.none()
    ac_interaction.response.autocomplete = AsyncMock(
        side_effect=lambda *_args, **_kwargs: setattr(ac_interaction.response.is_done, "return_value", True)
    )
    ac_interaction.data = {
        "name": "party",
        "type": 1,
        "options": [
            {
                "name": "join",
                "type": 1,
                "options": [{"name": "alias", "type": 3, "value": "k", "focused": True}],
            }
        ],
    }
    with (
        patch("bot.check_user_restriction", new=AsyncMock(return_value=None)),
        patch("handlers.party.slash.load_party_autocomplete_candidates", new=AsyncMock(return_value=[])),
    ):
        await bot.tree._call(ac_interaction)
        assert ac_interaction.command_failed is False

    # Autocomplete DB error inside handler -> records .db_error (not .ok)
    ac_db_err_interaction = _make_interaction(
        bot=bot,
        guild=guild,
        guild_id=guild.id,
        user_id=202,
        interaction_type=discord.InteractionType.autocomplete,
    )
    ac_db_err_interaction.extras = {}
    ac_db_err_interaction.user.roles = []
    ac_db_err_interaction.user.guild_permissions = discord.Permissions.none()
    ac_db_err_interaction.response.autocomplete = AsyncMock(
        side_effect=lambda *_args, **_kwargs: setattr(ac_db_err_interaction.response.is_done, "return_value", True)
    )
    ac_db_err_interaction.data = {
        "name": "party",
        "type": 1,
        "options": [
            {
                "name": "join",
                "type": 1,
                "options": [{"name": "alias", "type": 3, "value": "k", "focused": True}],
            }
        ],
    }
    with (
        patch("bot.check_user_restriction", new=AsyncMock(return_value=None)),
        patch(
            "handlers.party.slash.load_party_autocomplete_candidates",
            new=AsyncMock(side_effect=OperationalError("stmt", {}, Exception("down"))),
        ),
    ):
        await bot.tree._call(ac_db_err_interaction)

    # Autocomplete uncaught exception inside callback -> records .error (not .ok)
    ac_uncaught_interaction = _make_interaction(
        bot=bot,
        guild=guild,
        guild_id=guild.id,
        user_id=202,
        interaction_type=discord.InteractionType.autocomplete,
    )
    ac_uncaught_interaction.extras = {}
    ac_uncaught_interaction.user.roles = []
    ac_uncaught_interaction.user.guild_permissions = discord.Permissions.none()
    ac_uncaught_interaction.data = {
        "name": "party",
        "type": 1,
        "options": [
            {
                "name": "join",
                "type": 1,
                "options": [{"name": "alias", "type": 3, "value": "k", "focused": True}],
            }
        ],
    }
    with (
        patch("bot.check_user_restriction", new=AsyncMock(return_value=None)),
        patch(
            "cogs.party.handle_slash_party_alias_autocomplete",
            new=AsyncMock(side_effect=RuntimeError("boom")),
        ),
    ):
        await bot.tree._call(ac_uncaught_interaction)

    # TransformerError and NoPrivateMessage in tree.on_error record REJECTED (not ERROR)
    transformer_ix = _make_interaction(bot=bot, guild=guild, user_id=202, command=cmd)
    transformer_ix.user.bot = False
    transformer_ix.user.roles = []
    transformer_ix.user.guild_permissions = discord.Permissions.none()
    with patch("discord.app_commands.CommandTree.on_error", new=AsyncMock()):
        await bot.tree.on_error(
            transformer_ix,
            app_commands.TransformerError(
                "bad",
                discord.AppCommandOptionType.user,
                MagicMock(_error_display_name="Member"),
            ),
        )
        await bot.tree.on_error(
            _make_interaction(bot=bot, guild=None, user_id=202, command=cmd),
            app_commands.NoPrivateMessage(),
        )

    # Mention completion (.ok and .rejected), UserInputError (.rejected), CommandNotFound DB error, and unknown command
    ctx = _make_context(guild=guild, author_id=202)
    ctx.author.bot = False
    ctx.author.roles = []
    ctx.author.guild_permissions = discord.Permissions.none()
    ctx.command = MagicMock(qualified_name="help")
    await bot.on_command_completion(ctx)

    rejected_ctx = _make_context(guild=guild, author_id=202)
    rejected_ctx.author.bot = False
    rejected_ctx.author.roles = []
    rejected_ctx.author.guild_permissions = discord.Permissions.none()
    rejected_ctx.command = MagicMock(qualified_name="fame")
    set_command_metric_outcome(target=rejected_ctx, outcome=MetricOutcome.REJECTED)
    await bot.on_command_completion(rejected_ctx)

    user_input_ctx = _make_context(guild=guild, author_id=202)
    user_input_ctx.author.bot = False
    user_input_ctx.author.roles = []
    user_input_ctx.author.guild_permissions = discord.Permissions.none()
    user_input_ctx.command = MagicMock(qualified_name="fame")
    with patch("discord.ext.commands.Bot.on_command_error", new=AsyncMock()):
        await bot.on_command_error(user_input_ctx, commands.UserInputError("bad arg"))

    unknown_db_ctx = _make_context(guild=guild, author_id=202, invoked_with="badcmd")
    unknown_db_ctx.author.roles = []
    unknown_db_ctx.author.guild_permissions = discord.Permissions.none()
    with patch("bot.check_user_restriction", new=AsyncMock(side_effect=DatabaseUnavailableError("pg down"))):
        await bot.on_command_error(unknown_db_ctx, commands.CommandNotFound())

    unknown_ctx = _make_context(guild=guild, author_id=202, invoked_with="badcmd")
    unknown_ctx.author.roles = []
    unknown_ctx.author.guild_permissions = discord.Permissions.none()
    with patch("bot.check_user_restriction", new=AsyncMock(return_value=None)):
        await bot.on_command_error(unknown_ctx, commands.CommandNotFound())

    await collector.flush_once()
    counters, actors, _ = flush_mock.await_args.args
    counter_map = {(c.metric_key, c.user_type): c.delta for c in counters}
    assert counter_map[("cmd.slash.fame.raise.ok", MetricUserType.ADMIN)] == 1
    assert counter_map[("cmd.slash.fame.raise.ok", MetricUserType.REGULAR)] == 1
    assert counter_map[("cmd.slash.fame.raise.rejected", MetricUserType.REGULAR)] == 2
    assert counter_map[("cmd.slash.fame.raise.rejected", MetricUserType.UNKNOWN)] == 1
    assert counter_map[("cmd.slash.fame.raise.db_error", MetricUserType.REGULAR)] == 1
    assert counter_map[("cmd.autocomplete.party.join.ok", MetricUserType.REGULAR)] == 1
    assert counter_map[("cmd.autocomplete.party.join.db_error", MetricUserType.REGULAR)] == 1
    assert counter_map[("cmd.autocomplete.party.join.error", MetricUserType.REGULAR)] == 1
    assert counter_map[("cmd.mention.help.ok", MetricUserType.REGULAR)] == 1
    assert counter_map[("cmd.mention.fame.rejected", MetricUserType.REGULAR)] == 2
    assert counter_map[("cmd.mention.unknown.db_error", MetricUserType.REGULAR)] == 1
    assert counter_map[("cmd.mention.unknown.not_found", MetricUserType.REGULAR)] == 1
    # Latency is recorded only on .ok completions (admin slash .ok only here, not rejected/db_error)
    assert any(k.startswith("latency.cmd_slash.") and ut is MetricUserType.ADMIN for k, ut in counter_map)
    assert not any(k.startswith("latency.cmd_slash.") and ut is MetricUserType.REGULAR for k, ut in counter_map)

    # DB error user 303 is excluded from DAU actors
    actor_map = {a.user_id: a.user_type for a in actors}
    assert actor_map == {101: MetricActorType.ADMIN, 202: MetricActorType.REGULAR}


async def _run_slash_with_timing(
    *,
    bot: GrouchiBot,
    interaction: MagicMock,
    command: MagicMock,
) -> bool:
    with patch("bot.check_user_restriction", new=AsyncMock(return_value=None)):
        allowed = await bot.tree.interaction_check(interaction)
    await bot.on_app_command_completion(interaction, command)
    return allowed


async def test_bot_cold_cache_classifies_custom_admin_after_restriction_check_and_awaits_background_tasks():
    from data.config.cache import clear_server_config_cache, get_cached_server_config
    from data.config.constants import EmbedColor, ServerConfigRoleType
    from data.config.models import ServerConfig, ServerConfigRole
    from data.metrics.constants import MetricUserType
    from data.metrics.types import FlushUsageMetricsResult
    from utils.metrics import MetricsCollector, set_metrics_collector

    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    flush_mock = AsyncMock(return_value=FlushUsageMetricsResult(0, 0))
    collector = MetricsCollector(flush_fn=flush_mock, now_fn=lambda: t0)
    set_metrics_collector(collector)

    custom_cfg = ServerConfig(
        server_id=111,
        embed_color=EmbedColor.AQUA,
        roles=[ServerConfigRole(server_id=111, role_id=777, role_type=ServerConfigRoleType.ADMIN)],
    )

    async def _populate_cache_and_return(*args, **kwargs):
        del args, kwargs
        with patch("data.config.cache.run_read", new=AsyncMock(return_value=custom_cfg)):
            await get_cached_server_config(server_id=111)
        return None

    clear_server_config_cache()
    try:
        bot = GrouchiBot(connect_db=False)
        guild = _make_guild(guild_id=111)

        # Member holds custom admin role 777, but lacks Discord moderate_members permission.
        from cogs.party import PartyCog

        await bot.add_cog(PartyCog(bot))
        ac_interaction = _make_interaction(
            bot=bot,
            guild=guild,
            guild_id=guild.id,
            user_id=303,
            interaction_type=discord.InteractionType.autocomplete,
        )
        ac_interaction.extras = {}
        ac_interaction.user.roles = [MagicMock(id=777)]
        ac_interaction.user.guild_permissions = discord.Permissions.none()
        ac_interaction.response.autocomplete = AsyncMock(
            side_effect=lambda *_args, **_kwargs: setattr(ac_interaction.response.is_done, "return_value", True)
        )
        ac_interaction.data = {
            "name": "party",
            "type": 1,
            "options": [
                {
                    "name": "join",
                    "type": 1,
                    "options": [{"name": "alias", "type": 3, "value": "k", "focused": True}],
                }
            ],
        }

        with (
            patch("bot.check_user_restriction", side_effect=_populate_cache_and_return),
            patch("handlers.party.slash.load_party_autocomplete_candidates", new=AsyncMock(return_value=[])),
        ):
            await bot.tree._call(ac_interaction)
            assert ac_interaction.command_failed is False

        clear_server_config_cache()

        unknown_ctx = _make_context(guild=guild, author_id=303, invoked_with="badcmd")
        unknown_ctx.author.roles = [MagicMock(id=777)]
        unknown_ctx.author.guild_permissions = discord.Permissions.none()
        with patch("bot.check_user_restriction", side_effect=_populate_cache_and_return):
            await bot.on_command_error(unknown_ctx, commands.CommandNotFound())

        await collector.flush_once()
        counters, _, _ = flush_mock.await_args.args
        counter_map = {(c.metric_key, c.user_type): c.delta for c in counters}
        assert counter_map[("cmd.autocomplete.party.join.ok", MetricUserType.ADMIN)] == 1
        assert counter_map[("cmd.mention.unknown.not_found", MetricUserType.ADMIN)] == 1

        # GrouchiBot.close() cancels and awaits pending _background_tasks cleanly.
        cancelled_observed = False

        async def _pending_bg():
            nonlocal cancelled_observed
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                cancelled_observed = True
                raise

        bg_task = asyncio.create_task(_pending_bg())
        await asyncio.sleep(0)
        bot._background_tasks.add(bg_task)
        await bot.close()
        assert cancelled_observed is True
        assert bg_task.done()
        assert len(bot._background_tasks) == 0
    finally:
        clear_server_config_cache()


async def test_tree_on_error_records_autocomplete_metrics_without_double_counting():
    from data.metrics.constants import MetricUserType
    from data.metrics.types import FlushUsageMetricsResult
    from utils.metrics import MetricsCollector, set_metrics_collector

    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    flush_mock = AsyncMock(return_value=FlushUsageMetricsResult(0, 0))
    collector = MetricsCollector(flush_fn=flush_mock, now_fn=lambda: t0)
    set_metrics_collector(collector)

    bot = GrouchiBot(connect_db=False)
    guild = _make_guild()

    def _make_ac_ix() -> MagicMock:
        ix = _make_interaction(
            bot=bot,
            guild=guild,
            guild_id=guild.id,
            user_id=202,
            interaction_type=discord.InteractionType.autocomplete,
        )
        ix.extras = {}
        ix.user.roles = []
        ix.user.guild_permissions = discord.Permissions.none()
        ix.response.autocomplete = AsyncMock(
            side_effect=lambda *_args, **_kwargs: setattr(ix.response.is_done, "return_value", True)
        )
        ix.data = {
            "name": "party",
            "type": 1,
            "options": [
                {
                    "name": "join",
                    "type": 1,
                    "options": [{"name": "alias", "type": 3, "value": "k", "focused": True}],
                }
            ],
        }
        return ix

    # 1. UserRestrictedAppError on autocomplete -> cmd.autocomplete.party.join.restricted + empty autocomplete
    restricted_ix = _make_ac_ix()
    await bot.tree.on_error(restricted_ix, UserRestrictedAppError(restriction=UserRestriction.blocked_role()))
    restricted_ix.response.autocomplete.assert_awaited_once_with([])
    restricted_ix.response.send_message.assert_not_awaited()

    # 2. Database error on autocomplete -> cmd.autocomplete.party.join.db_error
    db_ix = _make_ac_ix()
    await bot.tree.on_error(
        db_ix,
        app_commands.CommandInvokeError(MagicMock(), OperationalError("stmt", {}, Exception("down"))),
    )
    db_ix.response.autocomplete.assert_awaited_once_with([])
    db_ix.response.send_message.assert_not_awaited()

    # 3. Generic AppCommandError via _call -> _dispatch_error -> on_error records .error once (never cmd.slash.*)
    err_ix = _make_ac_ix()
    with (
        patch.object(
            app_commands.CommandTree,
            "_call",
            new=AsyncMock(side_effect=app_commands.AppCommandError("ac failed")),
        ),
        patch("discord.app_commands.CommandTree.on_error", new=AsyncMock()),
    ):
        try:
            await bot.tree._call(err_ix)
        except app_commands.AppCommandError as exc:
            await bot.tree._dispatch_error(err_ix, exc)
            # Duplicate on_error call for same interaction stays deduplicated
            await bot.tree.on_error(err_ix, exc)
    err_ix.response.autocomplete.assert_awaited_once_with([])
    err_ix.response.send_message.assert_not_awaited()

    await collector.flush_once()
    counters, _, _ = flush_mock.await_args.args
    counter_map = {(c.metric_key, c.user_type): c.delta for c in counters}
    assert counter_map[("cmd.autocomplete.party.join.restricted", MetricUserType.REGULAR)] == 1
    assert counter_map[("cmd.autocomplete.party.join.db_error", MetricUserType.REGULAR)] == 1
    assert counter_map[("cmd.autocomplete.party.join.error", MetricUserType.REGULAR)] == 1
    assert not any(k.startswith("cmd.slash.") for k, _ in counter_map)


def _make_policy_interaction(
    *,
    bot: GrouchiBot,
    policy: object,
    guild: MagicMock | None = None,
    data: dict[str, object] | None = None,
    interaction_type: discord.InteractionType = discord.InteractionType.application_command,
) -> MagicMock:
    from utils.interactions import SLASH_DEFER_POLICY_EXTRA_KEY

    cmd = MagicMock(spec=app_commands.Command)
    cmd.qualified_name = "test cmd"
    cmd.extras = {SLASH_DEFER_POLICY_EXTRA_KEY: policy} if policy is not None else {}
    ix = _make_interaction(
        bot=bot,
        guild=guild or _make_guild(),
        guild_id=111,
        user_id=222,
        interaction_type=interaction_type,
        command=cmd,
    )
    ix.extras = {}
    ix.data = data or {"name": "test", "type": 1, "options": []}
    ix.response.defer = AsyncMock(side_effect=lambda **_k: ix.response.is_done.configure_mock(return_value=True))
    ix.edit_original_response = AsyncMock()
    ix.delete_original_response = AsyncMock()
    return ix


async def test_command_tree_interaction_check_early_defer_policies_and_deferred_on_error(
    caplog: pytest.LogCaptureFixture,
):
    from utils.interactions import DeferredNoticeMode, SlashDeferPolicy, get_interaction_deferred_mode

    bot = GrouchiBot(connect_db=False)
    guild = _make_guild()

    # 1. PUBLIC defers before check_user_restriction, and on_error deletes placeholder + sends ephemeral followup
    events: list[str] = []
    pub_ix = _make_policy_interaction(bot=bot, policy=SlashDeferPolicy.PUBLIC, guild=guild)
    pub_ix.response.defer = AsyncMock(
        side_effect=lambda **_k: (events.append("defer"), pub_ix.response.is_done.configure_mock(return_value=True))
    )

    async def _restrict_restricted(**_k):
        events.append("restrict")
        return UserRestriction.blocked_role()

    with (
        patch("bot.check_user_restriction", side_effect=_restrict_restricted),
        pytest.raises(UserRestrictedAppError) as err_info,
    ):
        await bot.tree.interaction_check(pub_ix)
    assert events == ["defer", "restrict"]
    pub_ix.response.defer.assert_awaited_once_with()
    assert get_interaction_deferred_mode(interaction=pub_ix) is DeferredNoticeMode.PUBLIC_THINKING
    await bot.tree.on_error(pub_ix, err_info.value)
    pub_ix.delete_original_response.assert_awaited_once_with()
    pub_ix.followup.send.assert_awaited_once_with(BOT_ACCESS_DENIED_ERROR, ephemeral=True)

    # 2. EPHEMERAL defers ephemerally before check_user_restriction, and on_error edits deferred ephemeral response
    eph_ix = _make_policy_interaction(bot=bot, policy=SlashDeferPolicy.EPHEMERAL, guild=guild)
    with (
        patch("bot.check_user_restriction", new=AsyncMock(side_effect=TimeoutLookupError("db down"))),
        pytest.raises(DatabaseUnavailableAppError) as db_err_info,
    ):
        await bot.tree.interaction_check(eph_ix)
    eph_ix.response.defer.assert_awaited_once_with(ephemeral=True)
    assert get_interaction_deferred_mode(interaction=eph_ix) is DeferredNoticeMode.EPHEMERAL_THINKING
    await bot.tree.on_error(eph_ix, db_err_info.value)
    eph_ix.delete_original_response.assert_not_awaited()
    eph_ix.edit_original_response.assert_awaited_once()
    assert eph_ix.edit_original_response.await_args.kwargs["content"] == GENERIC_ERROR

    # 3. AVAILABILITY_VIEW branches on `public` option
    avail_priv_ix = _make_policy_interaction(
        bot=bot,
        policy=SlashDeferPolicy.AVAILABILITY_VIEW,
        guild=guild,
        data={"name": "availability", "type": 1, "options": [{"name": "view", "type": 1, "options": []}]},
    )
    with patch("bot.check_user_restriction", new=AsyncMock(return_value=None)):
        assert await bot.tree.interaction_check(avail_priv_ix) is True
    avail_priv_ix.response.defer.assert_awaited_once_with(ephemeral=True)

    avail_pub_ix = _make_policy_interaction(
        bot=bot,
        policy=SlashDeferPolicy.AVAILABILITY_VIEW,
        guild=guild,
        data={
            "name": "availability",
            "type": 1,
            "options": [{"name": "view", "type": 1, "options": [{"name": "public", "type": 5, "value": True}]}],
        },
    )
    with patch("bot.check_user_restriction", new=AsyncMock(return_value=None)):
        assert await bot.tree.interaction_check(avail_pub_ix) is True
    avail_pub_ix.response.defer.assert_awaited_once_with()

    # 4. PARTY_ADD branches on `user` option
    add_modal_ix = _make_policy_interaction(
        bot=bot,
        policy=SlashDeferPolicy.PARTY_ADD,
        guild=guild,
        data={"name": "party", "type": 1, "options": [{"name": "add", "type": 1, "options": []}]},
    )
    with patch("bot.check_user_restriction", new=AsyncMock(return_value=None)) as mock_chk:
        assert await bot.tree.interaction_check(add_modal_ix) is True
    add_modal_ix.response.defer.assert_not_awaited()
    assert "timeout" not in mock_chk.await_args.kwargs

    add_direct_ix = _make_policy_interaction(
        bot=bot,
        policy=SlashDeferPolicy.PARTY_ADD,
        guild=guild,
        data={
            "name": "party",
            "type": 1,
            "options": [{"name": "add", "type": 1, "options": [{"name": "user", "type": 6, "value": "333"}]}],
        },
    )
    with patch("bot.check_user_restriction", new=AsyncMock(return_value=None)) as mock_chk:
        assert await bot.tree.interaction_check(add_direct_ix) is True
    add_direct_ix.response.defer.assert_awaited_once_with()
    assert mock_chk.await_args.kwargs["timeout"] == COLD_START_RESTRICTION_LOOKUP_SECONDS

    # 5. PUBLIC_IF_COLD: skips defer+DB on warm hit; defers then checks DB on cold miss
    time_warm_ix = _make_policy_interaction(bot=bot, policy=SlashDeferPolicy.PUBLIC_IF_COLD, guild=guild)
    with (
        patch("bot.peek_user_restriction", return_value=(True, None)),
        patch("bot.check_user_restriction", new=AsyncMock()) as mock_chk,
    ):
        assert await bot.tree.interaction_check(time_warm_ix) is True
    time_warm_ix.response.defer.assert_not_awaited()
    mock_chk.assert_not_awaited()

    time_cold_ix = _make_policy_interaction(bot=bot, policy=SlashDeferPolicy.PUBLIC_IF_COLD, guild=guild)
    with (
        patch("bot.peek_user_restriction", return_value=(False, None)),
        patch("bot.check_user_restriction", new=AsyncMock(return_value=None)) as mock_chk,
    ):
        assert await bot.tree.interaction_check(time_cold_ix) is True
    time_cold_ix.response.defer.assert_awaited_once_with()
    assert mock_chk.await_args.kwargs["timeout"] == COLD_START_RESTRICTION_LOOKUP_SECONDS

    # 6. OPTIMISTIC_MODAL: warm allowed, warm restricted, cold miss schedules warmup without defer/DB
    opt_warm_ok = _make_policy_interaction(bot=bot, policy=SlashDeferPolicy.OPTIMISTIC_MODAL, guild=guild)
    with (
        patch("bot.peek_user_restriction", return_value=(True, None)),
        patch.object(bot, "schedule_restriction_cache_warm") as mock_warm,
    ):
        assert await bot.tree.interaction_check(opt_warm_ok) is True
    opt_warm_ok.response.defer.assert_not_awaited()
    mock_warm.assert_not_called()

    opt_warm_blocked = _make_policy_interaction(bot=bot, policy=SlashDeferPolicy.OPTIMISTIC_MODAL, guild=guild)
    with (
        patch("bot.peek_user_restriction", return_value=(True, UserRestriction.blocked_role())),
        pytest.raises(UserRestrictedAppError),
    ):
        await bot.tree.interaction_check(opt_warm_blocked)
    opt_warm_blocked.response.defer.assert_not_awaited()

    opt_cold = _make_policy_interaction(bot=bot, policy=SlashDeferPolicy.OPTIMISTIC_MODAL, guild=guild)
    with (
        patch("bot.peek_user_restriction", return_value=(False, None)),
        patch("bot.check_user_restriction", new=AsyncMock()) as mock_chk,
        patch.object(bot, "schedule_restriction_cache_warm") as mock_warm,
    ):
        assert await bot.tree.interaction_check(opt_cold) is True
    opt_cold.response.defer.assert_not_awaited()
    mock_chk.assert_not_awaited()
    mock_warm.assert_called_once_with(guild_id=111)

    # 7. Autocomplete uses peek when warm, and short timeout + warning log when cold
    ac_warm = _make_policy_interaction(
        bot=bot,
        policy=SlashDeferPolicy.PUBLIC,
        guild=guild,
        interaction_type=discord.InteractionType.autocomplete,
    )
    with (
        patch("bot.peek_user_restriction", return_value=(True, None)),
        patch("bot.check_user_restriction", new=AsyncMock()) as mock_chk,
    ):
        assert await bot.tree.interaction_check(ac_warm) is True
    mock_chk.assert_not_awaited()

    ac_cold = _make_policy_interaction(
        bot=bot,
        policy=SlashDeferPolicy.PUBLIC,
        guild=guild,
        interaction_type=discord.InteractionType.autocomplete,
    )
    with (
        patch("bot.peek_user_restriction", return_value=(False, None)),
        patch("bot.check_user_restriction", new=AsyncMock(return_value=None)) as mock_chk,
    ):
        assert await bot.tree.interaction_check(ac_cold) is True
    mock_chk.assert_awaited_once_with(
        guild_id=111,
        user=ac_cold.user,
        guild=guild,
        log_timeout_as_warning=True,
    )

    # 8. Failed defer logs warning and returns False cleanly without invoking DB check
    fail_defer_ix = _make_policy_interaction(bot=bot, policy=SlashDeferPolicy.PUBLIC, guild=guild)
    fail_defer_ix.response.defer = AsyncMock(
        side_effect=discord.HTTPException(MagicMock(status=404, reason="Unknown Interaction"), "expired")
    )
    with (
        caplog.at_level(logging.WARNING, logger="grouchibot"),
        patch("bot.check_user_restriction", new=AsyncMock()) as mock_chk,
    ):
        assert await bot.tree.interaction_check(fail_defer_ix) is False
    mock_chk.assert_not_awaited()
    assert any("Failed to defer app command" in rec.message for rec in caplog.records)


async def test_schedule_restriction_cache_warm_and_preload_on_maintenance_wakes(
    caplog: pytest.LogCaptureFixture,
):
    bot_no_db = GrouchiBot(connect_db=False)
    bot_no_db.schedule_restriction_cache_warm(guild_id=111)
    assert len(bot_no_db._background_tasks) == 0

    bot = GrouchiBot(connect_db=True, enable_error_alerts=False, enable_metrics=False)
    with (
        patch("bot.is_client_initialized", return_value=True),
        patch("bot.warm_user_restriction_cache", new=AsyncMock()) as mock_warm,
    ):
        bot.schedule_restriction_cache_warm(guild_id=111)
        assert len(bot._background_tasks) == 1
        await asyncio.gather(*list(bot._background_tasks))
    mock_warm.assert_awaited_once_with(guild_id=111)
    assert len(bot._background_tasks) == 0

    # _run_restriction_cache_preload preloads joined guilds and isolates preload errors
    curr_time = datetime(2026, 12, 11, 0, 5, 0, tzinfo=UTC)
    day = date(2026, 12, 11)
    guild_1 = _make_guild(guild_id=111)
    guild_2 = _make_guild(guild_id=222)
    with (
        patch.object(GrouchiBot, "guilds", new_callable=PropertyMock, return_value=[guild_1, guild_2]),
        patch("bot.is_client_initialized", return_value=True),
        patch("bot.capture_bot_guild_snapshots", new=AsyncMock(return_value=2)),
        patch("bot.sweep_expired_special_availability", new=AsyncMock()),
        patch("bot.preload_server_configs_cache", new=AsyncMock(return_value=2)) as mock_cfg_preload,
        patch("bot.preload_server_timeouts_cache", new=AsyncMock(return_value=2)) as mock_to_preload,
    ):
        assert await bot._run_daily_snapshot_and_maintenance(day=day, curr_time=curr_time) == 2
    mock_cfg_preload.assert_awaited_once_with(server_ids=[111, 222])
    mock_to_preload.assert_awaited_once_with(server_ids=[111, 222], curr_time=curr_time)

    # Preload failure logs warning and does not fail the snapshot wake
    with (
        caplog.at_level(logging.WARNING, logger="grouchibot"),
        patch.object(GrouchiBot, "guilds", new_callable=PropertyMock, return_value=[guild_1]),
        patch("bot.is_client_initialized", return_value=True),
        patch("bot.capture_bot_guild_snapshots", new=AsyncMock(return_value=1)),
        patch("bot.sweep_expired_special_availability", new=AsyncMock()),
        patch("bot.preload_server_configs_cache", new=AsyncMock(side_effect=RuntimeError("preload err"))),
        patch("bot.preload_server_timeouts_cache", new=AsyncMock(return_value=1)),
    ):
        assert await bot._run_daily_snapshot_and_maintenance(day=day, curr_time=curr_time) == 1
    assert any("Background restriction cache preload failed" in rec.message for rec in caplog.records)


async def test_all_registered_slash_commands_define_explicit_defer_policy():
    from utils.interactions import SLASH_DEFER_POLICY_EXTRA_KEY, SlashDeferPolicy

    bot = GrouchiBot(connect_db=False)
    await bot.setup_hook()
    try:
        leaf_commands = [cmd for cmd in bot.tree.walk_commands() if isinstance(cmd, app_commands.Command)]
        assert len(leaf_commands) > 0
        for cmd in leaf_commands:
            policy = cmd.extras.get(SLASH_DEFER_POLICY_EXTRA_KEY)
            assert isinstance(policy, SlashDeferPolicy), (
                f"Slash command {cmd.qualified_name!r} is missing a SlashDeferPolicy in extras"
            )
    finally:
        await bot.close()
