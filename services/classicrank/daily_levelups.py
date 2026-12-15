import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime

from data.classicrank.mutations import create_classicrank_daily_histories
from data.classicrank.validators import normalize_classicrank_character_name_key, normalize_classicrank_world
from data.user_characters.models import UserCharacter
from data.user_characters.queries import get_all_user_characters
from services.classicrank.actions import lookup_classicrank_characters
from services.classicrank.client import ClassicRankClient
from services.classicrank.constants import CLASSICRANK_DEFAULT_WORLD
from services.classicrank.errors import ClassicRankError, ClassicRankErrorCode
from services.common import resolve_now

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class DailyHistoryCaptureResult:
    """Summary of a daily ClassicRank character history capture pass."""

    utc_day: date
    recorded_at: datetime
    total_characters: int
    persisted_count: int
    missing_names: tuple[str, ...] = ()
    invalid_names: tuple[str, ...] = ()
    failed_names: tuple[str, ...] = ()
    error: ClassicRankError | None = None

    @property
    def is_complete(self) -> bool:
        """Returns True when all queryable characters completed without transient ClassicRank failures."""
        return self.error is None and not self.failed_names


def _resolve_target_day(*, curr_time: datetime, utc_day: date | None) -> date:
    """Returns `utc_day` after strict plain-date validation, defaulting to `curr_time`'s UTC date."""
    if utc_day is None:
        return curr_time.date()
    if isinstance(utc_day, datetime) or not isinstance(utc_day, date):
        raise ValueError("utc_day must be a date (not a datetime)")
    return utc_day


def _collect_unique_registered_character_names(*, rows: Sequence[UserCharacter]) -> list[str]:
    """Deduplicates registered character names case-insensitively while preserving order."""
    names: list[str] = []
    seen_keys: set[str] = set()
    for row in rows:
        cleaned = row.name.strip()
        if not cleaned:
            continue
        key = normalize_classicrank_character_name_key(name=cleaned)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        names.append(cleaned)
    return names


def _log_capture_classicrank_error(
    *,
    err: ClassicRankError,
    world: str,
    total_characters: int,
    persisted_count: int,
    failed_count: int,
) -> None:
    """Logs ClassicRank batch failures during daily history capture at an appropriate severity."""
    log_fn = logger.error if err.code is ClassicRankErrorCode.AUTH_FAILED else logger.warning
    log_fn(
        "Daily ClassicRank history capture encountered %s (%s) for %d character(s): persisted=%d, failed=%d",
        err.code.value,
        world,
        total_characters,
        persisted_count,
        failed_count,
    )


async def capture_daily_character_history(
    *,
    curr_time: datetime | None = None,
    utc_day: date | None = None,
    world: str = CLASSICRANK_DEFAULT_WORLD,
    client: ClassicRankClient | None = None,
) -> DailyHistoryCaptureResult:
    """Force-refreshes all registered characters from ClassicRank and inserts missing daily history rows."""
    resolved_now = resolve_now(curr_time=curr_time)
    target_day = _resolve_target_day(curr_time=resolved_now, utc_day=utc_day)
    normalized_world = normalize_classicrank_world(world=world)

    # Load every registered character globally so future growth charts stay continuous across all servers.
    registered_rows = await get_all_user_characters()
    character_names = _collect_unique_registered_character_names(rows=registered_rows)
    if not character_names:
        return DailyHistoryCaptureResult(
            utc_day=target_day,
            recorded_at=resolved_now,
            total_characters=0,
            persisted_count=0,
        )

    # Force a live ClassicRank refresh across 20-character batches; partial outages still return resolved chunks.
    try:
        batch_result = await lookup_classicrank_characters(
            names=character_names,
            world=normalized_world,
            force_refresh=True,
            curr_time=resolved_now,
            client=client,
        )
    except ClassicRankError as err:
        _log_capture_classicrank_error(
            err=err,
            world=normalized_world,
            total_characters=len(character_names),
            persisted_count=0,
            failed_count=len(character_names),
        )
        return DailyHistoryCaptureResult(
            utc_day=target_day,
            recorded_at=resolved_now,
            total_characters=len(character_names),
            persisted_count=0,
            failed_names=tuple(character_names),
            error=err,
        )

    # Exclude stale DB fallbacks so cached data from an earlier day is never recorded as today's live snapshot.
    fresh_snapshots = [
        lookup_result.character for _, lookup_result in batch_result.results if not lookup_result.is_stale
    ]
    # Insert only missing (world, normalized_name, utc_day) rows so repeat captures on the same UTC day
    # never overwrite a day-one registration seed or an earlier reset baseline.
    persisted_rows = (
        await create_classicrank_daily_histories(
            snapshots=fresh_snapshots,
            utc_day=target_day,
            recorded_at=resolved_now,
        )
        if fresh_snapshots
        else []
    )

    if batch_result.error is not None:
        _log_capture_classicrank_error(
            err=batch_result.error,
            world=normalized_world,
            total_characters=len(character_names),
            persisted_count=len(persisted_rows),
            failed_count=len(batch_result.failed_names),
        )
    else:
        logger.info(
            "Captured daily ClassicRank history for %s (%s): total=%d, persisted=%d, missing=%d, invalid=%d",
            target_day.isoformat(),
            normalized_world,
            len(character_names),
            len(persisted_rows),
            len(batch_result.missing_names),
            len(batch_result.invalid_names),
        )

    return DailyHistoryCaptureResult(
        utc_day=target_day,
        recorded_at=resolved_now,
        total_characters=len(character_names),
        persisted_count=len(persisted_rows),
        missing_names=batch_result.missing_names,
        invalid_names=batch_result.invalid_names,
        failed_names=batch_result.failed_names,
        error=batch_result.error,
    )
