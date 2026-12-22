"""Unit tests for Pydantic input validators in `data.rotation_v2.validators`."""

from datetime import UTC, datetime, timedelta, timezone
from typing import get_args
from uuid import uuid4

import pytest
from pydantic import ValidationError

from data.rotation_v2.constants import (
    MAX_AUTOCOMPLETE_LIMIT,
    ROTATION_DESCRIPTION_MAX_LENGTH,
    ROTATION_NAME_MAX_LENGTH,
    ROTATION_SLOT_NAME_MAX_LENGTH,
    ROTATION_TEAM_NAME_MAX_LENGTH,
    RotationAccess,
    RotationBlockSource,
    RotationBlockState,
    RotationCheckinStatus,
    RotationFillReason,
    RotationFillStatus,
    RotationOptOutReason,
    RotationPlaytimeEndReason,
    RotationStatus,
)
from data.rotation_v2.validators import (
    CloseFillRequestInput,
    ClosePlaytimeSessionInput,
    CreateCheckinInput,
    CreateFillRequestInput,
    CreateRotationInput,
    CreateSlotInput,
    CreateTeamInput,
    DeleteBlocksFromInput,
    DeleteBlocksInput,
    DeleteOptOutsInput,
    DeleteUserBlocksFromInput,
    GetBlocksInput,
    GetRollingPlaytimeInput,
    GetRotationInput,
    GetSchedulingSnapshotInput,
    ListRotationMembersInput,
    ListRotationsInput,
    PruneHistoryInput,
    RecordOptOutsInput,
    RenameSlotInput,
    RenameTeamInput,
    ResolveCheckinInput,
    RosterUsersInput,
    RotationBlockWrite,
    RotationFieldErrorType,
    RotationOptOutWrite,
    SearchSlotsInput,
    SearchTeamsInput,
    SetRotationHorizonInput,
    SetRotationStatusInput,
    SetSlotPrioritiesInput,
    SetSlotSeedInput,
    StartPlaytimeSessionInput,
    TerminalRotationCheckinStatus,
    TerminalRotationFillStatus,
    UpdateBlocksStateInput,
    UpdateFillRequestProgressInput,
    UpdateRotationInput,
    UpsertBlocksInput,
)
from utils.constants import MAX_BIGINT, MAX_SMALLINT
from utils.types import UNSET


def _utc(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, 19, hour, minute, 0, tzinfo=UTC)


def test_rotation_create_and_alias_structural_validation():
    now_est = datetime(2026, 12, 19, 1, 12, 0, tzinfo=timezone(timedelta(hours=-5)))
    created = CreateRotationInput(
        server_id=123,
        channel_id=456,
        name="  Boss   Rotation  ",
        alias="  COVER ",
        created_by=789,
        curr_time=now_est,
        description="   ",
    )
    assert created.name == "Boss Rotation"
    # Reserved slash subcommand names are checked in services, not in data validators.
    assert created.alias == "cover"
    assert created.access is RotationAccess.PUBLIC
    assert created.description is None
    assert created.curr_time == _utc(6, 12)

    with pytest.raises(ValidationError) as exc_info:
        CreateRotationInput(
            server_id=123,
            channel_id=456,
            name="Test",
            alias="bad!",
            created_by=789,
            curr_time=now_est,
        )
    assert exc_info.value.errors()[0]["type"] == RotationFieldErrorType.ALIAS_INVALID_FORMAT.value

    with pytest.raises(ValidationError) as exc_info:
        CreateRotationInput(
            server_id=123,
            channel_id=456,
            name="Test",
            alias="   ",
            created_by=789,
            curr_time=now_est,
        )
    assert exc_info.value.errors()[0]["type"] == RotationFieldErrorType.ALIAS_MISSING.value

    lookup = GetRotationInput(server_id=123, alias="cover")
    assert lookup.alias == "cover"
    with pytest.raises(ValidationError, match="One of rotation_id, alias, or channel_id"):
        GetRotationInput(server_id=123)
    with pytest.raises(ValidationError, match="Provide only one"):
        GetRotationInput(server_id=123, rotation_id=uuid4(), alias="map1")
    with pytest.raises(ValidationError, match="server_id is required"):
        GetRotationInput(channel_id=456)


def test_status_horizon_and_block_write_validators():
    rot_id = uuid4()
    slot_id = uuid4()
    now = _utc(6, 12)

    stopped = SetRotationStatusInput(
        rotation_id=rot_id,
        server_id=1,
        status=RotationStatus.STOPPED,
        curr_time=now,
    )
    assert stopped.horizon_end_utc is None

    running = SetRotationStatusInput(
        rotation_id=rot_id,
        server_id=1,
        status=RotationStatus.RUNNING,
        curr_time=now,
        horizon_end_utc=_utc(8, 0),
        started_at=now,
    )
    assert running.horizon_end_utc == _utc(8, 0)

    with pytest.raises(ValidationError, match="horizon_end_utc must be None when status is stopped"):
        SetRotationStatusInput(
            rotation_id=rot_id,
            server_id=1,
            status=RotationStatus.STOPPED,
            curr_time=now,
            horizon_end_utc=_utc(8, 0),
        )
    with pytest.raises(ValidationError, match="horizon_end_utc is required when status is running"):
        SetRotationStatusInput(
            rotation_id=rot_id,
            server_id=1,
            status=RotationStatus.RUNNING,
            curr_time=now,
            started_at=now,
        )
    with pytest.raises(ValidationError, match="started_at is required when status is running"):
        SetRotationStatusInput(
            rotation_id=rot_id,
            server_id=1,
            status=RotationStatus.RUNNING,
            curr_time=now,
            horizon_end_utc=_utc(8, 0),
        )
    with pytest.raises(ValidationError, match="horizon_end_utc must be after started_at"):
        SetRotationStatusInput(
            rotation_id=rot_id,
            server_id=1,
            status=RotationStatus.RUNNING,
            curr_time=now,
            horizon_end_utc=_utc(6, 0),
            started_at=now,
        )

    horizon = SetRotationHorizonInput(
        rotation_id=rot_id,
        server_id=1,
        horizon_end_utc=_utc(8, 0),
        curr_time=now,
    )
    assert horizon.horizon_end_utc == _utc(8, 0)
    with pytest.raises(ValidationError, match="horizon_end_utc must be after curr_time"):
        SetRotationHorizonInput(
            rotation_id=rot_id,
            server_id=1,
            horizon_end_utc=_utc(6, 0),
            curr_time=now,
        )

    # RotationBlockWrite enforces 30m alignment and rejects creating unconfirmed claim/seed blocks.
    valid_block = RotationBlockWrite(
        slot_id=slot_id,
        block_start_utc=_utc(6, 30),
        user_id=5,
        source=RotationBlockSource.CLAIM,
        state=RotationBlockState.CONFIRMED,
    )
    for locked_source in (RotationBlockSource.CLAIM, RotationBlockSource.SEED):
        with pytest.raises(ValidationError, match="cannot have state 'unconfirmed'"):
            RotationBlockWrite(
                slot_id=slot_id,
                block_start_utc=_utc(7, 0),
                user_id=5,
                source=locked_source,
                state=RotationBlockState.UNCONFIRMED,
            )
    with pytest.raises(ValidationError) as exc_info:
        RotationBlockWrite(
            slot_id=slot_id,
            block_start_utc=_utc(6, 15),
            user_id=5,
            source=RotationBlockSource.AUTO,
            state=RotationBlockState.UNCONFIRMED,
        )
    assert exc_info.value.errors()[0]["type"] == RotationFieldErrorType.BLOCK_NOT_ALIGNED.value

    upsert = UpsertBlocksInput(rotation_id=rot_id, server_id=1, blocks=(valid_block,), curr_time=now)
    assert len(upsert.blocks) == 1
    with pytest.raises(ValidationError):
        UpsertBlocksInput(rotation_id=rot_id, server_id=1, blocks=(), curr_time=now)

    dup_user_block = RotationBlockWrite(
        slot_id=uuid4(),
        block_start_utc=_utc(6, 30),
        user_id=5,
        source=RotationBlockSource.AUTO,
        state=RotationBlockState.UNCONFIRMED,
    )
    with pytest.raises(ValidationError, match="Duplicate block write for user"):
        UpsertBlocksInput(rotation_id=rot_id, server_id=1, blocks=(valid_block, dup_user_block), curr_time=now)

    dup_slot_block = RotationBlockWrite(
        slot_id=slot_id,
        block_start_utc=_utc(6, 30),
        user_id=6,
        source=RotationBlockSource.AUTO,
        state=RotationBlockState.UNCONFIRMED,
    )
    with pytest.raises(ValidationError, match="Duplicate block write for slot"):
        UpsertBlocksInput(rotation_id=rot_id, server_id=1, blocks=(valid_block, dup_slot_block), curr_time=now)


def test_business_upper_bounds_deferred_to_services():
    now = _utc(6, 12)
    rot_id = uuid4()
    slot_id = uuid4()

    # Data layer enforces PostgreSQL SMALLINT bounds (1..MAX_SMALLINT) without the 36-block policy cap.
    seed = SetSlotSeedInput(
        rotation_id=rot_id,
        server_id=1,
        slot_id=slot_id,
        user_id=5,
        block_count=MAX_SMALLINT,
        curr_time=now,
    )
    assert seed.block_count == MAX_SMALLINT
    for bad_count in (0, -1, MAX_SMALLINT + 1, True):
        with pytest.raises(ValidationError) as exc_info:
            SetSlotSeedInput(
                rotation_id=rot_id,
                server_id=1,
                slot_id=slot_id,
                user_id=5,
                block_count=bad_count,
                curr_time=now,
            )
        assert exc_info.value.errors()[0]["type"] == RotationFieldErrorType.SEED_BLOCK_COUNT_INVALID.value

    # Data layer enforces shift_end_utc > shift_start_utc without the 18-hour policy cap.
    long_checkin = CreateCheckinInput(
        rotation_id=rot_id,
        slot_id=slot_id,
        user_id=5,
        shift_start_utc=_utc(0, 0),
        shift_end_utc=_utc(22, 0),
        pinged_at=_utc(0, 0) - timedelta(minutes=15),
        deadline_at=_utc(0, 0) - timedelta(minutes=5),
    )
    assert long_checkin.shift_end_utc == _utc(22, 0)
    with pytest.raises(ValidationError, match="shift_end_utc must be after shift_start_utc"):
        CreateCheckinInput(
            rotation_id=rot_id,
            slot_id=slot_id,
            user_id=5,
            shift_start_utc=_utc(6, 0),
            shift_end_utc=_utc(6, 0),
            pinged_at=_utc(5, 45),
            deadline_at=_utc(5, 55),
        )
    with pytest.raises(ValidationError, match="deadline_at cannot be earlier than pinged_at"):
        CreateCheckinInput(
            rotation_id=rot_id,
            slot_id=slot_id,
            user_id=5,
            shift_start_utc=_utc(6, 0),
            shift_end_utc=_utc(8, 0),
            pinged_at=_utc(5, 50),
            deadline_at=_utc(5, 45),
        )
    with pytest.raises(ValidationError, match="deadline_at cannot be after shift_start_utc"):
        CreateCheckinInput(
            rotation_id=rot_id,
            slot_id=slot_id,
            user_id=5,
            shift_start_utc=_utc(6, 0),
            shift_end_utc=_utc(8, 0),
            pinged_at=_utc(5, 45),
            deadline_at=_utc(6, 5),
        )


def test_snapshot_fill_and_prune_validators():
    now = _utc(6, 12)
    rot_id = uuid4()
    slot_id = uuid4()

    snap = GetSchedulingSnapshotInput(
        rotation_id=rot_id,
        server_id=1,
        window_start_utc=_utc(6, 0),
        window_end_utc=_utc(8, 0),
        history_start_utc=_utc(0, 0),
        as_of_utc=now,
    )
    assert snap.as_of_utc == now
    snap_equal_start = GetSchedulingSnapshotInput(
        rotation_id=rot_id,
        server_id=1,
        window_start_utc=_utc(6, 0),
        window_end_utc=_utc(8, 0),
        history_start_utc=_utc(6, 0),
        as_of_utc=now,
    )
    assert snap_equal_start.history_start_utc == snap_equal_start.window_start_utc
    with pytest.raises(ValidationError, match="window_end_utc must be after window_start_utc"):
        GetSchedulingSnapshotInput(
            rotation_id=rot_id,
            server_id=1,
            window_start_utc=_utc(8, 0),
            window_end_utc=_utc(8, 0),
            history_start_utc=_utc(0, 0),
            as_of_utc=now,
        )
    with pytest.raises(ValidationError, match="as_of_utc cannot be earlier than history_start_utc"):
        GetSchedulingSnapshotInput(
            rotation_id=rot_id,
            server_id=1,
            window_start_utc=_utc(6, 0),
            window_end_utc=_utc(8, 0),
            history_start_utc=_utc(6, 0),
            as_of_utc=_utc(5, 30),
        )
    with pytest.raises(ValidationError, match="history_start_utc must be on or before window_start_utc"):
        GetSchedulingSnapshotInput(
            rotation_id=rot_id,
            server_id=1,
            window_start_utc=_utc(6, 0),
            window_end_utc=_utc(8, 0),
            history_start_utc=_utc(7, 0),
            as_of_utc=_utc(7, 30),
        )

    fill = CreateFillRequestInput(
        rotation_id=rot_id,
        slot_id=slot_id,
        reason=RotationFillReason.COVER_REQUESTED,
        gap_start_utc=_utc(6, 0),
        gap_end_utc=_utc(8, 0),
        current_target_block_utc=_utc(6, 30),
        curr_time=now,
        holder_user_id=5,
    )
    assert fill.holder_user_id == 5
    with pytest.raises(ValidationError, match="holder_user_id can only be set"):
        CreateFillRequestInput(
            rotation_id=rot_id,
            slot_id=slot_id,
            reason=RotationFillReason.SLOT_UNASSIGNED,
            gap_start_utc=_utc(6, 0),
            gap_end_utc=_utc(8, 0),
            current_target_block_utc=_utc(6, 0),
            curr_time=now,
            holder_user_id=5,
        )
    with pytest.raises(ValidationError, match="current_target_block_utc must fall within"):
        CreateFillRequestInput(
            rotation_id=rot_id,
            slot_id=slot_id,
            reason=RotationFillReason.SLOT_UNASSIGNED,
            gap_start_utc=_utc(6, 0),
            gap_end_utc=_utc(8, 0),
            current_target_block_utc=_utc(8, 0),
            curr_time=now,
        )

    prune = PruneHistoryInput(
        curr_time=now,
        blocks_before_utc=_utc(0, 0),
        checkins_before_utc=_utc(0, 0),
        fills_before_utc=_utc(0, 0),
        opt_outs_before_utc=_utc(0, 0),
        playtime_sessions_before_utc=_utc(0, 0),
    )
    assert prune.blocks_before_utc == _utc(0, 0)
    with pytest.raises(ValidationError, match="blocks_before_utc cannot be later than curr_time"):
        PruneHistoryInput(
            curr_time=now,
            blocks_before_utc=_utc(6, 30),
            checkins_before_utc=_utc(0, 0),
            fills_before_utc=_utc(0, 0),
            opt_outs_before_utc=_utc(0, 0),
            playtime_sessions_before_utc=_utc(0, 0),
        )


def test_unset_partial_updates_and_field_errors():
    now = _utc(6, 12)
    rot_id = uuid4()
    fill_id = uuid4()
    team_id = uuid4()

    empty_update = UpdateRotationInput(rotation_id=rot_id, server_id=1, curr_time=now)
    assert empty_update.has_changes is False
    assert empty_update.alias is UNSET

    for field_name, bad_value, expected_type in (
        ("alias", "BAD!", RotationFieldErrorType.ALIAS_INVALID_FORMAT.value),
        ("alias", "   ", RotationFieldErrorType.ALIAS_MISSING.value),
        ("name", "  ", RotationFieldErrorType.NAME_MISSING.value),
        ("name", "x" * (ROTATION_NAME_MAX_LENGTH + 1), RotationFieldErrorType.NAME_TOO_LONG.value),
        ("description", "x" * (ROTATION_DESCRIPTION_MAX_LENGTH + 1), RotationFieldErrorType.DESCRIPTION_TOO_LONG.value),
        ("access", "invalid", "value_error"),
        ("channel_id", 0, "value_error"),
        ("role_id", -1, "value_error"),
    ):
        with pytest.raises(ValidationError) as exc_info:
            UpdateRotationInput.model_validate(
                {"rotation_id": rot_id, "server_id": 1, "curr_time": now, field_name: bad_value}
            )
        errors = exc_info.value.errors()
        assert len(errors) == 1
        assert errors[0]["loc"] == (field_name,)
        assert errors[0]["type"] == expected_type

    clear_next_ping = UpdateFillRequestProgressInput(fill_request_id=fill_id, curr_time=now, next_ping_at=None)
    assert clear_next_ping.has_changes is True
    rollover_reset = UpdateFillRequestProgressInput(fill_request_id=fill_id, curr_time=now, pinged_user_ids=())
    assert rollover_reset.has_changes is True
    assert rollover_reset.pinged_user_ids == ()
    list_deduped_pings = UpdateFillRequestProgressInput.model_validate(
        {"fill_request_id": fill_id, "curr_time": now, "pinged_user_ids": [1, 1, 2]}
    )
    assert list_deduped_pings.has_changes is True
    assert list_deduped_pings.pinged_user_ids == (1, 2)
    assert isinstance(list_deduped_pings.pinged_user_ids, tuple)
    deduped_pings = UpdateFillRequestProgressInput(fill_request_id=fill_id, curr_time=now, pinged_user_ids=(1, 1, 2))
    assert deduped_pings.pinged_user_ids == (1, 2)
    for field_name, bad_value, expected_type in (
        ("pinged_user_ids", None, "value_error"),
        ("current_target_block_utc", None, "value_error"),
        ("current_target_block_utc", _utc(6, 15), RotationFieldErrorType.BLOCK_NOT_ALIGNED.value),
        ("next_ping_at", "bad", "value_error"),
        ("prompt_message_id", 0, "value_error"),
    ):
        with pytest.raises(ValidationError) as exc_info:
            UpdateFillRequestProgressInput.model_validate(
                {"fill_request_id": fill_id, "curr_time": now, field_name: bad_value}
            )
        errors = exc_info.value.errors()
        assert len(errors) == 1
        assert errors[0]["loc"] == (field_name,)
        assert errors[0]["type"] == expected_type

    assert ListRotationsInput(server_id=1, alias_prefix="   ").alias_prefix == ""
    assert ListRotationsInput(server_id=1, alias_prefix="bad!prefix").alias_prefix is None
    assert ListRotationsInput(server_id=1, alias_prefix="  Map_1 ").alias_prefix == "map_1"

    for factory, expected_type in (
        (
            lambda: CreateTeamInput(rotation_id=rot_id, server_id=1, name="  ", curr_time=now),
            RotationFieldErrorType.TEAM_NAME_MISSING,
        ),
        (
            lambda: CreateTeamInput(
                rotation_id=rot_id,
                server_id=1,
                name="t" * (ROTATION_TEAM_NAME_MAX_LENGTH + 1),
                curr_time=now,
            ),
            RotationFieldErrorType.TEAM_NAME_TOO_LONG,
        ),
        (
            lambda: CreateSlotInput(rotation_id=rot_id, server_id=1, team_id=team_id, name=" ", curr_time=now),
            RotationFieldErrorType.SLOT_NAME_MISSING,
        ),
        (
            lambda: CreateSlotInput(
                rotation_id=rot_id,
                server_id=1,
                team_id=team_id,
                name="s" * (ROTATION_SLOT_NAME_MAX_LENGTH + 1),
                curr_time=now,
            ),
            RotationFieldErrorType.SLOT_NAME_TOO_LONG,
        ),
        (
            lambda: DeleteBlocksFromInput(rotation_id=rot_id, server_id=1, from_utc=_utc(6, 15)),
            RotationFieldErrorType.BLOCK_NOT_ALIGNED,
        ),
    ):
        with pytest.raises(ValidationError) as exc_info:
            factory()
        assert exc_info.value.errors()[0]["type"] == expected_type.value


def test_remaining_input_models_and_autocomplete_limits():
    now = _utc(6, 12)
    rot_id = uuid4()
    team_id = uuid4()
    slot_id = uuid4()
    session_id = uuid4()

    assert SearchTeamsInput(server_id=1, channel_id=2).limit == MAX_AUTOCOMPLETE_LIMIT
    assert SearchSlotsInput(server_id=1, channel_id=2).limit == MAX_AUTOCOMPLETE_LIMIT
    with pytest.raises(ValidationError):
        SearchTeamsInput(server_id=1, channel_id=2, limit=MAX_AUTOCOMPLETE_LIMIT + 1)
    with pytest.raises(ValidationError):
        SearchSlotsInput(server_id=1, channel_id=2, limit=MAX_AUTOCOMPLETE_LIMIT + 1)

    opt_out = RotationOptOutWrite(
        rotation_id=rot_id,
        user_id=5,
        block_start_utc=_utc(7, 0),
        reason=RotationOptOutReason.COVER_REQUESTED,
    )
    assert len(RecordOptOutsInput(opt_outs=(opt_out,), curr_time=now).opt_outs) == 1
    with pytest.raises(ValidationError, match="Duplicate opt-out write"):
        RecordOptOutsInput(opt_outs=(opt_out, opt_out), curr_time=now)

    del_opt_outs = DeleteOptOutsInput(
        rotation_id=rot_id,
        user_id=5,
        block_starts_utc=(_utc(7, 0), _utc(7, 0)),
        reasons=(RotationOptOutReason.COVER_REQUESTED, RotationOptOutReason.COVER_REQUESTED),
    )
    assert del_opt_outs.block_starts_utc == (_utc(7, 0),)
    assert del_opt_outs.reasons == (RotationOptOutReason.COVER_REQUESTED,)

    assert DeleteUserBlocksFromInput(
        rotation_id=rot_id,
        server_id=1,
        user_id=5,
        from_utc=_utc(6, 0),
    ).from_utc == _utc(6, 0)
    assert DeleteBlocksInput(
        rotation_id=rot_id,
        server_id=1,
        slot_id=slot_id,
        block_starts_utc=(_utc(6, 0), _utc(6, 0)),
    ).block_starts_utc == (_utc(6, 0),)
    assert (
        UpdateBlocksStateInput(
            rotation_id=rot_id,
            server_id=1,
            slot_id=slot_id,
            block_starts_utc=(_utc(6, 0),),
            new_state=RotationBlockState.CONFIRMED,
            curr_time=now,
        ).new_state
        is RotationBlockState.CONFIRMED
    )

    gb_default = GetBlocksInput(rotation_id=rot_id, server_id=1, start_utc=_utc(6, 0), end_utc=_utc(8, 0))
    assert gb_default.slot_id is None
    assert gb_default.team_id is None
    assert (
        GetBlocksInput(
            rotation_id=rot_id,
            server_id=1,
            start_utc=_utc(6, 0),
            end_utc=_utc(8, 0),
            team_id=team_id,
        ).team_id
        == team_id
    )
    with pytest.raises(ValidationError, match="end_utc must be after start_utc"):
        GetBlocksInput(rotation_id=rot_id, server_id=1, start_utc=_utc(8, 0), end_utc=_utc(8, 0))

    assert ListRotationMembersInput(rotation_id=rot_id, server_id=1).page == 0
    assert RosterUsersInput(rotation_id=rot_id, server_id=1, user_ids=(1, 1, 2), curr_time=now).user_ids == (1, 2)
    assert RenameTeamInput(rotation_id=rot_id, server_id=1, team_id=team_id, name="ch2", curr_time=now).name == "ch2"
    assert RenameSlotInput(rotation_id=rot_id, server_id=1, slot_id=slot_id, name="Mid", curr_time=now).name == "Mid"
    assert (
        SetSlotPrioritiesInput(
            rotation_id=rot_id,
            server_id=1,
            slot_id=slot_id,
            user_ids=(),
            curr_time=now,
        ).user_ids
        == ()
    )

    assert set(get_args(TerminalRotationCheckinStatus)) == set(RotationCheckinStatus) - {RotationCheckinStatus.PINGED}
    assert (
        ResolveCheckinInput(
            checkin_id=uuid4(),
            status=RotationCheckinStatus.CONFIRMED,
            resolved_at=now,
        ).status
        is RotationCheckinStatus.CONFIRMED
    )
    assert (
        ResolveCheckinInput.model_validate({"checkin_id": uuid4(), "status": " CONFIRMED ", "resolved_at": now}).status
        is RotationCheckinStatus.CONFIRMED
    )
    for bad_checkin_status in (RotationCheckinStatus.PINGED, "pinged", "bogus", 123):
        with pytest.raises(ValidationError) as exc_info:
            ResolveCheckinInput.model_validate(
                {"checkin_id": uuid4(), "status": bad_checkin_status, "resolved_at": now}
            )
        err = exc_info.value.errors()[0]
        assert err["loc"] == ("status",)
        assert err["type"] == "value_error"
        assert "confirmed, declined, expired, cancelled" in err["msg"]
        if bad_checkin_status in ("bogus", 123):
            assert "pinged" not in err["msg"]

    assert set(get_args(TerminalRotationFillStatus)) == set(RotationFillStatus) - {RotationFillStatus.ACTIVE}
    assert (
        CloseFillRequestInput(
            fill_request_id=uuid4(),
            status=RotationFillStatus.FILLED,
            curr_time=now,
        ).status
        is RotationFillStatus.FILLED
    )
    assert (
        CloseFillRequestInput.model_validate(
            {"fill_request_id": uuid4(), "status": " filled ", "curr_time": now}
        ).status
        is RotationFillStatus.FILLED
    )
    for bad_fill_status in (RotationFillStatus.ACTIVE, "active", "bogus", 123):
        with pytest.raises(ValidationError) as exc_info:
            CloseFillRequestInput.model_validate(
                {"fill_request_id": uuid4(), "status": bad_fill_status, "curr_time": now}
            )
        err = exc_info.value.errors()[0]
        assert err["loc"] == ("status",)
        assert err["type"] == "value_error"
        assert "filled, expired, cancelled" in err["msg"]
        if bad_fill_status in ("bogus", 123):
            assert "active" not in err["msg"]

    assert (
        StartPlaytimeSessionInput(
            rotation_id=rot_id,
            server_id=1,
            slot_id=slot_id,
            user_id=5,
            started_at=now,
        ).user_id
        == 5
    )
    assert (
        ClosePlaytimeSessionInput(
            session_id=session_id,
            ended_at=now,
            end_reason=RotationPlaytimeEndReason.DROPPED,
        ).end_reason
        is RotationPlaytimeEndReason.DROPPED
    )
    assert (
        GetRollingPlaytimeInput(
            rotation_id=rot_id,
            window_start_utc=_utc(0, 0),
            as_of_utc=now,
        ).user_ids
        is None
    )
    assert GetRollingPlaytimeInput(
        rotation_id=rot_id,
        window_start_utc=_utc(0, 0),
        as_of_utc=now,
        user_ids=(1, 1, 2),
    ).user_ids == (1, 2)
    with pytest.raises(ValidationError, match="as_of_utc cannot be earlier"):
        GetRollingPlaytimeInput(rotation_id=rot_id, window_start_utc=_utc(7, 0), as_of_utc=now)
    with pytest.raises(ValidationError):
        CreateRotationInput(
            server_id=MAX_BIGINT + 1,
            channel_id=1,
            name="Too Big",
            alias="big",
            created_by=1,
            curr_time=now,
        )
