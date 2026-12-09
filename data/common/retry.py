import logging
import math
from collections.abc import Awaitable, Callable
from typing import Final

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from tenacity import AsyncRetrying, RetryCallState, retry_if_exception, stop_after_attempt, wait_exponential_jitter

from data import client
from data.common.errors import (
    get_pg_sqlstate,
    is_definite_rollback_error,
    is_retryable_database_error,
    mark_commit_ambiguous,
)
from data.metrics.constants import GLOBAL_METRIC_SERVER_ID, MetricName, MetricUserType
from utils.metrics import increment_metric

logger = logging.getLogger("grouchibot.data.retry")

DEFAULT_DB_RETRY_MAX_ATTEMPTS: Final[int] = 4
DEFAULT_DB_RETRY_INITIAL_WAIT_SECONDS: Final[float] = 0.1
DEFAULT_DB_RETRY_MAX_WAIT_SECONDS: Final[float] = 0.75
DEFAULT_DB_RETRY_JITTER_SECONDS: Final[float] = 0.15

DEFAULT_PING_RETRY_MAX_ATTEMPTS: Final[int] = 5
DEFAULT_PING_RETRY_INITIAL_WAIT_SECONDS: Final[float] = 0.5
DEFAULT_PING_RETRY_MAX_WAIT_SECONDS: Final[float] = 4.0
DEFAULT_PING_RETRY_JITTER_SECONDS: Final[float] = 0.5


def _validate_non_negative_float(value: float, *, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value) or value < 0:
        raise ValueError(f"{name} must be a non-negative finite number")
    return float(value)


def _resolve_retry_config(
    *,
    max_attempts: int | None,
    initial_wait_seconds: float | None,
    max_wait_seconds: float | None,
    jitter_seconds: float | None,
) -> tuple[int, float, float, float]:
    resolved_attempts = DEFAULT_DB_RETRY_MAX_ATTEMPTS if max_attempts is None else max_attempts
    if isinstance(resolved_attempts, bool) or not isinstance(resolved_attempts, int) or resolved_attempts < 1:
        raise ValueError("max_attempts must be an integer of at least 1")

    resolved_initial = _validate_non_negative_float(
        DEFAULT_DB_RETRY_INITIAL_WAIT_SECONDS if initial_wait_seconds is None else initial_wait_seconds,
        name="initial_wait_seconds",
    )
    resolved_max = _validate_non_negative_float(
        DEFAULT_DB_RETRY_MAX_WAIT_SECONDS if max_wait_seconds is None else max_wait_seconds,
        name="max_wait_seconds",
    )
    resolved_jitter = _validate_non_negative_float(
        DEFAULT_DB_RETRY_JITTER_SECONDS if jitter_seconds is None else jitter_seconds,
        name="jitter_seconds",
    )

    if resolved_max < resolved_initial:
        raise ValueError("max_wait_seconds must be at least initial_wait_seconds")

    return resolved_attempts, resolved_initial, resolved_max, resolved_jitter


def _format_operation_name(operation: object, *, operation_name: str | None = None) -> str:
    if operation_name is not None:
        stripped = operation_name.strip()
        if stripped:
            return stripped

    qualname = getattr(operation, "__qualname__", None)
    if isinstance(qualname, str) and qualname:
        name = qualname.split(".<locals>.", maxsplit=1)[0]
    else:
        raw_name = getattr(operation, "__name__", None)
        name = raw_name if isinstance(raw_name, str) and raw_name else type(operation).__name__

    module = getattr(operation, "__module__", None)
    if isinstance(module, str) and module and module != "builtins":
        return f"{module}.{name}"
    return name


def _format_retry_error(exc: BaseException) -> str:
    exc_name = type(exc).__name__
    details: list[str] = []
    if isinstance(exc, DBAPIError) and exc.orig is not None:
        details.append(f"orig={type(exc.orig).__name__}")
    sqlstate = get_pg_sqlstate(exc=exc)
    if sqlstate is not None:
        details.append(f"sqlstate={sqlstate}")
    return f"{exc_name} ({', '.join(details)})" if details else exc_name


def _make_before_sleep_logger(
    *,
    kind: str,
    operation_label: str,
    max_attempts: int,
) -> Callable[[RetryCallState], None]:
    def _log_retry(retry_state: RetryCallState) -> None:
        if retry_state.outcome is None or retry_state.next_action is None:
            return
        if retry_state.attempt_number == 1:
            increment_metric(
                server_id=GLOBAL_METRIC_SERVER_ID,
                metric_key=MetricName.DB_RETRY_OPERATIONS,
                user_type=MetricUserType.SYSTEM,
            )
        increment_metric(
            server_id=GLOBAL_METRIC_SERVER_ID,
            metric_key=MetricName.DB_RETRY_ATTEMPTED,
            user_type=MetricUserType.SYSTEM,
        )
        exc = retry_state.outcome.exception()
        error_summary = _format_retry_error(exc) if exc is not None else "unknown error"
        logger.warning(
            "Retrying %s %s (attempt %d/%d) in %.3fs after %s",
            kind,
            operation_label,
            retry_state.attempt_number,
            max_attempts,
            retry_state.next_action.sleep,
            error_summary,
        )

    return _log_retry


async def run_with_retry[T](
    operation: Callable[[], Awaitable[T]],
    *,
    kind: str = "DB operation",
    allow_connection_errors: bool = True,
    should_retry: Callable[[BaseException], bool] | None = None,
    max_attempts: int | None = None,
    initial_wait_seconds: float | None = None,
    max_wait_seconds: float | None = None,
    jitter_seconds: float | None = None,
    operation_name: str | None = None,
) -> T:
    """Runs an async operation with targeted retries on transient DB errors."""
    attempts, initial_wait, max_wait, jitter = _resolve_retry_config(
        max_attempts=max_attempts,
        initial_wait_seconds=initial_wait_seconds,
        max_wait_seconds=max_wait_seconds,
        jitter_seconds=jitter_seconds,
    )

    def _default_should_retry(exc: BaseException) -> bool:
        return is_retryable_database_error(exc=exc, allow_connection_errors=allow_connection_errors)

    retry_predicate = _default_should_retry if should_retry is None else should_retry
    operation_label = _format_operation_name(operation, operation_name=operation_name)
    last_attempt_number = 0
    last_exc_was_retryable = False

    def _tracked_retry_predicate(exc: BaseException) -> bool:
        nonlocal last_exc_was_retryable
        last_exc_was_retryable = retry_predicate(exc)
        return last_exc_was_retryable

    retrying = AsyncRetrying(
        stop=stop_after_attempt(attempts),
        wait=wait_exponential_jitter(
            multiplier=initial_wait,
            max=max_wait,
            jitter=jitter,
        ),
        retry=retry_if_exception(_tracked_retry_predicate),
        before_sleep=_make_before_sleep_logger(
            kind=kind,
            operation_label=operation_label,
            max_attempts=attempts,
        ),
        reraise=True,
    )
    try:
        async for attempt in retrying:
            with attempt:
                last_attempt_number = attempt.retry_state.attempt_number
                last_exc_was_retryable = False
                result = await operation()
                if last_attempt_number > 1:
                    increment_metric(
                        server_id=GLOBAL_METRIC_SERVER_ID,
                        metric_key=MetricName.DB_RETRY_RECOVERED,
                        user_type=MetricUserType.SYSTEM,
                    )
                return result
    except Exception:
        if last_attempt_number > 1 and last_attempt_number >= attempts and last_exc_was_retryable:
            increment_metric(
                server_id=GLOBAL_METRIC_SERVER_ID,
                metric_key=MetricName.DB_RETRY_EXHAUSTED,
                user_type=MetricUserType.SYSTEM,
            )
        raise

    raise RuntimeError("Unreachable: tenacity AsyncRetrying exhausted without returning or raising")


async def run_read[T](
    operation: Callable[[AsyncSession], Awaitable[T]],
    *,
    max_attempts: int | None = None,
    initial_wait_seconds: float | None = None,
    max_wait_seconds: float | None = None,
    jitter_seconds: float | None = None,
    operation_name: str | None = None,
) -> T:
    """Runs a read-only `AsyncSession` callback with targeted retries on transient DB errors."""

    async def _run() -> T:
        async with client.get_session() as session:
            return await operation(session)

    return await run_with_retry(
        _run,
        kind="DB read",
        allow_connection_errors=True,
        max_attempts=max_attempts,
        initial_wait_seconds=initial_wait_seconds,
        max_wait_seconds=max_wait_seconds,
        jitter_seconds=jitter_seconds,
        operation_name=_format_operation_name(operation, operation_name=operation_name),
    )


async def run_transaction[T](
    operation: Callable[[AsyncSession], Awaitable[T]],
    *,
    idempotent: bool = False,
    max_attempts: int | None = None,
    initial_wait_seconds: float | None = None,
    max_wait_seconds: float | None = None,
    jitter_seconds: float | None = None,
    operation_name: str | None = None,
) -> T:
    """Runs a transactional `AsyncSession` callback with commit-phase connection safety."""
    commit_started = False

    async def _run() -> T:
        nonlocal commit_started
        commit_started = False
        async with client.get_transaction() as session:
            result = await operation(session)
            commit_started = True
        return result

    def _should_retry(exc: BaseException) -> bool:
        return is_retryable_database_error(
            exc=exc,
            allow_connection_errors=idempotent or not commit_started,
        )

    try:
        return await run_with_retry(
            _run,
            kind="DB transaction",
            should_retry=_should_retry,
            max_attempts=max_attempts,
            initial_wait_seconds=initial_wait_seconds,
            max_wait_seconds=max_wait_seconds,
            jitter_seconds=jitter_seconds,
            operation_name=_format_operation_name(operation, operation_name=operation_name),
        )
    except Exception as exc:
        if commit_started and not is_definite_rollback_error(exc=exc):
            marked = mark_commit_ambiguous(exc)
            if marked is not exc:
                raise marked from exc
        raise
