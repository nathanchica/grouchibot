import asyncio
import dataclasses
from datetime import UTC, date, datetime
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from data.availability.constants import AvailabilityOverrideMode
from data.availability.types import (
    AvailabilityOverride,
    OverrideAvailabilityWindow,
    ReplaceWeeklyAvailabilityResult,
    UserAvailabilitySnapshot,
    WeeklyAvailabilityWindow,
)
from data.metrics.constants import GLOBAL_METRIC_SERVER_ID, MetricName, MetricUserType
from data.metrics.types import FlushUsageMetricsResult
from data.user_settings.models import UserSettings
from domain.timezone import (
    InvalidTimezoneError,
    TimezoneErrorCode,
    TimezoneErrorContext,
    TimezoneInfo,
    get_timezone_info,
)
from domain.user_settings.errors import UserSettingsError
from domain.user_settings.models import TimezoneClearImpact
from services.availability import actions as availability_actions
from services.availability.types import LocalAvailabilityWindow, PreparedWeeklyAvailability
from services.context import GuildContext
from services.user_settings import actions
from services.user_settings.types import (
    UpdateTimezoneResult,
    UserSettingsSnapshot,
)
from utils.lock import KeyedAsyncLock
from utils.metrics import MetricsCollector, set_metrics_collector


def test_user_settings_error_constructors_and_frozen_dtos() -> None:
    tz_err = UserSettingsError.timezone(
        code=TimezoneErrorCode.AMBIGUOUS,
        raw_value="CST",
        suggestions=("America/Chicago", "Asia/Shanghai"),
    )
    assert tz_err.code is TimezoneErrorCode.AMBIGUOUS
    assert isinstance(tz_err.context, TimezoneErrorContext)
    assert tz_err.context.raw_value == "CST"
    assert tz_err.context.suggestions == ("America/Chicago", "Asia/Shanghai")

    converted = UserSettingsError.from_timezone_error(
        error=InvalidTimezoneError(
            code=TimezoneErrorCode.TOO_LONG,
            raw_value="x" * 64,
            max_length=100,
        )
    )
    assert converted.code is TimezoneErrorCode.TOO_LONG
    assert converted.context.max_length == 100

    settings = UserSettings(user_id=222, timezone="UTC")
    tz_info = get_timezone_info(iana="UTC", curr_time=datetime(2026, 1, 15, 12, 0, tzinfo=UTC))
    snapshot = UserSettingsSnapshot(settings=settings, timezone_info=tz_info)
    result = UpdateTimezoneResult(
        settings=settings,
        previous_timezone=None,
        timezone_info=tz_info,
        changed=True,
    )
    assert dataclasses.is_dataclass(snapshot)
    assert dataclasses.is_dataclass(result)
    with pytest.raises(dataclasses.FrozenInstanceError):
        snapshot.timezone_info = None  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        result.changed = False  # type: ignore[misc]


async def test_load_user_settings_unset_and_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    t0 = datetime(2026, 1, 15, 18, 0, tzinfo=UTC)
    get_mock = AsyncMock(return_value=UserSettings(user_id=222, timezone=None))
    monkeypatch.setattr(actions, "get_user_settings", get_mock)

    unset_snap = await actions.load_user_settings(user=222, curr_time=t0)
    assert unset_snap.settings.user_id == 222
    assert unset_snap.timezone_info is None
    get_mock.assert_awaited_once_with(user_id=222, use_cache=True)

    get_mock.reset_mock()
    get_mock.return_value = UserSettings(user_id=222, timezone="America/Los_Angeles")
    user_obj = MagicMock(spec=discord.User)
    user_obj.id = 222
    set_snap = await actions.load_user_settings(user=user_obj, use_cache=False, curr_time=t0)
    assert set_snap.timezone_info is not None
    assert set_snap.timezone_info.iana == "America/Los_Angeles"
    assert set_snap.timezone_info.abbreviation == "PST"
    get_mock.assert_awaited_once_with(user_id=222, use_cache=False)


async def test_set_user_timezone_resolves_persists_and_records_metrics(monkeypatch: pytest.MonkeyPatch) -> None:
    t0 = datetime(2026, 1, 15, 18, 0, tzinfo=UTC)
    flush_mock = AsyncMock(return_value=FlushUsageMetricsResult(0, 0))
    collector = MetricsCollector(flush_fn=flush_mock, now_fn=lambda: t0)
    set_metrics_collector(collector)

    get_mock = AsyncMock(return_value=UserSettings(user_id=222, timezone=None))
    update_mock = AsyncMock(return_value=UserSettings(user_id=222, timezone="America/Los_Angeles"))
    avail_mock = AsyncMock(return_value=UserAvailabilitySnapshot(user_id=222))
    monkeypatch.setattr(actions, "get_user_settings", get_mock)
    monkeypatch.setattr(actions, "update_user_settings", update_mock)
    monkeypatch.setattr(actions, "get_user_availability", avail_mock)

    ctx = GuildContext(guild_id=111, curr_time=t0)
    user_obj = MagicMock(spec=discord.User)
    user_obj.id = 222
    res_changed = await actions.set_user_timezone(
        user=user_obj,
        raw_timezone="PST",
        ctx=ctx,
    )
    assert res_changed.changed is True
    assert res_changed.previous_timezone is None
    assert res_changed.settings.timezone == "America/Los_Angeles"
    assert res_changed.timezone_info is not None
    assert res_changed.timezone_info.iana == "America/Los_Angeles"
    update_mock.assert_awaited_once_with(user_id=222, curr_time=t0, timezone="America/Los_Angeles")

    # Setting the same timezone sets changed=False and does not emit an update metric
    get_mock.return_value = UserSettings(user_id=222, timezone="America/Los_Angeles")
    res_unchanged = await actions.set_user_timezone(
        user=222,
        raw_timezone="America/Los_Angeles",
        curr_time=t0,
    )
    assert res_unchanged.changed is False
    assert res_unchanged.previous_timezone == "America/Los_Angeles"

    # Without GuildContext, a changed update records against GLOBAL_METRIC_SERVER_ID
    get_mock.return_value = UserSettings(user_id=222, timezone=None)
    update_mock.return_value = UserSettings(user_id=222, timezone="UTC")
    res_global = await actions.set_user_timezone(user=222, raw_timezone="UTC", curr_time=t0)
    assert res_global.changed is True

    await collector.flush_once()
    assert flush_mock.await_args is not None
    counters, _, _ = flush_mock.await_args.args
    counter_map = {(c.server_id, c.metric_key): (c.delta, c.user_type) for c in counters}
    assert counter_map[(111, MetricName.USER_SETTINGS_TIMEZONE_UPDATED)] == (1, MetricUserType.UNKNOWN)
    assert counter_map[(GLOBAL_METRIC_SERVER_ID, MetricName.USER_SETTINGS_TIMEZONE_UPDATED)] == (
        1,
        MetricUserType.REGULAR,
    )


async def test_set_user_timezone_invalid_input_raises_without_db_write(monkeypatch: pytest.MonkeyPatch) -> None:
    update_mock = AsyncMock()
    monkeypatch.setattr(actions, "update_user_settings", update_mock)

    with pytest.raises(UserSettingsError) as exc_info:
        await actions.set_user_timezone(user=222, raw_timezone="CST")

    assert exc_info.value.code is TimezoneErrorCode.AMBIGUOUS
    assert len(exc_info.value.context.suggestions) >= 2
    update_mock.assert_not_awaited()


async def test_clear_user_timezone_handles_unset_and_persists_clear(monkeypatch: pytest.MonkeyPatch) -> None:
    t0 = datetime(2026, 1, 15, 18, 0, tzinfo=UTC)
    flush_mock = AsyncMock(return_value=FlushUsageMetricsResult(0, 0))
    collector = MetricsCollector(flush_fn=flush_mock, now_fn=lambda: t0)
    set_metrics_collector(collector)

    get_mock = AsyncMock(return_value=UserSettings(user_id=222, timezone=None))
    update_mock = AsyncMock(return_value=UserSettings(user_id=222, timezone=None))
    avail_mock = AsyncMock(return_value=UserAvailabilitySnapshot(user_id=222))
    monkeypatch.setattr(actions, "get_user_settings", get_mock)
    monkeypatch.setattr(actions, "update_user_settings", update_mock)
    monkeypatch.setattr(actions, "get_user_availability", avail_mock)

    # Clearing when already unset short-circuits with no DB write
    no_op = await actions.clear_user_timezone(user=222, curr_time=t0)
    assert no_op.changed is False
    assert no_op.previous_timezone is None
    assert no_op.timezone_info is None
    assert no_op.availability_cleared is False
    assert no_op.active_availability_cleared is False
    update_mock.assert_not_awaited()

    # Clearing when previously set persists None and emits USER_SETTINGS_TIMEZONE_CLEARED
    get_mock.return_value = UserSettings(user_id=222, timezone="Asia/Tokyo")
    ctx = GuildContext(guild_id=111, curr_time=t0)
    cleared = await actions.clear_user_timezone(user=222, ctx=ctx)
    assert cleared.changed is True
    assert cleared.previous_timezone == "Asia/Tokyo"
    assert cleared.timezone_info is None
    assert cleared.availability_cleared is False
    assert cleared.active_availability_cleared is False
    update_mock.assert_awaited_once_with(user_id=222, curr_time=t0, timezone=None)

    # Clearing with expired-only overrides deletes persisted rows (availability_cleared=True, active=False)
    expired_ov = AvailabilityOverride(
        date(2026, 1, 14),
        AvailabilityOverrideMode.ADD,
        (OverrideAvailabilityWindow(1080, 1200),),
    )
    avail_mock.return_value = UserAvailabilitySnapshot(user_id=222, overrides=(expired_ov,))
    cleared_expired_only = await actions.clear_user_timezone(user=222, ctx=ctx)
    assert cleared_expired_only.availability_cleared is True
    assert cleared_expired_only.active_availability_cleared is False

    # Clearing with active availability sets both flags True and emits USER_AVAILABILITY_CLEARED
    avail_mock.return_value = UserAvailabilitySnapshot(
        user_id=222,
        weekly_windows=(WeeklyAvailabilityWindow(0, 1080, 1380),),
    )
    cleared_with_avail = await actions.clear_user_timezone(user=222, ctx=ctx)
    assert cleared_with_avail.availability_cleared is True
    assert cleared_with_avail.active_availability_cleared is True

    await collector.flush_once()
    assert flush_mock.await_args is not None
    counters, _, _ = flush_mock.await_args.args
    counter_map = {(c.server_id, c.metric_key): (c.delta, c.user_type) for c in counters}
    assert counter_map[(111, MetricName.USER_SETTINGS_TIMEZONE_CLEARED)] == (3, MetricUserType.UNKNOWN)
    assert counter_map[(111, MetricName.USER_AVAILABILITY_CLEARED)] == (2, MetricUserType.UNKNOWN)


async def test_inspect_timezone_clear_impact_and_set_has_saved_availability(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    t0 = datetime(2026, 12, 10, 18, 0, tzinfo=UTC)  # Dec 10 10:00 AM PST
    expired_ov = AvailabilityOverride(date(2026, 12, 9), AvailabilityOverrideMode.REPLACE, ())
    active_ov = AvailabilityOverride(
        date(2026, 12, 18),
        AvailabilityOverrideMode.ADD,
        (OverrideAvailabilityWindow(780, 900),),
    )
    get_mock = AsyncMock(return_value=UserSettings(user_id=222, timezone="America/Los_Angeles"))
    avail_mock = AsyncMock(
        return_value=UserAvailabilitySnapshot(
            user_id=222,
            weekly_windows=(),
            overrides=(expired_ov, active_ov),
        )
    )
    update_mock = AsyncMock(return_value=UserSettings(user_id=222, timezone="America/New_York"))
    monkeypatch.setattr(actions, "get_user_settings", get_mock)
    monkeypatch.setattr(actions, "get_user_availability", avail_mock)
    monkeypatch.setattr(actions, "update_user_settings", update_mock)

    impact = await actions.inspect_timezone_clear_impact(user=222, curr_time=t0)
    assert isinstance(impact, TimezoneClearImpact)
    assert impact.current_timezone == "America/Los_Angeles"
    assert impact.has_weekly_windows is False
    assert impact.has_active_overrides is True
    assert impact.has_saved_availability is True
    assert impact.has_any_availability_rows is True

    # Expired-only overrides mean has_saved_availability is False while has_any_availability_rows is True
    avail_mock.return_value = UserAvailabilitySnapshot(user_id=222, overrides=(expired_ov,))
    expired_impact = await actions.inspect_timezone_clear_impact(user=222, curr_time=t0)
    assert expired_impact.has_saved_availability is False
    assert expired_impact.has_any_availability_rows is True

    # set_user_timezone reflects has_saved_availability
    avail_mock.return_value = UserAvailabilitySnapshot(
        user_id=222,
        weekly_windows=(WeeklyAvailabilityWindow(0, 1080, 1380),),
    )
    set_res = await actions.set_user_timezone(user=222, raw_timezone="America/New_York", curr_time=t0)
    assert set_res.changed is True
    assert set_res.has_saved_availability is True


def test_search_timezone_candidates_forwards_arguments(monkeypatch: pytest.MonkeyPatch) -> None:
    t0 = datetime(2026, 1, 15, 18, 0, tzinfo=UTC)
    expected = [get_timezone_info(iana="America/Los_Angeles", curr_time=t0)]
    captured: dict[str, object] = {}

    def _fake_search(*, query: str, limit: int, curr_time: datetime) -> list[TimezoneInfo]:
        captured["query"] = query
        captured["limit"] = limit
        captured["curr_time"] = curr_time
        return expected

    monkeypatch.setattr(actions, "search_timezones", _fake_search)
    result = actions.search_timezone_candidates(query="pst", limit=10, curr_time=t0)
    assert result == expected
    assert captured == {"query": "pst", "limit": 10, "curr_time": t0}


async def test_timezone_and_availability_mutations_share_per_user_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    t0 = datetime(2026, 12, 10, 18, 0, tzinfo=UTC)
    monkeypatch.setattr(
        actions,
        "get_user_settings",
        AsyncMock(return_value=UserSettings(user_id=222, timezone="UTC")),
    )
    monkeypatch.setattr(
        actions,
        "get_user_availability",
        AsyncMock(return_value=UserAvailabilitySnapshot(user_id=222)),
    )
    monkeypatch.setattr(
        availability_actions,
        "get_user_settings",
        AsyncMock(return_value=UserSettings(user_id=222, timezone="UTC")),
    )

    active = 0
    max_concurrent = 0

    async def _slow_update_settings(*, user_id: int, curr_time: datetime, timezone: str | None) -> UserSettings:
        nonlocal active, max_concurrent
        del curr_time
        active += 1
        max_concurrent = max(max_concurrent, active)
        await asyncio.sleep(0.02)
        active -= 1
        return UserSettings(user_id=user_id, timezone=timezone)

    async def _slow_replace_weekly(*, user_id: int, windows, curr_time: datetime) -> ReplaceWeeklyAvailabilityResult:
        nonlocal active, max_concurrent
        del windows, curr_time
        active += 1
        max_concurrent = max(max_concurrent, active)
        await asyncio.sleep(0.02)
        active -= 1
        return ReplaceWeeklyAvailabilityResult(availability=UserAvailabilitySnapshot(user_id=user_id), changed=False)

    monkeypatch.setattr(actions, "update_user_settings", _slow_update_settings)
    monkeypatch.setattr(availability_actions.data_mutations, "replace_weekly_availability", _slow_replace_weekly)

    shared_locks: KeyedAsyncLock[int] = KeyedAsyncLock()
    prepared = PreparedWeeklyAvailability(
        timezone_info=get_timezone_info(iana="America/New_York", curr_time=t0),
        weekly_windows=(LocalAvailabilityWindow(0, 1080, 1140),),
        total_weekly_minutes=60,
    )
    await asyncio.gather(
        actions.set_user_timezone(user=222, raw_timezone="America/New_York", curr_time=t0, locks=shared_locks),
        actions.clear_user_timezone(user=222, curr_time=t0, locks=shared_locks),
        availability_actions.save_prepared_weekly_availability(
            user=222,
            prepared=prepared,
            curr_time=t0,
            locks=shared_locks,
        ),
    )
    assert max_concurrent == 1


async def test_user_settings_timezone_mutations_notify_rotation_hooks_only_when_changed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from services.rotation_hooks import register_rotation_hook_listeners

    t0 = datetime(2026, 1, 15, 18, 0, tzinfo=UTC)
    events: list[tuple[int, int | None]] = []
    register_rotation_hook_listeners(on_user_updated=lambda uid, sid: events.append((uid, sid)))

    get_settings_mock = AsyncMock(
        side_effect=[
            UserSettings(user_id=222, timezone=None),
            UserSettings(user_id=222, timezone="UTC"),
            UserSettings(user_id=222, timezone="UTC"),
            UserSettings(user_id=222, timezone=None),
        ]
    )
    update_mock = AsyncMock(
        side_effect=[
            UserSettings(user_id=222, timezone="UTC"),
            UserSettings(user_id=222, timezone="UTC"),
            UserSettings(user_id=222, timezone=None),
        ]
    )
    monkeypatch.setattr(actions, "get_user_settings", get_settings_mock)
    monkeypatch.setattr(actions, "update_user_settings", update_mock)
    monkeypatch.setattr(
        actions,
        "get_user_availability",
        AsyncMock(return_value=UserAvailabilitySnapshot(user_id=222)),
    )

    await actions.set_user_timezone(user=222, raw_timezone="UTC", curr_time=t0)
    await actions.set_user_timezone(user=222, raw_timezone="UTC", curr_time=t0)
    await actions.clear_user_timezone(user=222, curr_time=t0)
    await actions.clear_user_timezone(user=222, curr_time=t0)

    assert events == [(222, None), (222, None)]
