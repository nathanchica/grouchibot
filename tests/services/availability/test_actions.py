import asyncio
import dataclasses
from datetime import UTC, date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from data.availability.constants import AvailabilityClearScope, AvailabilityOverrideMode
from data.availability.types import (
    AvailabilityOverride,
    ClearUserAvailabilityResult,
    DeleteExpiredAvailabilityOverridesResult,
    OverrideAvailabilityWindow,
    ReplaceAvailabilityOverridesResult,
    ReplaceWeeklyAvailabilityResult,
    UpdateAvailabilityOverrideModesResult,
    UpsertAvailabilityOverridesResult,
    UserAvailabilitySnapshot,
    WeeklyAvailabilityWindow,
)
from data.common.errors import (
    UserAvailabilityDayOffModeError,
    UserAvailabilityOverrideCapacityError,
    UserAvailabilityOverrideSpanError,
    UserTimezoneRequiredError,
)
from data.metrics.constants import GLOBAL_METRIC_SERVER_ID, MetricName, MetricUserType
from data.metrics.types import FlushUsageMetricsResult
from data.user_settings.models import UserSettings
from services.availability import actions
from services.availability.errors import (
    AvailabilityError,
    AvailabilityErrorCode,
    AvailabilityParseIssueCode,
)
from services.availability.types import (
    LocalAvailabilityWindow,
    PreparedSpecialAvailability,
    PreparedWeeklyAvailability,
    ProjectedDisplayDay,
    ProjectedDisplayWindow,
    SaveAvailabilityResult,
    SpecialOverrideDateFeedback,
    UpdateSpecialOverrideModesResult,
    UpsertSpecialAvailabilityResult,
    UserAvailabilityState,
    UtcAvailabilityInterval,
)
from services.context import GuildContext
from services.errors import EMPTY_ERROR_CONTEXT, CommonErrorCode
from utils.lock import KeyedAsyncLock
from utils.metrics import MetricsCollector, set_metrics_collector
from utils.timezone import get_timezone_info


def test_availability_error_constructors_and_dtos() -> None:
    guild_err = AvailabilityError.guild_only()
    assert guild_err.code is CommonErrorCode.GUILD_ONLY
    assert guild_err.context is EMPTY_ERROR_CONTEXT

    tz_err = AvailabilityError.timezone_required(user_id=222)
    assert tz_err.code is AvailabilityErrorCode.TIMEZONE_REQUIRED
    assert tz_err.context.user_id == "222"

    bot_err = AvailabilityError.bot_target(user=SimpleNamespace(id=999), action="view")
    assert bot_err.code is AvailabilityErrorCode.BOT_TARGET
    assert bot_err.context.user_id == "999"
    assert bot_err.context.action == "view"

    member_err = AvailabilityError.member_not_found(user_id=333)
    assert member_err.code is AvailabilityErrorCode.MEMBER_NOT_FOUND
    assert member_err.context.user_id == "333"

    cap_err = AvailabilityError.override_capacity_reached(max_overrides=60, current_count=58, requested_count=5)
    assert cap_err.code is AvailabilityErrorCode.OVERRIDE_CAPACITY_REACHED
    assert (cap_err.context.limit, cap_err.context.current_count, cap_err.context.actual_count) == (60, 58, 5)

    not_found_err = AvailabilityError.override_not_found(missing_dates=(date(2026, 12, 18),))
    assert not_found_err.code is AvailabilityErrorCode.OVERRIDE_NOT_FOUND
    assert not_found_err.context.missing_dates == (date(2026, 12, 18),)

    assert AvailabilityError.cannot_switch_day_off_to_add().code is AvailabilityErrorCode.CANNOT_SWITCH_DAY_OFF_TO_ADD
    assert AvailabilityError.invalid_override_mode(raw_mode="bad").context.token == "bad"
    assert AvailabilityError.invalid_clear_scope(raw_scope="bad").context.token == "bad"

    with pytest.raises(ValueError, match="Unsupported availability parse error code"):
        AvailabilityError.parse(code=AvailabilityErrorCode.TIMEZONE_REQUIRED, action="view")

    t1 = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
    t2 = datetime(2026, 12, 10, 14, 0, tzinfo=UTC)
    interval = UtcAvailabilityInterval(start_utc=t1, end_utc=t2)
    assert interval.duration_minutes == 120.0
    with pytest.raises(ValueError, match="before end_utc"):
        UtcAvailabilityInterval(start_utc=t2, end_utc=t1)

    disp_win = ProjectedDisplayWindow(start_minute=345, end_minute=465)
    assert disp_win.duration_minutes == 120
    with pytest.raises(ValueError, match="Expected 0 <="):
        ProjectedDisplayWindow(start_minute=465, end_minute=345)

    disp_day = ProjectedDisplayDay(
        display_date=date(2026, 12, 10),
        windows=(ProjectedDisplayWindow(0, 1440),),
        is_special=True,
    )
    assert disp_day.is_all_day is True
    assert disp_day.is_empty is False
    assert ProjectedDisplayDay(display_date=date(2026, 12, 10)).is_empty is True

    tz_info = get_timezone_info(iana="UTC", now=t1)
    ov_add = AvailabilityOverride(
        date(2026, 12, 18),
        AvailabilityOverrideMode.ADD,
        (OverrideAvailabilityWindow(780, 900),),
    )
    ov_off = AvailabilityOverride(date(2026, 12, 24), AvailabilityOverrideMode.REPLACE, ())
    upsert_res = UpsertSpecialAvailabilityResult(
        availability=UserAvailabilitySnapshot(user_id=222),
        timezone_info=tz_info,
        affected_overrides=(ov_add, ov_off),
        date_feedback=(
            SpecialOverrideDateFeedback(ov_add, ((780, 900),), True),
            SpecialOverrideDateFeedback(ov_off, (), False),
        ),
        changed=True,
    )
    assert upsert_res.toggleable_overrides == (ov_add,)
    assert upsert_res.suggested_toggle_mode is AvailabilityOverrideMode.REPLACE
    assert upsert_res.has_redundant_add is True
    assert dataclasses.is_dataclass(upsert_res)


async def test_load_user_availability_and_effective_view(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime(2026, 12, 10, 18, 0, tzinfo=UTC)  # 10:00 AM PST
    get_settings_mock = AsyncMock()
    get_avail_mock = AsyncMock()
    monkeypatch.setattr(actions, "get_user_settings", get_settings_mock)
    monkeypatch.setattr(actions, "get_user_availability", get_avail_mock)

    # Unset timezone returns empty active overrides and None timezone_info
    get_settings_mock.return_value = UserSettings(user_id=222, timezone=None)
    get_avail_mock.return_value = UserAvailabilitySnapshot(user_id=222)
    unset_state = await actions.load_user_availability(user=222, now=now)
    assert unset_state.has_timezone is False
    assert unset_state.has_availability is False

    # Configured LA timezone lazily filters out Dec 8 / Dec 9 day-off overrides
    expired_ov = AvailabilityOverride(date(2026, 12, 9), AvailabilityOverrideMode.REPLACE, ())
    future_ov = AvailabilityOverride(
        date(2026, 12, 18),
        AvailabilityOverrideMode.ADD,
        (OverrideAvailabilityWindow(780, 900),),
    )
    weekly = (WeeklyAvailabilityWindow(day_of_week=4, start_minute=1080, end_minute=1380),)
    get_settings_mock.return_value = UserSettings(user_id=222, timezone="America/Los_Angeles")
    get_avail_mock.return_value = UserAvailabilitySnapshot(
        user_id=222,
        updated_at=now,
        weekly_windows=weekly,
        overrides=(expired_ov, future_ov),
    )
    state = await actions.load_user_availability(user=222, now=now)
    assert isinstance(state, UserAvailabilityState)
    assert state.has_timezone is True
    assert state.has_weekly_windows is True
    assert state.has_active_overrides is True
    assert state.active_overrides == (future_ov,)
    assert state.total_weekly_minutes == 300

    # Boolean and bot targets rejected
    with pytest.raises(TypeError, match="not bool"):
        await actions.load_availability_view(target_user=True, now=now)  # type: ignore[arg-type]

    with pytest.raises(AvailabilityError) as bot_exc:
        await actions.load_availability_view(
            target_user=SimpleNamespace(id=999, bot=True, system=False),  # type: ignore[arg-type]
            now=now,
        )
    assert bot_exc.value.code is AvailabilityErrorCode.BOT_TARGET

    # Self view reuses target settings (single settings call) and renders in LA timezone
    get_settings_mock.reset_mock()
    self_view = await actions.load_availability_view(target_user=222, viewer_user=222, now=now)
    assert get_settings_mock.await_count == 1
    assert self_view.is_self is True
    assert self_view.forced_utc is False
    assert self_view.display_timezone.iana == "America/Los_Angeles"
    assert self_view.viewer_has_timezone is True
    assert len(self_view.effective_days) == 7
    assert self_view.further_special_days == (
        ProjectedDisplayDay(
            display_date=date(2026, 12, 18),
            windows=(ProjectedDisplayWindow(780, 900), ProjectedDisplayWindow(1080, 1380)),
            is_special=True,
        ),
    )

    # Other viewer without timezone falls back to UTC with viewer_has_timezone=False and forced_utc=False
    async def _settings_by_user(*, user_id: int, use_cache: bool = True) -> UserSettings:
        del use_cache
        return UserSettings(user_id=user_id, timezone="America/Los_Angeles" if user_id == 222 else None)

    get_settings_mock.side_effect = _settings_by_user
    other_no_tz = await actions.load_availability_view(target_user=222, viewer_user=333, now=now)
    assert other_no_tz.is_self is False
    assert other_no_tz.forced_utc is False
    assert other_no_tz.display_timezone.iana == "UTC"
    assert other_no_tz.viewer_has_timezone is False

    # force_utc=True ignores viewer timezone and sets forced_utc=True
    forced_utc = await actions.load_availability_view(target_user=222, viewer_user=222, force_utc=True, now=now)
    assert forced_utc.forced_utc is True
    assert forced_utc.display_timezone.iana == "UTC"
    assert forced_utc.viewer_has_timezone is False


async def test_replace_weekly_and_special_availability_actions(monkeypatch: pytest.MonkeyPatch) -> None:
    t0 = datetime(2026, 12, 10, 18, 0, tzinfo=UTC)
    flush_mock = AsyncMock(return_value=FlushUsageMetricsResult(0, 0))
    collector = MetricsCollector(flush_fn=flush_mock, now_fn=lambda: t0)
    set_metrics_collector(collector)

    get_settings_mock = AsyncMock(return_value=UserSettings(user_id=222, timezone=None))
    monkeypatch.setattr(actions, "get_user_settings", get_settings_mock)
    replace_weekly_mock = AsyncMock()
    replace_special_mock = AsyncMock()
    monkeypatch.setattr(actions.data_mutations, "replace_weekly_availability", replace_weekly_mock)
    monkeypatch.setattr(actions.data_mutations, "replace_availability_overrides", replace_special_mock)

    # Missing timezone rejects before parsing or DB write
    with pytest.raises(AvailabilityError) as tz_exc:
        await actions.replace_weekly_availability(user=222, raw_text="Mon 6-11pm", now=t0)
    assert tz_exc.value.code is AvailabilityErrorCode.TIMEZONE_REQUIRED
    replace_weekly_mock.assert_not_awaited()

    get_settings_mock.return_value = UserSettings(user_id=222, timezone="America/Los_Angeles")
    # Invalid syntax rejects before DB write
    with pytest.raises(AvailabilityError) as parse_exc:
        await actions.replace_weekly_availability(user=222, raw_text="Funday 6-11pm", now=t0)
    assert parse_exc.value.code is AvailabilityErrorCode.INVALID_SCHEDULE
    replace_weekly_mock.assert_not_awaited()

    # Happy weekly replace
    saved_snap = UserAvailabilitySnapshot(
        user_id=222,
        updated_at=t0,
        weekly_windows=(WeeklyAvailabilityWindow(0, 1080, 1380),),
    )
    replace_weekly_mock.return_value = ReplaceWeeklyAvailabilityResult(availability=saved_snap, changed=True)
    ctx = GuildContext(guild_id=111, now=t0)
    weekly_res = await actions.replace_weekly_availability(user=222, raw_text="Mon 6-11pm", ctx=ctx)
    assert isinstance(weekly_res, SaveAvailabilityResult)
    assert weekly_res.changed is True
    assert weekly_res.total_weekly_minutes == 300

    # Unchanged weekly does not emit metric
    replace_weekly_mock.return_value = ReplaceWeeklyAvailabilityResult(availability=saved_snap, changed=False)
    await actions.replace_weekly_availability(user=222, raw_text="Mon 6-11pm", ctx=ctx)

    # Data layer UserTimezoneRequiredError race translates cleanly
    replace_weekly_mock.side_effect = UserTimezoneRequiredError(user_id=222)
    with pytest.raises(AvailabilityError) as race_exc:
        await actions.replace_weekly_availability(user=222, raw_text="Mon 6-11pm", now=t0)
    assert race_exc.value.code is AvailabilityErrorCode.TIMEZONE_REQUIRED

    # Happy special replace
    ov = AvailabilityOverride(date(2026, 12, 24), AvailabilityOverrideMode.REPLACE, ())
    replace_special_mock.return_value = ReplaceAvailabilityOverridesResult(
        availability=UserAvailabilitySnapshot(user_id=222, overrides=(ov,)),
        changed=True,
    )
    special_res = await actions.replace_special_availability(user=222, raw_text="Dec 24 off", now=t0)
    assert isinstance(special_res, SaveAvailabilityResult)
    assert special_res.active_overrides == (ov,)

    # Capacity error from data layer translates to OVERRIDE_CAPACITY_REACHED
    replace_special_mock.side_effect = UserAvailabilityOverrideCapacityError(
        max_overrides=60,
        current_count=0,
        requested_count=61,
    )
    with pytest.raises(AvailabilityError) as cap_exc:
        await actions.replace_special_availability(user=222, raw_text="Dec 24 off", now=t0)
    assert cap_exc.value.code is AvailabilityErrorCode.OVERRIDE_CAPACITY_REACHED
    assert cap_exc.value.context.limit == 60

    await collector.flush_once()
    counters, _, _ = flush_mock.await_args.args
    counter_map = {(c.server_id, c.metric_key): (c.delta, c.user_type) for c in counters}
    assert counter_map[(111, MetricName.USER_AVAILABILITY_WEEKLY_UPDATED)] == (1, MetricUserType.UNKNOWN)
    assert counter_map[(GLOBAL_METRIC_SERVER_ID, MetricName.USER_AVAILABILITY_SPECIAL_UPDATED)] == (
        1,
        MetricUserType.REGULAR,
    )


async def test_prepare_and_save_prepared_weekly_and_special_actions(monkeypatch: pytest.MonkeyPatch) -> None:
    t0 = datetime(2026, 12, 10, 18, 0, tzinfo=UTC)  # 2026-12-10 10:00 PST
    t_later = datetime(2026, 12, 11, 8, 30, tzinfo=UTC)  # 2026-12-11 00:30 PST (after midnight)
    flush_mock = AsyncMock(return_value=FlushUsageMetricsResult(0, 0))
    collector = MetricsCollector(flush_fn=flush_mock, now_fn=lambda: t0)
    set_metrics_collector(collector)

    get_settings_mock = AsyncMock(return_value=UserSettings(user_id=222, timezone=None))
    monkeypatch.setattr(actions, "get_user_settings", get_settings_mock)
    replace_weekly_mock = AsyncMock()
    replace_special_mock = AsyncMock()
    monkeypatch.setattr(actions.data_mutations, "replace_weekly_availability", replace_weekly_mock)
    monkeypatch.setattr(actions.data_mutations, "replace_availability_overrides", replace_special_mock)

    # Missing timezone rejects before parsing or DB write
    with pytest.raises(AvailabilityError) as tz_weekly_exc:
        await actions.prepare_replace_weekly_availability(user=222, raw_text="Mon 6-11pm", now=t0)
    assert tz_weekly_exc.value.code is AvailabilityErrorCode.TIMEZONE_REQUIRED
    with pytest.raises(AvailabilityError) as tz_special_exc:
        await actions.prepare_replace_special_availability(user=222, raw_text="Dec 24 off", now=t0)
    assert tz_special_exc.value.code is AvailabilityErrorCode.TIMEZONE_REQUIRED
    replace_weekly_mock.assert_not_awaited()
    replace_special_mock.assert_not_awaited()

    get_settings_mock.return_value = UserSettings(user_id=222, timezone="America/Los_Angeles")
    # Invalid syntax rejects without DB write
    with pytest.raises(AvailabilityError) as parse_weekly_exc:
        await actions.prepare_replace_weekly_availability(user=222, raw_text="Funday 6-11pm", now=t0)
    assert parse_weekly_exc.value.code is AvailabilityErrorCode.INVALID_SCHEDULE
    with pytest.raises(AvailabilityError) as parse_special_exc:
        await actions.prepare_replace_special_availability(user=222, raw_text="Dec 24", now=t0)
    assert parse_special_exc.value.code is AvailabilityErrorCode.INVALID_SCHEDULE
    replace_weekly_mock.assert_not_awaited()
    replace_special_mock.assert_not_awaited()

    # Prepare weekly (populated and blank clear) does not write DB or emit metrics
    ctx = GuildContext(guild_id=111, now=t0)
    prepared_weekly = await actions.prepare_replace_weekly_availability(
        user=222,
        raw_text="Mon 6-11pm",
        ctx=ctx,
    )
    assert isinstance(prepared_weekly, PreparedWeeklyAvailability)
    assert prepared_weekly.weekly_windows == (LocalAvailabilityWindow(0, 1080, 1380),)
    assert prepared_weekly.total_weekly_minutes == 300
    assert prepared_weekly.timezone_info.iana == "America/Los_Angeles"

    prepared_weekly_clear = await actions.prepare_replace_weekly_availability(user=222, raw_text="   ", now=t0)
    assert prepared_weekly_clear.weekly_windows == ()
    assert prepared_weekly_clear.total_weekly_minutes == 0

    # Prepare special (`now for 2h` at 10:00 PST -> 600..720 on Dec 10, blank -> empty)
    prepared_special = await actions.prepare_replace_special_availability(
        user=222,
        raw_text="now for 2h",
        now=t0,
    )
    assert isinstance(prepared_special, PreparedSpecialAvailability)
    expected_ov = AvailabilityOverride(
        date(2026, 12, 10),
        AvailabilityOverrideMode.ADD,
        (OverrideAvailabilityWindow(600, 720),),
    )
    assert prepared_special.overrides == (expected_ov,)

    prepared_special_clear = await actions.prepare_replace_special_availability(user=222, raw_text="", now=t0)
    assert prepared_special_clear.overrides == ()
    replace_weekly_mock.assert_not_awaited()
    replace_special_mock.assert_not_awaited()

    await collector.flush_once()
    flush_mock.assert_not_awaited()

    # Save prepared weekly records metric only when changed=True
    saved_weekly_snap = UserAvailabilitySnapshot(
        user_id=222,
        updated_at=t0,
        weekly_windows=(WeeklyAvailabilityWindow(0, 1080, 1380),),
    )
    replace_weekly_mock.return_value = ReplaceWeeklyAvailabilityResult(availability=saved_weekly_snap, changed=True)
    weekly_res = await actions.save_prepared_weekly_availability(user=222, prepared=prepared_weekly, ctx=ctx)
    assert weekly_res.changed is True
    assert weekly_res.weekly_windows == (LocalAvailabilityWindow(0, 1080, 1380),)
    replace_weekly_mock.assert_awaited_once_with(
        user_id=222,
        windows=(WeeklyAvailabilityWindow(0, 1080, 1380),),
        curr_time=t0,
    )

    replace_weekly_mock.return_value = ReplaceWeeklyAvailabilityResult(availability=saved_weekly_snap, changed=False)
    weekly_unchanged = await actions.save_prepared_weekly_availability(user=222, prepared=prepared_weekly, ctx=ctx)
    assert weekly_unchanged.changed is False

    # Save prepared special commits exact prepared overrides even if `now` advances past midnight
    replace_special_mock.return_value = ReplaceAvailabilityOverridesResult(
        availability=UserAvailabilitySnapshot(user_id=222, overrides=(expected_ov,)),
        changed=True,
    )
    special_res = await actions.save_prepared_special_availability(
        user=222,
        prepared=prepared_special,
        now=t_later,
    )
    assert special_res.changed is True
    replace_special_mock.assert_awaited_once_with(
        user_id=222,
        overrides=(expected_ov,),
        curr_time=t_later,
    )

    # Data-layer errors still translate on commit
    replace_weekly_mock.side_effect = UserTimezoneRequiredError(user_id=222)
    with pytest.raises(AvailabilityError) as commit_tz_exc:
        await actions.save_prepared_weekly_availability(user=222, prepared=prepared_weekly, now=t0)
    assert commit_tz_exc.value.code is AvailabilityErrorCode.TIMEZONE_REQUIRED

    replace_special_mock.side_effect = UserAvailabilityOverrideCapacityError(
        max_overrides=60,
        current_count=0,
        requested_count=61,
    )
    with pytest.raises(AvailabilityError) as commit_cap_exc:
        await actions.save_prepared_special_availability(user=222, prepared=prepared_special, now=t0)
    assert commit_cap_exc.value.code is AvailabilityErrorCode.OVERRIDE_CAPACITY_REACHED

    await collector.flush_once()
    counters, _, _ = flush_mock.await_args.args
    counter_map = {(c.server_id, c.metric_key): (c.delta, c.user_type) for c in counters}
    assert counter_map[(111, MetricName.USER_AVAILABILITY_WEEKLY_UPDATED)] == (1, MetricUserType.UNKNOWN)
    assert counter_map[(GLOBAL_METRIC_SERVER_ID, MetricName.USER_AVAILABILITY_SPECIAL_UPDATED)] == (
        1,
        MetricUserType.REGULAR,
    )


async def test_upsert_flip_clear_and_sweep_actions(monkeypatch: pytest.MonkeyPatch) -> None:
    t0 = datetime(2026, 12, 10, 18, 0, tzinfo=UTC)  # 2026-12-10 10:00 PST
    flush_mock = AsyncMock(return_value=FlushUsageMetricsResult(0, 0))
    collector = MetricsCollector(flush_fn=flush_mock, now_fn=lambda: t0)
    set_metrics_collector(collector)

    monkeypatch.setattr(
        actions,
        "get_user_settings",
        AsyncMock(return_value=UserSettings(user_id=222, timezone="America/Los_Angeles")),
    )
    upsert_mock = AsyncMock()
    flip_mock = AsyncMock()
    clear_mock = AsyncMock()
    sweep_mock = AsyncMock()
    monkeypatch.setattr(actions.data_mutations, "upsert_availability_overrides", upsert_mock)
    monkeypatch.setattr(actions.data_mutations, "update_availability_override_modes", flip_mock)
    monkeypatch.setattr(actions.data_mutations, "clear_user_availability", clear_mock)
    monkeypatch.setattr(actions.data_mutations, "delete_expired_availability_overrides", sweep_mock)

    with pytest.raises(AvailabilityError) as bad_mode_exc:
        await actions.upsert_special_availability(user=222, raw_text="Dec 18 8-10pm", mode="bogus", now=t0)
    assert bad_mode_exc.value.code is AvailabilityErrorCode.INVALID_OVERRIDE_MODE

    # Empty input rejected (allow_empty=False)
    with pytest.raises(AvailabilityError) as empty_exc:
        await actions.upsert_special_availability(user=222, raw_text="  ", now=t0)
    assert empty_exc.value.context.issues[0].code is AvailabilityParseIssueCode.EMPTY_RULE

    weekly = (WeeklyAvailabilityWindow(day_of_week=4, start_minute=1080, end_minute=1380),)  # Fri 6-11pm
    ov_redundant_add = AvailabilityOverride(
        date(2026, 12, 18),  # Fri
        AvailabilityOverrideMode.ADD,
        (OverrideAvailabilityWindow(1200, 1320),),  # 8-10pm already covered!
    )
    upsert_mock.return_value = UpsertAvailabilityOverridesResult(
        availability=UserAvailabilitySnapshot(user_id=222, weekly_windows=weekly, overrides=(ov_redundant_add,)),
        affected_overrides=(ov_redundant_add,),
        changed=True,
        expired_pruned=1,
    )
    ctx = GuildContext(guild_id=111, now=t0)
    upsert_res = await actions.upsert_special_availability(
        user=222,
        raw_text="Dec 18 8-10pm",
        mode="add",
        ctx=ctx,
    )
    assert upsert_res.has_redundant_add is True
    assert upsert_res.suggested_toggle_mode is AvailabilityOverrideMode.REPLACE
    assert upsert_mock.await_args.kwargs["prune_before_date"] == date(2026, 12, 9)

    # Merged >24h span UserAvailabilityOverrideSpanError translates to OVERRIDE_SPAN_EXCEEDS_24H
    upsert_mock.side_effect = UserAvailabilityOverrideSpanError(override_date=date(2026, 12, 18), merged=True)
    with pytest.raises(AvailabilityError) as span_exc:
        await actions.upsert_special_availability(user=222, raw_text="Dec 18 + 7am-10am", now=t0)
    assert span_exc.value.code is AvailabilityErrorCode.INVALID_SCHEDULE
    assert span_exc.value.context.issues[0].code is AvailabilityParseIssueCode.OVERRIDE_SPAN_EXCEEDS_24H
    assert span_exc.value.context.issues[0].resolved_date == date(2026, 12, 18)

    # Flip mode validations & happy path
    with pytest.raises(AvailabilityError) as flip_bad_mode:
        await actions.update_special_override_modes(
            user=222,
            override_dates=[date(2026, 12, 18)],
            target_mode="",
            now=t0,
        )
    assert flip_bad_mode.value.code is AvailabilityErrorCode.INVALID_OVERRIDE_MODE

    with pytest.raises(AvailabilityError) as flip_empty_dates:
        await actions.update_special_override_modes(user=222, override_dates=[], target_mode="replace", now=t0)
    assert flip_empty_dates.value.code is AvailabilityErrorCode.OVERRIDE_NOT_FOUND

    flip_mock.side_effect = UserAvailabilityDayOffModeError(override_dates=(date(2026, 12, 24),))
    with pytest.raises(AvailabilityError) as day_off_exc:
        await actions.update_special_override_modes(
            user=222,
            override_dates=[date(2026, 12, 24)],
            target_mode=AvailabilityOverrideMode.ADD,
            now=t0,
        )
    assert day_off_exc.value.code is AvailabilityErrorCode.CANNOT_SWITCH_DAY_OFF_TO_ADD

    flip_mock.side_effect = None
    flip_mock.return_value = UpdateAvailabilityOverrideModesResult(
        availability=UserAvailabilitySnapshot(user_id=222),
        updated_overrides=(),
        missing_dates=(date(2026, 12, 18),),
        changed=False,
    )
    with pytest.raises(AvailabilityError) as missing_ov_exc:
        await actions.update_special_override_modes(
            user=222,
            override_dates=[date(2026, 12, 18)],
            target_mode=AvailabilityOverrideMode.REPLACE,
            now=t0,
        )
    assert missing_ov_exc.value.code is AvailabilityErrorCode.OVERRIDE_NOT_FOUND
    assert missing_ov_exc.value.context.missing_dates == (date(2026, 12, 18),)

    ov_flipped = AvailabilityOverride(
        date(2026, 12, 18),
        AvailabilityOverrideMode.REPLACE,
        (OverrideAvailabilityWindow(1200, 1320),),
    )
    flip_mock.return_value = UpdateAvailabilityOverrideModesResult(
        availability=UserAvailabilitySnapshot(user_id=222, weekly_windows=weekly, overrides=(ov_flipped,)),
        updated_overrides=(ov_flipped,),
        changed=True,
    )
    flip_res = await actions.update_special_override_modes(
        user=222,
        override_dates=[date(2026, 12, 18)],
        target_mode="replace",
        ctx=ctx,
    )
    assert isinstance(flip_res, UpdateSpecialOverrideModesResult)
    assert flip_res.changed is True
    assert flip_res.suggested_toggle_mode is AvailabilityOverrideMode.ADD

    # Clear scope validation & happy path
    with pytest.raises(AvailabilityError) as bad_scope_exc:
        await actions.clear_user_availability(user=222, scope="invalid", now=t0)
    assert bad_scope_exc.value.code is AvailabilityErrorCode.INVALID_CLEAR_SCOPE

    clear_mock.return_value = ClearUserAvailabilityResult(
        availability=UserAvailabilitySnapshot(user_id=222),
        scope=AvailabilityClearScope.SPECIAL,
        weekly_windows_deleted=0,
        overrides_deleted=2,
        profile_deleted=True,
    )
    clear_res = await actions.clear_user_availability(user=222, scope="special", ctx=ctx)
    assert isinstance(clear_res, ClearUserAvailabilityResult)
    assert clear_res.cleared_anything is True

    # Sweep expired overrides
    sweep_mock.return_value = DeleteExpiredAvailabilityOverridesResult(
        overrides_deleted=3,
        profiles_deleted=1,
        affected_user_ids=(222,),
    )
    sweep_res = await actions.sweep_expired_special_availability(now=t0)
    assert sweep_res.overrides_deleted == 3
    sweep_mock.assert_awaited_once_with(cutoff_date=date(2026, 12, 8))

    await collector.flush_once()
    counters, _, _ = flush_mock.await_args.args
    counter_map = {(c.server_id, c.metric_key): (c.delta, c.user_type) for c in counters}
    assert counter_map[(111, MetricName.USER_AVAILABILITY_SPECIAL_UPSERTED)] == (1, MetricUserType.UNKNOWN)
    assert counter_map[(111, MetricName.USER_AVAILABILITY_SPECIAL_MODE_UPDATED)] == (1, MetricUserType.UNKNOWN)
    assert counter_map[(111, MetricName.USER_AVAILABILITY_CLEARED)] == (1, MetricUserType.UNKNOWN)
    assert counter_map[(GLOBAL_METRIC_SERVER_ID, MetricName.USER_AVAILABILITY_OVERRIDES_EXPIRED_SWEPT)] == (
        3,
        MetricUserType.SYSTEM,
    )


async def test_per_user_lock_serializes_concurrent_availability_mutations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    t0 = datetime(2026, 12, 10, 18, 0, tzinfo=UTC)
    monkeypatch.setattr(
        actions,
        "get_user_settings",
        AsyncMock(return_value=UserSettings(user_id=222, timezone="UTC")),
    )

    active = 0
    max_concurrent = 0

    async def _slow_replace(*, user_id: int, windows, curr_time: datetime) -> ReplaceWeeklyAvailabilityResult:
        nonlocal active, max_concurrent
        del windows, curr_time
        active += 1
        max_concurrent = max(max_concurrent, active)
        await asyncio.sleep(0.02)
        active -= 1
        return ReplaceWeeklyAvailabilityResult(availability=UserAvailabilitySnapshot(user_id=user_id), changed=False)

    monkeypatch.setattr(actions.data_mutations, "replace_weekly_availability", _slow_replace)
    locks: KeyedAsyncLock[int] = KeyedAsyncLock()

    await asyncio.gather(
        actions.replace_weekly_availability(user=222, raw_text="Mon 6-7pm", now=t0, locks=locks),
        actions.replace_weekly_availability(user=222, raw_text="Tue 6-7pm", now=t0, locks=locks),
    )
    assert max_concurrent == 1
