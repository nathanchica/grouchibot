from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy.exc import IntegrityError

from data import client
from data.common.clock import freeze_time, override_clock, utc_now
from data.common.errors import DuplicateRecordError
from data.common.validators import MAX_BIGINT, MIN_BIGINT
from data.fame import executors
from data.fame.constants import FameCardAction, FameSource, FameTransactionType
from data.fame.models import FameCard, UserFameTotal
from data.fame.mutations import (
    create_fame_card,
    decrement_users_fame,
    delete_expired_fame_cards,
    increment_users_fame,
    set_users_fame,
)
from data.fame.queries import (
    get_fame_card,
    get_user_fame_total,
    get_user_fame_totals,
    has_fame_transaction,
)


@pytest.fixture(autouse=True)
def _fake_client(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    @asynccontextmanager
    async def _fake_session_ctx() -> AsyncIterator[MagicMock]:
        yield MagicMock()

    monkeypatch.setattr(client, "get_session", _fake_session_ctx)
    monkeypatch.setattr(client, "get_transaction", _fake_session_ctx)
    yield


async def test_fame_queries_and_pagination(monkeypatch: pytest.MonkeyPatch):
    t0 = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    total_row = UserFameTotal(server_id=111, user_id=222, total_fame=10, last_famed_at=t0)
    monkeypatch.setattr(executors, "select_user_fame_total", AsyncMock(return_value=total_row))
    assert await get_user_fame_total(server_id="111", user_id="222") is total_row

    exists_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(executors, "select_fame_transaction_exists", exists_mock)
    assert await has_fame_transaction(server_id=111, idempotency_key="  mention_command:999 ") is True
    assert exists_mock.await_args.kwargs["idempotency_key"] == "mention_command:999"

    count_mock = AsyncMock(return_value=5)
    page_mock = AsyncMock(return_value=[(222, 10), (333, 5)])
    deltas_mock = AsyncMock(return_value={222: 3})
    monkeypatch.setattr(executors, "count_server_fame_totals", count_mock)
    monkeypatch.setattr(executors, "select_server_fame_totals_page", page_mock)
    monkeypatch.setattr(executors, "select_fame_deltas_for_users", deltas_mock)

    with freeze_time(t0):
        board = await get_user_fame_totals(server_id=111, page=99, page_size=2, lookback=timedelta(days=7))
    assert board.page == 2
    assert board.total_pages == 3
    assert board.total_count == 5
    assert [(e.user_id, e.total_fame, e.delta) for e in board.entries] == [(222, 10, 3), (333, 5, 0)]
    assert page_mock.await_args.kwargs["offset"] == 4
    assert deltas_mock.await_args.kwargs["since"] == t0 - timedelta(days=7)

    # Empty board short-circuits without querying page/deltas
    count_mock.return_value = 0
    page_mock.reset_mock()
    empty = await get_user_fame_totals(server_id=111, page=5, page_size=10)
    assert empty.entries == ()
    assert (empty.page, empty.total_pages, empty.total_count) == (0, 1, 0)
    page_mock.assert_not_awaited()

    card_id = uuid4()
    expired_card = FameCard(card_id=card_id, server_id=111, actor_id=222, expires_at=t0)
    card_mock = AsyncMock(return_value=expired_card)
    monkeypatch.setattr(executors, "select_fame_card", card_mock)
    with freeze_time(t0):
        assert await get_fame_card(card_id=str(card_id)) is None
        assert await get_fame_card(card_id=card_id, include_expired=True) is expired_card


async def test_increment_and_decrement_users_fame(monkeypatch: pytest.MonkeyPatch):
    t0 = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    insert_tx_mock = AsyncMock(return_value=None)
    inc_mock = AsyncMock(return_value={333: 4, 444: 1})
    monkeypatch.setattr(executors, "insert_fame_transactions", insert_tx_mock)
    monkeypatch.setattr(executors, "increment_user_fame_totals", inc_mock)

    with freeze_time(t0):
        res = await increment_users_fame(
            server_id="111",
            giver_id="222",
            receiver_ids=["333", 444, 333],
            amount=2,
            source="fame_mention_command",
            source_id=999,
            idempotency_key="mention_command:999",
        )
    assert res == {333: 4, 444: 1}
    txs = insert_tx_mock.await_args.kwargs["transactions"]
    assert [tx.receiver_id for tx in txs] == [333, 444]
    assert all(tx.amount == 2 and tx.source == FameSource.FAME_MENTION_COMMAND for tx in txs)
    assert txs[0].source_id == "999"
    assert inc_mock.await_args.kwargs["delta"] == 2

    inc_mock.return_value = {333: 3}
    with freeze_time(t0):
        dec_res = await decrement_users_fame(
            server_id=111,
            giver_id=222,
            receiver_ids=[333],
            source=FameSource.FAME_DROP_COMMAND,
        )
    assert dec_res == {333: 3}
    assert inc_mock.await_args.kwargs["delta"] == -1

    with pytest.raises(ValueError, match="giver_id"):
        await increment_users_fame(
            server_id=111,
            giver_id=222,
            receiver_ids=[222],
            source=FameSource.FAME_RAISE_COMMAND,
        )
    with pytest.raises(ValueError, match="greater than or equal to 1"):
        await decrement_users_fame(
            server_id=111,
            giver_id=222,
            receiver_ids=[333],
            amount=0,
            source=FameSource.FAME_DROP_COMMAND,
        )

    dup_orig = SimpleNamespace(sqlstate="23505", diag=SimpleNamespace(constraint_name="uq_fame"))
    insert_tx_mock.side_effect = IntegrityError("stmt", {}, dup_orig)  # type: ignore[arg-type]
    with pytest.raises(DuplicateRecordError):
        await increment_users_fame(
            server_id=111,
            giver_id=222,
            receiver_ids=[333],
            source=FameSource.FAME_RAISE_COMMAND,
        )


async def test_set_users_fame_computes_audit_deltas(monkeypatch: pytest.MonkeyPatch):
    t0 = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    overwrite_mock = AsyncMock(return_value={333: 4})
    insert_tx_mock = AsyncMock(return_value=None)
    monkeypatch.setattr(executors, "overwrite_user_fame_totals", overwrite_mock)
    monkeypatch.setattr(executors, "insert_fame_transactions", insert_tx_mock)

    with freeze_time(t0):
        result = await set_users_fame(
            server_id="111",
            giver_id="222",
            fame_by_user_id={"333": 10, 222: -3},
            source=FameSource.FAME_SET_COMMAND,
        )
    assert result == {333: 10, 222: -3}
    txs = insert_tx_mock.await_args.kwargs["transactions"]
    assert [(tx.receiver_id, tx.amount, tx.transaction_type) for tx in txs] == [
        (333, 6, FameTransactionType.ADMIN_OVERRIDE),
        (222, -3, FameTransactionType.ADMIN_OVERRIDE),
    ]

    with pytest.raises(ValueError, match="Duplicate"):
        await set_users_fame(
            server_id=111,
            giver_id=222,
            fame_by_user_id={333: 1, "333": 2},
            source=FameSource.FAME_SET_COMMAND,
        )
    with pytest.raises(ValueError, match="standard transactions"):
        await set_users_fame(
            server_id=111,
            giver_id=222,
            fame_by_user_id={222: 5},
            source=FameSource.FAME_SET_COMMAND,
            transaction_type=FameTransactionType.STANDARD,
        )


async def test_create_and_prune_fame_cards(monkeypatch: pytest.MonkeyPatch):
    t0 = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    insert_card_mock = AsyncMock(side_effect=lambda *, session, card: card)
    prune_mock = AsyncMock(return_value=4)
    monkeypatch.setattr(executors, "insert_fame_card", insert_card_mock)
    monkeypatch.setattr(executors, "delete_expired_fame_card_rows", prune_mock)

    card_id = uuid4()
    with freeze_time(t0):
        card = await create_fame_card(
            server_id="111",
            actor_id="222",
            target_ids=["333", 444, 333],
            ttl=timedelta(hours=12),
            card_id=str(card_id),
        )
    assert card.card_id == card_id
    assert card.action == FameCardAction.RAISE
    assert card.target_ids == [333, 444]
    assert card.expires_at == t0 + timedelta(hours=12)

    with freeze_time(t0):
        assert await delete_expired_fame_cards() == 4
    prune_mock.assert_awaited_once()


async def test_set_users_fame_pins_clock_across_executors_under_stepping_clock(monkeypatch: pytest.MonkeyPatch):
    t1 = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    t2 = datetime(2026, 12, 7, 12, 5, 0, tzinfo=UTC)
    ticks = iter([t1, t2])
    observed: list[datetime] = []

    async def _fake_overwrite(*, session, server_id, fame_by_user_id):
        del session, server_id, fame_by_user_id
        observed.append(utc_now())
        return {333: 5}

    async def _fake_insert_tx(*, session, transactions):
        del session
        observed.append(utc_now())
        observed.extend(tx.timestamp for tx in transactions)

    monkeypatch.setattr(executors, "overwrite_user_fame_totals", AsyncMock(side_effect=_fake_overwrite))
    monkeypatch.setattr(executors, "insert_fame_transactions", AsyncMock(side_effect=_fake_insert_tx))

    with override_clock(lambda: next(ticks)):
        result = await set_users_fame(
            server_id=111,
            giver_id=222,
            fame_by_user_id={333: 10},
            source=FameSource.FAME_SET_COMMAND,
        )
        assert utc_now() == t2

    assert result == {333: 10}
    assert observed == [t1, t1, t1]


async def test_mention_source_auto_derives_idempotency_key_and_set_fame_checks_bigint_overflow(
    monkeypatch: pytest.MonkeyPatch,
):
    t0 = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    insert_tx_mock = AsyncMock(return_value=None)
    inc_mock = AsyncMock(return_value={333: 1})
    monkeypatch.setattr(executors, "insert_fame_transactions", insert_tx_mock)
    monkeypatch.setattr(executors, "increment_user_fame_totals", inc_mock)

    with freeze_time(t0):
        await increment_users_fame(
            server_id=111,
            giver_id=222,
            receiver_ids=[333],
            source=FameSource.FAME_MENTION_COMMAND,
            source_id=999,
        )
        assert insert_tx_mock.await_args.kwargs["transactions"][0].idempotency_key == "mention_command:999"

        await decrement_users_fame(
            server_id=111,
            giver_id=222,
            receiver_ids=[333],
            source=FameSource.DEFAME_MENTION_COMMAND,
            source_id="888",
        )
        assert insert_tx_mock.await_args.kwargs["transactions"][0].idempotency_key == "mention_command:888"

        await increment_users_fame(
            server_id=111,
            giver_id=222,
            receiver_ids=[333],
            source=FameSource.FAME_RAISE_COMMAND,
            source_id=777,
        )
        assert insert_tx_mock.await_args.kwargs["transactions"][0].idempotency_key is None

    # Signed 64-bit BIGINT delta overflow in set_users_fame
    monkeypatch.setattr(executors, "overwrite_user_fame_totals", AsyncMock(return_value={333: MIN_BIGINT}))
    with pytest.raises(ValueError, match="BIGINT"):
        await set_users_fame(
            server_id=111,
            giver_id=222,
            fame_by_user_id={333: MAX_BIGINT},
            source=FameSource.FAME_SET_COMMAND,
        )
