"""Unit tests for frozen guild applications pure domain models."""

import dataclasses
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest

from domain.classicrank.constants import (
    CLASSICRANK_GUILD_NAME_MAX_LENGTH,
    CLASSICRANK_GUILD_NORMALIZED_NAME_MAX_LENGTH,
    CLASSICRANK_WORLD_MAX_LENGTH,
)
from domain.guild_applications.constants import (
    GUILD_APPLICATION_DISCORD_NAME_MAX_LENGTH,
    GUILD_APPLICATION_PREFERRED_NAME_MAX_LENGTH,
    GUILD_APPLICATIONS_MAX_WAITLIST_SIZE,
    GuildApplicationStatus,
)
from domain.guild_applications.models import (
    GuildApplicationKey,
    GuildApplicationStatusCounts,
    MaintenanceApplicationTarget,
    ServerActiveApplicationCounts,
    WaitlistEntry,
    WaitlistPositionRow,
    WaitlistPositionShift,
    require_waitlist_position,
)


def _naive_dt() -> datetime:
    return datetime(2026, 12, 31, 12, 0, 0)


def _offset_dt() -> datetime:
    return datetime(2026, 12, 31, 4, 0, 0, tzinfo=timezone(timedelta(hours=-8)))


def _utc_dt() -> datetime:
    return datetime(2026, 12, 31, 12, 0, 0, tzinfo=UTC)


def _make_waitlist_entry(**overrides: Any) -> WaitlistEntry:
    kwargs: dict[str, Any] = {
        "application_id": 10,
        "server_id": 100,
        "world": "windia",
        "normalized_guild_name": "hive",
        "guild_name_snapshot": "Hive",
        "applicant_user_id": 200,
        "status": GuildApplicationStatus.WAITLISTED,
        "waitlist_position": 1,
        "waitlist_offered_at": _utc_dt(),
    }
    kwargs.update(overrides)
    return WaitlistEntry(**kwargs)


def _make_maintenance_target(**overrides: Any) -> MaintenanceApplicationTarget:
    kwargs: dict[str, Any] = {
        "application_id": 10,
        "server_id": 100,
        "guild_config_id": 1,
        "world": "windia",
        "normalized_guild_name": "hive",
        "guild_name_snapshot": "Hive",
        "applicant_user_id": 200,
        "status": GuildApplicationStatus.OPEN,
        "last_activity_at": _utc_dt(),
        "created_at": _utc_dt(),
    }
    kwargs.update(overrides)
    return MaintenanceApplicationTarget(**kwargs)


def test_guild_application_key_and_status_counts():
    key = GuildApplicationKey(world="windia", normalized_guild_name="hive")
    with pytest.raises(dataclasses.FrozenInstanceError):
        key.world = "scania"  # type: ignore[misc]

    for bad_world in ("Windia", " windia ", "", "bad world!", "a" * (CLASSICRANK_WORLD_MAX_LENGTH + 1)):
        with pytest.raises(ValueError):
            GuildApplicationKey(world=bad_world, normalized_guild_name="hive")

    for bad_guild_key in (" hive ", "   ", "Hive", "a" * (CLASSICRANK_GUILD_NORMALIZED_NAME_MAX_LENGTH + 1)):
        with pytest.raises(ValueError):
            GuildApplicationKey(world="windia", normalized_guild_name=bad_guild_key)

    counts = GuildApplicationStatusCounts(draft=2, open=3, waitlist_pending=4, waitlisted=5)
    assert counts.active_total == 14
    assert counts.submitted_active_total == 12
    assert counts.waitlist_total == 9
    assert GuildApplicationStatusCounts().active_total == 0

    with pytest.raises(ValueError, match="non-negative"):
        GuildApplicationStatusCounts(draft=-1)
    with pytest.raises(ValueError, match="non-negative"):
        GuildApplicationStatusCounts(open=True)


def test_server_active_application_counts_immutability_and_totals_check():
    hive_key = GuildApplicationKey(world="windia", normalized_guild_name="hive")
    other_key = GuildApplicationKey(world="windia", normalized_guild_name="other")
    hive_counts = GuildApplicationStatusCounts(draft=1, open=2, waitlist_pending=1, waitlisted=3)
    other_counts = GuildApplicationStatusCounts(draft=0, open=4, waitlist_pending=2, waitlisted=0)
    raw_map = {hive_key: hive_counts, other_key: other_counts}
    totals = GuildApplicationStatusCounts(draft=1, open=6, waitlist_pending=3, waitlisted=3)

    summary = ServerActiveApplicationCounts(server_id=100, by_guild=raw_map, totals=totals)
    # Mutating the input dict must not affect the frozen container.
    raw_map.clear()
    assert summary.for_guild(world="windia", normalized_guild_name="hive") == hive_counts
    assert summary.for_guild(world="windia", normalized_guild_name="missing") == GuildApplicationStatusCounts()
    with pytest.raises(ValueError, match="casefolded NFC"):
        summary.for_guild(world="windia", normalized_guild_name="Hive")
    with pytest.raises(TypeError):
        summary.by_guild[hive_key] = other_counts  # type: ignore[index]

    with pytest.raises(ValueError, match="positive integer"):
        ServerActiveApplicationCounts(server_id=0, by_guild={}, totals=GuildApplicationStatusCounts())
    with pytest.raises(ValueError, match="exact sum"):
        ServerActiveApplicationCounts(
            server_id=100,
            by_guild={hive_key: hive_counts},
            totals=GuildApplicationStatusCounts(draft=99),
        )
    with pytest.raises(ValueError, match="GuildApplicationKey"):
        ServerActiveApplicationCounts(
            server_id=100,
            by_guild={"bad": hive_counts},  # type: ignore[dict-item]
            totals=hive_counts,
        )
    with pytest.raises(ValueError, match="GuildApplicationStatusCounts"):
        ServerActiveApplicationCounts(
            server_id=100,
            by_guild={hive_key: "bad"},  # type: ignore[dict-item]
            totals=GuildApplicationStatusCounts(),
        )


def test_waitlist_entry_validation_and_utc_normalization():
    entry = _make_waitlist_entry(
        applicant_username_snapshot="alice",
        applicant_display_name_snapshot="Alice",
        character_name="Lumi",
        preferred_name_snapshot="Ali",
        card_channel_id=501,
        card_message_id=601,
        waitlist_offered_at=_offset_dt(),
    )
    assert entry.waitlist_offered_at == _utc_dt()
    assert entry.waitlist_offered_at.tzinfo == UTC
    with pytest.raises(dataclasses.FrozenInstanceError):
        entry.waitlist_position = 2  # type: ignore[misc]

    naive_entry = _make_waitlist_entry(waitlist_offered_at=_naive_dt())
    assert naive_entry.waitlist_offered_at == _utc_dt()

    with pytest.raises(ValueError, match="waitlist status"):
        _make_waitlist_entry(status=GuildApplicationStatus.OPEN)
    with pytest.raises(ValueError, match="GuildApplicationStatus member"):
        _make_waitlist_entry(status="waitlisted")
    with pytest.raises(ValueError, match="between 1 and"):
        _make_waitlist_entry(waitlist_position=GUILD_APPLICATIONS_MAX_WAITLIST_SIZE + 1)
    with pytest.raises(ValueError, match="positive integer"):
        _make_waitlist_entry(waitlist_position=0)
    with pytest.raises(ValueError, match="both be set or both be None"):
        _make_waitlist_entry(card_channel_id=501, card_message_id=None)
    with pytest.raises(ValueError, match="both be set or both be None"):
        _make_waitlist_entry(card_channel_id=None, card_message_id=601)
    with pytest.raises(ValueError, match="must be a datetime"):
        _make_waitlist_entry(waitlist_offered_at="2026-12-31T12:00:00Z")

    for bad_overrides in (
        {"guild_name_snapshot": "a" * (CLASSICRANK_GUILD_NAME_MAX_LENGTH + 1)},
        {"applicant_username_snapshot": "   "},
        {"applicant_username_snapshot": 123},
        {"applicant_username_snapshot": "a" * (GUILD_APPLICATION_DISCORD_NAME_MAX_LENGTH + 1)},
        {"applicant_display_name_snapshot": ""},
        {"applicant_display_name_snapshot": "a" * (GUILD_APPLICATION_DISCORD_NAME_MAX_LENGTH + 1)},
        {"character_name": "   "},
        {"character_name": 42},
        {"preferred_name_snapshot": ""},
        {"preferred_name_snapshot": "a" * (GUILD_APPLICATION_PREFERRED_NAME_MAX_LENGTH + 1)},
    ):
        with pytest.raises(ValueError):
            _make_waitlist_entry(**bad_overrides)


def test_maintenance_application_target_validation_and_utc_normalization():
    pending_target = _make_maintenance_target(
        status=GuildApplicationStatus.WAITLIST_PENDING,
        waitlist_position=3,
        waitlist_offered_at=_offset_dt(),
        waitlist_reminder_sent_at=_naive_dt(),
        last_keepalive_at=_offset_dt(),
        last_activity_at=_naive_dt(),
        created_at=_naive_dt(),
        card_channel_id=501,
        card_message_id=601,
    )
    assert pending_target.waitlist_offered_at == _utc_dt()
    assert pending_target.waitlist_reminder_sent_at == _utc_dt()
    assert pending_target.last_keepalive_at == _utc_dt()
    assert pending_target.last_activity_at == _utc_dt()
    assert pending_target.thread_delete_after is None
    assert pending_target.created_at == _utc_dt()

    accepted_target = _make_maintenance_target(
        guild_config_id=None,
        status=GuildApplicationStatus.ACCEPTED,
        thread_delete_after=_offset_dt(),
    )
    assert accepted_target.guild_config_id is None
    assert accepted_target.thread_delete_after == _utc_dt()

    waitlisted_with_thread_target = _make_maintenance_target(
        status=GuildApplicationStatus.WAITLISTED,
        waitlist_position=1,
        waitlist_offered_at=_utc_dt(),
        thread_id=700,
        thread_delete_after=_offset_dt(),
    )
    assert waitlisted_with_thread_target.thread_delete_after == _utc_dt()

    removed_role_target = _make_maintenance_target(
        guild_config_id=None,
        status=GuildApplicationStatus.GUILD_REMOVED,
        removal_waitlist_role_id=888,
    )
    assert removed_role_target.removal_waitlist_role_id == 888

    with pytest.raises(ValueError, match="requires thread_id when status is 'waitlisted'"):
        _make_maintenance_target(
            status=GuildApplicationStatus.WAITLISTED,
            waitlist_position=1,
            waitlist_offered_at=_utc_dt(),
            thread_id=None,
            thread_delete_after=_utc_dt(),
        )
    with pytest.raises(ValueError, match="removal_waitlist_role_id must be None"):
        _make_maintenance_target(
            status=GuildApplicationStatus.ACCEPTED,
            removal_waitlist_role_id=888,
        )
    with pytest.raises(ValueError, match="removal_waitlist_role_id"):
        _make_maintenance_target(
            guild_config_id=None,
            status=GuildApplicationStatus.GUILD_REMOVED,
            removal_waitlist_role_id=0,
        )

    with pytest.raises(ValueError, match="guild_config_id is required"):
        _make_maintenance_target(status=GuildApplicationStatus.OPEN, guild_config_id=None)
    with pytest.raises(ValueError, match="waitlist_position is required"):
        _make_maintenance_target(
            status=GuildApplicationStatus.WAITLISTED,
            waitlist_position=None,
            waitlist_offered_at=_utc_dt(),
        )
    with pytest.raises(ValueError, match="must be None"):
        _make_maintenance_target(status=GuildApplicationStatus.OPEN, waitlist_position=1)
    with pytest.raises(ValueError, match="between 1 and"):
        _make_maintenance_target(
            status=GuildApplicationStatus.WAITLISTED,
            waitlist_position=GUILD_APPLICATIONS_MAX_WAITLIST_SIZE + 1,
            waitlist_offered_at=_utc_dt(),
        )
    with pytest.raises(ValueError, match="waitlist_offered_at is required"):
        _make_maintenance_target(
            status=GuildApplicationStatus.WAITLIST_PENDING,
            waitlist_position=1,
            waitlist_offered_at=None,
        )
    with pytest.raises(ValueError, match="requires waitlist_offered_at"):
        _make_maintenance_target(
            status=GuildApplicationStatus.OPEN,
            waitlist_offered_at=None,
            waitlist_reminder_sent_at=_utc_dt(),
        )
    with pytest.raises(ValueError, match="thread_delete_after must be None"):
        _make_maintenance_target(
            status=GuildApplicationStatus.WAITLIST_PENDING,
            waitlist_position=1,
            waitlist_offered_at=_utc_dt(),
            thread_delete_after=_utc_dt(),
        )
    with pytest.raises(ValueError, match="both be set or both be None"):
        _make_maintenance_target(card_channel_id=501, card_message_id=None)
    with pytest.raises(ValueError, match="non-negative"):
        _make_maintenance_target(card_revision=-1)
    with pytest.raises(ValueError, match="GuildApplicationStatus member"):
        _make_maintenance_target(status="open")
    with pytest.raises(ValueError, match="must be a datetime"):
        _make_maintenance_target(last_activity_at=123)


def test_waitlist_position_row_validation():
    row = WaitlistPositionRow(
        application_id=1,
        status=GuildApplicationStatus.WAITLISTED,
        waitlist_position=1,
        thread_id=10,
        thread_status_message_id=20,
        waitlist_prompt_message_id=30,
    )
    assert row.application_id == 1 and row.waitlist_position == 1

    with pytest.raises(ValueError, match="waitlist status"):
        WaitlistPositionRow(
            application_id=1,
            status=GuildApplicationStatus.OPEN,
            waitlist_position=1,
        )

    for bad_pos in (0, GUILD_APPLICATIONS_MAX_WAITLIST_SIZE + 1):
        with pytest.raises(ValueError):
            WaitlistPositionRow(
                application_id=1,
                status=GuildApplicationStatus.WAITLISTED,
                waitlist_position=bad_pos,
            )

    with pytest.raises(ValueError, match="application_id"):
        WaitlistPositionRow(
            application_id=0,
            status=GuildApplicationStatus.WAITLISTED,
            waitlist_position=1,
        )

    with pytest.raises(ValueError, match="thread_id"):
        WaitlistPositionRow(
            application_id=1,
            status=GuildApplicationStatus.WAITLISTED,
            waitlist_position=1,
            thread_id=0,
        )

    with pytest.raises(ValueError, match="thread_status_message_id"):
        WaitlistPositionRow(
            application_id=1,
            status=GuildApplicationStatus.WAITLISTED,
            waitlist_position=1,
            thread_status_message_id=-1,
        )

    with pytest.raises(ValueError, match="waitlist_prompt_message_id"):
        WaitlistPositionRow(
            application_id=1,
            status=GuildApplicationStatus.WAITLISTED,
            waitlist_position=1,
            waitlist_prompt_message_id=True,
        )


def test_waitlist_position_shift_validation():
    shift = WaitlistPositionShift(
        application_id=11,
        status=GuildApplicationStatus.WAITLIST_PENDING,
        old_position=3,
        new_position=2,
        thread_id=800,
    )
    assert shift.old_position == 3 and shift.new_position == 2

    with pytest.raises(ValueError, match="waitlist status"):
        WaitlistPositionShift(
            application_id=11,
            status=GuildApplicationStatus.OPEN,
            old_position=2,
            new_position=1,
        )

    with pytest.raises(ValueError, match="must differ"):
        WaitlistPositionShift(
            application_id=11,
            status=GuildApplicationStatus.WAITLISTED,
            old_position=2,
            new_position=2,
        )


def test_require_waitlist_position():
    assert require_waitlist_position(value=1) == 1
    assert require_waitlist_position(value=GUILD_APPLICATIONS_MAX_WAITLIST_SIZE) == GUILD_APPLICATIONS_MAX_WAITLIST_SIZE

    for bad_pos in (0, -1, GUILD_APPLICATIONS_MAX_WAITLIST_SIZE + 1, True, False, "1"):
        with pytest.raises(ValueError, match="custom_position"):
            require_waitlist_position(value=bad_pos, name="custom_position")  # type: ignore[arg-type]
