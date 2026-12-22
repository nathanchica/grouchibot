"""SQLAlchemy Unit of Work and retry helper for rotation v2 persistence."""

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta
from types import TracebackType
from typing import Self

from sqlalchemy.ext.asyncio import AsyncSession

from data import client
from data.common.errors import (
    is_commit_ambiguous_error,
    is_definite_rollback_error,
    is_retryable_database_error,
    mark_commit_ambiguous,
)
from data.common.retry import format_operation_name, run_with_retry
from data.rotation_v2.protocols import RotationUnitOfWork
from data.rotation_v2.repositories.checkins import SqlAlchemyRotationCheckinRepository
from data.rotation_v2.repositories.fills import SqlAlchemyRotationFillRequestRepository
from data.rotation_v2.repositories.playtime import SqlAlchemyRotationPlaytimeRepository
from data.rotation_v2.repositories.roster import SqlAlchemyRotationRosterRepository
from data.rotation_v2.repositories.rotations import SqlAlchemyRotationRepository
from data.rotation_v2.repositories.schedule import SqlAlchemyRotationScheduleRepository
from data.rotation_v2.repositories.structure import SqlAlchemyRotationStructureRepository
from data.rotation_v2.repositories.wakes import (
    DEFAULT_CHECKIN_LEAD,
    DEFAULT_HORIZON_REPLENISH_THRESHOLD,
    SqlAlchemyRotationSchedulerWakeRepository,
)

logger = logging.getLogger("grouchibot.data.rotation_v2.uow")


@dataclass(frozen=True, slots=True)
class UowRetryOutcome[T]:
    """Result and commit state returned by `run_uow_with_retry_outcome`."""

    value: T
    committed: bool
    had_ambiguous_commit: bool = False


class SqlAlchemyRotationUnitOfWork:
    """Async transactional Unit of Work grouping all rotation v2 SQLAlchemy repositories."""

    def __init__(
        self,
        *,
        session_factory: Callable[[], AsyncSession] | None = None,
        checkin_lead: timedelta = DEFAULT_CHECKIN_LEAD,
        horizon_replenish_threshold: timedelta = DEFAULT_HORIZON_REPLENISH_THRESHOLD,
    ) -> None:
        if checkin_lead <= timedelta(0):
            raise ValueError("checkin_lead must be positive")
        if horizon_replenish_threshold <= timedelta(0):
            raise ValueError("horizon_replenish_threshold must be positive")
        self._session_factory = session_factory
        self._checkin_lead = checkin_lead
        self._horizon_replenish_threshold = horizon_replenish_threshold
        self._session: AsyncSession | None = None
        self._committed = False
        self._rolled_back = False
        self._rotations: SqlAlchemyRotationRepository | None = None
        self._roster: SqlAlchemyRotationRosterRepository | None = None
        self._structure: SqlAlchemyRotationStructureRepository | None = None
        self._schedule: SqlAlchemyRotationScheduleRepository | None = None
        self._checkins: SqlAlchemyRotationCheckinRepository | None = None
        self._fills: SqlAlchemyRotationFillRequestRepository | None = None
        self._playtime: SqlAlchemyRotationPlaytimeRepository | None = None
        self._wakes: SqlAlchemyRotationSchedulerWakeRepository | None = None

    async def __aenter__(self) -> Self:
        """Opens a fresh `AsyncSession`, begins a transaction, and binds all repositories."""
        if self._session is not None:
            raise RuntimeError("SqlAlchemyRotationUnitOfWork is already active")
        factory = self._session_factory if self._session_factory is not None else client.get_session_factory()
        session = factory()
        try:
            await session.begin()
        except BaseException:
            try:
                await session.close()
            except Exception:
                # Preserve the original begin() failure if closing the session also errors.
                logger.warning("Failed to close rotation v2 session after begin() failure", exc_info=True)
            raise

        self._session = session
        self._committed = False
        self._rolled_back = False
        self._rotations = SqlAlchemyRotationRepository(session)
        self._roster = SqlAlchemyRotationRosterRepository(session)
        self._structure = SqlAlchemyRotationStructureRepository(session)
        self._schedule = SqlAlchemyRotationScheduleRepository(session)
        self._checkins = SqlAlchemyRotationCheckinRepository(session)
        self._fills = SqlAlchemyRotationFillRequestRepository(session)
        self._playtime = SqlAlchemyRotationPlaytimeRepository(session)
        self._wakes = SqlAlchemyRotationSchedulerWakeRepository(
            session,
            checkin_lead=self._checkin_lead,
            horizon_replenish_threshold=self._horizon_replenish_threshold,
        )
        return self

    async def __aexit__(  # noqa: PLR0917
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        """Rolls back uncommitted work, closes the session, and clears repository references."""
        del exc, tb
        session = self._session
        if session is None:
            return
        try:
            if not self._committed and not self._rolled_back:
                try:
                    await session.rollback()
                    self._rolled_back = True
                except Exception:
                    # Do not mask an in-flight exception when rollback fails during unwinding.
                    if exc_type is None:
                        raise
                    logger.warning(
                        "Failed to roll back rotation v2 transaction during exception cleanup", exc_info=True
                    )
        finally:
            try:
                await session.close()
            except Exception:
                # Never fail or trigger retries if cleanup errors after commit already succeeded
                # or while unwinding an earlier exception.
                if exc_type is None and not self._committed:
                    raise
                logger.warning("Failed to close rotation v2 session during cleanup", exc_info=True)
            finally:
                self._clear_state()

    def _clear_state(self) -> None:
        self._session = None
        self._committed = False
        self._rolled_back = False
        self._rotations = None
        self._roster = None
        self._structure = None
        self._schedule = None
        self._checkins = None
        self._fills = None
        self._playtime = None
        self._wakes = None

    def _require_session(self) -> AsyncSession:
        if self._session is None:
            raise RuntimeError("SqlAlchemyRotationUnitOfWork must be entered with 'async with' before use")
        return self._session

    def _require_repo[R](self, repo: R | None) -> R:
        if repo is None:
            raise RuntimeError("SqlAlchemyRotationUnitOfWork must be entered with 'async with' before use")
        return repo

    @property
    def is_committed(self) -> bool:
        """Returns True after `commit()` has succeeded for the active transaction."""
        return self._committed

    async def commit(self) -> None:
        """Commits the active transaction and marks ambiguous commit failures for callers."""
        session = self._require_session()
        if self._committed:
            raise RuntimeError("Transaction has already been committed")
        if self._rolled_back:
            raise RuntimeError("Cannot commit after rollback")
        try:
            await session.commit()
        except Exception as exc:
            if not is_definite_rollback_error(exc=exc):
                marked = mark_commit_ambiguous(exc)
                if marked is not exc:
                    raise marked from exc
            raise
        self._committed = True

    async def rollback(self) -> None:
        """Rolls back the active transaction."""
        session = self._require_session()
        if self._committed:
            raise RuntimeError("Cannot roll back after commit")
        if self._rolled_back:
            return
        await session.rollback()
        self._rolled_back = True

    @property
    def rotations(self) -> SqlAlchemyRotationRepository:
        """Returns the rotation repository bound to the active transaction."""
        return self._require_repo(self._rotations)

    @property
    def roster(self) -> SqlAlchemyRotationRosterRepository:
        """Returns the roster repository bound to the active transaction."""
        return self._require_repo(self._roster)

    @property
    def structure(self) -> SqlAlchemyRotationStructureRepository:
        """Returns the structure repository bound to the active transaction."""
        return self._require_repo(self._structure)

    @property
    def schedule(self) -> SqlAlchemyRotationScheduleRepository:
        """Returns the schedule repository bound to the active transaction."""
        return self._require_repo(self._schedule)

    @property
    def checkins(self) -> SqlAlchemyRotationCheckinRepository:
        """Returns the check-in repository bound to the active transaction."""
        return self._require_repo(self._checkins)

    @property
    def fills(self) -> SqlAlchemyRotationFillRequestRepository:
        """Returns the fill-request repository bound to the active transaction."""
        return self._require_repo(self._fills)

    @property
    def playtime(self) -> SqlAlchemyRotationPlaytimeRepository:
        """Returns the playtime repository bound to the active transaction."""
        return self._require_repo(self._playtime)

    @property
    def wakes(self) -> SqlAlchemyRotationSchedulerWakeRepository:
        """Returns the scheduler-wake repository bound to the active transaction."""
        return self._require_repo(self._wakes)


async def run_uow_with_retry_outcome[T](
    operation: Callable[[RotationUnitOfWork], Awaitable[T]],
    *,
    uow_factory: Callable[[], RotationUnitOfWork] | None = None,
    idempotent: bool = False,
    max_attempts: int | None = None,
    initial_wait_seconds: float | None = None,
    max_wait_seconds: float | None = None,
    jitter_seconds: float | None = None,
    operation_name: str | None = None,
) -> UowRetryOutcome[T]:
    """Runs `operation` inside a fresh Unit of Work per attempt and reports its commit outcome."""
    factory = uow_factory if uow_factory is not None else SqlAlchemyRotationUnitOfWork
    attempt_committed = False
    # Tracks whether any attempt either committed or raised a commit-ambiguous error.
    ever_commit_uncertain = False

    async def _run() -> T:
        nonlocal attempt_committed, ever_commit_uncertain
        attempt_committed = False
        try:
            async with factory() as uow:
                try:
                    return await operation(uow)
                finally:
                    # Capture commit state before __aexit__ clears internal UoW flags.
                    attempt_committed = uow.is_committed
                    if attempt_committed:
                        ever_commit_uncertain = True
        except Exception as exc:
            # Latch ambiguity immediately because session.commit() raises before setting is_committed.
            if is_commit_ambiguous_error(exc=exc):
                ever_commit_uncertain = True
            raise

    def _should_retry(exc: BaseException) -> bool:
        if attempt_committed and not idempotent:
            return False
        return is_retryable_database_error(
            exc=exc,
            allow_connection_errors=idempotent or not is_commit_ambiguous_error(exc=exc),
        )

    try:
        result = await run_with_retry(
            _run,
            kind="DB UnitOfWork",
            should_retry=_should_retry,
            max_attempts=max_attempts,
            initial_wait_seconds=initial_wait_seconds,
            max_wait_seconds=max_wait_seconds,
            jitter_seconds=jitter_seconds,
            operation_name=format_operation_name(operation, operation_name=operation_name),
        )
    except Exception as exc:
        # Once any attempt committed or saw an ambiguous commit failure, a later error
        # cannot be treated as a clean rollback by caches.
        if ever_commit_uncertain and not is_commit_ambiguous_error(exc=exc):
            marked = mark_commit_ambiguous(exc)
            if marked is not exc:
                raise marked from exc
        raise

    return UowRetryOutcome(
        value=result,
        committed=attempt_committed,
        had_ambiguous_commit=ever_commit_uncertain and not attempt_committed,
    )


async def run_uow_with_retry[T](
    operation: Callable[[RotationUnitOfWork], Awaitable[T]],
    *,
    uow_factory: Callable[[], RotationUnitOfWork] | None = None,
    idempotent: bool = False,
    max_attempts: int | None = None,
    initial_wait_seconds: float | None = None,
    max_wait_seconds: float | None = None,
    jitter_seconds: float | None = None,
    operation_name: str | None = None,
) -> T:
    """Runs `operation` inside a fresh Unit of Work per attempt with transient DB retry safety."""
    outcome = await run_uow_with_retry_outcome(
        operation,
        uow_factory=uow_factory,
        idempotent=idempotent,
        max_attempts=max_attempts,
        initial_wait_seconds=initial_wait_seconds,
        max_wait_seconds=max_wait_seconds,
        jitter_seconds=jitter_seconds,
        operation_name=operation_name,
    )
    return outcome.value
