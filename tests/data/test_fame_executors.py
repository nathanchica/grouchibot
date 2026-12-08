from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from data.fame.constants import FameCardAction, FameSource
from data.fame.executors import (
    count_server_fame_totals,
    delete_expired_fame_card_rows,
    increment_user_fame_totals,
    insert_fame_card,
    insert_fame_transactions,
    overwrite_user_fame_totals,
    select_fame_card,
    select_fame_deltas_for_users,
    select_fame_transaction_exists,
    select_server_fame_totals_page,
    select_user_fame_total,
)
from data.fame.models import FameCard, FameCardTarget, FameTransaction, UserFameTotal


def _compile_pg(statement: object) -> tuple[str, dict[str, object]]:
    compiled = statement.compile(dialect=postgresql.dialect())  # type: ignore[attr-defined]
    return " ".join(str(compiled).split()), dict(compiled.params)


def _mock_session() -> MagicMock:
    session = MagicMock(spec=AsyncSession)
    session.scalar = AsyncMock()
    session.scalars = AsyncMock()
    session.execute = AsyncMock()
    session.flush = AsyncMock()
    session.add = MagicMock()
    session.add_all = MagicMock()
    return session


async def test_select_user_fame_total_and_count_and_page():
    now = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    session = _mock_session()
    row = UserFameTotal(server_id=111, user_id=222, total_fame=7, last_famed_at=now)
    session.scalar.return_value = row

    assert await select_user_fame_total(session=session, server_id=111, user_id=222) is row
    total_statement = session.scalar.await_args.args[0]
    total_sql, total_params = _compile_pg(total_statement)
    assert "FROM user_fame_totals WHERE user_fame_totals.server_id =" in total_sql
    assert "AND user_fame_totals.user_id =" in total_sql
    assert total_statement._execution_options.get("populate_existing") is True
    assert list(total_params.values()) == [111, 222]

    session.scalar.reset_mock()
    session.scalar.return_value = None
    assert await count_server_fame_totals(session=session, server_id=111) == 0
    session.scalar.return_value = 42
    assert await count_server_fame_totals(session=session, server_id=111) == 42
    count_statement = session.scalar.await_args.args[0]
    count_sql, count_params = _compile_pg(count_statement)
    assert "SELECT count(*) AS count_1 FROM user_fame_totals WHERE user_fame_totals.server_id =" in count_sql
    assert list(count_params.values()) == [111]

    page_result = MagicMock()
    page_result.all.return_value = [(333, 12), (222, 12)]
    session.execute.return_value = page_result
    page = await select_server_fame_totals_page(session=session, server_id=111, offset=25, limit=10)
    assert page == [(333, 12), (222, 12)]
    page_statement = session.execute.await_args.args[0]
    page_sql, page_params = _compile_pg(page_statement)
    assert (
        "ORDER BY user_fame_totals.total_fame DESC, user_fame_totals.user_id ASC "
        "LIMIT %(param_1)s::INTEGER OFFSET %(param_2)s::INTEGER" in page_sql
    )
    assert page_params["param_1"] == 10
    assert page_params["param_2"] == 25


async def test_select_fame_deltas_for_users_and_transaction_exists():
    now = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    since = now - timedelta(days=7)
    session = _mock_session()

    assert (
        await select_fame_deltas_for_users(
            session=session,
            server_id=111,
            user_ids=[],
            since=since,
            until=now,
        )
        == {}
    )
    session.execute.assert_not_awaited()

    delta_result = MagicMock()
    delta_result.all.return_value = [(222, Decimal("5")), (333, Decimal("-2"))]
    session.execute.return_value = delta_result

    deltas = await select_fame_deltas_for_users(
        session=session,
        server_id=111,
        user_ids=[222, 333, 222],
        since=since,
        until=now,
    )
    assert deltas == {222: 5, 333: -2}
    assert all(type(val) is int for val in deltas.values())

    delta_statement = session.execute.await_args.args[0]
    delta_sql, delta_params = _compile_pg(delta_statement)
    assert "SELECT fame_transactions.receiver_id, sum(fame_transactions.amount) AS sum_1" in delta_sql
    assert "fame_transactions.timestamp >=" in delta_sql
    assert "fame_transactions.timestamp <=" in delta_sql
    assert "GROUP BY fame_transactions.receiver_id" in delta_sql
    assert delta_params["receiver_id_1"] == [222, 333]
    assert delta_params["timestamp_1"] == since
    assert delta_params["timestamp_2"] == now

    session.scalar.return_value = True
    assert (
        await select_fame_transaction_exists(
            session=session,
            server_id=111,
            idempotency_key="mention_command:999",
        )
        is True
    )
    exists_statement = session.scalar.await_args.args[0]
    exists_sql, exists_params = _compile_pg(exists_statement)
    assert "SELECT EXISTS (SELECT * FROM fame_transactions WHERE" in exists_sql
    assert "fame_transactions.idempotency_key =" in exists_sql
    assert list(exists_params.values()) == [111, "mention_command:999"]


async def test_select_and_insert_and_prune_fame_cards():
    now = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    card_id = uuid4()
    card = FameCard(
        card_id=card_id,
        server_id=111,
        actor_id=222,
        action=FameCardAction.RAISE,
        created_at=now,
        expires_at=now + timedelta(hours=24),
        targets=[FameCardTarget(card_id=card_id, target_id=333)],
    )
    session = _mock_session()
    session.scalar.return_value = card

    loaded = await select_fame_card(session=session, card_id=card_id, curr_time=now, include_expired=False)
    assert loaded is card
    active_statement = session.scalar.await_args.args[0]
    active_sql, active_params = _compile_pg(active_statement)
    assert "fame_cards.card_id =" in active_sql
    assert "fame_cards.expires_at >" in active_sql
    assert active_statement._execution_options.get("populate_existing") is True
    assert len(active_statement._with_options) == 1
    assert list(active_params.values()) == [card_id, now]

    session.scalar.reset_mock()
    session.scalar.return_value = card
    await select_fame_card(session=session, card_id=card_id, curr_time=now, include_expired=True)
    all_statement = session.scalar.await_args.args[0]
    all_sql, _ = _compile_pg(all_statement)
    assert "fame_cards.expires_at >" not in all_sql

    # insert_fame_card flushes then reloads with targets loaded
    events: list[str] = []
    session.add.side_effect = lambda obj: events.append("add")

    async def _record_flush() -> None:
        events.append("flush")

    reload_result = MagicMock()
    reload_result.scalar_one.return_value = card

    async def _record_execute(statement: object) -> MagicMock:
        events.append("execute")
        return reload_result

    session.flush.side_effect = _record_flush
    session.execute.side_effect = _record_execute

    persisted = await insert_fame_card(session=session, card=card)
    assert persisted is card
    assert events == ["add", "flush", "execute"]
    reload_statement = session.execute.await_args.args[0]
    assert reload_statement._execution_options.get("populate_existing") is True
    assert len(reload_statement._with_options) == 1

    session.execute.side_effect = None

    # delete_expired_fame_card_rows
    prune_result = MagicMock()
    prune_result.rowcount = 5
    session.execute.return_value = prune_result
    assert await delete_expired_fame_card_rows(session=session, curr_time=now) == 5
    prune_statement = session.execute.await_args.args[0]
    prune_sql, prune_params = _compile_pg(prune_statement)
    assert "DELETE FROM fame_cards WHERE fame_cards.expires_at <=" in prune_sql
    assert prune_statement._execution_options.get("synchronize_session") is False
    assert list(prune_params.values()) == [now]

    prune_result.rowcount = None
    assert await delete_expired_fame_card_rows(session=session, curr_time=now) == 0


async def test_insert_fame_transactions_and_increment_and_overwrite():
    now = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    session = _mock_session()

    await insert_fame_transactions(session=session, transactions=[])
    session.add_all.assert_not_called()
    session.flush.assert_not_awaited()

    tx = FameTransaction(
        server_id=111,
        giver_id=222,
        receiver_id=333,
        amount=1,
        source=FameSource.FAME_RAISE_COMMAND,
        timestamp=now,
    )
    events: list[str] = []
    session.add_all.side_effect = lambda rows: events.append(f"add_all:{len(rows)}")
    session.flush.side_effect = lambda: events.append("flush")
    await insert_fame_transactions(session=session, transactions=[tx])
    assert events == ["add_all:1", "flush"]

    # increment_user_fame_totals
    assert await increment_user_fame_totals(session=session, server_id=111, user_ids=[], delta=1, curr_time=now) == {}
    session.execute.assert_not_awaited()

    inc_result = MagicMock()
    inc_result.all.return_value = [(10, Decimal("5")), (30, Decimal("-1"))]
    session.execute.return_value = inc_result
    totals = await increment_user_fame_totals(
        session=session,
        server_id=111,
        user_ids=[30, 10, 30],
        delta=2,
        curr_time=now,
    )
    assert totals == {10: 5, 30: -1}
    assert all(type(val) is int for val in totals.values())
    increment_statement = session.execute.await_args.args[0]
    inc_sql, inc_params = _compile_pg(increment_statement)
    assert "ON CONFLICT (server_id, user_id) DO UPDATE SET" in inc_sql
    assert "total_fame = (user_fame_totals.total_fame + excluded.total_fame)" in inc_sql
    assert "last_famed_at = excluded.last_famed_at" in inc_sql
    assert "RETURNING user_fame_totals.user_id, user_fame_totals.total_fame" in inc_sql
    assert (inc_params["user_id_m0"], inc_params["user_id_m1"]) == (10, 30)

    # overwrite_user_fame_totals
    session.execute.reset_mock()
    assert (
        await overwrite_user_fame_totals(
            session=session,
            server_id=111,
            fame_by_user_id={},
            curr_time=now,
        )
        == {}
    )
    session.execute.assert_not_awaited()

    locked_result = MagicMock()
    locked_result.all.return_value = [(10, Decimal("4")), (30, Decimal("0"))]
    session.execute.side_effect = [MagicMock(), locked_result, MagicMock()]

    prior = await overwrite_user_fame_totals(
        session=session,
        server_id=111,
        fame_by_user_id={30: 100, 10: -5, 20: 7},
        curr_time=now,
    )
    assert prior == {10: 4, 20: 0, 30: 0}
    assert session.execute.await_count == 3

    seed_statement = session.execute.await_args_list[0].args[0]
    lock_statement = session.execute.await_args_list[1].args[0]
    overwrite_statement = session.execute.await_args_list[2].args[0]

    seed_sql, seed_params = _compile_pg(seed_statement)
    lock_sql, lock_params = _compile_pg(lock_statement)
    ow_sql, ow_params = _compile_pg(overwrite_statement)

    assert "ON CONFLICT (server_id, user_id) DO NOTHING" in seed_sql
    assert (seed_params["user_id_m0"], seed_params["user_id_m1"], seed_params["user_id_m2"]) == (10, 20, 30)
    assert "ORDER BY user_fame_totals.user_id ASC FOR UPDATE" in lock_sql
    assert lock_params["user_id_1"] == [10, 20, 30]
    assert "ON CONFLICT (server_id, user_id) DO UPDATE SET total_fame = excluded.total_fame" in ow_sql
    assert (ow_params["user_id_m0"], ow_params["user_id_m1"], ow_params["user_id_m2"]) == (10, 20, 30)
    assert (ow_params["total_fame_m0"], ow_params["total_fame_m1"], ow_params["total_fame_m2"]) == (-5, 7, 100)
