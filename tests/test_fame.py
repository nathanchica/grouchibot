from unittest.mock import AsyncMock, MagicMock

from pymongo.errors import DuplicateKeyError

from db.constants import COLLECTION_FAME_TRANSACTIONS, COLLECTION_USER_FAME_TOTALS
from db.fame import get_user_fame, get_user_fame_profile, raise_user_fame


async def test_get_user_fame_profile_no_data_returns_zero_read_only():
    mock_db = MagicMock()
    mock_totals = MagicMock()
    mock_totals.find_one = AsyncMock(return_value=None)
    mock_totals.insert_one = AsyncMock()
    mock_totals.find_one_and_update = AsyncMock()
    mock_db.__getitem__.side_effect = lambda name: mock_totals if name == COLLECTION_USER_FAME_TOTALS else MagicMock()

    profile = await get_user_fame_profile(mock_db, server_id="guild_1", user_id="user_unknown")

    assert profile.server_id == "guild_1"
    assert profile.user_id == "user_unknown"
    assert profile.total_fame == 0
    assert profile.last_famed_at is None

    # Crucial: verify check is read-only and did not write anything to database
    mock_totals.find_one.assert_called_once_with({"server_id": "guild_1", "user_id": "user_unknown"})
    mock_totals.insert_one.assert_not_called()
    mock_totals.find_one_and_update.assert_not_called()


async def test_get_user_fame_profile_with_existing_data():
    from datetime import UTC, datetime

    now = datetime.now(UTC)
    mock_db = MagicMock()
    mock_totals = MagicMock()
    mock_totals.find_one = AsyncMock(
        return_value={
            "server_id": "guild_1",
            "user_id": "user_pro",
            "total_fame": 1337,
            "last_famed_at": now,
        }
    )
    mock_db.__getitem__.side_effect = lambda name: mock_totals if name == COLLECTION_USER_FAME_TOTALS else MagicMock()

    profile = await get_user_fame_profile(mock_db, server_id="guild_1", user_id="user_pro")

    assert profile.total_fame == 1337
    assert profile.last_famed_at == now


async def test_get_user_fame_initializes_to_zero_when_no_data():
    mock_db = MagicMock()
    mock_totals = MagicMock()
    mock_totals.find_one = AsyncMock(return_value=None)
    mock_db.__getitem__.side_effect = lambda name: mock_totals if name == COLLECTION_USER_FAME_TOTALS else MagicMock()

    total = await get_user_fame(mock_db, server_id="123", user_id="456")
    assert total == 0
    mock_totals.find_one.assert_called_once_with({"server_id": "123", "user_id": "456"})


async def test_get_user_fame_returns_existing_total():
    mock_db = MagicMock()
    mock_totals = MagicMock()
    mock_totals.find_one = AsyncMock(return_value={"total_fame": 42})
    mock_db.__getitem__.side_effect = lambda name: mock_totals if name == COLLECTION_USER_FAME_TOTALS else MagicMock()

    total = await get_user_fame(mock_db, server_id="123", user_id="456")
    assert total == 42


async def test_raise_user_fame_self_fame_rejected():
    mock_db = MagicMock()
    res = await raise_user_fame(mock_db, server_id="123", giver_id="user_1", receiver_id="user_1")

    assert not res.success
    assert res.message == "You cannot raise your own fame!"
    assert not res.already_famed_today


async def test_raise_user_fame_new_user_initialized_and_incremented():
    mock_db = MagicMock()
    mock_tx = MagicMock()
    mock_tx.insert_one = AsyncMock(return_value=MagicMock())

    mock_totals = MagicMock()
    # First time user: find_one_and_update returns the newly upserted doc with total_fame = 1
    mock_totals.find_one_and_update = AsyncMock(
        return_value={
            "server_id": "guild_1",
            "user_id": "receiver_1",
            "total_fame": 1,
        }
    )

    def get_collection(name):
        if name == COLLECTION_FAME_TRANSACTIONS:
            return mock_tx
        if name == COLLECTION_USER_FAME_TOTALS:
            return mock_totals
        return MagicMock()

    mock_db.__getitem__.side_effect = get_collection

    res = await raise_user_fame(
        mock_db,
        server_id="guild_1",
        giver_id="giver_1",
        receiver_id="receiver_1",
    )

    assert res.success
    assert res.new_total == 1
    assert "Successfully raised" in res.message

    # Ensure transaction was recorded
    mock_tx.insert_one.assert_called_once()
    tx_doc = mock_tx.insert_one.call_args[0][0]
    assert tx_doc["server_id"] == "guild_1"
    assert tx_doc["giver_id"] == "giver_1"
    assert tx_doc["receiver_id"] == "receiver_1"
    assert tx_doc["amount"] == 1
    assert tx_doc["transaction_type"] == "standard"

    # Ensure upsert on totals was invoked with $inc: 1
    mock_totals.find_one_and_update.assert_called_once()
    filter_arg, update_arg = (
        mock_totals.find_one_and_update.call_args[0][0],
        mock_totals.find_one_and_update.call_args[0][1],
    )
    assert filter_arg == {"server_id": "guild_1", "user_id": "receiver_1"}
    assert update_arg["$inc"] == {"total_fame": 1}
    assert update_arg["$setOnInsert"] == {"server_id": "guild_1", "user_id": "receiver_1"}


async def test_raise_user_fame_already_famed_today():
    mock_db = MagicMock()
    mock_tx = MagicMock()
    # Simulate duplicate key error from unique compound index on fame_transactions
    mock_tx.insert_one = AsyncMock(side_effect=DuplicateKeyError("E11000 duplicate key error"))

    mock_totals = MagicMock()
    mock_totals.find_one_and_update = AsyncMock()

    mock_db.__getitem__.side_effect = lambda name: mock_tx if name == COLLECTION_FAME_TRANSACTIONS else mock_totals

    res = await raise_user_fame(
        mock_db,
        server_id="guild_1",
        giver_id="giver_1",
        receiver_id="receiver_1",
    )

    assert not res.success
    assert res.already_famed_today
    assert "raise or drop" in res.message
    # user_fame_totals should NOT be updated if transaction was duplicate
    mock_totals.find_one_and_update.assert_not_called()
