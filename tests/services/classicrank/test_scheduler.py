import asyncio
from datetime import UTC, date, datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from data.classicrank.models import ClassicRankDailyHistoryRecord
from data.daily_levelup.models import ServerDailyLevelupConfig, ServerDailyLevelupRole
from data.user_characters.models import UserCharacter
from domain.classicrank.errors import ClassicRankError
from domain.daily_levelup.models import (
    DailyHistoryCaptureResult,
    DailyLevelupPassStatus,
    DailyLevelupPostStatus,
    UnrecordedDailyLevelupPost,
)
from services.classicrank import scheduler
from services.classicrank.daily_levelup_types import DailyLevelupPostResult
from services.classicrank.scheduler import (
    DAILY_LEVELUP_GRACE_WINDOW,
    DAILY_LEVELUP_RETRY_BACKOFF_SECONDS,
    compute_daily_levelup_sleep_seconds,
    is_within_daily_levelup_grace_window,
    run_daily_levelup_loop,
    run_daily_levelup_pass,
)


def _make_config(
    *,
    server_id: int,
    channel_id: int = 222,
    role_ids: tuple[int, ...] = (333,),
    show_streaks: bool = True,
) -> ServerDailyLevelupConfig:
    now = datetime(2026, 12, 15, 0, 0, 0, tzinfo=UTC)
    return ServerDailyLevelupConfig(
        server_id=server_id,
        channel_id=channel_id,
        message=None,
        show_streaks=show_streaks,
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
    older_snap = _make_history(name="Hero", utc_day=date(2026, 12, 13), level=53)
    history_reads = 0

    async def _get_today_history(*, normalized_names, utc_day, world):
        nonlocal history_reads
        history_reads += 1
        assert normalized_names == ["hero"]
        assert utc_day == today
        # Empty on initial check before capture, then populated after capture persists today's snapshot.
        return {} if history_reads == 1 else {"hero": today_snap}

    prior_mock = AsyncMock(return_value={"hero": prior_snap})
    streak_mock = AsyncMock(return_value={"hero": [older_snap]})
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
        assert kwargs["streak_history"] == {"hero": [older_snap]}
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

    monkeypatch.setattr(scheduler, "is_client_initialized", lambda: True)
    monkeypatch.setattr(
        scheduler, "get_active_daily_levelup_configs", AsyncMock(return_value=[cfg_1, cfg_2, cfg_missing_guild])
    )
    monkeypatch.setattr(scheduler, "get_daily_levelup_post_server_ids", AsyncMock(return_value=set()))
    monkeypatch.setattr(scheduler, "get_all_user_characters", AsyncMock(return_value=chars))
    monkeypatch.setattr(scheduler, "get_classicrank_daily_history_for_day", _get_today_history)
    monkeypatch.setattr(scheduler, "get_latest_prior_classicrank_history", prior_mock)
    monkeypatch.setattr(scheduler, "fetch_daily_levelup_streak_history", streak_mock)
    monkeypatch.setattr(scheduler, "capture_daily_character_history", capture_mock)
    monkeypatch.setattr(scheduler, "post_guild_daily_levelups", post_mock)

    res = await run_daily_levelup_pass(bot=bot, curr_time=now_0025)

    assert res.status is DailyLevelupPassStatus.COMPLETED
    assert res.started_at == now_0025
    assert res.capture_result is not None and res.capture_result.persisted_count == 1
    assert [r.status for r in res.post_results] == [
        DailyLevelupPostStatus.SKIPPED_MISSING_PERMISSIONS,
        DailyLevelupPostStatus.POSTED,
    ]
    assert res.missing_guild_ids == (333,)
    assert res.unavailable_guild_ids == ()
    assert res.skipped_guild_ids == (333,)
    capture_mock.assert_awaited_once_with(
        curr_time=now_0025,
        utc_day=today,
        world="windia",
        client=None,
        character_names=["Hero"],
    )
    # Prior history and streak history are queried once cleanly and shared across both available guilds.
    prior_mock.assert_awaited_once_with(normalized_names=["hero"], before_day=today, world="windia")
    streak_mock.assert_awaited_once_with(normalized_names=["hero"], utc_day=today, world="windia")
    assert post_mock.await_count == 2

    # Unhandled exception raised from delivering to guild 111 is isolated and still delivers guild 222.
    # Because guild 111 failed with FAILED_ERROR and messages_sent=0 inside the grace window, pass requests retry.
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
    isolated_res = await run_daily_levelup_pass(bot=bot, curr_time=now_0025, last_completed_capture_day=today)
    assert isolated_res.status is DailyLevelupPassStatus.RETRY_TRANSIENT_FAILURE
    assert [r.status for r in isolated_res.post_results] == [
        DailyLevelupPostStatus.FAILED_ERROR,
        DailyLevelupPostStatus.POSTED,
    ]
    assert capture_mock.await_count == 1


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
            # Iteration 1: wake at 00:10:00 UTC -> transient outage finishes at 00:10:05 -> sleep 600s.
            datetime(2026, 12, 15, 0, 10, 0, tzinfo=UTC),
            datetime(2026, 12, 15, 0, 10, 5, tzinfo=UTC),
            # Iteration 2: retry at 00:20:00 UTC -> capture succeeds & posts at 00:20:05 -> sleep to 00:00:01 UTC.
            datetime(2026, 12, 15, 0, 20, 0, tzinfo=UTC),
            datetime(2026, 12, 15, 0, 20, 5, tzinfo=UTC),
            # Iteration 3: simulated wake outside grace window at 02:00:00 UTC -> early skip returns immediately.
            datetime(2026, 12, 16, 2, 0, 0, tzinfo=UTC),
        ]
    )

    sleep_delays: list[float] = []

    async def _fake_sleep(delay: float) -> None:
        sleep_delays.append(delay)
        if len(sleep_delays) == 3:
            raise asyncio.CancelledError

    capture_calls = 0

    async def _fake_capture(*, curr_time, utc_day, world, client, character_names=None):
        nonlocal capture_calls
        capture_calls += 1
        assert character_names == ["Hero"]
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

    async def _fake_today_history(*, normalized_names, utc_day, world):
        # Passes 1 and 2 start with no today snapshot; after capture succeeds on attempt 2, DB holds today_snap.
        return {"hero": today_snap} if capture_calls >= 2 else {}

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


async def test_run_daily_levelup_pass_captures_only_missing_names_and_syncs_boundary_clock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    today = date(2026, 12, 15)
    guild_1 = MagicMock(spec=discord.Guild, id=111)
    bot = _make_bot(guilds={111: guild_1})
    cfg_1 = _make_config(server_id=111)

    chars = [
        _make_user_character(char_id=1, user_id=10, name="AlreadySnap"),
        _make_user_character(char_id=2, user_id=11, name="MissingSnap"),
    ]
    snap_1 = _make_history(name="AlreadySnap", utc_day=today, level=55)
    snap_2 = _make_history(name="MissingSnap", utc_day=today, level=60)

    captured_name_batches: list[list[str]] = []

    async def _capture_partial(*, curr_time, utc_day, world, client, character_names=None):
        captured_name_batches.append(list(character_names or ()))
        return DailyHistoryCaptureResult(
            utc_day=utc_day,
            recorded_at=curr_time,
            total_characters=len(captured_name_batches[-1]),
            persisted_count=0,
            failed_names=("MissingSnap",),
            error=ClassicRankError.rate_limited(retry_after_seconds=30.0),
        )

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
    monkeypatch.setattr(
        scheduler, "get_classicrank_daily_history_for_day", AsyncMock(return_value={"alreadysnap": snap_1})
    )
    monkeypatch.setattr(scheduler, "get_latest_prior_classicrank_history", AsyncMock(return_value={}))
    monkeypatch.setattr(scheduler, "capture_daily_character_history", _capture_partial)
    monkeypatch.setattr(scheduler, "post_guild_daily_levelups", post_mock)

    # Pass starts at 00:49:55 UTC, but capture finishes at 00:50:05 UTC:
    # 00:50:05 + 10m = 01:00:05 >= 01:00:00, so it must deliver partial snapshots now instead of deferring.
    boundary_times = iter(
        [
            datetime(2026, 12, 15, 0, 50, 5, tzinfo=UTC),
            datetime(2026, 12, 15, 0, 50, 6, tzinfo=UTC),
        ]
    )
    boundary_res = await run_daily_levelup_pass(
        bot=bot,
        curr_time=datetime(2026, 12, 15, 0, 49, 55, tzinfo=UTC),
        now_fn=lambda: next(boundary_times),
    )

    assert captured_name_batches == [["MissingSnap"]]
    assert boundary_res.status is DailyLevelupPassStatus.COMPLETED
    assert boundary_res.finished_at == datetime(2026, 12, 15, 0, 50, 6, tzinfo=UTC)
    post_mock.assert_awaited_once()

    # Verify non-transient post failures do not trigger grace-window retries.
    for non_retry_result in (
        DailyLevelupPostResult(
            server_id=111,
            utc_day=today,
            status=DailyLevelupPostStatus.FAILED_SEND,
            messages_sent=0,
            error=discord.Forbidden(MagicMock(status=403), "Missing Access"),
        ),
        DailyLevelupPostResult(
            server_id=111,
            utc_day=today,
            status=DailyLevelupPostStatus.FAILED_SEND,
            messages_sent=0,
            error=discord.HTTPException(MagicMock(status=400), "Bad Request"),
        ),
        DailyLevelupPostResult(
            server_id=111,
            utc_day=today,
            status=DailyLevelupPostStatus.FAILED_SEND,
            messages_sent=1,
            error=discord.HTTPException(MagicMock(status=503), "Service Unavailable"),
        ),
        DailyLevelupPostResult(
            server_id=111,
            utc_day=today,
            status=DailyLevelupPostStatus.SKIPPED_MISSING_PERMISSIONS,
            missing_permissions=("embed_links",),
        ),
    ):
        monkeypatch.setattr(
            scheduler,
            "get_classicrank_daily_history_for_day",
            AsyncMock(return_value={"alreadysnap": snap_1, "missingsnap": snap_2}),
        )
        monkeypatch.setattr(scheduler, "post_guild_daily_levelups", AsyncMock(return_value=non_retry_result))
        res = await run_daily_levelup_pass(
            bot=bot,
            curr_time=datetime(2026, 12, 15, 0, 15, 0, tzinfo=UTC),
        )
        assert res.status is DailyLevelupPassStatus.COMPLETED


async def test_run_daily_levelup_loop_retries_transient_delivery_and_readiness_skips(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    today = date(2026, 12, 15)
    guild_1 = MagicMock(spec=discord.Guild, id=111)
    bot = _make_bot(guilds={111: guild_1})
    cfg_1 = _make_config(server_id=111)
    chars = [_make_user_character(char_id=1, user_id=10, name="Hero")]
    today_snap = _make_history(name="Hero", utc_day=today, level=55)

    # 1. Transient 503 delivery failure retries in 600s without re-capturing ClassicRank.
    timestamps = iter(
        [
            datetime(2026, 12, 15, 0, 10, 0, tzinfo=UTC),
            datetime(2026, 12, 15, 0, 10, 2, tzinfo=UTC),
            datetime(2026, 12, 15, 0, 20, 2, tzinfo=UTC),
            datetime(2026, 12, 15, 0, 20, 4, tzinfo=UTC),
        ]
    )
    sleep_delays: list[float] = []

    async def _fake_sleep(delay: float) -> None:
        sleep_delays.append(delay)
        if len(sleep_delays) == 2:
            raise asyncio.CancelledError

    capture_mock = AsyncMock(
        return_value=DailyHistoryCaptureResult(
            utc_day=today,
            recorded_at=datetime(2026, 12, 15, 0, 10, 0, tzinfo=UTC),
            total_characters=1,
            persisted_count=1,
        )
    )
    posted_ids: set[int] = set()
    post_calls = 0

    async def _fake_post(*, guild, **kwargs):
        nonlocal post_calls
        post_calls += 1
        if post_calls == 1:
            return DailyLevelupPostResult(
                server_id=guild.id,
                utc_day=today,
                status=DailyLevelupPostStatus.FAILED_SEND,
                messages_sent=0,
                error=discord.HTTPException(MagicMock(status=503), "Discord 503"),
            )
        posted_ids.add(guild.id)
        return DailyLevelupPostResult(
            server_id=guild.id,
            utc_day=today,
            status=DailyLevelupPostStatus.POSTED,
            levelup_count=1,
            page_count=1,
            messages_sent=1,
            recorded=True,
        )

    monkeypatch.setattr(scheduler, "is_client_initialized", lambda: True)
    monkeypatch.setattr(scheduler, "get_active_daily_levelup_configs", AsyncMock(return_value=[cfg_1]))
    monkeypatch.setattr(
        scheduler, "get_daily_levelup_post_server_ids", AsyncMock(side_effect=lambda **_k: set(posted_ids))
    )
    monkeypatch.setattr(scheduler, "get_all_user_characters", AsyncMock(return_value=chars))
    monkeypatch.setattr(
        scheduler,
        "get_classicrank_daily_history_for_day",
        AsyncMock(side_effect=[{}, {"hero": today_snap}, {"hero": today_snap}]),
    )
    monkeypatch.setattr(scheduler, "get_latest_prior_classicrank_history", AsyncMock(return_value={}))
    monkeypatch.setattr(scheduler, "capture_daily_character_history", capture_mock)
    monkeypatch.setattr(scheduler, "post_guild_daily_levelups", _fake_post)

    with pytest.raises(asyncio.CancelledError):
        await run_daily_levelup_loop(
            bot=bot,
            now_fn=lambda: next(timestamps),
            sleep_fn=_fake_sleep,
        )

    assert capture_mock.await_count == 1
    assert post_calls == 2
    assert sleep_delays == [600.0, 85197.0]

    # 2. Readiness skips (DB uninitialized or bot not ready) retry inside grace window.
    monkeypatch.setattr(scheduler, "is_client_initialized", lambda: False)
    readiness_delays: list[float] = []

    async def _readiness_sleep(delay: float) -> None:
        readiness_delays.append(delay)
        if len(readiness_delays) == 2:
            raise asyncio.CancelledError

    readiness_times = iter(
        [
            datetime(2026, 12, 15, 0, 5, 0, tzinfo=UTC),
            datetime(2026, 12, 15, 0, 15, 0, tzinfo=UTC),
        ]
    )
    with pytest.raises(asyncio.CancelledError):
        await run_daily_levelup_loop(
            bot=_make_bot(is_ready=False),
            connect_db=True,
            now_fn=lambda: next(readiness_times),
            sleep_fn=_readiness_sleep,
        )
    assert readiness_delays == [600.0, 600.0]


async def test_run_daily_levelup_pass_retries_guild_outage_and_transient_channel_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    today = date(2026, 12, 15)
    now_0015 = datetime(2026, 12, 15, 0, 15, 0, tzinfo=UTC)

    outage_guild = MagicMock(spec=discord.Guild, id=111)
    outage_guild.unavailable = True
    bot = _make_bot(guilds={111: outage_guild})
    cfg_outage = _make_config(server_id=111)
    cfg_missing = _make_config(server_id=999)
    chars = [_make_user_character(char_id=1, user_id=10, name="Hero")]
    today_snap = _make_history(name="Hero", utc_day=today, level=55)
    post_mock = AsyncMock()

    monkeypatch.setattr(scheduler, "is_client_initialized", lambda: True)
    monkeypatch.setattr(scheduler, "get_daily_levelup_post_server_ids", AsyncMock(return_value=set()))
    monkeypatch.setattr(scheduler, "get_all_user_characters", AsyncMock(return_value=chars))
    monkeypatch.setattr(
        scheduler, "get_classicrank_daily_history_for_day", AsyncMock(return_value={"hero": today_snap})
    )
    monkeypatch.setattr(scheduler, "get_latest_prior_classicrank_history", AsyncMock(return_value={}))
    monkeypatch.setattr(scheduler, "post_guild_daily_levelups", post_mock)

    # 1. Guild marked unavailable by Discord skips post_guild_daily_levelups and requests grace-window retry.
    monkeypatch.setattr(
        scheduler,
        "get_active_daily_levelup_configs",
        AsyncMock(return_value=[cfg_outage, cfg_missing]),
    )
    outage_res = await run_daily_levelup_pass(bot=bot, curr_time=now_0015)
    assert outage_res.status is DailyLevelupPassStatus.RETRY_TRANSIENT_FAILURE
    assert outage_res.missing_guild_ids == (999,)
    assert outage_res.unavailable_guild_ids == (111,)
    assert outage_res.skipped_guild_ids == (999, 111)
    post_mock.assert_not_awaited()

    # 2. Only guild is None (bot not in guild) completes without retrying forever.
    monkeypatch.setattr(scheduler, "get_active_daily_levelup_configs", AsyncMock(return_value=[cfg_missing]))
    missing_only_res = await run_daily_levelup_pass(bot=bot, curr_time=now_0015)
    assert missing_only_res.status is DailyLevelupPassStatus.COMPLETED
    assert missing_only_res.missing_guild_ids == (999,)
    assert missing_only_res.unavailable_guild_ids == ()
    assert missing_only_res.skipped_guild_ids == (999,)

    # 3. Transient fetch_channel 503 (FAILED_ERROR, messages_sent=0) triggers grace-window retry.
    healthy_guild = MagicMock(spec=discord.Guild, id=222)
    healthy_guild.unavailable = False
    bot_healthy = _make_bot(guilds={222: healthy_guild})
    cfg_healthy = _make_config(server_id=222)
    monkeypatch.setattr(scheduler, "get_active_daily_levelup_configs", AsyncMock(return_value=[cfg_healthy]))
    monkeypatch.setattr(
        scheduler,
        "post_guild_daily_levelups",
        AsyncMock(
            return_value=DailyLevelupPostResult(
                server_id=222,
                utc_day=today,
                status=DailyLevelupPostStatus.FAILED_ERROR,
                levelup_count=1,
                page_count=1,
                messages_sent=0,
                error=discord.HTTPException(MagicMock(status=503), "Channel Fetch 503"),
            )
        ),
    )
    channel_err_res = await run_daily_levelup_pass(bot=bot_healthy, curr_time=now_0015)
    assert channel_err_res.status is DailyLevelupPassStatus.RETRY_TRANSIENT_FAILURE


async def test_run_daily_levelup_loop_reconciles_sent_but_unrecorded_posts_without_resending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    today = date(2026, 12, 15)
    guild_1 = MagicMock(spec=discord.Guild, id=111)
    guild_1.unavailable = False
    bot = _make_bot(guilds={111: guild_1})
    cfg_1 = _make_config(server_id=111)
    chars = [_make_user_character(char_id=1, user_id=10, name="Hero")]
    today_snap = _make_history(name="Hero", utc_day=today, level=55)

    posted_ids: set[int] = set()
    reconcile_calls = 0

    async def _fake_create_post(*, server_id: int, utc_day: date, levelup_count: int, posted_at: datetime):
        nonlocal reconcile_calls
        reconcile_calls += 1
        # Fail reconciliation on pass 2, then succeed on pass 3.
        if reconcile_calls == 1:
            raise RuntimeError("db still down")
        posted_ids.add(server_id)
        return MagicMock(server_id=server_id, utc_day=utc_day, levelup_count=levelup_count, posted_at=posted_at)

    # Pass 1 sends all pages to Discord (messages_sent=1, page_count=1) but fails recording to DB.
    post_mock = AsyncMock(
        return_value=DailyLevelupPostResult(
            server_id=111,
            utc_day=today,
            status=DailyLevelupPostStatus.FAILED_ERROR,
            levelup_count=1,
            page_count=1,
            messages_sent=1,
            recorded=False,
            error=RuntimeError("db write failed"),
        )
    )

    monkeypatch.setattr(scheduler, "is_client_initialized", lambda: True)
    monkeypatch.setattr(scheduler, "get_active_daily_levelup_configs", AsyncMock(return_value=[cfg_1]))
    monkeypatch.setattr(
        scheduler, "get_daily_levelup_post_server_ids", AsyncMock(side_effect=lambda **_k: set(posted_ids))
    )
    monkeypatch.setattr(scheduler, "get_all_user_characters", AsyncMock(return_value=chars))
    monkeypatch.setattr(
        scheduler, "get_classicrank_daily_history_for_day", AsyncMock(return_value={"hero": today_snap})
    )
    monkeypatch.setattr(scheduler, "get_latest_prior_classicrank_history", AsyncMock(return_value={}))
    monkeypatch.setattr(scheduler, "post_guild_daily_levelups", post_mock)
    monkeypatch.setattr(scheduler, "create_daily_levelup_post", _fake_create_post)

    timestamps = iter(
        [
            # Pass 1: sends to Discord, DB write fails -> retry in 600s.
            datetime(2026, 12, 15, 0, 10, 0, tzinfo=UTC),
            datetime(2026, 12, 15, 0, 10, 2, tzinfo=UTC),
            # Pass 2: reconcile fails -> keeps server out of pending_configs, retries again in 600s.
            datetime(2026, 12, 15, 0, 20, 2, tzinfo=UTC),
            datetime(2026, 12, 15, 0, 20, 3, tzinfo=UTC),
            # Pass 3: reconcile succeeds -> posted_ids now has 111, completes and sleeps until next UTC day.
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
        await run_daily_levelup_loop(
            bot=bot,
            now_fn=lambda: next(timestamps),
            sleep_fn=_fake_sleep,
        )

    assert post_mock.await_count == 1
    assert reconcile_calls == 2
    assert posted_ids == {111}
    assert sleep_delays == [600.0, 600.0, 84597.0]

    # Direct pass verification: unrecorded entry is preserved on readiness skip and cleared on success.
    pending_entry = UnrecordedDailyLevelupPost(
        server_id=111,
        utc_day=today,
        levelup_count=1,
        posted_at=datetime(2026, 12, 15, 0, 10, 0, tzinfo=UTC),
    )
    skip_res = await run_daily_levelup_pass(
        bot=_make_bot(is_ready=False),
        curr_time=datetime(2026, 12, 15, 0, 15, 0, tzinfo=UTC),
        unrecorded_sent_posts=(pending_entry,),
    )
    assert skip_res.status is DailyLevelupPassStatus.SKIPPED_BOT_NOT_READY
    assert skip_res.unrecorded_sent_posts == (pending_entry,)


async def test_run_daily_levelup_reconciles_prior_day_unrecorded_posts_across_utc_midnight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    day_1 = date(2026, 12, 15)
    day_2 = date(2026, 12, 16)
    guild_1 = MagicMock(spec=discord.Guild, id=111)
    guild_1.unavailable = False
    bot = _make_bot(guilds={111: guild_1})
    cfg_1 = _make_config(server_id=111)
    chars = [_make_user_character(char_id=1, user_id=10, name="Hero")]
    snap_1 = _make_history(name="Hero", utc_day=day_1, level=55)
    snap_2 = _make_history(name="Hero", utc_day=day_2, level=56)

    recorded_rows: list[tuple[int, date, int]] = []
    posted_days: dict[date, set[int]] = {day_1: set(), day_2: set()}

    async def _fake_create_post(*, server_id: int, utc_day: date, levelup_count: int, posted_at: datetime):
        recorded_rows.append((server_id, utc_day, levelup_count))
        posted_days.setdefault(utc_day, set()).add(server_id)
        return MagicMock(server_id=server_id, utc_day=utc_day, levelup_count=levelup_count, posted_at=posted_at)

    async def _fake_post_guild(*, utc_day: date, **_kwargs):
        if utc_day == day_1:
            return DailyLevelupPostResult(
                server_id=111,
                utc_day=day_1,
                status=DailyLevelupPostStatus.FAILED_ERROR,
                levelup_count=1,
                page_count=1,
                messages_sent=1,
                recorded=False,
                error=RuntimeError("db write failed"),
            )
        posted_days.setdefault(utc_day, set()).add(111)
        return DailyLevelupPostResult(
            server_id=111,
            utc_day=utc_day,
            status=DailyLevelupPostStatus.POSTED,
            levelup_count=1,
            page_count=1,
            messages_sent=1,
            recorded=True,
        )

    post_mock = AsyncMock(side_effect=_fake_post_guild)

    monkeypatch.setattr(scheduler, "is_client_initialized", lambda: True)
    monkeypatch.setattr(scheduler, "get_active_daily_levelup_configs", AsyncMock(return_value=[cfg_1]))
    monkeypatch.setattr(
        scheduler,
        "get_daily_levelup_post_server_ids",
        AsyncMock(side_effect=lambda *, utc_day: set(posted_days.get(utc_day, set()))),
    )
    monkeypatch.setattr(scheduler, "get_all_user_characters", AsyncMock(return_value=chars))
    monkeypatch.setattr(
        scheduler,
        "get_classicrank_daily_history_for_day",
        AsyncMock(side_effect=lambda *, utc_day, **_k: {"hero": snap_1 if utc_day == day_1 else snap_2}),
    )
    monkeypatch.setattr(scheduler, "get_latest_prior_classicrank_history", AsyncMock(return_value={}))
    monkeypatch.setattr(scheduler, "post_guild_daily_levelups", post_mock)
    monkeypatch.setattr(scheduler, "create_daily_levelup_post", _fake_create_post)

    # Pass 1 runs near the end of Day 1's grace window (no retry fits), then wakes at Day 2 00:00 UTC.
    timestamps = iter(
        [
            datetime(2026, 12, 15, 0, 55, 0, tzinfo=UTC),
            datetime(2026, 12, 15, 0, 55, 2, tzinfo=UTC),
            datetime(2026, 12, 16, 0, 0, 0, tzinfo=UTC),
            datetime(2026, 12, 16, 0, 0, 2, tzinfo=UTC),
        ]
    )
    sleep_delays: list[float] = []

    async def _fake_sleep(delay: float) -> None:
        sleep_delays.append(delay)
        if len(sleep_delays) == 2:
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await run_daily_levelup_loop(
            bot=bot,
            now_fn=lambda: next(timestamps),
            sleep_fn=_fake_sleep,
        )

    assert recorded_rows == [(111, day_1, 1)]
    assert [call.kwargs["utc_day"] for call in post_mock.await_args_list] == [day_1, day_2]
    assert posted_days[day_1] == {111}
    assert posted_days[day_2] == {111}

    # Direct pass: Day 1 reconcile still fails on Day 2, Day 2 still posts and keeps both (server_id, utc_day) entries.
    day_1_entry = UnrecordedDailyLevelupPost(
        server_id=111,
        utc_day=day_1,
        levelup_count=1,
        posted_at=datetime(2026, 12, 15, 0, 55, 0, tzinfo=UTC),
    )
    posted_days[day_2] = set()
    monkeypatch.setattr(scheduler, "create_daily_levelup_post", AsyncMock(side_effect=RuntimeError("db still down")))
    monkeypatch.setattr(
        scheduler,
        "post_guild_daily_levelups",
        AsyncMock(
            return_value=DailyLevelupPostResult(
                server_id=111,
                utc_day=day_2,
                status=DailyLevelupPostStatus.FAILED_ERROR,
                levelup_count=2,
                page_count=1,
                messages_sent=1,
                recorded=False,
                error=RuntimeError("db write failed day 2"),
            )
        ),
    )

    day_2_res = await run_daily_levelup_pass(
        bot=bot,
        curr_time=datetime(2026, 12, 16, 0, 10, 0, tzinfo=UTC),
        unrecorded_sent_posts=(day_1_entry,),
    )
    assert day_2_res.status is DailyLevelupPassStatus.RETRY_TRANSIENT_FAILURE
    assert [(item.server_id, item.utc_day, item.levelup_count) for item in day_2_res.unrecorded_sent_posts] == [
        (111, day_1, 1),
        (111, day_2, 2),
    ]

    # Outside grace window skips still preserve pending unrecorded entries for the next day.
    outside_res = await run_daily_levelup_pass(
        bot=bot,
        curr_time=datetime(2026, 12, 16, 1, 5, 0, tzinfo=UTC),
        unrecorded_sent_posts=(day_1_entry,),
    )
    assert outside_res.status is DailyLevelupPassStatus.SKIPPED_OUTSIDE_GRACE_WINDOW
    assert outside_res.unrecorded_sent_posts == (day_1_entry,)


async def test_run_daily_levelup_pass_refreshes_today_history_when_capture_persisted_zero_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    today = date(2026, 12, 15)
    guild_1 = MagicMock(spec=discord.Guild, id=111)
    guild_1.unavailable = False
    bot = _make_bot(guilds={111: guild_1})
    cfg_1 = _make_config(server_id=111)
    chars = [_make_user_character(char_id=1, user_id=10, name="Hero")]
    today_snap = _make_history(name="Hero", utc_day=today, level=55)
    prior_snap = _make_history(name="Hero", utc_day=date(2026, 12, 14), level=50)

    # Simulate another process/registration inserting today's row while capture is in flight,
    # leaving persisted_count=0 under ON CONFLICT DO NOTHING.
    history_responses = iter([{}, {"hero": today_snap}])
    prior_mock = AsyncMock(return_value={"hero": prior_snap})
    capture_mock = AsyncMock(
        return_value=DailyHistoryCaptureResult(
            utc_day=today,
            recorded_at=datetime(2026, 12, 15, 0, 5, 0, tzinfo=UTC),
            total_characters=1,
            persisted_count=0,
        )
    )
    captured_post_history: list[dict[str, object]] = []

    async def _post_guild(**kwargs):
        captured_post_history.append(dict(kwargs["today_history"]))
        return DailyLevelupPostResult(
            server_id=111,
            utc_day=today,
            status=DailyLevelupPostStatus.POSTED,
            levelup_count=1,
            page_count=1,
            messages_sent=1,
            recorded=True,
        )

    post_mock = AsyncMock(side_effect=_post_guild)

    monkeypatch.setattr(scheduler, "is_client_initialized", lambda: True)
    monkeypatch.setattr(scheduler, "get_active_daily_levelup_configs", AsyncMock(return_value=[cfg_1]))
    monkeypatch.setattr(scheduler, "get_daily_levelup_post_server_ids", AsyncMock(return_value=set()))
    monkeypatch.setattr(scheduler, "get_all_user_characters", AsyncMock(return_value=chars))
    monkeypatch.setattr(
        scheduler,
        "get_classicrank_daily_history_for_day",
        AsyncMock(side_effect=lambda **_k: next(history_responses)),
    )
    monkeypatch.setattr(scheduler, "get_latest_prior_classicrank_history", prior_mock)
    monkeypatch.setattr(scheduler, "fetch_daily_levelup_streak_history", AsyncMock(return_value={}))
    monkeypatch.setattr(scheduler, "capture_daily_character_history", capture_mock)
    monkeypatch.setattr(scheduler, "post_guild_daily_levelups", post_mock)

    res = await run_daily_levelup_pass(
        bot=bot,
        curr_time=datetime(2026, 12, 15, 0, 5, 0, tzinfo=UTC),
    )

    assert res.status is DailyLevelupPassStatus.COMPLETED
    assert captured_post_history == [{"hero": today_snap}]
    prior_mock.assert_awaited_once_with(normalized_names=["hero"], before_day=today, world="windia")
    post_mock.assert_awaited_once()


async def test_run_daily_levelup_pass_skips_streak_query_when_all_guilds_disable_streaks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    today = date(2026, 12, 15)
    yesterday = date(2026, 12, 14)
    guild_1 = MagicMock(spec=discord.Guild, id=111)
    guild_1.unavailable = False
    bot = _make_bot(guilds={111: guild_1})
    cfg_1 = _make_config(server_id=111, show_streaks=False)
    chars = [_make_user_character(char_id=1, user_id=10, name="Hero")]
    today_snap = _make_history(name="Hero", utc_day=today, level=55)
    prior_snap = _make_history(name="Hero", utc_day=yesterday, level=54)

    streak_mock = AsyncMock()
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
    monkeypatch.setattr(
        scheduler, "get_classicrank_daily_history_for_day", AsyncMock(return_value={"hero": today_snap})
    )
    monkeypatch.setattr(scheduler, "get_latest_prior_classicrank_history", AsyncMock(return_value={"hero": prior_snap}))
    monkeypatch.setattr(scheduler, "fetch_daily_levelup_streak_history", streak_mock)
    monkeypatch.setattr(scheduler, "post_guild_daily_levelups", post_mock)

    res = await run_daily_levelup_pass(bot=bot, curr_time=datetime(2026, 12, 15, 0, 5, 0, tzinfo=UTC))

    assert res.status is DailyLevelupPassStatus.COMPLETED
    streak_mock.assert_not_awaited()
    assert post_mock.await_args is not None
    assert post_mock.await_args.kwargs["streak_history"] == {}
