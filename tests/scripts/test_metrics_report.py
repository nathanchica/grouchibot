import json
from datetime import date
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import discord
import pytest

from data.metrics.constants import LATENCY_BUCKET_ORDER
from scripts.metrics_report import (
    post_webhook_embed,
    resolve_cli_options,
    resolve_metrics_webhook_url,
    run_report,
)
from services.metrics import (
    ActivityMetrics,
    DomainTotalsSummary,
    EfficiencyMetrics,
    EngagementMetrics,
    LifecycleMetrics,
    ReportUserTypeFilter,
    SnapshotSummary,
    TopCommandEntry,
    UsageReport,
)


def _sample_report() -> UsageReport:
    return UsageReport(
        start_day=date(2026, 12, 1),
        end_day=date(2026, 12, 9),
        user_type_filter=ReportUserTypeFilter.REGULAR,
        server_id=111,
        engagement=EngagementMetrics(
            unique_active_users=5,
            admin_active_users=0,
            regular_active_users=5,
            unknown_active_users=0,
            avg_dau=2.5,
            peak_dau=4,
            wau=5,
            mau=5,
            stickiness_pct=50.0,
            d7_retention_pct=40.0,
            wow_retention_pct=None,
        ),
        activity=ActivityMetrics(
            slash_commands_ok=12,
            mention_commands_ok=8,
            total_commands_ok=20,
            autocomplete_ok=3,
            autocomplete_restricted=0,
            autocomplete_error=0,
            ui_components=4,
            ui_modals=2,
            ui_restricted=1,
            ui_caller_denied=0,
            commands_rejected=1,
            commands_restricted=1,
            commands_unknown=0,
            commands_error=1,
            command_success_rate_pct=95.24,
            top_commands=(TopCommandEntry(command="slash:fame.raise", count=10),),
            reaction_fame_joins=4,
            reaction_fame_raises=6,
            reaction_fame_drops=1,
        ),
        efficiency=EfficiencyMetrics(
            latency_buckets={
                **dict.fromkeys(LATENCY_BUCKET_ORDER, 0),
                "lt_100ms": 18,
                "100_250ms": 2,
            },
            latency_under_250ms_pct=100.0,
            server_config_cache_hit_pct=None,
            server_config_cache_total=0,
            user_timeout_cache_hit_pct=None,
            user_timeout_cache_total=0,
            avatar_cache_hit_pct=None,
            avatar_cache_total=0,
            reaction_fast_path_dropped=0,
            reaction_fast_path_passed=0,
            reaction_fast_path_drop_pct=None,
            debouncer_edits_scheduled=0,
            debouncer_edits_coalesced=0,
            debouncer_edits_sent=0,
            debouncer_reduction_pct=None,
            db_retries_operations=0,
            db_retries_attempted=0,
            db_retries_recovered=0,
            db_retries_exhausted=0,
            mention_idempotency_deduplicated=0,
            fame_reaction_duplicates_blocked=0,
        ),
        lifecycle=LifecycleMetrics(
            party_created=2,
            party_deleted=0,
            party_member_joined=4,
            party_member_joined_temporary=1,
            party_member_joined_permanent=3,
            party_member_left=1,
            party_member_added=1,
            party_member_removed=0,
            party_member_moved=1,
            party_temp_expired_swept=0,
            timeout_created=0,
            timeout_cancelled=0,
        ),
        snapshots=SnapshotSummary(
            latest_snapshot_day=date(2026, 12, 9),
            latest_guild_count=1,
            latest_member_reach=80,
            latest_active_parties=2,
            latest_active_party_members=6,
            latest_custom_config_guilds=1,
        ),
        domain_totals=DomainTotalsSummary(
            fame_transactions_by_source={"fame_raise_command": 10},
            unique_fame_givers=4,
            unique_fame_receivers=5,
            fame_messages_created=2,
            avg_fame_message_joins=2.0,
            active_parties_by_category={"boss": 2},
            active_party_members=6,
        ),
    )


def test_resolve_cli_options_parses_defaults_ranges_exclude_today_and_user_types():
    default_opts = resolve_cli_options([], today=date(2026, 12, 30))
    assert default_opts.start_day == date(2026, 12, 1)
    assert default_opts.end_day == date(2026, 12, 30)
    assert default_opts.user_type_filter is ReportUserTypeFilter.ALL
    assert default_opts.output_format == "text"

    exclude_today_opts = resolve_cli_options(["--days", "7", "--exclude-today"], today=date(2026, 12, 30))
    assert exclude_today_opts.start_day == date(2026, 12, 23)
    assert exclude_today_opts.end_day == date(2026, 12, 29)

    custom_opts = resolve_cli_options(
        [
            "--start",
            "2026-12-01",
            "--end",
            "2026-12-09",
            "--user-type",
            "non-system",
            "--server-id",
            "111",
            "--format",
            "webhook",
            "--dry-run",
        ]
    )
    assert custom_opts.start_day == date(2026, 12, 1)
    assert custom_opts.end_day == date(2026, 12, 9)
    assert custom_opts.user_type_filter is ReportUserTypeFilter.NON_SYSTEM
    assert custom_opts.server_id == 111
    assert custom_opts.output_format == "webhook"
    assert custom_opts.dry_run is True

    for bad_args in (
        ["--start", "2026-12-01"],
        ["--days", "7", "--start", "2026-12-01", "--end", "2026-12-07"],
        ["--exclude-today", "--start", "2026-12-01", "--end", "2026-12-07"],
        ["--start", "2026-12-10", "--end", "2026-12-01"],
        ["--days", "0"],
    ):
        with pytest.raises(SystemExit):
            resolve_cli_options(bad_args)


def test_resolve_metrics_webhook_url_prefers_explicit_then_metrics_env_then_alert_env(
    monkeypatch: pytest.MonkeyPatch,
):
    metrics_hook = "https://discord.com/api/webhooks/111111/metrics_tok"
    alert_hook = "https://discord.com/api/webhooks/222222/alert_tok"
    explicit_hook = "https://discord.com/api/webhooks/333333/explicit_tok"

    monkeypatch.setenv("METRICS_WEBHOOK_URL", metrics_hook)
    monkeypatch.setenv("ALERT_WEBHOOK_URL", alert_hook)
    assert resolve_metrics_webhook_url(explicit_url=explicit_hook) == explicit_hook
    assert resolve_metrics_webhook_url(explicit_url=None) == metrics_hook

    monkeypatch.delenv("METRICS_WEBHOOK_URL", raising=False)
    assert resolve_metrics_webhook_url(explicit_url=None) == alert_hook

    monkeypatch.delenv("ALERT_WEBHOOK_URL", raising=False)
    with pytest.raises(ValueError, match="valid Discord webhook URL"):
        resolve_metrics_webhook_url(explicit_url=None)


async def test_run_report_outputs_text_json_and_webhook_dry_run_and_posts(capsys: pytest.CaptureFixture[str]):
    sample = _sample_report()

    with (
        patch("scripts.metrics_report.is_configured_database_url", return_value=True),
        patch("scripts.metrics_report.init_client") as mock_init,
        patch("scripts.metrics_report.close_client", new=AsyncMock()) as mock_close,
        patch("scripts.metrics_report.build_usage_report", new=AsyncMock(return_value=sample)),
    ):
        rc_text = await run_report(
            options=resolve_cli_options(["--start", "2026-12-01", "--end", "2026-12-09", "--user-type", "regular"])
        )
        assert rc_text == 0
        assert "Grouchibot Usage Report" in capsys.readouterr().out

        rc_json = await run_report(
            options=resolve_cli_options(["--start", "2026-12-01", "--end", "2026-12-09", "--format", "json"])
        )
        assert rc_json == 0
        parsed_json = json.loads(capsys.readouterr().out)
        assert parsed_json["user_type_filter"] == "regular"
        assert parsed_json["activity"]["total_commands_ok"] == 20

        rc_dry = await run_report(
            options=resolve_cli_options(
                ["--start", "2026-12-01", "--end", "2026-12-09", "--format", "webhook", "--dry-run"]
            )
        )
        assert rc_dry == 0
        parsed_webhook = json.loads(capsys.readouterr().out)
        assert parsed_webhook["embeds"][0]["title"].startswith("Grouchibot Usage Digest")

        with patch("scripts.metrics_report.post_webhook_embed", new=AsyncMock()) as mock_post:
            rc_post = await run_report(
                options=resolve_cli_options(
                    [
                        "--start",
                        "2026-12-01",
                        "--end",
                        "2026-12-09",
                        "--format",
                        "webhook",
                        "--webhook-url",
                        "https://discord.com/api/webhooks/111111/valid_tok",
                    ]
                )
            )
        assert rc_post == 0
        mock_post.assert_awaited_once()
        assert mock_init.call_count == 4
        assert mock_close.await_count == 4


async def test_post_webhook_embed_delivers_via_discord_webhook_and_redacts_url_on_error():
    secret_url = "https://discord.com/api/webhooks/111111/super_secret_token_value"
    embed = discord.Embed(title="Digest")

    fake_session = MagicMock()
    fake_session.__aenter__ = AsyncMock(return_value=fake_session)
    fake_session.__aexit__ = AsyncMock(return_value=False)

    fake_webhook = MagicMock()
    fake_webhook.send = AsyncMock()

    with (
        patch("scripts.metrics_report.aiohttp.ClientSession", return_value=fake_session),
        patch("scripts.metrics_report.discord.Webhook.from_url", return_value=fake_webhook) as mock_from_url,
    ):
        await post_webhook_embed(webhook_url=secret_url, embed=embed)

    mock_from_url.assert_called_once_with(secret_url, session=fake_session)
    fake_webhook.send.assert_awaited_once()

    fake_webhook.send = AsyncMock(side_effect=aiohttp.ClientError(f"failed posting to {secret_url}"))
    with (
        patch("scripts.metrics_report.aiohttp.ClientSession", return_value=fake_session),
        patch("scripts.metrics_report.discord.Webhook.from_url", return_value=fake_webhook),
        pytest.raises(RuntimeError) as exc_info,
    ):
        await post_webhook_embed(webhook_url=secret_url, embed=embed)

    assert "super_secret_token_value" not in str(exc_info.value)
    assert "[REDACTED" in str(exc_info.value)
