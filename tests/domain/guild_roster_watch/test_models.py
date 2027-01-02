"""Unit tests for pure guild roster watch domain models."""

from datetime import UTC, date, datetime

import pytest

from domain.classicrank.errors import ClassicRankError
from domain.guild_roster_watch.models import (
    DepartedGuildMember,
    GuildRosterCaptureResult,
    GuildRosterWatchDiff,
)


def test_departed_guild_member_validates_user_id() -> None:
    unlinked = DepartedGuildMember(character_name="Hero", guild_name="Windia")
    assert unlinked.user_id is None

    linked = DepartedGuildMember(character_name="Hero", guild_name="Windia", user_id=42, user_display_name="Alice")
    assert linked.user_id == 42

    for bad_user_id in (0, -5, True, False):
        with pytest.raises(ValueError, match="user_id must be a positive integer or None"):
            DepartedGuildMember(
                character_name="Hero",
                guild_name="Windia",
                user_id=bad_user_id,
            )


def test_guild_roster_capture_result_properties() -> None:
    utc_day = date(2026, 12, 31)
    captured_at = datetime(2026, 12, 31, 0, 5, 0, tzinfo=UTC)

    complete = GuildRosterCaptureResult(utc_day=utc_day, captured_at=captured_at, total_guilds=2, persisted_count=2)
    assert complete.is_complete is True
    assert complete.is_auth_failure is False
    assert complete.is_transient_failure is False

    failed_guild = GuildRosterCaptureResult(
        utc_day=utc_day,
        captured_at=captured_at,
        total_guilds=2,
        persisted_count=1,
        failed_guild_keys=("windia:dark knights",),
        failed_guild_names=("Dark Knights",),
    )
    assert failed_guild.is_complete is False
    assert failed_guild.is_auth_failure is False
    assert failed_guild.is_transient_failure is True

    auth_failure = GuildRosterCaptureResult(
        utc_day=utc_day,
        captured_at=captured_at,
        total_guilds=2,
        persisted_count=0,
        error=ClassicRankError.auth_failed(status_code=403),
    )
    assert auth_failure.is_complete is False
    assert auth_failure.is_auth_failure is True
    assert auth_failure.is_transient_failure is False

    transient_error = GuildRosterCaptureResult(
        utc_day=utc_day,
        captured_at=captured_at,
        total_guilds=2,
        persisted_count=0,
        error=ClassicRankError.rate_limited(retry_after_seconds=5.0),
    )
    assert transient_error.is_complete is False
    assert transient_error.is_auth_failure is False
    assert transient_error.is_transient_failure is True


def test_guild_roster_watch_diff_properties() -> None:
    utc_day = date(2026, 12, 31)
    empty_diff = GuildRosterWatchDiff(server_id=100, utc_day=utc_day)
    assert empty_diff.departed_count == 0
    assert empty_diff.missing_guild_count == 0
    assert empty_diff.has_updates is False

    populated = GuildRosterWatchDiff(
        server_id=100,
        utc_day=utc_day,
        departures=(DepartedGuildMember(character_name="Hero", guild_name="Windia"),),
        missing_guild_names=("OldGuild",),
    )
    assert populated.departed_count == 1
    assert populated.missing_guild_count == 1
    assert populated.has_updates is True
