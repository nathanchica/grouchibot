from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError

from data import client
from data.availability import executors as availability_executors
from data.availability.cache import (
    clear_user_availability_cache,
    get_cached_user_availability,
    peek_cached_user_availability,
)
from data.user_settings import cache as user_settings_cache
from data.user_settings import executors
from data.user_settings.cache import clear_user_settings_cache, peek_cached_user_settings
from data.user_settings.models import UserSettings
from data.user_settings.mutations import delete_user_settings, update_user_settings
from data.user_settings.queries import get_user_settings
from domain.user_settings.constants import USER_TIMEZONE_MAX_LENGTH
from tests.data.helpers import await_args, await_kwargs
from utils.types import UNSET


@pytest.fixture(autouse=True)
def _clean_user_settings_cache(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    clear_user_settings_cache()
    clear_user_availability_cache()
    fake_session = MagicMock()

    @asynccontextmanager
    async def _fake_session_ctx() -> AsyncIterator[MagicMock]:
        yield fake_session

    monkeypatch.setattr(client, "get_session", _fake_session_ctx)
    monkeypatch.setattr(client, "get_transaction", _fake_session_ctx)
    yield
    clear_user_settings_cache()
    clear_user_availability_cache()


async def test_get_user_settings_defaults_cache_cloning_and_peek(monkeypatch: pytest.MonkeyPatch):
    select_mock = AsyncMock(return_value=None)
    monkeypatch.setattr(executors, "select_user_settings", select_mock)

    assert peek_cached_user_settings(user_id=222) is None

    first = await get_user_settings(user_id=222)
    second = await get_user_settings(user_id=222)
    assert first.user_id == 222
    assert first.timezone is None
    assert second is not first
    assert select_mock.await_count == 1

    peeked = peek_cached_user_settings(user_id=222)
    assert peeked is not None
    assert peeked is not first
    assert peeked.user_id == 222
    assert peeked.timezone is None

    # Bypassing cache reads directly from DB
    stored = UserSettings(user_id=222, timezone="America/Los_Angeles")
    select_mock.return_value = stored
    uncached = await get_user_settings(user_id=222, use_cache=False)
    assert uncached.timezone == "America/Los_Angeles"
    assert select_mock.await_count == 2


async def test_get_user_settings_cache_scope_isolates_across_db_lifecycle_ids(monkeypatch: pytest.MonkeyPatch):
    lifecycle_id = 1
    monkeypatch.setattr(client, "is_client_initialized", lambda: True)
    monkeypatch.setattr(client, "get_db_lifecycle_id", lambda: lifecycle_id)

    first_settings = UserSettings(user_id=222, timezone="America/Los_Angeles")
    second_settings = UserSettings(user_id=222, timezone="Europe/London")
    select_mock = AsyncMock(side_effect=[first_settings, second_settings])
    monkeypatch.setattr(executors, "select_user_settings", select_mock)

    loaded_1 = await get_user_settings(user_id=222)
    assert loaded_1.timezone == "America/Los_Angeles"
    assert select_mock.await_count == 1

    # Advancing DB lifecycle ID forces a fresh DB read under the new lifecycle state
    lifecycle_id = 2
    loaded_2 = await get_user_settings(user_id=222)
    assert loaded_2.timezone == "Europe/London"
    assert select_mock.await_count == 2


async def test_update_user_settings_canonicalizes_and_invalidates_cache(monkeypatch: pytest.MonkeyPatch):
    initial = UserSettings(user_id=222, timezone=None)
    select_mock = AsyncMock(return_value=initial)
    upsert_mock = AsyncMock(return_value=UserSettings(user_id=222, timezone="America/Los_Angeles"))
    delete_avail_mock = AsyncMock(return_value=False)
    monkeypatch.setattr(executors, "select_user_settings", select_mock)
    monkeypatch.setattr(executors, "upsert_user_settings_row", upsert_mock)
    monkeypatch.setattr(availability_executors, "delete_user_availability_profile_row", delete_avail_mock)

    # Warm cache
    cached = await get_user_settings(user_id=222)
    assert cached.timezone is None
    assert select_mock.await_count == 1

    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    saved = await update_user_settings(
        user_id=222,
        curr_time=t0,
        timezone="america/los_angeles",
    )
    assert saved.timezone == "America/Los_Angeles"
    upsert_mock.assert_awaited_once()
    assert await_kwargs(upsert_mock)["user_id"] == 222
    assert await_kwargs(upsert_mock)["curr_time"] == t0
    assert await_kwargs(upsert_mock)["timezone"] == "America/Los_Angeles"
    assert peek_cached_user_settings(user_id=222) is None

    # Cache was invalidated so next read hits DB again
    select_mock.return_value = UserSettings(user_id=222, timezone="America/Los_Angeles")
    refetched = await get_user_settings(user_id=222)
    assert refetched.timezone == "America/Los_Angeles"
    assert select_mock.await_count == 2

    # Whitespace + UTC case normalization, UNSET partial update, and None clear
    await update_user_settings(user_id=222, curr_time=t0, timezone="  utc  ")
    assert await_kwargs(upsert_mock)["timezone"] == "UTC"

    await update_user_settings(user_id=222, curr_time=t0)
    assert await_kwargs(upsert_mock)["timezone"] is UNSET

    await update_user_settings(user_id=222, curr_time=t0, timezone=None)
    assert await_kwargs(upsert_mock)["timezone"] is None
    delete_avail_mock.assert_awaited_once()
    assert await_kwargs(delete_avail_mock)["user_id"] == 222


async def test_update_user_settings_invalidates_cache_on_transaction_failure(monkeypatch: pytest.MonkeyPatch):
    select_mock = AsyncMock(return_value=UserSettings(user_id=222, timezone="UTC"))
    monkeypatch.setattr(executors, "select_user_settings", select_mock)
    monkeypatch.setattr(executors, "upsert_user_settings_row", AsyncMock(side_effect=RuntimeError("db write failed")))

    await get_user_settings(user_id=222)
    assert peek_cached_user_settings(user_id=222) is not None

    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    with pytest.raises(RuntimeError, match="db write failed"):
        await update_user_settings(user_id=222, curr_time=t0, timezone="Europe/London")

    assert peek_cached_user_settings(user_id=222) is None


async def test_update_user_settings_rejects_invalid_inputs_and_normalizes_curr_time(monkeypatch: pytest.MonkeyPatch):
    upsert_mock = AsyncMock(return_value=UserSettings(user_id=222, timezone="UTC"))
    monkeypatch.setattr(executors, "upsert_user_settings_row", upsert_mock)

    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    for bad_tz in (
        "",
        "   ",
        "PST",
        "Mars/Olympus",
        "Factory",
        "localtime",
        "America/" + ("x" * USER_TIMEZONE_MAX_LENGTH),
        123,
    ):
        with pytest.raises(ValidationError):
            await update_user_settings(user_id=222, curr_time=t0, timezone=bad_tz)  # type: ignore[arg-type]

    for bad_user_id in (0, -1, True, "abc", None):
        with pytest.raises(ValidationError):
            await update_user_settings(user_id=bad_user_id, curr_time=t0, timezone="UTC")  # type: ignore[arg-type]

    expected_utc = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    naive = datetime(2026, 12, 9, 12, 0, 0)
    pst = datetime(2026, 12, 9, 4, 0, 0, tzinfo=timezone(timedelta(hours=-8)))

    await update_user_settings(user_id=222, curr_time=naive, timezone="UTC")
    assert await_kwargs(upsert_mock)["curr_time"] == expected_utc
    assert await_kwargs(upsert_mock)["curr_time"].tzinfo == UTC

    await update_user_settings(user_id=222, curr_time=pst, timezone="UTC")
    assert await_kwargs(upsert_mock)["curr_time"] == expected_utc
    assert await_kwargs(upsert_mock)["curr_time"].tzinfo == UTC

    with pytest.raises(ValidationError):
        await update_user_settings(
            user_id=222,
            curr_time="2026-12-09T12:00:00Z",  # type: ignore[arg-type]
            timezone="UTC",
        )


async def test_delete_user_settings_invalidates_cache_and_handles_missing(monkeypatch: pytest.MonkeyPatch):
    existing = UserSettings(user_id=222, timezone="America/Los_Angeles")
    select_mock = AsyncMock(return_value=existing)
    delete_mock = AsyncMock(return_value=existing)
    monkeypatch.setattr(executors, "select_user_settings", select_mock)
    monkeypatch.setattr(executors, "delete_user_settings_row", delete_mock)

    await get_user_settings(user_id=222)
    assert select_mock.await_count == 1
    assert peek_cached_user_settings(user_id=222) is not None

    deleted = await delete_user_settings(user_id=222)
    assert deleted is existing
    delete_mock.assert_awaited_once()
    assert peek_cached_user_settings(user_id=222) is None

    select_mock.return_value = None
    after = await get_user_settings(user_id=222)
    assert after.timezone is None
    assert select_mock.await_count == 2

    delete_mock.return_value = None
    assert await delete_user_settings(user_id=222) is None


async def test_get_user_settings_records_cache_hit_and_miss_metrics(monkeypatch: pytest.MonkeyPatch):
    from data.metrics.constants import GLOBAL_METRIC_SERVER_ID, MetricName, MetricUserType
    from data.metrics.types import FlushUsageMetricsResult
    from utils.metrics import MetricsCollector, set_metrics_collector

    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    flush_mock = AsyncMock(return_value=FlushUsageMetricsResult(0, 0))
    collector = MetricsCollector(flush_fn=flush_mock, now_fn=lambda: t0)
    set_metrics_collector(collector)

    monkeypatch.setattr(executors, "select_user_settings", AsyncMock(return_value=None))
    await get_user_settings(user_id=222)
    await get_user_settings(user_id=222)

    await collector.flush_once()
    counters, _, _ = await_args(flush_mock)
    counter_map = {(c.server_id, c.metric_key): (c.delta, c.user_type) for c in counters}
    assert counter_map[(GLOBAL_METRIC_SERVER_ID, MetricName.CACHE_USER_SETTINGS_MISS)] == (1, MetricUserType.SYSTEM)
    assert counter_map[(GLOBAL_METRIC_SERVER_ID, MetricName.CACHE_USER_SETTINGS_HIT)] == (1, MetricUserType.SYSTEM)


async def test_clearing_or_deleting_user_settings_wipes_availability_and_invalidates_cache(
    monkeypatch: pytest.MonkeyPatch,
):
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    monkeypatch.setattr(availability_executors, "select_user_availability_profile", AsyncMock(return_value=None))
    await get_cached_user_availability(user_id=222)
    assert peek_cached_user_availability(user_id=222) is not None

    upsert_mock = AsyncMock(return_value=UserSettings(user_id=222, timezone="America/Los_Angeles"))
    delete_avail_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(executors, "upsert_user_settings_row", upsert_mock)
    monkeypatch.setattr(availability_executors, "delete_user_availability_profile_row", delete_avail_mock)

    # Updating timezone to another value preserves saved availability & its cache
    await update_user_settings(user_id=222, curr_time=t0, timezone="Europe/London")
    delete_avail_mock.assert_not_awaited()
    assert peek_cached_user_availability(user_id=222) is not None

    # UNSET also preserves saved availability & its cache
    await update_user_settings(user_id=222, curr_time=t0)
    delete_avail_mock.assert_not_awaited()
    assert peek_cached_user_availability(user_id=222) is not None

    # Setting timezone=None atomically deletes availability profile & invalidates availability cache
    await update_user_settings(user_id=222, curr_time=t0, timezone=None)
    delete_avail_mock.assert_awaited_once()
    assert peek_cached_user_availability(user_id=222) is None

    # Failure during transaction still invalidates availability cache on timezone=None
    await get_cached_user_availability(user_id=222)
    assert peek_cached_user_availability(user_id=222) is not None
    monkeypatch.setattr(
        availability_executors,
        "delete_user_availability_profile_row",
        AsyncMock(side_effect=RuntimeError("avail delete failed")),
    )
    with pytest.raises(RuntimeError, match="avail delete failed"):
        await update_user_settings(user_id=222, curr_time=t0, timezone=None)
    assert peek_cached_user_availability(user_id=222) is None

    # Deleting user settings also invalidates availability cache
    await get_cached_user_availability(user_id=222)
    assert peek_cached_user_availability(user_id=222) is not None
    monkeypatch.setattr(
        executors,
        "delete_user_settings_row",
        AsyncMock(return_value=UserSettings(user_id=222, timezone="UTC")),
    )
    await delete_user_settings(user_id=222)
    assert peek_cached_user_availability(user_id=222) is None


def test_user_settings_cache_ttl_configuration():
    assert user_settings_cache.USER_SETTINGS_CACHE_TTL_SECONDS == 21_600
    assert user_settings_cache._user_settings_cache._cache.ttl == user_settings_cache.USER_SETTINGS_CACHE_TTL_SECONDS
