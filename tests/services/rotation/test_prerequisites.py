from datetime import UTC, date, datetime

import pytest

from data.availability.constants import AvailabilityOverrideMode
from data.availability.types import AvailabilityOverride, OverrideAvailabilityWindow
from services.rotation.prerequisites import evaluate_rotation_prerequisites
from services.rotation.types import RotationPrerequisiteFailure
from tests.services.rotation.helpers import (
    DEPARTED_ID,
    USER_2_ID,
    USER_3_ID,
    USER_4_ID,
    InMemoryRotationDataStore,
    patch_rotation_data_layer,
    seed_eligible_user,
)

NOW = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)


async def test_evaluate_rotation_prerequisites_all_cases(monkeypatch: pytest.MonkeyPatch) -> None:
    store = InMemoryRotationDataStore()
    patch_rotation_data_layer(monkeypatch=monkeypatch, store=store)

    assert await evaluate_rotation_prerequisites(user_ids=[], curr_time=NOW) == {}

    # User 2: valid weekly window + tz + char.
    seed_eligible_user(store=store, user_id=USER_2_ID, character_name="NightLord", curr_time=NOW)
    # User 3: no weekly windows, but yesterday overnight spillover override in UTC (12:00 UTC -> local 12:00,
    # yesterday override ending at 23:00 next day = 1440 + 1380 = 2820 > 1440 + 720).
    seed_eligible_user(
        store=store,
        user_id=USER_3_ID,
        character_name="Bishop",
        curr_time=NOW,
        timezone="UTC",
        weekly_windows=(),
        overrides=(
            AvailabilityOverride(
                override_date=date(2026, 12, 14),
                override_mode=AvailabilityOverrideMode.REPLACE,
                windows=(OverrideAvailabilityWindow(start_minute=1200, end_minute=2200),),
            ),
        ),
    )
    # User 4: paused + missing char + missing tz -> multiple failures.
    seed_eligible_user(
        store=store,
        user_id=USER_4_ID,
        character_name="Unused",
        curr_time=NOW,
        timezone=None,
        is_paused=True,
        with_character=False,
    )
    # Departed ID: expired special override only + day-off override -> MISSING_AVAILABILITY.
    seed_eligible_user(
        store=store,
        user_id=DEPARTED_ID,
        character_name="ExpiredChar",
        curr_time=NOW,
        timezone="UTC",
        weekly_windows=(),
        overrides=(
            AvailabilityOverride(
                override_date=date(2026, 12, 10),
                override_mode=AvailabilityOverrideMode.REPLACE,
                windows=(OverrideAvailabilityWindow(start_minute=600, end_minute=900),),
            ),
            AvailabilityOverride(
                override_date=date(2026, 12, 16),
                override_mode=AvailabilityOverrideMode.REPLACE,
                windows=(),
            ),
        ),
    )

    checks = await evaluate_rotation_prerequisites(
        user_ids=[USER_2_ID, USER_3_ID, USER_4_ID, DEPARTED_ID, USER_2_ID],
        curr_time=NOW,
    )
    assert checks[USER_2_ID].is_eligible is True
    assert checks[USER_2_ID].active_character_name == "NightLord"
    assert checks[USER_3_ID].is_eligible is True
    assert checks[USER_4_ID].is_eligible is False
    assert set(checks[USER_4_ID].missing) == {
        RotationPrerequisiteFailure.MISSING_TIMEZONE,
        RotationPrerequisiteFailure.MISSING_CHARACTER,
        RotationPrerequisiteFailure.AVAILABILITY_PAUSED,
    }
    assert checks[DEPARTED_ID].is_eligible is False
    assert checks[DEPARTED_ID].missing == (RotationPrerequisiteFailure.MISSING_AVAILABILITY,)
