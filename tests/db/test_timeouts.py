import asyncio
import logging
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


async def test_get_active_user_timeout_uses_cache_and_direct_lookup():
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
    col.find_one = AsyncMock(side_effect=[active_doc, expired_doc, None])
    mock_db = _mock_timeouts_db(col)

    found = await get_active_user_timeout(db=mock_db, server_id=" 111 ", user_id=" 222 ")
    assert found is not None
    assert found.user_id == "222"

    assert await get_active_user_timeout(db=mock_db, server_id="111", user_id="999") is None
    assert await get_active_user_timeout(db=mock_db, server_id="111", user_id="444") is None
    col.find.assert_called_once()

    assert invalidate_server_timeouts_cache(db=mock_db, server_id=" 111 ") is True
    assert invalidate_server_timeouts_cache(db=mock_db, server_id="111") is False

    col.find.return_value = _AsyncDocCursor([])
    assert await get_active_user_timeout(db=mock_db, server_id="111", user_id="222") is None
    assert col.find.call_count == 2

    direct = await get_active_user_timeout(db=mock_db, server_id="111", user_id="222", use_cache=False)
    assert direct is not None and direct.user_id == "222"
    assert await get_active_user_timeout(db=mock_db, server_id="111", user_id="444", use_cache=False) is None
    assert await get_active_user_timeout(db=mock_db, server_id="111", user_id="999", use_cache=False) is None
    assert col.find_one.await_count == 3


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
        assert (await get_active_user_timeout(db=mock_db, server_id="111", user_id="222")) is not None
        current_now = base_now + timedelta(seconds=5)
        assert (await get_active_user_timeout(db=mock_db, server_id="111", user_id="222")) is None

    col.find.assert_called_once()


async def test_fetch_active_timeout_handles_guilds_timeouts_and_errors(caplog: pytest.LogCaptureFixture):
    assert await fetch_active_timeout(db=MagicMock(), guild_id=None, user_id=222) is None

    with pytest.raises(ValueError, match="timeout_seconds must be positive"):
        await fetch_active_timeout(db=MagicMock(), guild_id=111, user_id=222, timeout_seconds=0)

    expected = MagicMock()
    with patch("db.timeouts.get_active_user_timeout", new=AsyncMock(return_value=expected)) as mock_get:
        assert await fetch_active_timeout(db=MagicMock(), guild_id=111, user_id=222, timeout_seconds=None) is expected
        mock_get.assert_awaited_once()

    with pytest.raises(TimeoutLookupError, match="Failed to verify active timeout status"):
        await fetch_active_timeout(db=None, guild_id=111, user_id=222)  # type: ignore[arg-type]

    broken_col = MagicMock()
    broken_col.find.side_effect = RuntimeError("db outage")
    with (
        caplog.at_level(logging.ERROR, logger="db.timeouts"),
        pytest.raises(TimeoutLookupError, match="Failed to verify active timeout status"),
    ):
        await fetch_active_timeout(db=_mock_timeouts_db(broken_col), guild_id=111, user_id=222)
    assert any(
        rec.levelno == logging.ERROR and "Failed to check active timeout for user 222 in server 111" in rec.message
        for rec in caplog.records
    )

    async def slow_lookup(*, db, server_id, user_id):
        await asyncio.sleep(0.2)
        return None

    with (
        patch("db.timeouts.get_active_user_timeout", side_effect=slow_lookup),
        pytest.raises(TimeoutLookupError, match="Failed to verify active timeout status"),
    ):
        await fetch_active_timeout(db=MagicMock(), guild_id=111, user_id=222, timeout_seconds=0.01)

    assert is_database_error(exc=TimeoutLookupError("fail")) is True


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

    items = await list_active_timeouts(db=mock_db, server_id=" 111 ")
    assert [item.user_id for item in items] == ["222", "333"]
    cursor.sort.assert_called_once_with("expires_at", pymongo.ASCENDING)


async def test_set_and_cancel_user_timeout_invalidate_cache_and_guard_errors():
    now = datetime.now(UTC)
    naive_expiry = (now + timedelta(minutes=15)).replace(tzinfo=None)
    utc_expiry = naive_expiry.replace(tzinfo=UTC)

    col = MagicMock()
    col.find = MagicMock(return_value=_AsyncDocCursor([]))
    col.find_one_and_update = AsyncMock(
        return_value={
            "server_id": "111",
            "user_id": "222",
            "moderator_id": "333",
            "created_at": now,
            "expires_at": utc_expiry,
        }
    )
    col.find_one_and_delete = AsyncMock(
        side_effect=[
            {
                "server_id": "111",
                "user_id": "222",
                "moderator_id": "333",
                "created_at": now,
                "expires_at": utc_expiry,
            },
            None,
        ]
    )
    mock_db = _mock_timeouts_db(col)

    # Warm empty cache
    assert await get_active_user_timeout(db=mock_db, server_id="111", user_id="222") is None

    saved = await set_user_timeout(
        db=mock_db,
        server_id=" 111 ",
        user_id=" 222 ",
        moderator_id=" 333 ",
        expires_at=naive_expiry,
    )
    assert saved.user_id == "222"
    assert saved.expires_at == utc_expiry
    col.find_one_and_update.assert_awaited_once()
    assert col.find_one_and_update.await_args.kwargs["upsert"] is True
    assert col.find_one_and_update.await_args.kwargs["return_document"] == ReturnDocument.AFTER
    assert col.find_one_and_update.await_args.args[1]["$set"]["expires_at"] == utc_expiry

    # Cache invalidated by set_user_timeout
    col.find.return_value = _AsyncDocCursor([saved.to_dict()])
    assert (await get_active_user_timeout(db=mock_db, server_id="111", user_id="222")) is not None

    removed = await cancel_user_timeout(db=mock_db, server_id=" 111 ", user_id=" 222 ")
    assert removed is not None and removed.user_id == "222"
    delete_query = col.find_one_and_delete.await_args_list[0].args[0]
    assert delete_query["server_id"] == "111"
    assert delete_query["user_id"] == "222"
    assert isinstance(delete_query["expires_at"]["$gt"], datetime)

    # Cache invalidated by cancel_user_timeout
    col.find.return_value = _AsyncDocCursor([])
    assert await get_active_user_timeout(db=mock_db, server_id="111", user_id="222") is None
    assert await cancel_user_timeout(db=mock_db, server_id="111", user_id="222") is None

    col.find_one_and_update = AsyncMock(return_value=None)
    with pytest.raises(RuntimeError, match="Failed to upsert timeout"):
        await set_user_timeout(
            db=mock_db,
            server_id="111",
            user_id="222",
            moderator_id="333",
            expires_at=utc_expiry,
        )
