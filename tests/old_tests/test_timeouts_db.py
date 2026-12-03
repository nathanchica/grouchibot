import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pymongo
import pytest
from pymongo import ReturnDocument

from db.constants import COLLECTION_USER_TIMEOUTS
from db.errors import TimeoutLookupError, is_database_error
from db.timeouts import (
    cancel_user_timeout,
    clear_timeouts_cache,
    fetch_active_timeout,
    get_active_user_timeout,
    invalidate_server_timeouts_cache,
    list_active_timeouts,
    set_user_timeout,
)


class _AsyncDocCursor:
    def __init__(self, docs: list[dict]):
        self._docs = docs
        self.sort = MagicMock(return_value=self)

    def __aiter__(self):
        self._iter = iter(self._docs)
        return self

    async def __anext__(self):
        try:
            return next(self._iter)
        except StopIteration as err:
            raise StopAsyncIteration from err


def _mock_timeouts_db(collection: MagicMock) -> MagicMock:
    mock_db = MagicMock()
    mock_db.__getitem__.side_effect = lambda name: collection if name == COLLECTION_USER_TIMEOUTS else MagicMock()
    return mock_db


@pytest.fixture(autouse=True)
def _reset_timeout_cache():
    clear_timeouts_cache()
    yield
    clear_timeouts_cache()


async def test_get_active_user_timeout_uses_cache_and_filters_expired():
    now = datetime.now(UTC)
    active_doc = {
        "server_id": "111",
        "user_id": "222",
        "moderator_id": "333",
        "created_at": now - timedelta(minutes=1),
        "expires_at": now + timedelta(minutes=10),
    }
    expired_doc = {
        "server_id": "111",
        "user_id": "444",
        "moderator_id": "333",
        "created_at": now - timedelta(minutes=20),
        "expires_at": now - timedelta(seconds=1),
    }
    col = MagicMock()
    col.find = MagicMock(return_value=_AsyncDocCursor([active_doc, expired_doc]))
    col.find_one = AsyncMock(return_value=None)
    mock_db = _mock_timeouts_db(col)

    found = await get_active_user_timeout(db=mock_db, server_id="111", user_id="222")
    assert found is not None
    assert found.user_id == "222"

    # Second call hits TTL cache (no additional DB query)
    missing = await get_active_user_timeout(db=mock_db, server_id="111", user_id="999")
    assert missing is None
    assert await get_active_user_timeout(db=mock_db, server_id="111", user_id="444") is None
    col.find.assert_called_once()

    # Invalidation forces fresh DB load
    assert invalidate_server_timeouts_cache(db=mock_db, server_id="111") is True
    col.find.return_value = _AsyncDocCursor([])
    assert await get_active_user_timeout(db=mock_db, server_id="111", user_id="222") is None
    assert col.find.call_count == 2

    # use_cache=False queries find_one directly
    col.find_one.return_value = active_doc
    direct = await get_active_user_timeout(db=mock_db, server_id="111", user_id="222", use_cache=False)
    assert direct is not None
    col.find_one.assert_awaited_once()


async def test_get_active_user_timeout_returns_none_once_cached_expiry_passes():
    base_now = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)
    current_now = base_now
    active_doc = {
        "server_id": "111",
        "user_id": "222",
        "moderator_id": "333",
        "created_at": base_now - timedelta(minutes=5),
        "expires_at": base_now + timedelta(seconds=5),
    }
    col = MagicMock()
    col.find = MagicMock(return_value=_AsyncDocCursor([active_doc]))
    mock_db = _mock_timeouts_db(col)

    mock_datetime = MagicMock(wraps=datetime)
    mock_datetime.now.side_effect = lambda _tz=None: current_now

    with patch("db.timeouts.datetime", mock_datetime):
        cached = await get_active_user_timeout(db=mock_db, server_id="111", user_id="222")
        assert cached is not None
        assert cached.user_id == "222"

        # Advance time past expires_at; cached map entry is now expired without re-querying MongoDB
        current_now = base_now + timedelta(seconds=5)
        assert await get_active_user_timeout(db=mock_db, server_id="111", user_id="222") is None

    col.find.assert_called_once()


async def test_set_and_cancel_user_timeout_upsert_and_invalidate_cache():
    now = datetime.now(UTC)
    expires_at = now + timedelta(minutes=15)

    col = MagicMock()
    col.find = MagicMock(return_value=_AsyncDocCursor([]))
    col.find_one_and_update = AsyncMock(
        return_value={
            "server_id": "111",
            "user_id": "222",
            "moderator_id": "333",
            "created_at": now,
            "expires_at": expires_at,
        }
    )
    col.find_one_and_delete = AsyncMock(
        return_value={
            "server_id": "111",
            "user_id": "222",
            "moderator_id": "333",
            "created_at": now,
            "expires_at": expires_at,
        }
    )
    mock_db = _mock_timeouts_db(col)

    # Warm cache with empty map
    assert await get_active_user_timeout(db=mock_db, server_id="111", user_id="222") is None

    saved = await set_user_timeout(
        db=mock_db,
        server_id="111",
        user_id="222",
        moderator_id="333",
        expires_at=expires_at,
    )
    assert saved.user_id == "222"
    assert saved.moderator_id == "333"
    col.find_one_and_update.assert_awaited_once()
    assert col.find_one_and_update.await_args.kwargs["upsert"] is True
    assert col.find_one_and_update.await_args.kwargs["return_document"] == ReturnDocument.AFTER

    # Cache was invalidated by set_user_timeout
    col.find.return_value = _AsyncDocCursor([saved.to_dict()])
    cached_after_set = await get_active_user_timeout(db=mock_db, server_id="111", user_id="222")
    assert cached_after_set is not None

    removed = await cancel_user_timeout(db=mock_db, server_id="111", user_id="222")
    assert removed is not None and removed.user_id == "222"
    col.find_one_and_delete.assert_awaited_once()

    # Cache was invalidated by cancel_user_timeout
    col.find.return_value = _AsyncDocCursor([])
    assert await get_active_user_timeout(db=mock_db, server_id="111", user_id="222") is None

    # Canceling when not timed out returns None
    col.find_one_and_delete.return_value = None
    assert await cancel_user_timeout(db=mock_db, server_id="111", user_id="222") is None


async def test_set_user_timeout_raises_if_find_one_and_update_returns_none():
    col = MagicMock()
    col.find_one_and_update = AsyncMock(return_value=None)
    mock_db = _mock_timeouts_db(col)

    with pytest.raises(RuntimeError, match="Failed to upsert timeout"):
        await set_user_timeout(
            db=mock_db,
            server_id="111",
            user_id="222",
            moderator_id="333",
            expires_at=datetime.now(UTC) + timedelta(minutes=5),
        )


async def test_list_active_timeouts_sorts_and_filters_expired():
    now = datetime.now(UTC)
    doc_1 = {
        "server_id": "111",
        "user_id": "222",
        "moderator_id": "999",
        "created_at": now,
        "expires_at": now + timedelta(minutes=5),
    }
    doc_2 = {
        "server_id": "111",
        "user_id": "333",
        "moderator_id": "999",
        "created_at": now,
        "expires_at": now + timedelta(days=1),
    }
    expired = {
        "server_id": "111",
        "user_id": "444",
        "moderator_id": "999",
        "created_at": now - timedelta(hours=2),
        "expires_at": now - timedelta(seconds=10),
    }

    cursor = _AsyncDocCursor([doc_1, doc_2, expired])
    col = MagicMock()
    col.find = MagicMock(return_value=cursor)
    mock_db = _mock_timeouts_db(col)

    items = await list_active_timeouts(db=mock_db, server_id="111")
    assert [item.user_id for item in items] == ["222", "333"]
    cursor.sort.assert_called_once_with("expires_at", pymongo.ASCENDING)


async def test_fetch_active_timeout_returns_none_outside_guild_and_fails_closed_on_error():
    assert await fetch_active_timeout(db=MagicMock(), guild_id=None, user_id=222) is None

    with pytest.raises(TimeoutLookupError, match="Failed to verify active timeout status"):
        await fetch_active_timeout(db=None, guild_id=111, user_id=222)  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="timeout_seconds must be positive"):
        await fetch_active_timeout(db=MagicMock(), guild_id=111, user_id=222, timeout_seconds=0)

    broken_col = MagicMock()
    broken_col.find.side_effect = RuntimeError("db outage")
    broken_db = _mock_timeouts_db(broken_col)
    with pytest.raises(TimeoutLookupError, match="Failed to verify active timeout status"):
        await fetch_active_timeout(db=broken_db, guild_id=111, user_id=222)

    async def slow_lookup(*, db, server_id, user_id):
        await asyncio.sleep(0.2)
        return None

    with (
        patch("db.timeouts.get_active_user_timeout", side_effect=slow_lookup),
        pytest.raises(TimeoutLookupError, match="Failed to verify active timeout status"),
    ):
        await fetch_active_timeout(db=MagicMock(), guild_id=111, user_id=222, timeout_seconds=0.01)

    assert is_database_error(exc=TimeoutLookupError("fail")) is True


async def test_set_user_timeout_overwrites_existing_and_invalidate_missing_returns_false():
    now = datetime.now(UTC)
    first_expiry = now + timedelta(minutes=15)
    second_expiry = now + timedelta(hours=2)

    col = MagicMock()
    col.find = MagicMock(return_value=_AsyncDocCursor([]))
    col.find_one_and_update = AsyncMock(
        side_effect=[
            {
                "server_id": "111",
                "user_id": "222",
                "moderator_id": "333",
                "created_at": now,
                "expires_at": first_expiry,
            },
            {
                "server_id": "111",
                "user_id": "222",
                "moderator_id": "444",
                "created_at": now,
                "expires_at": second_expiry,
            },
        ]
    )
    mock_db = _mock_timeouts_db(col)

    assert invalidate_server_timeouts_cache(db=mock_db, server_id="111") is False

    first = await set_user_timeout(
        db=mock_db,
        server_id="111",
        user_id="222",
        moderator_id="333",
        expires_at=first_expiry,
    )
    col.find.return_value = _AsyncDocCursor([first.to_dict()])
    assert (await get_active_user_timeout(db=mock_db, server_id="111", user_id="222")).expires_at == first_expiry

    updated = await set_user_timeout(
        db=mock_db,
        server_id="111",
        user_id="222",
        moderator_id="444",
        expires_at=second_expiry,
    )
    assert updated.moderator_id == "444"
    assert updated.expires_at == second_expiry

    col.find.return_value = _AsyncDocCursor([updated.to_dict()])
    cached = await get_active_user_timeout(db=mock_db, server_id="111", user_id="222")
    assert cached is not None
    assert cached.moderator_id == "444"
    assert cached.expires_at == second_expiry


async def test_cancel_user_timeout_filters_only_unexpired_documents():
    col = MagicMock()
    col.find_one_and_delete = AsyncMock(return_value=None)
    mock_db = _mock_timeouts_db(col)

    assert await cancel_user_timeout(db=mock_db, server_id=" 111 ", user_id=" 222 ") is None
    query = col.find_one_and_delete.await_args.args[0]
    assert query["server_id"] == "111"
    assert query["user_id"] == "222"
    assert isinstance(query["expires_at"]["$gt"], datetime)
