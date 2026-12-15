import logging
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from psycopg import errors as psycopg_errors
from sqlalchemy.exc import IntegrityError, NoResultFound, OperationalError, ProgrammingError

from data import client
from data.common import retry
from data.common.errors import is_database_error
from data.fame import executors as fame_executors
from data.fame.constants import FameSource
from data.fame.mutation_handlers import handle_adjust_users_fame, handle_create_fame_message
from data.party import executors as party_executors
from data.party.constants import PartyCategory
from data.party.models import Party
from data.party.mutation_handlers import (
    handle_create_party,
    handle_move_party_member,
    handle_update_party,
)
from data.server_config import executors as config_executors
from data.server_config.cache import clear_server_config_cache
from data.server_config.constants import DEFAULT_EMBED_COLOR
from data.server_config.models import ServerConfig
from data.server_config.mutation_handlers import handle_delete_server_config, handle_update_server_config
from data.server_config.query_handlers import handle_get_server_config
from data.timeout import executors as timeout_executors
from data.timeout.cache import clear_user_timeout_cache
from data.timeout.models import UserTimeout
from data.timeout.mutation_handlers import (
    handle_delete_expired_user_timeouts,
    handle_delete_user_timeout,
    handle_update_user_timeout,
)
from data.timeout.query_handlers import handle_get_user_timeout


def _pg_operational_error(sqlstate: str | None = None, message: str = "transient") -> OperationalError:
    orig = Exception(message) if sqlstate is None else SimpleNamespace(sqlstate=sqlstate)
    return OperationalError("SELECT 1", {}, orig)  # type: ignore[arg-type]


@pytest.fixture(autouse=True)
def _zero_retry_backoff(monkeypatch):
    monkeypatch.setattr(retry, "DEFAULT_DB_RETRY_INITIAL_WAIT_SECONDS", 0.0)
    monkeypatch.setattr(retry, "DEFAULT_DB_RETRY_MAX_WAIT_SECONDS", 0.0)
    monkeypatch.setattr(retry, "DEFAULT_DB_RETRY_JITTER_SECONDS", 0.0)


@pytest.fixture(autouse=True)
def _reset_caches():
    clear_server_config_cache()
    clear_user_timeout_cache()
    yield
    clear_server_config_cache()
    clear_user_timeout_cache()


async def test_run_read_retries_transient_errors_and_succeeds(monkeypatch):
    sessions: list[MagicMock] = []
    attempts = 0

    @asynccontextmanager
    async def fake_get_session():
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise _pg_operational_error("08006")
        session = MagicMock()
        sessions.append(session)
        yield session

    monkeypatch.setattr(client, "get_session", fake_get_session)

    async def _op(session):
        if len(sessions) == 1:
            raise ConnectionResetError("dropped during query")
        return "ok"

    result = await retry.run_read(_op)
    assert result == "ok"
    assert attempts == 3
    assert len(sessions) == 2


async def test_run_read_exhausts_attempts_and_skips_non_retryable(monkeypatch):
    read_attempts = 0

    @asynccontextmanager
    async def failing_session():
        nonlocal read_attempts
        read_attempts += 1
        yield MagicMock()

    monkeypatch.setattr(client, "get_session", failing_session)

    async def always_transient(_session):
        raise _pg_operational_error("57P03")

    with pytest.raises(OperationalError):
        await retry.run_read(always_transient)
    assert read_attempts == retry.DEFAULT_DB_RETRY_MAX_ATTEMPTS

    for non_retryable in (
        client.DatabaseNotInitializedError("not ready"),
        IntegrityError("stmt", {}, SimpleNamespace(sqlstate="23505")),  # type: ignore[arg-type]
        ProgrammingError("stmt", {}, SimpleNamespace(sqlstate="42P01")),  # type: ignore[arg-type]
        TimeoutError("timed out"),
        ValueError("invalid"),
    ):
        non_retry_attempts = 0

        @asynccontextmanager
        async def once_session():
            nonlocal non_retry_attempts
            non_retry_attempts += 1
            yield MagicMock()

        monkeypatch.setattr(client, "get_session", once_session)

        async def _fail(_session, err=non_retryable):
            raise err

        with pytest.raises(type(non_retryable)):
            await retry.run_read(_fail)
        assert non_retry_attempts == 1


@pytest.mark.parametrize(
    ("idempotent", "fail_phase", "error_factory", "expected_attempts", "should_succeed"),
    [
        (False, "enter", lambda: _pg_operational_error("08006"), 2, True),
        (False, "body", lambda: ConnectionResetError("reset"), 2, True),
        (False, "body", lambda: _pg_operational_error("40P01"), 2, True),
        (False, "exit", lambda: _pg_operational_error("40001"), 2, True),
        (False, "exit", lambda: _pg_operational_error("40P01"), 2, True),
        (False, "exit", lambda: ConnectionResetError("lost on commit"), 1, False),
        (False, "exit", lambda: _pg_operational_error("08006"), 1, False),
        (True, "exit", lambda: ConnectionResetError("lost on commit"), 2, True),
        (True, "exit", lambda: _pg_operational_error("57P01"), 2, True),
    ],
)
async def test_run_transaction_commit_phase_and_idempotency_matrix(
    monkeypatch,
    idempotent: bool,
    fail_phase: str,
    error_factory,
    expected_attempts: int,
    should_succeed: bool,
):
    attempts = 0

    @asynccontextmanager
    async def fake_get_transaction():
        nonlocal attempts
        attempts += 1
        should_fail = attempts == 1
        if should_fail and fail_phase == "enter":
            raise error_factory()
        yield MagicMock()
        if should_fail and fail_phase == "exit":
            raise error_factory()

    monkeypatch.setattr(client, "get_transaction", fake_get_transaction)

    async def _op(_session):
        if attempts == 1 and fail_phase == "body":
            raise error_factory()
        return "committed"

    if should_succeed:
        assert await retry.run_transaction(_op, idempotent=idempotent) == "committed"
    else:
        with pytest.raises(type(error_factory())):
            await retry.run_transaction(_op, idempotent=idempotent)

    assert attempts == expected_attempts


async def test_retry_config_validation():
    async def _noop(_session):
        return None

    with pytest.raises(ValueError, match="max_attempts"):
        await retry.run_read(_noop, max_attempts=0)
    with pytest.raises(ValueError, match="max_attempts"):
        await retry.run_read(_noop, max_attempts=True)
    with pytest.raises(ValueError, match="max_attempts"):
        await retry.run_read(_noop, max_attempts=1.5)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="initial_wait_seconds"):
        await retry.run_read(_noop, initial_wait_seconds=-0.1)
    with pytest.raises(ValueError, match="initial_wait_seconds"):
        await retry.run_read(_noop, initial_wait_seconds=True)
    with pytest.raises(ValueError, match="initial_wait_seconds"):
        await retry.run_read(_noop, initial_wait_seconds=float("nan"))
    with pytest.raises(ValueError, match="max_wait_seconds"):
        await retry.run_transaction(_noop, initial_wait_seconds=1.0, max_wait_seconds=0.5)
    with pytest.raises(ValueError, match="max_wait_seconds"):
        await retry.run_transaction(_noop, max_wait_seconds=float("inf"))
    with pytest.raises(ValueError, match="jitter_seconds"):
        await retry.run_transaction(_noop, jitter_seconds=-0.01)
    with pytest.raises(ValueError, match="jitter_seconds"):
        await retry.run_transaction(_noop, jitter_seconds=False)
    with pytest.raises(ValueError, match="jitter_seconds"):
        await retry.run_transaction(_noop, jitter_seconds=float("nan"))


async def test_run_transaction_resets_commit_started_across_attempts(monkeypatch):
    attempts = 0

    @asynccontextmanager
    async def fake_get_transaction():
        nonlocal attempts
        attempts += 1
        yield MagicMock()
        if attempts == 1:
            raise _pg_operational_error("40001")

    monkeypatch.setattr(client, "get_transaction", fake_get_transaction)

    async def _op(_session):
        if attempts == 2:
            raise _pg_operational_error("08006")
        return "ok"

    assert await retry.run_transaction(_op, idempotent=False) == "ok"
    assert attempts == 3


async def test_config_and_timeout_handlers_retry_policies(monkeypatch):
    curr_time = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    read_attempts = 0

    @asynccontextmanager
    async def flaky_read_session():
        nonlocal read_attempts
        read_attempts += 1
        yield MagicMock()

    async def fake_select_config(*, session, server_id):
        del session
        if read_attempts == 1:
            raise _pg_operational_error("08006")
        return ServerConfig(server_id=server_id, embed_color=DEFAULT_EMBED_COLOR, roles=[])

    monkeypatch.setattr(client, "get_session", flaky_read_session)
    monkeypatch.setattr(config_executors, "select_server_config", fake_select_config)

    cfg = await handle_get_server_config(server_id=1001, use_cache=False)
    assert cfg.server_id == 1001
    assert read_attempts == 2

    # Idempotent mutation (handle_update_server_config) retries commit-phase connection drop.
    config_tx_attempts = 0

    @asynccontextmanager
    async def flaky_commit_tx():
        nonlocal config_tx_attempts
        config_tx_attempts += 1
        session = MagicMock()
        yield session
        if config_tx_attempts == 1:
            raise ConnectionResetError("commit drop")

    async def fake_upsert_config(*, session, server_id, curr_time, **_kwargs):
        del session
        return ServerConfig(server_id=server_id, embed_color=DEFAULT_EMBED_COLOR, created_at=curr_time, roles=[])

    monkeypatch.setattr(client, "get_transaction", flaky_commit_tx)
    monkeypatch.setattr(config_executors, "upsert_server_config_row", fake_upsert_config)

    updated_cfg = await handle_update_server_config(server_id=1002, curr_time=curr_time)
    assert updated_cfg.server_id == 1002
    assert config_tx_attempts == 2

    # Missing post-write reload raises NoResultFound (not AssertionError).
    async def fake_sync_roles(**_kwargs):
        return None

    async def fake_select_missing(*, session, server_id):
        del session, server_id
        return None

    monkeypatch.setattr(config_executors, "sync_server_config_roles", fake_sync_roles)
    monkeypatch.setattr(config_executors, "select_server_config", fake_select_missing)

    with pytest.raises(NoResultFound) as exc_info:
        await handle_update_server_config(server_id=1002, curr_time=curr_time, admin_role_ids=[11])
    assert is_database_error(exc=exc_info.value)

    # Timeout upsert retries commit-phase drop (idempotent=True), while delete does not (idempotent=False).
    timeout_upsert_attempts = 0

    @asynccontextmanager
    async def timeout_upsert_tx():
        nonlocal timeout_upsert_attempts
        timeout_upsert_attempts += 1
        yield MagicMock()
        if timeout_upsert_attempts == 1:
            raise ConnectionResetError("commit drop")

    async def fake_upsert_timeout(*, session, server_id, user_id, moderator_id, expires_at, curr_time):
        del session
        return UserTimeout(
            server_id=server_id,
            user_id=user_id,
            moderator_id=moderator_id,
            expires_at=expires_at,
            created_at=curr_time,
        )

    monkeypatch.setattr(client, "get_transaction", timeout_upsert_tx)
    monkeypatch.setattr(timeout_executors, "upsert_user_timeout_row", fake_upsert_timeout)
    saved_timeout = await handle_update_user_timeout(
        server_id=1003,
        user_id=2001,
        moderator_id=3001,
        expires_at=curr_time + timedelta(minutes=5),
        curr_time=curr_time,
    )
    assert saved_timeout.user_id == 2001
    assert timeout_upsert_attempts == 2

    delete_attempts = 0

    @asynccontextmanager
    async def timeout_delete_tx():
        nonlocal delete_attempts
        delete_attempts += 1
        yield MagicMock()
        raise ConnectionResetError("commit drop")

    async def fake_delete_timeout(**_kwargs):
        return None

    monkeypatch.setattr(client, "get_transaction", timeout_delete_tx)
    monkeypatch.setattr(timeout_executors, "delete_user_timeout_row", fake_delete_timeout)
    with pytest.raises(ConnectionResetError):
        await handle_delete_user_timeout(server_id=1003, user_id=2001, curr_time=curr_time)
    assert delete_attempts == 1


async def test_fame_and_party_handlers_recreate_orm_instances_on_retry(monkeypatch):
    curr_time = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)

    # Fame adjustment reconstructs FameTransaction instances cleanly across attempts.
    seen_tx_batches: list[list[object]] = []
    fame_attempts = 0

    @asynccontextmanager
    async def flaky_tx():
        yield MagicMock()

    async def fake_insert_fame_transactions(*, session, transactions):
        nonlocal fame_attempts
        del session
        fame_attempts += 1
        seen_tx_batches.append(list(transactions))
        if fame_attempts == 1:
            raise _pg_operational_error("40P01")

    async def fake_increment_fame(*, session, server_id, user_ids, delta, curr_time):
        del session, server_id, curr_time
        return dict.fromkeys(user_ids, delta)

    monkeypatch.setattr(client, "get_transaction", flaky_tx)
    monkeypatch.setattr(fame_executors, "insert_fame_transactions", fake_insert_fame_transactions)
    monkeypatch.setattr(fame_executors, "increment_user_fame_totals", fake_increment_fame)

    totals = await handle_adjust_users_fame(
        server_id=1,
        giver_id=2,
        receiver_ids=[3, 4],
        amount=1,
        sign=1,
        source=FameSource.FAME_RAISE_COMMAND,
        curr_time=curr_time,
    )
    assert totals == {3: 1, 4: 1}
    assert len(seen_tx_batches) == 2
    assert seen_tx_batches[0][0] is not seen_tx_batches[1][0]

    # FameMessage reconstructs FameMessage cleanly with the same resolved message_id across retries.
    seen_messages = []
    msg_attempts = 0

    async def fake_insert_message(*, session, fame_message):
        nonlocal msg_attempts
        del session
        msg_attempts += 1
        seen_messages.append(fame_message)
        if msg_attempts == 1:
            raise _pg_operational_error("40001")
        return fame_message

    monkeypatch.setattr(fame_executors, "insert_fame_message", fake_insert_message)
    fame_msg = await handle_create_fame_message(
        message_id=999,
        server_id=1,
        channel_id=555,
        actor_id=2,
        target_ids=[3],
        reaction_emoji="👍",
        emoji_display="👍",
        curr_time=curr_time,
    )
    assert len(seen_messages) == 2
    assert seen_messages[0] is not seen_messages[1]
    assert seen_messages[0].message_id == seen_messages[1].message_id == fame_msg.message_id

    # Party creation reconstructs Party instance cleanly on retry with identical party_id.
    seen_parties = []
    party_attempts = 0

    async def fake_insert_party(*, session, party):
        nonlocal party_attempts
        del session
        party_attempts += 1
        seen_parties.append(party)
        if party_attempts == 1:
            raise _pg_operational_error("40001")
        return party

    monkeypatch.setattr(party_executors, "insert_party", fake_insert_party)
    created_party = await handle_create_party(
        server_id=1,
        name="Raiders",
        alias="raiders",
        category=PartyCategory.TRAINING,
        creator_id=42,
        curr_time=curr_time,
    )
    assert len(seen_parties) == 2
    assert seen_parties[0] is not seen_parties[1]
    assert seen_parties[0].id == seen_parties[1].id == created_party.id


async def test_party_missing_post_write_reload_raises_no_result_found(monkeypatch):
    curr_time = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    pid_a = uuid4()
    pid_b = uuid4()
    party_a = Party(id=pid_a, server_id=1, name="Alpha", alias="alpha", category=PartyCategory.TRAINING, created_by=10)
    party_b = Party(id=pid_b, server_id=1, name="Beta", alias="beta", category=PartyCategory.TRAINING, created_by=10)

    @asynccontextmanager
    async def tx():
        yield MagicMock()

    async def fake_lock_one(**_kwargs):
        return party_a

    async def fake_delete_expired(**_kwargs):
        return ()

    async def fake_update_row(**_kwargs):
        return True

    async def fake_select_none(**_kwargs):
        return None

    monkeypatch.setattr(client, "get_transaction", tx)
    monkeypatch.setattr(party_executors, "lock_party_for_update", fake_lock_one)
    monkeypatch.setattr(party_executors, "delete_expired_party_member_rows", fake_delete_expired)
    monkeypatch.setattr(party_executors, "update_party_row", fake_update_row)
    monkeypatch.setattr(party_executors, "select_party", fake_select_none)

    with pytest.raises(NoResultFound):
        await handle_update_party(party_id=pid_a, server_id=1, curr_time=curr_time, name="Alpha 2")

    async def fake_lock_two(**_kwargs):
        return {pid_a: party_a, pid_b: party_b}

    async def fake_insert_members(**_kwargs):
        return None

    async def fake_touch(**_kwargs):
        return None

    monkeypatch.setattr(party_executors, "lock_parties_for_update", fake_lock_two)
    monkeypatch.setattr(party_executors, "insert_party_member_rows", fake_insert_members)
    monkeypatch.setattr(party_executors, "touch_party_updated_at", fake_touch)

    with pytest.raises(NoResultFound):
        await handle_move_party_member(
            from_party_id=pid_a, to_party_id=pid_b, server_id=1, user_id=77, curr_time=curr_time
        )


async def test_cached_reads_retry_on_cache_miss_and_cache_result(monkeypatch):
    curr_time = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    config_attempts = 0
    timeout_attempts = 0

    @asynccontextmanager
    async def fake_session():
        yield MagicMock()

    async def flaky_select_config(*, session, server_id):
        del session
        nonlocal config_attempts
        config_attempts += 1
        if config_attempts == 1:
            raise _pg_operational_error("08006")
        return ServerConfig(server_id=server_id, embed_color=DEFAULT_EMBED_COLOR, roles=[])

    async def flaky_select_timeouts(*, session, server_id, curr_time, include_expired):
        del session, include_expired
        nonlocal timeout_attempts
        timeout_attempts += 1
        if timeout_attempts == 1:
            raise _pg_operational_error("57P03")
        return [
            UserTimeout(
                server_id=server_id,
                user_id=2001,
                moderator_id=3001,
                created_at=curr_time,
                expires_at=curr_time + timedelta(minutes=10),
            )
        ]

    monkeypatch.setattr(client, "get_session", fake_session)
    monkeypatch.setattr(config_executors, "select_server_config", flaky_select_config)
    monkeypatch.setattr(timeout_executors, "select_server_timeouts", flaky_select_timeouts)

    cfg1 = await handle_get_server_config(server_id=5001, use_cache=True)
    cfg2 = await handle_get_server_config(server_id=5001, use_cache=True)
    assert cfg1.server_id == cfg2.server_id == 5001
    assert cfg1 is not cfg2
    assert config_attempts == 2

    t1 = await handle_get_user_timeout(server_id=5001, user_id=2001, curr_time=curr_time, use_cache=True)
    t2 = await handle_get_user_timeout(server_id=5001, user_id=2001, curr_time=curr_time, use_cache=True)
    assert t1 is not None and t2 is not None
    assert t1.user_id == t2.user_id == 2001
    assert t1 is not t2
    assert timeout_attempts == 2


async def test_retry_logs_handler_name_and_omits_sql_parameters(monkeypatch, caplog):
    curr_time = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    pid = uuid4()
    party = Party(id=pid, server_id=1, name="Alpha", alias="alpha", category=PartyCategory.TRAINING, created_by=10)
    attempts = 0

    @asynccontextmanager
    async def tx():
        yield MagicMock()

    async def flaky_lock(*, session, party_id, server_id):
        del session, party_id, server_id
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            orig = psycopg_errors.DeadlockDetected("deadlock detected; DETAIL: sensitive_driver_detail")
            raise OperationalError(
                "SELECT * FROM parties WHERE server_id = %(secret_param)s",
                {"secret_param": "sensitive_bound_value"},
                orig,
            )
        return party

    async def fake_delete_expired(**_kwargs):
        return ()

    async def fake_update_row(**_kwargs):
        return party

    async def fake_select_party(**_kwargs):
        return party

    monkeypatch.setattr(client, "get_transaction", tx)
    monkeypatch.setattr(party_executors, "lock_party_for_update", flaky_lock)
    monkeypatch.setattr(party_executors, "delete_expired_party_member_rows", fake_delete_expired)
    monkeypatch.setattr(party_executors, "update_party_row", fake_update_row)
    monkeypatch.setattr(party_executors, "select_party", fake_select_party)

    with caplog.at_level(logging.WARNING, logger="grouchibot.data.retry"):
        result = await handle_update_party(party_id=pid, server_id=1, curr_time=curr_time, name="Alpha 2")

    assert result is not None
    assert result.party is party
    assert attempts == 2

    retry_records = [r for r in caplog.records if r.name == "grouchibot.data.retry"]
    assert len(retry_records) == 1
    msg = retry_records[0].getMessage()
    assert "handle_update_party" in msg
    assert f"attempt 1/{retry.DEFAULT_DB_RETRY_MAX_ATTEMPTS}" in msg
    assert "OperationalError" in msg
    assert "orig=DeadlockDetected" in msg
    assert "sqlstate=40P01" in msg
    assert "<unknown>" not in msg
    assert "sensitive_bound_value" not in msg
    assert "sensitive_driver_detail" not in msg
    assert "[SQL:" not in msg
    assert "[parameters:" not in msg


async def test_config_and_timeout_mutations_invalidate_cache_on_commit_error(monkeypatch):
    curr_time = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    config_reads = 0
    timeout_reads = 0
    fail_commit = True

    @asynccontextmanager
    async def fake_session():
        yield MagicMock()

    @asynccontextmanager
    async def commit_error_tx():
        yield MagicMock()
        if fail_commit:
            raise ConnectionResetError("commit ack dropped")

    async def fake_select_config(*, session, server_id):
        del session
        nonlocal config_reads
        config_reads += 1
        return ServerConfig(server_id=server_id, embed_color=DEFAULT_EMBED_COLOR, roles=[])

    async def fake_delete_config(*, session, server_id):
        del session, server_id
        return None

    async def fake_select_timeouts(*, session, server_id, curr_time, include_expired):
        del session, include_expired
        nonlocal timeout_reads
        timeout_reads += 1
        return [
            UserTimeout(
                server_id=server_id,
                user_id=2001,
                moderator_id=3001,
                created_at=curr_time,
                expires_at=curr_time + timedelta(minutes=10),
            )
        ]

    async def fake_delete_timeout(**_kwargs):
        return None

    prune_count = 0

    async def fake_prune_timeouts(**_kwargs):
        return prune_count

    monkeypatch.setattr(client, "get_session", fake_session)
    monkeypatch.setattr(client, "get_transaction", commit_error_tx)
    monkeypatch.setattr(config_executors, "select_server_config", fake_select_config)
    monkeypatch.setattr(config_executors, "delete_server_config_row", fake_delete_config)
    monkeypatch.setattr(timeout_executors, "select_server_timeouts", fake_select_timeouts)
    monkeypatch.setattr(timeout_executors, "delete_user_timeout_row", fake_delete_timeout)
    monkeypatch.setattr(timeout_executors, "delete_expired_user_timeout_rows", fake_prune_timeouts)

    # Config cache is invalidated even when commit raises.
    await handle_get_server_config(server_id=7001, use_cache=True)
    assert config_reads == 1
    with pytest.raises(ConnectionResetError):
        await handle_delete_server_config(server_id=7001)
    await handle_get_server_config(server_id=7001, use_cache=True)
    assert config_reads == 2

    # Timeout cache is invalidated even when delete commit raises.
    await handle_get_user_timeout(server_id=7001, user_id=2001, curr_time=curr_time, use_cache=True)
    assert timeout_reads == 1
    with pytest.raises(ConnectionResetError):
        await handle_delete_user_timeout(server_id=7001, user_id=2001, curr_time=curr_time)
    await handle_get_user_timeout(server_id=7001, user_id=2001, curr_time=curr_time, use_cache=True)
    assert timeout_reads == 2

    # Expired prune returning 0 preserves cache, while commit error clears cache.
    fail_commit = False
    prune_count = 0
    assert await handle_delete_expired_user_timeouts(curr_time=curr_time) == 0
    await handle_get_user_timeout(server_id=7001, user_id=2001, curr_time=curr_time, use_cache=True)
    assert timeout_reads == 2

    fail_commit = True
    with pytest.raises(ConnectionResetError):
        await handle_delete_expired_user_timeouts(curr_time=curr_time)
    await handle_get_user_timeout(server_id=7001, user_id=2001, curr_time=curr_time, use_cache=True)
    assert timeout_reads == 3


async def test_run_with_retry_records_operations_attempts_recovered_and_exhausted_metrics():
    from unittest.mock import AsyncMock

    from data.metrics.constants import MetricName, MetricUserType
    from data.metrics.types import FlushUsageMetricsResult
    from utils.metrics import MetricsCollector, set_metrics_collector

    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    flush_mock = AsyncMock(return_value=FlushUsageMetricsResult(0, 0))
    collector = MetricsCollector(flush_fn=flush_mock, now_fn=lambda: t0)
    set_metrics_collector(collector)

    # 1 operation that fails twice and recovers on attempt 3
    attempts = 0

    async def _recover_on_third() -> str:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise TimeoutError("transient")
        return "ok"

    assert (
        await retry.run_with_retry(
            _recover_on_third,
            should_retry=lambda exc: isinstance(exc, TimeoutError),
            max_attempts=4,
            initial_wait_seconds=0.0,
            max_wait_seconds=0.0,
            jitter_seconds=0.0,
        )
        == "ok"
    )

    # 1 operation that exhausts all 2 attempts
    async def _always_fail() -> str:
        raise TimeoutError("still down")

    with pytest.raises(TimeoutError):
        await retry.run_with_retry(
            _always_fail,
            should_retry=lambda exc: isinstance(exc, TimeoutError),
            max_attempts=2,
            initial_wait_seconds=0.0,
            max_wait_seconds=0.0,
            jitter_seconds=0.0,
        )

    await collector.flush_once()
    counters, _, _ = flush_mock.await_args.args
    counter_map = {c.metric_key: (c.delta, c.user_type) for c in counters}
    assert counter_map[MetricName.DB_RETRY_OPERATIONS] == (2, MetricUserType.SYSTEM)
    assert counter_map[MetricName.DB_RETRY_ATTEMPTED] == (3, MetricUserType.SYSTEM)
    assert counter_map[MetricName.DB_RETRY_RECOVERED] == (1, MetricUserType.SYSTEM)
    assert counter_map[MetricName.DB_RETRY_EXHAUSTED] == (1, MetricUserType.SYSTEM)


async def test_run_with_retry_skips_exhausted_on_early_or_final_non_retryable_and_tags_commit_ambiguity(monkeypatch):
    from unittest.mock import AsyncMock

    from data.common.errors import is_commit_ambiguous_error
    from data.metrics.constants import MetricName, MetricUserType
    from data.metrics.types import FlushUsageMetricsResult
    from utils.metrics import MetricsCollector, set_metrics_collector

    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    flush_mock = AsyncMock(return_value=FlushUsageMetricsResult(0, 0))
    collector = MetricsCollector(flush_fn=flush_mock, now_fn=lambda: t0)
    set_metrics_collector(collector)

    # Attempt 1 fails with retryable TimeoutError, Attempt 2 fails with non-retryable ValueError
    # (tested for both max_attempts=4 and max_attempts=2) -> neither should increment DB_RETRY_EXHAUSTED.
    for max_attempts in (4, 2):
        call_count = 0

        async def _retry_then_non_retryable() -> str:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise TimeoutError("transient")
            raise ValueError("non-retryable")

        with pytest.raises(ValueError, match="non-retryable"):
            await retry.run_with_retry(
                _retry_then_non_retryable,
                should_retry=lambda exc: isinstance(exc, TimeoutError),
                max_attempts=max_attempts,
                initial_wait_seconds=0.0,
                max_wait_seconds=0.0,
                jitter_seconds=0.0,
            )

    await collector.flush_once()
    counters, _, _ = flush_mock.await_args.args
    counter_map = {c.metric_key: (c.delta, c.user_type) for c in counters}
    assert counter_map[MetricName.DB_RETRY_OPERATIONS] == (2, MetricUserType.SYSTEM)
    assert counter_map[MetricName.DB_RETRY_ATTEMPTED] == (2, MetricUserType.SYSTEM)
    assert MetricName.DB_RETRY_EXHAUSTED not in counter_map

    # Commit-phase ConnectionResetError is marked commit-ambiguous; pre-commit drop and definite 40001 rollback are not.
    fail_phase = "exit"
    err_mode = "reset"

    @asynccontextmanager
    async def tx_with_controlled_failure():
        if fail_phase == "enter":
            raise ConnectionResetError("pre-commit drop")
        yield MagicMock()
        if fail_phase == "exit":
            if err_mode == "reset":
                raise ConnectionResetError("commit ack lost")
            raise _pg_operational_error("40001")

    monkeypatch.setattr(client, "get_transaction", tx_with_controlled_failure)

    async def _noop_tx(_session):
        return "ok"

    with pytest.raises(ConnectionResetError) as commit_exc_info:
        await retry.run_transaction(_noop_tx, idempotent=False)
    assert is_commit_ambiguous_error(exc=commit_exc_info.value) is True

    fail_phase = "enter"
    with pytest.raises(ConnectionResetError) as pre_exc_info:
        await retry.run_transaction(_noop_tx, idempotent=False, max_attempts=1)
    assert is_commit_ambiguous_error(exc=pre_exc_info.value) is False

    fail_phase = "exit"
    err_mode = "serialization"
    with pytest.raises(OperationalError) as rollback_exc_info:
        await retry.run_transaction(_noop_tx, idempotent=False, max_attempts=2)
    assert is_commit_ambiguous_error(exc=rollback_exc_info.value) is False
