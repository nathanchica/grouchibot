from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from core.bot import GrouchiBot
from data.guild_applications.cache.lifecycle import GuildApplicationsIndexLoadCounts


async def test_setup_hook_connect_db_false_loads_only_non_private_py_cogs():
    bot = GrouchiBot(connect_db=False)

    with (
        patch("core.lifecycle.require_alert_webhook_url") as mock_require_webhook,
        patch("core.lifecycle.init_client") as mock_init_client,
        patch("core.lifecycle.ping_database") as mock_ping,
        patch("core.lifecycle.os.listdir", return_value=["_admin.py", "README.md", "server_config.py", "fame.py"]),
        patch.object(bot, "load_extension", new=AsyncMock()) as mock_load_ext,
    ):
        await bot.setup_hook()

    mock_require_webhook.assert_not_called()
    mock_init_client.assert_not_called()
    mock_ping.assert_not_awaited()
    assert bot.error_alert_handler is None
    assert [call.args[0] for call in mock_load_ext.await_args_list] == ["cogs.server_config", "cogs.fame"]


async def test_setup_hook_connect_db_true_validates_database_and_propagates_cog_errors():
    bot = GrouchiBot(connect_db=True)
    webhook_url = "https://discord.com/api/webhooks/123456/token"

    # Missing/invalid ALERT_WEBHOOK_URL fails fast before DB or cogs
    with (
        patch(
            "core.lifecycle.require_alert_webhook_url",
            side_effect=ValueError("ALERT_WEBHOOK_URL is missing or invalid"),
        ),
        patch("core.lifecycle.init_client") as mock_init_client,
        patch.object(bot, "load_extension", new=AsyncMock()) as mock_load_ext,
        pytest.raises(ValueError, match="ALERT_WEBHOOK_URL is missing or invalid"),
    ):
        await bot.setup_hook()
    mock_init_client.assert_not_called()
    mock_load_ext.assert_not_awaited()
    assert bot.error_alert_handler is None

    # Unconfigured DATABASE_URL fails fast
    with (
        patch("core.lifecycle.require_alert_webhook_url", return_value=webhook_url),
        patch("core.lifecycle.is_configured_database_url", return_value=False),
        patch("core.lifecycle.init_client") as mock_init_client,
        patch.object(bot, "load_extension", new=AsyncMock()) as mock_load_ext,
        pytest.raises(ValueError, match="DATABASE_URL is missing or not set"),
    ):
        await bot.setup_hook()
    mock_init_client.assert_not_called()
    mock_load_ext.assert_not_awaited()
    assert bot.error_alert_handler is None

    # Ping failure aborts cog loading without starting error alerter
    with (
        patch("core.lifecycle.require_alert_webhook_url", return_value=webhook_url),
        patch("core.lifecycle.is_configured_database_url", return_value=True),
        patch("core.lifecycle.init_client") as mock_init_client,
        patch("core.lifecycle.ping_database", new=AsyncMock(side_effect=RuntimeError("ping failed"))),
        patch.object(bot, "load_extension", new=AsyncMock()) as mock_load_ext,
        pytest.raises(RuntimeError, match="ping failed"),
    ):
        await bot.setup_hook()
    mock_init_client.assert_called_once_with()
    mock_load_ext.assert_not_awaited()
    assert bot.error_alert_handler is None

    # Cog load failure propagates without starting error alerter
    with (
        patch("core.lifecycle.require_alert_webhook_url", return_value=webhook_url),
        patch("core.lifecycle.is_configured_database_url", return_value=True),
        patch("core.lifecycle.init_client"),
        patch("core.lifecycle.ping_database", new=AsyncMock()),
        patch("core.lifecycle.load_server_config_cache", new=AsyncMock(return_value=1)),
        patch("core.lifecycle.load_user_timeout_cache", new=AsyncMock(return_value=0)),
        patch("core.lifecycle.load_rotation_channel_cache", new=AsyncMock(return_value=0)),
        patch("core.lifecycle.load_guild_applications_config_cache", new=AsyncMock(return_value=0)),
        patch(
            "core.lifecycle.load_guild_applications_indexes",
            new=AsyncMock(return_value=GuildApplicationsIndexLoadCounts(tracked_threads=0, indexed_applications=0)),
        ),
        patch("core.lifecycle.os.listdir", return_value=["server_config.py"]),
        patch.object(bot, "load_extension", new=AsyncMock(side_effect=RuntimeError("bad cog"))),
        pytest.raises(RuntimeError, match="bad cog"),
    ):
        await bot.setup_hook()
    assert bot.error_alert_handler is None

    # Startup cache preload failure aborts cog loading without starting error alerter
    with (
        patch("core.lifecycle.require_alert_webhook_url", return_value=webhook_url),
        patch("core.lifecycle.is_configured_database_url", return_value=True),
        patch("core.lifecycle.init_client"),
        patch("core.lifecycle.ping_database", new=AsyncMock()),
        patch("core.lifecycle.load_server_config_cache", new=AsyncMock(side_effect=RuntimeError("cache load failed"))),
        patch("core.lifecycle.load_user_timeout_cache", new=AsyncMock(return_value=0)),
        patch("core.lifecycle.load_rotation_channel_cache", new=AsyncMock(return_value=0)),
        patch("core.lifecycle.load_guild_applications_config_cache", new=AsyncMock(return_value=0)),
        patch(
            "core.lifecycle.load_guild_applications_indexes",
            new=AsyncMock(return_value=GuildApplicationsIndexLoadCounts(tracked_threads=0, indexed_applications=0)),
        ),
        patch.object(bot, "load_extension", new=AsyncMock()) as mock_load_ext,
        pytest.raises(RuntimeError, match="cache load failed"),
    ):
        await bot.setup_hook()
    mock_load_ext.assert_not_awaited()
    assert bot.error_alert_handler is None

    # Rotation channel cache preload failure aborts cog loading without starting error alerter
    with (
        patch("core.lifecycle.require_alert_webhook_url", return_value=webhook_url),
        patch("core.lifecycle.is_configured_database_url", return_value=True),
        patch("core.lifecycle.init_client"),
        patch("core.lifecycle.ping_database", new=AsyncMock()),
        patch("core.lifecycle.load_server_config_cache", new=AsyncMock(return_value=1)),
        patch("core.lifecycle.load_user_timeout_cache", new=AsyncMock(return_value=0)),
        patch(
            "core.lifecycle.load_rotation_channel_cache",
            new=AsyncMock(side_effect=RuntimeError("rotation cache load failed")),
        ),
        patch("core.lifecycle.load_guild_applications_config_cache", new=AsyncMock(return_value=0)),
        patch(
            "core.lifecycle.load_guild_applications_indexes",
            new=AsyncMock(return_value=GuildApplicationsIndexLoadCounts(tracked_threads=0, indexed_applications=0)),
        ),
        patch.object(bot, "load_extension", new=AsyncMock()) as mock_load_ext,
        pytest.raises(RuntimeError, match="rotation cache load failed"),
    ):
        await bot.setup_hook()
    mock_load_ext.assert_not_awaited()
    assert bot.error_alert_handler is None

    # Guild applications config cache preload failure aborts cog loading without starting error alerter
    with (
        patch("core.lifecycle.require_alert_webhook_url", return_value=webhook_url),
        patch("core.lifecycle.is_configured_database_url", return_value=True),
        patch("core.lifecycle.init_client"),
        patch("core.lifecycle.ping_database", new=AsyncMock()),
        patch("core.lifecycle.load_server_config_cache", new=AsyncMock(return_value=1)),
        patch("core.lifecycle.load_user_timeout_cache", new=AsyncMock(return_value=0)),
        patch("core.lifecycle.load_rotation_channel_cache", new=AsyncMock(return_value=0)),
        patch(
            "core.lifecycle.load_guild_applications_config_cache",
            new=AsyncMock(side_effect=RuntimeError("guild app config cache load failed")),
        ),
        patch(
            "core.lifecycle.load_guild_applications_indexes",
            new=AsyncMock(return_value=GuildApplicationsIndexLoadCounts(tracked_threads=0, indexed_applications=0)),
        ),
        patch.object(bot, "load_extension", new=AsyncMock()) as mock_load_ext,
        pytest.raises(RuntimeError, match="guild app config cache load failed"),
    ):
        await bot.setup_hook()
    mock_load_ext.assert_not_awaited()
    assert bot.error_alert_handler is None

    # Guild applications index preload failure aborts cog loading without starting error alerter
    with (
        patch("core.lifecycle.require_alert_webhook_url", return_value=webhook_url),
        patch("core.lifecycle.is_configured_database_url", return_value=True),
        patch("core.lifecycle.init_client"),
        patch("core.lifecycle.ping_database", new=AsyncMock()),
        patch("core.lifecycle.load_server_config_cache", new=AsyncMock(return_value=1)),
        patch("core.lifecycle.load_user_timeout_cache", new=AsyncMock(return_value=0)),
        patch("core.lifecycle.load_rotation_channel_cache", new=AsyncMock(return_value=0)),
        patch("core.lifecycle.load_guild_applications_config_cache", new=AsyncMock(return_value=0)),
        patch(
            "core.lifecycle.load_guild_applications_indexes",
            new=AsyncMock(side_effect=RuntimeError("guild app index load failed")),
        ),
        patch.object(bot, "load_extension", new=AsyncMock()) as mock_load_ext,
        pytest.raises(RuntimeError, match="guild app index load failed"),
    ):
        await bot.setup_hook()
    mock_load_ext.assert_not_awaited()
    assert bot.error_alert_handler is None


async def test_setup_hook_and_close_manage_db_lifecycle():
    webhook_url = "https://discord.com/api/webhooks/123456/token"
    mock_handler = MagicMock()
    mock_handler.start = MagicMock()
    mock_handler.aclose = AsyncMock()
    startup_time = datetime(2026, 12, 11, 12, 0, 0, tzinfo=UTC)

    bot_with_db = GrouchiBot(connect_db=True)
    with (
        patch("core.lifecycle.require_alert_webhook_url", return_value=webhook_url) as mock_require_webhook,
        patch("core.lifecycle.DiscordErrorAlertHandler", return_value=mock_handler) as mock_handler_cls,
        patch("core.lifecycle.is_configured_database_url", return_value=True),
        patch("core.lifecycle.init_client") as mock_init_client,
        patch("core.lifecycle.ping_database", new=AsyncMock()) as mock_ping,
        patch("core.lifecycle._utc_now", return_value=startup_time),
        patch("core.lifecycle.load_server_config_cache", new=AsyncMock(return_value=2)) as mock_load_configs,
        patch("core.lifecycle.load_user_timeout_cache", new=AsyncMock(return_value=1)) as mock_load_timeouts,
        patch("core.lifecycle.load_rotation_channel_cache", new=AsyncMock(return_value=3)) as mock_load_channels,
        patch(
            "core.lifecycle.load_guild_applications_config_cache", new=AsyncMock(return_value=4)
        ) as mock_load_app_cfgs,
        patch(
            "core.lifecycle.load_guild_applications_indexes",
            new=AsyncMock(return_value=GuildApplicationsIndexLoadCounts(tracked_threads=5, indexed_applications=6)),
        ) as mock_load_app_indexes,
        patch("core.lifecycle.os.listdir", return_value=["time.py"]),
        patch.object(bot_with_db, "load_extension", new=AsyncMock()) as mock_load_ext,
    ):
        await bot_with_db.setup_hook()
    mock_require_webhook.assert_called_once_with()
    mock_handler_cls.assert_called_once_with(webhook_url=webhook_url)
    mock_handler.start.assert_called_once_with()
    mock_init_client.assert_called_once_with()
    mock_ping.assert_awaited_once_with()
    mock_load_configs.assert_awaited_once_with()
    mock_load_timeouts.assert_awaited_once_with(curr_time=startup_time)
    mock_load_channels.assert_awaited_once_with()
    mock_load_app_cfgs.assert_awaited_once_with()
    mock_load_app_indexes.assert_awaited_once_with()
    mock_load_ext.assert_awaited_once_with("cogs.time")
    assert bot_with_db.error_alert_handler is mock_handler

    with (
        patch("core.lifecycle.close_client", new=AsyncMock()) as mock_close_client,
        patch("core.lifecycle.close_classicrank_client", new=AsyncMock()) as mock_close_classicrank,
        patch("core.lifecycle.aclose_classicrank_warmups", new=AsyncMock()) as mock_aclose_warmups,
        patch("core.lifecycle.clear_server_config_cache") as mock_clear_configs,
        patch("core.lifecycle.clear_user_timeout_cache") as mock_clear_timeouts,
        patch("core.lifecycle.clear_rotation_channel_cache") as mock_clear_channels,
        patch("core.lifecycle.clear_sticky_board_store") as mock_clear_sticky,
        patch("core.lifecycle.clear_guild_applications_caches") as mock_clear_app_caches,
    ):
        await bot_with_db.close()
    mock_handler.aclose.assert_awaited_once_with()
    mock_aclose_warmups.assert_awaited_once_with()
    mock_close_classicrank.assert_awaited_once_with()
    mock_close_client.assert_awaited_once_with()
    mock_clear_configs.assert_called_once_with()
    mock_clear_timeouts.assert_called_once_with()
    mock_clear_channels.assert_called_once_with()
    mock_clear_sticky.assert_called_once_with()
    mock_clear_app_caches.assert_called_once_with()
    assert bot_with_db.error_alert_handler is None

    bot_no_db = GrouchiBot(connect_db=False)
    with (
        patch("core.lifecycle.close_client", new=AsyncMock()) as mock_close_client,
        patch("core.lifecycle.close_classicrank_client", new=AsyncMock()) as mock_close_classicrank,
        patch("core.lifecycle.aclose_classicrank_warmups", new=AsyncMock()) as mock_aclose_warmups,
        patch("core.lifecycle.clear_server_config_cache") as mock_clear_configs,
        patch("core.lifecycle.clear_user_timeout_cache") as mock_clear_timeouts,
        patch("core.lifecycle.clear_rotation_channel_cache") as mock_clear_channels,
        patch("core.lifecycle.clear_sticky_board_store") as mock_clear_sticky,
        patch("core.lifecycle.clear_guild_applications_caches") as mock_clear_app_caches,
    ):
        await bot_no_db.close()
    mock_aclose_warmups.assert_awaited_once_with()
    mock_close_classicrank.assert_awaited_once_with()
    mock_close_client.assert_not_awaited()
    mock_clear_configs.assert_not_called()
    mock_clear_timeouts.assert_not_called()
    mock_clear_channels.assert_not_called()
    mock_clear_sticky.assert_not_called()
    mock_clear_app_caches.assert_not_called()

    # close() still clears caches if close_client() raises
    bot_close_err = GrouchiBot(connect_db=True)
    with (
        patch("core.lifecycle.close_client", new=AsyncMock(side_effect=RuntimeError("dispose failed"))),
        patch("core.lifecycle.close_classicrank_client", new=AsyncMock()),
        patch("core.lifecycle.clear_server_config_cache") as mock_err_clear_configs,
        patch("core.lifecycle.clear_user_timeout_cache") as mock_err_clear_timeouts,
        patch("core.lifecycle.clear_rotation_channel_cache") as mock_err_clear_channels,
        patch("core.lifecycle.clear_sticky_board_store") as mock_err_clear_sticky,
        patch("core.lifecycle.clear_guild_applications_caches") as mock_err_clear_app_caches,
        pytest.raises(RuntimeError, match="dispose failed"),
    ):
        await bot_close_err.close()
    mock_err_clear_configs.assert_called_once_with()
    mock_err_clear_timeouts.assert_called_once_with()
    mock_err_clear_channels.assert_called_once_with()
    mock_err_clear_sticky.assert_called_once_with()
    mock_err_clear_app_caches.assert_called_once_with()


async def test_close_still_closes_client_and_clears_state_when_alert_handler_aclose_raises():
    bot = GrouchiBot(connect_db=True)
    failing_handler = MagicMock()
    failing_handler.aclose = AsyncMock(side_effect=RuntimeError("alert close failed"))
    bot.error_alert_handler = failing_handler

    with (
        patch("core.lifecycle.close_client", new=AsyncMock()) as mock_close_client,
        patch("core.lifecycle.close_classicrank_client", new=AsyncMock()) as mock_close_classicrank,
        patch("core.lifecycle.aclose_classicrank_warmups", new=AsyncMock()) as mock_aclose_warmups,
        pytest.raises(RuntimeError, match="alert close failed"),
    ):
        await bot.close()

    failing_handler.aclose.assert_awaited_once_with()
    mock_aclose_warmups.assert_awaited_once_with()
    mock_close_classicrank.assert_awaited_once_with()
    mock_close_client.assert_awaited_once_with()
    assert bot.error_alert_handler is None


async def test_setup_hook_daily_snapshot_flushes_swept_and_passive_metrics_in_single_wake():
    from data.metrics.constants import GLOBAL_METRIC_SERVER_ID, MetricName, MetricUserType
    from data.metrics.types import FlushUsageMetricsResult
    from utils.metrics import increment_metric

    async def _sweep_and_record(*, curr_time: datetime) -> MagicMock:
        assert curr_time.tzinfo is UTC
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
        patch("core.lifecycle.is_configured_database_url", return_value=True),
        patch("core.lifecycle.init_client"),
        patch("core.lifecycle.ping_database", new=AsyncMock()),
        patch("core.lifecycle.load_server_config_cache", new=AsyncMock(return_value=0)),
        patch("core.lifecycle.load_user_timeout_cache", new=AsyncMock(return_value=0)),
        patch("core.lifecycle.load_rotation_channel_cache", new=AsyncMock(return_value=0)),
        patch("core.lifecycle.load_guild_applications_config_cache", new=AsyncMock(return_value=0)),
        patch(
            "core.lifecycle.load_guild_applications_indexes",
            new=AsyncMock(return_value=GuildApplicationsIndexLoadCounts(tracked_threads=0, indexed_applications=0)),
        ),
        patch("core.lifecycle.os.listdir", return_value=[]),
        patch("core.lifecycle.close_client", new=AsyncMock()),
        patch("core.lifecycle.close_classicrank_client", new=AsyncMock()),
        patch("core.maintenance.is_client_initialized", return_value=True),
        patch("core.bot.capture_bot_guild_snapshots", new=mock_snapshot),
        patch("core.lifecycle.flush_usage_metrics", new=mock_flush),
        patch("core.maintenance.sweep_expired_special_availability", new=mock_sweep),
        patch("core.maintenance.prune_rotation_history", new=AsyncMock()),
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
            assert mock_sweep.await_args is not None
            assert mock_snapshot.await_args is not None
            assert mock_sweep.await_args.kwargs["curr_time"] == mock_snapshot.await_args.kwargs["curr_time"]

            mock_flush.assert_awaited_once()
            assert mock_flush.await_args is not None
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
