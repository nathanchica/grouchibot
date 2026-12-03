import asyncio
import io
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

import discord
import pytest
from discord.ext import commands
from pymongo import ASCENDING, DESCENDING, UpdateOne
from pymongo.errors import BulkWriteError, DuplicateKeyError, ServerSelectionTimeoutError

from bot import GrouchiBot
from cogs.fame import FameCog
from command_docs.fame import DEFAME_COMMAND_DOCS, FAME_COMMAND_DOCS
from db.constants import (
    COLLECTION_FAME_CARDS,
    COLLECTION_FAME_TRANSACTIONS,
    COLLECTION_USER_FAME_TOTALS,
    DEFAULT_EMBED_COLOR,
    DEFAULT_FAME_CARD_TTL,
    EmbedColor,
    FameSource,
)
from db.errors import DuplicateRecordError, is_database_error
from db.fame import (
    FameBoardEntry,
    FameBoardPage,
    build_mention_idempotency_key,
    create_fame_card_record,
    drop_user_fame,
    get_fame_card_record,
    get_server_fame_board_page,
    get_server_fame_total_count,
    get_user_fame_profile,
    has_mention_command_executed,
    modify_user_fame,
    modify_users_fame,
    raise_user_fame,
    set_user_fame_as_admin,
)
from db.models import FameCard, ServerConfig, UserTimeout
from services.fame.errors import DuplicateFameActionError, FameError, SelfFameError
from utils.constants import ADMIN_PERMISSION_ERROR, GENERIC_ERROR, GUILD_ONLY_ERROR, MAX_FAME_MESSAGE_LENGTH
from utils.user import clear_display_name_cache, clear_user_bot_cache
from views.common import CALLER_ONLY_USER_CONTROL_ERROR, format_timeout_notice
from views.fame.board_view import FameBoardView
from views.fame.card import FAME_ACTION_BUTTON_TTL, FameActionView, GiveFameButton
from views.fame.formatting import (
    FAME_BOARD_PAGE_SIZE,
    format_action_headline,
    format_action_prompt,
    format_fame_error_message,
    format_give_fame_success_message,
)

TEST_CARD_ID = "0123456789abcdef0123456789abcdef"


def _make_fame_card(
    *,
    card_id: str = TEST_CARD_ID,
    server_id: str = "111",
    actor_id: str = "222",
    target_ids: list[str] | None = None,
) -> FameCard:
    now = datetime.now(UTC)
    return FameCard(
        card_id=card_id,
        server_id=server_id,
        actor_id=actor_id,
        target_ids=target_ids if target_ids is not None else ["333"],
        action="raise",
        created_at=now,
        expires_at=now + DEFAULT_FAME_CARD_TTL,
    )


class _AsyncDocCursor:
    def __init__(self, docs: list[dict]):
        self._docs = docs

    def __aiter__(self):
        self._iter = iter(self._docs)
        return self

    async def __anext__(self):
        try:
            return next(self._iter)
        except StopIteration as err:
            raise StopAsyncIteration from err


def setup_mock_session(mock_db: MagicMock):
    """Sets up an async mock transaction session on mock_db.client."""
    mock_session = MagicMock()
    mock_session.__aenter__ = AsyncMock(return_value=mock_session)
    mock_session.__aexit__ = AsyncMock(return_value=None)

    async def fake_with_transaction(coro):
        return await coro(mock_session)

    mock_session.with_transaction = AsyncMock(side_effect=fake_with_transaction)
    mock_db.client.start_session = AsyncMock(return_value=mock_session)
    return mock_session


def _make_duplicate_bulk_write_error(*, index: int = 0, code: int = 11000) -> BulkWriteError:
    return BulkWriteError(
        {
            "writeErrors": [
                {
                    "index": index,
                    "code": code,
                    "errmsg": f"E{code} duplicate key error collection: grouchibot.fame_transactions",
                }
            ],
            "writeConcernErrors": [],
            "nInserted": index,
            "nUpserted": 0,
            "nMatched": 0,
            "nModified": 0,
            "nRemoved": 0,
            "upserted": [],
        }
    )


def _mock_fame_collections(
    mock_db: MagicMock,
    *,
    mock_tx: MagicMock | None = None,
    mock_totals: MagicMock | None = None,
    mock_cards: MagicMock | None = None,
) -> None:
    def get_collection(name: str):
        if name == COLLECTION_FAME_TRANSACTIONS and mock_tx is not None:
            return mock_tx
        if name == COLLECTION_USER_FAME_TOTALS and mock_totals is not None:
            return mock_totals
        if name == COLLECTION_FAME_CARDS and mock_cards is not None:
            return mock_cards
        return MagicMock()

    mock_db.__getitem__.side_effect = get_collection


@pytest.fixture(autouse=True)
def _mock_no_active_timeouts(monkeypatch: pytest.MonkeyPatch):
    async def _no_timeout(*, db, guild_id, user_id, timeout_seconds=None):
        return None

    monkeypatch.setattr("services.fame.actions.fetch_active_timeout", _no_timeout)
    monkeypatch.setattr("services.fame.reactions.fetch_active_timeout", _no_timeout)


async def test_get_user_fame_profile_no_data_returns_zero_read_only():
    mock_db = MagicMock()
    mock_totals = MagicMock()
    mock_totals.find_one = AsyncMock(return_value=None)
    mock_totals.insert_one = AsyncMock()
    mock_totals.find_one_and_update = AsyncMock()
    mock_db.__getitem__.side_effect = lambda name: mock_totals if name == COLLECTION_USER_FAME_TOTALS else MagicMock()

    profile = await get_user_fame_profile(db=mock_db, server_id="guild_1", user_id="user_unknown")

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

    profile = await get_user_fame_profile(db=mock_db, server_id="guild_1", user_id="user_pro")

    assert profile.total_fame == 1337
    assert profile.last_famed_at == now


async def test_raise_user_fame_self_fame_rejected():
    mock_db = MagicMock()
    mock_db.client.start_session = AsyncMock()
    with pytest.raises(ValueError, match="giver_id"):
        await raise_user_fame(db=mock_db, server_id="123", giver_id="user_1", receiver_id="user_1")

    mock_db.client.start_session.assert_not_called()


async def test_raise_user_fame_new_user_initialized_and_incremented():
    mock_db = MagicMock()
    mock_session = setup_mock_session(mock_db)
    mock_tx = MagicMock()
    mock_tx.insert_many = AsyncMock(return_value=MagicMock())

    mock_totals = MagicMock()
    mock_totals.bulk_write = AsyncMock(return_value=MagicMock())
    mock_totals.find = MagicMock(
        return_value=_AsyncDocCursor([{"server_id": "guild_1", "user_id": "receiver_1", "total_fame": 1}])
    )
    _mock_fame_collections(mock_db, mock_tx=mock_tx, mock_totals=mock_totals)

    totals = await raise_user_fame(
        db=mock_db,
        server_id="guild_1",
        giver_id="giver_1",
        receiver_id="receiver_1",
    )

    assert totals == {"receiver_1": 1}

    # Ensure transaction was recorded with session
    mock_tx.insert_many.assert_called_once()
    assert mock_tx.insert_many.call_args[1]["ordered"] is True
    assert mock_tx.insert_many.call_args[1]["session"] == mock_session
    tx_docs = mock_tx.insert_many.call_args[0][0]
    assert len(tx_docs) == 1
    tx_doc = tx_docs[0]
    assert tx_doc["server_id"] == "guild_1"
    assert tx_doc["giver_id"] == "giver_1"
    assert tx_doc["receiver_id"] == "receiver_1"
    assert tx_doc["amount"] == 1
    assert tx_doc["transaction_type"] == "standard"
    assert tx_doc["source"] == FameSource.FAME_RAISE_COMMAND.value
    assert tx_doc["source_id"] is None
    assert "date" not in tx_doc

    # Ensure upsert on totals was invoked with $inc: 1 and session
    mock_totals.bulk_write.assert_called_once()
    assert mock_totals.bulk_write.call_args[1]["ordered"] is True
    assert mock_totals.bulk_write.call_args[1]["session"] == mock_session
    ops = mock_totals.bulk_write.call_args[0][0]
    assert len(ops) == 1
    assert isinstance(ops[0], UpdateOne)
    assert ops[0]._filter == {"server_id": "guild_1", "user_id": "receiver_1"}
    assert ops[0]._doc["$inc"] == {"total_fame": 1}
    assert ops[0]._doc["$setOnInsert"] == {"server_id": "guild_1", "user_id": "receiver_1"}
    assert ops[0]._upsert is True


async def test_raise_and_drop_user_fame_allow_repeated_actions_from_same_giver():
    mock_db = MagicMock()
    setup_mock_session(mock_db)
    mock_tx = MagicMock()
    mock_tx.insert_many = AsyncMock(return_value=MagicMock())

    mock_totals = MagicMock()
    mock_totals.bulk_write = AsyncMock(return_value=MagicMock())
    mock_totals.find = MagicMock(
        side_effect=[
            _AsyncDocCursor([{"user_id": "receiver_1", "total_fame": 1}]),
            _AsyncDocCursor([{"user_id": "receiver_1", "total_fame": 2}]),
            _AsyncDocCursor([{"user_id": "receiver_1", "total_fame": 1}]),
        ]
    )
    _mock_fame_collections(mock_db, mock_tx=mock_tx, mock_totals=mock_totals)

    totals1 = await raise_user_fame(db=mock_db, server_id="guild_1", giver_id="giver_1", receiver_id="receiver_1")
    totals2 = await raise_user_fame(db=mock_db, server_id="guild_1", giver_id="giver_1", receiver_id="receiver_1")
    totals3 = await drop_user_fame(db=mock_db, server_id="guild_1", giver_id="giver_1", receiver_id="receiver_1")

    assert totals1 == {"receiver_1": 1}
    assert totals2 == {"receiver_1": 2}
    assert totals3 == {"receiver_1": 1}
    assert mock_tx.insert_many.call_count == 3


@pytest.mark.parametrize(
    "source",
    [
        FameSource.GIVE_FAME_BUTTON,
        FameSource.FAME_REACTION,
    ],
)
@pytest.mark.parametrize(
    "insert_error",
    [
        DuplicateKeyError("E11000 duplicate key error"),
        _make_duplicate_bulk_write_error(),
    ],
)
async def test_modify_user_fame_duplicate_source_id_rejected(
    source: FameSource,
    insert_error: Exception,
):
    mock_db = MagicMock()
    setup_mock_session(mock_db)
    mock_tx = MagicMock()
    # Simulate duplicate key error from unique partial index on (server_id, source, source_id, giver_id, receiver_id)
    mock_tx.insert_many = AsyncMock(side_effect=insert_error)

    mock_totals = MagicMock()
    mock_totals.bulk_write = AsyncMock()
    mock_totals.find = MagicMock()
    _mock_fame_collections(mock_db, mock_tx=mock_tx, mock_totals=mock_totals)

    with pytest.raises(DuplicateRecordError) as exc_info:
        await modify_user_fame(
            db=mock_db,
            server_id="guild_1",
            giver_id="giver_1",
            receiver_id="receiver_1",
            amount=1,
            source=source,
            source_id="msg_999",
        )

    assert not is_database_error(exc=exc_info.value)
    # user_fame_totals should NOT be updated if transaction was duplicate
    mock_totals.bulk_write.assert_not_called()
    mock_totals.find.assert_not_called()


@pytest.mark.parametrize("bad_source_id", ["", "   ", True])
async def test_modify_user_fame_rejects_invalid_source_id_before_session(bad_source_id: object):
    mock_db = MagicMock()
    mock_db.client.start_session = AsyncMock()

    with pytest.raises(ValueError, match="source_id"):
        await modify_user_fame(
            db=mock_db,
            server_id="guild_1",
            giver_id="giver_1",
            receiver_id="receiver_1",
            amount=1,
            source=FameSource.FAME_REACTION,
            source_id=bad_source_id,  # type: ignore[arg-type]
        )

    mock_db.client.start_session.assert_not_called()


async def test_modify_user_fame_direct_call():
    mock_db = MagicMock()
    setup_mock_session(mock_db)
    mock_tx = MagicMock()
    mock_tx.insert_many = AsyncMock(return_value=MagicMock())

    mock_totals = MagicMock()
    mock_totals.bulk_write = AsyncMock(return_value=MagicMock())
    mock_totals.find = MagicMock(
        return_value=_AsyncDocCursor([{"server_id": "guild_1", "user_id": "user_2", "total_fame": 5}])
    )
    _mock_fame_collections(mock_db, mock_tx=mock_tx, mock_totals=mock_totals)

    totals = await modify_user_fame(db=mock_db, server_id="guild_1", giver_id="user_1", receiver_id="user_2", amount=1)
    assert totals == {"user_2": 5}


async def test_drop_user_fame_self_fame_rejected():
    mock_db = MagicMock()
    with pytest.raises(ValueError, match="giver_id"):
        await drop_user_fame(db=mock_db, server_id="123", giver_id="user_1", receiver_id="user_1")


async def test_drop_user_fame_new_user_initialized_and_decremented():
    mock_db = MagicMock()
    mock_session = setup_mock_session(mock_db)
    mock_tx = MagicMock()
    mock_tx.insert_many = AsyncMock(return_value=MagicMock())

    mock_totals = MagicMock()
    mock_totals.bulk_write = AsyncMock(return_value=MagicMock())
    mock_totals.find = MagicMock(
        return_value=_AsyncDocCursor([{"server_id": "guild_1", "user_id": "receiver_1", "total_fame": -1}])
    )
    _mock_fame_collections(mock_db, mock_tx=mock_tx, mock_totals=mock_totals)

    totals = await drop_user_fame(
        db=mock_db,
        server_id="guild_1",
        giver_id="giver_1",
        receiver_id="receiver_1",
    )

    assert totals == {"receiver_1": -1}

    # Ensure transaction was recorded with session
    mock_tx.insert_many.assert_called_once()
    assert mock_tx.insert_many.call_args[1]["session"] == mock_session
    tx_doc = mock_tx.insert_many.call_args[0][0][0]
    assert tx_doc["server_id"] == "guild_1"
    assert tx_doc["giver_id"] == "giver_1"
    assert tx_doc["receiver_id"] == "receiver_1"
    assert tx_doc["amount"] == -1
    assert tx_doc["transaction_type"] == "standard"
    assert tx_doc["source"] == FameSource.FAME_DROP_COMMAND.value
    assert tx_doc["source_id"] is None
    assert "date" not in tx_doc

    # Ensure upsert on totals was invoked with $inc: -1 and session
    mock_totals.bulk_write.assert_called_once()
    assert mock_totals.bulk_write.call_args[1]["session"] == mock_session
    op = mock_totals.bulk_write.call_args[0][0][0]
    assert op._filter == {"server_id": "guild_1", "user_id": "receiver_1"}
    assert op._doc["$inc"] == {"total_fame": -1}
    assert op._doc["$setOnInsert"] == {"server_id": "guild_1", "user_id": "receiver_1"}


async def test_set_user_fame_as_admin_existing_user_calculates_delta_and_updates():
    mock_db = MagicMock()
    mock_session = setup_mock_session(mock_db)
    mock_tx = MagicMock()
    mock_tx.insert_one = AsyncMock(return_value=MagicMock())

    mock_totals = MagicMock()
    # ReturnDocument.BEFORE returns the document prior to the atomic update (10 fame)
    mock_totals.find_one_and_update = AsyncMock(
        return_value={
            "server_id": "guild_1",
            "user_id": "target_1",
            "total_fame": 10,
        }
    )

    def get_collection(name):
        if name == COLLECTION_FAME_TRANSACTIONS:
            return mock_tx
        if name == COLLECTION_USER_FAME_TOTALS:
            return mock_totals
        return MagicMock()

    mock_db.__getitem__.side_effect = get_collection

    totals = await set_user_fame_as_admin(
        db=mock_db,
        server_id="guild_1",
        setter_id="admin_1",
        target_id="target_1",
        new_fame=25,
    )

    assert totals == {"target_1": 25}

    # Ensure admin_override transaction recorded with delta = 25 - 10 = 15 and session
    mock_tx.insert_one.assert_called_once()
    assert mock_tx.insert_one.call_args[1]["session"] == mock_session
    tx_doc = mock_tx.insert_one.call_args[0][0]
    assert tx_doc["server_id"] == "guild_1"
    assert tx_doc["giver_id"] == "admin_1"
    assert tx_doc["receiver_id"] == "target_1"
    assert tx_doc["amount"] == 15
    assert tx_doc["transaction_type"] == "admin_override"
    assert tx_doc["source"] == FameSource.FAME_SET_COMMAND.value
    assert tx_doc["source_id"] is None

    # Ensure totals was updated with $set and session
    mock_totals.find_one_and_update.assert_called_once()
    assert mock_totals.find_one_and_update.call_args[1]["session"] == mock_session
    filter_arg, update_arg = (
        mock_totals.find_one_and_update.call_args[0][0],
        mock_totals.find_one_and_update.call_args[0][1],
    )
    assert filter_arg == {"server_id": "guild_1", "user_id": "target_1"}
    assert update_arg["$set"]["total_fame"] == 25


async def test_set_user_fame_as_admin_new_user_sets_value():
    mock_db = MagicMock()
    mock_session = setup_mock_session(mock_db)
    mock_tx = MagicMock()
    mock_tx.insert_one = AsyncMock(return_value=MagicMock())

    mock_totals = MagicMock()
    # ReturnDocument.BEFORE returns None on an upsert of a new document
    mock_totals.find_one_and_update = AsyncMock(return_value=None)

    def get_collection(name):
        if name == COLLECTION_FAME_TRANSACTIONS:
            return mock_tx
        if name == COLLECTION_USER_FAME_TOTALS:
            return mock_totals
        return MagicMock()

    mock_db.__getitem__.side_effect = get_collection

    totals = await set_user_fame_as_admin(
        db=mock_db,
        server_id="guild_1",
        setter_id="admin_1",
        target_id="target_new",
        new_fame=7,
    )

    assert totals == {"target_new": 7}
    # Delta from 0 to 7 is 7
    mock_tx.insert_one.assert_called_once()
    assert mock_tx.insert_one.call_args[1]["session"] == mock_session
    assert mock_tx.insert_one.call_args[0][0]["amount"] == 7
    assert mock_tx.insert_one.call_args[0][0]["transaction_type"] == "admin_override"
    assert mock_tx.insert_one.call_args[0][0]["source"] == FameSource.FAME_SET_COMMAND.value
    assert mock_tx.insert_one.call_args[0][0]["source_id"] is None
    assert mock_totals.find_one_and_update.call_args[1]["session"] == mock_session


async def test_set_user_fame_as_admin_negative_delta():
    mock_db = MagicMock()
    mock_session = setup_mock_session(mock_db)
    mock_tx = MagicMock()
    mock_tx.insert_one = AsyncMock(return_value=MagicMock())

    mock_totals = MagicMock()
    # ReturnDocument.BEFORE returns pre-update total (10 fame)
    mock_totals.find_one_and_update = AsyncMock(
        return_value={
            "server_id": "guild_1",
            "user_id": "target_1",
            "total_fame": 10,
        }
    )

    def get_collection(name):
        if name == COLLECTION_FAME_TRANSACTIONS:
            return mock_tx
        if name == COLLECTION_USER_FAME_TOTALS:
            return mock_totals
        return MagicMock()

    mock_db.__getitem__.side_effect = get_collection

    totals = await set_user_fame_as_admin(
        db=mock_db,
        server_id="guild_1",
        setter_id="admin_1",
        target_id="target_1",
        new_fame=-5,
    )

    assert totals == {"target_1": -5}
    # Delta: -5 - 10 = -15
    mock_tx.insert_one.assert_called_once()
    assert mock_tx.insert_one.call_args[1]["session"] == mock_session
    assert mock_tx.insert_one.call_args[0][0]["amount"] == -15
    assert mock_totals.find_one_and_update.call_args[1]["session"] == mock_session


async def test_modify_user_fame_aborts_transaction_on_unexpected_error():
    mock_db = MagicMock()
    setup_mock_session(mock_db)
    mock_tx = MagicMock()
    mock_tx.insert_many = AsyncMock(return_value=MagicMock())

    mock_totals = MagicMock()
    mock_totals.bulk_write = AsyncMock(side_effect=RuntimeError("Connection lost"))
    _mock_fame_collections(mock_db, mock_tx=mock_tx, mock_totals=mock_totals)

    with pytest.raises(RuntimeError, match="Connection lost"):
        await modify_user_fame(
            db=mock_db,
            server_id="guild_1",
            giver_id="giver_1",
            receiver_id="receiver_1",
            amount=1,
        )


async def test_modify_users_fame_multi_target_dedups_preserves_order_and_returns_totals():
    mock_db = MagicMock()
    mock_session = setup_mock_session(mock_db)
    mock_tx = MagicMock()
    mock_tx.insert_many = AsyncMock(return_value=MagicMock())

    mock_totals = MagicMock()
    mock_totals.bulk_write = AsyncMock(return_value=MagicMock())
    mock_totals.find = MagicMock(
        return_value=_AsyncDocCursor(
            [
                {"user_id": "200", "total_fame": 12},
                {"user_id": "300", "total_fame": 5},
                {"user_id": "100", "total_fame": 1},
            ]
        )
    )
    _mock_fame_collections(mock_db, mock_tx=mock_tx, mock_totals=mock_totals)

    totals = await modify_users_fame(
        db=mock_db,
        server_id=" 111 ",
        giver_id=" 999 ",
        receiver_ids=["300", "100", "300", " 200 "],
        amount=1,
        source=FameSource.FAME_MENTION_COMMAND,
        source_id=" msg_555 ",
    )

    assert list(totals.items()) == [("300", 5), ("100", 1), ("200", 12)]

    mock_tx.insert_many.assert_awaited_once()
    assert mock_tx.insert_many.call_args[1]["ordered"] is True
    assert mock_tx.insert_many.call_args[1]["session"] == mock_session
    tx_docs = mock_tx.insert_many.call_args[0][0]
    assert [doc["receiver_id"] for doc in tx_docs] == ["300", "100", "200"]
    assert all(
        doc["server_id"] == "111"
        and doc["giver_id"] == "999"
        and doc["amount"] == 1
        and doc["source"] == FameSource.FAME_MENTION_COMMAND.value
        and doc["source_id"] == "msg_555"
        and doc["idempotency_key"] == "mention_command:msg_555"
        for doc in tx_docs
    )

    mock_totals.bulk_write.assert_awaited_once()
    assert mock_totals.bulk_write.call_args[1]["ordered"] is True
    assert mock_totals.bulk_write.call_args[1]["session"] == mock_session
    ops = mock_totals.bulk_write.call_args[0][0]
    assert [op._filter["user_id"] for op in ops] == ["300", "100", "200"]
    assert all(op._doc["$inc"] == {"total_fame": 1} and op._upsert is True for op in ops)

    mock_totals.find.assert_called_once_with(
        {"server_id": "111", "user_id": {"$in": ["300", "100", "200"]}},
        projection={"user_id": 1, "total_fame": 1},
        session=mock_session,
    )


async def test_modify_users_fame_supports_50_targets_and_defame():
    mock_db = MagicMock()
    setup_mock_session(mock_db)
    mock_tx = MagicMock()
    mock_tx.insert_many = AsyncMock(return_value=MagicMock())

    receiver_ids = [f"{100000000000000000 + idx}" for idx in range(50)]
    mock_totals = MagicMock()
    mock_totals.bulk_write = AsyncMock(return_value=MagicMock())
    mock_totals.find = MagicMock(
        return_value=_AsyncDocCursor([{"user_id": uid, "total_fame": -1} for uid in receiver_ids])
    )
    _mock_fame_collections(mock_db, mock_tx=mock_tx, mock_totals=mock_totals)

    totals = await modify_users_fame(
        db=mock_db,
        server_id="111",
        giver_id="999",
        receiver_ids=receiver_ids,
        amount=-1,
        source=FameSource.DEFAME_MENTION_COMMAND,
        source_id="msg_50",
    )

    assert len(totals) == 50
    assert all(total == -1 for total in totals.values())
    defame_tx_docs = mock_tx.insert_many.call_args[0][0]
    assert len(defame_tx_docs) == 50
    assert all(doc["idempotency_key"] == "mention_command:msg_50" for doc in defame_tx_docs)
    assert len(mock_totals.bulk_write.call_args[0][0]) == 50


@pytest.mark.parametrize(
    "insert_error",
    [
        DuplicateKeyError("E11000 duplicate key error"),
        _make_duplicate_bulk_write_error(),
    ],
)
async def test_modify_users_fame_mention_sources_share_action_independent_idempotency_key(insert_error: Exception):
    mock_db = MagicMock()
    setup_mock_session(mock_db)
    mock_tx = MagicMock()
    mock_tx.insert_many = AsyncMock(side_effect=[MagicMock(), insert_error])
    mock_totals = MagicMock()
    mock_totals.bulk_write = AsyncMock(return_value=MagicMock())
    mock_totals.find = MagicMock(return_value=_AsyncDocCursor([{"user_id": "333", "total_fame": 1}]))
    _mock_fame_collections(mock_db, mock_tx=mock_tx, mock_totals=mock_totals)

    await modify_users_fame(
        db=mock_db,
        server_id="111",
        giver_id="222",
        receiver_ids=["333"],
        amount=1,
        source=FameSource.FAME_MENTION_COMMAND,
        source_id="msg_900",
    )

    with pytest.raises(DuplicateRecordError):
        await modify_users_fame(
            db=mock_db,
            server_id="111",
            giver_id="222",
            receiver_ids=["333"],
            amount=-1,
            source=FameSource.DEFAME_MENTION_COMMAND,
            source_id="msg_900",
        )

    first_doc = mock_tx.insert_many.call_args_list[0][0][0][0]
    second_doc = mock_tx.insert_many.call_args_list[1][0][0][0]
    assert first_doc["idempotency_key"] == "mention_command:msg_900"
    assert second_doc["idempotency_key"] == "mention_command:msg_900"
    assert first_doc["source"] == FameSource.FAME_MENTION_COMMAND.value
    assert second_doc["source"] == FameSource.DEFAME_MENTION_COMMAND.value
    assert mock_totals.bulk_write.await_count == 1


async def test_modify_users_fame_rejects_invalid_inputs_and_self_before_session():
    mock_db = MagicMock()
    mock_db.client.start_session = AsyncMock()

    with pytest.raises(ValueError, match="at least one"):
        await modify_users_fame(db=mock_db, server_id="111", giver_id="222", receiver_ids=[])

    for raw_targets in ("333", b"333"):
        with pytest.raises(TypeError, match="receiver_ids"):
            await modify_users_fame(
                db=mock_db,
                server_id="111",
                giver_id="222",
                receiver_ids=raw_targets,  # type: ignore[arg-type]
            )

    with pytest.raises(ValueError, match="receiver_id"):
        await modify_users_fame(db=mock_db, server_id="111", giver_id="222", receiver_ids=["333", "   "])

    with pytest.raises(ValueError, match="source_id"):
        await modify_users_fame(
            db=mock_db,
            server_id="111",
            giver_id="222",
            receiver_ids=["333"],
            source=FameSource.FAME_MENTION_COMMAND,
            source_id=" ",
        )

    with pytest.raises(ValueError, match="idempotency_key"):
        await modify_users_fame(
            db=mock_db,
            server_id="111",
            giver_id="222",
            receiver_ids=["333"],
            source=FameSource.FAME_MENTION_COMMAND,
            source_id="msg_1",
            idempotency_key=" ",
        )

    with pytest.raises(ValueError, match="amount"):
        await modify_users_fame(
            db=mock_db,
            server_id="111",
            giver_id="222",
            receiver_ids=["333"],
            amount=True,  # type: ignore[arg-type]
        )

    for amount in (1, -1):
        with pytest.raises(ValueError, match="giver_id"):
            await modify_users_fame(
                db=mock_db,
                server_id="111",
                giver_id="222",
                receiver_ids=["100", "222", "300"],
                amount=amount,
            )

    mock_db.client.start_session.assert_not_called()


@pytest.mark.parametrize(
    "source",
    [
        FameSource.GIVE_FAME_BUTTON,
        FameSource.FAME_MENTION_COMMAND,
    ],
)
@pytest.mark.parametrize(
    "insert_error",
    [
        DuplicateKeyError("E11000 duplicate key error"),
        _make_duplicate_bulk_write_error(index=0),
        _make_duplicate_bulk_write_error(index=1),
    ],
)
async def test_modify_users_fame_multi_target_duplicate_key_error_rolls_back(
    source: FameSource,
    insert_error: Exception,
):
    mock_db = MagicMock()
    setup_mock_session(mock_db)
    mock_tx = MagicMock()
    mock_tx.insert_many = AsyncMock(side_effect=insert_error)
    mock_totals = MagicMock()
    mock_totals.bulk_write = AsyncMock()
    mock_totals.find = MagicMock()
    _mock_fame_collections(mock_db, mock_tx=mock_tx, mock_totals=mock_totals)

    with pytest.raises(DuplicateRecordError):
        await modify_users_fame(
            db=mock_db,
            server_id="111",
            giver_id="222",
            receiver_ids=["333", "444"],
            amount=1,
            source=source,
            source_id="msg_1",
        )

    mock_totals.bulk_write.assert_not_called()
    mock_totals.find.assert_not_called()


async def test_modify_users_fame_preserves_non_duplicate_and_totals_bulk_write_errors():
    mock_db = MagicMock()
    setup_mock_session(mock_db)
    mock_tx = MagicMock()
    mock_totals = MagicMock()
    _mock_fame_collections(mock_db, mock_tx=mock_tx, mock_totals=mock_totals)

    non_dup_error = BulkWriteError(
        {
            "writeErrors": [{"index": 0, "code": 121, "errmsg": "Document failed validation"}],
            "writeConcernErrors": [],
            "nInserted": 0,
        }
    )
    write_concern_error = BulkWriteError(
        {
            "writeErrors": [{"index": 0, "code": 11000, "errmsg": "E11000 duplicate key error"}],
            "writeConcernErrors": [{"code": 64, "errmsg": "waiting for replication timed out"}],
            "nInserted": 0,
        }
    )
    transient_error = BulkWriteError(
        {
            "writeErrors": [{"index": 0, "code": 11000, "errmsg": "E11000 duplicate key error"}],
            "writeConcernErrors": [],
            "errorLabels": ["TransientTransactionError"],
        }
    )

    for tx_error in (non_dup_error, write_concern_error, transient_error):
        mock_tx.insert_many = AsyncMock(side_effect=tx_error)
        mock_totals.bulk_write = AsyncMock()
        with pytest.raises(BulkWriteError) as exc_info:
            await modify_users_fame(
                db=mock_db,
                server_id="111",
                giver_id="222",
                receiver_ids=["333"],
                amount=1,
                source=FameSource.GIVE_FAME_BUTTON,
                source_id="msg_1",
            )
        assert exc_info.value is tx_error
        mock_totals.bulk_write.assert_not_called()

    # Duplicate-key BulkWriteError from user_fame_totals.bulk_write must NOT be misclassified
    mock_tx.insert_many = AsyncMock(return_value=MagicMock())
    totals_error = _make_duplicate_bulk_write_error()
    mock_totals.bulk_write = AsyncMock(side_effect=totals_error)
    with pytest.raises(BulkWriteError) as exc_info:
        await modify_users_fame(
            db=mock_db,
            server_id="111",
            giver_id="222",
            receiver_ids=["333"],
            amount=1,
            source=FameSource.GIVE_FAME_BUTTON,
            source_id="msg_1",
        )
    assert exc_info.value is totals_error


def test_format_fame_error_message_rejects_unknown_fame_error():
    class _UnknownFameError(FameError):
        pass

    with pytest.raises(TypeError, match="Unsupported fame error type"):
        format_fame_error_message(error=_UnknownFameError())


def test_format_give_fame_success_message_handles_targets_and_validation():
    assert format_give_fame_success_message(target_ids=["333"]) == "You have raised <@333>'s level of fame."
    assert (
        format_give_fame_success_message(target_ids=["333", "333", "444"])
        == "You have raised <@333> and <@444>'s level of fame."
    )
    assert (
        format_give_fame_success_message(target_ids=[333, 444, 555])
        == "You have raised <@333>, <@444>, and <@555>'s level of fame."
    )
    with pytest.raises(ValueError, match="at least one target"):
        format_give_fame_success_message(target_ids=[])


async def test_create_fame_card_persists_normalized_document():
    mock_db = MagicMock()
    mock_cards = MagicMock()
    mock_cards.insert_one = AsyncMock(return_value=MagicMock())
    _mock_fame_collections(mock_db, mock_cards=mock_cards)

    card = await create_fame_card_record(
        db=mock_db,
        server_id=" 111 ",
        actor_id=" 222 ",
        target_ids=[" 333 ", "444", "333"],
        ttl=timedelta(hours=12),
    )

    assert isinstance(card, FameCard)
    assert len(card.card_id) == 32
    assert UUID(hex=card.card_id).hex == card.card_id
    assert card.server_id == "111"
    assert card.actor_id == "222"
    assert card.target_ids == ["333", "444"]
    assert card.action == "raise"
    assert card.expires_at - card.created_at == timedelta(hours=12)

    mock_cards.insert_one.assert_awaited_once()
    inserted_doc = mock_cards.insert_one.call_args[0][0]
    assert inserted_doc["card_id"] == card.card_id
    assert inserted_doc["target_ids"] == ["333", "444"]
    assert inserted_doc["expires_at"] == card.expires_at
    assert "_id" not in inserted_doc


async def test_create_fame_card_validates_ttl_and_targets_before_insert():
    mock_db = MagicMock()
    mock_cards = MagicMock()
    mock_cards.insert_one = AsyncMock()
    _mock_fame_collections(mock_db, mock_cards=mock_cards)

    with pytest.raises(ValueError, match="ttl must be positive"):
        await create_fame_card_record(
            db=mock_db,
            server_id="111",
            actor_id="222",
            target_ids=["333"],
            ttl=timedelta(0),
        )

    with pytest.raises(ValueError, match="at least one"):
        await create_fame_card_record(
            db=mock_db,
            server_id="111",
            actor_id="222",
            target_ids=[],
        )

    mock_cards.insert_one.assert_not_awaited()


async def test_get_fame_card_filters_expired_and_returns_active():
    now = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)
    card_uuid = "abcdef01-2345-6789-abcd-ef0123456789"
    expected_hex = "abcdef0123456789abcdef0123456789"
    active_doc = {
        "card_id": expected_hex,
        "server_id": "111",
        "actor_id": "222",
        "target_ids": ["333", "444"],
        "action": "raise",
        "created_at": now - timedelta(hours=1),
        "expires_at": now + DEFAULT_FAME_CARD_TTL,
    }
    expired_doc = {
        **active_doc,
        "expires_at": now - timedelta(seconds=1),
    }

    mock_db = MagicMock()
    mock_cards = MagicMock()
    mock_cards.find_one = AsyncMock(side_effect=[active_doc, None, expired_doc])
    _mock_fame_collections(mock_db, mock_cards=mock_cards)

    mock_datetime = MagicMock(wraps=datetime)
    mock_datetime.now.return_value = now

    with patch("db.fame.datetime", mock_datetime):
        found = await get_fame_card_record(db=mock_db, card_id=card_uuid)
        missing = await get_fame_card_record(db=mock_db, card_id=expected_hex)
        expired = await get_fame_card_record(db=mock_db, card_id=expected_hex)

    assert found is not None
    assert found.card_id == expected_hex
    assert found.target_ids == ["333", "444"]
    assert missing is None
    assert expired is None

    mock_cards.find_one.assert_any_await({"card_id": expected_hex, "expires_at": {"$gt": now}})

    with pytest.raises(ValueError, match="card_id"):
        await get_fame_card_record(db=mock_db, card_id="invalid-card-id")


async def test_has_mention_command_executed_queries_by_idempotency_key():
    mock_db = MagicMock()
    mock_tx = MagicMock()
    mock_tx.find_one = AsyncMock(side_effect=[{"_id": "abc"}, None])
    _mock_fame_collections(mock_db, mock_tx=mock_tx)

    assert build_mention_idempotency_key(message_id=" 900 ") == "mention_command:900"
    assert await has_mention_command_executed(db=mock_db, server_id=" 111 ", message_id=" 900 ") is True
    assert await has_mention_command_executed(db=mock_db, server_id="111", message_id="901") is False
    mock_tx.find_one.assert_any_await(
        {"server_id": "111", "idempotency_key": "mention_command:900"},
        projection={"_id": 1},
    )

    with pytest.raises(ValueError, match="message_id"):
        await has_mention_command_executed(db=mock_db, server_id="111", message_id=" ")


async def test_set_user_fame_as_admin_aborts_transaction_on_unexpected_error():
    mock_db = MagicMock()
    setup_mock_session(mock_db)
    mock_tx = MagicMock()
    mock_tx.insert_one = AsyncMock(side_effect=RuntimeError("Insert failed"))

    mock_totals = MagicMock()
    mock_totals.find_one_and_update = AsyncMock(return_value={"total_fame": 10})

    mock_db.__getitem__.side_effect = lambda name: mock_tx if name == COLLECTION_FAME_TRANSACTIONS else mock_totals

    with pytest.raises(RuntimeError, match="Insert failed"):
        await set_user_fame_as_admin(
            db=mock_db,
            server_id="guild_1",
            setter_id="admin_1",
            target_id="target_1",
            new_fame=20,
        )


@pytest.fixture
def fame_cog() -> FameCog:
    mock_bot = MagicMock()
    mock_bot.db = MagicMock()
    return FameCog(bot=mock_bot)


@pytest.fixture
def mock_interaction() -> MagicMock:
    now = datetime.now(UTC)
    interaction = MagicMock()
    interaction.guild = MagicMock(id=111)
    interaction.user = MagicMock(id=222, mention="<@222>", display_name="ActorUser")
    interaction.user.roles = []
    interaction.user.guild_permissions = discord.Permissions.none()
    interaction.user.display_avatar.url = "https://example.com/actor.png"
    interaction.client = MagicMock(db=MagicMock())
    interaction.message = MagicMock(id=discord.utils.time_snowflake(now), created_at=now)
    interaction.message.edit = AsyncMock()
    interaction.response.send_message = AsyncMock()
    interaction.response.defer = AsyncMock()
    interaction.delete_original_response = AsyncMock()
    interaction.channel = MagicMock()
    interaction.channel.send = AsyncMock()
    interaction.followup = MagicMock()
    interaction.followup.send = AsyncMock()
    return interaction


@pytest.fixture
def mock_target() -> MagicMock:
    target = MagicMock()
    target.id = 333
    target.bot = False
    target.mention = "<@333>"
    target.display_name = "TargetUser"
    target.display_avatar.url = "https://example.com/avatar.png"
    return target


@pytest.mark.parametrize(
    ("command_name", "expected_amount", "expected_verb", "expected_source", "expected_button_label"),
    [
        ("raise_fame", 1, "raised", FameSource.FAME_RAISE_COMMAND, "Give fame"),
        ("drop_fame", -1, "dropped", FameSource.FAME_DROP_COMMAND, None),
    ],
)
async def test_fame_cog_adjust_command_defers_and_sends_layout_card(
    fame_cog: FameCog,
    mock_interaction: MagicMock,
    mock_target: MagicMock,
    command_name: str,
    expected_amount: int,
    expected_verb: str,
    expected_source: FameSource,
    expected_button_label: str | None,
):
    command = getattr(fame_cog, command_name)
    events: list[str] = []
    mock_interaction.response.defer.side_effect = lambda **kwargs: events.append("defer")
    sent_message = MagicMock()
    mock_interaction.followup.send = AsyncMock(return_value=sent_message)
    default_config = ServerConfig(server_id="111")
    fake_card = _make_fame_card()

    with (
        patch("services.fame.actions.modify_user_fame", new=AsyncMock()) as mock_modify,
        patch("services.common.get_server_config", new=AsyncMock(return_value=default_config)) as mock_get_config,
        patch(
            "services.fame.common.create_fame_card_record",
            new=AsyncMock(return_value=fake_card),
        ) as mock_create_card,
    ):
        mock_modify.side_effect = lambda **kwargs: events.append("db") or {"333": 10}
        await command.callback(fame_cog, mock_interaction, mock_target)

    mock_modify.assert_called_once_with(
        db=fame_cog.bot.db,
        server_id="111",
        giver_id="222",
        receiver_id="333",
        amount=expected_amount,
        source=expected_source,
    )
    mock_get_config.assert_awaited_once_with(db=fame_cog.bot.db, server_id="111")
    assert events == ["defer", "db"]
    mock_interaction.response.defer.assert_called_once_with()
    mock_interaction.delete_original_response.assert_not_called()
    mock_interaction.followup.send.assert_called_once()
    send_kwargs = mock_interaction.followup.send.call_args[1]
    assert send_kwargs.get("ephemeral", False) is False
    assert "embed" not in send_kwargs

    view = send_kwargs["view"]
    assert isinstance(view, FameActionView)
    assert view.has_components_v2() is True
    assert view.timeout is None
    assert view.is_persistent() is True
    assert view.container.accent_colour == 0x00FFFF
    assert expected_verb in view.text_display.content
    assert "fame level is now" not in view.text_display.content
    assert view.message_display is None
    assert view.container.children[0] is view.header_section
    assert view.header_section.children == [view.text_display]
    assert view.header_section.accessory is view.thumbnail
    assert isinstance(view.thumbnail, discord.ui.Thumbnail)
    assert view.thumbnail.media.url == mock_target.display_avatar.url
    if expected_button_label is not None:
        mock_create_card.assert_awaited_once_with(
            db=fame_cog.bot.db,
            server_id="111",
            actor_id="222",
            target_ids=["333"],
            action="raise",
        )
        assert view.prompt_display is not None
        assert view.prompt_display.content == "-# Join in:"
        assert isinstance(view.container.children[1], discord.ui.Separator)
        assert isinstance(view.action_button, GiveFameButton)
        assert view.action_button.label == expected_button_label
        assert view.action_button.disabled is False
        assert view.action_button.custom_id == f"fame:{TEST_CARD_ID}"
    else:
        mock_create_card.assert_not_awaited()
        assert view.prompt_display is None
        assert view.action_button is None
        assert view.container.children == [view.header_section]
    assert view.message is sent_message


async def test_fame_cog_raise_command_posts_card_without_button_when_create_fame_card_fails(
    fame_cog: FameCog,
    mock_interaction: MagicMock,
    mock_target: MagicMock,
):
    default_config = ServerConfig(server_id="111")

    with (
        patch(
            "services.fame.actions.modify_user_fame",
            new=AsyncMock(return_value={"333": 10}),
        ),
        patch("services.common.get_server_config", new=AsyncMock(return_value=default_config)),
        patch(
            "services.fame.common.create_fame_card_record",
            new=AsyncMock(side_effect=RuntimeError("Mongo insert failed")),
        ),
    ):
        await fame_cog.raise_fame.callback(fame_cog, mock_interaction, mock_target)

    mock_interaction.delete_original_response.assert_not_called()
    mock_interaction.followup.send.assert_called_once()
    view = mock_interaction.followup.send.call_args[1]["view"]
    assert isinstance(view, FameActionView)
    assert view.action_button is None
    assert view.prompt_display is None
    assert view.container.children == [view.header_section]


async def test_fame_cog_load_registers_give_fame_dynamic_item(fame_cog: FameCog):
    fame_cog.bot.add_dynamic_items = MagicMock()
    await fame_cog.cog_load()
    fame_cog.bot.add_dynamic_items.assert_called_once_with(GiveFameButton)


@pytest.mark.parametrize("command_name", ["raise_fame", "drop_fame"])
def test_fame_cog_adjust_command_exposes_optional_140_char_message_param(
    fame_cog: FameCog,
    command_name: str,
):
    command = getattr(fame_cog, command_name)
    params = {param.name: param for param in command.parameters}
    assert "message" in params
    message_param = params["message"]
    assert message_param.required is False
    assert message_param.min_value == 1
    assert message_param.max_value == MAX_FAME_MESSAGE_LENGTH


@pytest.mark.parametrize(
    ("command_name", "expected_amount", "expected_verb", "expected_source"),
    [
        ("raise_fame", 1, "raised", FameSource.FAME_RAISE_COMMAND),
        ("drop_fame", -1, "dropped", FameSource.FAME_DROP_COMMAND),
    ],
)
async def test_fame_cog_adjust_command_with_message_displays_message_without_storing_in_db(
    fame_cog: FameCog,
    mock_interaction: MagicMock,
    mock_target: MagicMock,
    command_name: str,
    expected_amount: int,
    expected_verb: str,
    expected_source: FameSource,
):
    command = getattr(fame_cog, command_name)
    default_config = ServerConfig(server_id="111")

    with (
        patch("services.fame.actions.modify_user_fame", new=AsyncMock(return_value={"333": 10})) as mock_modify,
        patch("services.common.get_server_config", new=AsyncMock(return_value=default_config)),
        patch("services.fame.common.create_fame_card_record", new=AsyncMock(return_value=_make_fame_card())),
    ):
        await command.callback(fame_cog, mock_interaction, mock_target, message="  Great carry in raid!  ")

    mock_modify.assert_called_once_with(
        db=fame_cog.bot.db,
        server_id="111",
        giver_id="222",
        receiver_id="333",
        amount=expected_amount,
        source=expected_source,
    )
    send_kwargs = mock_interaction.followup.send.call_args[1]
    view = send_kwargs["view"]
    assert isinstance(view, FameActionView)
    assert expected_verb in view.text_display.content
    assert view.message_display is not None
    assert view.message_display.content == '### "Great carry in raid!"'
    assert view.container.children[0] is view.header_section
    assert view.header_section.children == [view.text_display, view.message_display]
    assert view.header_section.accessory is view.thumbnail
    assert view.thumbnail.media.url == mock_target.display_avatar.url
    if command_name == "raise_fame":
        assert isinstance(view.container.children[1], discord.ui.Separator)
        assert view.container.children[1].visible is False
        assert view.container.children[2] is view.prompt_display
        assert isinstance(view.container.children[3], discord.ui.ActionRow)
    else:
        assert view.container.children == [view.header_section]

    allowed_mentions = send_kwargs["allowed_mentions"]
    assert allowed_mentions.everyone is False
    assert allowed_mentions.roles is False
    assert allowed_mentions.users == [mock_interaction.user, mock_target]


@pytest.mark.parametrize(
    ("command_name", "expected_container_len"),
    [
        ("raise_fame", 4),
        ("drop_fame", 1),
    ],
)
async def test_fame_cog_adjust_command_ignores_whitespace_only_message(
    fame_cog: FameCog,
    mock_interaction: MagicMock,
    mock_target: MagicMock,
    command_name: str,
    expected_container_len: int,
):
    command = getattr(fame_cog, command_name)
    default_config = ServerConfig(server_id="111")

    with (
        patch(
            "services.fame.actions.modify_user_fame",
            new=AsyncMock(return_value={"333": 10}),
        ),
        patch("services.common.get_server_config", new=AsyncMock(return_value=default_config)),
        patch("services.fame.common.create_fame_card_record", new=AsyncMock(return_value=_make_fame_card())),
    ):
        await command.callback(fame_cog, mock_interaction, mock_target, message="   \t  ")

    view = mock_interaction.followup.send.call_args[1]["view"]
    assert view.message_display is None
    assert view.container.children[0] is view.header_section
    assert view.header_section.children == [view.text_display]
    assert len(view.container.children) == expected_container_len


@pytest.mark.parametrize("command_name", ["raise_fame", "drop_fame"])
async def test_fame_cog_adjust_command_accepts_max_length_message(
    fame_cog: FameCog,
    mock_interaction: MagicMock,
    mock_target: MagicMock,
    command_name: str,
):
    command = getattr(fame_cog, command_name)
    default_config = ServerConfig(server_id="111")
    max_msg = "a" * MAX_FAME_MESSAGE_LENGTH

    with (
        patch(
            "services.fame.actions.modify_user_fame",
            new=AsyncMock(return_value={"333": 10}),
        ),
        patch("services.common.get_server_config", new=AsyncMock(return_value=default_config)),
        patch("services.fame.common.create_fame_card_record", new=AsyncMock(return_value=_make_fame_card())),
    ):
        await command.callback(fame_cog, mock_interaction, mock_target, message=f"  {max_msg}  ")

    view = mock_interaction.followup.send.call_args[1]["view"]
    assert view.message_display is not None
    assert view.message_display.content == f'### "{max_msg}"'


@pytest.mark.parametrize("command_name", ["raise_fame", "drop_fame"])
async def test_fame_cog_adjust_command_rejects_message_over_max_length_before_defer(
    fame_cog: FameCog,
    mock_interaction: MagicMock,
    mock_target: MagicMock,
    command_name: str,
):
    command = getattr(fame_cog, command_name)
    too_long = "a" * (MAX_FAME_MESSAGE_LENGTH + 1)

    with patch("services.fame.actions.modify_user_fame", new=AsyncMock()) as mock_modify:
        await command.callback(fame_cog, mock_interaction, mock_target, message=too_long)

    mock_modify.assert_not_called()
    mock_interaction.response.defer.assert_not_called()
    mock_interaction.response.send_message.assert_called_once_with(
        f"Message must be {MAX_FAME_MESSAGE_LENGTH} characters or fewer.",
        ephemeral=True,
    )


@pytest.mark.parametrize("command_name", ["raise_fame", "drop_fame"])
async def test_fame_cog_adjust_command_rejects_urls_and_invites_before_defer(
    fame_cog: FameCog,
    mock_interaction: MagicMock,
    mock_target: MagicMock,
    command_name: str,
):
    command = getattr(fame_cog, command_name)

    with patch("services.fame.actions.modify_user_fame", new=AsyncMock()) as mock_modify:
        await command.callback(
            fame_cog,
            mock_interaction,
            mock_target,
            message="join discord.gg/abc123",
        )

    mock_modify.assert_not_called()
    mock_interaction.response.defer.assert_not_called()
    mock_interaction.response.send_message.assert_called_once_with(
        "Message cannot contain links or server invites.",
        ephemeral=True,
    )


@pytest.mark.parametrize("command_name", ["raise_fame", "drop_fame"])
async def test_fame_cog_adjust_command_uses_configured_embed_color(
    fame_cog: FameCog,
    mock_interaction: MagicMock,
    mock_target: MagicMock,
    command_name: str,
):
    command = getattr(fame_cog, command_name)
    config = ServerConfig(server_id="111", embed_color=EmbedColor.BLURPLE)

    with (
        patch(
            "services.fame.actions.modify_user_fame",
            new=AsyncMock(return_value={"333": 10}),
        ),
        patch("services.common.get_server_config", new=AsyncMock(return_value=config)),
        patch("services.fame.common.create_fame_card_record", new=AsyncMock(return_value=_make_fame_card())),
    ):
        await command.callback(fame_cog, mock_interaction, mock_target)

    view = mock_interaction.followup.send.call_args[1]["view"]
    assert view.container.accent_colour == EmbedColor.BLURPLE.hex_value


async def test_fame_cog_adjust_command_falls_back_to_default_color_on_config_error(
    fame_cog: FameCog,
    mock_interaction: MagicMock,
    mock_target: MagicMock,
):
    with (
        patch(
            "services.fame.actions.modify_user_fame",
            new=AsyncMock(return_value={"333": 10}),
        ),
        patch(
            "services.common.get_server_config",
            new=AsyncMock(side_effect=RuntimeError("Config lookup failed")),
        ),
        patch("services.fame.common.create_fame_card_record", new=AsyncMock(return_value=_make_fame_card())),
    ):
        await fame_cog.raise_fame.callback(fame_cog, mock_interaction, mock_target)

    view = mock_interaction.followup.send.call_args[1]["view"]
    assert view.container.accent_colour == DEFAULT_EMBED_COLOR.hex_value


async def test_fame_cog_set_fame_defers_and_sends_public_embed(
    fame_cog: FameCog,
    mock_interaction: MagicMock,
    mock_target: MagicMock,
):
    events: list[str] = []
    mock_interaction.response.defer.side_effect = lambda **kwargs: events.append("defer")
    mock_interaction.user.roles = [MagicMock(id=999)]
    config = ServerConfig(server_id="111", embed_color=EmbedColor.GOLD, admin_role_ids=["999"])

    with (
        patch("services.common.get_server_config", new=AsyncMock()) as mock_get_config,
        patch("services.fame.actions.execute_set_user_fame_as_admin", new=AsyncMock()) as mock_set,
    ):
        mock_get_config.side_effect = lambda **kwargs: events.append("config_db") or config
        mock_set.side_effect = lambda **kwargs: events.append("db") or {"333": 42}
        await fame_cog.set_fame.callback(fame_cog, mock_interaction, user=mock_target, value=42)

    mock_get_config.assert_awaited_once_with(db=fame_cog.bot.db, server_id="111")
    mock_set.assert_called_once_with(
        db=fame_cog.bot.db,
        server_id="111",
        setter_id="222",
        target_id="333",
        new_fame=42,
    )
    assert events == ["defer", "config_db", "db"]
    mock_interaction.response.defer.assert_called_once_with()
    mock_interaction.delete_original_response.assert_not_called()
    mock_interaction.followup.send.assert_called_once()
    assert mock_interaction.followup.send.call_args[1].get("ephemeral", False) is False
    assert "view" not in mock_interaction.followup.send.call_args[1]
    embed = mock_interaction.followup.send.call_args[1]["embed"]
    assert embed.color.value == EmbedColor.GOLD.hex_value
    assert "set" in embed.description
    assert "fame level is now `42`" in embed.description


async def test_fame_cog_set_fame_on_self_is_permitted(
    fame_cog: FameCog,
    mock_interaction: MagicMock,
    mock_target: MagicMock,
):
    mock_target.id = mock_interaction.user.id
    mock_interaction.user.roles = [MagicMock(id=555), MagicMock(id=999)]
    config = ServerConfig(server_id="111", admin_role_ids=["888", "999"])

    with (
        patch("services.common.get_server_config", new=AsyncMock(return_value=config)),
        patch("services.fame.actions.execute_set_user_fame_as_admin", new=AsyncMock()) as mock_set,
    ):
        mock_set.return_value = {"222": 100}
        await fame_cog.set_fame.callback(fame_cog, mock_interaction, user=mock_target, value=100)

    mock_set.assert_awaited_once()
    mock_interaction.response.defer.assert_called_once_with()
    mock_interaction.delete_original_response.assert_not_called()
    mock_interaction.followup.send.assert_called_once()
    assert mock_interaction.followup.send.call_args[1].get("ephemeral", False) is False


@pytest.mark.parametrize(
    ("user_roles", "guild_permissions"),
    [
        ([], discord.Permissions.none()),
        ([MagicMock(id=777)], discord.Permissions.none()),
        ([MagicMock(id=777)], discord.Permissions(moderate_members=True)),
        (None, discord.Permissions(moderate_members=True)),
    ],
)
async def test_fame_cog_set_fame_rejects_non_admin_with_ephemeral_error(
    fame_cog: FameCog,
    mock_interaction: MagicMock,
    mock_target: MagicMock,
    user_roles: list[MagicMock] | None,
    guild_permissions: discord.Permissions,
):
    if user_roles is None:
        del mock_interaction.user.roles
    else:
        mock_interaction.user.roles = user_roles
    mock_interaction.user.guild_permissions = guild_permissions
    config = ServerConfig(server_id="111", admin_role_ids=["999"])

    with (
        patch("services.common.get_server_config", new=AsyncMock(return_value=config)),
        patch("services.fame.actions.execute_set_user_fame_as_admin", new=AsyncMock()) as mock_set,
    ):
        await fame_cog.set_fame.callback(fame_cog, mock_interaction, user=mock_target, value=42)

    mock_set.assert_not_called()
    mock_interaction.response.defer.assert_called_once_with()
    mock_interaction.delete_original_response.assert_called_once()
    mock_interaction.followup.send.assert_called_once_with(ADMIN_PERMISSION_ERROR, ephemeral=True)


async def test_fame_cog_set_fame_falls_back_to_moderate_members_when_no_admin_roles_configured(
    fame_cog: FameCog,
    mock_interaction: MagicMock,
    mock_target: MagicMock,
):
    mock_interaction.user.roles = []
    mock_interaction.user.guild_permissions = discord.Permissions(moderate_members=True)
    config = ServerConfig(server_id="111", embed_color=EmbedColor.BLURPLE, admin_role_ids=[])

    with (
        patch("services.common.get_server_config", new=AsyncMock(return_value=config)),
        patch("services.fame.actions.execute_set_user_fame_as_admin", new=AsyncMock()) as mock_set,
    ):
        mock_set.return_value = {"333": 15}
        await fame_cog.set_fame.callback(fame_cog, mock_interaction, user=mock_target, value=15)

    mock_set.assert_awaited_once_with(
        db=fame_cog.bot.db,
        server_id="111",
        setter_id="222",
        target_id="333",
        new_fame=15,
    )
    mock_interaction.response.defer.assert_called_once_with()
    mock_interaction.delete_original_response.assert_not_called()
    embed = mock_interaction.followup.send.call_args[1]["embed"]
    assert embed.color.value == EmbedColor.BLURPLE.hex_value
    assert "fame level is now `15`" in embed.description


@pytest.mark.parametrize(
    "guild_permissions",
    [
        discord.Permissions.none(),
        MagicMock(),
        None,
    ],
)
async def test_fame_cog_set_fame_rejects_without_moderate_members_when_no_admin_roles_configured(
    fame_cog: FameCog,
    mock_interaction: MagicMock,
    mock_target: MagicMock,
    guild_permissions: discord.Permissions | MagicMock | None,
):
    mock_interaction.user.roles = [MagicMock(id=999)]
    if guild_permissions is None:
        del mock_interaction.user.guild_permissions
    else:
        mock_interaction.user.guild_permissions = guild_permissions
    config = ServerConfig(server_id="111", admin_role_ids=[])

    with (
        patch("services.common.get_server_config", new=AsyncMock(return_value=config)),
        patch("services.fame.actions.execute_set_user_fame_as_admin", new=AsyncMock()) as mock_set,
    ):
        await fame_cog.set_fame.callback(fame_cog, mock_interaction, user=mock_target, value=42)

    mock_set.assert_not_called()
    mock_interaction.response.defer.assert_called_once_with()
    mock_interaction.delete_original_response.assert_called_once()
    mock_interaction.followup.send.assert_called_once_with(ADMIN_PERMISSION_ERROR, ephemeral=True)


async def test_fame_cog_set_fame_fails_closed_on_server_config_error(
    fame_cog: FameCog,
    mock_interaction: MagicMock,
    mock_target: MagicMock,
):
    mock_interaction.user.roles = [MagicMock(id=999)]

    with (
        patch("services.common.get_server_config", new=AsyncMock(side_effect=RuntimeError("MongoDB timeout"))),
        patch("services.fame.actions.execute_set_user_fame_as_admin", new=AsyncMock()) as mock_set,
    ):
        await fame_cog.set_fame.callback(fame_cog, mock_interaction, user=mock_target, value=42)

    mock_set.assert_not_called()
    mock_interaction.response.defer.assert_called_once_with()
    mock_interaction.delete_original_response.assert_called_once()
    mock_interaction.followup.send.assert_called_once_with(GENERIC_ERROR, ephemeral=True)


async def test_fame_cog_failure_after_defer_deletes_thinking_and_sends_ephemeral(
    fame_cog: FameCog,
    mock_interaction: MagicMock,
    mock_target: MagicMock,
):
    with (
        patch("services.fame.actions.modify_user_fame", new=AsyncMock()) as mock_modify,
        patch("services.common.get_server_config", new=AsyncMock()) as mock_get_config,
    ):
        mock_modify.side_effect = SelfFameError(action="raise")
        await fame_cog.raise_fame.callback(fame_cog, mock_interaction, mock_target)

    mock_get_config.assert_not_called()
    mock_interaction.response.defer.assert_called_once_with()
    mock_interaction.delete_original_response.assert_called_once()
    mock_interaction.followup.send.assert_called_once_with(
        "You cannot raise your own fame!",
        ephemeral=True,
    )


@pytest.mark.parametrize(
    ("command_name", "action"),
    [
        ("raise_fame", "raise"),
        ("drop_fame", "drop"),
    ],
)
async def test_fame_cog_rejects_self_target_before_defer(
    fame_cog: FameCog,
    mock_interaction: MagicMock,
    mock_target: MagicMock,
    command_name: str,
    action: str,
):
    mock_target.id = mock_interaction.user.id
    command = getattr(fame_cog, command_name)

    await command.callback(fame_cog, mock_interaction, mock_target)

    mock_interaction.response.send_message.assert_called_once()
    assert mock_interaction.response.send_message.call_args[1]["ephemeral"] is True
    assert f"You cannot {action} your own fame!" in mock_interaction.response.send_message.call_args[0][0]
    mock_interaction.response.defer.assert_not_called()
    mock_interaction.followup.send.assert_not_called()


@pytest.mark.parametrize(
    ("command_name", "action", "extra_kwargs"),
    [
        ("raise_fame", "raise", {}),
        ("drop_fame", "drop", {}),
        ("set_fame", "set", {"value": 10}),
    ],
)
async def test_fame_cog_rejects_bot_target_before_defer(
    fame_cog: FameCog,
    mock_interaction: MagicMock,
    mock_target: MagicMock,
    command_name: str,
    action: str,
    extra_kwargs: dict,
):
    mock_target.id = 444
    mock_target.bot = True
    command = getattr(fame_cog, command_name)

    await command.callback(fame_cog, mock_interaction, user=mock_target, **extra_kwargs)

    mock_interaction.response.send_message.assert_called_once()
    assert mock_interaction.response.send_message.call_args[1]["ephemeral"] is True
    assert f"You cannot {action} fame for a bot!" in mock_interaction.response.send_message.call_args[0][0]
    mock_interaction.response.defer.assert_not_called()
    mock_interaction.followup.send.assert_not_called()


@pytest.mark.parametrize(
    ("command_name", "extra_kwargs"),
    [
        ("raise_fame", {}),
        ("drop_fame", {}),
        ("set_fame", {"value": 10}),
        ("check_fame", {}),
    ],
)
async def test_fame_cog_rejects_outside_guild(
    fame_cog: FameCog,
    mock_interaction: MagicMock,
    mock_target: MagicMock,
    command_name: str,
    extra_kwargs: dict,
):
    mock_interaction.guild = None
    command = getattr(fame_cog, command_name)

    await command.callback(fame_cog, mock_interaction, user=mock_target, **extra_kwargs)

    mock_interaction.response.send_message.assert_called_once_with(
        "This command can only be used within a server.",
        ephemeral=True,
    )
    mock_interaction.response.defer.assert_not_called()


@pytest.mark.parametrize(
    ("use_explicit_target", "expected_user_id"),
    [
        (True, "333"),
        (False, "222"),
    ],
)
async def test_fame_cog_check_fame(
    fame_cog: FameCog,
    mock_interaction: MagicMock,
    mock_target: MagicMock,
    use_explicit_target: bool,
    expected_user_id: str,
):
    target_arg = mock_target if use_explicit_target else None
    config = ServerConfig(server_id="111", embed_color=EmbedColor.GREEN)

    with (
        patch("services.fame.common.get_user_fame_profile", new=AsyncMock()) as mock_profile,
        patch("services.common.get_server_config", new=AsyncMock(return_value=config)) as mock_get_config,
    ):
        mock_profile.return_value = MagicMock(total_fame=25)
        await fame_cog.check_fame.callback(fame_cog, mock_interaction, user=target_arg)

    mock_profile.assert_called_once_with(
        db=fame_cog.bot.db,
        server_id="111",
        user_id=expected_user_id,
    )
    mock_get_config.assert_awaited_once_with(db=fame_cog.bot.db, server_id="111")
    mock_interaction.response.send_message.assert_called_once()
    embed = mock_interaction.response.send_message.call_args[1]["embed"]
    assert embed.color.value == EmbedColor.GREEN.hex_value
    assert embed.fields[0].value == "`25`"


async def test_fame_cog_check_fame_falls_back_to_default_color_on_config_error(
    fame_cog: FameCog,
    mock_interaction: MagicMock,
    mock_target: MagicMock,
):
    with (
        patch("services.fame.common.get_user_fame_profile", new=AsyncMock(return_value=MagicMock(total_fame=10))),
        patch("services.common.get_server_config", new=AsyncMock(side_effect=RuntimeError("Config error"))),
    ):
        await fame_cog.check_fame.callback(fame_cog, mock_interaction, user=mock_target)

    embed = mock_interaction.response.send_message.call_args[1]["embed"]
    assert embed.color.value == DEFAULT_EMBED_COLOR.hex_value


async def test_fame_cog_board_uses_configured_embed_color(
    fame_cog: FameCog,
    mock_interaction: MagicMock,
):
    config = ServerConfig(server_id="111", embed_color=EmbedColor.RED)

    with patch("services.common.get_server_config", new=AsyncMock(return_value=config)) as mock_get_config:
        await fame_cog.board.callback(fame_cog, mock_interaction)

    mock_get_config.assert_awaited_once_with(db=fame_cog.bot.db, server_id="111")
    mock_interaction.response.send_message.assert_called_once()
    embed = mock_interaction.response.send_message.call_args[1]["embed"]
    assert embed.color.value == EmbedColor.RED.hex_value


async def test_fame_cog_board_uses_default_color_without_guild(
    fame_cog: FameCog,
    mock_interaction: MagicMock,
):
    mock_interaction.guild = None

    with patch("services.common.get_server_config", new=AsyncMock()) as mock_get_config:
        await fame_cog.board.callback(fame_cog, mock_interaction)

    mock_get_config.assert_not_called()
    embed = mock_interaction.response.send_message.call_args[1]["embed"]
    assert embed.color.value == DEFAULT_EMBED_COLOR.hex_value


@pytest.mark.parametrize(
    ("status", "reason", "exc_cls", "expects_followup"),
    [
        (404, "Not Found", "NotFound", True),
        (500, "Internal Server Error", "HTTPException", False),
    ],
)
async def test_fame_cog_failure_handles_delete_errors(
    fame_cog: FameCog,
    mock_interaction: MagicMock,
    mock_target: MagicMock,
    status: int,
    reason: str,
    exc_cls: str,
    expects_followup: bool,
):
    mock_response = MagicMock(status=status, reason=reason)
    exc = getattr(discord, exc_cls)(mock_response, {"code": 0, "message": reason})
    mock_interaction.delete_original_response = AsyncMock(side_effect=exc)

    with patch("services.fame.actions.modify_user_fame", new=AsyncMock()) as mock_modify:
        mock_modify.side_effect = DuplicateFameActionError(
            source=FameSource.FAME_RAISE_COMMAND,
            target_ids=["333"],
        )
        await fame_cog.raise_fame.callback(fame_cog, mock_interaction, mock_target)

    mock_interaction.response.defer.assert_called_once_with()
    mock_interaction.delete_original_response.assert_called_once()
    if expects_followup:
        mock_interaction.followup.send.assert_called_once_with(
            "You have already performed this fame action for <@333>!",
            ephemeral=True,
        )
    else:
        mock_interaction.followup.send.assert_not_called()


@pytest.mark.parametrize(
    ("command_name", "patch_target", "extra_kwargs"),
    [
        ("raise_fame", "services.fame.actions.modify_user_fame", {}),
        ("drop_fame", "services.fame.actions.modify_user_fame", {}),
        ("set_fame", "services.fame.actions.execute_set_user_fame_as_admin", {"value": 10}),
    ],
)
async def test_fame_cog_cleans_up_on_unexpected_db_error(
    fame_cog: FameCog,
    mock_interaction: MagicMock,
    mock_target: MagicMock,
    command_name: str,
    patch_target: str,
    extra_kwargs: dict,
):
    command = getattr(fame_cog, command_name)
    mock_interaction.user.roles = [MagicMock(id=999)]
    config = ServerConfig(server_id="111", admin_role_ids=["999"])

    with (
        patch("services.common.get_server_config", new=AsyncMock(return_value=config)),
        patch(patch_target, new=AsyncMock(side_effect=RuntimeError("MongoDB timeout"))),
    ):
        await command.callback(fame_cog, mock_interaction, user=mock_target, **extra_kwargs)

    mock_interaction.response.defer.assert_called_once_with()
    mock_interaction.delete_original_response.assert_called_once()
    mock_interaction.followup.send.assert_called_once_with(
        "Something went wrong. Please try again later.",
        ephemeral=True,
    )


def _make_member_stub(user_id: int, *, avatar_url: str | None = None) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.bot = False
    member.mention = f"<@{user_id}>"
    member.display_name = f"User{user_id}"
    member.display_avatar = MagicMock()
    member.display_avatar.url = avatar_url or f"https://example.com/avatar_{user_id}.png"
    return member


def _make_action_view(
    mock_target: MagicMock,
    *,
    targets: list[MagicMock] | None = None,
    db: MagicMock | None = None,
    actor_id: int = 222,
    action: str = "raise",
    action_past: str = "raised",
    delta: int = 1,
    include_actor: bool = False,
    card_id: str | None = TEST_CARD_ID,
    avatar_filename: str | None = None,
    message: str | None = None,
    embed_color: int | None = None,
    button_ttl: timedelta = FAME_ACTION_BUTTON_TTL,
) -> FameActionView:
    actor = _make_member_stub(actor_id)
    kwargs: dict = {
        "db": db or MagicMock(),
        "actor": actor,
        "targets": targets if targets is not None else [mock_target],
        "action": action,
        "action_past": action_past,
        "delta": delta,
        "include_actor": include_actor,
        "card_id": card_id,
        "avatar_filename": avatar_filename,
        "message": message,
        "button_ttl": button_ttl,
    }
    if embed_color is not None:
        kwargs["embed_color"] = embed_color
    return FameActionView(**kwargs)


def test_format_action_headline_and_prompt_helpers():
    actor = _make_member_stub(222)
    u1 = _make_member_stub(333)
    u2 = _make_member_stub(444)
    u3 = _make_member_stub(555)

    assert (
        format_action_headline(actor=actor, targets=[u1], action_past="raised")
        == "<@222> has raised <@333>'s level of fame!"
    )
    assert (
        format_action_headline(actor=actor, targets=[u1, u2], action_past="raised")
        == "<@222> has raised <@333> and <@444>'s level of fame!"
    )
    assert (
        format_action_headline(actor=actor, targets=[u1, u2, u3], action_past="dropped")
        == "<@222> has dropped <@333>, <@444>, and <@555>'s level of fame!"
    )
    with pytest.raises(ValueError, match="at least one target"):
        format_action_headline(actor=actor, targets=[], action_past="raised")

    assert format_action_prompt(actor=actor, include_actor=False) == "-# Join in:"
    assert format_action_prompt(actor=actor, include_actor=True) == "-# Join in (includes <@222>):"


async def test_fame_action_view_button_success_sends_ephemeral_confirmation(
    mock_interaction: MagicMock,
    mock_target: MagicMock,
):
    mock_db = MagicMock()
    view = _make_action_view(
        mock_target,
        db=mock_db,
        action="raise",
        action_past="raised",
        delta=1,
    )
    view.message = MagicMock()
    view.message.edit = AsyncMock()

    assert view.is_persistent() is True
    assert view.timeout is None
    assert isinstance(view.action_button, GiveFameButton)
    assert view.action_button.label == "Give fame"
    assert view.action_button.style == discord.ButtonStyle.success
    assert view.action_button.custom_id == f"fame:{TEST_CARD_ID}"
    assert view.media_gallery is None
    assert isinstance(view.container.children[0], discord.ui.Section)
    assert view.container.children[0].children == [view.text_display]
    assert isinstance(view.container.children[0].accessory, discord.ui.Thumbnail)
    assert view.container.children[0].accessory.media.url == mock_target.display_avatar.url
    assert isinstance(view.container.children[1], discord.ui.Separator)
    assert view.container.children[1].visible is False
    assert view.container.children[1].spacing == discord.SeparatorSpacing.small
    assert isinstance(view.container.children[2], discord.ui.TextDisplay)
    assert isinstance(view.container.children[3], discord.ui.ActionRow)

    mock_interaction.user.id = 555
    events: list[str] = []
    mock_interaction.response.defer.side_effect = lambda **kwargs: events.append("defer")
    expected_msg = "You have raised <@333>'s level of fame."

    with (
        patch(
            "services.fame.actions.get_fame_card_record",
            new=AsyncMock(return_value=_make_fame_card()),
        ) as mock_get_card,
        patch("services.fame.actions.modify_users_fame", new=AsyncMock()) as mock_modify,
    ):
        mock_modify.side_effect = lambda **kwargs: events.append("db") or {"333": 11}
        await view.action_button.callback(mock_interaction)

    mock_get_card.assert_awaited_once_with(db=mock_db, card_id=TEST_CARD_ID)

    assert events == ["defer", "db"]
    mock_interaction.response.defer.assert_called_once_with(ephemeral=True, thinking=True)
    mock_modify.assert_called_once_with(
        db=mock_db,
        server_id="111",
        giver_id="555",
        receiver_ids=["333"],
        amount=1,
        source=FameSource.GIVE_FAME_BUTTON,
        source_id=str(mock_interaction.message.id),
    )
    mock_interaction.followup.send.assert_called_once_with(expected_msg, ephemeral=True)
    assert view.action_button.label == "Give fame"
    view.message.edit.assert_not_called()


async def test_fame_action_view_drop_omits_button_and_prompt(mock_target: MagicMock):
    view = _make_action_view(mock_target, action="drop", action_past="dropped", delta=-1, card_id=None)

    assert view.action_button is None
    assert view.prompt_display is None
    assert view.timeout is None
    assert view.is_persistent() is True
    assert view.container.children == [view.header_section]


async def test_fame_action_view_multi_user_and_party_layouts(mock_target: MagicMock):
    second = _make_member_stub(444)
    third = _make_member_stub(555)

    # Multi-user raise with group avatar MediaGallery
    group_view = _make_action_view(
        mock_target,
        targets=[mock_target, second, third, mock_target],
        avatar_filename="fame_avatars.png",
        message="Great raid!",
    )
    assert group_view.target_ids == (333, 444, 555)
    assert group_view.header_section is None
    assert group_view.thumbnail is None
    assert group_view.text_display.content == "<@222> has raised <@333>, <@444>, and <@555>'s level of fame!"
    assert group_view.message_display is not None
    assert group_view.message_display.content == '### "Great raid!"'
    assert isinstance(group_view.media_gallery, discord.ui.MediaGallery)
    assert group_view.media_gallery.items[0].media.url == "attachment://fame_avatars.png"
    assert group_view.prompt_display is not None
    assert group_view.prompt_display.content == "-# Join in:"
    assert group_view.action_button is not None
    assert group_view.action_button.target_ids == (333, 444, 555)
    assert group_view.container.children[0] is group_view.text_display
    assert group_view.container.children[1] is group_view.message_display
    assert group_view.container.children[2] is group_view.media_gallery
    assert isinstance(group_view.container.children[3], discord.ui.Separator)
    assert group_view.container.children[4] is group_view.prompt_display
    assert isinstance(group_view.container.children[5], discord.ui.ActionRow)

    # 2-person party (1 initial target + include_actor=True) uses MediaGallery + party prompt
    duo_view = _make_action_view(
        mock_target,
        targets=[mock_target],
        include_actor=True,
        avatar_filename="fame_avatars.png",
    )
    assert duo_view.header_section is None
    assert duo_view.thumbnail is None
    assert duo_view.text_display.content == "<@222> has raised <@333>'s level of fame!"
    assert duo_view.media_gallery is not None
    assert duo_view.prompt_display is not None
    assert duo_view.prompt_display.content == "-# Join in (includes <@222>):"
    assert duo_view.action_button is not None
    assert duo_view.action_button.target_ids == (222, 333)

    # Graceful fallback when avatar_filename=None omits MediaGallery cleanly
    fallback_view = _make_action_view(
        mock_target,
        targets=[mock_target, second],
        avatar_filename=None,
    )
    assert fallback_view.header_section is None
    assert fallback_view.media_gallery is None
    assert fallback_view.container.children[0] is fallback_view.text_display
    assert isinstance(fallback_view.container.children[1], discord.ui.Separator)

    # Multi-user drop omits button/prompt while preserving MediaGallery
    drop_group_view = _make_action_view(
        mock_target,
        targets=[mock_target, second],
        action="drop",
        action_past="dropped",
        delta=-1,
        card_id=None,
        avatar_filename="fame_avatars.png",
    )
    assert drop_group_view.action_button is None
    assert drop_group_view.prompt_display is None
    assert drop_group_view.container.children == [drop_group_view.text_display, drop_group_view.media_gallery]

    # Raise with card_id=None omits button gracefully
    no_card_view = _make_action_view(mock_target, card_id=None)
    assert no_card_view.action_button is None
    assert no_card_view.prompt_display is None


async def test_fame_action_view_button_duplicate_click_sends_ephemeral_error(
    mock_interaction: MagicMock,
    mock_target: MagicMock,
):
    view = _make_action_view(mock_target)
    mock_interaction.user.id = 555
    dup_msg = "You have already used this button to give fame to <@333>!"

    with (
        patch("services.fame.actions.get_fame_card_record", new=AsyncMock(return_value=_make_fame_card())),
        patch("services.fame.actions.modify_users_fame", new=AsyncMock()) as mock_modify,
    ):
        mock_modify.side_effect = DuplicateFameActionError(
            source=FameSource.GIVE_FAME_BUTTON,
            target_ids=["333"],
        )
        await view.action_button.callback(mock_interaction)

    mock_interaction.response.defer.assert_called_once_with(ephemeral=True, thinking=True)
    mock_interaction.followup.send.assert_called_once_with(dup_msg, ephemeral=True)

    # Multi-target duplicate click sends generic button duplicate error
    mock_interaction.followup.send.reset_mock()
    with (
        patch(
            "services.fame.actions.get_fame_card_record",
            new=AsyncMock(return_value=_make_fame_card(target_ids=["333", "444"])),
        ),
        patch("services.fame.actions.modify_users_fame", new=AsyncMock()) as mock_modify,
    ):
        mock_modify.side_effect = DuplicateFameActionError(
            source=FameSource.GIVE_FAME_BUTTON,
            target_ids=["333", "444"],
        )
        await view.action_button.callback(mock_interaction)
    mock_interaction.followup.send.assert_called_once_with(
        "You have already used this button to give fame!",
        ephemeral=True,
    )


async def test_give_fame_button_second_click_handles_bulk_write_duplicate_error(
    mock_interaction: MagicMock,
    mock_target: MagicMock,
):
    mock_db = MagicMock()
    setup_mock_session(mock_db)
    mock_tx = MagicMock()
    mock_tx.insert_many = AsyncMock(side_effect=[MagicMock(), _make_duplicate_bulk_write_error()])
    mock_totals = MagicMock()
    mock_totals.bulk_write = AsyncMock(return_value=MagicMock())
    mock_totals.find = MagicMock(return_value=_AsyncDocCursor([{"user_id": "444", "total_fame": 1}]))
    _mock_fame_collections(mock_db, mock_tx=mock_tx, mock_totals=mock_totals)

    second = _make_member_stub(444)
    view = _make_action_view(mock_target, targets=[mock_target, second], db=mock_db)
    card = _make_fame_card(actor_id="222", target_ids=["333", "444"])
    mock_interaction.user.id = 333

    with patch("services.fame.actions.get_fame_card_record", new=AsyncMock(return_value=card)):
        await view.action_button.callback(mock_interaction)
        mock_interaction.followup.send.assert_called_once_with(
            "You have raised <@444>'s level of fame.",
            ephemeral=True,
        )

        mock_interaction.followup.send.reset_mock()
        await view.action_button.callback(mock_interaction)
        mock_interaction.followup.send.assert_called_once_with(
            "You have already used this button to give fame to <@444>!",
            ephemeral=True,
        )

    assert mock_tx.insert_many.await_count == 2
    assert mock_totals.bulk_write.await_count == 1


async def test_fame_action_view_button_rejects_self_target_before_defer(
    mock_interaction: MagicMock,
    mock_target: MagicMock,
):
    view = _make_action_view(mock_target, action="raise", action_past="raised", delta=1)
    mock_interaction.user.id = 333

    with (
        patch("services.fame.actions.get_fame_card_record", new=AsyncMock(return_value=_make_fame_card())),
        patch("services.fame.actions.modify_users_fame", new=AsyncMock()) as mock_modify,
    ):
        await view.action_button.callback(mock_interaction)

    mock_modify.assert_not_called()
    mock_interaction.response.defer.assert_not_called()
    mock_interaction.response.send_message.assert_called_once_with(
        "You cannot raise your own fame!",
        ephemeral=True,
    )


async def test_fame_action_view_button_rejects_original_actor_before_defer(
    mock_interaction: MagicMock,
    mock_target: MagicMock,
):
    view = _make_action_view(mock_target, actor_id=222)
    mock_interaction.user.id = 222

    with (
        patch("services.fame.actions.get_fame_card_record", new=AsyncMock(return_value=_make_fame_card())),
        patch("services.fame.actions.modify_users_fame", new=AsyncMock()) as mock_modify,
    ):
        await view.action_button.callback(mock_interaction)

    mock_modify.assert_not_called()
    mock_interaction.response.defer.assert_not_called()
    mock_interaction.response.send_message.assert_called_once_with(
        "You already gave fame when running this command!",
        ephemeral=True,
    )


async def test_give_fame_button_multi_target_self_skip_and_party_duo(
    mock_interaction: MagicMock,
    mock_target: MagicMock,
):
    second = _make_member_stub(444)
    mock_db = MagicMock()
    group_view = _make_action_view(mock_target, targets=[mock_target, second], db=mock_db)

    group_card = _make_fame_card(actor_id="222", target_ids=["333", "444"])

    # One of the targets (333) clicks: skips 333 and fames 444
    mock_interaction.user.id = 333
    with (
        patch("services.fame.actions.get_fame_card_record", new=AsyncMock(return_value=group_card)),
        patch("services.fame.actions.modify_users_fame", new=AsyncMock()) as mock_modify,
    ):
        mock_modify.return_value = {"444": 2}
        await group_view.action_button.callback(mock_interaction)
    mock_modify.assert_awaited_once_with(
        db=mock_db,
        server_id="111",
        giver_id="333",
        receiver_ids=["444"],
        amount=1,
        source=FameSource.GIVE_FAME_BUTTON,
        source_id=str(mock_interaction.message.id),
    )
    mock_interaction.followup.send.assert_called_with("You have raised <@444>'s level of fame.", ephemeral=True)

    # Bystander (555) clicks: fames both 333 and 444
    mock_interaction.user.id = 555
    mock_interaction.followup.send.reset_mock()
    with (
        patch("services.fame.actions.get_fame_card_record", new=AsyncMock(return_value=group_card)),
        patch("services.fame.actions.modify_users_fame", new=AsyncMock()) as mock_modify,
    ):
        mock_modify.return_value = {"333": 2, "444": 3}
        await group_view.action_button.callback(mock_interaction)
    mock_modify.assert_awaited_once_with(
        db=mock_db,
        server_id="111",
        giver_id="555",
        receiver_ids=["333", "444"],
        amount=1,
        source=FameSource.GIVE_FAME_BUTTON,
        source_id=str(mock_interaction.message.id),
    )
    mock_interaction.followup.send.assert_called_with(
        "You have raised <@333> and <@444>'s level of fame.",
        ephemeral=True,
    )

    # Bystander clicks on 3-target card: uses natural English Oxford comma formatting
    trio_card = _make_fame_card(actor_id="222", target_ids=["333", "444", "555"])
    mock_interaction.user.id = 666
    mock_interaction.followup.send.reset_mock()
    with (
        patch("services.fame.actions.get_fame_card_record", new=AsyncMock(return_value=trio_card)),
        patch("services.fame.actions.modify_users_fame", new=AsyncMock()) as mock_modify,
    ):
        mock_modify.return_value = {"333": 2, "444": 3, "555": 4}
        await group_view.action_button.callback(mock_interaction)
    mock_interaction.followup.send.assert_called_with(
        "You have raised <@333>, <@444>, and <@555>'s level of fame.",
        ephemeral=True,
    )

    # 2-person party duo (actor=222, target=333, include_actor=True)
    duo_view = _make_action_view(mock_target, targets=[mock_target], include_actor=True, db=mock_db)
    duo_card = _make_fame_card(actor_id="222", target_ids=["222", "333"])

    # Original actor (222) is rejected even though 222 is in party target_ids
    mock_interaction.user.id = 222
    mock_interaction.response.send_message.reset_mock()
    with (
        patch("services.fame.actions.get_fame_card_record", new=AsyncMock(return_value=duo_card)),
        patch("services.fame.actions.modify_users_fame", new=AsyncMock()) as mock_modify,
    ):
        await duo_view.action_button.callback(mock_interaction)
    mock_modify.assert_not_awaited()
    mock_interaction.response.send_message.assert_called_once_with(
        "You already gave fame when running this command!",
        ephemeral=True,
    )

    # Target (333) clicks on duo card: skips 333 and fames actor (222)
    mock_interaction.user.id = 333
    mock_interaction.followup.send.reset_mock()
    with (
        patch("services.fame.actions.get_fame_card_record", new=AsyncMock(return_value=duo_card)),
        patch("services.fame.actions.modify_users_fame", new=AsyncMock()) as mock_modify,
    ):
        mock_modify.return_value = {"222": 5}
        await duo_view.action_button.callback(mock_interaction)
    mock_modify.assert_awaited_once_with(
        db=mock_db,
        server_id="111",
        giver_id="333",
        receiver_ids=["222"],
        amount=1,
        source=FameSource.GIVE_FAME_BUTTON,
        source_id=str(mock_interaction.message.id),
    )
    mock_interaction.followup.send.assert_called_with("You have raised <@222>'s level of fame.", ephemeral=True)


async def test_fame_action_view_button_rejects_outside_guild(
    mock_interaction: MagicMock,
    mock_target: MagicMock,
):
    view = _make_action_view(mock_target)
    mock_interaction.guild = None

    with (
        patch(
            "services.fame.actions.get_fame_card_record",
            new=AsyncMock(return_value=_make_fame_card()),
        ) as mock_get_card,
        patch("services.fame.actions.modify_users_fame", new=AsyncMock()) as mock_modify,
    ):
        await view.action_button.callback(mock_interaction)

    mock_get_card.assert_not_awaited()
    mock_modify.assert_not_called()
    mock_interaction.response.defer.assert_not_called()
    mock_interaction.response.send_message.assert_called_once_with(
        "This button can only be used within a server.",
        ephemeral=True,
    )


async def test_fame_action_view_button_handles_unexpected_db_error(
    mock_interaction: MagicMock,
    mock_target: MagicMock,
):
    view = _make_action_view(mock_target)
    mock_interaction.user.id = 555

    with (
        patch("services.fame.actions.get_fame_card_record", new=AsyncMock(return_value=_make_fame_card())),
        patch("services.fame.actions.modify_users_fame", new=AsyncMock(side_effect=RuntimeError("MongoDB timeout"))),
    ):
        await view.action_button.callback(mock_interaction)

    mock_interaction.response.defer.assert_called_once_with(ephemeral=True, thinking=True)
    mock_interaction.followup.send.assert_called_once_with(GENERIC_ERROR, ephemeral=True)


async def test_give_fame_button_allows_click_just_before_24h_expiry(
    mock_interaction: MagicMock,
    mock_target: MagicMock,
):
    view = _make_action_view(mock_target)
    almost_expired = datetime.now(UTC) - timedelta(hours=23, minutes=59)
    mock_interaction.message = MagicMock(
        id=discord.utils.time_snowflake(almost_expired),
        created_at=almost_expired,
    )
    mock_interaction.message.edit = AsyncMock()
    mock_interaction.user.id = 555

    with (
        patch("services.fame.actions.get_fame_card_record", new=AsyncMock(return_value=_make_fame_card())),
        patch("services.fame.actions.modify_users_fame", new=AsyncMock()) as mock_modify,
    ):
        mock_modify.return_value = {"333": 5}
        await view.action_button.callback(mock_interaction)

    mock_modify.assert_awaited_once()
    assert view.action_button.disabled is False
    mock_interaction.message.edit.assert_not_called()


async def test_in_memory_give_fame_button_validates_persisted_card_expiration_even_before_message_age_ttl(
    mock_interaction: MagicMock,
    mock_target: MagicMock,
):
    view = _make_action_view(mock_target)
    mock_interaction.user.id = 555

    with (
        patch("services.fame.actions.get_fame_card_record", new=AsyncMock(return_value=None)) as mock_get_card,
        patch("services.fame.actions.modify_users_fame", new=AsyncMock()) as mock_modify,
    ):
        await view.action_button.callback(mock_interaction)

    mock_get_card.assert_awaited_once_with(db=view.db, card_id=TEST_CARD_ID)
    mock_modify.assert_not_awaited()
    assert view.action_button.disabled is True
    mock_interaction.response.send_message.assert_called_once_with(
        "This fame button has expired.",
        ephemeral=True,
    )
    mock_interaction.message.edit.assert_awaited_once_with(view=view)


async def test_give_fame_button_rejects_expired_24h_click_and_disables_button(
    mock_interaction: MagicMock,
    mock_target: MagicMock,
):
    view = _make_action_view(mock_target)
    expired_at = datetime.now(UTC) - timedelta(hours=24, minutes=1)
    mock_interaction.message = MagicMock(
        id=discord.utils.time_snowflake(expired_at),
        created_at=expired_at,
    )
    mock_interaction.message.edit = AsyncMock()
    mock_interaction.user.id = 555

    with (
        patch(
            "services.fame.actions.get_fame_card_record",
            new=AsyncMock(return_value=_make_fame_card()),
        ) as mock_get_card,
        patch("services.fame.actions.modify_users_fame", new=AsyncMock()) as mock_modify,
    ):
        await view.action_button.callback(mock_interaction)

    mock_get_card.assert_not_awaited()
    mock_modify.assert_not_called()
    mock_interaction.response.defer.assert_not_called()
    mock_interaction.response.send_message.assert_called_once_with(
        "This fame button has expired.",
        ephemeral=True,
    )
    assert view.action_button.disabled is True
    mock_interaction.message.edit.assert_awaited_once_with(view=view)


@pytest.mark.parametrize(
    ("status", "reason", "exc_cls"),
    [
        (404, "Not Found", "NotFound"),
        (500, "Internal Server Error", "HTTPException"),
    ],
)
async def test_give_fame_button_expired_handles_edit_errors(
    mock_interaction: MagicMock,
    mock_target: MagicMock,
    status: int,
    reason: str,
    exc_cls: str,
):
    view = _make_action_view(mock_target)
    expired_at = datetime.now(UTC) - timedelta(hours=25)
    mock_response = MagicMock(status=status, reason=reason)
    exc = getattr(discord, exc_cls)(mock_response, {"code": 0, "message": reason})
    mock_interaction.message = MagicMock(
        id=discord.utils.time_snowflake(expired_at),
        created_at=expired_at,
    )
    mock_interaction.message.edit = AsyncMock(side_effect=exc)
    mock_interaction.user.id = 555

    await view.action_button.callback(mock_interaction)

    assert view.action_button.disabled is True
    mock_interaction.response.send_message.assert_called_once_with(
        "This fame button has expired.",
        ephemeral=True,
    )
    mock_interaction.message.edit.assert_awaited_once_with(view=view)


async def test_give_fame_button_from_custom_id_restores_across_restarts(
    mock_interaction: MagicMock,
):
    mock_db = MagicMock()
    mock_interaction.client.db = mock_db
    mock_interaction.user.id = 333
    custom_id = f"fame:{TEST_CARD_ID}"
    match = GiveFameButton.__discord_ui_compiled_template__.fullmatch(custom_id)
    assert match is not None

    base_item = discord.ui.Button(label="Give fame", custom_id=custom_id, disabled=False)
    button = await GiveFameButton.from_custom_id(mock_interaction, base_item, match)
    assert button.db is mock_db
    assert button.card_id == TEST_CARD_ID
    assert button.actor_id is None
    assert button.target_ids is None
    assert button.action == "raise"
    assert button.disabled is False

    stored_card = _make_fame_card(actor_id="222", target_ids=["222", "333", "444"])
    with (
        patch("services.fame.actions.get_fame_card_record", new=AsyncMock(return_value=stored_card)) as mock_get_card,
        patch("services.fame.actions.modify_users_fame", new=AsyncMock()) as mock_modify,
    ):
        mock_modify.return_value = {"222": 10, "444": 12}
        await button.callback(mock_interaction)

    mock_get_card.assert_awaited_once_with(db=mock_db, card_id=TEST_CARD_ID)
    mock_modify.assert_awaited_once_with(
        db=mock_db,
        server_id="111",
        giver_id="333",
        receiver_ids=["222", "444"],
        amount=1,
        source=FameSource.GIVE_FAME_BUTTON,
        source_id=str(mock_interaction.message.id),
    )
    mock_interaction.followup.send.assert_called_once_with(
        "You have raised <@222> and <@444>'s level of fame.",
        ephemeral=True,
    )


async def test_give_fame_button_from_custom_id_handles_missing_mismatch_and_db_error(
    mock_interaction: MagicMock,
):
    mock_db = MagicMock()
    mock_interaction.client.db = mock_db
    mock_interaction.user.id = 555
    custom_id = f"fame:{TEST_CARD_ID}"
    match = GiveFameButton.__discord_ui_compiled_template__.fullmatch(custom_id)
    assert match is not None
    base_item = discord.ui.Button(label="Give fame", custom_id=custom_id, disabled=False)

    # Missing/expired DB card disables button
    view = discord.ui.LayoutView(timeout=None)
    missing_btn = await GiveFameButton.from_custom_id(mock_interaction, base_item, match)
    view.add_item(discord.ui.ActionRow(missing_btn))
    with (
        patch("services.fame.actions.get_fame_card_record", new=AsyncMock(return_value=None)),
        patch("services.fame.actions.modify_users_fame", new=AsyncMock()) as mock_modify,
    ):
        await missing_btn.callback(mock_interaction)
    mock_modify.assert_not_awaited()
    assert missing_btn.disabled is True
    mock_interaction.response.send_message.assert_called_once_with("This fame button has expired.", ephemeral=True)
    mock_interaction.message.edit.assert_awaited_once_with(view=view)

    # Server mismatch fails cleanly
    mock_interaction.response.send_message.reset_mock()
    wrong_server_card = _make_fame_card(server_id="999")
    mismatch_btn = await GiveFameButton.from_custom_id(mock_interaction, base_item, match)
    with (
        patch("services.fame.actions.get_fame_card_record", new=AsyncMock(return_value=wrong_server_card)),
        patch("services.fame.actions.modify_users_fame", new=AsyncMock()) as mock_modify,
    ):
        await mismatch_btn.callback(mock_interaction)
    mock_modify.assert_not_awaited()
    mock_interaction.response.send_message.assert_called_once_with(GENERIC_ERROR, ephemeral=True)

    # DB lookup failure sends GENERIC_ERROR cleanly
    mock_interaction.response.send_message.reset_mock()
    error_btn = await GiveFameButton.from_custom_id(mock_interaction, base_item, match)
    with (
        patch("services.fame.actions.get_fame_card_record", new=AsyncMock(side_effect=RuntimeError("DB down"))),
        patch("services.fame.actions.modify_users_fame", new=AsyncMock()) as mock_modify,
    ):
        await error_btn.callback(mock_interaction)
    mock_modify.assert_not_awaited()
    mock_interaction.response.send_message.assert_called_once_with(GENERIC_ERROR, ephemeral=True)

    # Missing db on client sends GENERIC_ERROR cleanly
    mock_interaction.response.send_message.reset_mock()
    mock_interaction.client.db = None
    no_db_btn = await GiveFameButton.from_custom_id(mock_interaction, base_item, match)
    await no_db_btn.callback(mock_interaction)
    mock_interaction.response.send_message.assert_called_once_with(GENERIC_ERROR, ephemeral=True)


async def test_give_fame_button_rejects_missing_message(
    mock_interaction: MagicMock,
    mock_target: MagicMock,
):
    view = _make_action_view(mock_target)
    mock_interaction.user.id = 555
    mock_interaction.message = None
    await view.action_button.callback(mock_interaction)
    mock_interaction.response.send_message.assert_called_once_with(GENERIC_ERROR, ephemeral=True)


def test_give_fame_button_and_view_validation_rejects_invalid_inputs(mock_target: MagicMock):
    with pytest.raises(ValueError, match="Unsupported fame button action"):
        _make_action_view(mock_target, action="set", action_past="set", delta=0)

    with pytest.raises(ValueError, match="at least one target"):
        _make_action_view(mock_target, targets=[])

    with pytest.raises(ValueError, match="card_id"):
        _make_action_view(mock_target, card_id="not-a-uuid")

    with pytest.raises(ValueError, match="Unsupported fame button action"):
        GiveFameButton(db=MagicMock(), card_id=TEST_CARD_ID, action="drop")

    with pytest.raises(ValueError, match="target_ids"):
        GiveFameButton(db=MagicMock(), card_id=TEST_CARD_ID, target_ids=[])


def test_fame_action_view_accepts_custom_embed_color(mock_target: MagicMock):
    view = _make_action_view(mock_target, embed_color=EmbedColor.PURPLE.hex_value)
    assert view.container.accent_colour == EmbedColor.PURPLE.hex_value


def test_fame_action_view_collapses_multiline_and_escapes_markdown_and_mentions(mock_target: MagicMock):
    view = _make_action_view(mock_target, message="line one\n@everyone *bold*")
    assert view.message_display is not None
    assert view.message_display.content == '### "line one @\u200beveryone \\*bold\\*"'
    assert view.container.children[0] is view.header_section
    assert view.header_section.children == [view.text_display, view.message_display]
    assert view.header_section.accessory is view.thumbnail
    assert view.thumbnail.media.url == mock_target.display_avatar.url
    assert isinstance(view.container.children[1], discord.ui.Separator)
    assert view.container.children[1].visible is False
    assert view.container.children[2] is view.prompt_display
    assert isinstance(view.container.children[3], discord.ui.ActionRow)


def _configure_reaction_bot(
    fame_cog: FameCog,
    *,
    bot_id: int = 999,
    guild: MagicMock | None = None,
    cached_user: MagicMock | None = None,
    fetched_user: MagicMock | None = None,
    fetch_user_side_effect: Exception | None = None,
    channel: MagicMock | None = None,
    partial_channel: MagicMock | None = None,
) -> MagicMock:
    bot = fame_cog.bot
    bot.user = MagicMock(id=bot_id)
    bot.get_guild.return_value = guild
    bot.get_user.return_value = cached_user
    if fetch_user_side_effect is not None:
        bot.fetch_user = AsyncMock(side_effect=fetch_user_side_effect)
    else:
        bot.fetch_user = AsyncMock(return_value=fetched_user)
    bot.get_channel.return_value = channel
    bot.get_partial_messageable.return_value = partial_channel
    return bot


def _make_reaction_payload(
    *,
    guild_id: int | None = 111,
    channel_id: int = 444,
    message_id: int | None = None,
    user_id: int = 222,
    emoji_id: int | None = 777,
    emoji_name: str | None = "plusfame",
    member_bot: bool | None = False,
    message_author_id: int | None = 333,
) -> MagicMock:
    payload = MagicMock()
    payload.guild_id = guild_id
    payload.channel_id = channel_id
    payload.message_id = message_id if message_id is not None else discord.utils.time_snowflake(datetime.now(UTC))
    payload.user_id = user_id
    payload.message_author_id = message_author_id
    payload.emoji = MagicMock(id=emoji_id)
    payload.emoji.name = emoji_name
    if member_bot is None:
        payload.member = None
    else:
        payload.member = MagicMock(id=user_id, bot=member_bot)
        payload.member.send = AsyncMock()
    return payload


@pytest.mark.parametrize(
    (
        "fame_emoji_id",
        "defame_emoji_id",
        "reaction_emoji_id",
        "reaction_emoji_name",
        "expected_amount",
        "expected_source",
        "is_admin_giver",
    ),
    [
        ("777", "888", 777, "plusfame", 1, FameSource.FAME_REACTION, False),
        ("777", "888", 888, "minusfame", -1, FameSource.DEFAME_REACTION, False),
        ("777", "888", 777, "plusfame", 1, FameSource.FAME_REACTION, True),
        ("⭐", "👎", None, "⭐", 1, FameSource.FAME_REACTION, False),
        ("⭐", "👎", None, "⭐️", 1, FameSource.FAME_REACTION, False),
        ("❤️", "👎", None, "❤", 1, FameSource.FAME_REACTION, False),
        ("⭐", "👎", None, "👎", -1, FameSource.DEFAME_REACTION, False),
        ("⭐", "888", 888, "minusfame", -1, FameSource.DEFAME_REACTION, False),
    ],
)
async def test_reaction_add_fame_and_defame_adjust_author_silently(
    fame_cog: FameCog,
    fame_emoji_id: str,
    defame_emoji_id: str,
    reaction_emoji_id: int | None,
    reaction_emoji_name: str,
    expected_amount: int,
    expected_source: FameSource,
    is_admin_giver: bool,
):
    human_author = MagicMock(id=333, bot=False)
    human_author.send = AsyncMock()
    _configure_reaction_bot(fame_cog, fetched_user=human_author)
    payload = _make_reaction_payload(
        emoji_id=reaction_emoji_id,
        emoji_name=reaction_emoji_name,
        message_author_id=333,
    )
    if is_admin_giver:
        payload.member.roles = [MagicMock(id=999)]
        payload.member.guild_permissions = discord.Permissions(administrator=True)

    config = ServerConfig(
        server_id="111",
        admin_role_ids=["999"],
        fame_emoji_id=fame_emoji_id,
        defame_emoji_id=defame_emoji_id,
    )

    with (
        patch("services.fame.reactions.get_server_config", new=AsyncMock(return_value=config)),
        patch(
            "services.fame.reactions.modify_user_fame",
            new=AsyncMock(return_value={"333": 1}),
        ) as mock_modify,
    ):
        await fame_cog.on_raw_reaction_add(payload)

    mock_modify.assert_awaited_once_with(
        db=fame_cog.bot.db,
        server_id="111",
        giver_id="222",
        receiver_id="333",
        amount=expected_amount,
        source=expected_source,
        source_id=str(payload.message_id),
    )
    payload.member.send.assert_not_called()
    human_author.send.assert_not_called()


async def test_reaction_add_duplicate_reaction_gives_no_feedback(fame_cog: FameCog):
    human_author = MagicMock(id=333, bot=False)
    human_author.send = AsyncMock()
    _configure_reaction_bot(fame_cog, fetched_user=human_author)
    payload = _make_reaction_payload(emoji_id=777, message_author_id=333)
    config = ServerConfig(server_id="111", fame_emoji_id="777", defame_emoji_id="888")

    with (
        patch("services.fame.reactions.get_server_config", new=AsyncMock(return_value=config)),
        patch(
            "services.fame.reactions.modify_user_fame",
            new=AsyncMock(
                side_effect=DuplicateFameActionError(
                    source=FameSource.FAME_REACTION,
                    target_ids=["333"],
                )
            ),
        ) as mock_modify,
        patch("services.fame.reactions.logger.exception") as mock_log_exception,
    ):
        await fame_cog.on_raw_reaction_add(payload)

    mock_modify.assert_awaited_once()
    mock_log_exception.assert_not_called()
    payload.member.send.assert_not_called()
    human_author.send.assert_not_called()

    # Self-fame domain errors from reaction fame are also ignored silently without logging tracebacks
    with (
        patch("services.fame.reactions.get_server_config", new=AsyncMock(return_value=config)),
        patch(
            "services.fame.reactions.modify_user_fame",
            new=AsyncMock(side_effect=SelfFameError(action="raise")),
        ),
        patch("services.fame.reactions.logger.exception") as mock_log_exception,
    ):
        await fame_cog.on_raw_reaction_add(payload)

    mock_log_exception.assert_not_called()


async def test_reaction_add_skips_messages_older_than_24_hours(fame_cog: FameCog):
    bot = _configure_reaction_bot(fame_cog)
    old_message_id = discord.utils.time_snowflake(datetime.now(UTC) - timedelta(hours=24, minutes=1))
    payload = _make_reaction_payload(emoji_id=777, message_id=old_message_id, message_author_id=333)

    with (
        patch("services.fame.reactions.get_server_config", new=AsyncMock()) as mock_get_config,
        patch("services.fame.reactions.modify_user_fame", new=AsyncMock()) as mock_modify,
    ):
        await fame_cog.on_raw_reaction_add(payload)

    mock_get_config.assert_not_called()
    mock_modify.assert_not_called()
    bot.fetch_user.assert_not_called()


async def test_reaction_add_accepts_message_within_24_hours_across_utc_midnight(fame_cog: FameCog):
    now_after_midnight = datetime(2026, 11, 25, 0, 5, 0, tzinfo=UTC)
    sent_before_midnight = datetime(2026, 11, 24, 23, 55, 0, tzinfo=UTC)
    msg_id = discord.utils.time_snowflake(sent_before_midnight)

    human_author = MagicMock(id=333, bot=False)
    _configure_reaction_bot(fame_cog, fetched_user=human_author)
    payload = _make_reaction_payload(emoji_id=777, message_id=msg_id, message_author_id=333)
    config = ServerConfig(server_id="111", fame_emoji_id="777")

    with (
        patch("handlers.fame.reactions.datetime") as mock_datetime,
        patch("services.fame.reactions.get_server_config", new=AsyncMock(return_value=config)),
        patch(
            "services.fame.reactions.modify_user_fame",
            new=AsyncMock(return_value={"333": 1}),
        ) as mock_modify,
    ):
        mock_datetime.now.return_value = now_after_midnight
        await fame_cog.on_raw_reaction_add(payload)

    mock_modify.assert_awaited_once_with(
        db=fame_cog.bot.db,
        server_id="111",
        giver_id="222",
        receiver_id="333",
        amount=1,
        source=FameSource.FAME_REACTION,
        source_id=str(msg_id),
    )


@pytest.mark.parametrize(
    ("fame_emoji_id", "defame_emoji_id", "reaction_emoji_id", "reaction_emoji_name"),
    [
        (None, None, 777, "plusfame"),
        (None, None, None, "⭐"),
        ("777", None, 888, "minusfame"),
        (None, "888", 777, "plusfame"),
        ("777", "888", 123456, "other"),
        ("⭐", "👎", None, "🔥"),
        ("⭐", "👎", None, "star"),
        ("⭐", "👎", 777, "star"),
    ],
)
async def test_reaction_add_skips_when_emojis_unconfigured_or_non_matching(
    fame_cog: FameCog,
    fame_emoji_id: str | None,
    defame_emoji_id: str | None,
    reaction_emoji_id: int | None,
    reaction_emoji_name: str,
):
    bot = _configure_reaction_bot(fame_cog)
    payload = _make_reaction_payload(emoji_id=reaction_emoji_id, emoji_name=reaction_emoji_name)
    config = ServerConfig(
        server_id="111",
        fame_emoji_id=fame_emoji_id,
        defame_emoji_id=defame_emoji_id,
    )

    with (
        patch("services.fame.reactions.get_server_config", new=AsyncMock(return_value=config)),
        patch("services.fame.reactions.modify_user_fame", new=AsyncMock()) as mock_modify,
    ):
        await fame_cog.on_raw_reaction_add(payload)

    mock_modify.assert_not_called()
    bot.fetch_user.assert_not_called()


@pytest.mark.parametrize(
    ("guild_id", "emoji_id", "emoji_name", "user_id", "message_author_id"),
    [
        (None, 777, "plusfame", 222, 333),
        (111, None, "", 222, 333),
        (111, None, None, 222, 333),
        (111, 777, "plusfame", 222, 222),
        (111, 777, "plusfame", 999, 333),
        (111, 777, "plusfame", 222, 999),
    ],
)
async def test_reaction_add_early_filters_skip_db_lookups(
    fame_cog: FameCog,
    guild_id: int | None,
    emoji_id: int | None,
    emoji_name: str | None,
    user_id: int,
    message_author_id: int,
):
    _configure_reaction_bot(fame_cog, bot_id=999)
    payload = _make_reaction_payload(
        guild_id=guild_id,
        emoji_id=emoji_id,
        emoji_name=emoji_name,
        user_id=user_id,
        message_author_id=message_author_id,
    )

    with (
        patch("services.fame.reactions.get_server_config", new=AsyncMock()) as mock_get_config,
        patch("services.fame.reactions.modify_user_fame", new=AsyncMock()) as mock_modify,
    ):
        await fame_cog.on_raw_reaction_add(payload)

    mock_get_config.assert_not_called()
    mock_modify.assert_not_called()


@pytest.mark.parametrize(("member_bot", "member_system"), [(True, False), (False, True)])
async def test_reaction_add_ignores_bot_or_system_member_giver_before_db(
    fame_cog: FameCog,
    member_bot: bool,
    member_system: bool,
):
    _configure_reaction_bot(fame_cog)
    payload = _make_reaction_payload(member_bot=member_bot)
    payload.member.system = member_system

    with (
        patch("services.fame.reactions.get_server_config", new=AsyncMock()) as mock_get_config,
        patch("services.fame.reactions.modify_user_fame", new=AsyncMock()) as mock_modify,
    ):
        await fame_cog.on_raw_reaction_add(payload)

    mock_get_config.assert_not_called()
    mock_modify.assert_not_called()


async def test_reaction_add_ignores_bot_giver_when_payload_member_missing(fame_cog: FameCog):
    bot_giver = MagicMock(id=222, bot=True)
    _configure_reaction_bot(fame_cog, fetched_user=bot_giver)
    payload = _make_reaction_payload(member_bot=None)
    config = ServerConfig(server_id="111", fame_emoji_id="777")

    with (
        patch("services.fame.reactions.get_server_config", new=AsyncMock(return_value=config)),
        patch("services.fame.reactions.modify_user_fame", new=AsyncMock()) as mock_modify,
    ):
        await fame_cog.on_raw_reaction_add(payload)

    mock_modify.assert_not_called()


async def test_reaction_add_skips_when_resolve_reaction_author_id_returns_none(fame_cog: FameCog):
    _configure_reaction_bot(fame_cog)
    payload = _make_reaction_payload(emoji_id=777, message_author_id=333)
    config = ServerConfig(server_id="111", fame_emoji_id="777")

    with (
        patch("services.fame.reactions.get_server_config", new=AsyncMock(return_value=config)),
        patch("handlers.fame.reactions.resolve_reaction_author_id", new=AsyncMock(return_value=None)) as mock_resolve,
        patch("services.fame.reactions.modify_user_fame", new=AsyncMock()) as mock_modify,
    ):
        await fame_cog.on_raw_reaction_add(payload)

    mock_resolve.assert_awaited_once()
    mock_modify.assert_not_called()


async def test_reaction_add_falls_back_to_fetch_message_when_author_id_missing(fame_cog: FameCog):
    mock_message = MagicMock()
    mock_message.webhook_id = None
    mock_message.author = MagicMock(id=333, bot=False)
    mock_channel = MagicMock()
    mock_channel.fetch_message = AsyncMock(return_value=mock_message)

    _configure_reaction_bot(fame_cog, channel=mock_channel)
    msg_id = discord.utils.time_snowflake(datetime.now(UTC))
    payload = _make_reaction_payload(emoji_id=777, message_id=msg_id, message_author_id=None)
    config = ServerConfig(server_id="111", fame_emoji_id="777")

    with (
        patch("services.fame.reactions.get_server_config", new=AsyncMock(return_value=config)),
        patch(
            "services.fame.reactions.modify_user_fame",
            new=AsyncMock(return_value={"333": 1}),
        ) as mock_modify,
    ):
        await fame_cog.on_raw_reaction_add(payload)

    mock_channel.fetch_message.assert_awaited_once_with(msg_id)
    mock_modify.assert_awaited_once_with(
        db=fame_cog.bot.db,
        server_id="111",
        giver_id="222",
        receiver_id="333",
        amount=1,
        source=FameSource.FAME_REACTION,
        source_id=str(msg_id),
    )


async def test_reaction_add_handles_config_and_modify_errors_silently(fame_cog: FameCog):
    human_author = MagicMock(id=333, bot=False)
    _configure_reaction_bot(fame_cog, fetched_user=human_author)
    payload = _make_reaction_payload(emoji_id=777, message_author_id=333)
    config = ServerConfig(server_id="111", fame_emoji_id="777")

    with (
        patch("services.fame.reactions.get_server_config", new=AsyncMock(side_effect=RuntimeError("Mongo error"))),
        patch("services.fame.reactions.modify_user_fame", new=AsyncMock()) as mock_modify,
    ):
        await fame_cog.on_raw_reaction_add(payload)
    mock_modify.assert_not_called()

    with (
        patch("services.fame.reactions.get_server_config", new=AsyncMock(return_value=config)),
        patch("services.fame.reactions.modify_user_fame", new=AsyncMock(side_effect=RuntimeError("Write error"))),
    ):
        await fame_cog.on_raw_reaction_add(payload)
    payload.member.send.assert_not_called()


async def test_reaction_add_ignores_cached_webhook_message_without_fetch_user(fame_cog: FameCog):
    clear_user_bot_cache()
    bot = _configure_reaction_bot(fame_cog)
    msg_id = discord.utils.time_snowflake(datetime.now(UTC))
    cached_webhook_msg = MagicMock(id=msg_id, webhook_id=88888)
    cached_webhook_msg.author = MagicMock(id=88888, bot=True)
    bot.cached_messages = discord.utils.SequenceProxy([cached_webhook_msg])

    payload = _make_reaction_payload(emoji_id=777, message_id=msg_id, message_author_id=88888)
    config = ServerConfig(server_id="111", fame_emoji_id="777")

    with (
        patch("services.fame.reactions.get_server_config", new=AsyncMock(return_value=config)),
        patch("services.fame.reactions.modify_user_fame", new=AsyncMock()) as mock_modify,
    ):
        await fame_cog.on_raw_reaction_add(payload)

    bot.fetch_user.assert_not_called()
    mock_modify.assert_not_called()


async def test_reaction_add_caches_uncached_author_and_webhook_lookups_across_reactions(fame_cog: FameCog):
    clear_user_bot_cache()
    bot = _configure_reaction_bot(
        fame_cog,
        fetch_user_side_effect=discord.NotFound(
            MagicMock(status=404, reason="Not Found"), {"code": 0, "message": "Unknown"}
        ),
    )
    config = ServerConfig(server_id="111", fame_emoji_id="777")
    now = datetime.now(UTC)
    payload_one = _make_reaction_payload(
        emoji_id=777,
        user_id=222,
        message_id=discord.utils.time_snowflake(now),
        message_author_id=88888,
    )
    payload_two = _make_reaction_payload(
        emoji_id=777,
        user_id=223,
        message_id=discord.utils.time_snowflake(now + timedelta(seconds=1)),
        message_author_id=88888,
    )

    with (
        patch("services.fame.reactions.get_server_config", new=AsyncMock(return_value=config)),
        patch("services.fame.reactions.modify_user_fame", new=AsyncMock()) as mock_modify,
    ):
        await fame_cog.on_raw_reaction_add(payload_one)
        await fame_cog.on_raw_reaction_add(payload_two)

    bot.fetch_user.assert_awaited_once_with(88888)
    mock_modify.assert_not_called()


async def test_reaction_add_with_real_discord_partial_emoji_standard_star(fame_cog: FameCog):
    human_author = MagicMock(id=333, bot=False)
    _configure_reaction_bot(fame_cog, fetched_user=human_author)
    payload = _make_reaction_payload(message_author_id=333)
    payload.emoji = discord.PartialEmoji(name="⭐")
    config = ServerConfig(server_id="111", fame_emoji_id="⭐")

    with (
        patch("services.fame.reactions.get_server_config", new=AsyncMock(return_value=config)),
        patch(
            "services.fame.reactions.modify_user_fame",
            new=AsyncMock(return_value={"333": 1}),
        ) as mock_modify,
    ):
        await fame_cog.on_raw_reaction_add(payload)

    mock_modify.assert_awaited_once_with(
        db=fame_cog.bot.db,
        server_id="111",
        giver_id="222",
        receiver_id="333",
        amount=1,
        source=FameSource.FAME_REACTION,
        source_id=str(payload.message_id),
    )


MENTION_ACTOR_ID = 222000000000000001
MENTION_TARGET_1_ID = 333000000000000001
MENTION_TARGET_2_ID = 444000000000000002
MENTION_TARGET_3_ID = 555000000000000003
MENTION_BOT_TARGET_ID = 666000000000000004
MENTION_MSG_ID = 888000000000000001


def _make_mention_member(
    user_id: int,
    *,
    display_name: str | None = None,
    bot: bool = False,
    system: bool = False,
) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.bot = bot
    member.system = system
    member.display_name = display_name or f"User{user_id}"
    member.mention = f"<@{user_id}>"
    member.display_avatar = MagicMock()
    member.display_avatar.url = f"https://example.com/avatar_{user_id}.png"
    member.roles = []
    member.guild_permissions = discord.Permissions.none()
    return member


def _make_mention_guild(*, guild_id: int = 111, members: list[MagicMock] | None = None) -> MagicMock:
    guild = MagicMock(spec=discord.Guild)
    guild.id = guild_id
    guild.name = "Test Server"
    guild.icon = MagicMock(url=f"https://example.com/guild_{guild_id}.png")
    guild.me = MagicMock(spec=discord.Member)
    guild.me.display_name = "grouchibot"
    member_map = {member.id: member for member in (members or [])}
    guild.get_member = MagicMock(side_effect=lambda mid: member_map.get(mid))
    guild.get_role = MagicMock(return_value=None)
    guild.get_channel_or_thread = MagicMock(return_value=None)
    guild.fetch_member = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404), "Unknown Member"))
    return guild


def _make_mention_context(
    *,
    actor: MagicMock | None = None,
    members: list[MagicMock] | None = None,
    message_mentions: list[MagicMock] | None = None,
    message_id: int = MENTION_MSG_ID,
    in_dm: bool = False,
) -> tuple[FameCog, MagicMock]:
    bot = MagicMock(spec=commands.Bot)
    bot.db = MagicMock()
    bot.intents = discord.Intents.default()
    bot.user = MagicMock(display_name="grouchibot")
    bot.get_user = MagicMock(return_value=None)
    bot.fetch_user = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404), "Not found"))

    cog = FameCog(bot)
    resolved_actor = actor if actor is not None else _make_mention_member(MENTION_ACTOR_ID, display_name="Alice")
    guild = None if in_dm else _make_mention_guild(members=members or [resolved_actor])

    reply_msg = MagicMock(spec=discord.Message)
    reply_msg.id = 999000000000000001
    reply_msg.edit = AsyncMock()

    ctx = MagicMock(spec=commands.Context)
    ctx.bot = bot
    ctx.guild = guild
    ctx.author = resolved_actor
    ctx.channel = MagicMock(spec=discord.TextChannel, id=444)
    ctx.message = MagicMock(spec=discord.Message)
    ctx.message.id = message_id
    ctx.message.mentions = message_mentions or []
    ctx.message.role_mentions = []
    ctx.message.channel_mentions = []
    ctx.reply = AsyncMock(return_value=reply_msg)
    return cog, ctx


@pytest.mark.parametrize(
    ("command_attr", "expected_title", "expected_doc"),
    [
        ("fame_group", "fame", FAME_COMMAND_DOCS),
        ("defame_group", "defame", DEFAME_COMMAND_DOCS),
    ],
)
@pytest.mark.parametrize("raw_args", [None, "   \n\t "])
async def test_fame_and_defame_bare_commands_reply_with_usage_embed(
    command_attr: str,
    expected_title: str,
    expected_doc,
    raw_args: str | None,
):
    cog, ctx = _make_mention_context()
    config = ServerConfig(server_id="111", embed_color=EmbedColor.GOLD)
    command = getattr(cog, command_attr)

    with (
        patch("services.fame.mentions.has_mention_command_executed", new=AsyncMock(return_value=False)),
        patch("services.common.get_server_config", new=AsyncMock(return_value=config)),
        patch("services.fame.mentions.modify_users_fame", new=AsyncMock()) as mock_modify,
    ):
        await command.callback(cog, ctx, args=raw_args)

    mock_modify.assert_not_awaited()
    ctx.reply.assert_awaited_once()
    reply_kwargs = ctx.reply.await_args.kwargs
    assert reply_kwargs["mention_author"] is False
    assert reply_kwargs["allowed_mentions"].to_dict() == discord.AllowedMentions.none().to_dict()
    embed = reply_kwargs["embed"]
    assert embed.title == expected_title
    assert embed.description == expected_doc.summary
    assert embed.color.value == EmbedColor.GOLD.hex_value
    assert embed.fields[0].name == f"@grouchibot {expected_title}"
    assert embed.fields[1].name == f"@grouchibot {expected_title} @user... [message]"


async def test_fame_and_defame_mention_commands_reject_dm():
    cog, ctx = _make_mention_context(in_dm=True)

    with patch("services.fame.mentions.modify_users_fame", new=AsyncMock()) as mock_modify:
        for command, args in (
            (cog.fame_group, None),
            (cog.fame_group, f"<@{MENTION_TARGET_1_ID}>"),
            (cog.defame_group, None),
            (cog.defame_group, f"<@{MENTION_TARGET_1_ID}>"),
        ):
            ctx.reply.reset_mock()
            await command.callback(cog, ctx, args=args)
            assert ctx.reply.await_args.args[0] == GUILD_ONLY_ERROR
            assert ctx.reply.await_args.kwargs["mention_author"] is False
            assert ctx.reply.await_args.kwargs["allowed_mentions"].to_dict() == discord.AllowedMentions.none().to_dict()

    mock_modify.assert_not_awaited()


@pytest.mark.parametrize(
    ("command_attr", "expected_amount", "expected_verb", "expected_source", "is_raise"),
    [
        ("fame_group", 1, "raised", FameSource.FAME_MENTION_COMMAND, True),
        ("defame_group", -1, "dropped", FameSource.DEFAME_MENTION_COMMAND, False),
    ],
)
async def test_fame_and_defame_mention_single_user_with_message(
    command_attr: str,
    expected_amount: int,
    expected_verb: str,
    expected_source: FameSource,
    is_raise: bool,
):
    actor = _make_mention_member(MENTION_ACTOR_ID, display_name="Alice")
    bob = _make_mention_member(MENTION_TARGET_1_ID, display_name="Bob")
    cog, ctx = _make_mention_context(actor=actor, message_mentions=[bob])
    config = ServerConfig(server_id="111", embed_color=EmbedColor.BLURPLE)
    fake_card = _make_fame_card(
        server_id="111",
        actor_id=str(MENTION_ACTOR_ID),
        target_ids=[str(MENTION_TARGET_1_ID)],
    )
    command = getattr(cog, command_attr)

    with (
        patch("services.fame.mentions.has_mention_command_executed", new=AsyncMock(return_value=False)),
        patch("services.common.get_server_config", new=AsyncMock(return_value=config)),
        patch(
            "services.fame.mentions.modify_users_fame",
            new=AsyncMock(return_value={str(MENTION_TARGET_1_ID): 5}),
        ) as mock_modify,
        patch(
            "services.fame.common.create_fame_card_record",
            new=AsyncMock(return_value=fake_card),
        ) as mock_create_card,
        patch("services.fame.mentions.build_group_avatar_file", new=AsyncMock()) as mock_build_avatars,
    ):
        await command.callback(cog, ctx, args=f"<@{MENTION_TARGET_1_ID}> great carry!")

    mock_modify.assert_awaited_once_with(
        db=cog.bot.db,
        server_id="111",
        giver_id=str(MENTION_ACTOR_ID),
        receiver_ids=[str(MENTION_TARGET_1_ID)],
        amount=expected_amount,
        source=expected_source,
        source_id=str(MENTION_MSG_ID),
    )
    mock_build_avatars.assert_not_awaited()

    reply_kwargs = ctx.reply.await_args.kwargs
    assert reply_kwargs["mention_author"] is False
    assert reply_kwargs["allowed_mentions"].to_dict() == discord.AllowedMentions.none().to_dict()
    assert "file" not in reply_kwargs

    view = reply_kwargs["view"]
    assert isinstance(view, FameActionView)
    assert view.container.accent_colour == EmbedColor.BLURPLE.hex_value
    assert (
        view.text_display.content
        == f"<@{MENTION_ACTOR_ID}> has {expected_verb} <@{MENTION_TARGET_1_ID}>'s level of fame!"
    )
    assert view.message_display is not None
    assert view.message_display.content == '### "great carry!"'
    assert view.header_section is not None
    assert view.thumbnail is not None
    assert view.thumbnail.media.url == bob.display_avatar.url
    assert view.media_gallery is None

    if is_raise:
        mock_create_card.assert_awaited_once_with(
            db=cog.bot.db,
            server_id="111",
            actor_id=str(MENTION_ACTOR_ID),
            target_ids=[str(MENTION_TARGET_1_ID)],
            action="raise",
        )
        assert isinstance(view.action_button, GiveFameButton)
        assert view.action_button.custom_id == f"fame:{TEST_CARD_ID}"
        assert view.prompt_display is not None
        assert view.prompt_display.content == "-# Join in:"
    else:
        mock_create_card.assert_not_awaited()
        assert view.action_button is None
        assert view.prompt_display is None


async def test_fame_and_defame_mention_multi_user_with_group_avatars_and_50_targets():
    actor = _make_mention_member(MENTION_ACTOR_ID, display_name="Alice")
    bob = _make_mention_member(MENTION_TARGET_1_ID, display_name="Bob")
    carol = _make_mention_member(MENTION_TARGET_2_ID, display_name="Carol")
    dave = _make_mention_member(MENTION_TARGET_3_ID, display_name="Dave")
    cog, ctx = _make_mention_context(actor=actor, message_mentions=[bob, carol, dave])

    config = ServerConfig(server_id="111", embed_color=EmbedColor.GREEN)
    fake_card = _make_fame_card(
        server_id="111",
        actor_id=str(MENTION_ACTOR_ID),
        target_ids=[str(MENTION_TARGET_1_ID), str(MENTION_TARGET_2_ID), str(MENTION_TARGET_3_ID)],
    )
    avatar_file = discord.File(io.BytesIO(b"png"), filename="fame_avatars.png")

    with (
        patch("services.fame.mentions.has_mention_command_executed", new=AsyncMock(return_value=False)),
        patch("services.common.get_server_config", new=AsyncMock(return_value=config)),
        patch(
            "services.fame.mentions.modify_users_fame",
            new=AsyncMock(return_value={}),
        ) as mock_modify,
        patch(
            "services.fame.common.create_fame_card_record",
            new=AsyncMock(return_value=fake_card),
        ) as mock_create_card,
        patch(
            "services.fame.mentions.build_group_avatar_file",
            new=AsyncMock(return_value=avatar_file),
        ) as mock_build_avatars,
    ):
        await cog.fame_group.callback(
            cog,
            ctx,
            args=(
                f"<@{MENTION_TARGET_1_ID}>, <@{MENTION_TARGET_2_ID}>, "
                f"<@{MENTION_TARGET_1_ID}>, <@{MENTION_TARGET_3_ID}> helping learn a boss"
            ),
        )

    mock_modify.assert_awaited_once_with(
        db=cog.bot.db,
        server_id="111",
        giver_id=str(MENTION_ACTOR_ID),
        receiver_ids=[str(MENTION_TARGET_1_ID), str(MENTION_TARGET_2_ID), str(MENTION_TARGET_3_ID)],
        amount=1,
        source=FameSource.FAME_MENTION_COMMAND,
        source_id=str(MENTION_MSG_ID),
    )
    mock_create_card.assert_awaited_once_with(
        db=cog.bot.db,
        server_id="111",
        actor_id=str(MENTION_ACTOR_ID),
        target_ids=[str(MENTION_TARGET_1_ID), str(MENTION_TARGET_2_ID), str(MENTION_TARGET_3_ID)],
        action="raise",
    )
    mock_build_avatars.assert_awaited_once_with(members=(bob, carol, dave))

    reply_kwargs = ctx.reply.await_args.kwargs
    assert reply_kwargs["file"] is avatar_file
    assert reply_kwargs["mention_author"] is False
    assert reply_kwargs["allowed_mentions"].to_dict() == discord.AllowedMentions.none().to_dict()

    view = reply_kwargs["view"]
    assert isinstance(view, FameActionView)
    assert view.header_section is None
    assert view.thumbnail is None
    assert isinstance(view.media_gallery, discord.ui.MediaGallery)
    assert view.media_gallery.items[0].media.url == "attachment://fame_avatars.png"
    assert view.text_display.content == (
        f"<@{MENTION_ACTOR_ID}> has raised "
        f"<@{MENTION_TARGET_1_ID}>, <@{MENTION_TARGET_2_ID}>, and <@{MENTION_TARGET_3_ID}>'s level of fame!"
    )
    assert view.message_display is not None
    assert view.message_display.content == '### "helping learn a boss"'
    assert isinstance(view.action_button, GiveFameButton)

    # Multi-user defame attaches group avatars without creating a FameCard or Give fame button
    ctx.reply.reset_mock()
    defame_avatar_file = discord.File(io.BytesIO(b"png2"), filename="fame_avatars.png")
    with (
        patch("services.fame.mentions.has_mention_command_executed", new=AsyncMock(return_value=False)),
        patch("services.common.get_server_config", new=AsyncMock(return_value=config)),
        patch(
            "services.fame.mentions.modify_users_fame",
            new=AsyncMock(return_value={}),
        ) as mock_defame_modify,
        patch("services.fame.common.create_fame_card_record", new=AsyncMock()) as mock_defame_card,
        patch(
            "services.fame.mentions.build_group_avatar_file", new=AsyncMock(return_value=defame_avatar_file)
        ) as mock_defame_avatars,
    ):
        await cog.defame_group.callback(
            cog,
            ctx,
            args=f"<@{MENTION_TARGET_1_ID}> <@{MENTION_TARGET_2_ID}> ninja loot",
        )

    mock_defame_modify.assert_awaited_once_with(
        db=cog.bot.db,
        server_id="111",
        giver_id=str(MENTION_ACTOR_ID),
        receiver_ids=[str(MENTION_TARGET_1_ID), str(MENTION_TARGET_2_ID)],
        amount=-1,
        source=FameSource.DEFAME_MENTION_COMMAND,
        source_id=str(MENTION_MSG_ID),
    )
    mock_defame_card.assert_not_awaited()
    mock_defame_avatars.assert_awaited_once_with(members=(bob, carol))
    defame_view = ctx.reply.await_args.kwargs["view"]
    assert defame_view.action_button is None
    assert defame_view.prompt_display is None
    assert defame_view.media_gallery is not None

    # 50 targets end-to-end
    base_id = 700000000000000000
    raid_50 = [_make_mention_member(base_id + idx, display_name=f"Raider{idx}") for idx in range(50)]
    cog_50, ctx_50 = _make_mention_context(actor=actor, message_mentions=raid_50)
    raid_mentions = " ".join(f"<@{m.id}>" for m in raid_50)
    raid_avatar_file = discord.File(io.BytesIO(b"png50"), filename="fame_avatars.png")
    with (
        patch("services.fame.mentions.has_mention_command_executed", new=AsyncMock(return_value=False)),
        patch("services.common.get_server_config", new=AsyncMock(return_value=config)),
        patch(
            "services.fame.mentions.modify_users_fame",
            new=AsyncMock(return_value={}),
        ) as mock_modify_50,
        patch("services.fame.common.create_fame_card_record", new=AsyncMock(return_value=fake_card)) as mock_card_50,
        patch("services.fame.mentions.build_group_avatar_file", new=AsyncMock(return_value=raid_avatar_file)),
    ):
        await cog_50.fame_group.callback(cog_50, ctx_50, args=f"{raid_mentions} full alliance!")

    assert len(mock_modify_50.await_args.kwargs["receiver_ids"]) == 50
    assert len(mock_card_50.await_args.kwargs["target_ids"]) == 50


async def test_fame_mention_party_self_inclusion_duo_and_trio_end_to_end():
    alice = _make_mention_member(MENTION_ACTOR_ID, display_name="Alice")
    bob = _make_mention_member(MENTION_TARGET_1_ID, display_name="Bob")
    carol = _make_mention_member(MENTION_TARGET_2_ID, display_name="Carol")
    cog, ctx = _make_mention_context(actor=alice, message_mentions=[alice, bob, carol])
    config = ServerConfig(server_id="111")

    # 2-person duo: @Alice runs `@bot fame @Alice @Bob`
    duo_card = _make_fame_card(
        server_id="111",
        actor_id=str(MENTION_ACTOR_ID),
        target_ids=[str(MENTION_ACTOR_ID), str(MENTION_TARGET_1_ID)],
    )
    duo_avatar_file = discord.File(io.BytesIO(b"duo"), filename="fame_avatars.png")
    with (
        patch("services.fame.mentions.has_mention_command_executed", new=AsyncMock(return_value=False)),
        patch("services.common.get_server_config", new=AsyncMock(return_value=config)),
        patch(
            "services.fame.mentions.modify_users_fame",
            new=AsyncMock(return_value={str(MENTION_TARGET_1_ID): 2}),
        ) as mock_modify,
        patch("services.fame.common.create_fame_card_record", new=AsyncMock(return_value=duo_card)) as mock_create_card,
        patch(
            "services.fame.mentions.build_group_avatar_file",
            new=AsyncMock(return_value=duo_avatar_file),
        ) as mock_build_avatars,
    ):
        await cog.fame_group.callback(cog, ctx, args=f"<@{MENTION_ACTOR_ID}> <@{MENTION_TARGET_1_ID}> duo clear")

    mock_modify.assert_awaited_once_with(
        db=cog.bot.db,
        server_id="111",
        giver_id=str(MENTION_ACTOR_ID),
        receiver_ids=[str(MENTION_TARGET_1_ID)],
        amount=1,
        source=FameSource.FAME_MENTION_COMMAND,
        source_id=str(MENTION_MSG_ID),
    )
    mock_create_card.assert_awaited_once_with(
        db=cog.bot.db,
        server_id="111",
        actor_id=str(MENTION_ACTOR_ID),
        target_ids=[str(MENTION_ACTOR_ID), str(MENTION_TARGET_1_ID)],
        action="raise",
    )
    mock_build_avatars.assert_awaited_once_with(members=(alice, bob))

    duo_view = ctx.reply.await_args.kwargs["view"]
    assert duo_view.include_actor is True
    assert duo_view.header_section is None
    assert duo_view.thumbnail is None
    assert duo_view.media_gallery is not None
    assert (
        duo_view.text_display.content == f"<@{MENTION_ACTOR_ID}> has raised <@{MENTION_TARGET_1_ID}>'s level of fame!"
    )
    assert duo_view.prompt_display is not None
    assert duo_view.prompt_display.content == f"-# Join in (includes <@{MENTION_ACTOR_ID}>):"

    # Bob clicks Give fame on the duo card -> skips Bob, fames Alice!
    now = datetime.now(UTC)
    btn_interaction = MagicMock(spec=discord.Interaction)
    btn_interaction.guild = ctx.guild
    btn_interaction.user = bob
    btn_interaction.message = MagicMock(id=discord.utils.time_snowflake(now), created_at=now)
    btn_interaction.response = MagicMock()
    btn_interaction.response.defer = AsyncMock()
    btn_interaction.response.send_message = AsyncMock()
    btn_interaction.followup = MagicMock()
    btn_interaction.followup.send = AsyncMock()

    with (
        patch("services.fame.actions.get_fame_card_record", new=AsyncMock(return_value=duo_card)),
        patch(
            "services.fame.actions.modify_users_fame",
            new=AsyncMock(return_value={str(MENTION_ACTOR_ID): 3}),
        ) as mock_btn_modify,
    ):
        await duo_view.action_button.callback(btn_interaction)

    mock_btn_modify.assert_awaited_once_with(
        db=cog.bot.db,
        server_id="111",
        giver_id=str(MENTION_TARGET_1_ID),
        receiver_ids=[str(MENTION_ACTOR_ID)],
        amount=1,
        source=FameSource.GIVE_FAME_BUTTON,
        source_id=str(btn_interaction.message.id),
    )
    btn_interaction.followup.send.assert_awaited_once_with(
        f"You have raised <@{MENTION_ACTOR_ID}>'s level of fame.",
        ephemeral=True,
    )

    # Alice (original actor) clicks Give fame -> rejected cleanly
    btn_interaction.user = alice
    with (
        patch("services.fame.actions.get_fame_card_record", new=AsyncMock(return_value=duo_card)),
        patch("services.fame.actions.modify_users_fame", new=AsyncMock()) as mock_actor_modify,
    ):
        await duo_view.action_button.callback(btn_interaction)
    mock_actor_modify.assert_not_awaited()
    btn_interaction.response.send_message.assert_awaited_once_with(
        "You already gave fame when running this command!",
        ephemeral=True,
    )

    # 3-person party: @Alice runs `@bot fame @Bob @Alice @Carol`
    ctx.reply.reset_mock()
    trio_card = _make_fame_card(
        server_id="111",
        actor_id=str(MENTION_ACTOR_ID),
        target_ids=[str(MENTION_TARGET_1_ID), str(MENTION_ACTOR_ID), str(MENTION_TARGET_2_ID)],
    )
    with (
        patch("services.fame.mentions.has_mention_command_executed", new=AsyncMock(return_value=False)),
        patch("services.common.get_server_config", new=AsyncMock(return_value=config)),
        patch(
            "services.fame.mentions.modify_users_fame",
            new=AsyncMock(return_value={}),
        ) as mock_trio_modify,
        patch("services.fame.common.create_fame_card_record", new=AsyncMock(return_value=trio_card)) as mock_trio_card,
        patch(
            "services.fame.mentions.build_group_avatar_file",
            new=AsyncMock(return_value=duo_avatar_file),
        ) as mock_trio_avatars,
    ):
        await cog.fame_group.callback(
            cog,
            ctx,
            args=f"<@{MENTION_TARGET_1_ID}> <@{MENTION_ACTOR_ID}> <@{MENTION_TARGET_2_ID}> trio!",
        )

    mock_trio_modify.assert_awaited_once_with(
        db=cog.bot.db,
        server_id="111",
        giver_id=str(MENTION_ACTOR_ID),
        receiver_ids=[str(MENTION_TARGET_1_ID), str(MENTION_TARGET_2_ID)],
        amount=1,
        source=FameSource.FAME_MENTION_COMMAND,
        source_id=str(MENTION_MSG_ID),
    )
    mock_trio_card.assert_awaited_once_with(
        db=cog.bot.db,
        server_id="111",
        actor_id=str(MENTION_ACTOR_ID),
        target_ids=[str(MENTION_TARGET_1_ID), str(MENTION_ACTOR_ID), str(MENTION_TARGET_2_ID)],
        action="raise",
    )
    mock_trio_avatars.assert_awaited_once_with(members=(bob, alice, carol))


@pytest.mark.parametrize(
    "avatar_patch",
    [
        AsyncMock(return_value=None),
        AsyncMock(side_effect=RuntimeError("CDN failure")),
    ],
)
async def test_fame_mention_graceful_fallback_on_avatar_and_card_failures(avatar_patch: AsyncMock):
    actor = _make_mention_member(MENTION_ACTOR_ID, display_name="Alice")
    bob = _make_mention_member(MENTION_TARGET_1_ID, display_name="Bob")
    carol = _make_mention_member(MENTION_TARGET_2_ID, display_name="Carol")
    cog, ctx = _make_mention_context(actor=actor, message_mentions=[bob, carol])

    with (
        patch("services.fame.mentions.has_mention_command_executed", new=AsyncMock(return_value=False)),
        patch("services.common.get_server_config", new=AsyncMock(side_effect=RuntimeError("config down"))),
        patch(
            "services.fame.mentions.modify_users_fame",
            new=AsyncMock(return_value={}),
        ),
        patch(
            "services.fame.common.create_fame_card_record",
            new=AsyncMock(side_effect=RuntimeError("card insert failed")),
        ),
        patch("services.fame.mentions.build_group_avatar_file", new=avatar_patch),
    ):
        await cog.fame_group.callback(cog, ctx, args=f"<@{MENTION_TARGET_1_ID}> <@{MENTION_TARGET_2_ID}> gg")

    reply_kwargs = ctx.reply.await_args.kwargs
    assert "file" not in reply_kwargs
    view = reply_kwargs["view"]
    assert isinstance(view, FameActionView)
    assert view.container.accent_colour == DEFAULT_EMBED_COLOR.hex_value
    assert view.media_gallery is None
    assert view.action_button is None
    assert view.prompt_display is None
    assert view.text_display.content == (
        f"<@{MENTION_ACTOR_ID}> has raised <@{MENTION_TARGET_1_ID}> and <@{MENTION_TARGET_2_ID}>'s level of fame!"
    )


async def test_fame_mention_validation_and_non_duplicate_failure_replies():
    actor = _make_mention_member(MENTION_ACTOR_ID, display_name="Alice")
    bot_member = _make_mention_member(MENTION_BOT_TARGET_ID, display_name="OtherBot", bot=True)
    cog, ctx = _make_mention_context(actor=actor, message_mentions=[bot_member])

    with (
        patch("services.fame.mentions.has_mention_command_executed", new=AsyncMock(return_value=False)),
        patch("services.fame.mentions.modify_users_fame", new=AsyncMock()) as mock_modify,
        patch("services.fame.common.create_fame_card_record", new=AsyncMock()) as mock_card,
        patch("services.fame.mentions.build_group_avatar_file", new=AsyncMock()) as mock_avatars,
    ):
        for command, bad_args, expected_fragment in (
            (cog.fame_group, "Bob", "Please mention at least one user"),
            (cog.fame_group, f"<@{MENTION_ACTOR_ID}>", "You cannot raise your own fame!"),
            (cog.defame_group, f"<@{MENTION_ACTOR_ID}> <@{MENTION_BOT_TARGET_ID}>", "You cannot drop your own fame!"),
            (cog.fame_group, f"<@{MENTION_BOT_TARGET_ID}>", "You cannot raise fame for a bot!"),
            (cog.fame_group, "@everyone", "`@everyone` or `@here`"),
        ):
            ctx.reply.reset_mock()
            await command.callback(cog, ctx, args=bad_args)
            assert expected_fragment in ctx.reply.await_args.args[0]
            assert ctx.reply.await_args.kwargs["mention_author"] is False
            assert ctx.reply.await_args.kwargs["allowed_mentions"].to_dict() == discord.AllowedMentions.none().to_dict()

    mock_modify.assert_not_awaited()
    mock_card.assert_not_awaited()
    mock_avatars.assert_not_awaited()

    # Non-duplicate FameError replies cleanly without creating card
    bob = _make_mention_member(MENTION_TARGET_1_ID, display_name="Bob")
    cog2, ctx2 = _make_mention_context(actor=actor, message_mentions=[bob])
    with (
        patch("services.fame.mentions.has_mention_command_executed", new=AsyncMock(return_value=False)),
        patch(
            "services.fame.mentions.modify_users_fame",
            new=AsyncMock(side_effect=SelfFameError(action="raise")),
        ),
        patch("services.fame.common.create_fame_card_record", new=AsyncMock()) as mock_card2,
    ):
        await cog2.fame_group.callback(cog2, ctx2, args=f"<@{MENTION_TARGET_1_ID}>")
    assert ctx2.reply.await_args.args[0] == "You cannot raise your own fame!"
    mock_card2.assert_not_awaited()

    # Unexpected non-DB runtime error replies GENERIC_ERROR cleanly
    ctx2.reply.reset_mock()
    with (
        patch("services.fame.mentions.has_mention_command_executed", new=AsyncMock(return_value=False)),
        patch("services.fame.mentions.modify_users_fame", new=AsyncMock(side_effect=RuntimeError("unexpected"))),
    ):
        await cog2.fame_group.callback(cog2, ctx2, args=f"<@{MENTION_TARGET_1_ID}>")
    assert ctx2.reply.await_args.args[0] == GENERIC_ERROR


async def test_fame_mention_grouchibot_edit_idempotency_failed_retry_timeout_and_db_error():
    bot = GrouchiBot(connect_db=False)
    bot.db = MagicMock()
    bot.loop = asyncio.get_running_loop()
    await bot.add_cog(FameCog(bot))

    fake_bot_user = MagicMock(id=777777777777777777, display_name="grouchibot")
    bot._connection.user = fake_bot_user

    alice = _make_mention_member(MENTION_ACTOR_ID, display_name="Alice")
    bob = _make_mention_member(MENTION_TARGET_1_ID, display_name="Bob")
    carol = _make_mention_member(MENTION_TARGET_2_ID, display_name="Carol")
    guild = _make_mention_guild(members=[alice, bob, carol])
    config = ServerConfig(server_id="111")
    fake_card = _make_fame_card(
        server_id="111",
        actor_id=str(MENTION_ACTOR_ID),
        target_ids=[str(MENTION_TARGET_1_ID)],
    )

    def make_msg(
        content: str, *, message_id: int = MENTION_MSG_ID, mentions: list[MagicMock] | None = None
    ) -> MagicMock:
        msg = MagicMock(spec=discord.Message)
        msg.id = message_id
        msg.content = content
        msg.author = alice
        msg.guild = guild
        msg.channel = MagicMock(spec=discord.TextChannel, id=444)
        msg.attachments = []
        msg.mentions = mentions or []
        msg.role_mentions = []
        msg.channel_mentions = []
        msg.created_at = datetime.now(UTC)
        msg._state = bot._connection
        return msg

    # 1. Once a mention message succeeds, all subsequent edits (quote, fame<->defame, target swaps, bare) are ignored
    executed_messages: set[tuple[str, str]] = set()

    async def fake_has_executed(*, db, server_id: str, message_id: str) -> bool:
        return (str(server_id), str(message_id)) in executed_messages

    async def fake_modify_success(*, server_id: str, source_id: str, **kwargs):
        executed_messages.add((str(server_id), str(source_id)))
        return {str(MENTION_TARGET_1_ID): 1}

    with (
        patch("bot.fetch_active_timeout", new=AsyncMock(return_value=None)),
        patch("services.fame.mentions.has_mention_command_executed", new=AsyncMock(side_effect=fake_has_executed)),
        patch("services.common.get_server_config", new=AsyncMock(return_value=config)),
        patch(
            "services.fame.mentions.modify_users_fame",
            new=AsyncMock(side_effect=fake_modify_success),
        ) as mock_modify,
        patch("services.fame.common.create_fame_card_record", new=AsyncMock(return_value=fake_card)) as mock_card,
        patch.object(commands.Context, "reply", new=AsyncMock()) as mock_reply,
    ):
        initial_msg = make_msg(f"<@{fake_bot_user.id}> fame <@{MENTION_TARGET_1_ID}> great carry", mentions=[bob])
        await bot.process_commands(initial_msg)
        await asyncio.sleep(0)
        mock_reply.assert_awaited_once()
        mock_card.assert_awaited_once()
        mock_modify.assert_awaited_once()

        for edited_msg in (
            make_msg(f"<@{fake_bot_user.id}> fame <@{MENTION_TARGET_1_ID}> great carry!", mentions=[bob]),
            make_msg(f"<@{fake_bot_user.id}> defame <@{MENTION_TARGET_1_ID}> great carry!", mentions=[bob]),
            make_msg(f"<@{fake_bot_user.id}> fame <@{MENTION_TARGET_2_ID}> great carry!", mentions=[carol]),
            make_msg(
                f"<@{fake_bot_user.id}> fame <@{MENTION_TARGET_1_ID}> <@{MENTION_TARGET_2_ID}>",
                mentions=[bob, carol],
            ),
            make_msg(f"<@{fake_bot_user.id}> fame", mentions=[]),
            make_msg(f"<@{fake_bot_user.id}> fame Bob", mentions=[]),
        ):
            await bot.on_message_edit(initial_msg, edited_msg)
            await asyncio.sleep(0)

        assert mock_modify.await_count == 1
        assert mock_reply.await_count == 1
        assert mock_card.await_count == 1

    # 1b. DuplicateFameActionError (e.g. defame after fame when lookup misses) is also silently ignored
    with (
        patch("bot.fetch_active_timeout", new=AsyncMock(return_value=None)),
        patch("services.fame.mentions.has_mention_command_executed", new=AsyncMock(return_value=False)),
        patch(
            "services.fame.mentions.modify_users_fame",
            new=AsyncMock(
                side_effect=DuplicateFameActionError(
                    source=FameSource.DEFAME_MENTION_COMMAND,
                    target_ids=[str(MENTION_TARGET_1_ID)],
                )
            ),
        ) as mock_dup_modify,
        patch("services.fame.common.create_fame_card_record", new=AsyncMock()) as mock_dup_card,
        patch.object(commands.Context, "reply", new=AsyncMock()) as mock_dup_reply,
    ):
        dup_msg = make_msg(
            f"<@{fake_bot_user.id}> defame <@{MENTION_TARGET_1_ID}> great carry",
            message_id=MENTION_MSG_ID + 100,
            mentions=[bob],
        )
        await bot.on_message_edit(
            make_msg(
                f"<@{fake_bot_user.id}> fame <@{MENTION_TARGET_1_ID}> great carry",
                message_id=MENTION_MSG_ID + 100,
                mentions=[bob],
            ),
            dup_msg,
        )
        await asyncio.sleep(0)
    mock_dup_modify.assert_awaited_once()
    mock_dup_card.assert_not_awaited()
    mock_dup_reply.assert_not_awaited()

    # 1c. Concurrent initial message + edit serialize cleanly via per-message lock
    race_executed: set[tuple[str, str]] = set()
    modify_started = asyncio.Event()
    release_modify = asyncio.Event()

    async def fake_race_has_executed(*, db, server_id: str, message_id: str) -> bool:
        return (str(server_id), str(message_id)) in race_executed

    async def slow_race_modify(*, server_id: str, source_id: str, **kwargs):
        modify_started.set()
        await release_modify.wait()
        race_executed.add((str(server_id), str(source_id)))
        return {str(MENTION_TARGET_1_ID): 1}

    race_init_msg = make_msg(
        f"<@{fake_bot_user.id}> fame <@{MENTION_TARGET_1_ID}> initial",
        message_id=MENTION_MSG_ID + 101,
        mentions=[bob],
    )
    race_edit_msg = make_msg(
        f"<@{fake_bot_user.id}> defame <@{MENTION_TARGET_2_ID}> flipped",
        message_id=MENTION_MSG_ID + 101,
        mentions=[carol],
    )
    with (
        patch("bot.fetch_active_timeout", new=AsyncMock(return_value=None)),
        patch("services.fame.mentions.has_mention_command_executed", new=AsyncMock(side_effect=fake_race_has_executed)),
        patch("services.common.get_server_config", new=AsyncMock(return_value=config)),
        patch(
            "services.fame.mentions.modify_users_fame",
            new=AsyncMock(side_effect=slow_race_modify),
        ) as mock_race_modify,
        patch("services.fame.common.create_fame_card_record", new=AsyncMock(return_value=fake_card)) as mock_race_card,
        patch.object(commands.Context, "reply", new=AsyncMock()) as mock_race_reply,
    ):
        task_init = asyncio.create_task(bot.process_commands(race_init_msg))
        await modify_started.wait()
        task_edit = asyncio.create_task(bot.on_message_edit(race_init_msg, race_edit_msg))
        await asyncio.sleep(0)
        release_modify.set()
        await asyncio.gather(task_init, task_edit)
        await asyncio.sleep(0)

    mock_race_modify.assert_awaited_once()
    mock_race_card.assert_awaited_once()
    mock_race_reply.assert_awaited_once()

    # 2. Failed initial validation (no DB write) followed by valid edit succeeds on retry
    with (
        patch("bot.fetch_active_timeout", new=AsyncMock(return_value=None)),
        patch("services.fame.mentions.has_mention_command_executed", new=AsyncMock(return_value=False)),
        patch("services.common.get_server_config", new=AsyncMock(return_value=config)),
        patch(
            "services.fame.mentions.modify_users_fame",
            new=AsyncMock(return_value={str(MENTION_TARGET_1_ID): 2}),
        ) as mock_retry_modify,
        patch("services.fame.common.create_fame_card_record", new=AsyncMock(return_value=fake_card)) as mock_retry_card,
        patch.object(commands.Context, "reply", new=AsyncMock()) as mock_reply,
    ):
        bad_msg = make_msg(f"<@{fake_bot_user.id}> fame Bob", message_id=MENTION_MSG_ID + 1)
        await bot.process_commands(bad_msg)
        await asyncio.sleep(0)
        mock_retry_modify.assert_not_awaited()
        assert "Please mention at least one user" in mock_reply.await_args.args[0]

        fixed_msg = make_msg(
            f"<@{fake_bot_user.id}> fame <@{MENTION_TARGET_1_ID}>",
            message_id=MENTION_MSG_ID + 1,
            mentions=[bob],
        )
        await bot.on_message_edit(bad_msg, fixed_msg)
        await asyncio.sleep(0)
        mock_retry_modify.assert_awaited_once()
        mock_retry_card.assert_awaited_once()
        assert mock_reply.await_count == 2
        assert isinstance(mock_reply.await_args.kwargs["view"], FameActionView)

    # 3. Timed-out user is blocked by GrouchiBot global timeout check
    expires_at = datetime(2026, 12, 5, 12, 0, 0, tzinfo=UTC)
    active_timeout = UserTimeout(
        server_id="111",
        user_id=str(MENTION_ACTOR_ID),
        moderator_id="999",
        expires_at=expires_at,
    )
    with (
        patch("bot.fetch_active_timeout", new=AsyncMock(return_value=active_timeout)),
        patch("services.fame.mentions.has_mention_command_executed", new=AsyncMock(return_value=False)),
        patch("services.fame.mentions.modify_users_fame", new=AsyncMock()) as mock_timeout_modify,
        patch.object(commands.Context, "reply", new=AsyncMock()) as mock_reply,
    ):
        for content in (
            f"<@{fake_bot_user.id}> fame",
            f"<@{fake_bot_user.id}> fame <@{MENTION_TARGET_1_ID}>",
            f"<@{fake_bot_user.id}> defame <@{MENTION_TARGET_1_ID}>",
        ):
            mock_reply.reset_mock()
            await bot.process_commands(make_msg(content, message_id=MENTION_MSG_ID + 2, mentions=[bob]))
            await asyncio.sleep(0)
            assert mock_reply.await_args.args[0] == format_timeout_notice(expires_at=expires_at)
            assert mock_reply.await_args.kwargs["delete_after"] == 10.0
    mock_timeout_modify.assert_not_awaited()

    # 4. Database error propagates to GrouchiBot.on_command_error and replies GENERIC_ERROR
    with (
        patch("bot.fetch_active_timeout", new=AsyncMock(return_value=None)),
        patch("services.fame.mentions.has_mention_command_executed", new=AsyncMock(return_value=False)),
        patch(
            "services.fame.mentions.modify_users_fame",
            new=AsyncMock(side_effect=ServerSelectionTimeoutError("db down")),
        ),
        patch.object(commands.Context, "reply", new=AsyncMock()) as mock_reply,
    ):
        await bot.process_commands(
            make_msg(
                f"<@{fake_bot_user.id}> fame <@{MENTION_TARGET_1_ID}>",
                message_id=MENTION_MSG_ID + 3,
                mentions=[bob],
            )
        )
        await asyncio.sleep(0)
        assert mock_reply.await_args.args[0] == GENERIC_ERROR
        assert mock_reply.await_args.kwargs["mention_author"] is False


async def test_fame_cog_group_cog_registers_both_slash_and_mention_subcommands():
    bot = GrouchiBot(connect_db=False)
    bot.db = MagicMock()
    bot.loop = asyncio.get_running_loop()
    cog = FameCog(bot)
    await bot.add_cog(cog)
    bot._connection.user = MagicMock(id=777777777777777777, display_name="grouchibot")

    # Existing slash command group and all 5 subcommands coexist cleanly with prefix groups
    slash_fame = bot.tree.get_command("fame")
    assert slash_fame is not None
    assert {cmd.name for cmd in slash_fame.commands} == {"raise", "drop", "set", "check", "board"}

    prefix_fame = bot.get_command("fame")
    prefix_defame = bot.get_command("defame")
    assert isinstance(prefix_fame, commands.Group)
    assert isinstance(prefix_defame, commands.Group)

    # Attaching future `fame set` subcommand routes cleanly alongside `fame check` without breaking `fame @user`
    subcommand_calls: list[str] = []

    @prefix_fame.command(name="set")
    async def _future_set(context: commands.Context, *, args: str | None = None) -> None:
        subcommand_calls.append(f"set:{args}")

    check_cmd = prefix_fame.get_command("check")
    assert check_cmd is not None

    alice = _make_mention_member(MENTION_ACTOR_ID, display_name="Alice")
    bob = _make_mention_member(MENTION_TARGET_1_ID, display_name="Bob")
    guild = _make_mention_guild(members=[alice, bob])

    def make_msg(content: str) -> MagicMock:
        msg = MagicMock(spec=discord.Message)
        msg.id = MENTION_MSG_ID + 10
        msg.content = content
        msg.author = alice
        msg.guild = guild
        msg.channel = MagicMock(spec=discord.TextChannel, id=444)
        msg.attachments = []
        msg.mentions = [bob]
        msg.role_mentions = []
        msg.channel_mentions = []
        msg.created_at = datetime.now(UTC)
        msg._state = bot._connection
        return msg

    with (
        patch("bot.fetch_active_timeout", new=AsyncMock(return_value=None)),
        patch("services.fame.mentions.has_mention_command_executed", new=AsyncMock(return_value=False)),
        patch(
            "services.fame.common.get_user_fame_profile",
            new=AsyncMock(return_value=MagicMock(total_fame=12)),
        ) as mock_get_profile,
        patch(
            "services.common.get_server_config",
            new=AsyncMock(return_value=ServerConfig(server_id="111", embed_color=EmbedColor.GREEN)),
        ),
        patch(
            "services.fame.mentions.modify_users_fame",
            new=AsyncMock(return_value={str(MENTION_TARGET_1_ID): 1}),
        ) as mock_modify,
        patch("services.fame.common.create_fame_card_record", new=AsyncMock(return_value=_make_fame_card())),
        patch.object(commands.Context, "reply", new=AsyncMock()) as mock_reply,
    ):
        await bot.process_commands(make_msg(f"<@{bot._connection.user.id}> fame set <@{MENTION_TARGET_1_ID}> 10"))
        await bot.process_commands(make_msg(f"<@{bot._connection.user.id}> fame check <@{MENTION_TARGET_1_ID}>"))
        check_embed = mock_reply.await_args.kwargs["embed"]
        await bot.process_commands(make_msg(f"<@{bot._connection.user.id}> fame <@{MENTION_TARGET_1_ID}> gg"))
        await asyncio.sleep(0)

    assert subcommand_calls == [
        f"set:<@{MENTION_TARGET_1_ID}> 10",
    ]
    mock_get_profile.assert_awaited_once_with(
        db=bot.db,
        server_id="111",
        user_id=str(MENTION_TARGET_1_ID),
    )
    assert check_embed.title == "Bob"
    assert check_embed.fields[0].value == "`12`"
    assert check_embed.color.value == EmbedColor.GREEN.hex_value
    mock_modify.assert_awaited_once()
    assert isinstance(mock_reply.await_args.kwargs["view"], FameActionView)


async def test_fame_check_mention_command_validation_and_embed_matching_slash():
    cog, dm_ctx = _make_mention_context(in_dm=True)
    with patch("services.fame.common.get_user_fame_profile", new=AsyncMock()) as mock_dm_profile:
        await cog.check_fame_mention.callback(cog, dm_ctx, args=f"<@{MENTION_TARGET_1_ID}>")
    mock_dm_profile.assert_not_awaited()
    assert dm_ctx.reply.await_args.args[0] == GUILD_ONLY_ERROR
    assert dm_ctx.reply.await_args.kwargs["mention_author"] is False
    assert dm_ctx.reply.await_args.kwargs["allowed_mentions"].to_dict() == discord.AllowedMentions.none().to_dict()

    alice = _make_mention_member(MENTION_ACTOR_ID, display_name="Alice")
    bob = _make_mention_member(MENTION_TARGET_1_ID, display_name="Bob")
    bot_member = _make_mention_member(MENTION_BOT_TARGET_ID, display_name="HelperBot", bot=True)
    cog, ctx = _make_mention_context(actor=alice, members=[alice, bob, bot_member])

    # Missing/invalid arguments fail cleanly without querying DB
    with patch("services.fame.common.get_user_fame_profile", new=AsyncMock()) as mock_bad_profile:
        for bad_args, expected_fragment in (
            (None, "Please mention a user to check"),
            ("   ", "Please mention a user to check"),
            ("Bob", "Please mention a user to check"),
            (str(MENTION_TARGET_1_ID), "Please mention a user to check"),
            (f"<@{MENTION_TARGET_1_ID}> <@{MENTION_TARGET_2_ID}>", "Please mention only one user to check"),
            (f"<@{MENTION_TARGET_1_ID}> extra", "Usage: `fame check @user`"),
            ("@everyone", "`@everyone` or `@here`"),
            (f"<@{MENTION_BOT_TARGET_ID + 999}>", "Could not find server member"),
        ):
            ctx.reply.reset_mock()
            await cog.check_fame_mention.callback(cog, ctx, args=bad_args)
            assert expected_fragment in ctx.reply.await_args.args[0]
            assert ctx.reply.await_args.kwargs["mention_author"] is False
            assert ctx.reply.await_args.kwargs["allowed_mentions"].to_dict() == discord.AllowedMentions.none().to_dict()
    mock_bad_profile.assert_not_awaited()

    # Valid target (other member, self, and bot) returns the exact same embed layout as /fame check
    config = ServerConfig(server_id="111", embed_color=EmbedColor.PURPLE)
    for target_member, expected_fame in ((bob, 42), (alice, 7), (bot_member, 0)):
        ctx.reply.reset_mock()
        with (
            patch(
                "services.fame.common.get_user_fame_profile",
                new=AsyncMock(return_value=MagicMock(total_fame=expected_fame)),
            ) as mock_profile,
            patch("services.common.get_server_config", new=AsyncMock(return_value=config)),
        ):
            await cog.check_fame_mention.callback(cog, ctx, args=f"<@{target_member.id}>")

        mock_profile.assert_awaited_once_with(
            db=cog.bot.db,
            server_id="111",
            user_id=str(target_member.id),
        )
        reply_kwargs = ctx.reply.await_args.kwargs
        assert reply_kwargs["mention_author"] is False
        assert reply_kwargs["allowed_mentions"].to_dict() == discord.AllowedMentions.none().to_dict()
        embed = reply_kwargs["embed"]
        assert embed.title == target_member.display_name
        assert embed.url == f"https://discord.com/users/{target_member.id}"
        assert embed.color.value == EmbedColor.PURPLE.hex_value
        assert embed.fields[0].name == "Fame"
        assert embed.fields[0].value == f"`{expected_fame}`"
        assert embed.thumbnail.url == target_member.display_avatar.url

    # Non-DB runtime failure replies GENERIC_ERROR cleanly
    ctx.reply.reset_mock()
    with patch("services.fame.mentions.get_user_fame_summary", new=AsyncMock(side_effect=RuntimeError("unexpected"))):
        await cog.check_fame_mention.callback(cog, ctx, args=f"<@{bob.id}>")
    assert ctx.reply.await_args.args[0] == GENERIC_ERROR


async def test_fame_check_mention_end_to_end_case_insensitive_edit_timeout_and_db_error():
    bot = GrouchiBot(connect_db=False)
    bot.db = MagicMock()
    bot.loop = asyncio.get_running_loop()
    await bot.add_cog(FameCog(bot))

    fake_bot_user = MagicMock(id=777777777777777777, display_name="grouchibot")
    bot._connection.user = fake_bot_user

    alice = _make_mention_member(MENTION_ACTOR_ID, display_name="Alice")
    bob = _make_mention_member(MENTION_TARGET_1_ID, display_name="Bob")
    guild = _make_mention_guild(members=[alice, bob])
    config = ServerConfig(server_id="111", embed_color=EmbedColor.GOLD)

    def make_msg(content: str, *, message_id: int = MENTION_MSG_ID + 20) -> MagicMock:
        msg = MagicMock(spec=discord.Message)
        msg.id = message_id
        msg.content = content
        msg.author = alice
        msg.guild = guild
        msg.channel = MagicMock(spec=discord.TextChannel, id=444)
        msg.attachments = []
        msg.mentions = [bob]
        msg.role_mentions = []
        msg.channel_mentions = []
        msg.created_at = datetime.now(UTC)
        msg._state = bot._connection
        return msg

    # Case-insensitive subcommand routing + edit retry on failed input
    with (
        patch("bot.fetch_active_timeout", new=AsyncMock(return_value=None)),
        patch(
            "services.fame.common.get_user_fame_profile",
            new=AsyncMock(return_value=MagicMock(total_fame=99)),
        ) as mock_profile,
        patch("services.common.get_server_config", new=AsyncMock(return_value=config)),
        patch.object(commands.Context, "reply", new=AsyncMock()) as mock_reply,
    ):
        bad_msg = make_msg(f"<@{fake_bot_user.id}> fame check Bob")
        await bot.process_commands(bad_msg)
        await asyncio.sleep(0)
        assert "Please mention a user to check" in mock_reply.await_args.args[0]
        mock_profile.assert_not_awaited()

        fixed_msg = make_msg(f"<@{fake_bot_user.id}> FAME CHECK <@{MENTION_TARGET_1_ID}>")
        await bot.on_message_edit(bad_msg, fixed_msg)
        await asyncio.sleep(0)
        mock_profile.assert_awaited_once_with(
            db=bot.db,
            server_id="111",
            user_id=str(MENTION_TARGET_1_ID),
        )
        embed = mock_reply.await_args.kwargs["embed"]
        assert embed.title == "Bob"
        assert embed.fields[0].value == "`99`"
        assert embed.color.value == EmbedColor.GOLD.hex_value

    # Timed-out caller is blocked
    expires_at = datetime(2026, 12, 5, 12, 0, 0, tzinfo=UTC)
    active_timeout = UserTimeout(
        server_id="111",
        user_id=str(MENTION_ACTOR_ID),
        moderator_id="999",
        expires_at=expires_at,
    )
    with (
        patch("bot.fetch_active_timeout", new=AsyncMock(return_value=active_timeout)),
        patch("services.fame.common.get_user_fame_profile", new=AsyncMock()) as mock_timeout_profile,
        patch.object(commands.Context, "reply", new=AsyncMock()) as mock_reply,
    ):
        await bot.process_commands(make_msg(f"<@{fake_bot_user.id}> fame check <@{MENTION_TARGET_1_ID}>"))
        await asyncio.sleep(0)
        assert mock_reply.await_args.args[0] == format_timeout_notice(expires_at=expires_at)
        assert mock_reply.await_args.kwargs["delete_after"] == 10.0
    mock_timeout_profile.assert_not_awaited()

    # Database error propagates to GrouchiBot.on_command_error
    with (
        patch("bot.fetch_active_timeout", new=AsyncMock(return_value=None)),
        patch(
            "services.fame.common.get_user_fame_profile",
            new=AsyncMock(side_effect=ServerSelectionTimeoutError("db down")),
        ),
        patch.object(commands.Context, "reply", new=AsyncMock()) as mock_reply,
    ):
        await bot.process_commands(make_msg(f"<@{fake_bot_user.id}> fame check <@{MENTION_TARGET_1_ID}>"))
        await asyncio.sleep(0)
        assert mock_reply.await_args.args[0] == GENERIC_ERROR
        assert mock_reply.await_args.kwargs["mention_author"] is False


async def test_get_server_fame_total_count_normalizes_server_id():
    mock_db = MagicMock()
    mock_totals = MagicMock()
    mock_totals.count_documents = AsyncMock(return_value=42)
    _mock_fame_collections(mock_db, mock_totals=mock_totals)

    count = await get_server_fame_total_count(db=mock_db, server_id=" 111 ")

    assert count == 42
    mock_totals.count_documents.assert_awaited_once_with({"server_id": "111"})
    with pytest.raises(ValueError, match="server_id"):
        await get_server_fame_total_count(db=mock_db, server_id="   ")


async def test_get_server_fame_board_page_paginates_and_aggregates_7d_deltas():
    fixed_now = datetime(2026, 12, 2, 12, 0, 0, tzinfo=UTC)
    expected_cutoff = fixed_now - timedelta(days=7)

    # Empty server returns page 0 with 0 total_count without running find/aggregate
    empty_db = MagicMock()
    empty_totals = MagicMock()
    empty_totals.count_documents = AsyncMock(return_value=0)
    empty_totals.find = MagicMock()
    empty_tx = MagicMock()
    empty_tx.aggregate = MagicMock()
    _mock_fame_collections(empty_db, mock_tx=empty_tx, mock_totals=empty_totals)

    empty_page = await get_server_fame_board_page(db=empty_db, server_id="111", page=2, page_size=25, now=fixed_now)
    assert empty_page == FameBoardPage(entries=(), page=0, page_size=25, total_count=0, total_pages=1)
    empty_totals.find.assert_not_called()
    empty_tx.aggregate.assert_not_called()

    # Non-empty page clamps out-of-range page, skips/limits totals, and filters transactions to page user IDs
    mock_db = MagicMock()
    totals_cursor = _AsyncDocCursor(
        [
            {"user_id": "200", "total_fame": 10},
            {"user_id": "100", "total_fame": 10},
            {"user_id": "300", "total_fame": 25},
        ]
    )
    limit_cursor = MagicMock(return_value=totals_cursor)
    skip_cursor = MagicMock()
    skip_cursor.limit = MagicMock(return_value=totals_cursor)
    sort_cursor = MagicMock()
    sort_cursor.skip = MagicMock(return_value=skip_cursor)
    find_cursor = MagicMock()
    find_cursor.sort = MagicMock(return_value=sort_cursor)
    _ = limit_cursor

    mock_totals = MagicMock()
    mock_totals.count_documents = AsyncMock(return_value=8)
    mock_totals.find = MagicMock(return_value=find_cursor)

    deltas_cursor = _AsyncDocCursor(
        [
            {"_id": "300", "delta": 12},
            {"_id": "100", "delta": -3},
        ]
    )
    mock_tx = MagicMock()
    mock_tx.aggregate = MagicMock(return_value=deltas_cursor)
    _mock_fame_collections(mock_db, mock_tx=mock_tx, mock_totals=mock_totals)

    page = await get_server_fame_board_page(
        db=mock_db,
        server_id=" 111 ",
        page=99,
        page_size=3,
        now=fixed_now,
    )

    # 8 total_count / 3 page_size = 3 pages (0, 1, 2) -> clamped to page 2 -> skip 6, limit 3
    assert page == FameBoardPage(
        entries=(
            FameBoardEntry(user_id="300", total_fame=25, delta_7d=12),
            FameBoardEntry(user_id="100", total_fame=10, delta_7d=-3),
            FameBoardEntry(user_id="200", total_fame=10, delta_7d=0),
        ),
        page=2,
        page_size=3,
        total_count=8,
        total_pages=3,
    )
    mock_totals.count_documents.assert_awaited_once_with({"server_id": "111"})
    mock_totals.find.assert_called_once_with(
        {"server_id": "111"},
        projection={"user_id": 1, "total_fame": 1},
    )
    find_cursor.sort.assert_called_once_with([("total_fame", DESCENDING), ("user_id", ASCENDING)])
    sort_cursor.skip.assert_called_once_with(6)
    skip_cursor.limit.assert_called_once_with(3)
    mock_tx.aggregate.assert_called_once_with(
        [
            {
                "$match": {
                    "server_id": "111",
                    "receiver_id": {"$in": ["200", "100", "300"]},
                    "timestamp": {"$gte": expected_cutoff},
                }
            },
            {
                "$group": {
                    "_id": "$receiver_id",
                    "delta": {"$sum": "$amount"},
                }
            },
        ]
    )

    with pytest.raises(ValueError, match="page_size must be positive"):
        await get_server_fame_board_page(db=mock_db, server_id="111", page_size=0)
    with pytest.raises(ValueError, match="lookback must be positive"):
        await get_server_fame_board_page(db=mock_db, server_id="111", lookback=timedelta(0))


async def test_fame_board_mention_command_empty_single_page_paginated_and_errors():
    cog, dm_ctx = _make_mention_context(in_dm=True)
    with patch("services.fame.mentions.get_server_fame_board_page", new=AsyncMock()) as mock_dm_board:
        await cog.board_fame_mention.callback(cog, dm_ctx)
    mock_dm_board.assert_not_awaited()
    assert dm_ctx.reply.await_args.args[0] == GUILD_ONLY_ERROR
    assert dm_ctx.reply.await_args.kwargs["mention_author"] is False
    assert dm_ctx.reply.await_args.kwargs["allowed_mentions"].to_dict() == discord.AllowedMentions.none().to_dict()

    alice = _make_mention_member(MENTION_ACTOR_ID, display_name="Alice")
    bob = _make_mention_member(MENTION_TARGET_1_ID, display_name="Bob")
    cog, ctx = _make_mention_context(actor=alice, members=[alice, bob])
    config = ServerConfig(server_id="111", embed_color=EmbedColor.GOLD)

    # Extra arguments are rejected without querying DB
    with patch("services.fame.mentions.get_server_fame_board_page", new=AsyncMock()) as mock_bad_board:
        await cog.board_fame_mention.callback(cog, ctx, extra="page 2")
    mock_bad_board.assert_not_awaited()
    assert ctx.reply.await_args.args[0] == "Usage: `fame board`"

    # Empty server board sends embed with no pagination controls
    ctx.reply.reset_mock()
    empty_page = FameBoardPage(entries=(), page=0, page_size=25, total_count=0, total_pages=1)
    with (
        patch("services.fame.mentions.get_server_fame_board_page", new=AsyncMock(return_value=empty_page)),
        patch("services.common.get_server_config", new=AsyncMock(return_value=config)),
    ):
        await cog.board_fame_mention.callback(cog, ctx)
    empty_embed = ctx.reply.await_args.kwargs["embed"]
    assert "view" not in ctx.reply.await_args.kwargs
    assert empty_embed.title is None
    assert empty_embed.author.name == "Fame Board for Test Server"
    assert empty_embed.author.icon_url == "https://example.com/guild_111.png"
    assert empty_embed.description == "No fame has been recorded in this server yet."
    assert empty_embed.color.value == EmbedColor.GOLD.hex_value

    # Exactly 25 entries renders embed cleanly without FameBoardView
    entries_25 = tuple(
        FameBoardEntry(
            user_id=str(100000000000000000 + idx),
            total_fame=50 - idx,
            delta_7d=idx - 5,
        )
        for idx in range(FAME_BOARD_PAGE_SIZE)
    )
    page_25 = FameBoardPage(entries=entries_25, page=0, page_size=25, total_count=25, total_pages=1)
    members_25 = [_make_mention_member(100000000000000000 + idx, display_name=f"Member{idx}") for idx in range(25)]
    cog25, ctx25 = _make_mention_context(actor=alice, members=[alice, *members_25])
    with (
        patch("services.fame.mentions.get_server_fame_board_page", new=AsyncMock(return_value=page_25)),
        patch("services.common.get_server_config", new=AsyncMock(return_value=config)),
    ):
        await cog25.board_fame_mention.callback(cog25, ctx25)
    assert "view" not in ctx25.reply.await_args.kwargs
    embed_25 = ctx25.reply.await_args.kwargs["embed"]
    assert embed_25.footer.text == "25 users"
    names_text_25 = "\n".join(field.value for field in embed_25.fields[0::3])
    assert "[Member0](https://discord.com/users/100000000000000000)" in names_text_25
    assert "[Member24](https://discord.com/users/100000000000000024)" in names_text_25

    # > 25 total_count attaches FameBoardView with page 1 resolved and view.message saved
    page_30_p1 = FameBoardPage(entries=entries_25, page=0, page_size=25, total_count=30, total_pages=2)
    sent_message = MagicMock(spec=discord.Message)
    ctx25.reply = AsyncMock(return_value=sent_message)
    with (
        patch("services.fame.mentions.get_server_fame_board_page", new=AsyncMock(return_value=page_30_p1)),
        patch("services.common.get_server_config", new=AsyncMock(return_value=config)),
    ):
        await cog25.board_fame_mention.callback(cog25, ctx25)
    board_embed = ctx25.reply.await_args.kwargs["embed"]
    board_view = ctx25.reply.await_args.kwargs["view"]
    assert isinstance(board_view, FameBoardView)
    assert board_view.message is sent_message
    assert board_view.author_id == alice.id
    assert board_view.page == 0
    assert board_view.total_pages == 2
    assert board_view.prev_button.disabled is True
    assert board_view.next_button.disabled is False
    assert board_embed.footer.text == "Page 1 of 2 • 30 users"

    # Unexpected non-DB error replies GENERIC_ERROR cleanly
    ctx.reply.reset_mock()
    with patch("services.fame.mentions.get_server_fame_board_page", new=AsyncMock(side_effect=RuntimeError("boom"))):
        await cog.board_fame_mention.callback(cog, ctx)
    assert ctx.reply.await_args.args[0] == GENERIC_ERROR


async def test_fame_board_view_pagination_per_page_db_queries_caller_only_timeout_and_errors():
    clear_display_name_cache()
    entries = [
        FameBoardEntry(
            user_id=str(100000000000000000 + idx),
            total_fame=100 - idx,
            delta_7d=idx - 10,
        )
        for idx in range(55)
    ]
    page1_data = FameBoardPage(entries=tuple(entries[:25]), page=0, page_size=25, total_count=55, total_pages=3)
    page2_data = FameBoardPage(entries=tuple(entries[25:50]), page=1, page_size=25, total_count=55, total_pages=3)
    page3_data = FameBoardPage(entries=tuple(entries[50:55]), page=2, page_size=25, total_count=55, total_pages=3)

    caller = _make_mention_member(MENTION_ACTOR_ID, display_name="Alice")
    stranger = _make_mention_member(MENTION_TARGET_1_ID, display_name="Bob")

    cached_members = [_make_mention_member(100000000000000000 + idx, display_name=f"Hero{idx}") for idx in range(50)]
    guild = _make_mention_guild(members=[caller, stranger, *cached_members])
    fetched_50 = _make_mention_member(100000000000000050, display_name="RestHero50")

    async def fake_fetch_member(uid: int):
        if uid == 100000000000000050:
            return fetched_50
        raise discord.NotFound(MagicMock(status=404), "Not found")

    guild.fetch_member = AsyncMock(side_effect=fake_fetch_member)
    bot = MagicMock(spec=commands.Bot)
    bot.get_user = MagicMock(return_value=None)
    bot.fetch_user = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404), "Not found"))

    mock_db = MagicMock()
    view = FameBoardView(
        db=mock_db,
        author_id=caller.id,
        board_page=page1_data,
        display_names={str(100000000000000000 + idx): f"Hero{idx}" for idx in range(25)},
        embed_color=EmbedColor.BLURPLE.hex_value,
        guild=guild,
        bot=bot,
    )
    msg = MagicMock(spec=discord.Message, id=12345)
    msg.edit = AsyncMock()
    view.message = msg

    def make_interaction(user: MagicMock) -> MagicMock:
        is_done = False

        async def _defer():
            nonlocal is_done
            is_done = True

        interaction = MagicMock(spec=discord.Interaction)
        interaction.guild = guild
        interaction.user = user
        interaction.client = bot
        interaction.response = MagicMock()
        interaction.response.is_done = MagicMock(side_effect=lambda: is_done)
        interaction.response.send_message = AsyncMock()
        interaction.response.edit_message = AsyncMock()
        interaction.response.defer = AsyncMock(side_effect=_defer)
        interaction.followup = MagicMock()
        interaction.followup.send = AsyncMock()
        interaction.edit_original_response = AsyncMock()
        return interaction

    # Non-caller is rejected ephemerally with user control error
    other_interaction = make_interaction(stranger)
    await view.next_button.callback(other_interaction)
    other_interaction.response.send_message.assert_awaited_once_with(
        CALLER_ONLY_USER_CONTROL_ERROR,
        ephemeral=True,
    )
    assert view.page == 0

    # Timed-out caller is blocked ephemerally
    expires_at = datetime(2026, 12, 5, 12, 0, 0, tzinfo=UTC)
    active_timeout = UserTimeout(
        server_id="111",
        user_id=str(caller.id),
        moderator_id="999",
        expires_at=expires_at,
    )
    timed_out_interaction = make_interaction(caller)
    with patch("views.common.fetch_active_timeout", new=AsyncMock(return_value=active_timeout)):
        await view.next_button.callback(timed_out_interaction)
    timed_out_interaction.response.send_message.assert_awaited_once_with(
        format_timeout_notice(expires_at=expires_at),
        ephemeral=True,
    )
    assert view.page == 0

    with patch("views.common.fetch_active_timeout", new=AsyncMock(return_value=None)):
        # Boundary no-op click defers cleanly without querying DB
        boundary_interaction = make_interaction(caller)
        with patch("views.fame.board_view.get_server_fame_board_page", new=AsyncMock()) as mock_noop_db:
            await view.prev_button.callback(boundary_interaction)
        mock_noop_db.assert_not_awaited()
        boundary_interaction.response.defer.assert_awaited_once()
        boundary_interaction.edit_original_response.assert_not_awaited()

        # Flipping to page 2 queries DB for page 1 and resolves cached names cleanly
        next_1 = make_interaction(caller)
        with patch(
            "views.fame.board_view.get_server_fame_board_page",
            new=AsyncMock(return_value=page2_data),
        ) as mock_p2_db:
            await view.next_button.callback(next_1)
        mock_p2_db.assert_awaited_once_with(db=mock_db, server_id="111", page=1, page_size=25)
        assert view.page == 1
        assert view.prev_button.disabled is False
        assert view.next_button.disabled is False
        next_1.response.defer.assert_awaited_once()
        edit_embed_2 = next_1.edit_original_response.await_args.kwargs["embed"]
        assert edit_embed_2.footer.text == "Page 2 of 3 • 55 users"
        edit2_names = "\n".join(field.value for field in edit_embed_2.fields[0::3])
        assert "[Hero25](https://discord.com/users/100000000000000025)" in edit2_names
        assert "[Hero49](https://discord.com/users/100000000000000049)" in edit2_names
        guild.fetch_member.assert_not_awaited()

        # Flipping to page 3 queries DB for page 2 and resolves uncached REST names
        next_2 = make_interaction(caller)
        with patch(
            "views.fame.board_view.get_server_fame_board_page",
            new=AsyncMock(return_value=page3_data),
        ) as mock_p3_db:
            await view.next_button.callback(next_2)
        mock_p3_db.assert_awaited_once_with(db=mock_db, server_id="111", page=2, page_size=25)
        assert view.page == 2
        assert view.prev_button.disabled is False
        assert view.next_button.disabled is True
        edit_embed_3 = next_2.edit_original_response.await_args.kwargs["embed"]
        assert edit_embed_3.footer.text == "Page 3 of 3 • 55 users"
        assert "[RestHero50](https://discord.com/users/100000000000000050)" in edit_embed_3.fields[0].value
        assert "[User 1000000000…](https://discord.com/users/100000000000000051)" in edit_embed_3.fields[0].value

        # DB failure on page flip notifies caller ephemerally without changing page
        err_interaction = make_interaction(caller)
        with patch(
            "views.fame.board_view.get_server_fame_board_page",
            new=AsyncMock(side_effect=ServerSelectionTimeoutError("db down")),
        ):
            await view.prev_button.callback(err_interaction)
        assert view.page == 2
        err_interaction.followup.send.assert_awaited_once_with(GENERIC_ERROR, ephemeral=True)
        err_interaction.edit_original_response.assert_not_awaited()

        # Flipping back to page 2 succeeds cleanly
        prev_1 = make_interaction(caller)
        with patch(
            "views.fame.board_view.get_server_fame_board_page",
            new=AsyncMock(return_value=page2_data),
        ):
            await view.prev_button.callback(prev_1)
        assert view.page == 1
        prev_1.edit_original_response.assert_awaited_once()

    # View timeout disables buttons and swallows NotFound/HTTPException cleanly
    await view.on_timeout()
    assert view.prev_button.disabled is True
    assert view.next_button.disabled is True
    msg.edit.assert_awaited_once_with(view=view)

    view.message = MagicMock(spec=discord.Message, id=12346)
    view.message.edit = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404), "Unknown Message"))
    await view.on_timeout()

    with pytest.raises(ValueError, match="page_size must be positive"):
        FameBoardView(
            db=mock_db,
            author_id=caller.id,
            board_page=FameBoardPage(entries=(), page=0, page_size=0, total_count=0, total_pages=1),
            embed_color=0x00FFFF,
        )


async def test_fame_board_mention_end_to_end_case_insensitive_edit_timeout_db_error_and_slash_untouched():
    bot = GrouchiBot(connect_db=False)
    bot.db = MagicMock()
    bot.loop = asyncio.get_running_loop()
    cog = FameCog(bot)
    await bot.add_cog(cog)

    fake_bot_user = MagicMock(id=777777777777777777, display_name="grouchibot")
    bot._connection.user = fake_bot_user

    alice = _make_mention_member(MENTION_ACTOR_ID, display_name="Alice")
    bob = _make_mention_member(MENTION_TARGET_1_ID, display_name="Bob")
    guild = _make_mention_guild(members=[alice, bob])
    config = ServerConfig(server_id="111", embed_color=EmbedColor.GREEN)

    def make_msg(content: str, *, message_id: int = MENTION_MSG_ID + 30) -> MagicMock:
        msg = MagicMock(spec=discord.Message)
        msg.id = message_id
        msg.content = content
        msg.author = alice
        msg.guild = guild
        msg.channel = MagicMock(spec=discord.TextChannel, id=444)
        msg.attachments = []
        msg.mentions = []
        msg.role_mentions = []
        msg.channel_mentions = []
        msg.created_at = datetime.now(UTC)
        msg._state = bot._connection
        return msg

    board_page = FameBoardPage(
        entries=(
            FameBoardEntry(user_id=str(alice.id), total_fame=15, delta_7d=3),
            FameBoardEntry(user_id=str(bob.id), total_fame=7, delta_7d=-1),
        ),
        page=0,
        page_size=25,
        total_count=2,
        total_pages=1,
    )

    # Case-insensitive routing + edit retry after invalid extra args
    with (
        patch("bot.fetch_active_timeout", new=AsyncMock(return_value=None)),
        patch(
            "services.fame.mentions.get_server_fame_board_page",
            new=AsyncMock(return_value=board_page),
        ) as mock_board,
        patch("services.common.get_server_config", new=AsyncMock(return_value=config)),
        patch.object(commands.Context, "reply", new=AsyncMock()) as mock_reply,
    ):
        bad_msg = make_msg(f"<@{fake_bot_user.id}> fame board extra")
        await bot.process_commands(bad_msg)
        await asyncio.sleep(0)
        assert mock_reply.await_args.args[0] == "Usage: `fame board`"
        mock_board.assert_not_awaited()

        fixed_msg = make_msg(f"<@{fake_bot_user.id}> FAME BOARD")
        await bot.on_message_edit(bad_msg, fixed_msg)
        await asyncio.sleep(0)
        mock_board.assert_awaited_once_with(db=bot.db, server_id="111", page=0, page_size=25)
        embed = mock_reply.await_args.kwargs["embed"]
        assert embed.title is None
        assert embed.author.name == "Fame Board for Test Server"
        assert embed.author.icon_url == "https://example.com/guild_111.png"
        assert embed.color.value == EmbedColor.GREEN.hex_value
        assert f"[Alice](https://discord.com/users/{alice.id})" in embed.fields[0].value
        assert f"[Bob](https://discord.com/users/{bob.id})" in embed.fields[0].value
        assert embed.fields[1].value == "15\n7"
        assert embed.fields[2].value == "+3\n-1"

    # Timed-out user is blocked
    expires_at = datetime(2026, 12, 5, 12, 0, 0, tzinfo=UTC)
    active_timeout = UserTimeout(
        server_id="111",
        user_id=str(MENTION_ACTOR_ID),
        moderator_id="999",
        expires_at=expires_at,
    )
    with (
        patch("bot.fetch_active_timeout", new=AsyncMock(return_value=active_timeout)),
        patch("services.fame.mentions.get_server_fame_board_page", new=AsyncMock()) as mock_timeout_board,
        patch.object(commands.Context, "reply", new=AsyncMock()) as mock_reply,
    ):
        await bot.process_commands(make_msg(f"<@{fake_bot_user.id}> fame board"))
        await asyncio.sleep(0)
        assert mock_reply.await_args.args[0] == format_timeout_notice(expires_at=expires_at)
        assert mock_reply.await_args.kwargs["delete_after"] == 10.0
    mock_timeout_board.assert_not_awaited()

    # Database error propagates to GrouchiBot.on_command_error
    with (
        patch("bot.fetch_active_timeout", new=AsyncMock(return_value=None)),
        patch(
            "services.fame.mentions.get_server_fame_board_page",
            new=AsyncMock(side_effect=ServerSelectionTimeoutError("db down")),
        ),
        patch.object(commands.Context, "reply", new=AsyncMock()) as mock_reply,
    ):
        await bot.process_commands(make_msg(f"<@{fake_bot_user.id}> fame board"))
        await asyncio.sleep(0)
        assert mock_reply.await_args.args[0] == GENERIC_ERROR

    # Existing /fame board slash command placeholder remains untouched
    slash_interaction = MagicMock(spec=discord.Interaction)
    slash_interaction.guild = guild
    slash_interaction.response = MagicMock()
    slash_interaction.response.send_message = AsyncMock()
    with patch("services.common.get_server_config", new=AsyncMock(return_value=config)):
        await cog.board.callback(cog, slash_interaction)
    slash_embed = slash_interaction.response.send_message.await_args.kwargs["embed"]
    assert "Aqua Fame Report" in slash_embed.title
