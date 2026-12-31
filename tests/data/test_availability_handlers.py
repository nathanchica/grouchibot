from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta, timezone
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError

from data import client
from data.availability import cache as availability_cache
from data.availability import executors
from data.availability.cache import (
    clear_user_availability_cache,
    peek_cached_user_availability,
)
from data.availability.constants import (
    USER_MAX_AVAILABILITY_OVERRIDES,
    AvailabilityClearScope,
    AvailabilityOverrideMode,
)
from data.availability.models import (
    UserAvailabilityOverride,
    UserAvailabilityOverrideWindow,
    UserAvailabilityProfile,
    UserAvailabilityWindow,
)
from data.availability.mutations import (
    clear_user_availability,
    delete_expired_availability_overrides,
    replace_availability_overrides,
    replace_weekly_availability,
    set_user_availability_paused,
)
from data.availability.queries import (
    get_user_availability,
    get_users_availability,
)
from data.availability.types import (
    AvailabilityOverride,
    OverrideAvailabilityWindow,
    UserAvailabilityBatchEntry,
    UserAvailabilitySnapshot,
    WeeklyAvailabilityWindow,
)
from data.common.errors import (
    UserAvailabilityOverrideCapacityError,
    UserTimezoneRequiredError,
)
from data.user_settings import executors as user_settings_executors
from data.user_settings.models import UserSettings
from tests.data.helpers import await_args, await_kwargs


@pytest.fixture(autouse=True)
def _clean_availability_cache(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    clear_user_availability_cache()
    fake_session = MagicMock()

    @asynccontextmanager
    async def _fake_session_ctx() -> AsyncIterator[MagicMock]:
        yield fake_session

    monkeypatch.setattr(client, "get_session", _fake_session_ctx)
    monkeypatch.setattr(client, "get_transaction", _fake_session_ctx)
    yield
    clear_user_availability_cache()


def _make_profile(
    *,
    user_id: int = 222,
    curr_time: datetime,
    windows: tuple[WeeklyAvailabilityWindow, ...] = (),
    overrides: tuple[AvailabilityOverride, ...] = (),
    is_paused: bool = False,
) -> UserAvailabilityProfile:
    orm_windows = [
        UserAvailabilityWindow(
            id=idx + 1,
            user_id=user_id,
            day_of_week=w.day_of_week,
            start_minute=w.start_minute,
            end_minute=w.end_minute,
        )
        for idx, w in enumerate(windows)
    ]
    orm_overrides = [
        UserAvailabilityOverride(
            id=idx + 1,
            user_id=user_id,
            override_date=o.override_date,
            override_mode=o.override_mode,
            windows=[
                UserAvailabilityOverrideWindow(
                    id=w_idx + 1,
                    override_id=idx + 1,
                    start_minute=ow.start_minute,
                    end_minute=ow.end_minute,
                )
                for w_idx, ow in enumerate(o.windows)
            ],
        )
        for idx, o in enumerate(overrides)
    ]
    return UserAvailabilityProfile(
        user_id=user_id,
        is_paused=is_paused,
        created_at=curr_time,
        updated_at=curr_time,
        windows=orm_windows,
        overrides=orm_overrides,
    )


async def test_get_user_availability_caching_bypass_and_generation_scope(monkeypatch: pytest.MonkeyPatch):
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    profile = _make_profile(
        curr_time=t0,
        windows=(WeeklyAvailabilityWindow(day_of_week=0, start_minute=1080, end_minute=1380),),
    )
    select_mock = AsyncMock(side_effect=[None, profile, profile])
    monkeypatch.setattr(executors, "select_user_availability_profile", select_mock)

    assert peek_cached_user_availability(user_id=222) is None

    first = await get_user_availability(user_id=222)
    second = await get_user_availability(user_id=222)
    assert first.user_id == 222
    assert first.is_empty is True
    assert second == first
    assert select_mock.await_count == 1
    assert peek_cached_user_availability(user_id=222) == first

    uncached = await get_user_availability(user_id=222, use_cache=False)
    assert uncached.has_weekly_windows is True
    assert select_mock.await_count == 2

    # Generation isolation
    lifecycle_id = 1
    monkeypatch.setattr(client, "is_client_initialized", lambda: True)
    monkeypatch.setattr(client, "get_db_lifecycle_id", lambda: lifecycle_id)
    clear_user_availability_cache()
    loaded_1 = await get_user_availability(user_id=222)
    assert loaded_1.has_weekly_windows is True
    assert select_mock.await_count == 3

    lifecycle_id = 2
    select_mock.side_effect = [None]
    loaded_2 = await get_user_availability(user_id=222)
    assert loaded_2.is_empty is True
    assert select_mock.await_count == 4

    # Paused state is cached and returned for single-user lookups
    clear_user_availability_cache()
    paused_profile = _make_profile(
        curr_time=t0,
        windows=(WeeklyAvailabilityWindow(day_of_week=0, start_minute=1080, end_minute=1380),),
        is_paused=True,
    )
    select_mock.side_effect = [paused_profile]
    paused_first = await get_user_availability(user_id=222)
    paused_second = await get_user_availability(user_id=222)
    assert paused_first.is_paused is True
    assert paused_second.is_paused is True
    assert select_mock.await_count == 5


async def test_get_user_availability_records_cache_hit_and_miss_metrics(monkeypatch: pytest.MonkeyPatch):
    from data.metrics.constants import GLOBAL_METRIC_SERVER_ID, MetricName, MetricUserType
    from data.metrics.types import FlushUsageMetricsResult
    from utils.metrics import MetricsCollector, set_metrics_collector

    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    flush_mock = AsyncMock(return_value=FlushUsageMetricsResult(0, 0))
    collector = MetricsCollector(flush_fn=flush_mock, now_fn=lambda: t0)
    set_metrics_collector(collector)

    monkeypatch.setattr(executors, "select_user_availability_profile", AsyncMock(return_value=None))
    await get_user_availability(user_id=222)
    await get_user_availability(user_id=222)

    await collector.flush_once()
    counters, _, _ = await_args(flush_mock)
    counter_map = {(c.server_id, c.metric_key): (c.delta, c.user_type) for c in counters}
    assert counter_map[(GLOBAL_METRIC_SERVER_ID, MetricName.CACHE_USER_AVAILABILITY_MISS)] == (1, MetricUserType.SYSTEM)
    assert counter_map[(GLOBAL_METRIC_SERVER_ID, MetricName.CACHE_USER_AVAILABILITY_HIT)] == (1, MetricUserType.SYSTEM)


async def test_get_users_availability_validation_and_batch_execution(monkeypatch: pytest.MonkeyPatch):
    batch_mock = AsyncMock(
        return_value=[
            UserAvailabilityBatchEntry(
                user_id=222,
                timezone="UTC",
                availability=UserAvailabilitySnapshot(user_id=222),
            )
        ]
    )
    monkeypatch.setattr(executors, "select_users_availability", batch_mock)

    assert await get_users_availability(user_ids=[]) == []
    batch_mock.assert_not_awaited()

    d1 = date(2026, 12, 10)
    d2 = date(2026, 12, 17)
    res = await get_users_availability(
        user_ids=[222, 222],
        override_start_date=d1,
        override_end_date=d2,
    )
    assert len(res) == 1
    assert await_kwargs(batch_mock)["user_ids"] == [222]
    assert await_kwargs(batch_mock)["override_start_date"] == d1
    assert await_kwargs(batch_mock)["override_end_date"] == d2
    assert await_kwargs(batch_mock)["include_paused"] is False

    await get_users_availability(user_ids=[222], include_paused=True)
    assert await_kwargs(batch_mock)["include_paused"] is True

    bad_include_paused_values: tuple[Any, ...] = (1, "true", None)
    for bad_include_paused in bad_include_paused_values:
        with pytest.raises(ValidationError):
            await get_users_availability(
                user_ids=[222],
                include_paused=bad_include_paused,
            )

    with pytest.raises(ValidationError):
        await get_users_availability(
            user_ids=[222],
            override_start_date=d2,
            override_end_date=d1,
        )
    invalid_start_date: Any = datetime(2026, 12, 10, tzinfo=UTC)
    with pytest.raises(ValidationError):
        await get_users_availability(
            user_ids=[222],
            override_start_date=invalid_start_date,
        )


async def test_replace_weekly_availability_lifecycle_coalescing_and_errors(monkeypatch: pytest.MonkeyPatch):
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    monkeypatch.setattr(
        user_settings_executors,
        "lock_user_settings_for_update",
        AsyncMock(return_value=UserSettings(user_id=222, timezone=None)),
    )
    with pytest.raises(UserTimezoneRequiredError) as tz_err:
        await replace_weekly_availability(user_id=222, windows=[], curr_time=t0)
    assert tz_err.value.user_id == 222

    monkeypatch.setattr(
        user_settings_executors,
        "lock_user_settings_for_update",
        AsyncMock(return_value=UserSettings(user_id=222, timezone="America/Los_Angeles")),
    )
    monkeypatch.setattr(executors, "select_user_availability_profile", AsyncMock(return_value=None))

    # Empty windows when no profile exists is a no-op
    noop_empty = await replace_weekly_availability(user_id=222, windows=[], curr_time=t0)
    assert noop_empty.changed is False
    assert noop_empty.profile_deleted is False
    assert noop_empty.availability.is_empty is True

    # Warm cache to verify invalidation
    await get_user_availability(user_id=222)
    assert peek_cached_user_availability(user_id=222) is not None

    upsert_prof_mock = AsyncMock(return_value=UserAvailabilityProfile(user_id=222, created_at=t0, updated_at=t0))
    del_win_mock = AsyncMock(return_value=0)
    ins_win_mock = AsyncMock()
    del_prof_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(executors, "upsert_user_availability_profile_row", upsert_prof_mock)
    monkeypatch.setattr(executors, "delete_user_availability_window_rows", del_win_mock)
    monkeypatch.setattr(executors, "insert_user_availability_window_rows", ins_win_mock)
    monkeypatch.setattr(executors, "delete_user_availability_profile_row", del_prof_mock)

    # First-time save skips delete_user_availability_window_rows and coalesces adjacent/overlapping windows
    res = await replace_weekly_availability(
        user_id=222,
        windows=[
            WeeklyAvailabilityWindow(day_of_week=2, start_minute=600, end_minute=720),
            WeeklyAvailabilityWindow(day_of_week=0, start_minute=1140, end_minute=1380),
            WeeklyAvailabilityWindow(day_of_week=0, start_minute=1080, end_minute=1200),
        ],
        curr_time=datetime(2026, 12, 9, 4, 0, 0, tzinfo=timezone(timedelta(hours=-8))),
    )
    assert res.changed is True
    assert res.profile_deleted is False
    expected_windows = (
        WeeklyAvailabilityWindow(day_of_week=0, start_minute=1080, end_minute=1380),
        WeeklyAvailabilityWindow(day_of_week=2, start_minute=600, end_minute=720),
    )
    assert res.availability.weekly_windows == expected_windows
    assert await_kwargs(upsert_prof_mock)["curr_time"] == t0
    del_win_mock.assert_not_awaited()
    assert await_kwargs(ins_win_mock)["windows"] == expected_windows
    assert peek_cached_user_availability(user_id=222) is None

    # No-op when existing windows match
    upsert_prof_mock.reset_mock()
    del_win_mock.reset_mock()
    ins_win_mock.reset_mock()
    monkeypatch.setattr(
        executors,
        "select_user_availability_profile",
        AsyncMock(return_value=_make_profile(curr_time=t0, windows=expected_windows)),
    )
    noop = await replace_weekly_availability(user_id=222, windows=expected_windows, curr_time=t0)
    assert noop.changed is False
    upsert_prof_mock.assert_not_awaited()
    del_win_mock.assert_not_awaited()
    ins_win_mock.assert_not_awaited()

    # Empty weekly + no overrides deletes profile
    cleared = await replace_weekly_availability(user_id=222, windows=[], curr_time=t0)
    assert cleared.changed is True
    assert cleared.profile_deleted is True
    assert cleared.availability.is_empty is True
    del_prof_mock.assert_awaited_once()

    # Clearing weekly windows when overrides exist preserves profile without calling insert
    ins_win_mock.reset_mock()
    del_win_mock.reset_mock()
    del_prof_mock.reset_mock()
    existing_override = (
        AvailabilityOverride(
            override_date=date(2026, 12, 18),
            override_mode=AvailabilityOverrideMode.REPLACE,
            windows=(),
        ),
    )
    monkeypatch.setattr(
        executors,
        "select_user_availability_profile",
        AsyncMock(return_value=_make_profile(curr_time=t0, windows=expected_windows, overrides=existing_override)),
    )
    cleared_only_weekly = await replace_weekly_availability(user_id=222, windows=[], curr_time=t0)
    assert cleared_only_weekly.changed is True
    assert cleared_only_weekly.profile_deleted is False
    assert cleared_only_weekly.availability.weekly_windows == ()
    assert cleared_only_weekly.availability.overrides == existing_override
    del_win_mock.assert_awaited_once()
    ins_win_mock.assert_not_awaited()
    del_prof_mock.assert_not_awaited()

    # Editing weekly windows preserves is_paused=True while profile remains, and resets to False when deleted
    monkeypatch.setattr(
        executors,
        "select_user_availability_profile",
        AsyncMock(return_value=_make_profile(curr_time=t0, windows=(), overrides=existing_override, is_paused=True)),
    )
    monkeypatch.setattr(
        executors,
        "upsert_user_availability_profile_row",
        AsyncMock(return_value=UserAvailabilityProfile(user_id=222, is_paused=True, created_at=t0, updated_at=t0)),
    )
    paused_weekly_edit = await replace_weekly_availability(user_id=222, windows=expected_windows, curr_time=t0)
    assert paused_weekly_edit.changed is True
    assert paused_weekly_edit.availability.is_paused is True

    monkeypatch.setattr(
        executors,
        "select_user_availability_profile",
        AsyncMock(return_value=_make_profile(curr_time=t0, windows=expected_windows, overrides=(), is_paused=True)),
    )
    paused_weekly_deleted = await replace_weekly_availability(user_id=222, windows=[], curr_time=t0)
    assert paused_weekly_deleted.profile_deleted is True
    assert paused_weekly_deleted.availability.is_paused is False


async def test_replace_availability_overrides_and_capacity(monkeypatch: pytest.MonkeyPatch):
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    monkeypatch.setattr(
        user_settings_executors,
        "lock_user_settings_for_update",
        AsyncMock(return_value=UserSettings(user_id=222, timezone="UTC")),
    )
    monkeypatch.setattr(executors, "select_user_availability_profile", AsyncMock(return_value=None))

    too_many = [
        AvailabilityOverride(
            override_date=date(2026, 12, 10) + timedelta(days=i),
            override_mode=AvailabilityOverrideMode.REPLACE,
            windows=(),
        )
        for i in range(USER_MAX_AVAILABILITY_OVERRIDES + 1)
    ]
    with pytest.raises(UserAvailabilityOverrideCapacityError) as cap_err:
        await replace_availability_overrides(user_id=222, overrides=too_many, curr_time=t0)
    assert cap_err.value.max_overrides == USER_MAX_AVAILABILITY_OVERRIDES

    d1 = date(2026, 12, 18)
    d2 = date(2026, 12, 24)
    d3 = date(2026, 12, 31)
    upsert_prof_mock = AsyncMock(return_value=UserAvailabilityProfile(user_id=222, created_at=t0, updated_at=t0))
    del_ovr_mock = AsyncMock(return_value=0)
    upsert_ovr_mock = AsyncMock()
    del_prof_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(executors, "upsert_user_availability_profile_row", upsert_prof_mock)
    monkeypatch.setattr(executors, "delete_user_availability_override_rows", del_ovr_mock)
    monkeypatch.setattr(executors, "upsert_user_availability_override_rows", upsert_ovr_mock)
    monkeypatch.setattr(executors, "delete_user_availability_profile_row", del_prof_mock)

    # Initial save skips delete_user_availability_override_rows
    saved = await replace_availability_overrides(
        user_id=222,
        overrides=[
            AvailabilityOverride(override_date=d2, override_mode=AvailabilityOverrideMode.REPLACE, windows=()),
            AvailabilityOverride(
                override_date=d1,
                override_mode=AvailabilityOverrideMode.ADD,
                windows=(
                    OverrideAvailabilityWindow(start_minute=840, end_minute=960),
                    OverrideAvailabilityWindow(start_minute=780, end_minute=840),
                ),
            ),
        ],
        curr_time=t0,
    )
    assert saved.changed is True
    assert [o.override_date for o in saved.availability.overrides] == [d1, d2]
    assert saved.availability.overrides[0].windows == (OverrideAvailabilityWindow(start_minute=780, end_minute=960),)
    del_ovr_mock.assert_not_awaited()
    upsert_ovr_mock.assert_awaited_once()

    # No-op when incoming matches existing overrides
    upsert_prof_mock.reset_mock()
    del_ovr_mock.reset_mock()
    upsert_ovr_mock.reset_mock()
    monkeypatch.setattr(
        executors,
        "select_user_availability_profile",
        AsyncMock(return_value=_make_profile(curr_time=t0, overrides=saved.availability.overrides)),
    )
    noop = await replace_availability_overrides(user_id=222, overrides=saved.availability.overrides, curr_time=t0)
    assert noop.changed is False
    upsert_prof_mock.assert_not_awaited()
    del_ovr_mock.assert_not_awaited()
    upsert_ovr_mock.assert_not_awaited()

    # Diff-based edit: d1 unchanged, d2 removed, d3 added
    new_d3 = AvailabilityOverride(override_date=d3, override_mode=AvailabilityOverrideMode.REPLACE, windows=())
    edited = await replace_availability_overrides(
        user_id=222,
        overrides=[saved.availability.overrides[0], new_d3],
        curr_time=t0,
    )
    assert edited.changed is True
    assert edited.availability.overrides == (saved.availability.overrides[0], new_d3)
    del_ovr_mock.assert_awaited_once_with(
        session=await_kwargs(del_ovr_mock)["session"],
        user_id=222,
        override_dates=[d2],
    )
    upsert_ovr_mock.assert_awaited_once_with(
        session=await_kwargs(upsert_ovr_mock)["session"],
        user_id=222,
        overrides=[new_d3],
    )

    # Clearing overrides when no weekly windows exist deletes profile
    del_ovr_mock.reset_mock()
    upsert_ovr_mock.reset_mock()
    cleared_all = await replace_availability_overrides(user_id=222, overrides=[], curr_time=t0)
    assert cleared_all.changed is True
    assert cleared_all.profile_deleted is True
    assert cleared_all.availability.is_empty is True
    del_prof_mock.assert_awaited_once()
    del_ovr_mock.assert_not_awaited()
    upsert_ovr_mock.assert_not_awaited()

    # Clearing overrides when weekly windows exist preserves profile without calling upsert
    del_ovr_mock.reset_mock()
    upsert_ovr_mock.reset_mock()
    del_prof_mock.reset_mock()
    weekly = (WeeklyAvailabilityWindow(day_of_week=0, start_minute=1080, end_minute=1380),)
    monkeypatch.setattr(
        executors,
        "select_user_availability_profile",
        AsyncMock(return_value=_make_profile(curr_time=t0, windows=weekly, overrides=saved.availability.overrides)),
    )
    cleared_only_ovr = await replace_availability_overrides(user_id=222, overrides=[], curr_time=t0)
    assert cleared_only_ovr.changed is True
    assert cleared_only_ovr.profile_deleted is False
    assert cleared_only_ovr.availability.weekly_windows == weekly
    assert cleared_only_ovr.availability.overrides == ()
    del_ovr_mock.assert_awaited_once()
    upsert_ovr_mock.assert_not_awaited()
    del_prof_mock.assert_not_awaited()

    # Editing overrides preserves is_paused=True while profile remains, and resets to False when deleted
    monkeypatch.setattr(
        executors,
        "select_user_availability_profile",
        AsyncMock(return_value=_make_profile(curr_time=t0, windows=weekly, overrides=(), is_paused=True)),
    )
    monkeypatch.setattr(
        executors,
        "upsert_user_availability_profile_row",
        AsyncMock(return_value=UserAvailabilityProfile(user_id=222, is_paused=True, created_at=t0, updated_at=t0)),
    )
    paused_ovr_edit = await replace_availability_overrides(user_id=222, overrides=[new_d3], curr_time=t0)
    assert paused_ovr_edit.changed is True
    assert paused_ovr_edit.availability.is_paused is True

    monkeypatch.setattr(
        executors,
        "select_user_availability_profile",
        AsyncMock(return_value=_make_profile(curr_time=t0, windows=(), overrides=(new_d3,), is_paused=True)),
    )
    paused_ovr_deleted = await replace_availability_overrides(user_id=222, overrides=[], curr_time=t0)
    assert paused_ovr_deleted.profile_deleted is True
    assert paused_ovr_deleted.availability.is_paused is False


async def test_clear_user_availability_all_scopes(monkeypatch: pytest.MonkeyPatch):
    t0 = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
    weekly = (WeeklyAvailabilityWindow(day_of_week=0, start_minute=1080, end_minute=1380),)
    overrides = (
        AvailabilityOverride(
            override_date=date(2026, 12, 18),
            override_mode=AvailabilityOverrideMode.REPLACE,
            windows=(),
        ),
    )

    # Works even when user has no user_settings row
    monkeypatch.setattr(user_settings_executors, "lock_user_settings_for_update", AsyncMock(return_value=None))
    no_settings_res = await clear_user_availability(user_id=222, curr_time=t0)
    assert no_settings_res.cleared_anything is False

    # Works when user_settings has timezone=None but no availability profile exists
    monkeypatch.setattr(
        user_settings_executors,
        "lock_user_settings_for_update",
        AsyncMock(return_value=UserSettings(user_id=222, timezone=None)),
    )
    monkeypatch.setattr(executors, "select_user_availability_profile", AsyncMock(return_value=None))
    no_profile_res = await clear_user_availability(user_id=222, curr_time=t0)
    assert no_profile_res.cleared_anything is False
    assert no_profile_res.profile_deleted is False

    # Works when user_settings has timezone=None and profile exists
    monkeypatch.setattr(
        executors,
        "select_user_availability_profile",
        AsyncMock(return_value=_make_profile(curr_time=t0, windows=weekly, overrides=overrides)),
    )
    del_prof_mock = AsyncMock(return_value=True)
    del_win_mock = AsyncMock(return_value=1)
    del_ovr_mock = AsyncMock(return_value=1)
    upsert_prof_mock = AsyncMock(return_value=UserAvailabilityProfile(user_id=222, created_at=t0, updated_at=t0))
    monkeypatch.setattr(executors, "delete_user_availability_profile_row", del_prof_mock)
    monkeypatch.setattr(executors, "delete_user_availability_window_rows", del_win_mock)
    monkeypatch.setattr(executors, "delete_user_availability_override_rows", del_ovr_mock)
    monkeypatch.setattr(executors, "upsert_user_availability_profile_row", upsert_prof_mock)

    # Scope WEEKLY when overrides remain keeps profile
    res_weekly = await clear_user_availability(user_id=222, curr_time=t0, scope=AvailabilityClearScope.WEEKLY)
    assert res_weekly.cleared_anything is True
    assert res_weekly.weekly_windows_deleted == 1
    assert res_weekly.overrides_deleted == 0
    assert res_weekly.profile_deleted is False
    assert res_weekly.availability.overrides == overrides
    del_win_mock.assert_awaited_once()
    del_prof_mock.assert_not_awaited()

    # Scope SPECIAL when weekly remains keeps profile
    res_special = await clear_user_availability(user_id=222, curr_time=t0, scope=AvailabilityClearScope.SPECIAL)
    assert res_special.cleared_anything is True
    assert res_special.overrides_deleted == 1
    assert res_special.profile_deleted is False
    assert res_special.availability.weekly_windows == weekly
    del_ovr_mock.assert_awaited_once()

    # Scope ALL deletes profile
    res_all = await clear_user_availability(user_id=222, curr_time=t0, scope=AvailabilityClearScope.ALL)
    assert res_all.cleared_anything is True
    assert res_all.weekly_windows_deleted == 1
    assert res_all.overrides_deleted == 1
    assert res_all.profile_deleted is True
    assert res_all.availability.is_empty is True
    del_prof_mock.assert_awaited_once()

    # Scope WEEKLY when overrides is empty deletes profile
    del_prof_mock.reset_mock()
    monkeypatch.setattr(
        executors,
        "select_user_availability_profile",
        AsyncMock(return_value=_make_profile(curr_time=t0, windows=weekly, overrides=())),
    )
    res_weekly_empty_ovr = await clear_user_availability(user_id=222, curr_time=t0, scope=AvailabilityClearScope.WEEKLY)
    assert res_weekly_empty_ovr.cleared_anything is True
    assert res_weekly_empty_ovr.weekly_windows_deleted == 1
    assert res_weekly_empty_ovr.overrides_deleted == 0
    assert res_weekly_empty_ovr.profile_deleted is True
    del_prof_mock.assert_awaited_once()

    # Scope SPECIAL when weekly is empty deletes profile
    del_prof_mock.reset_mock()
    monkeypatch.setattr(
        executors,
        "select_user_availability_profile",
        AsyncMock(return_value=_make_profile(curr_time=t0, windows=(), overrides=overrides)),
    )
    res_special_empty_weekly = await clear_user_availability(
        user_id=222, curr_time=t0, scope=AvailabilityClearScope.SPECIAL
    )
    assert res_special_empty_weekly.cleared_anything is True
    assert res_special_empty_weekly.weekly_windows_deleted == 0
    assert res_special_empty_weekly.overrides_deleted == 1
    assert res_special_empty_weekly.profile_deleted is True
    del_prof_mock.assert_awaited_once()

    # Scope WEEKLY no-op when weekly_windows is already empty while overrides remain
    del_win_mock.reset_mock()
    upsert_prof_mock.reset_mock()
    del_prof_mock.reset_mock()
    res_weekly_noop = await clear_user_availability(user_id=222, curr_time=t0, scope=AvailabilityClearScope.WEEKLY)
    assert res_weekly_noop.cleared_anything is False
    assert res_weekly_noop.weekly_windows_deleted == 0
    assert res_weekly_noop.profile_deleted is False
    assert res_weekly_noop.availability.overrides == overrides
    del_win_mock.assert_not_awaited()
    upsert_prof_mock.assert_not_awaited()
    del_prof_mock.assert_not_awaited()

    # Partial clear preserves is_paused=True while full clear resets to False
    monkeypatch.setattr(
        executors,
        "select_user_availability_profile",
        AsyncMock(return_value=_make_profile(curr_time=t0, windows=weekly, overrides=overrides, is_paused=True)),
    )
    monkeypatch.setattr(
        executors,
        "upsert_user_availability_profile_row",
        AsyncMock(return_value=UserAvailabilityProfile(user_id=222, is_paused=True, created_at=t0, updated_at=t0)),
    )
    partial_clear_paused = await clear_user_availability(
        user_id=222,
        curr_time=t0,
        scope=AvailabilityClearScope.WEEKLY,
    )
    assert partial_clear_paused.profile_deleted is False
    assert partial_clear_paused.availability.is_paused is True

    full_clear_paused = await clear_user_availability(user_id=222, curr_time=t0, scope=AvailabilityClearScope.ALL)
    assert full_clear_paused.profile_deleted is True
    assert full_clear_paused.availability.is_paused is False


async def test_delete_expired_availability_overrides_sweep_locking_and_cache(monkeypatch: pytest.MonkeyPatch):
    cutoff = date(2026, 12, 7)

    # Empty candidates short-circuits
    monkeypatch.setattr(executors, "select_expired_availability_override_user_ids", AsyncMock(return_value=[]))
    lock_mock = AsyncMock()
    monkeypatch.setattr(user_settings_executors, "lock_user_settings_rows_for_update", lock_mock)
    empty_candidates_res = await delete_expired_availability_overrides(cutoff_date=cutoff)
    assert empty_candidates_res.overrides_deleted == 0
    assert empty_candidates_res.profiles_deleted == 0
    assert empty_candidates_res.affected_user_ids == ()
    lock_mock.assert_not_awaited()

    # Empty locked users short-circuits
    monkeypatch.setattr(executors, "select_expired_availability_override_user_ids", AsyncMock(return_value=[111]))
    monkeypatch.setattr(user_settings_executors, "lock_user_settings_rows_for_update", AsyncMock(return_value=[]))
    del_exp_mock = AsyncMock()
    monkeypatch.setattr(executors, "delete_expired_availability_override_rows", del_exp_mock)
    empty_locked_res = await delete_expired_availability_overrides(cutoff_date=cutoff)
    assert empty_locked_res.overrides_deleted == 0
    assert empty_locked_res.profiles_deleted == 0
    assert empty_locked_res.affected_user_ids == ()
    del_exp_mock.assert_not_awaited()

    call_order: list[str] = []

    monkeypatch.setattr(executors, "select_user_availability_profile", AsyncMock(return_value=None))
    await get_user_availability(user_id=111)
    await get_user_availability(user_id=222)
    assert peek_cached_user_availability(user_id=111) is not None
    assert peek_cached_user_availability(user_id=222) is not None

    async def _select_candidates(**kwargs: object) -> list[int]:
        call_order.append("select_candidates")
        return [222, 111]

    async def _lock_users(**kwargs: object) -> list[int]:
        call_order.append("lock_users")
        return [111, 222]

    async def _delete_expired(**kwargs: object) -> list[int]:
        call_order.append("delete_expired")
        return [111, 111, 222]

    async def _delete_empty(**kwargs: object) -> int:
        call_order.append("delete_empty")
        return 1

    monkeypatch.setattr(
        executors, "select_expired_availability_override_user_ids", AsyncMock(side_effect=_select_candidates)
    )
    monkeypatch.setattr(
        user_settings_executors, "lock_user_settings_rows_for_update", AsyncMock(side_effect=_lock_users)
    )
    monkeypatch.setattr(executors, "delete_expired_availability_override_rows", AsyncMock(side_effect=_delete_expired))
    monkeypatch.setattr(executors, "delete_empty_availability_profile_rows", AsyncMock(side_effect=_delete_empty))

    res = await delete_expired_availability_overrides(cutoff_date=cutoff)
    assert call_order == ["select_candidates", "lock_users", "delete_expired", "delete_empty"]
    assert res.overrides_deleted == 3
    assert res.profiles_deleted == 1
    assert res.affected_user_ids == (111, 222)
    assert peek_cached_user_availability(user_id=111) is None
    assert peek_cached_user_availability(user_id=222) is None


async def test_validators_reject_invalid_windows_and_overrides(monkeypatch: pytest.MonkeyPatch):
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    monkeypatch.setattr(
        user_settings_executors,
        "lock_user_settings_for_update",
        AsyncMock(return_value=UserSettings(user_id=222, timezone="UTC")),
    )

    bad_weekly_cases: tuple[Any, ...] = (
        [WeeklyAvailabilityWindow(day_of_week=-1, start_minute=0, end_minute=60)],
        [WeeklyAvailabilityWindow(day_of_week=7, start_minute=0, end_minute=60)],
        [WeeklyAvailabilityWindow(day_of_week=True, start_minute=0, end_minute=60)],
        [WeeklyAvailabilityWindow(day_of_week=0, start_minute=15, end_minute=60)],
        [WeeklyAvailabilityWindow(day_of_week=0, start_minute=60, end_minute=60)],
        [WeeklyAvailabilityWindow(day_of_week=0, start_minute=120, end_minute=60)],
        [WeeklyAvailabilityWindow(day_of_week=0, start_minute=0, end_minute=1470)],
        "not-a-list",
        {"day_of_week": 0},
    )
    for bad_weekly in bad_weekly_cases:
        with pytest.raises(ValidationError):
            await replace_weekly_availability(user_id=222, windows=bad_weekly, curr_time=t0)

    d1 = date(2026, 12, 18)
    invalid_override_date: Any = datetime(2026, 12, 18, tzinfo=UTC)
    bad_override_cases: tuple[Any, ...] = (
        [AvailabilityOverride(override_date=d1, override_mode=AvailabilityOverrideMode.ADD, windows=())],
        [
            AvailabilityOverride(
                override_date=d1,
                override_mode=AvailabilityOverrideMode.REPLACE,
                windows=(OverrideAvailabilityWindow(start_minute=0, end_minute=1500),),
            )
        ],
        [
            AvailabilityOverride(
                override_date=d1,
                override_mode=AvailabilityOverrideMode.REPLACE,
                windows=(OverrideAvailabilityWindow(start_minute=1260, end_minute=2910),),
            )
        ],
        [
            AvailabilityOverride(override_date=d1, override_mode=AvailabilityOverrideMode.REPLACE, windows=()),
            AvailabilityOverride(override_date=d1, override_mode=AvailabilityOverrideMode.REPLACE, windows=()),
        ],
        [
            AvailabilityOverride(
                override_date=invalid_override_date,
                override_mode=AvailabilityOverrideMode.REPLACE,
                windows=(),
            )
        ],
    )
    for bad_overrides in bad_override_cases:
        with pytest.raises(ValidationError):
            await replace_availability_overrides(
                user_id=222,
                overrides=bad_overrides,
                curr_time=t0,
            )

    invalid_overrides_mapping: Any = {d1: "bad"}
    with pytest.raises(ValidationError):
        await replace_availability_overrides(
            user_id=222,
            overrides=invalid_overrides_mapping,
            curr_time=t0,
        )
    invalid_scope: Any = "invalid"
    with pytest.raises(ValidationError):
        await clear_user_availability(user_id=222, curr_time=t0, scope=invalid_scope)
    invalid_cutoff_date: Any = t0
    with pytest.raises(ValidationError):
        await delete_expired_availability_overrides(cutoff_date=invalid_cutoff_date)


async def test_set_user_availability_paused_lifecycle_validation_and_cache(monkeypatch: pytest.MonkeyPatch):
    t0 = datetime(2026, 12, 11, 12, 0, 0, tzinfo=UTC)
    t1 = datetime(2026, 12, 11, 13, 0, 0, tzinfo=UTC)
    weekly = (WeeklyAvailabilityWindow(day_of_week=0, start_minute=1080, end_minute=1380),)
    overrides = (
        AvailabilityOverride(
            override_date=date(2026, 12, 18),
            override_mode=AvailabilityOverrideMode.REPLACE,
            windows=(),
        ),
    )

    # Validation rejects invalid user_id, non-bool is_paused, and non-datetime curr_time
    bad_user_ids: tuple[Any, ...] = (0, -1, True, "abc", None)
    for bad_user_id in bad_user_ids:
        with pytest.raises(ValidationError):
            await set_user_availability_paused(user_id=bad_user_id, is_paused=True, curr_time=t0)
    bad_paused_values: tuple[Any, ...] = (1, 0, "true", None)
    for bad_paused in bad_paused_values:
        with pytest.raises(ValidationError):
            await set_user_availability_paused(user_id=222, is_paused=bad_paused, curr_time=t0)
    invalid_curr_time: Any = "2026-12-11T12:00:00Z"
    with pytest.raises(ValidationError):
        await set_user_availability_paused(user_id=222, is_paused=True, curr_time=invalid_curr_time)

    # Missing user_settings row
    monkeypatch.setattr(user_settings_executors, "lock_user_settings_for_update", AsyncMock(return_value=None))
    missing_settings = await set_user_availability_paused(user_id=222, is_paused=True, curr_time=t0)
    assert missing_settings.changed is False
    assert missing_settings.has_profile is False
    assert missing_settings.availability.is_paused is False

    # Missing availability profile
    monkeypatch.setattr(
        user_settings_executors,
        "lock_user_settings_for_update",
        AsyncMock(return_value=UserSettings(user_id=222, timezone="America/Los_Angeles")),
    )
    monkeypatch.setattr(executors, "select_user_availability_profile", AsyncMock(return_value=None))
    missing_profile = await set_user_availability_paused(user_id=222, is_paused=True, curr_time=t0)
    assert missing_profile.changed is False
    assert missing_profile.has_profile is False
    assert missing_profile.availability.is_paused is False

    # Warm cache to verify invalidation
    await get_user_availability(user_id=222)
    assert peek_cached_user_availability(user_id=222) is not None

    # Unpaused -> paused: updates row, normalizes curr_time to UTC, preserves windows/overrides, invalidates cache
    monkeypatch.setattr(
        executors,
        "select_user_availability_profile",
        AsyncMock(return_value=_make_profile(curr_time=t0, windows=weekly, overrides=overrides, is_paused=False)),
    )
    update_mock = AsyncMock(
        return_value=UserAvailabilityProfile(user_id=222, is_paused=True, created_at=t0, updated_at=t1),
    )
    monkeypatch.setattr(executors, "update_user_availability_profile_row", update_mock)

    pst_t1 = datetime(2026, 12, 11, 5, 0, 0, tzinfo=timezone(timedelta(hours=-8)))
    paused_res = await set_user_availability_paused(user_id=222, is_paused=True, curr_time=pst_t1)
    assert paused_res.changed is True
    assert paused_res.has_profile is True
    assert paused_res.availability.is_paused is True
    assert paused_res.availability.weekly_windows == weekly
    assert paused_res.availability.overrides == overrides
    assert paused_res.availability.updated_at == t1
    assert await_kwargs(update_mock)["user_id"] == 222
    assert await_kwargs(update_mock)["is_paused"] is True
    assert await_kwargs(update_mock)["curr_time"] == t1
    assert peek_cached_user_availability(user_id=222) is None

    # Already paused -> pause is a no-op and still invalidates cache
    update_mock.reset_mock()
    paused_profile = _make_profile(curr_time=t1, windows=weekly, overrides=overrides, is_paused=True)
    monkeypatch.setattr(executors, "select_user_availability_profile", AsyncMock(return_value=paused_profile))
    await get_user_availability(user_id=222)
    assert peek_cached_user_availability(user_id=222) is not None

    already_paused = await set_user_availability_paused(user_id=222, is_paused=True, curr_time=t1)
    assert already_paused.changed is False
    assert already_paused.has_profile is True
    assert already_paused.availability.is_paused is True
    update_mock.assert_not_awaited()
    assert peek_cached_user_availability(user_id=222) is None

    # Paused -> unpaused
    update_mock.return_value = UserAvailabilityProfile(user_id=222, is_paused=False, created_at=t0, updated_at=t1)
    unpaused_res = await set_user_availability_paused(user_id=222, is_paused=False, curr_time=t1)
    assert unpaused_res.changed is True
    assert unpaused_res.has_profile is True
    assert unpaused_res.availability.is_paused is False
    assert unpaused_res.availability.weekly_windows == weekly
    assert unpaused_res.availability.overrides == overrides

    # Already unpaused -> unpause is a no-op
    update_mock.reset_mock()
    monkeypatch.setattr(
        executors,
        "select_user_availability_profile",
        AsyncMock(return_value=_make_profile(curr_time=t1, windows=weekly, overrides=overrides, is_paused=False)),
    )
    already_unpaused = await set_user_availability_paused(user_id=222, is_paused=False, curr_time=t1)
    assert already_unpaused.changed is False
    assert already_unpaused.has_profile is True
    assert already_unpaused.availability.is_paused is False
    update_mock.assert_not_awaited()

    # Defensive: update_user_availability_profile_row returning None
    update_mock.return_value = None
    defensive_res = await set_user_availability_paused(user_id=222, is_paused=True, curr_time=t1)
    assert defensive_res.changed is False
    assert defensive_res.has_profile is False
    assert defensive_res.availability.is_paused is False

    # Transaction failure still invalidates cache
    await get_user_availability(user_id=222)
    assert peek_cached_user_availability(user_id=222) is not None
    monkeypatch.setattr(
        executors,
        "update_user_availability_profile_row",
        AsyncMock(side_effect=RuntimeError("db write failed")),
    )
    with pytest.raises(RuntimeError, match="db write failed"):
        await set_user_availability_paused(user_id=222, is_paused=True, curr_time=t1)
    assert peek_cached_user_availability(user_id=222) is None

    # Verify run_transaction is called with idempotent=False
    from data.availability import mutation_handlers

    tx_idempotency: list[bool] = []

    async def _recording_run_tx(operation, *, idempotent: bool = False, **_kwargs):
        tx_idempotency.append(idempotent)
        return await operation(MagicMock())

    monkeypatch.setattr(mutation_handlers, "run_transaction", _recording_run_tx)
    monkeypatch.setattr(
        executors,
        "update_user_availability_profile_row",
        AsyncMock(return_value=UserAvailabilityProfile(user_id=222, is_paused=True, created_at=t0, updated_at=t1)),
    )
    await set_user_availability_paused(user_id=222, is_paused=True, curr_time=t1)
    assert tx_idempotency == [False]


def test_user_availability_cache_ttl_configuration():
    assert availability_cache.USER_AVAILABILITY_CACHE_TTL_SECONDS == 21_600
    assert (
        availability_cache._user_availability_cache._cache.ttl == availability_cache.USER_AVAILABILITY_CACHE_TTL_SECONDS
    )
