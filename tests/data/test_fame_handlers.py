from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta, timezone
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError

from data import client
from data.common.errors import DuplicateRecordError
from data.fame import executors
from data.fame.models import FameMessage, FameMessageTarget, UserFameTotal
from data.fame.mutations import (
    create_fame_message,
    decrement_users_fame,
    increment_users_fame,
    record_fame_message_reaction,
    set_users_fame,
)
from data.fame.queries import (
    get_fame_message,
    get_user_fame_total,
    get_user_fame_totals,
    has_fame_transaction,
)
from data.fame.validators import AdjustUsersFameInput
from domain.fame.constants import FameSource, FameTransactionType
from tests.data.helpers import FakePGError, await_kwargs
from utils.constants import MAX_BIGINT, MIN_BIGINT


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
    assert await get_user_fame_total(server_id=111, user_id=222) is total_row

    exists_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(executors, "select_fame_transaction_exists", exists_mock)
    assert await has_fame_transaction(server_id=111, idempotency_key="  mention_command:999 ") is True
    assert await_kwargs(exists_mock)["idempotency_key"] == "mention_command:999"

    count_mock = AsyncMock(return_value=5)
    page_mock = AsyncMock(return_value=[(222, 10), (333, 5)])
    deltas_mock = AsyncMock(return_value={222: 3})
    monkeypatch.setattr(executors, "count_server_fame_totals", count_mock)
    monkeypatch.setattr(executors, "select_server_fame_totals_page", page_mock)
    monkeypatch.setattr(executors, "select_fame_deltas_for_users", deltas_mock)

    board = await get_user_fame_totals(
        server_id=111,
        curr_time=t0,
        page=99,
        page_size=2,
        lookback=timedelta(days=7),
    )
    assert board.page == 2
    assert board.total_pages == 3
    assert board.total_count == 5
    assert [(e.user_id, e.total_fame, e.delta) for e in board.entries] == [(222, 10, 3), (333, 5, 0)]
    assert await_kwargs(page_mock)["offset"] == 4
    assert await_kwargs(deltas_mock)["since"] == t0 - timedelta(days=7)
    assert await_kwargs(deltas_mock)["until"] == t0

    # Empty board short-circuits without querying page/deltas
    count_mock.return_value = 0
    page_mock.reset_mock()
    empty = await get_user_fame_totals(server_id=111, curr_time=t0, page=5, page_size=10)
    assert empty.entries == ()
    assert (empty.page, empty.total_pages, empty.total_count) == (0, 1, 0)
    page_mock.assert_not_awaited()

    fame_message = FameMessage(
        message_id=999,
        server_id=111,
        channel_id=555,
        actor_id=222,
        reaction_emoji="👍",
        emoji_display="👍",
        join_count=0,
        created_at=t0,
        targets=[FameMessageTarget(message_id=999, target_id=333)],
    )
    msg_mock = AsyncMock(return_value=fame_message)
    monkeypatch.setattr(executors, "select_fame_message", msg_mock)
    assert await get_fame_message(message_id=999) is fame_message
    assert await_kwargs(msg_mock)["message_id"] == 999


async def test_increment_and_decrement_users_fame(monkeypatch: pytest.MonkeyPatch):
    t0 = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    insert_tx_mock = AsyncMock(return_value=None)
    inc_mock = AsyncMock(return_value={333: 4, 444: 1})
    monkeypatch.setattr(executors, "insert_fame_transactions", insert_tx_mock)
    monkeypatch.setattr(executors, "increment_user_fame_totals", inc_mock)

    res = await increment_users_fame(
        server_id=111,
        giver_id=222,
        receiver_ids=[333, 444, 333],
        amount=2,
        source=FameSource.FAME_MENTION_COMMAND,
        curr_time=t0,
        source_id=999,
        idempotency_key="mention_command:999",
    )
    assert res == {333: 4, 444: 1}
    txs = await_kwargs(insert_tx_mock)["transactions"]
    assert [tx.receiver_id for tx in txs] == [333, 444]
    assert all(tx.amount == 2 and tx.source == FameSource.FAME_MENTION_COMMAND and tx.timestamp == t0 for tx in txs)
    assert txs[0].source_id == "999"
    assert await_kwargs(inc_mock)["delta"] == 2
    assert await_kwargs(inc_mock)["curr_time"] == t0

    # Validator still coerces case-insensitive source strings when validated directly.
    parsed_str_source = AdjustUsersFameInput.model_validate(
        {
            "server_id": 111,
            "giver_id": 222,
            "receiver_ids": [333],
            "amount": 1,
            "sign": 1,
            "source": "fame_mention_command",
            "curr_time": t0,
        }
    )
    assert parsed_str_source.source == FameSource.FAME_MENTION_COMMAND

    inc_mock.return_value = {333: 3}
    dec_res = await decrement_users_fame(
        server_id=111,
        giver_id=222,
        receiver_ids=[333],
        source=FameSource.FAME_DROP_COMMAND,
        curr_time=t0,
    )
    assert dec_res == {333: 3}
    assert await_kwargs(inc_mock)["delta"] == -1
    assert await_kwargs(inc_mock)["curr_time"] == t0

    with pytest.raises(ValueError, match="giver_id"):
        await increment_users_fame(
            server_id=111,
            giver_id=222,
            receiver_ids=[222],
            source=FameSource.FAME_RAISE_COMMAND,
            curr_time=t0,
        )
    with pytest.raises(ValueError, match="greater than or equal to 1"):
        await decrement_users_fame(
            server_id=111,
            giver_id=222,
            receiver_ids=[333],
            amount=0,
            source=FameSource.FAME_DROP_COMMAND,
            curr_time=t0,
        )

    dup_orig = FakePGError(sqlstate="23505", constraint_name="uq_fame")
    insert_tx_mock.side_effect = IntegrityError("stmt", {}, dup_orig)
    with pytest.raises(DuplicateRecordError):
        await increment_users_fame(
            server_id=111,
            giver_id=222,
            receiver_ids=[333],
            source=FameSource.FAME_RAISE_COMMAND,
            curr_time=t0,
        )


async def test_set_users_fame_computes_audit_deltas(monkeypatch: pytest.MonkeyPatch):
    t0 = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    overwrite_mock = AsyncMock(return_value={333: 4})
    insert_tx_mock = AsyncMock(return_value=None)
    monkeypatch.setattr(executors, "overwrite_user_fame_totals", overwrite_mock)
    monkeypatch.setattr(executors, "insert_fame_transactions", insert_tx_mock)

    result = await set_users_fame(
        server_id=111,
        giver_id=222,
        fame_by_user_id={333: 10, 222: -3},
        source=FameSource.FAME_SET_COMMAND,
        curr_time=t0,
    )
    assert result == {333: 10, 222: -3}
    assert await_kwargs(overwrite_mock)["curr_time"] == t0
    txs = await_kwargs(insert_tx_mock)["transactions"]
    assert [(tx.receiver_id, tx.amount, tx.transaction_type, tx.timestamp) for tx in txs] == [
        (333, 6, FameTransactionType.ADMIN_OVERRIDE, t0),
        (222, -3, FameTransactionType.ADMIN_OVERRIDE, t0),
    ]

    duplicate_map: Any = {333: 1, "333": 2}
    with pytest.raises(ValueError, match="Duplicate"):
        await set_users_fame(
            server_id=111,
            giver_id=222,
            fame_by_user_id=duplicate_map,
            source=FameSource.FAME_SET_COMMAND,
            curr_time=t0,
        )
    with pytest.raises(ValueError, match="standard transactions"):
        await set_users_fame(
            server_id=111,
            giver_id=222,
            fame_by_user_id={222: 5},
            source=FameSource.FAME_SET_COMMAND,
            curr_time=t0,
            transaction_type=FameTransactionType.STANDARD,
        )


async def test_create_fame_message_and_record_reaction(monkeypatch: pytest.MonkeyPatch):
    t0 = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    insert_msg_mock = AsyncMock(side_effect=lambda *, session, fame_message: fame_message)
    monkeypatch.setattr(executors, "insert_fame_message", insert_msg_mock)

    created = await create_fame_message(
        message_id=999,
        server_id=111,
        channel_id=555,
        actor_id=222,
        target_ids=[222, 333, 444, 333],
        reaction_emoji="<:star:12345>",
        emoji_display="<:star:12345>",
        curr_time=t0,
        reply_message_id=1001,
    )
    assert created.message_id == 999
    assert created.reply_message_id == 1001
    assert created.server_id == 111
    assert created.channel_id == 555
    assert created.actor_id == 222
    assert created.reaction_emoji == "12345"
    assert created.emoji_display == "<:star:12345>"
    assert created.join_count == 0
    assert created.target_ids == [222, 333, 444]
    assert created.display_target_ids == [333, 444]
    assert created.created_at == t0

    created_no_reply = await create_fame_message(
        message_id=998,
        server_id=111,
        channel_id=555,
        actor_id=222,
        target_ids=[333],
        reaction_emoji="👍",
        emoji_display="👍",
        curr_time=t0,
        reply_message_id=None,
    )
    assert created_no_reply.reply_message_id is None

    with pytest.raises(ValidationError):
        await create_fame_message(
            message_id=998,
            server_id=111,
            channel_id=555,
            actor_id=222,
            target_ids=[333],
            reaction_emoji="👍",
            emoji_display="👍",
            curr_time=t0,
            reply_message_id=0,
        )

    with pytest.raises(ValidationError, match="target_ids must contain at least one target other than actor_id"):
        await create_fame_message(
            message_id=999,
            server_id=111,
            channel_id=555,
            actor_id=222,
            target_ids=[222],
            reaction_emoji="👍",
            emoji_display="👍",
            curr_time=t0,
        )

    # record_fame_message_reaction: missing message or wrong server returns None
    select_mock = AsyncMock(return_value=None)
    insert_tx_mock = AsyncMock(return_value=None)
    inc_totals_mock = AsyncMock(return_value={333: 1, 444: 1})
    inc_count_mock = AsyncMock(return_value=1)
    monkeypatch.setattr(executors, "select_fame_message", select_mock)
    monkeypatch.setattr(executors, "insert_fame_transactions", insert_tx_mock)
    monkeypatch.setattr(executors, "increment_user_fame_totals", inc_totals_mock)
    monkeypatch.setattr(executors, "increment_fame_message_join_count", inc_count_mock)

    assert await record_fame_message_reaction(message_id=999, server_id=111, giver_id=777, curr_time=t0) is None
    select_mock.return_value = created
    assert await record_fame_message_reaction(message_id=999, server_id=999, giver_id=777, curr_time=t0) is None

    # Original actor reaction returns applied=False without mutating
    actor_res = await record_fame_message_reaction(message_id=999, server_id=111, giver_id=222, curr_time=t0)
    assert actor_res is not None
    assert actor_res.applied is False
    assert actor_res.reply_message_id == 1001
    assert actor_res.receiver_ids == ()
    insert_tx_mock.assert_not_awaited()
    inc_count_mock.assert_not_awaited()

    # Bystander reaction awards all targets (including actor in party) and increments join_count
    bystander_res = await record_fame_message_reaction(message_id=999, server_id=111, giver_id=777, curr_time=t0)
    assert bystander_res is not None
    assert bystander_res.applied is True
    assert bystander_res.reply_message_id == 1001
    assert bystander_res.display_target_ids == (333, 444)
    assert bystander_res.receiver_ids == (222, 333, 444)
    assert bystander_res.join_count == 1
    txs = await_kwargs(insert_tx_mock)["transactions"]
    assert [(tx.giver_id, tx.receiver_id, tx.source, tx.source_id, tx.amount) for tx in txs] == [
        (777, 222, FameSource.FAME_REPLY_REACTION, "999", 1),
        (777, 333, FameSource.FAME_REPLY_REACTION, "999", 1),
        (777, 444, FameSource.FAME_REPLY_REACTION, "999", 1),
    ]
    inc_totals_mock.assert_awaited_once()
    inc_count_mock.assert_awaited_once()

    # Target self-skip on party message awards remaining targets (including actor)
    insert_tx_mock.reset_mock()
    inc_count_mock.return_value = 2
    target_res = await record_fame_message_reaction(message_id=999, server_id=111, giver_id=333, curr_time=t0)
    assert target_res is not None
    assert target_res.applied is True
    assert target_res.receiver_ids == (222, 444)
    assert target_res.join_count == 2

    # Sole-target self-reaction returns applied=False without mutating
    sole_msg = FameMessage(
        message_id=1000,
        server_id=111,
        channel_id=555,
        actor_id=222,
        reaction_emoji="👍",
        emoji_display="👍",
        join_count=0,
        created_at=t0,
        targets=[FameMessageTarget(message_id=1000, target_id=333)],
    )
    select_mock.return_value = sole_msg
    insert_tx_mock.reset_mock()
    sole_res = await record_fame_message_reaction(message_id=1000, server_id=111, giver_id=333, curr_time=t0)
    assert sole_res is not None
    assert sole_res.applied is False
    insert_tx_mock.assert_not_awaited()

    # Duplicate reaction raises DuplicateRecordError without incrementing join_count
    dup_orig = FakePGError(sqlstate="23505", constraint_name="uq_fame")
    insert_tx_mock.side_effect = IntegrityError("stmt", {}, dup_orig)
    inc_count_mock.reset_mock()
    with pytest.raises(DuplicateRecordError):
        await record_fame_message_reaction(message_id=1000, server_id=111, giver_id=777, curr_time=t0)
    inc_count_mock.assert_not_awaited()


async def test_set_users_fame_forwards_curr_time_consistently_across_executors(monkeypatch: pytest.MonkeyPatch):
    t1 = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    observed: list[datetime] = []

    async def _fake_overwrite(*, session, server_id, fame_by_user_id, curr_time):
        del session, server_id, fame_by_user_id
        observed.append(curr_time)
        return {333: 5}

    async def _fake_insert_tx(*, session, transactions):
        del session
        observed.extend(tx.timestamp for tx in transactions)

    monkeypatch.setattr(executors, "overwrite_user_fame_totals", AsyncMock(side_effect=_fake_overwrite))
    monkeypatch.setattr(executors, "insert_fame_transactions", AsyncMock(side_effect=_fake_insert_tx))

    result = await set_users_fame(
        server_id=111,
        giver_id=222,
        fame_by_user_id={333: 10},
        source=FameSource.FAME_SET_COMMAND,
        curr_time=t1,
    )

    assert result == {333: 10}
    assert observed == [t1, t1]


async def test_mention_source_auto_derives_idempotency_key_and_set_fame_checks_bigint_overflow(
    monkeypatch: pytest.MonkeyPatch,
):
    t0 = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    insert_tx_mock = AsyncMock(return_value=None)
    inc_mock = AsyncMock(return_value={333: 1})
    monkeypatch.setattr(executors, "insert_fame_transactions", insert_tx_mock)
    monkeypatch.setattr(executors, "increment_user_fame_totals", inc_mock)

    await increment_users_fame(
        server_id=111,
        giver_id=222,
        receiver_ids=[333],
        source=FameSource.FAME_MENTION_COMMAND,
        curr_time=t0,
        source_id=999,
    )
    assert await_kwargs(insert_tx_mock)["transactions"][0].idempotency_key == "mention_command:999"

    await decrement_users_fame(
        server_id=111,
        giver_id=222,
        receiver_ids=[333],
        source=FameSource.DEFAME_MENTION_COMMAND,
        curr_time=t0,
        source_id="888",
    )
    assert await_kwargs(insert_tx_mock)["transactions"][0].idempotency_key == "mention_command:888"

    await increment_users_fame(
        server_id=111,
        giver_id=222,
        receiver_ids=[333],
        source=FameSource.FAME_RAISE_COMMAND,
        curr_time=t0,
        source_id=777,
    )
    assert await_kwargs(insert_tx_mock)["transactions"][0].idempotency_key is None

    # Signed 64-bit BIGINT delta overflow in set_users_fame
    monkeypatch.setattr(executors, "overwrite_user_fame_totals", AsyncMock(return_value={333: MIN_BIGINT}))
    with pytest.raises(ValueError, match="BIGINT"):
        await set_users_fame(
            server_id=111,
            giver_id=222,
            fame_by_user_id={333: MAX_BIGINT},
            source=FameSource.FAME_SET_COMMAND,
            curr_time=t0,
        )


async def test_fame_validation_curr_time_and_error_translation(monkeypatch: pytest.MonkeyPatch):
    expected_utc = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    naive = datetime(2026, 12, 7, 12, 0, 0)
    pst = datetime(2026, 12, 7, 4, 0, 0, tzinfo=timezone(timedelta(hours=-8)))

    # Non-mapping fame_by_user_id raises Pydantic ValidationError (not raw TypeError)
    with pytest.raises(ValidationError):
        await set_users_fame(
            server_id=111,
            giver_id=222,
            fame_by_user_id=[1, 2],  # type: ignore[arg-type]
            source=FameSource.FAME_SET_COMMAND,
            curr_time=expected_utc,
        )

    # Empty page slice when count_server_fame_totals > 0 returns empty entries safely
    monkeypatch.setattr(executors, "count_server_fame_totals", AsyncMock(return_value=3))
    monkeypatch.setattr(executors, "select_server_fame_totals_page", AsyncMock(return_value=[]))
    deltas_mock = AsyncMock(return_value={})
    monkeypatch.setattr(executors, "select_fame_deltas_for_users", deltas_mock)
    empty_slice = await get_user_fame_totals(server_id=111, curr_time=naive, lookback=timedelta(days=1))
    assert empty_slice.entries == ()
    assert empty_slice.total_count == 3
    deltas_mock.assert_not_awaited()

    # Naive and non-UTC curr_time normalize cleanly across fame queries & mutations
    fame_message = FameMessage(
        message_id=999,
        server_id=111,
        channel_id=555,
        actor_id=222,
        reaction_emoji="👍",
        emoji_display="👍",
        join_count=0,
        created_at=expected_utc,
        targets=[FameMessageTarget(message_id=999, target_id=333)],
    )
    select_msg_mock = AsyncMock(return_value=fame_message)
    insert_msg_mock = AsyncMock(side_effect=lambda *, session, fame_message: fame_message)
    insert_tx_mock = AsyncMock(return_value=None)
    inc_mock = AsyncMock(return_value={333: 1})
    inc_count_mock = AsyncMock(return_value=1)
    overwrite_mock = AsyncMock(return_value={333: 0})
    monkeypatch.setattr(executors, "select_fame_message", select_msg_mock)
    monkeypatch.setattr(executors, "insert_fame_message", insert_msg_mock)
    monkeypatch.setattr(executors, "insert_fame_transactions", insert_tx_mock)
    monkeypatch.setattr(executors, "increment_user_fame_totals", inc_mock)
    monkeypatch.setattr(executors, "increment_fame_message_join_count", inc_count_mock)
    monkeypatch.setattr(executors, "overwrite_user_fame_totals", overwrite_mock)

    assert await get_fame_message(message_id=999) is fame_message

    await increment_users_fame(
        server_id=111,
        giver_id=222,
        receiver_ids=[333],
        source=FameSource.FAME_RAISE_COMMAND,
        curr_time=naive,
    )
    assert await_kwargs(insert_tx_mock)["transactions"][0].timestamp == expected_utc
    assert await_kwargs(inc_mock)["curr_time"] == expected_utc

    created_msg = await create_fame_message(
        message_id=999,
        server_id=111,
        channel_id=555,
        actor_id=222,
        target_ids=[333],
        reaction_emoji="👍",
        emoji_display="👍",
        curr_time=pst,
    )
    assert created_msg.created_at == expected_utc

    reaction_res = await record_fame_message_reaction(
        message_id=999,
        server_id=111,
        giver_id=777,
        curr_time=pst,
    )
    assert reaction_res is not None
    assert await_kwargs(insert_tx_mock)["transactions"][0].timestamp == expected_utc
    assert await_kwargs(inc_mock)["curr_time"] == expected_utc

    # Invalid curr_time raises ValidationError
    for bad_call in (
        lambda: get_user_fame_totals(server_id=111, curr_time="bad"),  # type: ignore[arg-type]
        lambda: increment_users_fame(
            server_id=111,
            giver_id=222,
            receiver_ids=[333],
            source=FameSource.FAME_RAISE_COMMAND,
            curr_time="bad",  # type: ignore[arg-type]
        ),
        lambda: set_users_fame(
            server_id=111,
            giver_id=222,
            fame_by_user_id={333: 1},
            source=FameSource.FAME_SET_COMMAND,
            curr_time="bad",  # type: ignore[arg-type]
        ),
        lambda: create_fame_message(
            message_id=999,
            server_id=111,
            channel_id=555,
            actor_id=222,
            target_ids=[333],
            reaction_emoji="👍",
            emoji_display="👍",
            curr_time="bad",  # type: ignore[arg-type]
        ),
        lambda: record_fame_message_reaction(
            message_id=999,
            server_id=111,
            giver_id=777,
            curr_time="bad",  # type: ignore[arg-type]
        ),
    ):
        with pytest.raises(ValidationError):
            await bad_call()

    # Unique violation translations for set_users_fame and create_fame_message
    dup_orig = FakePGError(sqlstate="23505", constraint_name="uq_fame")
    insert_tx_mock.side_effect = IntegrityError("stmt", {}, dup_orig)
    with pytest.raises(DuplicateRecordError):
        await set_users_fame(
            server_id=111,
            giver_id=222,
            fame_by_user_id={333: 5},
            source=FameSource.FAME_SET_COMMAND,
            curr_time=expected_utc,
        )

    insert_msg_mock.side_effect = IntegrityError("stmt", {}, dup_orig)
    with pytest.raises(DuplicateRecordError):
        await create_fame_message(
            message_id=999,
            server_id=111,
            channel_id=555,
            actor_id=222,
            target_ids=[333],
            reaction_emoji="👍",
            emoji_display="👍",
            curr_time=expected_utc,
        )
