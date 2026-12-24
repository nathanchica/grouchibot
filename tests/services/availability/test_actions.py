import asyncio
import dataclasses
import logging
from datetime import UTC, date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from data.availability.constants import AvailabilityClearScope, AvailabilityOverrideMode
from data.availability.types import (
    AvailabilityOverride,
    ClearUserAvailabilityResult,
    DeleteExpiredAvailabilityOverridesResult,
    OverrideAvailabilityWindow,
    ReplaceAvailabilityOverridesResult,
    ReplaceWeeklyAvailabilityResult,
    SetUserAvailabilityPausedResult,
    UserAvailabilitySnapshot,
    WeeklyAvailabilityWindow,
)
from data.common.errors import (
    UserAvailabilityOverrideCapacityError,
    UserAvailabilityOverrideSpanError,
    UserTimezoneRequiredError,
)
from data.metrics.constants import GLOBAL_METRIC_SERVER_ID, MetricName, MetricUserType
from data.metrics.types import FlushUsageMetricsResult
from data.server_config.models import ServerConfig
from data.user_settings.models import UserSettings
from services.availability import actions
from services.availability.errors import (
    AvailabilityError,
    AvailabilityErrorCode,
    AvailabilityErrorContext,
    AvailabilityParseIssueCode,
)
from services.availability.types import (
    AvailabilityPauseOutcome,
    LocalAvailabilityWindow,
    PreparedSpecialAvailability,
    PreparedWeeklyAvailability,
    ProjectedDisplayDay,
    ProjectedDisplayWindow,
    UserAvailabilityState,
    UtcAvailabilityInterval,
)
from services.context import GuildContext
from services.errors import AdminPermissionError, CommonErrorCode
from utils.lock import KeyedAsyncLock
from utils.metrics import MetricsCollector, set_metrics_collector
from utils.timezone import get_timezone_info


def test_availability_error_constructors_and_dtos() -> None:
    guild_err = AvailabilityError.guild_only()
    assert guild_err.code is CommonErrorCode.GUILD_ONLY
    assert guild_err.context == AvailabilityErrorContext()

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
    assert dataclasses.is_dataclass(disp_day)


async def test_load_user_availability_and_effective_view(monkeypatch: pytest.MonkeyPatch) -> None:
    curr_time = datetime(2026, 12, 10, 18, 0, tzinfo=UTC)  # 10:00 AM PST
    get_settings_mock = AsyncMock()
    get_avail_mock = AsyncMock()
    monkeypatch.setattr(actions, "get_user_settings", get_settings_mock)
    monkeypatch.setattr(actions, "get_user_availability", get_avail_mock)

    # Unset timezone returns empty active overrides and None timezone_info
    get_settings_mock.return_value = UserSettings(user_id=222, timezone=None)
    get_avail_mock.return_value = UserAvailabilitySnapshot(user_id=222)
    unset_state = await actions.load_user_availability(user=222, curr_time=curr_time)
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
        updated_at=curr_time,
        weekly_windows=weekly,
        overrides=(expired_ov, future_ov),
    )
    state = await actions.load_user_availability(user=222, curr_time=curr_time)
    assert isinstance(state, UserAvailabilityState)
    assert state.has_timezone is True
    assert state.has_weekly_windows is True
    assert state.has_active_overrides is True
    assert state.active_overrides == (future_ov,)
    assert state.total_weekly_minutes == 300
    assert state.is_paused is False

    # Boolean and bot targets rejected
    with pytest.raises(TypeError, match="not bool"):
        await actions.load_availability_view(target_user=True, curr_time=curr_time)

    with pytest.raises(AvailabilityError) as bot_exc:
        await actions.load_availability_view(
            target_user=MagicMock(spec=discord.Member, id=999, bot=True, system=False),
            curr_time=curr_time,
        )
    assert bot_exc.value.code is AvailabilityErrorCode.BOT_TARGET

    # Self view reuses target settings (single settings call), populates owner_state, and renders in LA timezone
    get_settings_mock.reset_mock()
    self_view = await actions.load_availability_view(target_user=222, viewer_user=222, curr_time=curr_time)
    assert get_settings_mock.await_count == 1
    assert self_view.is_self is True
    assert self_view.forced_utc is False
    assert self_view.display_timezone.iana == "America/Los_Angeles"
    assert self_view.viewer_has_timezone is True
    assert self_view.owner_state == state
    assert len(self_view.effective_days) == 7
    assert self_view.further_special_days == (
        ProjectedDisplayDay(
            display_date=date(2026, 12, 18),
            windows=(ProjectedDisplayWindow(780, 900), ProjectedDisplayWindow(1080, 1380)),
            is_special=True,
        ),
    )

    # Other viewer without timezone falls back to UTC (viewer_has_timezone=False, forced_utc=False, owner_state=None)
    async def _settings_by_user(*, user_id: int, use_cache: bool = True) -> UserSettings:
        del use_cache
        return UserSettings(user_id=user_id, timezone="America/Los_Angeles" if user_id == 222 else None)

    get_settings_mock.side_effect = _settings_by_user
    other_no_tz = await actions.load_availability_view(target_user=222, viewer_user=333, curr_time=curr_time)
    assert other_no_tz.is_self is False
    assert other_no_tz.forced_utc is False
    assert other_no_tz.display_timezone.iana == "UTC"
    assert other_no_tz.viewer_has_timezone is False
    assert other_no_tz.owner_state is None

    # force_utc=True ignores viewer timezone, sets forced_utc=True, and still populates owner_state for self
    forced_utc = await actions.load_availability_view(
        target_user=222, viewer_user=222, force_utc=True, curr_time=curr_time
    )
    assert forced_utc.forced_utc is True
    assert forced_utc.display_timezone.iana == "UTC"
    assert forced_utc.viewer_has_timezone is False
    assert forced_utc.target_is_paused is False
    assert forced_utc.owner_state == state

    # Paused active profile still projects effective and further special days, marks target_is_paused=True,
    # and populates owner_state for self.
    get_avail_mock.return_value = UserAvailabilitySnapshot(
        user_id=222,
        updated_at=curr_time,
        weekly_windows=weekly,
        overrides=(future_ov,),
        is_paused=True,
    )
    proj_spy = MagicMock(wraps=actions.project_effective_display_days)
    monkeypatch.setattr(actions, "project_effective_display_days", proj_spy)
    paused_view = await actions.load_availability_view(target_user=222, viewer_user=222, curr_time=curr_time)
    assert paused_view.target_has_availability is True
    assert paused_view.target_is_paused is True
    assert len(paused_view.effective_days) == 7
    assert paused_view.further_special_days == (
        ProjectedDisplayDay(
            display_date=date(2026, 12, 18),
            windows=(ProjectedDisplayWindow(780, 900), ProjectedDisplayWindow(1080, 1380)),
            is_special=True,
        ),
    )
    assert paused_view.owner_state is not None
    assert paused_view.owner_state.is_paused is True
    assert paused_view.owner_state.timezone_info is not None
    assert paused_view.owner_state.timezone_info.iana == "America/Los_Angeles"
    proj_spy.assert_called_once()

    # Paused profile for another viewer still projects schedule and leaves owner_state as None
    paused_other_view = await actions.load_availability_view(target_user=222, viewer_user=333, curr_time=curr_time)
    assert paused_other_view.is_self is False
    assert paused_other_view.target_is_paused is True
    assert len(paused_other_view.effective_days) == 7
    assert paused_other_view.owner_state is None

    # Paused profile with only expired overrides is treated as not set
    # (target_has_availability=False, target_is_paused=False)
    get_avail_mock.return_value = UserAvailabilitySnapshot(
        user_id=222,
        updated_at=curr_time,
        weekly_windows=(),
        overrides=(expired_ov,),
        is_paused=True,
    )
    expired_only_view = await actions.load_availability_view(target_user=222, viewer_user=333, curr_time=curr_time)
    assert expired_only_view.target_has_availability is False
    assert expired_only_view.target_is_paused is False
    assert expired_only_view.owner_state is None

    # No-timezone/no-availability self branch still populates owner_state
    get_settings_mock.side_effect = None
    get_settings_mock.return_value = UserSettings(user_id=222, timezone=None)
    get_avail_mock.return_value = UserAvailabilitySnapshot(user_id=222)
    empty_self_view = await actions.load_availability_view(target_user=222, viewer_user=222, curr_time=curr_time)
    assert empty_self_view.is_self is True
    assert empty_self_view.target_has_timezone is False
    assert empty_self_view.target_has_availability is False
    assert empty_self_view.owner_state == unset_state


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
        await actions.prepare_replace_weekly_availability(user=222, raw_text="Mon 6-11pm", curr_time=t0)
    assert tz_weekly_exc.value.code is AvailabilityErrorCode.TIMEZONE_REQUIRED
    with pytest.raises(AvailabilityError) as tz_special_exc:
        await actions.prepare_replace_special_availability(user=222, raw_text="Dec 24 off", curr_time=t0)
    assert tz_special_exc.value.code is AvailabilityErrorCode.TIMEZONE_REQUIRED
    replace_weekly_mock.assert_not_awaited()
    replace_special_mock.assert_not_awaited()

    get_settings_mock.return_value = UserSettings(user_id=222, timezone="America/Los_Angeles")
    # Invalid syntax rejects without DB write
    with pytest.raises(AvailabilityError) as parse_weekly_exc:
        await actions.prepare_replace_weekly_availability(user=222, raw_text="Funday 6-11pm", curr_time=t0)
    assert parse_weekly_exc.value.code is AvailabilityErrorCode.INVALID_SCHEDULE
    with pytest.raises(AvailabilityError) as parse_special_exc:
        await actions.prepare_replace_special_availability(user=222, raw_text="Dec 24", curr_time=t0)
    assert parse_special_exc.value.code is AvailabilityErrorCode.INVALID_SCHEDULE
    replace_weekly_mock.assert_not_awaited()
    replace_special_mock.assert_not_awaited()

    # Prepare weekly (populated and blank clear) does not write DB or emit metrics
    ctx = GuildContext(guild_id=111, curr_time=t0)
    prepared_weekly = await actions.prepare_replace_weekly_availability(
        user=222,
        raw_text="Mon 6-11pm",
        ctx=ctx,
    )
    assert isinstance(prepared_weekly, PreparedWeeklyAvailability)
    assert prepared_weekly.weekly_windows == (LocalAvailabilityWindow(0, 1080, 1380),)
    assert prepared_weekly.total_weekly_minutes == 300
    assert prepared_weekly.timezone_info.iana == "America/Los_Angeles"

    prepared_weekly_clear = await actions.prepare_replace_weekly_availability(user=222, raw_text="   ", curr_time=t0)
    assert prepared_weekly_clear.weekly_windows == ()
    assert prepared_weekly_clear.total_weekly_minutes == 0

    # Prepare special (`now for 2h` at 10:00 PST -> 600..720 on Dec 10, blank -> empty)
    prepared_special = await actions.prepare_replace_special_availability(
        user=222,
        raw_text="now for 2h",
        curr_time=t0,
    )
    assert isinstance(prepared_special, PreparedSpecialAvailability)
    expected_ov = AvailabilityOverride(
        date(2026, 12, 10),
        AvailabilityOverrideMode.ADD,
        (OverrideAvailabilityWindow(600, 720),),
    )
    assert prepared_special.overrides == (expected_ov,)

    prepared_special_clear = await actions.prepare_replace_special_availability(user=222, raw_text="", curr_time=t0)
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

    # Save prepared special commits exact prepared overrides even if `curr_time` advances past midnight
    replace_special_mock.return_value = ReplaceAvailabilityOverridesResult(
        availability=UserAvailabilitySnapshot(user_id=222, overrides=(expected_ov,)),
        changed=True,
    )
    special_res = await actions.save_prepared_special_availability(
        user=222,
        prepared=prepared_special,
        curr_time=t_later,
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
        await actions.save_prepared_weekly_availability(user=222, prepared=prepared_weekly, curr_time=t0)
    assert commit_tz_exc.value.code is AvailabilityErrorCode.TIMEZONE_REQUIRED

    replace_special_mock.side_effect = UserAvailabilityOverrideCapacityError(
        max_overrides=60,
        current_count=0,
        requested_count=61,
    )
    with pytest.raises(AvailabilityError) as commit_cap_exc:
        await actions.save_prepared_special_availability(user=222, prepared=prepared_special, curr_time=t0)
    assert commit_cap_exc.value.code is AvailabilityErrorCode.OVERRIDE_CAPACITY_REACHED

    replace_special_mock.side_effect = UserAvailabilityOverrideSpanError(override_date=date(2026, 12, 18), merged=True)
    with pytest.raises(AvailabilityError) as span_exc:
        await actions.save_prepared_special_availability(user=222, prepared=prepared_special, curr_time=t0)
    assert span_exc.value.code is AvailabilityErrorCode.INVALID_SCHEDULE
    assert span_exc.value.context.issues[0].code is AvailabilityParseIssueCode.OVERRIDE_SPAN_EXCEEDS_24H
    assert span_exc.value.context.issues[0].resolved_date == date(2026, 12, 18)

    await collector.flush_once()
    assert flush_mock.await_args is not None
    counters, _, _ = flush_mock.await_args.args
    counter_map = {(c.server_id, c.metric_key): (c.delta, c.user_type) for c in counters}
    assert counter_map[(111, MetricName.USER_AVAILABILITY_WEEKLY_UPDATED)] == (1, MetricUserType.UNKNOWN)
    assert counter_map[(GLOBAL_METRIC_SERVER_ID, MetricName.USER_AVAILABILITY_SPECIAL_UPDATED)] == (
        1,
        MetricUserType.REGULAR,
    )


async def test_clear_and_sweep_actions(monkeypatch: pytest.MonkeyPatch) -> None:
    t0 = datetime(2026, 12, 10, 18, 0, tzinfo=UTC)  # 2026-12-10 10:00 PST
    flush_mock = AsyncMock(return_value=FlushUsageMetricsResult(0, 0))
    collector = MetricsCollector(flush_fn=flush_mock, now_fn=lambda: t0)
    set_metrics_collector(collector)

    clear_mock = AsyncMock()
    sweep_mock = AsyncMock()
    monkeypatch.setattr(actions.data_mutations, "clear_user_availability", clear_mock)
    monkeypatch.setattr(actions.data_mutations, "delete_expired_availability_overrides", sweep_mock)

    ctx = GuildContext(guild_id=111, curr_time=t0)

    # Clear scope validation & happy path
    with pytest.raises(AvailabilityError) as bad_scope_exc:
        await actions.clear_user_availability(user=222, scope="invalid", curr_time=t0)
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
    sweep_res = await actions.sweep_expired_special_availability(curr_time=t0)
    assert sweep_res.overrides_deleted == 3
    sweep_mock.assert_awaited_once_with(cutoff_date=date(2026, 12, 8))

    await collector.flush_once()
    assert flush_mock.await_args is not None
    counters, _, _ = flush_mock.await_args.args
    counter_map = {(c.server_id, c.metric_key): (c.delta, c.user_type) for c in counters}
    assert counter_map[(111, MetricName.USER_AVAILABILITY_CLEARED)] == (1, MetricUserType.UNKNOWN)
    assert counter_map[(GLOBAL_METRIC_SERVER_ID, MetricName.USER_AVAILABILITY_OVERRIDES_EXPIRED_SWEPT)] == (
        3,
        MetricUserType.SYSTEM,
    )


async def test_per_user_lock_serializes_concurrent_availability_mutations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    t0 = datetime(2026, 12, 10, 18, 0, tzinfo=UTC)
    tz_info = get_timezone_info(iana="UTC", curr_time=t0)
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
    prepared_mon = PreparedWeeklyAvailability(
        timezone_info=tz_info,
        weekly_windows=(LocalAvailabilityWindow(0, 1080, 1140),),
        total_weekly_minutes=60,
    )
    prepared_tue = PreparedWeeklyAvailability(
        timezone_info=tz_info,
        weekly_windows=(LocalAvailabilityWindow(1, 1080, 1140),),
        total_weekly_minutes=60,
    )

    await asyncio.gather(
        actions.save_prepared_weekly_availability(user=222, prepared=prepared_mon, curr_time=t0, locks=locks),
        actions.save_prepared_weekly_availability(user=222, prepared=prepared_tue, curr_time=t0, locks=locks),
    )
    assert max_concurrent == 1


def _make_guild_member(*, user_id: int, guild_id: int = 111, is_admin: bool = False, bot: bool = False) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.guild = MagicMock(spec=discord.Guild)
    member.guild.id = guild_id
    member.bot = bot
    member.system = False
    member.roles = []
    perms = discord.Permissions(administrator=is_admin)
    member.guild_permissions = perms
    return member


async def test_pause_and_unpause_user_availability_self_admin_and_locks(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    t0 = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
    flush_mock = AsyncMock(return_value=FlushUsageMetricsResult(0, 0))
    collector = MetricsCollector(flush_fn=flush_mock, now_fn=lambda: t0)
    set_metrics_collector(collector)

    get_settings_mock = AsyncMock(return_value=UserSettings(user_id=222, timezone=None))
    get_avail_mock = AsyncMock(return_value=UserAvailabilitySnapshot(user_id=222))
    set_paused_mock = AsyncMock()
    clear_mock = AsyncMock()
    monkeypatch.setattr(actions, "get_user_settings", get_settings_mock)
    monkeypatch.setattr(actions, "get_user_availability", get_avail_mock)
    monkeypatch.setattr(actions.data_mutations, "set_user_availability_paused", set_paused_mock)
    monkeypatch.setattr(actions.data_mutations, "clear_user_availability", clear_mock)

    # Self without timezone or availability -> NO_AVAILABILITY without touching DB pause mutation
    no_tz_res = await actions.pause_user_availability(user=222, curr_time=t0)
    assert no_tz_res.outcome is AvailabilityPauseOutcome.NO_AVAILABILITY
    assert no_tz_res.changed is False
    assert no_tz_res.is_paused is False
    set_paused_mock.assert_not_awaited()
    clear_mock.assert_not_awaited()

    # Expired-only overrides -> prunes stale rows and returns NO_AVAILABILITY
    get_settings_mock.return_value = UserSettings(user_id=222, timezone="UTC")
    get_avail_mock.return_value = UserAvailabilitySnapshot(
        user_id=222,
        updated_at=t0,
        overrides=(AvailabilityOverride(date(2026, 12, 9), AvailabilityOverrideMode.REPLACE, ()),),
        is_paused=True,
    )
    expired_res = await actions.pause_user_availability(user=222, curr_time=t0)
    assert expired_res.outcome is AvailabilityPauseOutcome.NO_AVAILABILITY
    clear_mock.assert_awaited_once_with(user_id=222, curr_time=t0, scope=AvailabilityClearScope.ALL)
    set_paused_mock.assert_not_awaited()

    # Active schedule: pause -> PAUSED, pause again -> ALREADY_PAUSED, unpause -> UNPAUSED, unpause again -> NOT_PAUSED
    weekly = (WeeklyAvailabilityWindow(day_of_week=0, start_minute=1080, end_minute=1380),)
    unpaused_snap = UserAvailabilitySnapshot(user_id=222, updated_at=t0, weekly_windows=weekly, is_paused=False)
    paused_snap = UserAvailabilitySnapshot(user_id=222, updated_at=t0, weekly_windows=weekly, is_paused=True)
    get_avail_mock.return_value = unpaused_snap

    set_paused_mock.return_value = SetUserAvailabilityPausedResult(
        availability=paused_snap,
        changed=True,
        has_profile=True,
    )
    ctx = GuildContext(guild_id=111, curr_time=t0)
    self_member = _make_guild_member(user_id=222, is_admin=False)
    # Passing user=actor skips admin check cleanly
    auth_spy = AsyncMock()
    monkeypatch.setattr(actions, "authorize_server_admin", auth_spy)

    paused_res = await actions.pause_user_availability(user=self_member, actor=self_member, ctx=ctx)
    assert paused_res.outcome is AvailabilityPauseOutcome.PAUSED
    assert paused_res.changed is True
    assert paused_res.is_paused is True
    auth_spy.assert_not_awaited()

    get_avail_mock.return_value = paused_snap
    set_paused_mock.return_value = SetUserAvailabilityPausedResult(
        availability=paused_snap,
        changed=False,
        has_profile=True,
    )
    already_paused_res = await actions.pause_user_availability(user=self_member, actor=self_member, ctx=ctx)
    assert already_paused_res.outcome is AvailabilityPauseOutcome.ALREADY_PAUSED
    assert already_paused_res.changed is False
    assert already_paused_res.is_paused is True

    set_paused_mock.return_value = SetUserAvailabilityPausedResult(
        availability=unpaused_snap,
        changed=True,
        has_profile=True,
    )
    unpaused_res = await actions.unpause_user_availability(user=self_member, actor=self_member, ctx=ctx)
    assert unpaused_res.outcome is AvailabilityPauseOutcome.UNPAUSED
    assert unpaused_res.changed is True
    assert unpaused_res.is_paused is False

    get_avail_mock.return_value = unpaused_snap
    set_paused_mock.return_value = SetUserAvailabilityPausedResult(
        availability=unpaused_snap,
        changed=False,
        has_profile=True,
    )
    not_paused_res = await actions.unpause_user_availability(user=self_member, actor=self_member, ctx=ctx)
    assert not_paused_res.outcome is AvailabilityPauseOutcome.NOT_PAUSED
    assert not_paused_res.changed is False

    # Defensive has_profile=False
    set_paused_mock.return_value = SetUserAvailabilityPausedResult(
        availability=UserAvailabilitySnapshot(user_id=222),
        changed=False,
        has_profile=False,
    )
    defensive_res = await actions.pause_user_availability(user=222, curr_time=t0)
    assert defensive_res.outcome is AvailabilityPauseOutcome.NO_AVAILABILITY

    # Admin moderation checks: missing ctx -> GUILD_ONLY, non-admin -> AdminPermissionError,
    # non-member/wrong-guild -> MEMBER_NOT_FOUND, bot -> BOT_TARGET, authorized admin -> success + audit log
    target_member = _make_guild_member(user_id=333, guild_id=111)
    admin_member = _make_guild_member(user_id=999, guild_id=111, is_admin=True)
    non_admin_member = _make_guild_member(user_id=888, guild_id=111, is_admin=False)

    with pytest.raises(AvailabilityError) as guild_exc:
        await actions.pause_user_availability(user=target_member, actor=admin_member, ctx=None, curr_time=t0)
    assert guild_exc.value.code is CommonErrorCode.GUILD_ONLY

    # Use real authorize_server_admin backed by get_server_config
    from services import common as services_common

    monkeypatch.setattr(actions, "authorize_server_admin", services_common.authorize_server_admin)
    monkeypatch.setattr(services_common, "get_server_config", AsyncMock(return_value=ServerConfig(server_id=111)))

    with pytest.raises(AdminPermissionError):
        await actions.pause_user_availability(user=target_member, actor=non_admin_member, ctx=ctx)

    with pytest.raises(AvailabilityError) as missing_member_exc:
        await actions.pause_user_availability(user=333, actor=admin_member, ctx=ctx)
    assert missing_member_exc.value.code is AvailabilityErrorCode.MEMBER_NOT_FOUND

    wrong_guild_member = _make_guild_member(user_id=333, guild_id=999)
    with pytest.raises(AvailabilityError) as wrong_guild_exc:
        await actions.pause_user_availability(user=wrong_guild_member, actor=admin_member, ctx=ctx)
    assert wrong_guild_exc.value.code is AvailabilityErrorCode.MEMBER_NOT_FOUND

    bot_member = _make_guild_member(user_id=444, guild_id=111, bot=True)
    with pytest.raises(AvailabilityError) as bot_exc:
        await actions.pause_user_availability(user=bot_member, actor=admin_member, ctx=ctx)
    assert bot_exc.value.code is AvailabilityErrorCode.BOT_TARGET

    get_settings_mock.return_value = UserSettings(user_id=333, timezone="UTC")
    target_unpaused = UserAvailabilitySnapshot(user_id=333, updated_at=t0, weekly_windows=weekly, is_paused=False)
    target_paused = UserAvailabilitySnapshot(user_id=333, updated_at=t0, weekly_windows=weekly, is_paused=True)
    get_avail_mock.return_value = target_unpaused
    set_paused_mock.return_value = SetUserAvailabilityPausedResult(
        availability=target_paused,
        changed=True,
        has_profile=True,
    )
    with caplog.at_level(logging.INFO, logger="services.availability.actions"):
        admin_res = await actions.pause_user_availability(user=target_member, actor=admin_member, ctx=ctx)
    assert admin_res.outcome is AvailabilityPauseOutcome.PAUSED
    assert any("Admin 999 paused availability for user 333 in server 111" in rec.message for rec in caplog.records)

    await collector.flush_once()
    assert flush_mock.await_args is not None
    counters, _, _ = flush_mock.await_args.args
    counter_map = {(c.server_id, c.metric_key, c.user_type): c.delta for c in counters}
    assert counter_map == {
        (111, MetricName.USER_AVAILABILITY_PAUSED, MetricUserType.REGULAR): 1,
        (111, MetricName.USER_AVAILABILITY_PAUSED, MetricUserType.ADMIN): 1,
        (111, MetricName.USER_AVAILABILITY_UNPAUSED, MetricUserType.REGULAR): 1,
    }

    # Per-user lock serialization for concurrent pause/unpause calls
    active = 0
    max_concurrent = 0

    async def _slow_set_paused(
        *, user_id: int, is_paused: bool, curr_time: datetime
    ) -> SetUserAvailabilityPausedResult:
        nonlocal active, max_concurrent
        del curr_time
        active += 1
        max_concurrent = max(max_concurrent, active)
        await asyncio.sleep(0.02)
        active -= 1
        return SetUserAvailabilityPausedResult(
            availability=UserAvailabilitySnapshot(user_id=user_id, weekly_windows=weekly, is_paused=is_paused),
            changed=True,
            has_profile=True,
        )

    monkeypatch.setattr(actions.data_mutations, "set_user_availability_paused", _slow_set_paused)
    locks: KeyedAsyncLock[int] = KeyedAsyncLock()
    await asyncio.gather(
        actions.pause_user_availability(user=222, curr_time=t0, locks=locks),
        actions.unpause_user_availability(user=222, curr_time=t0, locks=locks),
    )
    assert max_concurrent == 1


async def test_pause_and_unpause_verify_target_member_via_rest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from services import common as services_common

    t0 = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
    weekly = (WeeklyAvailabilityWindow(day_of_week=0, start_minute=1080, end_minute=1380),)
    admin_member = _make_guild_member(user_id=999, guild_id=111, is_admin=True)
    fresh_target = _make_guild_member(user_id=333, guild_id=111)
    stale_target = _make_guild_member(user_id=333, guild_id=111)

    guild = MagicMock(spec=discord.Guild)
    guild.id = 111
    guild.fetch_member = AsyncMock(return_value=fresh_target)
    ctx = GuildContext(guild_id=111, guild=guild, curr_time=t0)

    monkeypatch.setattr(actions, "authorize_server_admin", services_common.authorize_server_admin)
    monkeypatch.setattr(services_common, "get_server_config", AsyncMock(return_value=ServerConfig(server_id=111)))
    monkeypatch.setattr(actions, "get_user_settings", AsyncMock(return_value=UserSettings(user_id=333, timezone="UTC")))
    monkeypatch.setattr(
        actions,
        "get_user_availability",
        AsyncMock(return_value=UserAvailabilitySnapshot(user_id=333, updated_at=t0, weekly_windows=weekly)),
    )
    set_paused_mock = AsyncMock(
        return_value=SetUserAvailabilityPausedResult(
            availability=UserAvailabilitySnapshot(user_id=333, updated_at=t0, weekly_windows=weekly, is_paused=True),
            changed=True,
            has_profile=True,
        )
    )
    monkeypatch.setattr(actions.data_mutations, "set_user_availability_paused", set_paused_mock)

    # REST verification happy path succeeds when fetch_member finds the target in the guild.
    res = await actions.pause_user_availability(
        user=stale_target,
        actor=admin_member,
        ctx=ctx,
        verify_target_member=True,
    )
    assert res.outcome is AvailabilityPauseOutcome.PAUSED
    guild.fetch_member.assert_awaited_once_with(333)

    # Member who left or was kicked raises MEMBER_NOT_FOUND before mutating DB.
    set_paused_mock.reset_mock()
    guild.fetch_member.side_effect = discord.NotFound(MagicMock(status=404, reason="Not Found"), "Unknown Member")
    with pytest.raises(AvailabilityError) as left_exc:
        await actions.unpause_user_availability(
            user=stale_target,
            actor=admin_member,
            ctx=ctx,
            verify_target_member=True,
        )
    assert left_exc.value.code is AvailabilityErrorCode.MEMBER_NOT_FOUND
    set_paused_mock.assert_not_awaited()

    # Missing guild object fails closed with MEMBER_NOT_FOUND when verify_target_member=True.
    no_guild_ctx = GuildContext(guild_id=111, guild=None, curr_time=t0)
    with pytest.raises(AvailabilityError) as no_guild_exc:
        await actions.pause_user_availability(
            user=stale_target,
            actor=admin_member,
            ctx=no_guild_ctx,
            verify_target_member=True,
        )
    assert no_guild_exc.value.code is AvailabilityErrorCode.MEMBER_NOT_FOUND
    set_paused_mock.assert_not_awaited()

    # REST-fetched bot account raises BOT_TARGET.
    bot_target = _make_guild_member(user_id=333, guild_id=111, bot=True)
    guild.fetch_member.side_effect = None
    guild.fetch_member.return_value = bot_target
    with pytest.raises(AvailabilityError) as bot_exc:
        await actions.pause_user_availability(
            user=stale_target,
            actor=admin_member,
            ctx=ctx,
            verify_target_member=True,
        )
    assert bot_exc.value.code is AvailabilityErrorCode.BOT_TARGET
    set_paused_mock.assert_not_awaited()

    # Chunked guild trusts get_member without calling fetch_member (both hit and miss).
    guild.chunked = True
    guild.get_member = MagicMock(return_value=fresh_target)
    guild.fetch_member.reset_mock()
    guild.fetch_member.side_effect = None
    res_chunked = await actions.pause_user_availability(
        user=stale_target,
        actor=admin_member,
        ctx=ctx,
        verify_target_member=True,
    )
    assert res_chunked.outcome is AvailabilityPauseOutcome.PAUSED
    guild.fetch_member.assert_not_awaited()

    guild.get_member = MagicMock(return_value=None)
    with pytest.raises(AvailabilityError) as chunked_left_exc:
        await actions.unpause_user_availability(
            user=stale_target,
            actor=admin_member,
            ctx=ctx,
            verify_target_member=True,
        )
    assert chunked_left_exc.value.code is AvailabilityErrorCode.MEMBER_NOT_FOUND
    guild.fetch_member.assert_not_awaited()
    guild.chunked = False

    # Self-toggle skips REST fetch even if verify_target_member=True.
    guild.fetch_member.reset_mock()
    monkeypatch.setattr(actions, "get_user_settings", AsyncMock(return_value=UserSettings(user_id=999, timezone="UTC")))
    monkeypatch.setattr(
        actions,
        "get_user_availability",
        AsyncMock(return_value=UserAvailabilitySnapshot(user_id=999, updated_at=t0, weekly_windows=weekly)),
    )
    await actions.pause_user_availability(
        user=admin_member,
        actor=admin_member,
        ctx=ctx,
        verify_target_member=True,
    )
    guild.fetch_member.assert_not_awaited()


async def test_availability_mutations_notify_rotation_hooks_only_when_changed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from services.rotation_hooks import register_rotation_hook_listeners

    t0 = datetime(2026, 12, 10, 18, 0, tzinfo=UTC)
    events: list[tuple[int, int | None]] = []
    register_rotation_hook_listeners(on_user_updated=lambda uid, sid: events.append((uid, sid)))

    weekly = (WeeklyAvailabilityWindow(day_of_week=1, start_minute=600, end_minute=720),)
    tz_info = get_timezone_info(iana="UTC", curr_time=t0)
    monkeypatch.setattr(actions, "get_user_settings", AsyncMock(return_value=UserSettings(user_id=222, timezone="UTC")))
    monkeypatch.setattr(
        actions,
        "get_user_availability",
        AsyncMock(return_value=UserAvailabilitySnapshot(user_id=222, weekly_windows=weekly)),
    )

    # Weekly save: changed=True fires, changed=False does not.
    monkeypatch.setattr(
        actions.data_mutations,
        "replace_weekly_availability",
        AsyncMock(
            side_effect=[
                ReplaceWeeklyAvailabilityResult(
                    availability=UserAvailabilitySnapshot(user_id=222, weekly_windows=weekly),
                    changed=True,
                ),
                ReplaceWeeklyAvailabilityResult(
                    availability=UserAvailabilitySnapshot(user_id=222, weekly_windows=weekly),
                    changed=False,
                ),
            ]
        ),
    )
    prep_weekly = PreparedWeeklyAvailability(
        timezone_info=tz_info,
        weekly_windows=(LocalAvailabilityWindow(1, 600, 720),),
        total_weekly_minutes=120,
    )
    await actions.save_prepared_weekly_availability(user=222, prepared=prep_weekly, curr_time=t0)
    await actions.save_prepared_weekly_availability(user=222, prepared=prep_weekly, curr_time=t0)
    assert events == [(222, None)]

    # Special override save: changed=True fires, changed=False does not.
    ov = (AvailabilityOverride(date(2026, 12, 15), AvailabilityOverrideMode.REPLACE, ()),)
    monkeypatch.setattr(
        actions.data_mutations,
        "replace_availability_overrides",
        AsyncMock(
            side_effect=[
                ReplaceAvailabilityOverridesResult(
                    availability=UserAvailabilitySnapshot(user_id=222, overrides=ov),
                    changed=True,
                ),
                ReplaceAvailabilityOverridesResult(
                    availability=UserAvailabilitySnapshot(user_id=222, overrides=ov),
                    changed=False,
                ),
            ]
        ),
    )
    prep_special = PreparedSpecialAvailability(timezone_info=tz_info, overrides=ov)
    await actions.save_prepared_special_availability(user=222, prepared=prep_special, curr_time=t0)
    await actions.save_prepared_special_availability(user=222, prepared=prep_special, curr_time=t0)
    assert events == [(222, None), (222, None)]

    # Clear availability: cleared_anything=True fires, cleared_anything=False does not.
    monkeypatch.setattr(
        actions.data_mutations,
        "clear_user_availability",
        AsyncMock(
            side_effect=[
                ClearUserAvailabilityResult(
                    availability=UserAvailabilitySnapshot(user_id=222),
                    scope=AvailabilityClearScope.ALL,
                    weekly_windows_deleted=1,
                    overrides_deleted=0,
                    profile_deleted=True,
                ),
                ClearUserAvailabilityResult(
                    availability=UserAvailabilitySnapshot(user_id=222),
                    scope=AvailabilityClearScope.ALL,
                    weekly_windows_deleted=0,
                    overrides_deleted=0,
                    profile_deleted=False,
                ),
            ]
        ),
    )
    await actions.clear_user_availability(user=222, curr_time=t0)
    await actions.clear_user_availability(user=222, curr_time=t0)
    assert events == [(222, None), (222, None), (222, None)]

    # Pause/unpause: changed=True fires (including admin pause notifying target owner_user_id); no-op does not.
    monkeypatch.setattr(
        actions.data_mutations,
        "set_user_availability_paused",
        AsyncMock(
            side_effect=[
                SetUserAvailabilityPausedResult(
                    availability=UserAvailabilitySnapshot(user_id=222, weekly_windows=weekly, is_paused=True),
                    changed=True,
                    has_profile=True,
                ),
                SetUserAvailabilityPausedResult(
                    availability=UserAvailabilitySnapshot(user_id=222, weekly_windows=weekly, is_paused=True),
                    changed=False,
                    has_profile=True,
                ),
                SetUserAvailabilityPausedResult(
                    availability=UserAvailabilitySnapshot(user_id=333, weekly_windows=weekly, is_paused=False),
                    changed=True,
                    has_profile=True,
                ),
            ]
        ),
    )
    await actions.pause_user_availability(user=222, curr_time=t0)
    await actions.pause_user_availability(user=222, curr_time=t0)
    admin_ctx = GuildContext(guild_id=111, curr_time=t0)
    admin_member = MagicMock(spec=discord.Member, id=999, bot=False, system=False)
    target_member = MagicMock(spec=discord.Member, id=333, bot=False, system=False)
    target_member.guild = SimpleNamespace(id=111)
    monkeypatch.setattr(actions, "authorize_server_admin", AsyncMock())
    await actions.unpause_user_availability(user=target_member, actor=admin_member, ctx=admin_ctx)
    assert events == [(222, None), (222, None), (222, None), (222, None), (333, None)]
