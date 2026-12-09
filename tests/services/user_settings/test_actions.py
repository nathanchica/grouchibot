import dataclasses
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from data.metrics.constants import GLOBAL_METRIC_SERVER_ID, MetricName, MetricUserType
from data.metrics.types import FlushUsageMetricsResult
from data.user_settings.models import UserSettings
from services.context import GuildContext
from services.user_settings import actions
from services.user_settings.errors import UserSettingsError, UserSettingsErrorCode
from services.user_settings.types import UpdateTimezoneResult, UserSettingsSnapshot
from utils.metrics import MetricsCollector, set_metrics_collector
from utils.timezone import (
    InvalidTimezoneError,
    TimezoneErrorCode,
    TimezoneErrorContext,
    get_timezone_info,
)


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

    unknown_err = UserSettingsError.unknown_setting(raw_value="theme")
    assert unknown_err.code is UserSettingsErrorCode.UNKNOWN_SETTING
    assert unknown_err.context.raw_value == "theme"

    usage_err = UserSettingsError.invalid_usage(setting="timezone")
    assert usage_err.code is UserSettingsErrorCode.INVALID_USAGE
    assert usage_err.context.setting == "timezone"

    settings = UserSettings(user_id=222, timezone="UTC")
    tz_info = get_timezone_info(iana="UTC", now=datetime(2026, 1, 15, 12, 0, tzinfo=UTC))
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

    unset_snap = await actions.load_user_settings(user=222, now=t0)
    assert unset_snap.settings.user_id == 222
    assert unset_snap.timezone_info is None
    get_mock.assert_awaited_once_with(user_id=222, use_cache=True)

    get_mock.reset_mock()
    get_mock.return_value = UserSettings(user_id=222, timezone="America/Los_Angeles")
    user_obj = SimpleNamespace(id=222)
    set_snap = await actions.load_user_settings(user=user_obj, use_cache=False, now=t0)  # type: ignore[arg-type]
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
    monkeypatch.setattr(actions, "get_user_settings", get_mock)
    monkeypatch.setattr(actions, "update_user_settings", update_mock)

    ctx = GuildContext(guild_id=111, now=t0)
    user_obj = SimpleNamespace(id=222)
    res_changed = await actions.set_user_timezone(
        user=user_obj,  # type: ignore[arg-type]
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
        now=t0,
    )
    assert res_unchanged.changed is False
    assert res_unchanged.previous_timezone == "America/Los_Angeles"

    # Without GuildContext, a changed update records against GLOBAL_METRIC_SERVER_ID
    get_mock.return_value = UserSettings(user_id=222, timezone=None)
    update_mock.return_value = UserSettings(user_id=222, timezone="UTC")
    res_global = await actions.set_user_timezone(user=222, raw_timezone="UTC", now=t0)
    assert res_global.changed is True

    await collector.flush_once()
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
    assert len(exc_info.value.context.suggestions) >= 2  # type: ignore[union-attr]
    update_mock.assert_not_awaited()


async def test_clear_user_timezone_and_update_from_input(monkeypatch: pytest.MonkeyPatch) -> None:
    t0 = datetime(2026, 1, 15, 18, 0, tzinfo=UTC)
    flush_mock = AsyncMock(return_value=FlushUsageMetricsResult(0, 0))
    collector = MetricsCollector(flush_fn=flush_mock, now_fn=lambda: t0)
    set_metrics_collector(collector)

    get_mock = AsyncMock(return_value=UserSettings(user_id=222, timezone=None))
    update_mock = AsyncMock(return_value=UserSettings(user_id=222, timezone=None))
    monkeypatch.setattr(actions, "get_user_settings", get_mock)
    monkeypatch.setattr(actions, "update_user_settings", update_mock)

    # Clearing when already unset short-circuits with no DB write
    no_op = await actions.clear_user_timezone(user=222, now=t0)
    assert no_op.changed is False
    assert no_op.previous_timezone is None
    assert no_op.timezone_info is None
    update_mock.assert_not_awaited()

    # Blank input clears when previously set
    get_mock.return_value = UserSettings(user_id=222, timezone="Asia/Tokyo")
    cleared = await actions.update_user_timezone_from_input(user=222, raw_timezone="   ", now=t0)
    assert cleared.changed is True
    assert cleared.previous_timezone == "Asia/Tokyo"
    assert cleared.timezone_info is None
    update_mock.assert_awaited_once_with(user_id=222, curr_time=t0, timezone=None)

    # None input also clears
    get_mock.return_value = UserSettings(user_id=222, timezone=None)
    update_mock.reset_mock()
    cleared_none = await actions.update_user_timezone_from_input(user=222, raw_timezone=None, now=t0)
    assert cleared_none.changed is False
    update_mock.assert_not_awaited()

    # Non-empty input delegates to set_user_timezone
    update_mock.return_value = UserSettings(user_id=222, timezone="Europe/London")
    updated = await actions.update_user_timezone_from_input(user=222, raw_timezone="London", now=t0)
    assert updated.changed is True
    assert updated.settings.timezone == "Europe/London"
    assert updated.timezone_info is not None
    assert updated.timezone_info.iana == "Europe/London"

    with pytest.raises(UserSettingsError) as exc_info:
        await actions.update_user_timezone_from_input(user=222, raw_timezone="zzzzzznotazone", now=t0)
    assert exc_info.value.code is TimezoneErrorCode.NOT_FOUND

    await collector.flush_once()
    counters, _, _ = flush_mock.await_args.args
    counter_map = {(c.server_id, c.metric_key): c.delta for c in counters}
    assert counter_map[(GLOBAL_METRIC_SERVER_ID, MetricName.USER_SETTINGS_TIMEZONE_CLEARED)] == 1
    assert counter_map[(GLOBAL_METRIC_SERVER_ID, MetricName.USER_SETTINGS_TIMEZONE_UPDATED)] == 1


def test_search_timezone_candidates_forwards_arguments(monkeypatch: pytest.MonkeyPatch) -> None:
    t0 = datetime(2026, 1, 15, 18, 0, tzinfo=UTC)
    expected = [get_timezone_info(iana="America/Los_Angeles", now=t0)]
    captured: dict[str, object] = {}

    def _fake_search(*, query: str, limit: int, now: datetime) -> list[object]:
        captured["query"] = query
        captured["limit"] = limit
        captured["now"] = now
        return expected

    monkeypatch.setattr(actions, "search_timezones", _fake_search)
    result = actions.search_timezone_candidates(query="pst", limit=10, now=t0)
    assert result == expected
    assert captured == {"query": "pst", "limit": 10, "now": t0}
