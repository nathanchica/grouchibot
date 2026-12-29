import asyncio
import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Final

from data.client import is_client_initialized
from data.timeout.cache import peek_cached_expired_user_timeouts, prune_cached_expired_user_timeouts
from services.availability.actions import sweep_expired_special_availability
from services.rotation_hooks import notify_rotation_user_updated
from services.rotation_v2.scheduler.maintenance import prune_rotation_history

logger = logging.getLogger(__name__)

DAILY_MAINTENANCE_RETRY_SECONDS: Final[float] = 3600.0


def _utc_now() -> datetime:
    return datetime.now(UTC)


async def _sleep(delay: float) -> None:
    await asyncio.sleep(delay)


def get_next_utc_day_delay_seconds(*, started_at: datetime, finished_at: datetime) -> float:
    """Returns seconds to sleep until 00:00:01 UTC of the UTC day following `started_at`."""
    next_utc_day = datetime(started_at.year, started_at.month, started_at.day, tzinfo=UTC) + timedelta(days=1)
    return max(1.0, (next_utc_day - finished_at).total_seconds() + 1.0)


async def run_availability_expiration_sweep(*, curr_time: datetime, connect_db: bool) -> bool:
    """Sweeps expired special-date overrides when DB is enabled and initialized.

    Returns True only if the sweep ran successfully. Failures are logged and suppressed.
    """
    if not (connect_db and is_client_initialized()):
        return False
    try:
        await sweep_expired_special_availability(curr_time=curr_time)
    except Exception:
        logger.exception("Background availability override expiration sweep failed")
        return False
    return True


async def run_rotation_history_prune(*, curr_time: datetime, connect_db: bool) -> bool:
    """Prunes expired rotation v2 history when DB is enabled and initialized.

    Returns True only if pruning ran successfully. Failures are logged and suppressed.
    """
    if not (connect_db and is_client_initialized()):
        return False
    try:
        await prune_rotation_history(now_utc=curr_time)
    except Exception:
        logger.exception("Background rotation v2 history pruning failed")
        return False
    return True


async def run_daily_maintenance(*, curr_time: datetime, connect_db: bool) -> bool:
    """Runs one maintenance pass: availability sweep, rotation history prune, and timeout pruning.

    Returns whether both DB housekeeping tasks succeeded. The in-memory timeout prune always runs.
    """
    has_swept = await run_availability_expiration_sweep(curr_time=curr_time, connect_db=connect_db)
    has_pruned_rotations = await run_rotation_history_prune(curr_time=curr_time, connect_db=connect_db)
    # Snapshot expired entries before pruning so rotation listeners reconcile newly unblocked users after removal.
    expired_timeouts = peek_cached_expired_user_timeouts(curr_time=curr_time)
    prune_cached_expired_user_timeouts(curr_time=curr_time)
    for server_id, user_id in expired_timeouts:
        notify_rotation_user_updated(user_id=user_id, server_id=server_id)
    return has_swept and has_pruned_rotations


async def run_daily_maintenance_loop(*, is_closed: Callable[[], bool], connect_db: bool) -> None:
    """Runs maintenance at startup and then daily at 00:00:01 UTC until `is_closed()` returns True.

    Used as a fallback when the metrics collector (whose daily snapshot wake normally piggybacks
    this work) is disabled. After a failed sweep, retries sooner (at most
    `DAILY_MAINTENANCE_RETRY_SECONDS`, capped by the time until the next UTC day).
    """
    while not is_closed():
        started_at = _utc_now()

        has_swept = await run_daily_maintenance(curr_time=started_at, connect_db=connect_db)

        delay_to_next_utc_day = get_next_utc_day_delay_seconds(
            started_at=started_at,
            finished_at=_utc_now(),
        )
        delay = delay_to_next_utc_day if has_swept else min(delay_to_next_utc_day, DAILY_MAINTENANCE_RETRY_SECONDS)
        await _sleep(delay)
