"""Unit tests for pure daily level-up domain models."""

from datetime import UTC, date, datetime

import pytest

from domain.classicrank.errors import ClassicRankError
from domain.daily_levelup.models import (
    DailyHistoryCaptureResult,
    DailyLevelUpRow,
    GuildDailyLevelups,
    UnrecordedDailyLevelupPost,
)


def test_daily_levelup_row_validates_streak_days() -> None:
    row = DailyLevelUpRow(user_id=10, display_name="Alice", char_name="Hero", old_level=50, new_level=51, streak_days=3)
    assert row.streak_days == 3

    for bad_streak in (-1, True, False):
        with pytest.raises(ValueError, match="streak_days"):
            DailyLevelUpRow(
                user_id=10,
                display_name="Alice",
                char_name="Hero",
                old_level=50,
                new_level=51,
                streak_days=bad_streak,
            )


def test_daily_history_capture_result_properties() -> None:
    utc_day = date(2026, 12, 31)
    recorded_at = datetime(2026, 12, 31, 0, 5, 0, tzinfo=UTC)

    complete = DailyHistoryCaptureResult(
        utc_day=utc_day, recorded_at=recorded_at, total_characters=2, persisted_count=2
    )
    assert complete.is_complete is True
    assert complete.is_transient_failure is False

    failed_chars = DailyHistoryCaptureResult(
        utc_day=utc_day,
        recorded_at=recorded_at,
        total_characters=2,
        persisted_count=1,
        failed_names=("Hero",),
    )
    assert failed_chars.is_complete is False
    assert failed_chars.is_transient_failure is True

    transient_err = DailyHistoryCaptureResult(
        utc_day=utc_day,
        recorded_at=recorded_at,
        total_characters=2,
        persisted_count=0,
        error=ClassicRankError.upstream_unavailable(status_code=503),
    )
    assert transient_err.is_complete is False
    assert transient_err.is_transient_failure is True

    auth_err = DailyHistoryCaptureResult(
        utc_day=utc_day,
        recorded_at=recorded_at,
        total_characters=2,
        persisted_count=0,
        error=ClassicRankError.auth_failed(status_code=401),
    )
    assert auth_err.is_complete is False
    assert auth_err.is_transient_failure is False


def test_guild_daily_levelups_and_unrecorded_post() -> None:
    utc_day = date(2026, 12, 31)
    recorded_at = datetime(2026, 12, 31, 0, 5, 0, tzinfo=UTC)
    row1 = DailyLevelUpRow(user_id=1, display_name="A", char_name="One", old_level=10, new_level=11)
    row2 = DailyLevelUpRow(user_id=2, display_name="B", char_name="Two", old_level=20, new_level=22)

    grouped = GuildDailyLevelups(
        server_id=100,
        utc_day=utc_day,
        rows=(row1, row2),
        pages=((row1,), (row2,)),
        source_recorded_at=recorded_at,
    )
    assert grouped.total_count == 2
    assert grouped.page_count == 2

    unrecorded = UnrecordedDailyLevelupPost(
        server_id=100,
        utc_day=utc_day,
        levelup_count=2,
        posted_at=recorded_at,
    )
    assert unrecorded.levelup_count == 2
