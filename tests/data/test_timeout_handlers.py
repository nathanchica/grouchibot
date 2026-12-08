from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

from data import client
from data.common.clock import freeze_time, override_clock, utc_now
from data.timeout import cache as timeout_cache
from data.timeout import executors
from data.timeout.cache import clear_timeouts_cache
from data.timeout.models import UserTimeout
from data.timeout.mutations import delete_expired_user_timeouts, delete_user_timeout, update_user_timeout
from data.timeout.queries import get_user_timeout, get_user_timeouts


@pytest.fixture(autouse=True)
def _clean_timeout_cache(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    clear_timeouts_cache()

    @asynccontextmanager
    async def _fake_session_ctx() -> AsyncIterator[MagicMock]:
        yield MagicMock()

    monkeypatch.setattr(client, "get_session", _fake_session_ctx)
    monkeypatch.setattr(client, "get_transaction", _fake_session_ctx)
    yield
    clear_timeouts_cache()


async def test_get_user_timeout_uses_cache_and_filters_expired(monkeypatch: pytest.MonkeyPatch):
    t0 = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    active = UserTimeout(
        server_id=111,
        user_id=222,
        moderator_id=333,
        created_at=t0,
        expires_at=t0 + timedelta(minutes=10),
    )
    select_server_mock = AsyncMock(return_value=[active])
    select_one_mock = AsyncMock(return_value=active)
    monkeypatch.setattr(executors, "select_server_timeouts", select_server_mock)
    monkeypatch.setattr(executors, "select_user_timeout", select_one_mock)

    with freeze_time(t0):
        first = await get_user_timeout(server_id="111", user_id="222")
        second = await get_user_timeout(server_id=111, user_id=222)
        assert first is not None and first.expires_at == active.expires_at
        assert second is not None and second is not first
        assert select_server_mock.await_count == 1
        assert select_one_mock.await_count == 0

    # Once time passes expiration, cache check still returns None
    with freeze_time(t0 + timedelta(minutes=10)):
        assert await get_user_timeout(server_id=111, user_id=222) is None
        # include_expired bypasses cache and reads expired row
        expired = await get_user_timeout(server_id=111, user_id=222, include_expired=True)
        assert expired is active
        assert select_one_mock.await_count == 1
        assert select_one_mock.await_args.kwargs["include_expired"] is True


async def test_get_user_timeouts_filters_active_by_default(monkeypatch: pytest.MonkeyPatch):
    t0 = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    expired = UserTimeout(
        server_id=111,
        user_id=222,
        moderator_id=333,
        created_at=t0 - timedelta(hours=1),
        expires_at=t0,
    )
    active = UserTimeout(
        server_id=111,
        user_id=444,
        moderator_id=333,
        created_at=t0,
        expires_at=t0 + timedelta(minutes=5),
    )
    select_server_mock = AsyncMock(return_value=[expired, active])
    monkeypatch.setattr(executors, "select_server_timeouts", select_server_mock)

    with freeze_time(t0):
        only_active = await get_user_timeouts(server_id=111)
        assert only_active == [active]
        assert select_server_mock.await_args.kwargs["include_expired"] is False

        all_rows = await get_user_timeouts(server_id=111, include_expired=True)
        assert all_rows == [expired, active]
        assert select_server_mock.await_args.kwargs["include_expired"] is True


async def test_update_delete_and_prune_timeouts(monkeypatch: pytest.MonkeyPatch):
    t0 = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    saved = UserTimeout(
        server_id=111,
        user_id=222,
        moderator_id=333,
        created_at=t0,
        expires_at=t0 + timedelta(minutes=15),
    )
    select_server_mock = AsyncMock(return_value=[])
    upsert_mock = AsyncMock(return_value=saved)
    delete_mock = AsyncMock(return_value=saved)
    prune_mock = AsyncMock(return_value=3)
    monkeypatch.setattr(executors, "select_server_timeouts", select_server_mock)
    monkeypatch.setattr(executors, "upsert_user_timeout_row", upsert_mock)
    monkeypatch.setattr(executors, "delete_user_timeout_row", delete_mock)
    monkeypatch.setattr(executors, "delete_expired_user_timeout_rows", prune_mock)

    with freeze_time(t0):
        with pytest.raises(ValueError, match="must be different"):
            await update_user_timeout(
                server_id=111,
                user_id=222,
                moderator_id="222",
                expires_at=t0 + timedelta(minutes=5),
            )
        with pytest.raises(ValueError, match="in the future"):
            await update_user_timeout(
                server_id=111,
                user_id=222,
                moderator_id=333,
                expires_at=t0,
            )

        # Warm cache with empty state
        assert await get_user_timeout(server_id=111, user_id=222) is None
        assert select_server_mock.await_count == 1

        res = await update_user_timeout(
            server_id="111",
            user_id="222",
            moderator_id="333",
            expires_at=t0 + timedelta(minutes=15),
        )
        assert res is saved
        upsert_mock.assert_awaited_once()
        assert upsert_mock.await_args.kwargs["expires_at"] == t0 + timedelta(minutes=15)

        # Cache invalidated by update
        select_server_mock.return_value = [saved]
        loaded = await get_user_timeout(server_id=111, user_id=222)
        assert loaded is not None and loaded.user_id == 222
        assert select_server_mock.await_count == 2

        removed = await delete_user_timeout(server_id=111, user_id=222)
        assert removed is saved
        assert delete_mock.await_args.kwargs["include_expired"] is False

        select_server_mock.return_value = []
        assert await get_user_timeout(server_id=111, user_id=222) is None
        assert select_server_mock.await_count == 3

        assert await delete_expired_user_timeouts() == 3
        prune_mock.assert_awaited_once()
        await get_user_timeout(server_id=111, user_id=222)
        assert select_server_mock.await_count == 4


async def test_get_user_timeout_clones_only_matching_entry_and_prune_pins_clock(monkeypatch: pytest.MonkeyPatch):
    t1 = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    t2 = datetime(2026, 12, 7, 12, 5, 0, tzinfo=UTC)
    first_timeout = UserTimeout(
        server_id=111,
        user_id=222,
        moderator_id=333,
        created_at=t1,
        expires_at=t1 + timedelta(minutes=10),
    )
    second_timeout = UserTimeout(
        server_id=111,
        user_id=444,
        moderator_id=333,
        created_at=t1,
        expires_at=t1 + timedelta(minutes=20),
    )
    monkeypatch.setattr(executors, "select_server_timeouts", AsyncMock(return_value=[first_timeout, second_timeout]))

    clone_spy = MagicMock(side_effect=timeout_cache.clone_user_timeout)
    monkeypatch.setattr(timeout_cache, "clone_user_timeout", clone_spy)

    with freeze_time(t1):
        loaded = await get_user_timeout(server_id=111, user_id=222)
    assert loaded is not None and loaded.user_id == 222
    assert clone_spy.call_count == 1

    # Verify delete_expired_user_timeouts pins clock across executors
    ticks = iter([t1, t2])
    observed: list[datetime] = []

    async def _fake_prune(*, session):
        del session
        observed.append(utc_now())
        observed.append(utc_now())
        return 1

    monkeypatch.setattr(executors, "delete_expired_user_timeout_rows", AsyncMock(side_effect=_fake_prune))
    with override_clock(lambda: next(ticks)):
        assert await delete_expired_user_timeouts() == 1
        assert utc_now() == t2
    assert observed == [t1, t1]
