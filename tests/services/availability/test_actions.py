import asyncio
import dataclasses
from datetime import UTC, date, datetime, timedelta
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
    UserAvailabilitySnapshot,
    WeeklyAvailabilityWindow,
)
from data.classicrank.types import ClassicRankCharacter
from data.common.errors import (
    UserAvailabilityOverrideCapacityError,
    UserAvailabilityOverrideSpanError,
    UserTimezoneRequiredError,
)
from data.metrics.constants import GLOBAL_METRIC_SERVER_ID, MetricName, MetricUserType
from data.metrics.types import FlushUsageMetricsResult
from data.user_characters.models import UserCharacter
from data.user_settings.models import UserSettings
from services.availability import actions
from services.availability.errors import (
    AvailabilityError,
    AvailabilityErrorCode,
    AvailabilityFindTimeReason,
    AvailabilityParseIssueCode,
)
from services.availability.types import (
    AvailableMemberEntry,
    AvailableUserWindow,
    FindAvailableUsersResult,
    LocalAvailabilityWindow,
    PreparedSpecialAvailability,
    PreparedWeeklyAvailability,
    ProjectedDisplayDay,
    ProjectedDisplayWindow,
    UserAvailabilityState,
    UtcAvailabilityInterval,
)
from services.classicrank.errors import ClassicRankError
from services.classicrank.types import (
    ClassicRankBatchLookupResult,
    ClassicRankLookupResult,
    ClassicRankLookupSource,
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

    # Find DTOs validation & frozen immutability
    avail_win = AvailableUserWindow(
        user_id=222,
        available_until_utc=t2,
        remaining=timedelta(hours=2),
        extends_beyond_lookahead=False,
    )
    assert avail_win.available_until_utc.tzinfo == UTC
    with pytest.raises(ValueError, match="positive timedelta"):
        AvailableUserWindow(user_id=222, available_until_utc=t2, remaining=timedelta(0))

    cr_char = ClassicRankCharacter(world="windia", name="grouchi", display_name="grouchi", level=60, fame=10)
    member_entry = AvailableMemberEntry(
        user_id=222,
        display_name="Nate",
        available_until_utc=t2,
        remaining=timedelta(hours=2),
        character_name="grouchi",
        classicrank_character=cr_char,
    )
    assert member_entry.character_level == 60
    assert (
        AvailableMemberEntry(
            user_id=333,
            display_name="Bob",
            available_until_utc=t2,
            remaining=timedelta(hours=2),
        ).character_level
        is None
    )
    with pytest.raises(ValueError, match="positive timedelta"):
        AvailableMemberEntry(user_id=222, display_name="Nate", available_until_utc=t2, remaining=timedelta(seconds=-1))

    find_res = FindAvailableUsersResult(
        guild_id=111,
        target_utc=t1,
        is_now=True,
        lookahead_days=7,
        entries=(member_entry,),
    )
    assert find_res.total_count == 1
    assert find_res.is_empty is False
    assert FindAvailableUsersResult(guild_id=111, target_utc=t1, is_now=True).is_empty is True
    with pytest.raises(ValueError, match="lookahead_days"):
        FindAvailableUsersResult(guild_id=111, target_utc=t1, is_now=True, lookahead_days=0)
    for dto, field_name, val in (
        (avail_win, "user_id", 1),
        (member_entry, "display_name", "X"),
        (find_res, "is_now", False),
    ):
        with pytest.raises(dataclasses.FrozenInstanceError):
            setattr(dto, field_name, val)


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

    replace_special_mock.side_effect = UserAvailabilityOverrideSpanError(override_date=date(2026, 12, 18), merged=True)
    with pytest.raises(AvailabilityError) as span_exc:
        await actions.save_prepared_special_availability(user=222, prepared=prepared_special, now=t0)
    assert span_exc.value.code is AvailabilityErrorCode.INVALID_SCHEDULE
    assert span_exc.value.context.issues[0].code is AvailabilityParseIssueCode.OVERRIDE_SPAN_EXCEEDS_24H
    assert span_exc.value.context.issues[0].resolved_date == date(2026, 12, 18)

    await collector.flush_once()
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

    ctx = GuildContext(guild_id=111, now=t0)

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
    assert counter_map[(111, MetricName.USER_AVAILABILITY_CLEARED)] == (1, MetricUserType.UNKNOWN)
    assert counter_map[(GLOBAL_METRIC_SERVER_ID, MetricName.USER_AVAILABILITY_OVERRIDES_EXPIRED_SWEPT)] == (
        3,
        MetricUserType.SYSTEM,
    )


async def test_per_user_lock_serializes_concurrent_availability_mutations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    t0 = datetime(2026, 12, 10, 18, 0, tzinfo=UTC)
    tz_info = get_timezone_info(iana="UTC", now=t0)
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
        actions.save_prepared_weekly_availability(user=222, prepared=prepared_mon, now=t0, locks=locks),
        actions.save_prepared_weekly_availability(user=222, prepared=prepared_tue, now=t0, locks=locks),
    )
    assert max_concurrent == 1


async def test_find_available_users_prereqs_short_circuits_sorting_and_classicrank_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 12, 10, 18, 0, tzinfo=UTC)  # 10:00 AM PST
    guild = MagicMock(spec=discord.Guild)
    guild.id = 111
    ctx = GuildContext(guild_id=111, guild=guild, now=now)

    # 1. Missing guild & bot -> GUILD_ONLY
    with pytest.raises(AvailabilityError) as no_guild_exc:
        await actions.find_available_users(requester=100, ctx=GuildContext(guild_id=111, now=now))
    assert no_guild_exc.value.code is CommonErrorCode.GUILD_ONLY

    # 2. Missing caller timezone -> TIMEZONE_REQUIRED with action="find" (even when raw_when=None)
    get_settings_mock = AsyncMock(return_value=UserSettings(user_id=100, timezone=None))
    resolve_avail_mock = AsyncMock(return_value=())
    resolve_members_mock = AsyncMock(return_value={})
    get_chars_mock = AsyncMock(return_value={})
    cr_lookup_mock = AsyncMock()
    monkeypatch.setattr(actions, "get_user_settings", get_settings_mock)
    monkeypatch.setattr(actions, "resolve_available_users_at_utc", resolve_avail_mock)
    monkeypatch.setattr(actions, "resolve_guild_member_display_names", resolve_members_mock)
    monkeypatch.setattr(actions, "get_first_user_characters", get_chars_mock)
    monkeypatch.setattr(actions, "lookup_classicrank_characters", cr_lookup_mock)

    with pytest.raises(AvailabilityError) as tz_exc:
        await actions.find_available_users(requester=100, ctx=ctx, raw_when=None)
    assert tz_exc.value.code is AvailabilityErrorCode.TIMEZONE_REQUIRED
    assert tz_exc.value.context.action == "find"
    resolve_avail_mock.assert_not_awaited()

    # 3. Invalid <when> fails before resolve_available_users_at_utc
    get_settings_mock.return_value = UserSettings(user_id=100, timezone="America/Los_Angeles")
    with pytest.raises(AvailabilityError) as bad_when_exc:
        await actions.find_available_users(requester=100, ctx=ctx, raw_when="tomorrow")
    assert bad_when_exc.value.code is AvailabilityErrorCode.INVALID_FIND_TIME
    assert bad_when_exc.value.context.find_reason is AvailabilityFindTimeReason.MISSING_TIME
    resolve_avail_mock.assert_not_awaited()

    # 4. Empty global availability short-circuits member/character/ClassicRank lookups (also tests bot.get_guild)
    bot_mock = MagicMock()
    bot_mock.get_guild.return_value = guild
    bot_ctx = GuildContext(guild_id=111, bot=bot_mock, now=now)
    empty_global = await actions.find_available_users(requester=100, ctx=bot_ctx, raw_when="in 2hrs")
    assert empty_global.is_empty is True
    assert empty_global.target_utc == now + timedelta(hours=2)
    assert empty_global.is_now is False
    resolve_avail_mock.assert_awaited_once_with(target_utc=now + timedelta(hours=2), lookahead_days=7)
    resolve_members_mock.assert_not_awaited()
    get_chars_mock.assert_not_awaited()
    cr_lookup_mock.assert_not_awaited()

    # 5. Global users none in current server short-circuits character/ClassicRank lookups
    resolve_avail_mock.return_value = (
        AvailableUserWindow(user_id=999, available_until_utc=now + timedelta(hours=2), remaining=timedelta(hours=2)),
    )
    resolve_members_mock.return_value = {}
    empty_server = await actions.find_available_users(requester=100, ctx=ctx)
    assert empty_server.is_empty is True
    assert empty_server.is_now is True
    get_chars_mock.assert_not_awaited()
    cr_lookup_mock.assert_not_awaited()

    # 6. Full orchestration + deterministic ordering + requester discord.Member passed as known_members
    target_utc = now
    requester_member = MagicMock(spec=discord.Member)
    requester_member.id = 100
    requester_member.guild = guild

    resolve_avail_mock.return_value = (
        AvailableUserWindow(
            user_id=10, available_until_utc=target_utc + timedelta(hours=2), remaining=timedelta(hours=2)
        ),
        AvailableUserWindow(
            user_id=20, available_until_utc=target_utc + timedelta(hours=5), remaining=timedelta(hours=5)
        ),
        AvailableUserWindow(
            user_id=30,
            available_until_utc=target_utc + timedelta(days=7),
            remaining=timedelta(days=7),
            extends_beyond_lookahead=True,
        ),
        AvailableUserWindow(
            user_id=40, available_until_utc=target_utc + timedelta(hours=2), remaining=timedelta(hours=2)
        ),
        AvailableUserWindow(
            user_id=50, available_until_utc=target_utc + timedelta(hours=1), remaining=timedelta(hours=1)
        ),
        AvailableUserWindow(
            user_id=60, available_until_utc=target_utc + timedelta(hours=8), remaining=timedelta(hours=8)
        ),
        AvailableUserWindow(
            user_id=70, available_until_utc=target_utc + timedelta(hours=9), remaining=timedelta(hours=9)
        ),
        AvailableUserWindow(
            user_id=999, available_until_utc=target_utc + timedelta(hours=9), remaining=timedelta(hours=9)
        ),
    )
    resolve_members_mock.return_value = {
        10: "Bob",
        20: "Carol",
        30: "Dan",
        40: "Alice",
        50: "Eve",
        60: "Frank",
        70: "Grace",
    }
    get_chars_mock.return_value = {
        10: UserCharacter(id=1, user_id=10, name="CharBob", normalized_name="charbob", created_at=now),
        20: UserCharacter(id=2, user_id=20, name="CharCarol", normalized_name="charcarol", created_at=now),
        30: UserCharacter(id=3, user_id=30, name="CharDan", normalized_name="chardan", created_at=now),
        40: UserCharacter(id=4, user_id=40, name="CharAlice", normalized_name="charalice", created_at=now),
        50: UserCharacter(id=5, user_id=50, name="CharEve", normalized_name="chareve", created_at=now),
        60: UserCharacter(id=6, user_id=60, name="CharFrank", normalized_name="charfrank", created_at=now),
    }

    def _cr_res(name: str, level: int) -> tuple[str, ClassicRankLookupResult]:
        return (
            name,
            ClassicRankLookupResult(
                character=ClassicRankCharacter(world="windia", name=name, display_name=name, level=level, fame=5),
                fetched_at=now,
                source=ClassicRankLookupSource.CACHE,
            ),
        )

    cr_lookup_mock.return_value = ClassicRankBatchLookupResult(
        results=(
            _cr_res("CharEve", 120),
            _cr_res("CharDan", 60),
            _cr_res("CharCarol", 60),
            _cr_res("CharAlice", 60),
            _cr_res("CharBob", 60),
        ),
        missing_names=("CharFrank",),
    )

    result = await actions.find_available_users(requester=requester_member, ctx=ctx)
    assert resolve_members_mock.await_args.kwargs["known_members"] == {100: requester_member}
    assert resolve_members_mock.await_args.kwargs["user_ids"] == [10, 20, 30, 40, 50, 60, 70, 999]
    assert get_chars_mock.await_args.kwargs["user_ids"] == [10, 20, 30, 40, 50, 60, 70]
    assert result.total_count == 7
    assert result.is_empty is False
    # Order: Eve (120) > Dan (60, 7+ days) > Carol (60, 5h) > Alice (60, 2h) > Bob (60, 2h) > Frank > Grace
    assert [e.user_id for e in result.entries] == [50, 30, 20, 40, 10, 60, 70]
    assert result.entries[5].character_name == "CharFrank"
    assert result.entries[5].classicrank_character is None
    assert result.entries[6].character_name is None

    # 7. ClassicRank failures degrade gracefully while keeping registered character names
    for cr_err in (
        ClassicRankError.upstream_unavailable(reason="down"),
        ClassicRankError.auth_failed(status_code=401, reason="bad_key"),
        RuntimeError("unexpected cr failure"),
    ):
        cr_lookup_mock.side_effect = cr_err
        degraded = await actions.find_available_users(requester=100, ctx=ctx)
        assert degraded.total_count == 7
        assert all(e.classicrank_character is None for e in degraded.entries)
        # Grace (no char) stays last; remaining sorted by duration descending (Dan 7+d, Frank 8h, Carol 5h, ...)
        assert [e.user_id for e in degraded.entries] == [30, 60, 20, 40, 10, 50, 70]
        assert degraded.entries[1].character_name == "CharFrank"
