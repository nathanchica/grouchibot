import asyncio
import logging
from datetime import UTC, date, datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from data.classicrank.models import ClassicRankGuildRosterSnapshotRecord
from data.guild_roster_watch.models import ServerGuildRosterWatchConfig, ServerGuildRosterWatchGuild
from data.user_characters.models import UserCharacter
from domain.classicrank.constants import ClassicRankGuildSnapshotKind
from domain.classicrank.errors import ClassicRankError
from domain.guild_roster_watch.models import (
    GuildRosterCaptureResult,
    GuildRosterWatchPassStatus,
    GuildRosterWatchPostStatus,
    UnrecordedGuildRosterWatchPost,
)
from services.classicrank import guild_roster_watch_scheduler as scheduler
from services.classicrank.guild_roster_watch_scheduler import (
    GUILD_ROSTER_WATCH_GRACE_WINDOW,
    GUILD_ROSTER_WATCH_RETRY_BACKOFF_SECONDS,
    compute_guild_roster_watch_sleep_seconds,
    is_within_guild_roster_watch_grace_window,
    run_guild_roster_watch_loop,
    run_guild_roster_watch_pass,
)
from services.classicrank.guild_roster_watch_types import GuildRosterWatchPostResult


def _make_config(
    *,
    server_id: int,
    guild_names: tuple[str, ...] = ("Alpha",),
    channel_id: int = 222,
    baseline_id_start: int = 1,
) -> ServerGuildRosterWatchConfig:
    now = datetime(2026, 12, 14, 12, 0, 0, tzinfo=UTC)
    guilds = [
        ServerGuildRosterWatchGuild(
            server_id=server_id,
            world="windia",
            normalized_guild_name=name.strip().casefold(),
            guild_name=name,
            sort_order=idx,
            baseline_snapshot_id=baseline_id_start + idx,
            created_at=now,
        )
        for idx, name in enumerate(guild_names)
    ]
    return ServerGuildRosterWatchConfig(
        server_id=server_id,
        channel_id=channel_id,
        guilds=guilds,
        created_at=now,
        updated_at=now,
    )


def _make_snapshot(
    *,
    snapshot_id: int,
    guild_name: str,
    utc_day: date,
    member_names: tuple[str, ...] = ("Hero",),
    snapshot_kind: ClassicRankGuildSnapshotKind = ClassicRankGuildSnapshotKind.DAILY,
    captured_at: datetime | None = None,
) -> ClassicRankGuildRosterSnapshotRecord:
    ts = captured_at or datetime(utc_day.year, utc_day.month, utc_day.day, 0, 0, 5, tzinfo=UTC)
    return ClassicRankGuildRosterSnapshotRecord(
        id=snapshot_id,
        world="windia",
        normalized_guild_name=guild_name.strip().casefold(),
        snapshot_kind=snapshot_kind,
        utc_day=utc_day,
        captured_at=ts,
        member_count=len(member_names),
        member_names=list(member_names),
    )


def _make_user_character(*, char_id: int, user_id: int, name: str) -> UserCharacter:
    return UserCharacter(
        id=char_id,
        user_id=user_id,
        name=name,
        normalized_name=name.strip().casefold(),
        created_at=datetime(2026, 12, 14, 12, 0, 0, tzinfo=UTC),
    )


def _make_bot(
    *,
    guilds: dict[int, MagicMock] | None = None,
    is_ready: bool = True,
    is_closed: bool = False,
) -> MagicMock:
    bot = MagicMock(spec=discord.Client)
    bot.is_closed = MagicMock(return_value=is_closed)
    bot.is_ready = MagicMock(return_value=is_ready)
    bot.wait_until_ready = AsyncMock()
    guild_map = guilds or {}
    bot.get_guild.side_effect = guild_map.get
    return bot


def test_grace_window_and_sleep_calculations() -> None:
    assert timedelta(hours=1) == GUILD_ROSTER_WATCH_GRACE_WINDOW
    assert GUILD_ROSTER_WATCH_RETRY_BACKOFF_SECONDS == 600.0

    # Grace window covers [00:00:00 UTC, 01:00:00 UTC), normalizing non-UTC offsets properly.
    assert is_within_guild_roster_watch_grace_window(curr_time=datetime(2026, 12, 15, 0, 0, 0, tzinfo=UTC)) is True
    assert is_within_guild_roster_watch_grace_window(curr_time=datetime(2026, 12, 15, 0, 25, 0, tzinfo=UTC)) is True
    assert is_within_guild_roster_watch_grace_window(curr_time=datetime(2026, 12, 15, 0, 59, 59, tzinfo=UTC)) is True
    assert (
        is_within_guild_roster_watch_grace_window(
            curr_time=datetime(2026, 12, 14, 19, 30, 0, tzinfo=timezone(timedelta(hours=-5)))
        )
        is True
    )
    assert is_within_guild_roster_watch_grace_window(curr_time=datetime(2026, 12, 15, 1, 0, 0, tzinfo=UTC)) is False
    assert is_within_guild_roster_watch_grace_window(curr_time=datetime(2026, 12, 15, 2, 0, 0, tzinfo=UTC)) is False

    with pytest.raises(ValueError, match="grace_window"):
        is_within_guild_roster_watch_grace_window(
            curr_time=datetime(2026, 12, 15, 0, 5, 0, tzinfo=UTC),
            grace_window=timedelta(0),
        )
    with pytest.raises(ValueError, match="grace_window"):
        is_within_guild_roster_watch_grace_window(
            curr_time=datetime(2026, 12, 15, 0, 5, 0, tzinfo=UTC),
            grace_window=timedelta(hours=25),
        )

    # Normal run sleeps until 00:00:01 UTC of the following day.
    assert (
        compute_guild_roster_watch_sleep_seconds(
            started_at=datetime(2026, 12, 15, 2, 0, 0, tzinfo=UTC),
            finished_at=datetime(2026, 12, 15, 2, 0, 0, tzinfo=UTC),
            should_retry=False,
        )
        == 79201.0
    )

    # Transient failure inside grace window backs off 600s if retry fits before 01:00:00 UTC.
    assert (
        compute_guild_roster_watch_sleep_seconds(
            started_at=datetime(2026, 12, 15, 0, 20, 0, tzinfo=UTC),
            finished_at=datetime(2026, 12, 15, 0, 20, 5, tzinfo=UTC),
            should_retry=True,
        )
        == 600.0
    )

    # Retry that would land at or after 01:00:00 UTC sleeps until next day 00:00:01 UTC instead.
    assert (
        compute_guild_roster_watch_sleep_seconds(
            started_at=datetime(2026, 12, 15, 0, 55, 0, tzinfo=UTC),
            finished_at=datetime(2026, 12, 15, 0, 55, 0, tzinfo=UTC),
            should_retry=True,
        )
        == 83101.0
    )


async def test_run_guild_roster_watch_skips_cleanly_when_api_key_unset(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    bot = _make_bot()
    active_cfg_mock = AsyncMock()
    capture_mock = AsyncMock()
    post_mock = AsyncMock()
    monkeypatch.setattr(scheduler, "get_active_guild_roster_watch_configs", active_cfg_mock)
    monkeypatch.setattr(scheduler, "capture_daily_guild_rosters", capture_mock)
    monkeypatch.setattr(scheduler, "post_guild_roster_watch_update", post_mock)
    monkeypatch.setattr(scheduler, "is_client_initialized", lambda: True)

    pending_entry = UnrecordedGuildRosterWatchPost(
        server_id=111,
        utc_day=date(2026, 12, 15),
        departed_count=2,
        missing_guild_count=1,
        posted_at=datetime(2026, 12, 15, 0, 5, 0, tzinfo=UTC),
    )

    with caplog.at_level(logging.WARNING, logger="services.classicrank.guild_roster_watch_scheduler"):
        res = await run_guild_roster_watch_pass(
            bot=bot,
            curr_time=datetime(2026, 12, 15, 0, 15, 0, tzinfo=UTC),
            unrecorded_sent_posts=(pending_entry,),
        )

    assert res.status is GuildRosterWatchPassStatus.SKIPPED_DISABLED
    assert res.unrecorded_sent_posts == (pending_entry,)
    assert caplog.records == []
    active_cfg_mock.assert_not_awaited()
    capture_mock.assert_not_awaited()
    post_mock.assert_not_awaited()

    # Loop sleeps until next UTC day 00:00:01 instead of retrying every 10 minutes.
    sleep_delays: list[float] = []

    async def _fake_sleep(delay: float) -> None:
        sleep_delays.append(delay)
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await run_guild_roster_watch_loop(
            bot=bot,
            now_fn=lambda: datetime(2026, 12, 15, 0, 15, 0, tzinfo=UTC),
            sleep_fn=_fake_sleep,
        )
    assert sleep_delays == [85501.0]


async def test_run_guild_roster_watch_pass_skips_outside_grace_unready_and_empty_configs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CLASSICRANK_API_KEY", "test-key")
    bot = _make_bot()
    active_cfg_mock = AsyncMock(return_value=[])
    posted_mock = AsyncMock()
    capture_mock = AsyncMock()
    post_mock = AsyncMock()
    monkeypatch.setattr(scheduler, "get_active_guild_roster_watch_configs", active_cfg_mock)
    monkeypatch.setattr(scheduler, "get_guild_roster_watch_post_server_ids", posted_mock)
    monkeypatch.setattr(scheduler, "capture_daily_guild_rosters", capture_mock)
    monkeypatch.setattr(scheduler, "post_guild_roster_watch_update", post_mock)
    monkeypatch.setattr(scheduler, "is_client_initialized", lambda: True)

    # 1. Outside grace window (02:00 UTC) does zero DB/API/Discord work.
    outside_res = await run_guild_roster_watch_pass(
        bot=bot,
        curr_time=datetime(2026, 12, 15, 2, 0, 0, tzinfo=UTC),
    )
    assert outside_res.status is GuildRosterWatchPassStatus.SKIPPED_OUTSIDE_GRACE_WINDOW
    active_cfg_mock.assert_not_awaited()

    # 2. DB disabled or client uninitialized skips cleanly.
    no_db_res = await run_guild_roster_watch_pass(
        bot=bot,
        connect_db=False,
        curr_time=datetime(2026, 12, 15, 0, 15, 0, tzinfo=UTC),
    )
    assert no_db_res.status is GuildRosterWatchPassStatus.SKIPPED_DB_UNAVAILABLE

    monkeypatch.setattr(scheduler, "is_client_initialized", lambda: False)
    uninit_res = await run_guild_roster_watch_pass(
        bot=bot,
        connect_db=True,
        curr_time=datetime(2026, 12, 15, 0, 15, 0, tzinfo=UTC),
    )
    assert uninit_res.status is GuildRosterWatchPassStatus.SKIPPED_DB_UNAVAILABLE

    # 3. Bot not ready yet skips cleanly.
    monkeypatch.setattr(scheduler, "is_client_initialized", lambda: True)
    unready_res = await run_guild_roster_watch_pass(
        bot=_make_bot(is_ready=False),
        curr_time=datetime(2026, 12, 15, 0, 15, 0, tzinfo=UTC),
    )
    assert unready_res.status is GuildRosterWatchPassStatus.SKIPPED_BOT_NOT_READY

    # 4. Zero active configs completes as a clean no-op without querying posts, snapshots, or ClassicRank.
    empty_res = await run_guild_roster_watch_pass(
        bot=bot,
        curr_time=datetime(2026, 12, 15, 0, 15, 0, tzinfo=UTC),
    )
    assert empty_res.status is GuildRosterWatchPassStatus.COMPLETED
    active_cfg_mock.assert_awaited_once()
    posted_mock.assert_not_awaited()
    capture_mock.assert_not_awaited()
    post_mock.assert_not_awaited()


async def test_run_guild_roster_watch_pass_0025_dedupes_batches_and_isolates_servers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CLASSICRANK_API_KEY", "test-key")
    now_0025 = datetime(2026, 12, 15, 0, 25, 0, tzinfo=UTC)
    today = date(2026, 12, 15)
    yesterday = date(2026, 12, 14)

    guild_1 = MagicMock(spec=discord.Guild, id=111)
    guild_1.unavailable = False
    guild_2 = MagicMock(spec=discord.Guild, id=222)
    guild_2.unavailable = False
    bot = _make_bot(guilds={111: guild_1, 222: guild_2})

    cfg_1 = _make_config(server_id=111, guild_names=("Alpha", "Beta"), baseline_id_start=1)
    cfg_2 = _make_config(server_id=222, guild_names=("alpha", "Gamma"), baseline_id_start=10)
    cfg_missing_bot = _make_config(server_id=333, guild_names=("OnlyMissing",), baseline_id_start=20)

    today_snaps = {
        "alpha": _make_snapshot(snapshot_id=100, guild_name="Alpha", utc_day=today),
        "beta": _make_snapshot(snapshot_id=101, guild_name="Beta", utc_day=today),
        "gamma": _make_snapshot(snapshot_id=102, guild_name="Gamma", utc_day=today),
    }
    prior_snaps = {
        "alpha": _make_snapshot(snapshot_id=90, guild_name="Alpha", utc_day=yesterday),
    }
    baseline_snaps = {
        1: _make_snapshot(snapshot_id=1, guild_name="Alpha", utc_day=yesterday),
        2: _make_snapshot(snapshot_id=2, guild_name="Beta", utc_day=yesterday),
        10: _make_snapshot(snapshot_id=10, guild_name="Alpha", utc_day=yesterday),
        11: _make_snapshot(snapshot_id=11, guild_name="Gamma", utc_day=yesterday),
    }
    chars = [_make_user_character(char_id=1, user_id=50, name="Hero")]

    today_reads = 0

    async def _fake_today_snaps(*, normalized_guild_names, utc_day, world):
        nonlocal today_reads
        today_reads += 1
        assert utc_day == today
        assert world == "windia"
        assert normalized_guild_names == ["alpha", "beta", "gamma"]
        return {} if today_reads == 1 else today_snaps

    capture_mock = AsyncMock(
        return_value=GuildRosterCaptureResult(
            utc_day=today,
            captured_at=now_0025,
            total_guilds=3,
            persisted_count=3,
            captured_guild_keys=("alpha", "beta", "gamma"),
        )
    )
    prior_mock = AsyncMock(return_value=prior_snaps)
    baseline_mock = AsyncMock(return_value=baseline_snaps)
    chars_mock = AsyncMock(return_value=chars)

    async def _post_side_effect(*, guild, **kwargs):
        assert kwargs["bot"] is bot
        assert kwargs["today_snapshots"] == today_snaps
        assert kwargs["prior_daily_snapshots"] == prior_snaps
        assert kwargs["baseline_snapshots"] == baseline_snaps
        assert kwargs["registered_rows"] == chars
        if guild.id == 111:
            return GuildRosterWatchPostResult(
                server_id=111,
                utc_day=today,
                status=GuildRosterWatchPostStatus.SKIPPED_MISSING_PERMISSIONS,
                departed_count=1,
                page_count=1,
                missing_permissions=("embed_links",),
            )
        return GuildRosterWatchPostResult(
            server_id=222,
            utc_day=today,
            status=GuildRosterWatchPostStatus.POSTED,
            departed_count=1,
            page_count=1,
            messages_sent=1,
            recorded=True,
        )

    post_mock = AsyncMock(side_effect=_post_side_effect)

    monkeypatch.setattr(scheduler, "is_client_initialized", lambda: True)
    monkeypatch.setattr(
        scheduler,
        "get_active_guild_roster_watch_configs",
        AsyncMock(return_value=[cfg_1, cfg_2, cfg_missing_bot]),
    )
    monkeypatch.setattr(scheduler, "get_guild_roster_watch_post_server_ids", AsyncMock(return_value=set()))
    monkeypatch.setattr(scheduler, "get_classicrank_guild_daily_snapshots_for_day", _fake_today_snaps)
    monkeypatch.setattr(scheduler, "capture_daily_guild_rosters", capture_mock)
    monkeypatch.setattr(scheduler, "get_latest_prior_classicrank_guild_daily_snapshots", prior_mock)
    monkeypatch.setattr(scheduler, "get_classicrank_guild_roster_snapshots_by_ids", baseline_mock)
    monkeypatch.setattr(scheduler, "get_all_user_characters", chars_mock)
    monkeypatch.setattr(scheduler, "post_guild_roster_watch_update", post_mock)

    res = await run_guild_roster_watch_pass(bot=bot, curr_time=now_0025)

    assert res.status is GuildRosterWatchPassStatus.COMPLETED
    assert res.missing_guild_ids == (333,)
    assert res.unavailable_guild_ids == ()
    assert res.skipped_guild_ids == (333,)
    assert [r.status for r in res.post_results] == [
        GuildRosterWatchPostStatus.SKIPPED_MISSING_PERMISSIONS,
        GuildRosterWatchPostStatus.POSTED,
    ]
    # Guild "OnlyMissing" belongs only to missing bot server 333, and "Alpha"/"alpha" is deduplicated.
    capture_mock.assert_awaited_once_with(
        curr_time=now_0025,
        utc_day=today,
        world="windia",
        client=None,
        guild_names=["Alpha", "Beta", "Gamma"],
    )
    prior_mock.assert_awaited_once_with(
        normalized_guild_names=["alpha", "beta", "gamma"],
        before_day=today,
        world="windia",
    )
    baseline_mock.assert_awaited_once_with(snapshot_ids=[1, 2, 10, 11])
    chars_mock.assert_awaited_once_with()

    # Unhandled exception in server 111 is isolated, delivers server 222, and triggers grace retry.
    async def _raise_then_post(*, guild, **kwargs):
        if guild.id == 111:
            raise RuntimeError("boom")
        return GuildRosterWatchPostResult(
            server_id=222,
            utc_day=today,
            status=GuildRosterWatchPostStatus.POSTED,
            departed_count=1,
            page_count=1,
            messages_sent=1,
            recorded=True,
        )

    today_reads = 2
    monkeypatch.setattr(scheduler, "post_guild_roster_watch_update", AsyncMock(side_effect=_raise_then_post))
    isolated_res = await run_guild_roster_watch_pass(bot=bot, curr_time=now_0025)
    assert isolated_res.status is GuildRosterWatchPassStatus.RETRY_TRANSIENT_FAILURE
    assert [r.status for r in isolated_res.post_results] == [
        GuildRosterWatchPostStatus.FAILED_ERROR,
        GuildRosterWatchPostStatus.POSTED,
    ]
    assert capture_mock.await_count == 1


async def test_run_guild_roster_watch_pass_idempotent_restarts_and_guild_cache_states(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CLASSICRANK_API_KEY", "test-key")
    now_0030 = datetime(2026, 12, 15, 0, 30, 0, tzinfo=UTC)
    today = date(2026, 12, 15)

    guild_1 = MagicMock(spec=discord.Guild, id=111)
    guild_1.unavailable = False
    guild_2 = MagicMock(spec=discord.Guild, id=222)
    guild_2.unavailable = False
    outage_guild = MagicMock(spec=discord.Guild, id=444)
    outage_guild.unavailable = True
    bot = _make_bot(guilds={111: guild_1, 222: guild_2, 444: outage_guild})

    cfg_1 = _make_config(server_id=111, guild_names=("Alpha",))
    cfg_2 = _make_config(server_id=222, guild_names=("Beta",))
    cfg_outage = _make_config(server_id=444, guild_names=("OutageGuild",))
    cfg_missing = _make_config(server_id=555, guild_names=("MissingBotGuild",))

    today_snaps = {
        "alpha": _make_snapshot(snapshot_id=100, guild_name="Alpha", utc_day=today),
        "beta": _make_snapshot(snapshot_id=101, guild_name="Beta", utc_day=today),
    }

    capture_mock = AsyncMock(
        return_value=GuildRosterCaptureResult(
            utc_day=today,
            captured_at=now_0030,
            total_guilds=1,
            persisted_count=1,
            captured_guild_keys=("outageguild",),
        )
    )
    post_mock = AsyncMock(
        return_value=GuildRosterWatchPostResult(
            server_id=222,
            utc_day=today,
            status=GuildRosterWatchPostStatus.POSTED,
            departed_count=1,
            page_count=1,
            messages_sent=1,
            recorded=True,
        )
    )

    monkeypatch.setattr(scheduler, "is_client_initialized", lambda: True)
    monkeypatch.setattr(scheduler, "get_active_guild_roster_watch_configs", AsyncMock(return_value=[cfg_1, cfg_2]))
    monkeypatch.setattr(scheduler, "get_classicrank_guild_daily_snapshots_for_day", AsyncMock(return_value=today_snaps))
    monkeypatch.setattr(scheduler, "get_latest_prior_classicrank_guild_daily_snapshots", AsyncMock(return_value={}))
    monkeypatch.setattr(scheduler, "get_classicrank_guild_roster_snapshots_by_ids", AsyncMock(return_value={}))
    monkeypatch.setattr(scheduler, "get_all_user_characters", AsyncMock(return_value=[]))
    monkeypatch.setattr(scheduler, "capture_daily_guild_rosters", capture_mock)
    monkeypatch.setattr(scheduler, "post_guild_roster_watch_update", post_mock)

    # 1. Both servers already completed today -> zero capture or post calls.
    monkeypatch.setattr(scheduler, "get_guild_roster_watch_post_server_ids", AsyncMock(return_value={111, 222}))
    noop_res = await run_guild_roster_watch_pass(bot=bot, curr_time=now_0030)
    assert noop_res.status is GuildRosterWatchPassStatus.COMPLETED
    capture_mock.assert_not_awaited()
    post_mock.assert_not_awaited()

    # 2. Only server 111 posted -> skips capture (already snapped) and delivers only server 222.
    monkeypatch.setattr(scheduler, "get_guild_roster_watch_post_server_ids", AsyncMock(return_value={111}))
    partial_res = await run_guild_roster_watch_pass(bot=bot, curr_time=now_0030)
    assert partial_res.status is GuildRosterWatchPassStatus.COMPLETED
    assert [r.server_id for r in partial_res.post_results] == [222]
    capture_mock.assert_not_awaited()
    post_mock.assert_awaited_once()

    # 3. UNAVAILABLE guild still captures snapshots and requests grace retry; MISSING guild is skipped.
    monkeypatch.setattr(
        scheduler,
        "get_active_guild_roster_watch_configs",
        AsyncMock(return_value=[cfg_outage, cfg_missing]),
    )
    monkeypatch.setattr(scheduler, "get_guild_roster_watch_post_server_ids", AsyncMock(return_value=set()))
    monkeypatch.setattr(scheduler, "get_classicrank_guild_daily_snapshots_for_day", AsyncMock(return_value={}))
    post_mock.reset_mock()
    outage_res = await run_guild_roster_watch_pass(bot=bot, curr_time=now_0030)
    assert outage_res.status is GuildRosterWatchPassStatus.RETRY_TRANSIENT_FAILURE
    assert outage_res.missing_guild_ids == (555,)
    assert outage_res.unavailable_guild_ids == (444,)
    assert outage_res.skipped_guild_ids == (555, 444)
    capture_mock.assert_awaited_once_with(
        curr_time=now_0030,
        utc_day=today,
        world="windia",
        client=None,
        guild_names=["OutageGuild"],
    )
    post_mock.assert_not_awaited()


async def test_run_guild_roster_watch_partial_outage_defers_only_affected_servers_then_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CLASSICRANK_API_KEY", "test-key")
    today = date(2026, 12, 15)

    guild_ok = MagicMock(spec=discord.Guild, id=111)
    guild_ok.unavailable = False
    guild_affected = MagicMock(spec=discord.Guild, id=222)
    guild_affected.unavailable = False
    bot = _make_bot(guilds={111: guild_ok, 222: guild_affected})

    cfg_ok = _make_config(server_id=111, guild_names=("Alpha",))
    cfg_affected = _make_config(server_id=222, guild_names=("Alpha", "Beta"))

    snap_alpha = _make_snapshot(snapshot_id=100, guild_name="Alpha", utc_day=today)
    snap_beta = _make_snapshot(snapshot_id=101, guild_name="Beta", utc_day=today)
    posted_ids: set[int] = set()
    rate_limit_err = ClassicRankError.rate_limited(retry_after_seconds=30.0)
    capture_batches: list[list[str]] = []
    db_snapshots: dict[str, ClassicRankGuildRosterSnapshotRecord] = {}

    async def _fake_capture(*, curr_time, utc_day, world, client, guild_names):
        capture_batches.append(list(guild_names))
        if len(capture_batches) == 1:
            db_snapshots["alpha"] = snap_alpha
            return GuildRosterCaptureResult(
                utc_day=utc_day,
                captured_at=curr_time,
                total_guilds=2,
                persisted_count=1,
                captured_guild_keys=("alpha",),
                failed_guild_keys=("beta",),
                failed_guild_names=("Beta",),
                error=rate_limit_err,
            )
        db_snapshots["beta"] = snap_beta
        return GuildRosterCaptureResult(
            utc_day=utc_day,
            captured_at=curr_time,
            total_guilds=1,
            persisted_count=1,
            captured_guild_keys=("beta",),
        )

    async def _fake_post(*, guild, **kwargs):
        posted_ids.add(guild.id)
        return GuildRosterWatchPostResult(
            server_id=guild.id,
            utc_day=today,
            status=GuildRosterWatchPostStatus.POSTED,
            departed_count=1,
            page_count=1,
            messages_sent=1,
            recorded=True,
        )

    post_mock = AsyncMock(side_effect=_fake_post)

    monkeypatch.setattr(scheduler, "is_client_initialized", lambda: True)
    monkeypatch.setattr(
        scheduler,
        "get_active_guild_roster_watch_configs",
        AsyncMock(return_value=[cfg_ok, cfg_affected]),
    )
    monkeypatch.setattr(
        scheduler,
        "get_guild_roster_watch_post_server_ids",
        AsyncMock(side_effect=lambda **_k: set(posted_ids)),
    )
    monkeypatch.setattr(
        scheduler,
        "get_classicrank_guild_daily_snapshots_for_day",
        AsyncMock(side_effect=lambda **_k: dict(db_snapshots)),
    )
    monkeypatch.setattr(scheduler, "get_latest_prior_classicrank_guild_daily_snapshots", AsyncMock(return_value={}))
    monkeypatch.setattr(scheduler, "get_classicrank_guild_roster_snapshots_by_ids", AsyncMock(return_value={}))
    monkeypatch.setattr(scheduler, "get_all_user_characters", AsyncMock(return_value=[]))
    monkeypatch.setattr(scheduler, "capture_daily_guild_rosters", _fake_capture)
    monkeypatch.setattr(scheduler, "post_guild_roster_watch_update", post_mock)

    # Pass 1 at 00:20 UTC: server 111 posts immediately; server 222 (watching failed Beta) is deferred.
    pass_1 = await run_guild_roster_watch_pass(bot=bot, curr_time=datetime(2026, 12, 15, 0, 20, 0, tzinfo=UTC))
    assert pass_1.status is GuildRosterWatchPassStatus.RETRY_TRANSIENT_FAILURE
    assert pass_1.error is rate_limit_err
    assert pass_1.deferred_guild_ids == (222,)
    assert [r.server_id for r in pass_1.post_results] == [111]
    assert posted_ids == {111}

    # Pass 2 at 00:30 UTC: captures only Beta, skips already-posted server 111, delivers server 222.
    pass_2 = await run_guild_roster_watch_pass(bot=bot, curr_time=datetime(2026, 12, 15, 0, 30, 0, tzinfo=UTC))
    assert pass_2.status is GuildRosterWatchPassStatus.COMPLETED
    assert pass_2.deferred_guild_ids == ()
    assert [r.server_id for r in pass_2.post_results] == [222]
    assert capture_batches == [["Alpha", "Beta"], ["Beta"]]


async def test_run_guild_roster_watch_handles_final_attempt_boundary_clock_and_auth_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CLASSICRANK_API_KEY", "test-key")
    today = date(2026, 12, 15)
    guild_1 = MagicMock(spec=discord.Guild, id=111)
    guild_1.unavailable = False
    bot = _make_bot(guilds={111: guild_1})
    cfg_1 = _make_config(server_id=111, guild_names=("Alpha", "Beta"))
    snap_alpha = _make_snapshot(snapshot_id=100, guild_name="Alpha", utc_day=today)

    rate_limit_err = ClassicRankError.rate_limited(retry_after_seconds=30.0)
    post_mock = AsyncMock(
        return_value=GuildRosterWatchPostResult(
            server_id=111,
            utc_day=today,
            status=GuildRosterWatchPostStatus.POSTED,
            departed_count=1,
            page_count=1,
            messages_sent=1,
            recorded=True,
        )
    )

    monkeypatch.setattr(scheduler, "is_client_initialized", lambda: True)
    monkeypatch.setattr(scheduler, "get_active_guild_roster_watch_configs", AsyncMock(return_value=[cfg_1]))
    monkeypatch.setattr(scheduler, "get_guild_roster_watch_post_server_ids", AsyncMock(return_value=set()))
    monkeypatch.setattr(scheduler, "get_latest_prior_classicrank_guild_daily_snapshots", AsyncMock(return_value={}))
    monkeypatch.setattr(scheduler, "get_classicrank_guild_roster_snapshots_by_ids", AsyncMock(return_value={}))
    monkeypatch.setattr(scheduler, "get_all_user_characters", AsyncMock(return_value=[]))
    monkeypatch.setattr(scheduler, "post_guild_roster_watch_update", post_mock)

    # 1. All guilds fail while retry fits (00:20 UTC) -> zero deliveries, RETRY_TRANSIENT_FAILURE.
    monkeypatch.setattr(scheduler, "get_classicrank_guild_daily_snapshots_for_day", AsyncMock(return_value={}))
    monkeypatch.setattr(
        scheduler,
        "capture_daily_guild_rosters",
        AsyncMock(
            return_value=GuildRosterCaptureResult(
                utc_day=today,
                captured_at=datetime(2026, 12, 15, 0, 20, 0, tzinfo=UTC),
                total_guilds=2,
                persisted_count=0,
                failed_guild_keys=("alpha", "beta"),
                failed_guild_names=("Alpha", "Beta"),
                error=rate_limit_err,
            )
        ),
    )
    retry_all = await run_guild_roster_watch_pass(bot=bot, curr_time=datetime(2026, 12, 15, 0, 20, 0, tzinfo=UTC))
    assert retry_all.status is GuildRosterWatchPassStatus.RETRY_TRANSIENT_FAILURE
    post_mock.assert_not_awaited()

    # 2. Final attempt (00:55 UTC) with zero snapshots and zero 404s -> aborts with FAILED_ERROR.
    final_empty = await run_guild_roster_watch_pass(bot=bot, curr_time=datetime(2026, 12, 15, 0, 55, 0, tzinfo=UTC))
    assert final_empty.status is GuildRosterWatchPassStatus.FAILED_ERROR
    post_mock.assert_not_awaited()

    # 3. Boundary clock: starts at 00:49:55, finishes capture at 00:50:05 (+10m >= 01:00:00)
    # with partial snapshot -> delivers now (skipping failed Beta) and completes without retrying.
    monkeypatch.setattr(
        scheduler,
        "get_classicrank_guild_daily_snapshots_for_day",
        AsyncMock(side_effect=[{}, {"alpha": snap_alpha}]),
    )
    monkeypatch.setattr(
        scheduler,
        "capture_daily_guild_rosters",
        AsyncMock(
            return_value=GuildRosterCaptureResult(
                utc_day=today,
                captured_at=datetime(2026, 12, 15, 0, 49, 55, tzinfo=UTC),
                total_guilds=2,
                persisted_count=1,
                captured_guild_keys=("alpha",),
                failed_guild_keys=("beta",),
                failed_guild_names=("Beta",),
                error=rate_limit_err,
            )
        ),
    )
    boundary_times = iter(
        [
            datetime(2026, 12, 15, 0, 50, 5, tzinfo=UTC),
            datetime(2026, 12, 15, 0, 50, 6, tzinfo=UTC),
        ]
    )
    boundary_res = await run_guild_roster_watch_pass(
        bot=bot,
        curr_time=datetime(2026, 12, 15, 0, 49, 55, tzinfo=UTC),
        now_fn=lambda: next(boundary_times),
    )
    assert boundary_res.status is GuildRosterWatchPassStatus.COMPLETED
    assert boundary_res.deferred_guild_ids == ()
    assert boundary_res.finished_at == datetime(2026, 12, 15, 0, 50, 6, tzinfo=UTC)
    post_mock.assert_awaited_once()

    # 4. Final attempt with only a 404 guild (no snapshots) still delivers the 404 notice.
    post_mock.reset_mock()
    monkeypatch.setattr(scheduler, "get_classicrank_guild_daily_snapshots_for_day", AsyncMock(return_value={}))
    monkeypatch.setattr(
        scheduler,
        "capture_daily_guild_rosters",
        AsyncMock(
            return_value=GuildRosterCaptureResult(
                utc_day=today,
                captured_at=datetime(2026, 12, 15, 0, 55, 0, tzinfo=UTC),
                total_guilds=2,
                persisted_count=0,
                missing_guild_keys=("alpha",),
                missing_guild_names=("Alpha",),
                failed_guild_keys=("beta",),
                failed_guild_names=("Beta",),
                error=rate_limit_err,
            )
        ),
    )
    missing_final = await run_guild_roster_watch_pass(bot=bot, curr_time=datetime(2026, 12, 15, 0, 55, 0, tzinfo=UTC))
    assert missing_final.status is GuildRosterWatchPassStatus.COMPLETED
    assert missing_final.missing_roster_guild_keys == ("alpha",)
    post_mock.assert_awaited_once()
    assert post_mock.await_args is not None
    assert set(post_mock.await_args.kwargs["missing_guild_keys"]) == {"alpha"}

    # 5. Non-transient AUTH_FAILED aborts immediately without delivery or retry.
    post_mock.reset_mock()
    auth_err = ClassicRankError.auth_failed(status_code=401, reason="invalid_api_key")
    monkeypatch.setattr(
        scheduler,
        "capture_daily_guild_rosters",
        AsyncMock(
            return_value=GuildRosterCaptureResult(
                utc_day=today,
                captured_at=datetime(2026, 12, 15, 0, 5, 0, tzinfo=UTC),
                total_guilds=2,
                persisted_count=0,
                failed_guild_keys=("alpha", "beta"),
                failed_guild_names=("Alpha", "Beta"),
                error=auth_err,
            )
        ),
    )
    auth_res = await run_guild_roster_watch_pass(bot=bot, curr_time=datetime(2026, 12, 15, 0, 5, 0, tzinfo=UTC))
    assert auth_res.status is GuildRosterWatchPassStatus.FAILED_ERROR
    assert auth_res.error is auth_err
    post_mock.assert_not_awaited()


async def test_run_guild_roster_watch_loop_preserves_404_keys_within_day_and_resets_next_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CLASSICRANK_API_KEY", "test-key")
    day_1 = date(2026, 12, 15)
    guild_1 = MagicMock(spec=discord.Guild, id=111)
    guild_1.unavailable = False
    bot = _make_bot(guilds={111: guild_1})
    cfg_1 = _make_config(server_id=111, guild_names=("GhostGuild",))

    capture_calls = 0

    async def _fake_capture(*, curr_time, utc_day, world, client, guild_names):
        nonlocal capture_calls
        capture_calls += 1
        assert guild_names == ["GhostGuild"]
        if utc_day == day_1:
            return GuildRosterCaptureResult(
                utc_day=utc_day,
                captured_at=curr_time,
                total_guilds=1,
                persisted_count=0,
                missing_guild_keys=("ghostguild",),
                missing_guild_names=("GhostGuild",),
            )
        return GuildRosterCaptureResult(
            utc_day=utc_day,
            captured_at=curr_time,
            total_guilds=1,
            persisted_count=1,
            captured_guild_keys=("ghostguild",),
        )

    post_calls = 0
    seen_missing_keys: list[set[str]] = []

    async def _fake_post(*, utc_day, missing_guild_keys, **_kwargs):
        nonlocal post_calls
        post_calls += 1
        seen_missing_keys.append(set(missing_guild_keys))
        if post_calls == 1:
            # Transient Discord 503 on Day 1 attempt 1 triggers a retry 600s later.
            return GuildRosterWatchPostResult(
                server_id=111,
                utc_day=utc_day,
                status=GuildRosterWatchPostStatus.FAILED_SEND,
                missing_guild_count=1,
                messages_sent=0,
                error=discord.HTTPException(MagicMock(status=503), "Discord 503"),
            )
        return GuildRosterWatchPostResult(
            server_id=111,
            utc_day=utc_day,
            status=GuildRosterWatchPostStatus.POSTED,
            missing_guild_count=1 if utc_day == day_1 else 0,
            page_count=1,
            messages_sent=1,
            recorded=True,
        )

    timestamps = iter(
        [
            # Day 1 attempt 1: 404 captured, Discord 503 -> sleep 600s.
            datetime(2026, 12, 15, 0, 10, 0, tzinfo=UTC),
            datetime(2026, 12, 15, 0, 10, 2, tzinfo=UTC),
            # Day 1 attempt 2: reuses known 404 key without re-calling ClassicRank -> posts notice.
            datetime(2026, 12, 15, 0, 20, 2, tzinfo=UTC),
            datetime(2026, 12, 15, 0, 20, 4, tzinfo=UTC),
            # Day 2: clears known 404 key so recovered guild is fetched and diffed normally.
            datetime(2026, 12, 16, 0, 0, 1, tzinfo=UTC),
            datetime(2026, 12, 16, 0, 0, 3, tzinfo=UTC),
        ]
    )
    sleep_delays: list[float] = []

    async def _fake_sleep(delay: float) -> None:
        sleep_delays.append(delay)
        if len(sleep_delays) == 3:
            raise asyncio.CancelledError

    monkeypatch.setattr(scheduler, "is_client_initialized", lambda: True)
    monkeypatch.setattr(scheduler, "get_active_guild_roster_watch_configs", AsyncMock(return_value=[cfg_1]))
    monkeypatch.setattr(scheduler, "get_guild_roster_watch_post_server_ids", AsyncMock(return_value=set()))
    monkeypatch.setattr(scheduler, "get_classicrank_guild_daily_snapshots_for_day", AsyncMock(return_value={}))
    monkeypatch.setattr(scheduler, "capture_daily_guild_rosters", _fake_capture)
    monkeypatch.setattr(scheduler, "post_guild_roster_watch_update", _fake_post)

    with pytest.raises(asyncio.CancelledError):
        await run_guild_roster_watch_loop(
            bot=bot,
            now_fn=lambda: next(timestamps),
            sleep_fn=_fake_sleep,
        )

    # Exactly 2 ClassicRank calls: once on Day 1 (cached across retry), once on Day 2 (reset on rollover).
    assert capture_calls == 2
    assert seen_missing_keys == [{"ghostguild"}, {"ghostguild"}, set()]
    assert sleep_delays == [600.0, 85197.0, 86398.0]


async def test_run_guild_roster_watch_pass_refreshes_snapshots_when_persisted_count_is_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CLASSICRANK_API_KEY", "test-key")
    today = date(2026, 12, 15)
    guild_1 = MagicMock(spec=discord.Guild, id=111)
    guild_1.unavailable = False
    bot = _make_bot(guilds={111: guild_1})
    cfg_1 = _make_config(server_id=111, guild_names=("Alpha",))
    snap_alpha = _make_snapshot(snapshot_id=100, guild_name="Alpha", utc_day=today)

    # Simulate concurrent insertion returning persisted_count=0 under ON CONFLICT DO NOTHING.
    snapshot_reads = iter([{}, {"alpha": snap_alpha}])
    captured_post_snaps: list[dict[str, object]] = []

    async def _fake_post(**kwargs):
        captured_post_snaps.append(dict(kwargs["today_snapshots"]))
        return GuildRosterWatchPostResult(
            server_id=111,
            utc_day=today,
            status=GuildRosterWatchPostStatus.POSTED,
            departed_count=1,
            page_count=1,
            messages_sent=1,
            recorded=True,
        )

    monkeypatch.setattr(scheduler, "is_client_initialized", lambda: True)
    monkeypatch.setattr(scheduler, "get_active_guild_roster_watch_configs", AsyncMock(return_value=[cfg_1]))
    monkeypatch.setattr(scheduler, "get_guild_roster_watch_post_server_ids", AsyncMock(return_value=set()))
    monkeypatch.setattr(
        scheduler,
        "get_classicrank_guild_daily_snapshots_for_day",
        AsyncMock(side_effect=lambda **_k: next(snapshot_reads)),
    )
    monkeypatch.setattr(scheduler, "get_latest_prior_classicrank_guild_daily_snapshots", AsyncMock(return_value={}))
    monkeypatch.setattr(scheduler, "get_classicrank_guild_roster_snapshots_by_ids", AsyncMock(return_value={}))
    monkeypatch.setattr(scheduler, "get_all_user_characters", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        scheduler,
        "capture_daily_guild_rosters",
        AsyncMock(
            return_value=GuildRosterCaptureResult(
                utc_day=today,
                captured_at=datetime(2026, 12, 15, 0, 5, 0, tzinfo=UTC),
                total_guilds=1,
                persisted_count=0,
                captured_guild_keys=("alpha",),
            )
        ),
    )
    monkeypatch.setattr(scheduler, "post_guild_roster_watch_update", _fake_post)

    res = await run_guild_roster_watch_pass(bot=bot, curr_time=datetime(2026, 12, 15, 0, 5, 0, tzinfo=UTC))
    assert res.status is GuildRosterWatchPassStatus.COMPLETED
    assert captured_post_snaps == [{"alpha": snap_alpha}]


async def test_run_guild_roster_watch_reconciles_unrecorded_posts_including_across_midnight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CLASSICRANK_API_KEY", "test-key")
    day_1 = date(2026, 12, 15)
    day_2 = date(2026, 12, 16)
    guild_1 = MagicMock(spec=discord.Guild, id=111)
    guild_1.unavailable = False
    bot = _make_bot(guilds={111: guild_1})
    cfg_1 = _make_config(server_id=111, guild_names=("Alpha",))
    snap_1 = _make_snapshot(snapshot_id=100, guild_name="Alpha", utc_day=day_1)
    snap_2 = _make_snapshot(snapshot_id=101, guild_name="Alpha", utc_day=day_2)

    recorded_rows: list[tuple[int, date, int, int]] = []
    posted_days: dict[date, set[int]] = {day_1: set(), day_2: set()}
    reconcile_attempts = 0

    async def _fake_create_post(
        *,
        server_id: int,
        utc_day: date,
        departed_count: int,
        missing_guild_count: int,
        posted_at: datetime,
    ):
        nonlocal reconcile_attempts
        reconcile_attempts += 1
        if reconcile_attempts == 1:
            raise RuntimeError("db still down")
        recorded_rows.append((server_id, utc_day, departed_count, missing_guild_count))
        posted_days.setdefault(utc_day, set()).add(server_id)
        return MagicMock(server_id=server_id, utc_day=utc_day, posted_at=posted_at)

    post_mock = AsyncMock(
        return_value=GuildRosterWatchPostResult(
            server_id=111,
            utc_day=day_1,
            status=GuildRosterWatchPostStatus.FAILED_ERROR,
            departed_count=3,
            missing_guild_count=1,
            page_count=1,
            messages_sent=1,
            recorded=False,
            error=RuntimeError("db write failed"),
        )
    )

    monkeypatch.setattr(scheduler, "is_client_initialized", lambda: True)
    monkeypatch.setattr(scheduler, "get_active_guild_roster_watch_configs", AsyncMock(return_value=[cfg_1]))
    monkeypatch.setattr(
        scheduler,
        "get_guild_roster_watch_post_server_ids",
        AsyncMock(side_effect=lambda *, utc_day: set(posted_days.get(utc_day, set()))),
    )
    monkeypatch.setattr(
        scheduler,
        "get_classicrank_guild_daily_snapshots_for_day",
        AsyncMock(side_effect=lambda *, utc_day, **_k: {"alpha": snap_1 if utc_day == day_1 else snap_2}),
    )
    monkeypatch.setattr(scheduler, "get_latest_prior_classicrank_guild_daily_snapshots", AsyncMock(return_value={}))
    monkeypatch.setattr(scheduler, "get_classicrank_guild_roster_snapshots_by_ids", AsyncMock(return_value={}))
    monkeypatch.setattr(scheduler, "get_all_user_characters", AsyncMock(return_value=[]))
    monkeypatch.setattr(scheduler, "post_guild_roster_watch_update", post_mock)
    monkeypatch.setattr(scheduler, "create_guild_roster_watch_post", _fake_create_post)

    timestamps = iter(
        [
            # Pass 1: Discord send succeeds, DB write fails -> retry in 600s.
            datetime(2026, 12, 15, 0, 10, 0, tzinfo=UTC),
            datetime(2026, 12, 15, 0, 10, 2, tzinfo=UTC),
            # Pass 2: reconcile fails -> keeps server out of pending_configs, retries in 600s.
            datetime(2026, 12, 15, 0, 20, 2, tzinfo=UTC),
            datetime(2026, 12, 15, 0, 20, 3, tzinfo=UTC),
            # Pass 3: reconcile succeeds -> completes and sleeps until next UTC day.
            datetime(2026, 12, 15, 0, 30, 3, tzinfo=UTC),
            datetime(2026, 12, 15, 0, 30, 4, tzinfo=UTC),
        ]
    )
    sleep_delays: list[float] = []

    async def _fake_sleep(delay: float) -> None:
        sleep_delays.append(delay)
        if len(sleep_delays) == 3:
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await run_guild_roster_watch_loop(
            bot=bot,
            now_fn=lambda: next(timestamps),
            sleep_fn=_fake_sleep,
        )

    assert post_mock.await_count == 1
    assert reconcile_attempts == 2
    assert recorded_rows == [(111, day_1, 3, 1)]
    assert sleep_delays == [600.0, 600.0, 84597.0]

    # Direct pass: prior-day unrecorded post stays queued without blocking Day 2 delivery.
    day_1_entry = UnrecordedGuildRosterWatchPost(
        server_id=111,
        utc_day=day_1,
        departed_count=3,
        missing_guild_count=1,
        posted_at=datetime(2026, 12, 15, 0, 10, 0, tzinfo=UTC),
    )
    posted_days[day_2] = set()
    monkeypatch.setattr(scheduler, "create_guild_roster_watch_post", AsyncMock(side_effect=RuntimeError("db down")))
    monkeypatch.setattr(
        scheduler,
        "post_guild_roster_watch_update",
        AsyncMock(
            return_value=GuildRosterWatchPostResult(
                server_id=111,
                utc_day=day_2,
                status=GuildRosterWatchPostStatus.FAILED_ERROR,
                departed_count=2,
                missing_guild_count=0,
                page_count=1,
                messages_sent=1,
                recorded=False,
                error=RuntimeError("db write failed day 2"),
            )
        ),
    )
    day_2_res = await run_guild_roster_watch_pass(
        bot=bot,
        curr_time=datetime(2026, 12, 16, 0, 10, 0, tzinfo=UTC),
        unrecorded_sent_posts=(day_1_entry,),
    )
    assert day_2_res.status is GuildRosterWatchPassStatus.RETRY_TRANSIENT_FAILURE
    assert [
        (item.server_id, item.utc_day, item.departed_count, item.missing_guild_count)
        for item in day_2_res.unrecorded_sent_posts
    ] == [
        (111, day_1, 3, 1),
        (111, day_2, 2, 0),
    ]


async def test_run_guild_roster_watch_delivery_retry_matrix_and_clean_closed_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CLASSICRANK_API_KEY", "test-key")
    today = date(2026, 12, 15)
    guild_1 = MagicMock(spec=discord.Guild, id=111)
    guild_1.unavailable = False
    bot = _make_bot(guilds={111: guild_1})
    cfg_1 = _make_config(server_id=111, guild_names=("Alpha",))
    snap_alpha = _make_snapshot(snapshot_id=100, guild_name="Alpha", utc_day=today)

    monkeypatch.setattr(scheduler, "is_client_initialized", lambda: True)
    monkeypatch.setattr(scheduler, "get_active_guild_roster_watch_configs", AsyncMock(return_value=[cfg_1]))
    monkeypatch.setattr(scheduler, "get_guild_roster_watch_post_server_ids", AsyncMock(return_value=set()))
    monkeypatch.setattr(
        scheduler,
        "get_classicrank_guild_daily_snapshots_for_day",
        AsyncMock(return_value={"alpha": snap_alpha}),
    )
    monkeypatch.setattr(scheduler, "get_latest_prior_classicrank_guild_daily_snapshots", AsyncMock(return_value={}))
    monkeypatch.setattr(scheduler, "get_classicrank_guild_roster_snapshots_by_ids", AsyncMock(return_value={}))
    monkeypatch.setattr(scheduler, "get_all_user_characters", AsyncMock(return_value=[]))

    # Non-retryable delivery statuses must not trigger grace-window retries.
    for non_retry_result in (
        GuildRosterWatchPostResult(
            server_id=111,
            utc_day=today,
            status=GuildRosterWatchPostStatus.FAILED_SEND,
            messages_sent=0,
            error=discord.Forbidden(MagicMock(status=403), "Missing Access"),
        ),
        GuildRosterWatchPostResult(
            server_id=111,
            utc_day=today,
            status=GuildRosterWatchPostStatus.FAILED_SEND,
            messages_sent=0,
            error=discord.HTTPException(MagicMock(status=400), "Bad Request"),
        ),
        GuildRosterWatchPostResult(
            server_id=111,
            utc_day=today,
            status=GuildRosterWatchPostStatus.SKIPPED_MISSING_CHANNEL,
        ),
        GuildRosterWatchPostResult(
            server_id=111,
            utc_day=today,
            status=GuildRosterWatchPostStatus.SKIPPED_MISSING_PERMISSIONS,
            missing_permissions=("embed_links",),
        ),
    ):
        monkeypatch.setattr(
            scheduler,
            "post_guild_roster_watch_update",
            AsyncMock(return_value=non_retry_result),
        )
        res = await run_guild_roster_watch_pass(bot=bot, curr_time=datetime(2026, 12, 15, 0, 15, 0, tzinfo=UTC))
        assert res.status is GuildRosterWatchPassStatus.COMPLETED

    # Partial multi-page sends must not retry (would duplicate page 1), must not reconcile as complete,
    # and must surface FAILED_ERROR instead of COMPLETED.
    partial_send_err = discord.HTTPException(MagicMock(status=503), "Service Unavailable")
    partial_error_err = RuntimeError("page 2 boom")
    for partial_result, expected_err in (
        (
            GuildRosterWatchPostResult(
                server_id=111,
                utc_day=today,
                status=GuildRosterWatchPostStatus.FAILED_SEND,
                page_count=2,
                messages_sent=1,
                error=partial_send_err,
            ),
            partial_send_err,
        ),
        (
            GuildRosterWatchPostResult(
                server_id=111,
                utc_day=today,
                status=GuildRosterWatchPostStatus.FAILED_ERROR,
                page_count=2,
                messages_sent=1,
                error=partial_error_err,
            ),
            partial_error_err,
        ),
    ):
        assert partial_result.is_partial_send is True
        assert partial_result.is_retryable is False
        assert partial_result.needs_record_reconciliation is False
        monkeypatch.setattr(
            scheduler,
            "post_guild_roster_watch_update",
            AsyncMock(return_value=partial_result),
        )
        partial_res = await run_guild_roster_watch_pass(bot=bot, curr_time=datetime(2026, 12, 15, 0, 15, 0, tzinfo=UTC))
        assert partial_res.status is GuildRosterWatchPassStatus.FAILED_ERROR
        assert partial_res.error is expected_err
        assert partial_res.unrecorded_sent_posts == ()

    # Transient channel/send errors with messages_sent=0 must trigger grace-window retry.
    for retry_result in (
        GuildRosterWatchPostResult(
            server_id=111,
            utc_day=today,
            status=GuildRosterWatchPostStatus.FAILED_SEND,
            messages_sent=0,
            error=discord.HTTPException(MagicMock(status=503), "Service Unavailable"),
        ),
        GuildRosterWatchPostResult(
            server_id=111,
            utc_day=today,
            status=GuildRosterWatchPostStatus.FAILED_ERROR,
            messages_sent=0,
            error=discord.HTTPException(MagicMock(status=503), "Channel Fetch 503"),
        ),
        GuildRosterWatchPostResult(
            server_id=111,
            utc_day=today,
            status=GuildRosterWatchPostStatus.DEFERRED_MISSING_SNAPSHOTS,
            skipped_guild_count=1,
        ),
    ):
        monkeypatch.setattr(
            scheduler,
            "post_guild_roster_watch_update",
            AsyncMock(return_value=retry_result),
        )
        res = await run_guild_roster_watch_pass(bot=bot, curr_time=datetime(2026, 12, 15, 0, 15, 0, tzinfo=UTC))
        assert res.status is GuildRosterWatchPassStatus.RETRY_TRANSIENT_FAILURE

    # Closed bot exits loop cleanly without sleeping or querying.
    closed_bot = _make_bot(is_closed=True)
    sleep_mock = AsyncMock()
    await run_guild_roster_watch_loop(bot=closed_bot, sleep_fn=sleep_mock)
    sleep_mock.assert_not_awaited()


async def test_phase3_boundary_clock_slip_flushes_deferred_servers_immediately(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression: if Phase 3 crosses the grace retry cutoff, deferred servers flush now instead of dropping Day 1."""
    monkeypatch.setenv("CLASSICRANK_API_KEY", "test-key")
    today = date(2026, 12, 15)
    guild_ok = MagicMock(spec=discord.Guild, id=111)
    guild_ok.unavailable = False
    guild_deferred = MagicMock(spec=discord.Guild, id=222)
    guild_deferred.unavailable = False
    bot = _make_bot(guilds={111: guild_ok, 222: guild_deferred})

    cfg_ok = _make_config(server_id=111, guild_names=("Alpha",))
    cfg_deferred = _make_config(server_id=222, guild_names=("Alpha", "Beta"))
    snap_alpha = _make_snapshot(snapshot_id=100, guild_name="Alpha", utc_day=today)

    delivered_ids: list[int] = []

    async def _fake_post(*, guild, **kwargs):
        delivered_ids.append(guild.id)
        return GuildRosterWatchPostResult(
            server_id=guild.id,
            utc_day=today,
            status=GuildRosterWatchPostStatus.POSTED,
            departed_count=1,
            page_count=1,
            messages_sent=1,
            recorded=True,
        )

    monkeypatch.setattr(scheduler, "is_client_initialized", lambda: True)
    monkeypatch.setattr(
        scheduler,
        "get_active_guild_roster_watch_configs",
        AsyncMock(return_value=[cfg_ok, cfg_deferred]),
    )
    monkeypatch.setattr(scheduler, "get_guild_roster_watch_post_server_ids", AsyncMock(return_value=set()))
    monkeypatch.setattr(
        scheduler,
        "get_classicrank_guild_daily_snapshots_for_day",
        AsyncMock(side_effect=[{}, {"alpha": snap_alpha}]),
    )
    monkeypatch.setattr(scheduler, "get_latest_prior_classicrank_guild_daily_snapshots", AsyncMock(return_value={}))
    monkeypatch.setattr(scheduler, "get_classicrank_guild_roster_snapshots_by_ids", AsyncMock(return_value={}))
    monkeypatch.setattr(scheduler, "get_all_user_characters", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        scheduler,
        "capture_daily_guild_rosters",
        AsyncMock(
            return_value=GuildRosterCaptureResult(
                utc_day=today,
                captured_at=datetime(2026, 12, 15, 0, 49, 50, tzinfo=UTC),
                total_guilds=2,
                persisted_count=1,
                captured_guild_keys=("alpha",),
                failed_guild_keys=("beta",),
                failed_guild_names=("Beta",),
                error=ClassicRankError.rate_limited(retry_after_seconds=30.0),
            )
        ),
    )
    monkeypatch.setattr(scheduler, "post_guild_roster_watch_update", _fake_post)

    # Capture finishes at 00:49:55 (retry fits), Phase 3 finishes at 00:50:05 (past retry cutoff),
    # then fallback flush finishes at 00:50:06.
    clock_ticks = iter(
        [
            datetime(2026, 12, 15, 0, 49, 55, tzinfo=UTC),
            datetime(2026, 12, 15, 0, 50, 5, tzinfo=UTC),
            datetime(2026, 12, 15, 0, 50, 6, tzinfo=UTC),
        ]
    )
    res = await run_guild_roster_watch_pass(
        bot=bot,
        curr_time=datetime(2026, 12, 15, 0, 49, 50, tzinfo=UTC),
        now_fn=lambda: next(clock_ticks),
    )

    assert res.status is GuildRosterWatchPassStatus.COMPLETED
    assert res.deferred_guild_ids == ()
    assert delivered_ids == [111, 222]
    assert [r.server_id for r in res.post_results] == [111, 222]
    assert res.finished_at == datetime(2026, 12, 15, 0, 50, 6, tzinfo=UTC)

    # Regression: if initial Phase 3 delivery produced an unrecorded post and the fallback flush's
    # batch DB read raises, the initial unrecorded post must still be preserved for reconciliation.
    async def _unrecorded_first_post(*, guild, **kwargs):
        return GuildRosterWatchPostResult(
            server_id=guild.id,
            utc_day=today,
            status=GuildRosterWatchPostStatus.FAILED_ERROR,
            departed_count=2,
            missing_guild_count=1,
            page_count=1,
            messages_sent=1,
            recorded=False,
            error=RuntimeError("db write failed"),
        )

    monkeypatch.setattr(
        scheduler,
        "get_classicrank_guild_daily_snapshots_for_day",
        AsyncMock(side_effect=[{}, {"alpha": snap_alpha}]),
    )
    monkeypatch.setattr(
        scheduler,
        "get_latest_prior_classicrank_guild_daily_snapshots",
        AsyncMock(side_effect=[{}, RuntimeError("db down during fallback")]),
    )
    monkeypatch.setattr(scheduler, "post_guild_roster_watch_update", _unrecorded_first_post)

    fallback_err_ticks = iter(
        [
            datetime(2026, 12, 15, 0, 49, 55, tzinfo=UTC),
            datetime(2026, 12, 15, 0, 50, 5, tzinfo=UTC),
            datetime(2026, 12, 15, 0, 50, 6, tzinfo=UTC),
        ]
    )
    fallback_err_res = await run_guild_roster_watch_pass(
        bot=bot,
        curr_time=datetime(2026, 12, 15, 0, 49, 50, tzinfo=UTC),
        now_fn=lambda: next(fallback_err_ticks),
    )
    assert fallback_err_res.status is GuildRosterWatchPassStatus.FAILED_ERROR
    assert [
        (item.server_id, item.utc_day, item.departed_count, item.missing_guild_count)
        for item in fallback_err_res.unrecorded_sent_posts
    ] == [(111, today, 2, 1)]

    # Regression: if fallback delivery after the retry cutoff returns DEFERRED_MISSING_SNAPSHOTS,
    # report FAILED_ERROR (preserving the capture error) instead of misreporting COMPLETED.
    rate_limit_err = ClassicRankError.rate_limited(retry_after_seconds=30.0)

    async def _deferred_fallback_post(*, guild, **kwargs):
        if guild.id == 111:
            return GuildRosterWatchPostResult(
                server_id=111,
                utc_day=today,
                status=GuildRosterWatchPostStatus.POSTED,
                departed_count=1,
                page_count=1,
                messages_sent=1,
                recorded=True,
            )
        return GuildRosterWatchPostResult(
            server_id=222,
            utc_day=today,
            status=GuildRosterWatchPostStatus.DEFERRED_MISSING_SNAPSHOTS,
            skipped_guild_count=1,
        )

    monkeypatch.setattr(
        scheduler,
        "get_classicrank_guild_daily_snapshots_for_day",
        AsyncMock(side_effect=[{}, {"alpha": snap_alpha}]),
    )
    monkeypatch.setattr(scheduler, "get_latest_prior_classicrank_guild_daily_snapshots", AsyncMock(return_value={}))
    monkeypatch.setattr(
        scheduler,
        "capture_daily_guild_rosters",
        AsyncMock(
            return_value=GuildRosterCaptureResult(
                utc_day=today,
                captured_at=datetime(2026, 12, 15, 0, 49, 50, tzinfo=UTC),
                total_guilds=2,
                persisted_count=1,
                captured_guild_keys=("alpha",),
                failed_guild_keys=("beta",),
                failed_guild_names=("Beta",),
                error=rate_limit_err,
            )
        ),
    )
    monkeypatch.setattr(scheduler, "post_guild_roster_watch_update", _deferred_fallback_post)

    deferred_fallback_ticks = iter(
        [
            datetime(2026, 12, 15, 0, 49, 55, tzinfo=UTC),
            datetime(2026, 12, 15, 0, 50, 5, tzinfo=UTC),
            datetime(2026, 12, 15, 0, 50, 6, tzinfo=UTC),
        ]
    )
    deferred_fallback_res = await run_guild_roster_watch_pass(
        bot=bot,
        curr_time=datetime(2026, 12, 15, 0, 49, 50, tzinfo=UTC),
        now_fn=lambda: next(deferred_fallback_ticks),
    )
    assert deferred_fallback_res.status is GuildRosterWatchPassStatus.FAILED_ERROR
    assert deferred_fallback_res.error is rate_limit_err
    assert deferred_fallback_res.deferred_guild_ids == ()
    assert [(r.server_id, r.status) for r in deferred_fallback_res.post_results] == [
        (111, GuildRosterWatchPostStatus.POSTED),
        (222, GuildRosterWatchPostStatus.DEFERRED_MISSING_SNAPSHOTS),
    ]


async def test_stale_missing_keys_do_not_mask_pending_outage_and_mid_grace_registration_refetches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CLASSICRANK_API_KEY", "test-key")
    today = date(2026, 12, 15)
    guild_2 = MagicMock(spec=discord.Guild, id=222)
    guild_2.unavailable = False
    bot = _make_bot(guilds={222: guild_2})

    # 1. Stale 404 key "alpha" from already-completed Server 1 does not suppress final-attempt FAILED_ERROR
    #    when pending Server 2's only guild ("Beta") fails transiently.
    cfg_pending = _make_config(server_id=222, guild_names=("Beta",))
    rate_limit_err = ClassicRankError.rate_limited(retry_after_seconds=30.0)
    post_mock = AsyncMock()
    monkeypatch.setattr(scheduler, "is_client_initialized", lambda: True)
    monkeypatch.setattr(scheduler, "get_active_guild_roster_watch_configs", AsyncMock(return_value=[cfg_pending]))
    monkeypatch.setattr(scheduler, "get_guild_roster_watch_post_server_ids", AsyncMock(return_value=set()))
    monkeypatch.setattr(scheduler, "get_classicrank_guild_daily_snapshots_for_day", AsyncMock(return_value={}))
    monkeypatch.setattr(
        scheduler,
        "capture_daily_guild_rosters",
        AsyncMock(
            return_value=GuildRosterCaptureResult(
                utc_day=today,
                captured_at=datetime(2026, 12, 15, 0, 55, 0, tzinfo=UTC),
                total_guilds=1,
                persisted_count=0,
                failed_guild_keys=("beta",),
                failed_guild_names=("Beta",),
                error=rate_limit_err,
            )
        ),
    )
    monkeypatch.setattr(scheduler, "post_guild_roster_watch_update", post_mock)

    final_res = await run_guild_roster_watch_pass(
        bot=bot,
        curr_time=datetime(2026, 12, 15, 0, 55, 0, tzinfo=UTC),
        known_missing_guild_keys=("alpha",),
    )
    assert final_res.status is GuildRosterWatchPassStatus.FAILED_ERROR
    assert final_res.error is rate_limit_err
    assert final_res.missing_roster_guild_keys == ("alpha",)
    post_mock.assert_not_awaited()

    early_res = await run_guild_roster_watch_pass(
        bot=bot,
        curr_time=datetime(2026, 12, 15, 0, 20, 0, tzinfo=UTC),
        known_missing_guild_keys=("alpha",),
    )
    assert early_res.status is GuildRosterWatchPassStatus.RETRY_TRANSIENT_FAILURE
    assert early_res.error is rate_limit_err
    post_mock.assert_not_awaited()

    # 2. Guild "Alpha" observed 404 at 00:05 UTC, then registered by Server 2 at 00:10 UTC:
    #    Pass 2 at 00:15 UTC invalidates the stale 404 cache entry and re-fetches Alpha from ClassicRank.
    guild_1 = MagicMock(spec=discord.Guild, id=111)
    guild_1.unavailable = False
    bot_both = _make_bot(guilds={111: guild_1, 222: guild_2})

    cfg_1 = _make_config(server_id=111, guild_names=("Alpha", "Beta"))
    fresh_reg_time = datetime(2026, 12, 15, 0, 10, 0, tzinfo=UTC)
    cfg_2_fresh = ServerGuildRosterWatchConfig(
        server_id=222,
        channel_id=222,
        guilds=[
            ServerGuildRosterWatchGuild(
                server_id=222,
                world="windia",
                normalized_guild_name="alpha",
                guild_name="Alpha",
                sort_order=0,
                baseline_snapshot_id=20,
                created_at=fresh_reg_time,
            )
        ],
        created_at=fresh_reg_time,
        updated_at=fresh_reg_time,
    )
    snap_alpha = _make_snapshot(snapshot_id=100, guild_name="Alpha", utc_day=today)
    snap_beta = _make_snapshot(snapshot_id=101, guild_name="Beta", utc_day=today)
    capture_batches: list[list[str]] = []
    db_snaps: dict[str, ClassicRankGuildRosterSnapshotRecord] = {}
    seen_missing_by_server: dict[int, set[str]] = {}

    async def _fake_capture(*, curr_time, utc_day, world, client, guild_names):
        capture_batches.append(list(guild_names))
        if len(capture_batches) == 1:
            return GuildRosterCaptureResult(
                utc_day=utc_day,
                captured_at=curr_time,
                total_guilds=2,
                persisted_count=0,
                missing_guild_keys=("alpha",),
                missing_guild_names=("Alpha",),
                failed_guild_keys=("beta",),
                failed_guild_names=("Beta",),
                error=rate_limit_err,
            )
        db_snaps["alpha"] = snap_alpha
        db_snaps["beta"] = snap_beta
        return GuildRosterCaptureResult(
            utc_day=utc_day,
            captured_at=curr_time,
            total_guilds=2,
            persisted_count=2,
            captured_guild_keys=("alpha", "beta"),
        )

    async def _fake_post(*, guild, missing_guild_keys, **_kwargs):
        seen_missing_by_server[guild.id] = set(missing_guild_keys)
        return GuildRosterWatchPostResult(
            server_id=guild.id,
            utc_day=today,
            status=GuildRosterWatchPostStatus.POSTED,
            departed_count=0,
            page_count=1,
            messages_sent=1,
            recorded=True,
        )

    active_calls = 0

    async def _fake_active_configs():
        nonlocal active_calls
        active_calls += 1
        return [cfg_1] if active_calls == 1 else [cfg_1, cfg_2_fresh]

    timestamps = iter(
        [
            # Pass 1: started_at, post-capture finish check, post-Phase-3 finish check.
            datetime(2026, 12, 15, 0, 5, 0, tzinfo=UTC),
            datetime(2026, 12, 15, 0, 5, 1, tzinfo=UTC),
            datetime(2026, 12, 15, 0, 5, 2, tzinfo=UTC),
            # Pass 2: started_at, post-Phase-3 finish check.
            datetime(2026, 12, 15, 0, 15, 2, tzinfo=UTC),
            datetime(2026, 12, 15, 0, 15, 4, tzinfo=UTC),
        ]
    )
    sleep_delays: list[float] = []

    async def _fake_sleep(delay: float) -> None:
        sleep_delays.append(delay)
        if len(sleep_delays) == 2:
            raise asyncio.CancelledError

    monkeypatch.setattr(scheduler, "get_active_guild_roster_watch_configs", _fake_active_configs)
    monkeypatch.setattr(
        scheduler,
        "get_classicrank_guild_daily_snapshots_for_day",
        AsyncMock(side_effect=lambda **_k: dict(db_snaps)),
    )
    monkeypatch.setattr(scheduler, "get_latest_prior_classicrank_guild_daily_snapshots", AsyncMock(return_value={}))
    monkeypatch.setattr(scheduler, "get_classicrank_guild_roster_snapshots_by_ids", AsyncMock(return_value={}))
    monkeypatch.setattr(scheduler, "get_all_user_characters", AsyncMock(return_value=[]))
    monkeypatch.setattr(scheduler, "capture_daily_guild_rosters", _fake_capture)
    monkeypatch.setattr(scheduler, "post_guild_roster_watch_update", _fake_post)

    with pytest.raises(asyncio.CancelledError):
        await run_guild_roster_watch_loop(
            bot=bot_both,
            now_fn=lambda: next(timestamps),
            sleep_fn=_fake_sleep,
        )

    assert capture_batches == [["Alpha", "Beta"], ["Alpha", "Beta"]]
    assert seen_missing_by_server == {111: set(), 222: set()}
    assert sleep_delays == [600.0, 85497.0]

    # 3. Cached 404 key is dropped when today_snapshots already holds a daily snapshot for that guild.
    monkeypatch.setattr(scheduler, "get_active_guild_roster_watch_configs", AsyncMock(return_value=[cfg_1]))
    monkeypatch.setattr(scheduler, "get_guild_roster_watch_post_server_ids", AsyncMock(return_value=set()))
    monkeypatch.setattr(
        scheduler,
        "get_classicrank_guild_daily_snapshots_for_day",
        AsyncMock(return_value={"alpha": snap_alpha, "beta": snap_beta}),
    )
    snapshot_prune_capture = AsyncMock()
    monkeypatch.setattr(scheduler, "capture_daily_guild_rosters", snapshot_prune_capture)
    pruned_res = await run_guild_roster_watch_pass(
        bot=bot_both,
        curr_time=datetime(2026, 12, 15, 0, 15, 0, tzinfo=UTC),
        known_missing_guild_keys=("alpha",),
        known_missing_observed_at={"alpha": datetime(2026, 12, 15, 0, 5, 0, tzinfo=UTC)},
    )
    assert pruned_res.status is GuildRosterWatchPassStatus.COMPLETED
    assert pruned_res.missing_roster_guild_keys == ()
    assert pruned_res.missing_roster_observed_at == ()
    snapshot_prune_capture.assert_not_awaited()

    # 4. Whitespace-padded / multi-space observation keys normalize cleanly, and a fresh registration
    #    on an already-posted active server invalidates the cached 404 key for remaining pending servers.
    cfg_2_already_posted = ServerGuildRosterWatchConfig(
        server_id=222,
        channel_id=222,
        guilds=[
            ServerGuildRosterWatchGuild(
                server_id=222,
                world="windia",
                normalized_guild_name="my guild",
                guild_name="My Guild",
                sort_order=0,
                baseline_snapshot_id=30,
                created_at=fresh_reg_time,
            )
        ],
        created_at=fresh_reg_time,
        updated_at=fresh_reg_time,
    )
    cfg_1_my_guild = _make_config(server_id=111, guild_names=("My Guild",))
    monkeypatch.setattr(
        scheduler,
        "get_active_guild_roster_watch_configs",
        AsyncMock(return_value=[cfg_1_my_guild, cfg_2_already_posted]),
    )
    monkeypatch.setattr(scheduler, "get_guild_roster_watch_post_server_ids", AsyncMock(return_value={222}))
    monkeypatch.setattr(scheduler, "get_classicrank_guild_daily_snapshots_for_day", AsyncMock(return_value={}))
    refetch_mock = AsyncMock(
        return_value=GuildRosterCaptureResult(
            utc_day=today,
            captured_at=datetime(2026, 12, 15, 0, 15, 0, tzinfo=UTC),
            total_guilds=1,
            persisted_count=1,
            captured_guild_keys=("my guild",),
        )
    )
    monkeypatch.setattr(scheduler, "capture_daily_guild_rosters", refetch_mock)
    monkeypatch.setattr(
        scheduler,
        "post_guild_roster_watch_update",
        AsyncMock(
            return_value=GuildRosterWatchPostResult(
                server_id=111,
                utc_day=today,
                status=GuildRosterWatchPostStatus.POSTED,
                departed_count=0,
                page_count=1,
                messages_sent=1,
                recorded=True,
            )
        ),
    )
    norm_res = await run_guild_roster_watch_pass(
        bot=bot_both,
        curr_time=datetime(2026, 12, 15, 0, 15, 0, tzinfo=UTC),
        known_missing_guild_keys=("  My   Guild  ",),
        known_missing_observed_at={"  My   Guild  ": datetime(2026, 12, 15, 0, 5, 0, tzinfo=UTC)},
    )
    assert norm_res.status is GuildRosterWatchPassStatus.COMPLETED
    assert norm_res.missing_roster_guild_keys == ()
    refetch_mock.assert_awaited_once_with(
        curr_time=datetime(2026, 12, 15, 0, 15, 0, tzinfo=UTC),
        utc_day=today,
        world="windia",
        client=None,
        guild_names=["My Guild"],
    )


async def test_loop_readiness_retries_auth_no_retry_and_midnight_reconciliation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from services.classicrank.scheduler_common import will_retry_fit_in_grace_window

    # Validate normalization and positive backoff check on shared helper.
    assert (
        will_retry_fit_in_grace_window(
            curr_time=datetime(2026, 12, 15, 0, 20, 0),
            grace_end=datetime(2026, 12, 15, 1, 0, 0),
            retry_backoff_seconds=600.0,
        )
        is True
    )
    with pytest.raises(ValueError, match="retry_backoff_seconds"):
        will_retry_fit_in_grace_window(
            curr_time=datetime(2026, 12, 15, 0, 20, 0, tzinfo=UTC),
            grace_end=datetime(2026, 12, 15, 1, 0, 0, tzinfo=UTC),
            retry_backoff_seconds=0.0,
        )

    monkeypatch.setenv("CLASSICRANK_API_KEY", "test-key")
    pending_entry = UnrecordedGuildRosterWatchPost(
        server_id=111,
        utc_day=date(2026, 12, 15),
        departed_count=1,
        missing_guild_count=0,
        posted_at=datetime(2026, 12, 15, 0, 10, 0, tzinfo=UTC),
    )

    # 1. Early skips preserve unrecorded_sent_posts, missing_roster_guild_keys, and missing_roster_observed_at.
    ghost_observed_at = datetime(2026, 12, 15, 0, 5, 0, tzinfo=UTC)
    monkeypatch.setattr(scheduler, "is_client_initialized", lambda: True)
    outside = await run_guild_roster_watch_pass(
        bot=_make_bot(),
        curr_time=datetime(2026, 12, 15, 2, 0, 0, tzinfo=UTC),
        known_missing_guild_keys=("ghost",),
        known_missing_observed_at={"ghost": ghost_observed_at},
        unrecorded_sent_posts=(pending_entry,),
    )
    assert outside.status is GuildRosterWatchPassStatus.SKIPPED_OUTSIDE_GRACE_WINDOW
    assert outside.unrecorded_sent_posts == (pending_entry,)
    assert outside.missing_roster_guild_keys == ("ghost",)
    assert outside.missing_roster_observed_at == (("ghost", ghost_observed_at),)

    unready = await run_guild_roster_watch_pass(
        bot=_make_bot(is_ready=False),
        curr_time=datetime(2026, 12, 15, 0, 10, 0, tzinfo=UTC),
        known_missing_guild_keys=("ghost",),
        known_missing_observed_at={"ghost": ghost_observed_at},
        unrecorded_sent_posts=(pending_entry,),
    )
    assert unready.status is GuildRosterWatchPassStatus.SKIPPED_BOT_NOT_READY
    assert unready.unrecorded_sent_posts == (pending_entry,)
    assert unready.missing_roster_guild_keys == ("ghost",)
    assert unready.missing_roster_observed_at == (("ghost", ghost_observed_at),)

    # 2. Failed reconciliation retries when active_configs is empty.
    monkeypatch.setattr(scheduler, "create_guild_roster_watch_post", AsyncMock(side_effect=RuntimeError("db down")))
    monkeypatch.setattr(scheduler, "get_active_guild_roster_watch_configs", AsyncMock(return_value=[]))
    reconcile_retry = await run_guild_roster_watch_pass(
        bot=_make_bot(),
        curr_time=datetime(2026, 12, 15, 0, 15, 0, tzinfo=UTC),
        unrecorded_sent_posts=(pending_entry,),
    )
    assert reconcile_retry.status is GuildRosterWatchPassStatus.RETRY_TRANSIENT_FAILURE
    assert reconcile_retry.unrecorded_sent_posts == (pending_entry,)

    # 3. Unexpected exception inside pass retries inside grace window and fails on final attempt.
    monkeypatch.setattr(
        scheduler,
        "get_active_guild_roster_watch_configs",
        AsyncMock(side_effect=RuntimeError("unexpected")),
    )
    err_retry = await run_guild_roster_watch_pass(
        bot=_make_bot(),
        curr_time=datetime(2026, 12, 15, 0, 15, 0, tzinfo=UTC),
        known_missing_guild_keys=("ghost",),
        known_missing_observed_at={"ghost": ghost_observed_at},
        unrecorded_sent_posts=(pending_entry,),
    )
    assert err_retry.status is GuildRosterWatchPassStatus.RETRY_TRANSIENT_FAILURE
    assert err_retry.unrecorded_sent_posts == (pending_entry,)
    assert err_retry.missing_roster_guild_keys == ("ghost",)
    assert err_retry.missing_roster_observed_at == (("ghost", ghost_observed_at),)

    err_final = await run_guild_roster_watch_pass(
        bot=_make_bot(),
        curr_time=datetime(2026, 12, 15, 0, 55, 0, tzinfo=UTC),
        known_missing_guild_keys=("ghost",),
        known_missing_observed_at={"ghost": ghost_observed_at},
        unrecorded_sent_posts=(pending_entry,),
    )
    assert err_final.status is GuildRosterWatchPassStatus.FAILED_ERROR
    assert err_final.unrecorded_sent_posts == (pending_entry,)
    assert err_final.missing_roster_guild_keys == ("ghost",)
    assert err_final.missing_roster_observed_at == (("ghost", ghost_observed_at),)

    # 4. Loop retries SKIPPED_BOT_NOT_READY and SKIPPED_DB_UNAVAILABLE (when connect_db=True),
    #    but sleeps until next UTC day when connect_db=False or on AUTH_FAILED.
    monkeypatch.setattr(scheduler, "is_client_initialized", lambda: False)
    delays_retry: list[float] = []

    async def _sleep_2(delay: float) -> None:
        delays_retry.append(delay)
        if len(delays_retry) == 2:
            raise asyncio.CancelledError

    times_2 = iter(
        [
            datetime(2026, 12, 15, 0, 5, 0, tzinfo=UTC),
            datetime(2026, 12, 15, 0, 15, 0, tzinfo=UTC),
        ]
    )
    with pytest.raises(asyncio.CancelledError):
        await run_guild_roster_watch_loop(
            bot=_make_bot(is_ready=False),
            connect_db=True,
            now_fn=lambda: next(times_2),
            sleep_fn=_sleep_2,
        )
    assert delays_retry == [600.0, 600.0]

    delays_no_db: list[float] = []

    async def _sleep_1(delay: float) -> None:
        delays_no_db.append(delay)
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await run_guild_roster_watch_loop(
            bot=_make_bot(is_ready=True),
            connect_db=False,
            now_fn=lambda: datetime(2026, 12, 15, 0, 5, 0, tzinfo=UTC),
            sleep_fn=_sleep_1,
        )
    assert delays_no_db == [86101.0]

    # AUTH_FAILED in loop sleeps until next UTC day (does not retry every 10 minutes).
    guild_1 = MagicMock(spec=discord.Guild, id=111)
    guild_1.unavailable = False
    bot_1 = _make_bot(guilds={111: guild_1})
    cfg_1 = _make_config(server_id=111, guild_names=("Alpha",))
    monkeypatch.setattr(scheduler, "is_client_initialized", lambda: True)
    monkeypatch.setattr(scheduler, "get_active_guild_roster_watch_configs", AsyncMock(return_value=[cfg_1]))
    monkeypatch.setattr(scheduler, "get_guild_roster_watch_post_server_ids", AsyncMock(return_value=set()))
    monkeypatch.setattr(scheduler, "get_classicrank_guild_daily_snapshots_for_day", AsyncMock(return_value={}))
    monkeypatch.setattr(
        scheduler,
        "capture_daily_guild_rosters",
        AsyncMock(
            return_value=GuildRosterCaptureResult(
                utc_day=date(2026, 12, 15),
                captured_at=datetime(2026, 12, 15, 0, 5, 0, tzinfo=UTC),
                total_guilds=1,
                persisted_count=0,
                failed_guild_keys=("alpha",),
                failed_guild_names=("Alpha",),
                error=ClassicRankError.auth_failed(status_code=401, reason="invalid_api_key"),
            )
        ),
    )
    auth_delays: list[float] = []

    async def _sleep_auth(delay: float) -> None:
        auth_delays.append(delay)
        raise asyncio.CancelledError

    auth_times = iter(
        [
            datetime(2026, 12, 15, 0, 5, 0, tzinfo=UTC),
            datetime(2026, 12, 15, 0, 5, 2, tzinfo=UTC),
        ]
    )
    with pytest.raises(asyncio.CancelledError):
        await run_guild_roster_watch_loop(
            bot=bot_1,
            now_fn=lambda: next(auth_times),
            sleep_fn=_sleep_auth,
        )
    assert auth_delays == [86099.0]

    # 5. Full loop reconciles a prior-day unrecorded post across UTC midnight while still delivering Day 2.
    day_1 = date(2026, 12, 15)
    day_2 = date(2026, 12, 16)
    snap_1 = _make_snapshot(snapshot_id=100, guild_name="Alpha", utc_day=day_1)
    snap_2 = _make_snapshot(snapshot_id=101, guild_name="Alpha", utc_day=day_2)
    recorded_rows: list[tuple[int, date, int, int]] = []
    posted_days: dict[date, set[int]] = {day_1: set(), day_2: set()}

    async def _fake_create_post(
        *,
        server_id: int,
        utc_day: date,
        departed_count: int,
        missing_guild_count: int,
        posted_at: datetime,
    ):
        recorded_rows.append((server_id, utc_day, departed_count, missing_guild_count))
        posted_days.setdefault(utc_day, set()).add(server_id)
        return MagicMock(server_id=server_id, utc_day=utc_day, posted_at=posted_at)

    async def _fake_post_midnight(*, utc_day: date, **_kwargs):
        if utc_day == day_1:
            return GuildRosterWatchPostResult(
                server_id=111,
                utc_day=day_1,
                status=GuildRosterWatchPostStatus.FAILED_ERROR,
                departed_count=2,
                missing_guild_count=1,
                page_count=1,
                messages_sent=1,
                recorded=False,
                error=RuntimeError("db write failed"),
            )
        posted_days.setdefault(utc_day, set()).add(111)
        return GuildRosterWatchPostResult(
            server_id=111,
            utc_day=day_2,
            status=GuildRosterWatchPostStatus.POSTED,
            departed_count=1,
            missing_guild_count=0,
            page_count=1,
            messages_sent=1,
            recorded=True,
        )

    post_midnight_mock = AsyncMock(side_effect=_fake_post_midnight)
    monkeypatch.setattr(scheduler, "create_guild_roster_watch_post", _fake_create_post)
    monkeypatch.setattr(
        scheduler,
        "get_guild_roster_watch_post_server_ids",
        AsyncMock(side_effect=lambda *, utc_day: set(posted_days.get(utc_day, set()))),
    )
    monkeypatch.setattr(
        scheduler,
        "get_classicrank_guild_daily_snapshots_for_day",
        AsyncMock(side_effect=lambda *, utc_day, **_k: {"alpha": snap_1 if utc_day == day_1 else snap_2}),
    )
    monkeypatch.setattr(scheduler, "get_latest_prior_classicrank_guild_daily_snapshots", AsyncMock(return_value={}))
    monkeypatch.setattr(scheduler, "get_classicrank_guild_roster_snapshots_by_ids", AsyncMock(return_value={}))
    monkeypatch.setattr(scheduler, "get_all_user_characters", AsyncMock(return_value=[]))
    monkeypatch.setattr(scheduler, "post_guild_roster_watch_update", post_midnight_mock)

    midnight_times = iter(
        [
            datetime(2026, 12, 15, 0, 55, 0, tzinfo=UTC),
            datetime(2026, 12, 15, 0, 55, 2, tzinfo=UTC),
            datetime(2026, 12, 16, 0, 0, 1, tzinfo=UTC),
            datetime(2026, 12, 16, 0, 0, 3, tzinfo=UTC),
        ]
    )
    midnight_sleeps: list[float] = []

    async def _sleep_midnight(delay: float) -> None:
        midnight_sleeps.append(delay)
        if len(midnight_sleeps) == 2:
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await run_guild_roster_watch_loop(
            bot=bot_1,
            now_fn=lambda: next(midnight_times),
            sleep_fn=_sleep_midnight,
        )

    assert recorded_rows == [(111, day_1, 2, 1)]
    assert [call.kwargs["utc_day"] for call in post_midnight_mock.await_args_list] == [day_1, day_2]
    assert posted_days[day_1] == {111}
    assert posted_days[day_2] == {111}


async def test_legacy_non_path_safe_guild_is_not_fetched_and_does_not_retry(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("CLASSICRANK_API_KEY", "test-key")
    today = date(2026, 12, 15)
    guild_1 = MagicMock(spec=discord.Guild, id=111)
    guild_1.unavailable = False
    bot = _make_bot(guilds={111: guild_1})
    cfg_1 = _make_config(server_id=111, guild_names=("Legacy/Guild",))

    capture_mock = AsyncMock()
    post_mock = AsyncMock(
        return_value=GuildRosterWatchPostResult(
            server_id=111,
            utc_day=today,
            status=GuildRosterWatchPostStatus.NO_UPDATES,
            recorded=True,
        )
    )
    monkeypatch.setattr(scheduler, "is_client_initialized", lambda: True)
    monkeypatch.setattr(scheduler, "get_active_guild_roster_watch_configs", AsyncMock(return_value=[cfg_1]))
    monkeypatch.setattr(scheduler, "get_guild_roster_watch_post_server_ids", AsyncMock(return_value=set()))
    monkeypatch.setattr(scheduler, "get_classicrank_guild_daily_snapshots_for_day", AsyncMock(return_value={}))
    monkeypatch.setattr(scheduler, "capture_daily_guild_rosters", capture_mock)
    monkeypatch.setattr(scheduler, "post_guild_roster_watch_update", post_mock)

    with caplog.at_level(logging.WARNING, logger="services.classicrank.guild_roster_watch_scheduler"):
        res = await run_guild_roster_watch_pass(bot=bot, curr_time=datetime(2026, 12, 15, 0, 15, 0, tzinfo=UTC))

    assert res.status is GuildRosterWatchPassStatus.COMPLETED
    capture_mock.assert_not_awaited()
    post_mock.assert_awaited_once()
    assert any("Legacy/Guild" in record.getMessage() for record in caplog.records)
