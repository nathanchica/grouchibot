"""Exhaustive tests for `views/rotation_v2/formatting/errors.py`."""

from datetime import UTC, datetime
from uuid import uuid4

from data.rotation_v2.constants import RotationCheckinStatus, RotationFillStatus
from services.rotation_v2.eligibility import RotationEligibilityFailure
from services.rotation_v2.errors import (
    RotationDurationErrorReason,
    RotationV2ErrorCode,
    RotationV2ErrorContext,
    RotationV2ServiceError,
)
from views.rotation_v2.formatting.errors import (
    format_rotation_eligibility_failure,
    format_rotation_missing_permissions,
    format_rotation_role_warnings,
    format_rotation_v2_error_message,
    format_rotation_v2_validation_errors,
)


def test_all_error_codes_render_non_empty_without_em_dash():
    now = datetime(2026, 12, 27, 12, 0, tzinfo=UTC)
    context = RotationV2ErrorContext(
        alias="boss",
        max_limit=25,
        current_count=25,
        requested_count=26,
        max_hours=18,
        max_blocks=36,
        block_count=40,
        team_name="Team 1",
        non_member_user_ids=(10, 20),
        detail="invalid state",
        rotation_id=uuid4(),
        channel_id=123,
        role_id=456,
        user_id=789,
        team_id=uuid4(),
        slot_id=uuid4(),
        slot_name="Top Platform",
        conflict_alias="alt",
        action="slot_assign",
        is_leaderless=True,
        requires_admin=False,
        available_team_names=("Team 1", "Team 2"),
        matching_team_names=("Team 1", "Team 2"),
        eligibility_failures=(RotationEligibilityFailure.MISSING_TIMEZONE,),
        checkin_id=uuid4(),
        checkin_status=RotationCheckinStatus.CONFIRMED,
        fill_request_id=uuid4(),
        fill_status=RotationFillStatus.FILLED,
        start_utc=now,
        end_utc=now,
        conflict_rotation_id=uuid4(),
        conflict_slot_id=uuid4(),
        conflict_slot_name="Left Rope",
        conflict_team_name="Team B",
        second_slot_id=uuid4(),
        second_slot_name="Bottom",
        second_team_name="Team 2",
        duration_reason=RotationDurationErrorReason.UNPARSEABLE,
        raw_value="abc",
    )

    for code in RotationV2ErrorCode:
        msg = format_rotation_v2_error_message(error=RotationV2ServiceError(code=code, context=context))
        assert msg.strip(), f"Empty error message for {code}"
        assert "\u2014" not in msg, f"Em dash found in message for {code}: {msg}"


def test_all_eligibility_failures_for_self_and_other():
    for failure in RotationEligibilityFailure:
        self_msg = format_rotation_eligibility_failure(failure=failure, for_self=True)
        other_msg = format_rotation_eligibility_failure(failure=failure, for_self=False)
        assert self_msg.strip()
        assert other_msg.strip()
        assert "\u2014" not in self_msg
        assert "\u2014" not in other_msg


def test_all_duration_reasons_and_statuses():
    for reason in RotationDurationErrorReason:
        err = RotationV2ServiceError.invalid_duration(reason=reason, raw_value="99z", max_hours=18)
        msg = format_rotation_v2_error_message(error=err)
        assert msg.strip()
        assert "\u2014" not in msg

    for checkin_status in RotationCheckinStatus:
        err = RotationV2ServiceError.checkin_already_resolved(checkin_id=uuid4(), checkin_status=checkin_status)
        msg = format_rotation_v2_error_message(error=err)
        assert msg.strip()
        assert "\u2014" not in msg

    for fill_status in RotationFillStatus:
        err = RotationV2ServiceError.fill_request_already_closed(fill_request_id=uuid4(), fill_status=fill_status)
        msg = format_rotation_v2_error_message(error=err)
        assert msg.strip()
        assert "\u2014" not in msg


def test_key_user_requirements_error_copy():
    no_blocks = format_rotation_v2_error_message(error=RotationV2ServiceError.no_scheduled_blocks(alias="boss"))
    assert "/availability" in no_blocks

    not_active = format_rotation_v2_error_message(error=RotationV2ServiceError.not_in_active_shift(alias="boss"))
    assert "when" in not_active and "duration" in not_active and "Can't Make It" in not_active

    not_imminent = format_rotation_v2_error_message(
        error=RotationV2ServiceError.claim_window_not_imminent(alias="boss")
    )
    assert "/availability" in not_imminent and "15 minutes" in not_imminent

    admin_denied = format_rotation_v2_error_message(
        error=RotationV2ServiceError.permission_denied(action="delete", alias="boss", requires_admin=True)
    )
    assert "server admin" in admin_denied

    drop_denied = format_rotation_v2_error_message(
        error=RotationV2ServiceError.permission_denied(action="cover_drop", alias="boss")
    )
    assert "cover_drop" not in drop_denied
    assert "drop another player's shift" in drop_denied

    assign_conflict = format_rotation_v2_error_message(
        error=RotationV2ServiceError.assign_user_conflict(
            user_id=42,
            conflict_alias="alt",
            conflict_slot_name="Rope",
            conflict_team_name="Team B",
            start_utc=datetime(2026, 12, 27, 13, 0, tzinfo=UTC),
        )
    )
    assert "<@42>" in assign_conflict and "`alt`" in assign_conflict and "Rope" in assign_conflict


def test_role_warnings_permissions_and_validation_bundle():
    assert format_rotation_role_warnings(warnings=()) is None
    warnings = format_rotation_role_warnings(warnings=("role_missing", "role_missing", "role_create_failed"))
    assert warnings is not None
    assert warnings.count("no longer exists") == 1

    perms = format_rotation_missing_permissions(permissions=("view_channel", "send_messages"))
    assert perms == "View Channel and Send Messages"

    bundled = format_rotation_v2_validation_errors(
        errors=(
            RotationV2ServiceError.invalid_name(max_limit=50),
            RotationV2ServiceError.alias_reserved(alias="list"),
        )
    )
    assert "Please fix" in bundled and "`list`" in bundled
