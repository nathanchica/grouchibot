"""Unit tests for Pydantic input validators in `data.rotation_v2.validators`."""

from datetime import UTC, datetime, timedelta, timezone
from uuid import uuid4

import pytest
from pydantic import ValidationError

from data.rotation_v2.constants import (
    MAX_SHIFT_BLOCKS,
    ROTATION_DESCRIPTION_MAX_LENGTH,
    ROTATION_NAME_MAX_LENGTH,
    ROTATION_SLOT_NAME_MAX_LENGTH,
    ROTATION_TEAM_NAME_MAX_LENGTH,
    RotationBlockSource,
    RotationBlockState,
    RotationCheckinStatus,
    RotationFillReason,
    RotationFillStatus,
    RotationOptOutReason,
    RotationPlaytimeEndReason,
)
from data.rotation_v2.types import RotationBlockWrite, RotationOptOutWrite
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
    GetBlocksInput,
    GetRollingPlaytimeInput,
    GetRotationInput,
    GetSchedulingSnapshotInput,
    ListRotationMembersInput,
    ListRotationsInput,
    PruneHistoryInput,
    RecordOptOutsInput,
    RemoveMemberInput,
    RenameSlotInput,
    RenameTeamInput,
    ResolveCheckinInput,
    RosterUsersInput,
    RotationFieldErrorType,
    SearchSlotsInput,
    SearchTeamsInput,
    SetSlotPrioritiesInput,
    SetSlotSeedInput,
    StartPlaytimeSessionInput,
    StartRotationInput,
    StopRotationInput,
    UpdateBlocksStateInput,
    UpdateFillRequestProgressInput,
    UpdateRotationInput,
    UpsertBlocksInput,
)


def _utc(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, 19, hour, minute, 0, tzinfo=UTC)


def test_metadata_selectors_and_pagination_validators():
    now = _utc(6, 12)
    created = CreateRotationInput(
        server_id=1,
        channel_id=2,
        name="  Henesys   Map  ",
        alias="  Map_1 ",
        created_by=3,
        curr_time=now,
        description="x" * ROTATION_DESCRIPTION_MAX_LENGTH,
    )
    assert created.name == "Henesys Map"
    assert created.alias == "map_1"
    assert created.description is not None
    assert len(created.description) == ROTATION_DESCRIPTION_MAX_LENGTH

    with pytest.raises(ValidationError):
        CreateRotationInput(
            server_id=1,
            channel_id=2,
            name="Map",
            alias="cover",  # reserved alias
            created_by=3,
            curr_time=now,
        )

    with pytest.raises(ValidationError):
        CreateRotationInput(
            server_id=1,
            channel_id=2,
            name="Map",
            alias="ok",
            created_by=3,
            curr_time=now,
            description="x" * (ROTATION_DESCRIPTION_MAX_LENGTH + 1),
        )

    # Partial update detects whether any field was explicitly provided.
    noop_update = UpdateRotationInput(rotation_id=uuid4(), server_id=1, curr_time=now)
    assert noop_update.has_changes is False
    changed_update = UpdateRotationInput(rotation_id=uuid4(), server_id=1, curr_time=now, alias="new1")
    assert changed_update.has_changes is True
    assert changed_update.alias == "new1"

    # Lookup requires exactly one selector and server_id for alias/channel.
    with pytest.raises(ValidationError):
        GetRotationInput()
    with pytest.raises(ValidationError):
        GetRotationInput(server_id=1, rotation_id=uuid4(), alias="abc")
    with pytest.raises(ValidationError):
        GetRotationInput(alias="abc")
    assert GetRotationInput(rotation_id=uuid4()).alias is None

    # Pagination rejects negative pages.
    with pytest.raises(ValidationError):
        ListRotationsInput(server_id=1, page=-1)
    with pytest.raises(ValidationError):
        ListRotationMembersInput(rotation_id=uuid4(), server_id=1, page=-1)


def test_start_seed_and_slot_search_validators():
    now = _utc(6, 12)
    pst_half_hour = datetime(2026, 12, 18, 22, 30, 0, tzinfo=timezone(timedelta(hours=-8)))
    started = StartRotationInput(
        rotation_id=uuid4(),
        server_id=1,
        started_at=datetime(2026, 12, 19, 6, 0),
        horizon_end_utc=pst_half_hour,
    )
    assert started.horizon_end_utc == _utc(6, 30)

    with pytest.raises(ValidationError):
        StartRotationInput(
            rotation_id=uuid4(),
            server_id=1,
            started_at=now,
            horizon_end_utc=_utc(6, 15),
        )

    # Seed block count defaults to 1 and enforces 1..36 range.
    default_seed = SetSlotSeedInput(
        rotation_id=uuid4(),
        server_id=1,
        slot_id=uuid4(),
        user_id=9,
        curr_time=now,
    )
    assert default_seed.block_count == 1
    with pytest.raises(ValidationError):
        SetSlotSeedInput(
            rotation_id=uuid4(),
            server_id=1,
            slot_id=uuid4(),
            user_id=9,
            block_count=MAX_SHIFT_BLOCKS + 1,
            curr_time=now,
        )

    team_id = uuid4()
    slot_search = SearchSlotsInput(server_id=1, channel_id=2, team_id=team_id)
    assert slot_search.team_id == team_id


def test_block_and_opt_out_batch_validators():
    now = _utc(6, 12)
    slot_a, slot_b = uuid4(), uuid4()
    rot_id = uuid4()

    # Batch block writes reject duplicate slot keys and intra-batch double-booking.
    with pytest.raises(ValidationError, match="Duplicate block write for slot"):
        UpsertBlocksInput(
            rotation_id=rot_id,
            server_id=1,
            curr_time=now,
            blocks=(
                RotationBlockWrite(
                    slot_id=slot_a,
                    block_start_utc=_utc(7, 0),
                    user_id=1,
                    source=RotationBlockSource.AUTO,
                    state=RotationBlockState.UNCONFIRMED,
                ),
                RotationBlockWrite(
                    slot_id=slot_a,
                    block_start_utc=_utc(7, 0),
                    user_id=2,
                    source=RotationBlockSource.AUTO,
                    state=RotationBlockState.UNCONFIRMED,
                ),
            ),
        )
    with pytest.raises(ValidationError, match="Duplicate block write for user"):
        UpsertBlocksInput(
            rotation_id=rot_id,
            server_id=1,
            curr_time=now,
            blocks=(
                RotationBlockWrite(
                    slot_id=slot_a,
                    block_start_utc=_utc(7, 0),
                    user_id=1,
                    source=RotationBlockSource.AUTO,
                    state=RotationBlockState.UNCONFIRMED,
                ),
                RotationBlockWrite(
                    slot_id=slot_b,
                    block_start_utc=_utc(7, 0),
                    user_id=1,
                    source=RotationBlockSource.AUTO,
                    state=RotationBlockState.UNCONFIRMED,
                ),
            ),
        )

    # Batch opt-out writes reject duplicate keys; DeleteOptOutsInput coerces and dedupes reasons.
    opt_write = RotationOptOutWrite(
        rotation_id=rot_id,
        user_id=5,
        block_start_utc=_utc(7, 0),
        reason=RotationOptOutReason.COVER_REQUESTED,
    )
    with pytest.raises(ValidationError, match="Duplicate opt-out write"):
        RecordOptOutsInput(opt_outs=(opt_write, opt_write), curr_time=now)

    delete_opts = DeleteOptOutsInput(
        rotation_id=rot_id,
        user_id=5,
        block_starts_utc=(_utc(7, 0), _utc(7, 0)),
        reasons=["cover_requested", RotationOptOutReason.COVER_REQUESTED],  # type: ignore[list-item]
    )
    assert delete_opts.block_starts_utc == (_utc(7, 0),)
    assert delete_opts.reasons == (RotationOptOutReason.COVER_REQUESTED,)

    bulk_del = DeleteBlocksFromInput(rotation_id=rot_id, server_id=1, from_utc=_utc(6, 0))
    assert bulk_del.from_utc == _utc(6, 0)


def test_checkin_fill_and_prune_validators():
    now = _utc(6, 12)

    # Terminal transitions reject active/pinged statuses.
    with pytest.raises(ValidationError):
        ResolveCheckinInput(checkin_id=uuid4(), status=RotationCheckinStatus.PINGED, resolved_at=now)
    with pytest.raises(ValidationError):
        CloseFillRequestInput(fill_request_id=uuid4(), status=RotationFillStatus.ACTIVE, curr_time=now)

    # Check-in allows pre-start deadlines up to shift_start_utc inclusive.
    valid_checkin = CreateCheckinInput(
        rotation_id=uuid4(),
        slot_id=uuid4(),
        user_id=1,
        shift_start_utc=_utc(7, 0),
        shift_end_utc=_utc(8, 0),
        pinged_at=_utc(6, 45),
        deadline_at=_utc(6, 55),
    )
    assert valid_checkin.deadline_at == _utc(6, 55)
    boundary_checkin = CreateCheckinInput(
        rotation_id=uuid4(),
        slot_id=uuid4(),
        user_id=1,
        shift_start_utc=_utc(7, 0),
        shift_end_utc=_utc(8, 0),
        pinged_at=_utc(6, 45),
        deadline_at=_utc(7, 0),
    )
    assert boundary_checkin.deadline_at == boundary_checkin.shift_start_utc

    # Check-in validates deadline bounds and 18-hour shift cap.
    with pytest.raises(ValidationError, match="deadline_at cannot be earlier than pinged_at"):
        CreateCheckinInput(
            rotation_id=uuid4(),
            slot_id=uuid4(),
            user_id=1,
            shift_start_utc=_utc(7, 0),
            shift_end_utc=_utc(8, 0),
            pinged_at=_utc(6, 45),
            deadline_at=_utc(6, 44),
        )
    with pytest.raises(ValidationError, match="deadline_at cannot be after shift_start_utc"):
        CreateCheckinInput(
            rotation_id=uuid4(),
            slot_id=uuid4(),
            user_id=1,
            shift_start_utc=_utc(7, 0),
            shift_end_utc=_utc(8, 0),
            pinged_at=_utc(6, 45),
            deadline_at=_utc(7, 1),
        )
    with pytest.raises(ValidationError, match="18 hours"):
        CreateCheckinInput(
            rotation_id=uuid4(),
            slot_id=uuid4(),
            user_id=1,
            shift_start_utc=_utc(0, 0),
            shift_end_utc=_utc(18, 30),
            pinged_at=_utc(0, 0),
            deadline_at=_utc(0, 0),
        )

    # Fill requests validate gap containment and reject holder_user_id on non-cover reasons,
    # while allowing holder_user_id=None for pre-start imminent cover requests.
    with pytest.raises(ValidationError):
        CreateFillRequestInput(
            rotation_id=uuid4(),
            slot_id=uuid4(),
            reason=RotationFillReason.COVER_REQUESTED,
            gap_start_utc=_utc(7, 0),
            gap_end_utc=_utc(8, 0),
            current_target_block_utc=_utc(8, 0),
            curr_time=now,
        )
    pre_start_cover_input = CreateFillRequestInput(
        rotation_id=uuid4(),
        slot_id=uuid4(),
        holder_user_id=None,
        reason=RotationFillReason.COVER_REQUESTED,
        gap_start_utc=_utc(7, 0),
        gap_end_utc=_utc(8, 0),
        current_target_block_utc=_utc(7, 0),
        curr_time=now,
    )
    assert pre_start_cover_input.holder_user_id is None
    with pytest.raises(ValidationError, match="cover_requested"):
        CreateFillRequestInput(
            rotation_id=uuid4(),
            slot_id=uuid4(),
            holder_user_id=5,
            reason=RotationFillReason.CHECKIN_DECLINED,
            gap_start_utc=_utc(7, 0),
            gap_end_utc=_utc(8, 0),
            current_target_block_utc=_utc(7, 0),
            curr_time=now,
        )

    noop_fill = UpdateFillRequestProgressInput(fill_request_id=uuid4(), curr_time=now)
    assert noop_fill.has_changes is False
    reset_fill = UpdateFillRequestProgressInput(fill_request_id=uuid4(), curr_time=now, pinged_user_ids=())
    assert reset_fill.has_changes is True
    assert reset_fill.pinged_user_ids == []

    # Non-nullable progress fields reject None and use UNSET when omitted.
    with pytest.raises(ValidationError):
        UpdateFillRequestProgressInput(fill_request_id=uuid4(), curr_time=now, pinged_user_ids=None)  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        UpdateFillRequestProgressInput(fill_request_id=uuid4(), curr_time=now, current_target_block_utc=None)  # type: ignore[arg-type]
    clear_next_ping = UpdateFillRequestProgressInput(fill_request_id=uuid4(), curr_time=now, next_ping_at=None)
    assert clear_next_ping.has_changes is True
    assert clear_next_ping.next_ping_at is None
    update_target = UpdateFillRequestProgressInput(
        fill_request_id=uuid4(),
        curr_time=now,
        current_target_block_utc=_utc(7, 30),
    )
    assert update_target.has_changes is True
    assert update_target.current_target_block_utc == _utc(7, 30)

    # StartRotationInput enforces initial_blocks fall within [floor_30m(started_at), horizon_end_utc).
    slot_id = uuid4()
    valid_start_block = RotationBlockWrite(
        slot_id=slot_id,
        block_start_utc=_utc(6, 0),
        user_id=5,
        source=RotationBlockSource.SEED,
        state=RotationBlockState.CONFIRMED,
    )
    start_with_seed = StartRotationInput(
        rotation_id=uuid4(),
        server_id=1,
        started_at=_utc(6, 12),
        horizon_end_utc=_utc(8, 0),
        initial_blocks=(valid_start_block,),
    )
    assert len(start_with_seed.initial_blocks) == 1
    with pytest.raises(ValidationError, match="initial_blocks must fall within"):
        StartRotationInput(
            rotation_id=uuid4(),
            server_id=1,
            started_at=_utc(6, 12),
            horizon_end_utc=_utc(8, 0),
            initial_blocks=(
                RotationBlockWrite(
                    slot_id=slot_id,
                    block_start_utc=_utc(5, 30),
                    user_id=5,
                    source=RotationBlockSource.SEED,
                    state=RotationBlockState.CONFIRMED,
                ),
            ),
        )
    with pytest.raises(ValidationError, match="initial_blocks must fall within"):
        StartRotationInput(
            rotation_id=uuid4(),
            server_id=1,
            started_at=_utc(6, 12),
            horizon_end_utc=_utc(8, 0),
            initial_blocks=(
                RotationBlockWrite(
                    slot_id=slot_id,
                    block_start_utc=_utc(8, 0),
                    user_id=5,
                    source=RotationBlockSource.SEED,
                    state=RotationBlockState.CONFIRMED,
                ),
            ),
        )

    # GetSchedulingSnapshotInput validates both block and history windows.
    snap = GetSchedulingSnapshotInput(
        rotation_id=uuid4(),
        server_id=1,
        window_start_utc=_utc(6, 0),
        window_end_utc=_utc(8, 0),
        history_start_utc=_utc(0, 0),
        as_of_utc=now,
    )
    assert snap.as_of_utc == now
    snap_equal_start = GetSchedulingSnapshotInput(
        rotation_id=uuid4(),
        server_id=1,
        window_start_utc=_utc(6, 0),
        window_end_utc=_utc(8, 0),
        history_start_utc=_utc(6, 0),
        as_of_utc=now,
    )
    assert snap_equal_start.history_start_utc == snap_equal_start.window_start_utc
    with pytest.raises(ValidationError, match="window_end_utc must be after window_start_utc"):
        GetSchedulingSnapshotInput(
            rotation_id=uuid4(),
            server_id=1,
            window_start_utc=_utc(8, 0),
            window_end_utc=_utc(8, 0),
            history_start_utc=_utc(0, 0),
            as_of_utc=now,
        )
    with pytest.raises(ValidationError, match="as_of_utc cannot be earlier than history_start_utc"):
        GetSchedulingSnapshotInput(
            rotation_id=uuid4(),
            server_id=1,
            window_start_utc=_utc(6, 0),
            window_end_utc=_utc(8, 0),
            history_start_utc=_utc(6, 0),
            as_of_utc=_utc(5, 30),
        )
    with pytest.raises(ValidationError, match="history_start_utc must be on or before window_start_utc"):
        GetSchedulingSnapshotInput(
            rotation_id=uuid4(),
            server_id=1,
            window_start_utc=_utc(6, 0),
            window_end_utc=_utc(8, 0),
            history_start_utc=_utc(7, 0),
            as_of_utc=_utc(7, 30),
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


def test_unset_partial_updates_emit_single_clean_error():
    now = _utc(6, 12)
    rot_id = uuid4()
    fill_id = uuid4()

    for field_name, bad_value, expected_type in (
        ("alias", "cover", RotationFieldErrorType.ALIAS_RESERVED.value),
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
            UpdateRotationInput(rotation_id=rot_id, server_id=1, curr_time=now, **{field_name: bad_value})  # type: ignore[arg-type]
        errors = exc_info.value.errors()
        assert len(errors) == 1, f"Expected 1 error for {field_name}={bad_value!r}, got {errors}"
        assert errors[0]["loc"] == (field_name,)
        assert errors[0]["type"] == expected_type

    for field_name, bad_value, expected_type in (
        ("pinged_user_ids", None, "value_error"),
        ("current_target_block_utc", None, "value_error"),
        ("current_target_block_utc", _utc(6, 15), RotationFieldErrorType.BLOCK_NOT_ALIGNED.value),
        ("next_ping_at", "bad", "value_error"),
        ("prompt_message_id", 0, "value_error"),
    ):
        with pytest.raises(ValidationError) as exc_info:
            UpdateFillRequestProgressInput(fill_request_id=fill_id, curr_time=now, **{field_name: bad_value})  # type: ignore[arg-type]
        errors = exc_info.value.errors()
        assert len(errors) == 1, f"Expected 1 error for {field_name}={bad_value!r}, got {errors}"
        assert errors[0]["loc"] == (field_name,)
        assert errors[0]["type"] == expected_type


def test_field_error_codes_and_alias_prefix():
    now = _utc(6, 12)
    rot_id = uuid4()
    team_id = uuid4()
    slot_id = uuid4()

    assert ListRotationsInput(server_id=1, alias_prefix="   ").alias_prefix == ""
    assert ListRotationsInput(server_id=1, alias_prefix="bad!prefix").alias_prefix is None
    assert ListRotationsInput(server_id=1, alias_prefix="  Map_1 ").alias_prefix == "map_1"

    for factory, expected_type in (
        (
            lambda: CreateRotationInput(server_id=1, channel_id=2, name="  ", alias="ok", created_by=3, curr_time=now),
            RotationFieldErrorType.NAME_MISSING,
        ),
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
            lambda: SetSlotSeedInput(
                rotation_id=rot_id,
                server_id=1,
                slot_id=slot_id,
                user_id=5,
                block_count=0,
                curr_time=now,
            ),
            RotationFieldErrorType.SEED_BLOCK_COUNT_INVALID,
        ),
        (
            lambda: DeleteBlocksFromInput(rotation_id=rot_id, server_id=1, from_utc=_utc(6, 15)),
            RotationFieldErrorType.BLOCK_NOT_ALIGNED,
        ),
    ):
        with pytest.raises(ValidationError) as exc_info:
            factory()
        assert exc_info.value.errors()[0]["type"] == expected_type.value


def test_upsert_blocks_horizon_delete_opt_outs_and_remaining_inputs():
    now = _utc(6, 12)
    rot_id = uuid4()
    team_id = uuid4()
    slot_id = uuid4()
    session_id = uuid4()

    block_at_7 = RotationBlockWrite(
        slot_id=slot_id,
        block_start_utc=_utc(7, 0),
        user_id=5,
        source=RotationBlockSource.AUTO,
        state=RotationBlockState.UNCONFIRMED,
    )
    # Horizon-only advance is permitted, while completely empty upsert is rejected.
    horizon_only = UpsertBlocksInput(
        rotation_id=rot_id,
        server_id=1,
        blocks=(),
        curr_time=now,
        horizon_end_utc=_utc(8, 0),
    )
    assert horizon_only.horizon_end_utc == _utc(8, 0)
    with pytest.raises(ValidationError, match="blocks must be non-empty"):
        UpsertBlocksInput(rotation_id=rot_id, server_id=1, blocks=(), curr_time=now, horizon_end_utc=None)
    with pytest.raises(ValidationError, match="horizon_end_utc must be after curr_time"):
        UpsertBlocksInput(
            rotation_id=rot_id,
            server_id=1,
            blocks=(),
            curr_time=now,
            horizon_end_utc=_utc(6, 0),
        )
    with pytest.raises(ValidationError, match="blocks must start before horizon_end_utc"):
        UpsertBlocksInput(
            rotation_id=rot_id,
            server_id=1,
            blocks=(block_at_7,),
            curr_time=now,
            horizon_end_utc=_utc(7, 0),
        )

    # DeleteOptOutsInput rejects empty reason sequences and accepts None for unfiltered deletes.
    assert (
        DeleteOptOutsInput(
            rotation_id=rot_id,
            user_id=5,
            block_starts_utc=(_utc(7, 0),),
            reasons=None,
        ).reasons
        is None
    )
    with pytest.raises(ValidationError):
        DeleteOptOutsInput(rotation_id=rot_id, user_id=5, block_starts_utc=(_utc(7, 0),), reasons=())
    with pytest.raises(ValidationError):
        DeleteOptOutsInput(rotation_id=rot_id, user_id=5, block_starts_utc=(_utc(7, 0),), reasons=[])  # type: ignore[arg-type]

    # Remaining input models.
    assert StopRotationInput(rotation_id=rot_id, server_id=1, curr_time=now).allow_already_stopped is False
    assert RosterUsersInput(rotation_id=rot_id, server_id=1, user_ids=[1, "1", 2], curr_time=now).user_ids == [1, 2]  # type: ignore[list-item]
    assert RemoveMemberInput(rotation_id=rot_id, server_id=1, user_id=5, curr_time=now).user_id == 5
    assert (
        RenameTeamInput(rotation_id=rot_id, server_id=1, team_id=team_id, name="  Ch 20 ", curr_time=now).name
        == "Ch 20"
    )
    assert RenameSlotInput(rotation_id=rot_id, server_id=1, slot_id=slot_id, name=" Mid ", curr_time=now).name == "Mid"
    assert SetSlotPrioritiesInput(
        rotation_id=rot_id,
        server_id=1,
        slot_id=slot_id,
        user_ids=[2, 2, 3],
        curr_time=now,
    ).user_ids == [2, 3]
    assert SearchTeamsInput(server_id=1, channel_id=2, query="ch").query == "ch"
    with pytest.raises(ValidationError):
        SearchTeamsInput(server_id=1, channel_id=2, limit=0)

    blocks_query = GetBlocksInput(
        rotation_id=rot_id,
        server_id=1,
        start_utc=_utc(6, 0),
        end_utc=_utc(7, 0),
    )
    assert blocks_query.end_utc == _utc(7, 0)
    with pytest.raises(ValidationError, match="end_utc must be after start_utc"):
        GetBlocksInput(rotation_id=rot_id, server_id=1, start_utc=_utc(7, 0), end_utc=_utc(7, 0))

    assert DeleteBlocksInput(
        rotation_id=rot_id,
        server_id=1,
        slot_id=slot_id,
        block_starts_utc=(_utc(7, 0), _utc(7, 0)),
    ).block_starts_utc == (_utc(7, 0),)
    with pytest.raises(ValidationError):
        DeleteBlocksInput(rotation_id=rot_id, server_id=1, slot_id=slot_id, block_starts_utc=())

    assert (
        UpdateBlocksStateInput(
            rotation_id=rot_id,
            server_id=1,
            slot_id=slot_id,
            block_starts_utc=(_utc(7, 0),),
            new_state="confirmed",  # type: ignore[arg-type]
            curr_time=now,
        ).new_state
        is RotationBlockState.CONFIRMED
    )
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
            end_reason="dropped",  # type: ignore[arg-type]
        ).end_reason
        is RotationPlaytimeEndReason.DROPPED
    )
    rolling = GetRollingPlaytimeInput(
        rotation_id=rot_id,
        window_start_utc=_utc(0, 0),
        as_of_utc=now,
        user_ids=[5, 5],
    )
    assert rolling.user_ids == [5]
    with pytest.raises(ValidationError, match="as_of_utc cannot be earlier than window_start_utc"):
        GetRollingPlaytimeInput(rotation_id=rot_id, window_start_utc=_utc(8, 0), as_of_utc=now)
