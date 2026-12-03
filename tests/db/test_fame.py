from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

import pytest
from pymongo import ASCENDING, DESCENDING, ReturnDocument, UpdateOne
from pymongo.errors import BulkWriteError, DuplicateKeyError

from db.constants import (
    COLLECTION_FAME_CARDS,
    COLLECTION_FAME_TRANSACTIONS,
    COLLECTION_USER_FAME_TOTALS,
    DEFAULT_FAME_CARD_TTL,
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
from db.models import FameCard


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


def _setup_mock_session(mock_db: MagicMock) -> MagicMock:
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
            "writeErrors": [{"index": index, "code": code, "errmsg": f"E{code} duplicate key error"}],
            "writeConcernErrors": [],
            "nInserted": index,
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


async def test_get_server_fame_total_count():
    mock_db = MagicMock()
    mock_totals = MagicMock()
    mock_totals.count_documents = AsyncMock(return_value=42)
    _mock_fame_collections(mock_db, mock_totals=mock_totals)

    assert await get_server_fame_total_count(db=mock_db, server_id=" 111 ") == 42
    mock_totals.count_documents.assert_awaited_once_with({"server_id": "111"})

    with pytest.raises(ValueError, match="server_id"):
        await get_server_fame_total_count(db=mock_db, server_id="   ")


async def test_get_server_fame_board_page_handles_empty_pagination_and_validation():
    fixed_now = datetime(2026, 12, 2, 12, 0, 0, tzinfo=UTC)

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

    # Non-empty page clamps page, skips malformed rows, sorts tie-breakers, and aggregates 7d deltas
    mock_db = MagicMock()
    totals_cursor = _AsyncDocCursor(
        [
            {"user_id": None, "total_fame": 999},
            {"user_id": "200", "total_fame": 10},
            {"user_id": "100", "total_fame": 10},
            {"user_id": "300", "total_fame": 25},
        ]
    )
    skip_cursor = MagicMock()
    skip_cursor.limit = MagicMock(return_value=totals_cursor)
    sort_cursor = MagicMock()
    sort_cursor.skip = MagicMock(return_value=skip_cursor)
    find_cursor = MagicMock()
    find_cursor.sort = MagicMock(return_value=sort_cursor)

    mock_totals = MagicMock()
    mock_totals.count_documents = AsyncMock(return_value=8)
    mock_totals.find = MagicMock(return_value=find_cursor)

    deltas_cursor = _AsyncDocCursor(
        [
            {"_id": None, "delta": 99},
            {"_id": "300", "delta": 12},
            {"_id": "100", "delta": -3},
        ]
    )
    mock_tx = MagicMock()
    mock_tx.aggregate = MagicMock(return_value=deltas_cursor)
    _mock_fame_collections(mock_db, mock_tx=mock_tx, mock_totals=mock_totals)

    naive_now = fixed_now.replace(tzinfo=None)
    page = await get_server_fame_board_page(db=mock_db, server_id=" 111 ", page=99, page_size=3, now=naive_now)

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
    find_cursor.sort.assert_called_once_with([("total_fame", DESCENDING), ("user_id", ASCENDING)])
    sort_cursor.skip.assert_called_once_with(6)
    skip_cursor.limit.assert_called_once_with(3)
    mock_tx.aggregate.assert_called_once_with(
        [
            {
                "$match": {
                    "server_id": "111",
                    "receiver_id": {"$in": ["200", "100", "300"]},
                    "timestamp": {"$gte": fixed_now - timedelta(days=7)},
                }
            },
            {"$group": {"_id": "$receiver_id", "delta": {"$sum": "$amount"}}},
        ]
    )

    # Negative page clamps to 0 and empty cursor rows avoid aggregate
    mock_totals.find.return_value = MagicMock(
        sort=MagicMock(
            return_value=MagicMock(
                skip=MagicMock(return_value=MagicMock(limit=MagicMock(return_value=_AsyncDocCursor([]))))
            )
        )
    )
    mock_tx.aggregate.reset_mock()
    underflow_page = await get_server_fame_board_page(db=mock_db, server_id="111", page=-5, page_size=3, now=fixed_now)
    assert underflow_page == FameBoardPage(entries=(), page=0, page_size=3, total_count=8, total_pages=3)
    mock_tx.aggregate.assert_not_called()

    with pytest.raises(ValueError, match="page_size must be positive"):
        await get_server_fame_board_page(db=mock_db, server_id="111", page_size=0)
    with pytest.raises(ValueError, match="lookback must be positive"):
        await get_server_fame_board_page(db=mock_db, server_id="111", lookback=timedelta(0))


async def test_get_user_fame_profile_missing_and_existing():
    now = datetime.now(UTC)
    mock_db = MagicMock()
    mock_totals = MagicMock()
    mock_totals.find_one = AsyncMock(
        side_effect=[
            None,
            {"server_id": "guild_1", "user_id": "user_pro", "total_fame": 1337, "last_famed_at": now},
        ]
    )
    mock_totals.insert_one = AsyncMock()
    mock_totals.find_one_and_update = AsyncMock()
    _mock_fame_collections(mock_db, mock_totals=mock_totals)

    missing = await get_user_fame_profile(db=mock_db, server_id="guild_1", user_id="user_unknown")
    assert missing.total_fame == 0
    assert missing.last_famed_at is None
    mock_totals.find_one.assert_awaited_with({"server_id": "guild_1", "user_id": "user_unknown"})
    mock_totals.insert_one.assert_not_called()
    mock_totals.find_one_and_update.assert_not_called()

    existing = await get_user_fame_profile(db=mock_db, server_id="guild_1", user_id="user_pro")
    assert existing.total_fame == 1337
    assert existing.last_famed_at == now


async def test_mention_idempotency_helpers():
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
        build_mention_idempotency_key(message_id=" ")


async def test_modify_users_fame_dedups_preserves_order_and_derives_idempotency_key():
    mock_db = MagicMock()
    mock_session = _setup_mock_session(mock_db)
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
    assert mock_tx.insert_many.await_args.kwargs == {"ordered": True, "session": mock_session}
    tx_docs = mock_tx.insert_many.await_args.args[0]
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

    assert mock_totals.bulk_write.await_args.kwargs == {"ordered": True, "session": mock_session}
    ops = mock_totals.bulk_write.await_args.args[0]
    assert all(isinstance(op, UpdateOne) and op._upsert is True for op in ops)
    assert [op._filter["user_id"] for op in ops] == ["300", "100", "200"]
    mock_totals.find.assert_called_once_with(
        {"server_id": "111", "user_id": {"$in": ["300", "100", "200"]}},
        projection={"user_id": 1, "total_fame": 1},
        session=mock_session,
    )


async def test_modify_users_fame_supports_50_targets_explicit_key_and_fallback_totals():
    mock_db = MagicMock()
    _setup_mock_session(mock_db)
    mock_tx = MagicMock()
    mock_tx.insert_many = AsyncMock(return_value=MagicMock())

    receiver_ids = [f"{100000000000000000 + idx}" for idx in range(50)]
    mock_totals = MagicMock()
    mock_totals.bulk_write = AsyncMock(return_value=MagicMock())
    # Omit final user from cursor to verify fallback to `amount`
    mock_totals.find = MagicMock(
        return_value=_AsyncDocCursor([{"user_id": uid, "total_fame": -1} for uid in receiver_ids[:-1]])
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
        idempotency_key=" custom:key ",
    )

    assert len(totals) == 50
    assert all(total == -1 for total in totals.values())
    tx_docs = mock_tx.insert_many.await_args.args[0]
    assert len(tx_docs) == 50
    assert all(doc["idempotency_key"] == "custom:key" for doc in tx_docs)


async def test_modify_users_fame_rejects_invalid_inputs_before_session():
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

    with pytest.raises(ValueError, match="giver_id"):
        await modify_users_fame(db=mock_db, server_id="111", giver_id="222", receiver_ids=["100", "222"], amount=1)

    mock_db.client.start_session.assert_not_called()


@pytest.mark.parametrize(
    "insert_error",
    [
        DuplicateKeyError("E11000 duplicate key error"),
        _make_duplicate_bulk_write_error(index=0),
        _make_duplicate_bulk_write_error(index=1),
    ],
)
async def test_modify_users_fame_converts_insert_duplicate_errors(insert_error: Exception):
    mock_db = MagicMock()
    _setup_mock_session(mock_db)
    mock_tx = MagicMock()
    mock_tx.insert_many = AsyncMock(side_effect=insert_error)
    mock_totals = MagicMock()
    mock_totals.bulk_write = AsyncMock()
    mock_totals.find = MagicMock()
    _mock_fame_collections(mock_db, mock_tx=mock_tx, mock_totals=mock_totals)

    with pytest.raises(DuplicateRecordError) as exc_info:
        await modify_users_fame(
            db=mock_db,
            server_id="111",
            giver_id="222",
            receiver_ids=["333", "444"],
            amount=1,
            source=FameSource.GIVE_FAME_BUTTON,
            source_id="msg_1",
        )

    assert not is_database_error(exc=exc_info.value)
    mock_totals.bulk_write.assert_not_called()
    mock_totals.find.assert_not_called()


async def test_modify_users_fame_preserves_non_duplicate_and_totals_bulk_write_errors():
    mock_db = MagicMock()
    _setup_mock_session(mock_db)
    mock_tx = MagicMock()
    mock_totals = MagicMock()
    _mock_fame_collections(mock_db, mock_tx=mock_tx, mock_totals=mock_totals)

    non_dup_error = BulkWriteError({"writeErrors": [{"index": 0, "code": 121}], "writeConcernErrors": []})
    write_concern_error = BulkWriteError(
        {"writeErrors": [{"index": 0, "code": 11000}], "writeConcernErrors": [{"code": 64}]}
    )
    transient_error = BulkWriteError(
        {
            "writeErrors": [{"index": 0, "code": 11000}],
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


async def test_single_user_fame_wrappers_delegate_defaults_and_sources():
    mock_db = MagicMock()
    _setup_mock_session(mock_db)
    mock_tx = MagicMock()
    mock_tx.insert_many = AsyncMock(return_value=MagicMock())
    mock_totals = MagicMock()
    mock_totals.bulk_write = AsyncMock(return_value=MagicMock())
    mock_totals.find = MagicMock(
        side_effect=[
            _AsyncDocCursor([{"user_id": "333", "total_fame": 1}]),
            _AsyncDocCursor([{"user_id": "333", "total_fame": 0}]),
            _AsyncDocCursor([{"user_id": "333", "total_fame": 5}]),
        ]
    )
    _mock_fame_collections(mock_db, mock_tx=mock_tx, mock_totals=mock_totals)

    assert await raise_user_fame(db=mock_db, server_id="111", giver_id="222", receiver_id=" 333 ") == {"333": 1}
    assert mock_tx.insert_many.await_args.args[0][0]["source"] == FameSource.FAME_RAISE_COMMAND.value
    assert mock_tx.insert_many.await_args.args[0][0]["amount"] == 1

    assert await drop_user_fame(
        db=mock_db,
        server_id="111",
        giver_id="222",
        receiver_id="333",
        source=FameSource.DEFAME_REACTION,
        source_id="msg_9",
    ) == {"333": 0}
    assert mock_tx.insert_many.await_args.args[0][0]["source"] == FameSource.DEFAME_REACTION.value
    assert mock_tx.insert_many.await_args.args[0][0]["amount"] == -1
    assert mock_tx.insert_many.await_args.args[0][0]["source_id"] == "msg_9"

    assert await modify_user_fame(db=mock_db, server_id="111", giver_id="222", receiver_id="333", amount=-1) == {
        "333": 5
    }
    assert mock_tx.insert_many.await_args.args[0][0]["source"] == FameSource.FAME_DROP_COMMAND.value


@pytest.mark.parametrize(
    ("prior_doc", "new_fame", "expected_delta"),
    [
        ({"total_fame": 10}, 25, 15),
        ({"total_fame": 10}, -5, -15),
        (None, 7, 7),
    ],
)
async def test_set_user_fame_as_admin_updates_and_records_override_delta(
    prior_doc: dict | None,
    new_fame: int,
    expected_delta: int,
):
    mock_db = MagicMock()
    mock_session = _setup_mock_session(mock_db)
    mock_tx = MagicMock()
    mock_tx.insert_one = AsyncMock(return_value=MagicMock())
    mock_totals = MagicMock()
    mock_totals.find_one_and_update = AsyncMock(return_value=prior_doc)
    _mock_fame_collections(mock_db, mock_tx=mock_tx, mock_totals=mock_totals)

    result = await set_user_fame_as_admin(
        db=mock_db,
        server_id="guild_1",
        setter_id="admin_1",
        target_id="target_1",
        new_fame=new_fame,
    )

    assert result == {"target_1": new_fame}
    assert mock_totals.find_one_and_update.await_args.kwargs["return_document"] == ReturnDocument.BEFORE
    assert mock_totals.find_one_and_update.await_args.kwargs["session"] == mock_session
    assert mock_tx.insert_one.await_args.kwargs["session"] == mock_session
    tx_doc = mock_tx.insert_one.await_args.args[0]
    assert tx_doc["amount"] == expected_delta
    assert tx_doc["transaction_type"] == "admin_override"
    assert tx_doc["source"] == FameSource.FAME_SET_COMMAND.value
    assert tx_doc["source_id"] is None


async def test_set_user_fame_as_admin_propagates_transaction_error():
    mock_db = MagicMock()
    _setup_mock_session(mock_db)
    mock_tx = MagicMock()
    mock_tx.insert_one = AsyncMock(side_effect=RuntimeError("Insert failed"))
    mock_totals = MagicMock()
    mock_totals.find_one_and_update = AsyncMock(return_value={"total_fame": 10})
    _mock_fame_collections(mock_db, mock_tx=mock_tx, mock_totals=mock_totals)

    with pytest.raises(RuntimeError, match="Insert failed"):
        await set_user_fame_as_admin(
            db=mock_db,
            server_id="guild_1",
            setter_id="admin_1",
            target_id="target_1",
            new_fame=20,
        )


async def test_create_and_get_fame_card_record():
    now = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)
    card_uuid = "abcdef01-2345-6789-abcd-ef0123456789"
    expected_hex = "abcdef0123456789abcdef0123456789"

    mock_db = MagicMock()
    mock_cards = MagicMock()
    mock_cards.insert_one = AsyncMock(return_value=MagicMock())
    _mock_fame_collections(mock_db, mock_cards=mock_cards)

    created = await create_fame_card_record(
        db=mock_db,
        server_id=" 111 ",
        actor_id=" 222 ",
        target_ids=[" 333 ", "444", "333"],
        ttl=timedelta(hours=12),
    )
    assert isinstance(created, FameCard)
    assert len(created.card_id) == 32
    assert UUID(hex=created.card_id).hex == created.card_id
    assert created.target_ids == ["333", "444"]
    assert created.expires_at - created.created_at == timedelta(hours=12)
    assert "_id" not in mock_cards.insert_one.await_args.args[0]

    explicit = await create_fame_card_record(
        db=mock_db,
        server_id="111",
        actor_id="222",
        target_ids=["333"],
        card_id=card_uuid,
    )
    assert explicit.card_id == expected_hex

    with pytest.raises(ValueError, match="ttl must be positive"):
        await create_fame_card_record(
            db=mock_db,
            server_id="111",
            actor_id="222",
            target_ids=["333"],
            ttl=timedelta(0),
        )

    active_doc = {
        "card_id": expected_hex,
        "server_id": "111",
        "actor_id": "222",
        "target_ids": ["333", "444"],
        "action": "raise",
        "created_at": now - timedelta(hours=1),
        "expires_at": now + DEFAULT_FAME_CARD_TTL,
    }
    expired_doc = {**active_doc, "expires_at": now - timedelta(seconds=1)}
    mock_cards.find_one = AsyncMock(side_effect=[active_doc, None, expired_doc])

    mock_datetime = MagicMock(wraps=datetime)
    mock_datetime.now.return_value = now
    with patch("db.fame.datetime", mock_datetime):
        found = await get_fame_card_record(db=mock_db, card_id=card_uuid)
        missing = await get_fame_card_record(db=mock_db, card_id=expected_hex)
        expired = await get_fame_card_record(db=mock_db, card_id=expected_hex)

    assert found is not None and found.card_id == expected_hex
    assert missing is None
    assert expired is None
    mock_cards.find_one.assert_any_await({"card_id": expected_hex, "expires_at": {"$gt": now}})

    with pytest.raises(ValueError, match="card_id"):
        await get_fame_card_record(db=mock_db, card_id="invalid-card-id")
