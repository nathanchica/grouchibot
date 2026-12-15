import asyncio
from collections.abc import Sequence
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from data.availability.queries import get_users_availability
from data.common.validators import ensure_utc_datetime
from data.user_characters.queries import get_first_user_characters
from services.availability.projection import has_active_overrides
from services.rotation.types import RotationPrerequisiteCheck, RotationPrerequisiteFailure


async def evaluate_rotation_prerequisites(
    *,
    user_ids: Sequence[int],
    curr_time: datetime,
) -> dict[int, RotationPrerequisiteCheck]:
    """Checks timezone, registered character, and active availability prerequisites for `user_ids`."""
    deduped_ids = tuple(dict.fromkeys(user_ids))
    if not deduped_ids:
        return {}

    now_utc = ensure_utc_datetime(curr_time)
    # Include the last two UTC calendar days so yesterday's local overnight spillover overrides are caught.
    override_start_date = now_utc.date() - timedelta(days=2)

    availability_entries, first_chars = await asyncio.gather(
        get_users_availability(
            user_ids=deduped_ids,
            override_start_date=override_start_date,
            include_paused=True,
        ),
        get_first_user_characters(user_ids=deduped_ids),
    )
    entries_by_user = {entry.user_id: entry for entry in availability_entries}

    results: dict[int, RotationPrerequisiteCheck] = {}
    for uid in deduped_ids:
        entry = entries_by_user.get(uid)
        missing: list[RotationPrerequisiteFailure] = []

        valid_tz: str | None = None
        tz_info: ZoneInfo | None = None
        if entry is None or entry.timezone is None:
            missing.append(RotationPrerequisiteFailure.MISSING_TIMEZONE)
        else:
            try:
                tz_info = ZoneInfo(entry.timezone)
                valid_tz = entry.timezone
            except (ZoneInfoNotFoundError, ValueError):
                missing.append(RotationPrerequisiteFailure.MISSING_TIMEZONE)

        char = first_chars.get(uid)
        if char is None:
            missing.append(RotationPrerequisiteFailure.MISSING_CHARACTER)

        if entry is None:
            missing.append(RotationPrerequisiteFailure.MISSING_AVAILABILITY)
        else:
            snapshot = entry.availability
            has_weekly = snapshot.has_weekly_windows
            has_active_override = False
            if tz_info is not None and snapshot.overrides:
                local_now = now_utc.astimezone(tz_info)
                non_day_off_overrides = [ov for ov in snapshot.overrides if not ov.is_day_off]
                if non_day_off_overrides:
                    has_active_override = has_active_overrides(
                        overrides=non_day_off_overrides,
                        local_now=local_now,
                    )
            if not has_weekly and not has_active_override:
                missing.append(RotationPrerequisiteFailure.MISSING_AVAILABILITY)
            elif snapshot.is_paused:
                missing.append(RotationPrerequisiteFailure.AVAILABILITY_PAUSED)

        results[uid] = RotationPrerequisiteCheck(
            user_id=uid,
            timezone=valid_tz,
            active_character_name=char.name if char is not None else None,
            missing=tuple(missing),
        )
    return results
