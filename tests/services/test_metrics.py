from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from data.metrics.constants import MetricActorType, MetricName, MetricUserType
from data.metrics.models import UsageDailySnapshot
from data.metrics.types import ActorDayRecord, DomainUsageTotals, GuildSnapshotInput
from data.server_config.cache import clear_server_config_cache, get_cached_server_config, peek_cached_server_config
from data.server_config.models import ServerConfig, ServerConfigRole
from domain.server_config.constants import EmbedColor, ServerConfigRoleType
from services.metrics import (
    ReportUserTypeFilter,
    build_usage_report,
    build_usage_report_embed,
    build_usage_report_webhook_payload,
    capture_bot_guild_snapshots,
    format_usage_report_text,
    parse_report_user_type_filter,
    resolve_metric_user_type,
    usage_report_to_dict,
)


def _make_member(
    *,
    role_ids: tuple[int, ...] = (),
    moderate_members: bool = False,
    administrator: bool = False,
) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.roles = [MagicMock(id=rid) for rid in role_ids]
    member.guild_permissions = discord.Permissions(
        moderate_members=moderate_members,
        administrator=administrator,
    )
    return member


def test_resolve_metric_user_type_uses_peek_cache_and_zero_db_queries(monkeypatch: pytest.MonkeyPatch):
    clear_server_config_cache()
    try:
        # Uncached guild -> falls back to Discord permissions without DB calls
        assert (
            resolve_metric_user_type(
                guild_id=111,
                user=_make_member(moderate_members=True),
            )
            is MetricUserType.ADMIN
        )
        assert (
            resolve_metric_user_type(
                guild_id=111,
                user=_make_member(moderate_members=False),
            )
            is MetricUserType.REGULAR
        )
        assert resolve_metric_user_type(guild_id=None, user=_make_member(administrator=True)) is MetricUserType.UNKNOWN
        assert resolve_metric_user_type(guild_id=111, user=SimpleNamespace(id=222)) is MetricUserType.UNKNOWN

        # Explicit config with custom admin role overrides Discord permissions
        cfg = ServerConfig(
            server_id=111,
            embed_color=EmbedColor.AQUA,
            roles=[ServerConfigRole(server_id=111, role_id=999, role_type=ServerConfigRoleType.ADMIN)],
        )
        assert (
            resolve_metric_user_type(
                guild_id=111,
                user=_make_member(role_ids=(999,), moderate_members=False),
                config=cfg,
            )
            is MetricUserType.ADMIN
        )
        assert (
            resolve_metric_user_type(
                guild_id=111,
                user=_make_member(role_ids=(123,), administrator=True),
                config=cfg,
            )
            is MetricUserType.REGULAR
        )

        # Peek cache path: zero DB reads
        assert peek_cached_server_config(server_id=111) is None
    finally:
        clear_server_config_cache()


async def test_resolve_metric_user_type_reads_populated_peek_cache(monkeypatch: pytest.MonkeyPatch):
    clear_server_config_cache()
    try:
        cfg = ServerConfig(
            server_id=111,
            embed_color=EmbedColor.AQUA,
            roles=[ServerConfigRole(server_id=111, role_id=777, role_type=ServerConfigRoleType.ADMIN)],
        )
        select_mock = AsyncMock(return_value=cfg)
        monkeypatch.setattr("data.server_config.cache.executors.select_server_config", select_mock)
        monkeypatch.setattr("data.server_config.cache.run_read", lambda fn: fn(MagicMock()))

        await get_cached_server_config(server_id=111)
        assert select_mock.await_count == 1

        # Now synchronous peek cache has role 777 and does zero DB calls
        assert resolve_metric_user_type(guild_id=111, user=_make_member(role_ids=(777,))) is MetricUserType.ADMIN
        assert (
            resolve_metric_user_type(guild_id=111, user=_make_member(role_ids=(123,), administrator=True))
            is MetricUserType.REGULAR
        )
        assert select_mock.await_count == 1
    finally:
        clear_server_config_cache()


async def test_capture_bot_guild_snapshots_collects_guilds():
    bot = MagicMock(spec=discord.Client)
    g1 = SimpleNamespace(id=111, member_count=42)
    g2 = SimpleNamespace(id=222, member_count=None)
    bot.guilds = [g1, g2]
    curr_time = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)

    with patch("services.metrics.record_daily_guild_snapshots", new=AsyncMock(return_value=2)) as mock_record:
        saved = await capture_bot_guild_snapshots(bot=bot, day=date(2026, 12, 9), curr_time=curr_time)

    assert saved == 2
    mock_record.assert_awaited_once_with(
        day=date(2026, 12, 9),
        guilds=[
            GuildSnapshotInput(server_id=111, member_count=42),
            GuildSnapshotInput(server_id=222, member_count=0),
        ],
        curr_time=curr_time,
    )

    # Pre-READY bot defers snapshot without writing empty state
    unready_bot = MagicMock(spec=discord.Client)
    unready_bot.is_ready.return_value = False
    unready_bot.guilds = []
    with patch("services.metrics.record_daily_guild_snapshots", new=AsyncMock()) as mock_skip:
        deferred = await capture_bot_guild_snapshots(bot=unready_bot, day=date(2026, 12, 9), curr_time=curr_time)
    assert deferred is None
    mock_skip.assert_not_awaited()


async def test_build_usage_report_computes_retention_efficiency_and_user_type_filtering():
    start_day = date(2026, 12, 1)
    end_day = date(2026, 12, 14)
    curr_time = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)

    actor_days = [
        # Regular user active on Dec 1, Dec 8 (D7 retained!), and Dec 14
        ActorDayRecord(day=date(2026, 12, 1), user_id=10, user_type=MetricActorType.REGULAR),
        ActorDayRecord(day=date(2026, 12, 8), user_id=10, user_type=MetricActorType.REGULAR),
        ActorDayRecord(day=date(2026, 12, 14), user_id=10, user_type=MetricActorType.REGULAR),
        # Admin user active on Dec 2 only
        ActorDayRecord(day=date(2026, 12, 2), user_id=20, user_type=MetricActorType.ADMIN),
    ]
    all_totals = {
        "cmd.slash.fame.raise.ok": 8,
        "cmd.mention.config.show.ok": 2,
        "cmd.slash.fame.raise.rejected": 3,
        "cmd.slash.fame.raise.error": 2,
        "cmd.autocomplete.party.join.ok": 5,
        "cmd.autocomplete.party.join.restricted": 1,
        "cmd.autocomplete.party.join.error": 1,
        "latency.cmd_slash.lt_100ms": 9,
        "latency.cmd_slash.ge_1000ms": 1,
        MetricName.CACHE_SERVER_CONFIG_HIT: 90,
        MetricName.CACHE_SERVER_CONFIG_MISS: 10,
        MetricName.DEBOUNCER_FAME_EDIT_SCHEDULED: 10,
        MetricName.DEBOUNCER_FAME_EDIT_COALESCED: 6,
        MetricName.REACTION_FAST_PATH_DROPPED: 19,
        MetricName.REACTION_FAST_PATH_PASSED: 1,
        MetricName.REACTION_FAME_JOIN_APPLIED: 1,
        MetricName.DB_RETRY_OPERATIONS: 2,
        MetricName.DB_RETRY_ATTEMPTED: 3,
        MetricName.DB_RETRY_RECOVERED: 1,
        MetricName.DB_RETRY_EXHAUSTED: 1,
        MetricName.PARTY_MEMBER_JOINED: 5,
        MetricName.PARTY_MEMBER_JOINED_PERMANENT: 3,
        MetricName.PARTY_MEMBER_JOINED_TEMPORARY: 2,
    }
    snapshots = [
        UsageDailySnapshot(
            day=date(2026, 12, 14),
            server_id=111,
            member_count=120,
            active_parties=4,
            active_party_members=18,
            has_custom_config=True,
            captured_at=curr_time,
        )
    ]
    domain_totals = DomainUsageTotals(
        fame_transactions_by_source=(("fame_raise_command", 8),),
        unique_fame_givers=2,
        unique_fame_receivers=3,
        fame_messages_created=1,
        avg_fame_message_joins=2.0,
        active_parties_by_category=(("boss", 4),),
        active_party_members=18,
    )

    with (
        patch("services.metrics.get_usage_counter_totals", new=AsyncMock(return_value=all_totals)) as mock_counters,
        patch("services.metrics.get_usage_actor_days", new=AsyncMock(return_value=actor_days)) as mock_actors,
        patch("services.metrics.get_usage_snapshots", new=AsyncMock(return_value=snapshots)),
        patch("services.metrics.get_domain_usage_totals", new=AsyncMock(return_value=domain_totals)),
    ):
        all_report = await build_usage_report(
            start_day=start_day,
            end_day=end_day,
            user_type_filter=ReportUserTypeFilter.ALL,
            curr_time=curr_time,
        )

    assert mock_counters.await_args is not None
    assert mock_counters.await_args.kwargs["exclude_user_type"] is None
    # Actor lookback extends back at least 29 days from end_day
    assert mock_actors.await_args is not None
    assert mock_actors.await_args.kwargs["start_day"] == date(2026, 11, 15)

    assert all_report.engagement.unique_active_users == 2
    assert all_report.engagement.admin_active_users == 1
    assert all_report.engagement.regular_active_users == 1
    assert all_report.engagement.wau == 1
    assert all_report.engagement.mau == 2
    assert all_report.engagement.d7_retention_pct == pytest.approx(50.0)
    assert all_report.engagement.wow_retention_pct == pytest.approx(50.0)

    assert all_report.activity.total_commands_ok == 10
    assert all_report.activity.commands_rejected == 3
    assert all_report.activity.autocomplete_ok == 5
    assert all_report.activity.autocomplete_restricted == 1
    assert all_report.activity.autocomplete_error == 1
    assert all_report.activity.command_success_rate_pct == pytest.approx((10 / 12) * 100.0)
    assert all_report.efficiency.latency_under_250ms_pct == pytest.approx(90.0)
    assert all_report.efficiency.server_config_cache_hit_pct == pytest.approx(90.0)
    assert all_report.efficiency.debouncer_reduction_pct == pytest.approx(60.0)
    assert all_report.efficiency.reaction_fast_path_passed == 1
    assert all_report.efficiency.reaction_fast_path_drop_pct == pytest.approx(95.0)
    assert all_report.efficiency.db_retries_operations == 2
    assert all_report.efficiency.db_retries_exhausted == 1
    assert all_report.lifecycle.party_member_joined_permanent == 3
    assert all_report.lifecycle.party_member_joined_temporary == 2
    assert all_report.snapshots.latest_guild_count == 1
    assert all_report.snapshots.latest_member_reach == 120

    text_out = format_usage_report_text(report=all_report)
    assert "Grouchibot Usage Report" in text_out
    assert "Debouncer edits:" in text_out
    json_out = usage_report_to_dict(report=all_report)
    assert isinstance(json_out["engagement"], dict)
    assert json_out["engagement"]["unique_active_users"] == 2
    embed_out = build_usage_report_embed(report=all_report, curr_time=curr_time)
    assert (embed_out.title or "").startswith("Grouchibot Usage Digest")
    webhook_out = build_usage_report_webhook_payload(report=all_report, curr_time=curr_time)
    assert isinstance(webhook_out["embeds"], list)
    assert webhook_out["embeds"][0]["title"].startswith("Grouchibot Usage Digest")

    # Regular-only filter excludes admin/system metrics and marks reaction fast-path % as None
    reg_totals = {
        "cmd.slash.fame.raise.ok": 8,
        "cmd.slash.fame.raise.error": 2,
    }
    reg_actors = [a for a in actor_days if a.user_type is MetricActorType.REGULAR]
    with (
        patch("services.metrics.get_usage_counter_totals", new=AsyncMock(return_value=reg_totals)),
        patch("services.metrics.get_usage_actor_days", new=AsyncMock(return_value=reg_actors)),
        patch("services.metrics.get_usage_snapshots", new=AsyncMock(return_value=snapshots)),
        patch("services.metrics.get_domain_usage_totals", new=AsyncMock(return_value=domain_totals)),
    ):
        reg_report = await build_usage_report(
            start_day=start_day,
            end_day=end_day,
            user_type_filter=ReportUserTypeFilter.REGULAR,
            curr_time=curr_time,
        )

    assert reg_report.engagement.unique_active_users == 1
    assert reg_report.engagement.admin_active_users == 0
    assert reg_report.engagement.regular_active_users == 1
    assert reg_report.activity.slash_commands_ok == 8
    assert reg_report.activity.mention_commands_ok == 0
    assert reg_report.efficiency.server_config_cache_hit_pct is None
    assert reg_report.efficiency.reaction_fast_path_drop_pct is None

    # Non-system filter passes exclude_user_type=MetricUserType.SYSTEM to SQL query
    with (
        patch("services.metrics.get_usage_counter_totals", new=AsyncMock(return_value=reg_totals)) as non_sys_mock,
        patch("services.metrics.get_usage_actor_days", new=AsyncMock(return_value=actor_days)),
        patch("services.metrics.get_usage_snapshots", new=AsyncMock(return_value=snapshots)),
        patch("services.metrics.get_domain_usage_totals", new=AsyncMock(return_value=domain_totals)),
    ):
        await build_usage_report(
            start_day=start_day,
            end_day=end_day,
            user_type_filter=ReportUserTypeFilter.NON_SYSTEM,
            curr_time=curr_time,
        )
    assert non_sys_mock.await_args is not None
    assert non_sys_mock.await_args.kwargs["exclude_user_type"] is MetricUserType.SYSTEM

    assert parse_report_user_type_filter(raw="non-system") is ReportUserTypeFilter.NON_SYSTEM
    with pytest.raises(ValueError, match="Invalid user-type filter"):
        parse_report_user_type_filter(raw="bogus")


async def test_short_7_day_window_uses_lookback_for_mau_stickiness_d7_and_wow():
    # 7-day report window (Dec 8 - Dec 14) with prior activity from Nov 15 - Dec 7
    start_day = date(2026, 12, 8)
    end_day = date(2026, 12, 14)
    curr_time = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)

    actor_days = [
        # User 1 active on Dec 1 and Dec 8 (D7 retained into the 7-day report window + WoW retained)
        ActorDayRecord(day=date(2026, 12, 1), user_id=1, user_type=MetricActorType.REGULAR),
        ActorDayRecord(day=date(2026, 12, 8), user_id=1, user_type=MetricActorType.REGULAR),
        # User 2 active on Nov 20 only (contributes to MAU, outside 7-day window)
        ActorDayRecord(day=date(2026, 11, 20), user_id=2, user_type=MetricActorType.UNKNOWN),
    ]
    domain_totals = DomainUsageTotals(
        fame_transactions_by_source=(),
        unique_fame_givers=0,
        unique_fame_receivers=0,
        fame_messages_created=0,
        avg_fame_message_joins=0.0,
        active_parties_by_category=(),
        active_party_members=0,
    )
    with (
        patch("services.metrics.get_usage_counter_totals", new=AsyncMock(return_value={})),
        patch("services.metrics.get_usage_actor_days", new=AsyncMock(return_value=actor_days)),
        patch("services.metrics.get_usage_snapshots", new=AsyncMock(return_value=[])),
        patch("services.metrics.get_domain_usage_totals", new=AsyncMock(return_value=domain_totals)),
    ):
        report = await build_usage_report(start_day=start_day, end_day=end_day, curr_time=curr_time)

    assert report.engagement.unique_active_users == 1
    assert report.engagement.wau == 1
    assert report.engagement.mau == 2
    assert report.engagement.d7_retention_pct == pytest.approx(100.0)
    assert report.engagement.wow_retention_pct == pytest.approx(100.0)
    # 3 active user-days over trailing 30 days (Nov 15..Dec 14) -> avg_dau = 3/30 = 0.1, mau = 2 -> 5.0%
    assert report.engagement.stickiness_pct == pytest.approx(5.0)


async def test_stickiness_uses_trailing_30_day_window_and_webhook_includes_unknown_and_curr_time():
    start_day = date(2026, 10, 1)
    end_day = date(2026, 11, 29)  # 60-day range
    curr_time = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)

    # First 30 days (Oct 1 - Oct 30): 10 users/day -> high overall avg_dau
    # Last 30 days (Oct 31 - Nov 29): 1 user/day -> trailing 30d avg_dau = 1.0, MAU = 1 -> 100% stickiness
    actors: list[ActorDayRecord] = []
    for day_offset in range(30):
        day = start_day + timedelta(days=day_offset)
        for uid in range(1, 11):
            actors.append(ActorDayRecord(day=day, user_id=uid, user_type=MetricActorType.REGULAR))
    for day_offset in range(30, 60):
        day = start_day + timedelta(days=day_offset)
        actors.append(ActorDayRecord(day=day, user_id=100, user_type=MetricActorType.UNKNOWN))

    domain_totals = DomainUsageTotals(
        fame_transactions_by_source=(),
        unique_fame_givers=0,
        unique_fame_receivers=0,
        fame_messages_created=0,
        avg_fame_message_joins=0.0,
        active_parties_by_category=(),
        active_party_members=0,
    )
    with (
        patch("services.metrics.get_usage_counter_totals", new=AsyncMock(return_value={})),
        patch("services.metrics.get_usage_actor_days", new=AsyncMock(return_value=actors)),
        patch("services.metrics.get_usage_snapshots", new=AsyncMock(return_value=[])),
        patch("services.metrics.get_domain_usage_totals", new=AsyncMock(return_value=domain_totals)),
    ):
        report = await build_usage_report(start_day=start_day, end_day=end_day, curr_time=curr_time)

    assert report.engagement.avg_dau == pytest.approx(5.5)
    assert report.engagement.mau == 1
    assert report.engagement.stickiness_pct == pytest.approx(100.0)
    assert report.engagement.unknown_active_users == 1

    custom_time = datetime(2026, 12, 1, 8, 30, 0, tzinfo=UTC)
    payload = build_usage_report_webhook_payload(report=report, curr_time=custom_time)
    assert isinstance(payload["embeds"], list)
    embed = payload["embeds"][0]
    assert embed["timestamp"] == custom_time.isoformat()
    assert "Unknown: 1" in embed["fields"][0]["value"]
