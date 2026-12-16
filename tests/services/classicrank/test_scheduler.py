import asyncio
from datetime import UTC, date, datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from data.classicrank.models import ClassicRankDailyHistoryRecord
from data.daily_levelup.models import ServerDailyLevelupConfig, ServerDailyLevelupRole
from data.user_characters.models import UserCharacter
from services.classicrank import scheduler
from services.classicrank.daily_levelups import (
    DailyHistoryCaptureResult,
    DailyLevelupPostResult,
    DailyLevelupPostStatus,
)
from services.classicrank.errors import ClassicRankError
from services.classicrank.scheduler import (
    DAILY_LEVELUP_GRACE_WINDOW,
    DAILY_LEVELUP_RETRY_BACKOFF_SECONDS,
    DailyLevelupPassStatus,
    compute_daily_levelup_sleep_seconds,
    is_within_daily_levelup_grace_window,
    run_daily_levelup_loop,
    run_daily_levelup_pass,
)


def _make_config(
    *, server_id: int, channel_id: int = 222, role_ids: tuple[int, ...] = (333,)
) -> ServerDailyLevelupConfig:
    now = datetime(2026, 12, 15, 0, 0, 0, tzinfo=UTC)
    return ServerDailyLevelupConfig(
        server_id=server_id,
        channel_id=channel_id,
        message=None,
        roles=[
            ServerDailyLevelupRole(server_id=server_id, role_id=role_id, sort_order=idx, created_at=now)
            for idx, role_id in enumerate(role_ids)
        ],
        created_at=now,
        updated_at=now,
    )


def _make_user_character(*, char_id: int, user_id: int, name: str) -> UserCharacter:
    return UserCharacter(
        id=char_id,
        user_id=user_id,
        name=name,
        normalized_name=name.strip().casefold(),
        created_at=datetime(2026, 12, 14, 12, 0, 0, tzinfo=UTC),
    )


def _make_history(*, name: str, utc_day: date, level: int) -> ClassicRankDailyHistoryRecord:
    return ClassicRankDailyHistoryRecord(
        world="windia",
        normalized_name=name.strip().casefold(),
        utc_day=utc_day,
        level=level,
        fame=10,
        overall_rank=50,
        recorded_at=datetime(utc_day.year, utc_day.month, utc_day.day, 0, 0, 5, tzinfo=UTC),
    )


def _make_bot(
    *, guilds: dict[int, MagicMock] | None = None, is_ready: bool = True, is_closed: bool = False
) -> MagicMock:
    bot = MagicMock(spec=discord.Client)
    bot.is_closed = MagicMock(return_value=is_closed)
    bot.is_ready = MagicMock(return_value=is_ready)
    bot.wait_until_ready = AsyncMock()
    guild_map = guilds or {}
    bot.get_guild.side_effect = guild_map.get
    return bot


def test_grace_window_and_sleep_calculations() -> None:
    assert timedelta(hours=1) == DAILY_LEVELUP_GRACE_WINDOW
    assert DAILY_LEVELUP_RETRY_BACKOFF_SECONDS == 600.0

    # Grace window covers [00:00:00 UTC, 01:00:00 UTC), normalizing non-UTC offsets properly.
    assert is_within_daily_levelup_grace_window(curr_time=datetime(2026, 12, 15, 0, 0, 0, tzinfo=UTC)) is True
    assert is_within_daily_levelup_grace_window(curr_time=datetime(2026, 12, 15, 0, 25, 0, tzinfo=UTC)) is True
    assert is_within_daily_levelup_grace_window(curr_time=datetime(2026, 12, 15, 0, 59, 59, tzinfo=UTC)) is True
    assert (
        is_within_daily_levelup_grace_window(
            curr_time=datetime(2026, 12, 14, 19, 30, 0, tzinfo=timezone(timedelta(hours=-5)))
        )
        is True
    )
    assert is_within_daily_levelup_grace_window(curr_time=datetime(2026, 12, 15, 1, 0, 0, tzinfo=UTC)) is False
    assert is_within_daily_levelup_grace_window(curr_time=datetime(2026, 12, 15, 2, 0, 0, tzinfo=UTC)) is False

    with pytest.raises(ValueError, match="grace_window"):
        is_within_daily_levelup_grace_window(
            curr_time=datetime(2026, 12, 15, 0, 5, 0, tzinfo=UTC),
            grace_window=timedelta(0),
        )

    # Normal run sleeps until 00:00:01 UTC of the following day.
    assert (
        compute_daily_levelup_sleep_seconds(
            started_at=datetime(2026, 12, 15, 2, 0, 0, tzinfo=UTC),
            finished_at=datetime(2026, 12, 15, 2, 0, 0, tzinfo=UTC),
            should_retry=False,
        )
        == 79201.0
    )

    # Transient failure inside grace window backs off 600s if retry fits before 01:00:00 UTC.
    assert (
        compute_daily_levelup_sleep_seconds(
            started_at=datetime(2026, 12, 15, 0, 20, 0, tzinfo=UTC),
            finished_at=datetime(2026, 12, 15, 0, 20, 5, tzinfo=UTC),
            should_retry=True,
        )
        == 600.0
    )

    # If retrying would land at or after 01:00:00 UTC, sleep until next day 00:00:01 UTC instead.
    assert (
        compute_daily_levelup_sleep_seconds(
            started_at=datetime(2026, 12, 15, 0, 55, 0, tzinfo=UTC),
            finished_at=datetime(2026, 12, 15, 0, 55, 0, tzinfo=UTC),
            should_retry=True,
        )
        == 83101.0
    )


async def test_run_daily_levelup_pass_skips_outside_grace_window_and_unready_states(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot = _make_bot()
    capture_mock = AsyncMock()
    post_mock = AsyncMock()
    active_cfg_mock = AsyncMock()
    monkeypatch.setattr(scheduler, "capture_daily_character_history", capture_mock)
    monkeypatch.setattr(scheduler, "post_guild_daily_levelups", post_mock)
    monkeypatch.setattr(scheduler, "get_active_daily_levelup_configs", active_cfg_mock)
    monkeypatch.setattr(scheduler, "is_client_initialized", lambda: True)

    # 1. Startup at 02:00 UTC is outside grace window -> zero DB/API/Discord work.
    outside_res = await run_daily_levelup_pass(
        bot=bot,
        curr_time=datetime(2026, 12, 15, 2, 0, 0, tzinfo=UTC),
    )
    assert outside_res.status is DailyLevelupPassStatus.SKIPPED_OUTSIDE_GRACE_WINDOW
    active_cfg_mock.assert_not_awaited()
    capture_mock.assert_not_awaited()
    post_mock.assert_not_awaited()

    # 2. DB disabled or client uninitialized skips cleanly.
    no_db_res = await run_daily_levelup_pass(
        bot=bot,
        connect_db=False,
        curr_time=datetime(2026, 12, 15, 0, 15, 0, tzinfo=UTC),
    )
    assert no_db_res.status is DailyLevelupPassStatus.SKIPPED_DB_UNAVAILABLE

    monkeypatch.setattr(scheduler, "is_client_initialized", lambda: False)
    uninit_res = await run_daily_levelup_pass(
        bot=bot,
        connect_db=True,
        curr_time=datetime(2026, 12, 15, 0, 15, 0, tzinfo=UTC),
    )
    assert uninit_res.status is DailyLevelupPassStatus.SKIPPED_DB_UNAVAILABLE

    # 3. Bot not ready yet skips cleanly.
    monkeypatch.setattr(scheduler, "is_client_initialized", lambda: True)
    unready_bot = _make_bot(is_ready=False)
    unready_res = await run_daily_levelup_pass(
        bot=unready_bot,
        curr_time=datetime(2026, 12, 15, 0, 15, 0, tzinfo=UTC),
    )
    assert unready_res.status is DailyLevelupPassStatus.SKIPPED_BOT_NOT_READY


async def test_run_daily_levelup_pass_startup_at_0025_captures_batches_prior_and_isolates_servers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now_0025 = datetime(2026, 12, 15, 0, 25, 0, tzinfo=UTC)
    today = date(2026, 12, 15)
    yesterday = date(2026, 12, 14)

    guild_1 = MagicMock(spec=discord.Guild, id=111)
    guild_2 = MagicMock(spec=discord.Guild, id=222)
    bot = _make_bot(guilds={111: guild_1, 222: guild_2})

    cfg_1 = _make_config(server_id=111)
    cfg_2 = _make_config(server_id=222)
    cfg_missing_guild = _make_config(server_id=333)
    chars = [_make_user_character(char_id=1, user_id=10, name="Hero")]

    today_snap = _make_history(name="Hero", utc_day=today, level=55)
    prior_snap = _make_history(name="Hero", utc_day=yesterday, level=54)
    history_reads = 0

    async def _get_today_history(*, normalized_names, utc_day, world):
        nonlocal history_reads
        history_reads += 1
        assert normalized_names == ["hero"]
        assert utc_day == today
        # Empty on initial check before capture, then populated after capture persists today's snapshot.
        return {} if history_reads == 1 else {"hero": today_snap}

    prior_mock = AsyncMock(return_value={"hero": prior_snap})
    capture_mock = AsyncMock(
        return_value=DailyHistoryCaptureResult(
            utc_day=today,
            recorded_at=now_0025,
            total_characters=1,
            persisted_count=1,
        )
    )

    # First guild encounters missing channel permissions; second guild still posts normally.
    async def _post_side_effect(*, guild, **kwargs):
        assert kwargs["today_history"] == {"hero": today_snap}
        assert kwargs["prior_history"] == {"hero": prior_snap}
        if guild.id == 111:
            return DailyLevelupPostResult(
                server_id=111,
                utc_day=today,
                status=DailyLevelupPostStatus.SKIPPED_MISSING_PERMISSIONS,
                levelup_count=1,
                page_count=1,
                missing_permissions=("embed_links",),
            )
        return DailyLevelupPostResult(
            server_id=222,
            utc_day=today,
            status=DailyLevelupPostStatus.POSTED,
            levelup_count=1,
            page_count=1,
            messages_sent=1,
            recorded=True,
        )

    post_mock = AsyncMock(side_effect=_post_side_effect)
    completed_days: set[date] = set()

    monkeypatch.setattr(scheduler, "is_client_initialized", lambda: True)
    monkeypatch.setattr(
        scheduler, "get_active_daily_levelup_configs", AsyncMock(return_value=[cfg_1, cfg_2, cfg_missing_guild])
    )
    monkeypatch.setattr(scheduler, "get_daily_levelup_post_server_ids", AsyncMock(return_value=set()))
    monkeypatch.setattr(scheduler, "get_all_user_characters", AsyncMock(return_value=chars))
    monkeypatch.setattr(scheduler, "get_classicrank_daily_history_for_day", _get_today_history)
    monkeypatch.setattr(scheduler, "get_latest_prior_classicrank_history", prior_mock)
    monkeypatch.setattr(scheduler, "capture_daily_character_history", capture_mock)
    monkeypatch.setattr(scheduler, "post_guild_daily_levelups", post_mock)

    res = await run_daily_levelup_pass(bot=bot, curr_time=now_0025, completed_capture_days=completed_days)

    assert res.status is DailyLevelupPassStatus.COMPLETED
    assert res.capture_result is not None and res.capture_result.persisted_count == 1
    assert completed_days == {today}
    assert [r.status for r in res.post_results] == [
        DailyLevelupPostStatus.SKIPPED_MISSING_PERMISSIONS,
        DailyLevelupPostStatus.POSTED,
    ]
    assert res.skipped_unavailable_guild_ids == (333,)
    capture_mock.assert_awaited_once()
    # Prior history is queried once cleanly and shared across both available guilds.
    prior_mock.assert_awaited_once_with(normalized_names=["hero"], before_day=today, world="windia")
    assert post_mock.await_count == 2

    # Unhandled exception raised from delivering to guild 111 is isolated and still delivers guild 222.
    async def _raise_then_post(*, guild, **kwargs):
        if guild.id == 111:
            raise RuntimeError("boom")
        return DailyLevelupPostResult(
            server_id=guild.id,
            utc_day=today,
            status=DailyLevelupPostStatus.POSTED,
            levelup_count=1,
            page_count=1,
            messages_sent=1,
            recorded=True,
        )

    monkeypatch.setattr(scheduler, "post_guild_daily_levelups", AsyncMock(side_effect=_raise_then_post))
    isolated_res = await run_daily_levelup_pass(bot=bot, curr_time=now_0025, completed_capture_days=completed_days)
    assert isolated_res.status is DailyLevelupPassStatus.COMPLETED
    assert [r.status for r in isolated_res.post_results] == [
        DailyLevelupPostStatus.FAILED_ERROR,
        DailyLevelupPostStatus.POSTED,
    ]


async def test_run_daily_levelup_pass_never_double_posts_on_0030_restart_and_recovers_partial_server_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now_0030 = datetime(2026, 12, 15, 0, 30, 0, tzinfo=UTC)
    today = date(2026, 12, 15)

    guild_1 = MagicMock(spec=discord.Guild, id=111)
    guild_2 = MagicMock(spec=discord.Guild, id=222)
    bot = _make_bot(guilds={111: guild_1, 222: guild_2})

    cfg_1 = _make_config(server_id=111)
    cfg_2 = _make_config(server_id=222)
    chars = [_make_user_character(char_id=1, user_id=10, name="Hero")]
    today_snap = _make_history(name="Hero", utc_day=today, level=55)

    capture_mock = AsyncMock()
    post_mock = AsyncMock(
        return_value=DailyLevelupPostResult(
            server_id=222,
            utc_day=today,
            status=DailyLevelupPostStatus.POSTED,
            levelup_count=1,
            page_count=1,
            messages_sent=1,
            recorded=True,
        )
    )

    monkeypatch.setattr(scheduler, "is_client_initialized", lambda: True)
    monkeypatch.setattr(scheduler, "get_active_daily_levelup_configs", AsyncMock(return_value=[cfg_1, cfg_2]))
    monkeypatch.setattr(scheduler, "get_all_user_characters", AsyncMock(return_value=chars))
    monkeypatch.setattr(
        scheduler, "get_classicrank_daily_history_for_day", AsyncMock(return_value={"hero": today_snap})
    )
    monkeypatch.setattr(scheduler, "get_latest_prior_classicrank_history", AsyncMock(return_value={}))
    monkeypatch.setattr(scheduler, "capture_daily_character_history", capture_mock)
    monkeypatch.setattr(scheduler, "post_guild_daily_levelups", post_mock)

    # 1. Both servers already recorded today -> neither captures nor posts on 00:30 UTC restart.
    monkeypatch.setattr(scheduler, "get_daily_levelup_post_server_ids", AsyncMock(return_value={111, 222}))
    noop_res = await run_daily_levelup_pass(bot=bot, curr_time=now_0030)
    assert noop_res.status is DailyLevelupPassStatus.COMPLETED
    assert noop_res.post_results == ()
    capture_mock.assert_not_awaited()
    post_mock.assert_not_awaited()

    # 2. Only guild 111 already posted -> skips capture (already snapped) and posts only pending guild 222.
    monkeypatch.setattr(scheduler, "get_daily_levelup_post_server_ids", AsyncMock(return_value={111}))
    partial_res = await run_daily_levelup_pass(bot=bot, curr_time=now_0030)
    assert partial_res.status is DailyLevelupPassStatus.COMPLETED
    assert len(partial_res.post_results) == 1
    assert partial_res.post_results[0].server_id == 222
    capture_mock.assert_not_awaited()
    post_mock.assert_awaited_once()

    # 3. Even with zero active server configs, missing daily character history still gets captured.
    monkeypatch.setattr(scheduler, "get_active_daily_levelup_configs", AsyncMock(return_value=[]))
    monkeypatch.setattr(scheduler, "get_daily_levelup_post_server_ids", AsyncMock(return_value=set()))
    monkeypatch.setattr(scheduler, "get_classicrank_daily_history_for_day", AsyncMock(return_value={}))
    capture_mock = AsyncMock(
        return_value=DailyHistoryCaptureResult(
            utc_day=today,
            recorded_at=now_0030,
            total_characters=1,
            persisted_count=1,
        )
    )
    monkeypatch.setattr(scheduler, "capture_daily_character_history", capture_mock)
    history_only_res = await run_daily_levelup_pass(bot=bot, curr_time=now_0030)
    assert history_only_res.status is DailyLevelupPassStatus.COMPLETED
    capture_mock.assert_awaited_once()


async def test_run_daily_levelup_pass_handles_transient_and_auth_capture_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    today = date(2026, 12, 15)
    guild_1 = MagicMock(spec=discord.Guild, id=111)
    bot = _make_bot(guilds={111: guild_1})
    cfg_1 = _make_config(server_id=111)
    chars = [_make_user_character(char_id=1, user_id=10, name="Hero")]

    rate_limit_err = ClassicRankError.rate_limited(retry_after_seconds=30.0)
    post_mock = AsyncMock(
        return_value=DailyLevelupPostResult(
            server_id=111,
            utc_day=today,
            status=DailyLevelupPostStatus.POSTED,
            levelup_count=1,
            page_count=1,
            messages_sent=1,
            recorded=True,
        )
    )

    monkeypatch.setattr(scheduler, "is_client_initialized", lambda: True)
    monkeypatch.setattr(scheduler, "get_active_daily_levelup_configs", AsyncMock(return_value=[cfg_1]))
    monkeypatch.setattr(scheduler, "get_daily_levelup_post_server_ids", AsyncMock(return_value=set()))
    monkeypatch.setattr(scheduler, "get_all_user_characters", AsyncMock(return_value=chars))
    monkeypatch.setattr(scheduler, "get_classicrank_daily_history_for_day", AsyncMock(return_value={}))
    monkeypatch.setattr(scheduler, "get_latest_prior_classicrank_history", AsyncMock(return_value={}))
    monkeypatch.setattr(scheduler, "post_guild_daily_levelups", post_mock)

    # 1. Transient failure at 00:20 UTC defers posting so retry at 00:30 UTC gets complete data.
    monkeypatch.setattr(
        scheduler,
        "capture_daily_character_history",
        AsyncMock(
            return_value=DailyHistoryCaptureResult(
                utc_day=today,
                recorded_at=datetime(2026, 12, 15, 0, 20, 0, tzinfo=UTC),
                total_characters=1,
                persisted_count=0,
                failed_names=("Hero",),
                error=rate_limit_err,
            )
        ),
    )
    retry_res = await run_daily_levelup_pass(
        bot=bot,
        curr_time=datetime(2026, 12, 15, 0, 20, 0, tzinfo=UTC),
    )
    assert retry_res.status is DailyLevelupPassStatus.RETRY_TRANSIENT_FAILURE
    assert retry_res.error is rate_limit_err
    post_mock.assert_not_awaited()

    # 2. Final attempt inside grace window (00:55 UTC) with 0 snapshots skips posting so tomorrow recovers cleanly.
    failed_final_res = await run_daily_levelup_pass(
        bot=bot,
        curr_time=datetime(2026, 12, 15, 0, 55, 0, tzinfo=UTC),
    )
    assert failed_final_res.status is DailyLevelupPassStatus.FAILED_ERROR
    post_mock.assert_not_awaited()

    # 3. Final attempt at 00:55 UTC with partial snapshots delivers resolved guilds cleanly.
    partial_snap = _make_history(name="Hero", utc_day=today, level=55)
    monkeypatch.setattr(
        scheduler,
        "capture_daily_character_history",
        AsyncMock(
            return_value=DailyHistoryCaptureResult(
                utc_day=today,
                recorded_at=datetime(2026, 12, 15, 0, 55, 0, tzinfo=UTC),
                total_characters=2,
                persisted_count=1,
                failed_names=("AltChar",),
            )
        ),
    )
    monkeypatch.setattr(
        scheduler,
        "get_classicrank_daily_history_for_day",
        AsyncMock(return_value={"hero": partial_snap}),
    )
    partial_final_res = await run_daily_levelup_pass(
        bot=bot,
        curr_time=datetime(2026, 12, 15, 0, 55, 0, tzinfo=UTC),
    )
    assert partial_final_res.status is DailyLevelupPassStatus.COMPLETED
    post_mock.assert_awaited_once()

    # 4. Non-transient AUTH_FAILED aborts immediately without requesting retries.
    post_mock.reset_mock()
    monkeypatch.setattr(scheduler, "get_classicrank_daily_history_for_day", AsyncMock(return_value={}))
    auth_err = ClassicRankError.auth_failed(status_code=401, reason="invalid_api_key")
    monkeypatch.setattr(
        scheduler,
        "capture_daily_character_history",
        AsyncMock(
            return_value=DailyHistoryCaptureResult(
                utc_day=today,
                recorded_at=datetime(2026, 12, 15, 0, 5, 0, tzinfo=UTC),
                total_characters=1,
                persisted_count=0,
                failed_names=("Hero",),
                error=auth_err,
            )
        ),
    )
    auth_res = await run_daily_levelup_pass(
        bot=bot,
        curr_time=datetime(2026, 12, 15, 0, 5, 0, tzinfo=UTC),
    )
    assert auth_res.status is DailyLevelupPassStatus.FAILED_ERROR
    post_mock.assert_not_awaited()


async def test_run_daily_levelup_loop_retries_transient_outage_then_sleeps_until_next_utc_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot = _make_bot()
    guild_1 = MagicMock(spec=discord.Guild, id=111)
    bot.get_guild.side_effect = {111: guild_1}.get

    cfg_1 = _make_config(server_id=111)
    chars = [_make_user_character(char_id=1, user_id=10, name="Hero")]
    today = date(2026, 12, 15)
    today_snap = _make_history(name="Hero", utc_day=today, level=55)

    timestamps = iter(
        [
            # Iteration 1: wake at 00:10 UTC -> transient ClassicRank outage -> sleep 600s.
            datetime(2026, 12, 15, 0, 10, 0, tzinfo=UTC),
            datetime(2026, 12, 15, 0, 10, 5, tzinfo=UTC),
            # Iteration 2: retry at 00:20 UTC -> capture succeeds & posts -> sleep until tomorrow 00:00:01 UTC.
            datetime(2026, 12, 15, 0, 20, 0, tzinfo=UTC),
            datetime(2026, 12, 15, 0, 20, 5, tzinfo=UTC),
            # Iteration 3: simulated wake outside grace window at 02:00 UTC -> skip cleanly.
            datetime(2026, 12, 16, 2, 0, 0, tzinfo=UTC),
            datetime(2026, 12, 16, 2, 0, 0, tzinfo=UTC),
        ]
    )

    sleep_delays: list[float] = []

    async def _fake_sleep(delay: float) -> None:
        sleep_delays.append(delay)
        if len(sleep_delays) == 3:
            raise asyncio.CancelledError

    capture_calls = 0

    async def _fake_capture(*, curr_time, utc_day, world, client):
        nonlocal capture_calls
        capture_calls += 1
        if capture_calls == 1:
            return DailyHistoryCaptureResult(
                utc_day=utc_day,
                recorded_at=curr_time,
                total_characters=1,
                persisted_count=0,
                failed_names=("Hero",),
                error=ClassicRankError.upstream_unavailable(status_code=503),
            )
        return DailyHistoryCaptureResult(
            utc_day=utc_day,
            recorded_at=curr_time,
            total_characters=1,
            persisted_count=1,
        )

    history_calls = 0

    async def _fake_today_history(*, normalized_names, utc_day, world):
        nonlocal history_calls
        history_calls += 1
        # Passes 1 and 2 start with no today snapshot; after capture succeeds on attempt 2, DB holds today_snap.
        return {"hero": today_snap} if history_calls >= 3 else {}

    post_mock = AsyncMock(
        return_value=DailyLevelupPostResult(
            server_id=111,
            utc_day=today,
            status=DailyLevelupPostStatus.POSTED,
            levelup_count=1,
            page_count=1,
            messages_sent=1,
            recorded=True,
        )
    )

    monkeypatch.setattr(scheduler, "is_client_initialized", lambda: True)
    monkeypatch.setattr(scheduler, "get_active_daily_levelup_configs", AsyncMock(return_value=[cfg_1]))
    monkeypatch.setattr(scheduler, "get_daily_levelup_post_server_ids", AsyncMock(return_value=set()))
    monkeypatch.setattr(scheduler, "get_all_user_characters", AsyncMock(return_value=chars))
    monkeypatch.setattr(scheduler, "get_classicrank_daily_history_for_day", _fake_today_history)
    monkeypatch.setattr(scheduler, "get_latest_prior_classicrank_history", AsyncMock(return_value={}))
    monkeypatch.setattr(scheduler, "capture_daily_character_history", _fake_capture)
    monkeypatch.setattr(scheduler, "post_guild_daily_levelups", post_mock)

    with pytest.raises(asyncio.CancelledError):
        await run_daily_levelup_loop(
            bot=bot,
            now_fn=lambda: next(timestamps),
            sleep_fn=_fake_sleep,
        )

    assert capture_calls == 2
    post_mock.assert_awaited_once()
    assert sleep_delays == [600.0, 85196.0, 79201.0]
    assert bot.wait_until_ready.await_count == 3
