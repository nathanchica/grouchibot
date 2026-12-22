"""Unit tests for `SqlAlchemyRotationUnitOfWork` and `run_uow_with_retry`."""

from datetime import timedelta

import pytest

from data.common.errors import (
    PG_SERIALIZATION_FAILURE_SQLSTATE,
    PG_UNIQUE_VIOLATION_SQLSTATE,
    is_commit_ambiguous_error,
)
from data.rotation_v2.uow import (
    SqlAlchemyRotationUnitOfWork,
    UowRetryOutcome,
    run_uow_with_retry,
    run_uow_with_retry_outcome,
)
from tests.data.helpers import FakePGError
from tests.data.rotation_v2.repo_helpers import make_mock_session


async def test_uow_requires_context_manager_and_prevents_reentry():
    with pytest.raises(ValueError, match="checkin_lead"):
        SqlAlchemyRotationUnitOfWork(checkin_lead=timedelta(0))
    with pytest.raises(ValueError, match="horizon_replenish_threshold"):
        SqlAlchemyRotationUnitOfWork(horizon_replenish_threshold=timedelta(seconds=-1))

    session = make_mock_session()
    uow = SqlAlchemyRotationUnitOfWork(session_factory=lambda: session)

    with pytest.raises(RuntimeError, match="async with"):
        _ = uow.rotations
    with pytest.raises(RuntimeError, match="async with"):
        await uow.commit()
    with pytest.raises(RuntimeError, match="async with"):
        await uow.rollback()

    async with uow:
        with pytest.raises(RuntimeError, match="already active"):
            await uow.__aenter__()


async def test_uow_commit_and_rollback_state_guards():
    commit_session = make_mock_session()
    async with SqlAlchemyRotationUnitOfWork(session_factory=lambda: commit_session) as uow:
        await uow.commit()
        with pytest.raises(RuntimeError, match="already been committed"):
            await uow.commit()
        with pytest.raises(RuntimeError, match="after commit"):
            await uow.rollback()

    rollback_session = make_mock_session()
    async with SqlAlchemyRotationUnitOfWork(session_factory=lambda: rollback_session) as uow:
        await uow.rollback()
        await uow.rollback()
        with pytest.raises(RuntimeError, match="after rollback"):
            await uow.commit()
    rollback_session.rollback.assert_awaited_once()


async def test_uow_commit_uncommitted_rollback_and_exception_cleanup():
    # Commit skips rollback on exit and closes session
    commit_session = make_mock_session()
    async with SqlAlchemyRotationUnitOfWork(session_factory=lambda: commit_session) as uow:
        assert uow.rotations is not None
        assert uow.roster is not None
        assert uow.structure is not None
        assert uow.schedule is not None
        assert uow.checkins is not None
        assert uow.fills is not None
        assert uow.playtime is not None
        assert uow.wakes is not None
        await uow.commit()
    commit_session.begin.assert_awaited_once()
    commit_session.commit.assert_awaited_once()
    commit_session.rollback.assert_not_awaited()
    commit_session.close.assert_awaited_once()

    # Exiting without commit rolls back automatically
    uncommitted_session = make_mock_session()
    async with SqlAlchemyRotationUnitOfWork(session_factory=lambda: uncommitted_session):
        pass
    uncommitted_session.rollback.assert_awaited_once()
    uncommitted_session.close.assert_awaited_once()

    # Exception unwinds without masking original error even if rollback/close fail
    failing_session = make_mock_session()
    failing_session.rollback.side_effect = RuntimeError("rollback boom")
    failing_session.close.side_effect = RuntimeError("close boom")
    with pytest.raises(ValueError, match="original"):
        async with SqlAlchemyRotationUnitOfWork(session_factory=lambda: failing_session):
            raise ValueError("original")

    # Failed begin() closes the session before re-raising
    begin_fail_session = make_mock_session()
    begin_fail_session.begin.side_effect = RuntimeError("begin boom")
    with pytest.raises(RuntimeError, match="begin boom"):
        async with SqlAlchemyRotationUnitOfWork(session_factory=lambda: begin_fail_session):
            pass
    begin_fail_session.close.assert_awaited_once()

    # Failed begin() is not masked if close() also fails
    begin_and_close_fail = make_mock_session()
    begin_and_close_fail.begin.side_effect = RuntimeError("begin boom")
    begin_and_close_fail.close.side_effect = RuntimeError("close boom")
    with pytest.raises(RuntimeError, match="begin boom"):
        async with SqlAlchemyRotationUnitOfWork(session_factory=lambda: begin_and_close_fail):
            pass
    begin_and_close_fail.close.assert_awaited_once()


async def test_uow_commit_marks_only_ambiguous_failures():
    ambiguous_session = make_mock_session()
    ambiguous_session.commit.side_effect = ConnectionResetError("ack lost")
    with pytest.raises(ConnectionResetError) as exc_info:
        async with SqlAlchemyRotationUnitOfWork(session_factory=lambda: ambiguous_session) as uow:
            await uow.commit()
    assert is_commit_ambiguous_error(exc=exc_info.value) is True

    definite_session = make_mock_session()
    definite_session.commit.side_effect = FakePGError(sqlstate=PG_UNIQUE_VIOLATION_SQLSTATE)
    with pytest.raises(FakePGError) as def_exc:
        async with SqlAlchemyRotationUnitOfWork(session_factory=lambda: definite_session) as uow:
            await uow.commit()
    assert is_commit_ambiguous_error(exc=def_exc.value) is False


async def test_run_uow_with_retry_behavior():
    attempts = 0
    sessions = [make_mock_session(), make_mock_session()]

    def _factory():
        nonlocal attempts
        session = sessions[attempts]
        attempts += 1
        return SqlAlchemyRotationUnitOfWork(session_factory=lambda: session)

    async def _flaky_op(uow):
        if attempts == 1:
            raise FakePGError(sqlstate=PG_SERIALIZATION_FAILURE_SQLSTATE)
        await uow.commit()
        return "ok"

    result = await run_uow_with_retry(
        _flaky_op,
        uow_factory=_factory,
        max_attempts=2,
        initial_wait_seconds=0,
        max_wait_seconds=0,
        jitter_seconds=0,
    )
    assert result == "ok"
    assert attempts == 2

    # Ambiguous commit failure is NOT retried when idempotent=False
    non_idem_calls = 0

    def _ambiguous_factory():
        nonlocal non_idem_calls
        non_idem_calls += 1
        s = make_mock_session()
        s.commit.side_effect = ConnectionResetError("ack lost")
        return SqlAlchemyRotationUnitOfWork(session_factory=lambda: s)

    with pytest.raises(ConnectionResetError):
        await run_uow_with_retry(
            lambda uow: uow.commit(),
            uow_factory=_ambiguous_factory,
            idempotent=False,
            max_attempts=3,
            initial_wait_seconds=0,
            max_wait_seconds=0,
            jitter_seconds=0,
        )
    assert non_idem_calls == 1

    # Ambiguous commit failure IS retried when idempotent=True
    idem_calls = 0

    def _idem_factory():
        nonlocal idem_calls
        idem_calls += 1
        s = make_mock_session()
        if idem_calls == 1:
            s.commit.side_effect = ConnectionResetError("ack lost")
        return SqlAlchemyRotationUnitOfWork(session_factory=lambda: s)

    assert (
        await run_uow_with_retry(
            lambda uow: uow.commit(),
            uow_factory=_idem_factory,
            idempotent=True,
            max_attempts=2,
            initial_wait_seconds=0,
            max_wait_seconds=0,
            jitter_seconds=0,
        )
        is None
    )
    assert idem_calls == 2


async def test_uow_post_commit_close_error_and_retry_guards(caplog: pytest.LogCaptureFixture):
    # Direct commit tracks is_committed and swallows close() failure after commit succeeds.
    close_fail_session = make_mock_session()
    close_fail_session.close.side_effect = ConnectionResetError("pool close drop")
    uow = SqlAlchemyRotationUnitOfWork(session_factory=lambda: close_fail_session)
    assert uow.is_committed is False
    async with uow:
        assert uow.is_committed is False
        await uow.commit()
        assert uow.is_committed is True
    assert uow.is_committed is False
    close_fail_session.close.assert_awaited_once()

    # run_uow_with_retry does not replay an already-committed non-idempotent operation on close() failure.
    close_attempts = 0

    def _close_fail_factory():
        nonlocal close_attempts
        close_attempts += 1
        s = make_mock_session()
        s.close.side_effect = ConnectionResetError("pool close drop")
        return SqlAlchemyRotationUnitOfWork(session_factory=lambda: s)

    async def _commit_and_return(active_uow):
        await active_uow.commit()
        return "committed"

    assert (
        await run_uow_with_retry(
            _commit_and_return,
            uow_factory=_close_fail_factory,
            idempotent=False,
            max_attempts=3,
            initial_wait_seconds=0,
            max_wait_seconds=0,
            jitter_seconds=0,
        )
        == "committed"
    )
    assert close_attempts == 1

    # Post-commit error inside operation() is NOT retried when idempotent=False.
    non_idem_post_calls = 0

    def _simple_factory():
        s = make_mock_session()
        return SqlAlchemyRotationUnitOfWork(session_factory=lambda: s)

    async def _post_commit_boom(active_uow):
        nonlocal non_idem_post_calls
        non_idem_post_calls += 1
        await active_uow.commit()
        raise ConnectionResetError("post commit drop")

    with pytest.raises(ConnectionResetError, match="post commit drop"):
        await run_uow_with_retry(
            _post_commit_boom,
            uow_factory=_simple_factory,
            idempotent=False,
            max_attempts=3,
            initial_wait_seconds=0,
            max_wait_seconds=0,
            jitter_seconds=0,
        )
    assert non_idem_post_calls == 1

    # Post-commit error inside operation() IS retried when idempotent=True.
    idem_post_calls = 0

    async def _idem_post_commit_boom(active_uow):
        nonlocal idem_post_calls
        idem_post_calls += 1
        await active_uow.commit()
        if idem_post_calls == 1:
            raise ConnectionResetError("post commit drop")
        return "recovered"

    with caplog.at_level("WARNING", logger="grouchibot.data.retry"):
        result = await run_uow_with_retry(
            _idem_post_commit_boom,
            uow_factory=_simple_factory,
            idempotent=True,
            max_attempts=2,
            initial_wait_seconds=0,
            max_wait_seconds=0,
            jitter_seconds=0,
        )
    assert result == "recovered"
    assert idem_post_calls == 2
    assert any("test_uow_post_commit_close_error_and_retry_guards" in record.getMessage() for record in caplog.records)
    assert not any("run_uow_with_retry" in record.getMessage() for record in caplog.records)


async def test_run_uow_with_retry_marks_post_commit_errors_ambiguous():
    # Single-attempt post-commit regular exception is marked commit-ambiguous.
    def _simple_factory():
        return SqlAlchemyRotationUnitOfWork(session_factory=make_mock_session)

    async def _commit_then_fail(active_uow):
        await active_uow.commit()
        raise RuntimeError("post commit logic boom")

    with pytest.raises(RuntimeError, match="post commit logic boom") as single_exc:
        await run_uow_with_retry(
            _commit_then_fail,
            uow_factory=_simple_factory,
            idempotent=False,
            max_attempts=2,
            initial_wait_seconds=0,
            max_wait_seconds=0,
            jitter_seconds=0,
        )
    assert is_commit_ambiguous_error(exc=single_exc.value) is True

    # Under idempotent=True, commit on attempt 1 followed by a pre-commit failure on attempt 2
    # is still marked commit-ambiguous so caches invalidate.
    calls = 0

    async def _commit_then_retry_fail(active_uow):
        nonlocal calls
        calls += 1
        if calls == 1:
            await active_uow.commit()
            raise ConnectionResetError("ack drop")
        raise RuntimeError("attempt 2 boom")

    with pytest.raises(RuntimeError, match="attempt 2 boom") as retry_exc:
        await run_uow_with_retry(
            _commit_then_retry_fail,
            uow_factory=_simple_factory,
            idempotent=True,
            max_attempts=2,
            initial_wait_seconds=0,
            max_wait_seconds=0,
            jitter_seconds=0,
        )
    assert calls == 2
    assert is_commit_ambiguous_error(exc=retry_exc.value) is True

    # Pre-commit rollback failure is NOT marked commit-ambiguous.
    async def _pre_commit_fail(_active_uow):
        raise ValueError("validation failed before commit")

    with pytest.raises(ValueError, match="validation failed before commit") as pre_exc:
        await run_uow_with_retry(
            _pre_commit_fail,
            uow_factory=_simple_factory,
            idempotent=False,
            max_attempts=2,
            initial_wait_seconds=0,
            max_wait_seconds=0,
            jitter_seconds=0,
        )
    assert is_commit_ambiguous_error(exc=pre_exc.value) is False


async def test_run_uow_with_retry_outcome_and_ambiguous_retry_latching():
    def _simple_factory():
        return SqlAlchemyRotationUnitOfWork(session_factory=make_mock_session)

    # Normal committed execution reports committed=True and had_ambiguous_commit=False.
    async def _commit_op(active_uow):
        await active_uow.commit()
        return "saved"

    committed_outcome = await run_uow_with_retry_outcome(_commit_op, uow_factory=_simple_factory)
    assert committed_outcome == UowRetryOutcome(value="saved", committed=True, had_ambiguous_commit=False)

    # Clean uncommitted return reports committed=False and had_ambiguous_commit=False.
    uncommitted_outcome = await run_uow_with_retry_outcome(
        lambda _active_uow: _return_async("noop"),
        uow_factory=_simple_factory,
    )
    assert uncommitted_outcome == UowRetryOutcome(value="noop", committed=False, had_ambiguous_commit=False)

    # Under idempotent=True, attempt 1 failing ambiguously during session.commit() followed by
    # a pre-commit definite error on attempt 2 must still mark the final error commit-ambiguous.
    fail_attempts = 0

    def _ambiguous_first_commit_factory():
        nonlocal fail_attempts
        fail_attempts += 1
        s = make_mock_session()
        if fail_attempts == 1:
            s.commit.side_effect = ConnectionResetError("ack lost")
        return SqlAlchemyRotationUnitOfWork(session_factory=lambda: s)

    async def _commit_first_then_precommit_fail(active_uow):
        if fail_attempts == 1:
            await active_uow.commit()
        raise ValueError("attempt 2 definite error")

    with pytest.raises(ValueError, match="attempt 2 definite error") as latched_exc:
        await run_uow_with_retry(
            _commit_first_then_precommit_fail,
            uow_factory=_ambiguous_first_commit_factory,
            idempotent=True,
            max_attempts=2,
            initial_wait_seconds=0,
            max_wait_seconds=0,
            jitter_seconds=0,
        )
    assert fail_attempts == 2
    assert is_commit_ambiguous_error(exc=latched_exc.value) is True

    # Under idempotent=True, attempt 1 failing ambiguously during commit() followed by an
    # uncommitted clean return on attempt 2 reports had_ambiguous_commit=True.
    return_attempts = 0

    def _ambiguous_then_noop_factory():
        nonlocal return_attempts
        return_attempts += 1
        s = make_mock_session()
        if return_attempts == 1:
            s.commit.side_effect = ConnectionResetError("ack lost")
        return SqlAlchemyRotationUnitOfWork(session_factory=lambda: s)

    async def _commit_first_then_return_noop(active_uow):
        if return_attempts == 1:
            await active_uow.commit()
        return "already_applied"

    ambiguous_return = await run_uow_with_retry_outcome(
        _commit_first_then_return_noop,
        uow_factory=_ambiguous_then_noop_factory,
        idempotent=True,
        max_attempts=2,
        initial_wait_seconds=0,
        max_wait_seconds=0,
        jitter_seconds=0,
    )
    assert return_attempts == 2
    assert ambiguous_return == UowRetryOutcome(
        value="already_applied",
        committed=False,
        had_ambiguous_commit=True,
    )


async def _return_async[T](value: T) -> T:
    return value
