"""Unit tests for frozen rotation v2 DTOs and invariants."""

from dataclasses import FrozenInstanceError
from datetime import UTC, datetime
from uuid import uuid4

import pytest

from data.common.validators import MAX_BIGINT
from data.rotation_v2.constants import (
    MAX_STICKY_CLAIMABLE_GAPS,
    RotationAccess,
    RotationBlockSource,
    RotationBlockState,
    RotationCheckinStatus,
    RotationFillReason,
    RotationFillStatus,
    RotationOptOutReason,
    RotationPlaytimeEndReason,
    RotationStatus,
    RotationWakeKind,
)
from data.rotation_v2.types import (
    CachedRotationChannelBinding,
    ClaimableGapDescriptor,
    NextWakeDescriptor,
    RemoveMemberResult,
    RosterBatchResult,
    RotationBlockRecord,
    RotationBlockWrite,
    RotationCheckinRecord,
    RotationFillRequestRecord,
    RotationLeaderRecord,
    RotationListEntry,
    RotationListPage,
    RotationMemberRecord,
    RotationMembersPage,
    RotationOptOutRecord,
    RotationOptOutWrite,
    RotationPlaytimeSessionRecord,
    RotationPlaytimeTotalRecord,
    RotationPruneResult,
    RotationRecord,
    RotationSchedulingSnapshot,
    RotationShiftRun,
    RotationSlotAutocompleteEntry,
    RotationSlotRecord,
    RotationSlotSummary,
    RotationSummary,
    RotationTeamAutocompleteEntry,
    RotationTeamRecord,
    RotationTeamSummary,
    RunningRotationRef,
    StickyChannelState,
    UserRotationMembershipRef,
)


def _utc(hour: int, minute: int = 0, second: int = 0) -> datetime:
    return datetime(2026, 12, 19, hour, minute, second, tzinfo=UTC)


def test_rotation_slot_and_running_ref_invariants():
    now = _utc(6, 0)
    rot = RotationRecord(
        id=uuid4(),
        server_id=1,
        channel_id=2,
        name="Map",
        alias="map1",
        access=RotationAccess.PUBLIC,
        description=None,
        role_id=None,
        status=RotationStatus.RUNNING,
        horizon_end_utc=_utc(7, 0),
        sticky_message_id=None,
        started_at=now,
        created_by=10,
        created_at=now,
        updated_at=now,
    )
    with pytest.raises(FrozenInstanceError):
        rot.alias = "other"  # type: ignore[misc]

    with pytest.raises(ValueError, match="horizon_end_utc must be None"):
        RotationRecord(
            id=uuid4(),
            server_id=1,
            channel_id=2,
            name="Map",
            alias="map1",
            access=RotationAccess.PUBLIC,
            description=None,
            role_id=None,
            status=RotationStatus.STOPPED,
            horizon_end_utc=_utc(7, 0),
            sticky_message_id=None,
            started_at=None,
            created_by=10,
            created_at=now,
            updated_at=now,
        )

    with pytest.raises(ValueError, match="started_at must be set"):
        RotationRecord(
            id=uuid4(),
            server_id=1,
            channel_id=2,
            name="Map",
            alias="map1",
            access=RotationAccess.PUBLIC,
            description=None,
            role_id=None,
            status=RotationStatus.RUNNING,
            horizon_end_utc=_utc(7, 0),
            sticky_message_id=None,
            started_at=None,
            created_by=10,
            created_at=now,
            updated_at=now,
        )

    ref = RunningRotationRef(
        rotation_id=rot.id,
        server_id=1,
        channel_id=2,
        alias="map1",
        horizon_end_utc=_utc(7, 0),
        sticky_message_id=None,
        started_at=datetime(2026, 12, 19, 6, 0),
    )
    assert ref.started_at.tzinfo is UTC

    with pytest.raises(ValueError, match="must both be set or None"):
        RotationSlotRecord(
            id=uuid4(),
            rotation_id=rot.id,
            team_id=uuid4(),
            name="Top",
            sort_order=1,
            seeded_user_id=5,
            seeded_block_count=None,
            priority_user_ids=(),
            created_at=now,
            updated_at=now,
        )


def test_block_and_shift_run_invariants():
    now = _utc(6, 0)
    rot_id = uuid4()

    # Seed and claim blocks cannot be unconfirmed.
    with pytest.raises(ValueError, match="cannot have state 'unconfirmed'"):
        RotationBlockWrite(
            slot_id=uuid4(),
            block_start_utc=_utc(6, 0),
            user_id=1,
            source=RotationBlockSource.CLAIM,
            state=RotationBlockState.UNCONFIRMED,
        )

    block = RotationBlockRecord(
        slot_id=uuid4(),
        block_start_utc=_utc(6, 30),
        rotation_id=rot_id,
        server_id=1,
        user_id=5,
        source=RotationBlockSource.AUTO,
        state=RotationBlockState.UNCONFIRMED,
        starts_new_stint=False,
        created_at=now,
        updated_at=now,
    )
    assert block.block_end_utc == _utc(7, 0)

    run = RotationShiftRun(
        rotation_id=rot_id,
        slot_id=block.slot_id,
        user_id=5,
        start_utc=_utc(6, 0),
        end_utc=_utc(8, 30),
        state=RotationBlockState.CONFIRMED,
        sources=(RotationBlockSource.AUTO,),
    )
    assert run.block_count == 5

    with pytest.raises(ValueError, match="non-empty tuple"):
        RotationShiftRun(
            rotation_id=rot_id,
            slot_id=block.slot_id,
            user_id=5,
            start_utc=_utc(6, 0),
            end_utc=_utc(8, 30),
            state=RotationBlockState.CONFIRMED,
            sources=(),
        )


def test_checkin_fill_opt_out_and_playtime_dto_invariants():
    now = _utc(6, 0)
    rot_id = uuid4()
    slot_id = uuid4()

    active_session = RotationPlaytimeSessionRecord(
        id=uuid4(),
        rotation_id=rot_id,
        server_id=1,
        slot_id=slot_id,
        user_id=5,
        started_at=_utc(6, 12, 10),
        ended_at=None,
        end_reason=None,
        created_at=now,
    )
    assert active_session.is_active is True
    assert active_session.elapsed_seconds(as_of_utc=_utc(6, 13, 15)) == 65

    with pytest.raises(ValueError, match="slot_id must be set while session is active"):
        RotationPlaytimeSessionRecord(
            id=uuid4(),
            rotation_id=rot_id,
            server_id=1,
            slot_id=None,
            user_id=5,
            started_at=_utc(6, 12, 10),
            ended_at=None,
            end_reason=None,
            created_at=now,
        )

    valid_checkin = RotationCheckinRecord(
        id=uuid4(),
        rotation_id=rot_id,
        slot_id=slot_id,
        user_id=5,
        shift_start_utc=_utc(7, 0),
        shift_end_utc=_utc(8, 0),
        status=RotationCheckinStatus.PINGED,
        message_id=None,
        pinged_at=_utc(6, 45),
        deadline_at=_utc(6, 55),
        resolved_at=None,
        created_at=now,
        updated_at=now,
    )
    assert valid_checkin.deadline_at == _utc(6, 55)
    boundary_checkin = RotationCheckinRecord(
        id=uuid4(),
        rotation_id=rot_id,
        slot_id=slot_id,
        user_id=5,
        shift_start_utc=_utc(7, 0),
        shift_end_utc=_utc(8, 0),
        status=RotationCheckinStatus.PINGED,
        message_id=None,
        pinged_at=_utc(6, 45),
        deadline_at=_utc(7, 0),
        resolved_at=None,
        created_at=now,
        updated_at=now,
    )
    assert boundary_checkin.deadline_at == boundary_checkin.shift_start_utc

    with pytest.raises(ValueError, match="deadline_at cannot be earlier than pinged_at"):
        RotationCheckinRecord(
            id=uuid4(),
            rotation_id=rot_id,
            slot_id=slot_id,
            user_id=5,
            shift_start_utc=_utc(7, 0),
            shift_end_utc=_utc(8, 0),
            status=RotationCheckinStatus.PINGED,
            message_id=None,
            pinged_at=_utc(6, 45),
            deadline_at=_utc(6, 44),
            resolved_at=None,
            created_at=now,
            updated_at=now,
        )
    with pytest.raises(ValueError, match="deadline_at cannot be after shift_start_utc"):
        RotationCheckinRecord(
            id=uuid4(),
            rotation_id=rot_id,
            slot_id=slot_id,
            user_id=5,
            shift_start_utc=_utc(7, 0),
            shift_end_utc=_utc(8, 0),
            status=RotationCheckinStatus.PINGED,
            message_id=None,
            pinged_at=_utc(6, 45),
            deadline_at=_utc(7, 1),
            resolved_at=None,
            created_at=now,
            updated_at=now,
        )

    with pytest.raises(ValueError, match="resolved_at must be set"):
        RotationCheckinRecord(
            id=uuid4(),
            rotation_id=rot_id,
            slot_id=slot_id,
            user_id=5,
            shift_start_utc=_utc(7, 0),
            shift_end_utc=_utc(8, 0),
            status=RotationCheckinStatus.CONFIRMED,
            message_id=None,
            pinged_at=_utc(6, 45),
            deadline_at=_utc(6, 55),
            resolved_at=None,
            created_at=now,
            updated_at=now,
        )

    fill = RotationFillRequestRecord(
        id=uuid4(),
        rotation_id=rot_id,
        slot_id=slot_id,
        holder_user_id=5,
        requested_by_user_id=5,
        reason=RotationFillReason.COVER_REQUESTED,
        gap_start_utc=_utc(6, 0),
        gap_end_utc=_utc(7, 0),
        current_target_block_utc=_utc(6, 30),
        status=RotationFillStatus.ACTIVE,
        pinged_user_ids=(6, 7),
        next_ping_at=_utc(6, 35),
        prompt_message_id=123,
        created_at=now,
        updated_at=now,
    )
    assert fill.current_target_block_utc == _utc(6, 30)

    # Pre-start imminent cover keeps reason=COVER_REQUESTED with holder_user_id=None.
    pre_start_cover_record = RotationFillRequestRecord(
        id=uuid4(),
        rotation_id=rot_id,
        slot_id=slot_id,
        holder_user_id=None,
        requested_by_user_id=5,
        reason=RotationFillReason.COVER_REQUESTED,
        gap_start_utc=_utc(6, 0),
        gap_end_utc=_utc(7, 0),
        current_target_block_utc=_utc(6, 0),
        status=RotationFillStatus.ACTIVE,
        pinged_user_ids=(),
        next_ping_at=None,
        prompt_message_id=None,
        created_at=now,
        updated_at=now,
    )
    assert pre_start_cover_record.holder_user_id is None

    with pytest.raises(ValueError, match="cover_requested"):
        RotationFillRequestRecord(
            id=uuid4(),
            rotation_id=rot_id,
            slot_id=slot_id,
            holder_user_id=5,
            requested_by_user_id=5,
            reason=RotationFillReason.SLOT_UNASSIGNED,
            gap_start_utc=_utc(6, 0),
            gap_end_utc=_utc(7, 0),
            current_target_block_utc=_utc(6, 0),
            status=RotationFillStatus.ACTIVE,
            pinged_user_ids=(),
            next_ping_at=None,
            prompt_message_id=None,
            created_at=now,
            updated_at=now,
        )

    with pytest.raises(ValueError, match="next_ping_at must be None"):
        RotationFillRequestRecord(
            id=uuid4(),
            rotation_id=rot_id,
            slot_id=slot_id,
            holder_user_id=None,
            requested_by_user_id=None,
            reason=RotationFillReason.SLOT_UNASSIGNED,
            gap_start_utc=_utc(6, 0),
            gap_end_utc=_utc(7, 0),
            current_target_block_utc=_utc(6, 0),
            status=RotationFillStatus.FILLED,
            pinged_user_ids=(),
            next_ping_at=_utc(6, 35),
            prompt_message_id=None,
            created_at=now,
            updated_at=now,
        )

    opt_out = RotationOptOutWrite(
        rotation_id=rot_id,
        user_id=5,
        block_start_utc=_utc(7, 0),
        reason=RotationOptOutReason.COVER_REQUESTED,
    )
    assert opt_out.block_start_utc == _utc(7, 0)


def test_sticky_state_and_channel_binding_descriptors():
    rot_id = uuid4()
    gaps = tuple(
        ClaimableGapDescriptor(
            slot_id=uuid4(),
            team_name="Team 1",
            slot_name=f"Slot {i}",
            gap_start_utc=_utc(6, 0),
            gap_end_utc=_utc(6, 30),
        )
        for i in range(MAX_STICKY_CLAIMABLE_GAPS + 1)
    )
    with pytest.raises(ValueError, match=f"cannot exceed {MAX_STICKY_CLAIMABLE_GAPS}"):
        StickyChannelState(
            server_id=1,
            channel_id=2,
            rotation_id=rot_id,
            sticky_message_id=10,
            last_seen_message_id=10,
            claimable_gaps=gaps,
        )

    binding = CachedRotationChannelBinding(
        server_id=1,
        channel_id=2,
        rotation_id=rot_id,
        alias="map1",
        status=RotationStatus.RUNNING,
    )
    assert binding.is_running is True


def test_dto_contract_parity_and_projection_invariants():
    now = _utc(6, 0)
    rot_id = uuid4()
    team_id = uuid4()
    slot_id = uuid4()

    # RotationRecord validates description and horizon_end_utc > started_at.
    with pytest.raises(ValueError, match="visible characters"):
        RotationRecord(
            id=rot_id,
            server_id=1,
            channel_id=2,
            name="Map",
            alias="map1",
            access=RotationAccess.PUBLIC,
            description="   ",
            role_id=None,
            status=RotationStatus.STOPPED,
            horizon_end_utc=None,
            sticky_message_id=None,
            started_at=None,
            created_by=10,
            created_at=now,
            updated_at=now,
        )
    with pytest.raises(ValueError, match="horizon_end_utc must be after started_at"):
        RotationRecord(
            id=rot_id,
            server_id=1,
            channel_id=2,
            name="Map",
            alias="map1",
            access=RotationAccess.PUBLIC,
            description=None,
            role_id=None,
            status=RotationStatus.RUNNING,
            horizon_end_utc=_utc(6, 0),
            sticky_message_id=None,
            started_at=_utc(6, 0),
            created_by=10,
            created_at=now,
            updated_at=now,
        )

    # RunningRotationRef also enforces horizon_end_utc > started_at and visible alias.
    with pytest.raises(ValueError, match="horizon_end_utc must be after started_at"):
        RunningRotationRef(
            rotation_id=rot_id,
            server_id=1,
            channel_id=2,
            alias="map1",
            horizon_end_utc=_utc(6, 0),
            sticky_message_id=None,
            started_at=_utc(6, 30),
        )
    with pytest.raises(ValueError, match="visible characters"):
        RunningRotationRef(
            rotation_id=rot_id,
            server_id=1,
            channel_id=2,
            alias="   ",
            horizon_end_utc=_utc(7, 0),
            sticky_message_id=None,
            started_at=_utc(6, 0),
        )

    # RotationShiftRun rejects unconfirmed CLAIM/SEED sources and non-tuple sources.
    with pytest.raises(ValueError, match="cannot have state 'unconfirmed'"):
        RotationShiftRun(
            rotation_id=rot_id,
            slot_id=slot_id,
            user_id=5,
            start_utc=_utc(6, 0),
            end_utc=_utc(7, 0),
            state=RotationBlockState.UNCONFIRMED,
            sources=(RotationBlockSource.CLAIM,),
        )
    with pytest.raises(ValueError, match="non-empty tuple"):
        RotationShiftRun(
            rotation_id=rot_id,
            slot_id=slot_id,
            user_id=5,
            start_utc=_utc(6, 0),
            end_utc=_utc(7, 0),
            state=RotationBlockState.CONFIRMED,
            sources=[RotationBlockSource.AUTO],  # type: ignore[arg-type]
        )

    # RotationBlockRecord and RotationBlockWrite reject non-boolean starts_new_stint.
    with pytest.raises(ValueError, match="starts_new_stint must be a boolean"):
        RotationBlockWrite(
            slot_id=slot_id,
            block_start_utc=_utc(6, 0),
            user_id=5,
            source=RotationBlockSource.AUTO,
            state=RotationBlockState.CONFIRMED,
            starts_new_stint=1,  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError, match="starts_new_stint must be a boolean"):
        RotationBlockRecord(
            slot_id=slot_id,
            block_start_utc=_utc(6, 0),
            rotation_id=rot_id,
            server_id=1,
            user_id=5,
            source=RotationBlockSource.AUTO,
            state=RotationBlockState.CONFIRMED,
            starts_new_stint=0,  # type: ignore[arg-type]
            created_at=now,
            updated_at=now,
        )

    # Projection and result DTOs validate paired fields, enums, counts, and tuple types.
    with pytest.raises(ValueError, match="must both be set or None"):
        RotationSlotSummary(
            slot_id=slot_id,
            team_id=team_id,
            name="Top",
            sort_order=1,
            seeded_user_id=5,
            seeded_block_count=None,
        )
    with pytest.raises(ValueError, match="active_user_id and active_state"):
        RotationSlotSummary(
            slot_id=slot_id,
            team_id=team_id,
            name="Top",
            sort_order=1,
            active_user_id=None,
            active_state=RotationBlockState.CONFIRMED,
        )
    slot_summary = RotationSlotSummary(slot_id=slot_id, team_id=team_id, name="Top", sort_order=1)
    team_summary = RotationTeamSummary(
        team_id=team_id, name="Team 1", sort_order=1, slot_count=1, slots=(slot_summary,)
    )
    rot_record = RotationRecord(
        id=rot_id,
        server_id=1,
        channel_id=2,
        name="Map",
        alias="map1",
        access=RotationAccess.PUBLIC,
        description=None,
        role_id=None,
        status=RotationStatus.STOPPED,
        horizon_end_utc=None,
        sticky_message_id=None,
        started_at=None,
        created_by=10,
        created_at=now,
        updated_at=now,
    )
    summary = RotationSummary(rotation=rot_record, leader_ids=(10,), member_count=1, teams=(team_summary,))
    assert summary.slot_count == 1
    assert summary.team_count == 1

    with pytest.raises(ValueError, match="RotationAccess"):
        RotationListEntry(
            rotation_id=rot_id,
            server_id=1,
            channel_id=2,
            name="Map",
            alias="map1",
            access="public",  # type: ignore[arg-type]
            status=RotationStatus.STOPPED,
            team_count=1,
            slot_count=1,
            member_count=1,
            leader_ids=(),
        )
    list_entry = RotationListEntry(
        rotation_id=rot_id,
        server_id=1,
        channel_id=2,
        name="Map",
        alias="map1",
        access=RotationAccess.PUBLIC,
        status=RotationStatus.STOPPED,
        team_count=1,
        slot_count=1,
        member_count=1,
        leader_ids=(10,),
    )
    with pytest.raises(ValueError, match="page_size must be a positive integer"):
        RotationListPage(entries=(list_entry,), page=0, page_size=0, total_count=1, total_pages=1)

    member = RotationMemberRecord(rotation_id=rot_id, user_id=5, joined_at=now, sort_order=1)
    with pytest.raises(ValueError, match="page_size must be a positive integer"):
        RotationMembersPage(members=(member,), page=0, page_size=0, total_count=1, total_pages=1)

    with pytest.raises(ValueError, match="visible characters"):
        RotationTeamAutocompleteEntry(team_id=team_id, name="   ", sort_order=1)
    with pytest.raises(ValueError, match="visible characters"):
        RotationSlotAutocompleteEntry(
            slot_id=slot_id,
            team_id=team_id,
            team_name="Team 1",
            slot_name=" ",
            team_sort_order=1,
            slot_sort_order=1,
        )
    with pytest.raises(ValueError, match="is_roster_member must be a boolean"):
        UserRotationMembershipRef(
            server_id=1,
            rotation_id=rot_id,
            status=RotationStatus.RUNNING,
            is_roster_member=1,  # type: ignore[arg-type]
            has_active_or_future_blocks=False,
        )

    team_rec = RotationTeamRecord(
        id=team_id, rotation_id=rot_id, name="Team 1", sort_order=1, created_at=now, updated_at=now
    )
    slot_rec = RotationSlotRecord(
        id=slot_id,
        rotation_id=rot_id,
        team_id=team_id,
        name="Top",
        sort_order=1,
        seeded_user_id=None,
        seeded_block_count=None,
        priority_user_ids=(),
        created_at=now,
        updated_at=now,
    )
    snapshot = RotationSchedulingSnapshot(
        rotation=rot_record,
        teams=(team_rec,),
        slots=(slot_rec,),
        members=(member,),
        rolling_7d_playtime_seconds=((5, 1800),),
    )
    assert snapshot.rolling_7d_playtime_seconds == ((5, 1800),)
    with pytest.raises(ValueError, match="non-negative integer"):
        RotationSchedulingSnapshot(
            rotation=rot_record,
            teams=(team_rec,),
            slots=(slot_rec,),
            members=(member,),
            rolling_7d_playtime_seconds=((5, -1),),
        )

    with pytest.raises(ValueError, match="tuple of positive integers"):
        RosterBatchResult(rotation_id=rot_id, changed_user_ids=[5], skipped_user_ids=())  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="non-negative integer"):
        RemoveMemberResult(rotation_id=rot_id, user_id=5, removed=True, priorities_deleted=-1)

    # RosterBatchResult rejects overlapping changed and skipped users.
    with pytest.raises(ValueError, match="must be disjoint"):
        RosterBatchResult(rotation_id=rot_id, changed_user_ids=(5, 6), skipped_user_ids=(6, 7))

    # RotationSchedulingSnapshot rejects duplicate user_id keys in rolling_7d_playtime_seconds.
    with pytest.raises(ValueError, match="Duplicate user_id '5'"):
        RotationSchedulingSnapshot(
            rotation=rot_record,
            teams=(team_rec,),
            slots=(slot_rec,),
            members=(member,),
            rolling_7d_playtime_seconds=((5, 1800), (5, 3600)),
        )

    # Write DTOs enforce PostgreSQL BIGINT upper bound on snowflake IDs.
    with pytest.raises(ValueError, match="user_id must be a positive integer"):
        RotationBlockWrite(
            slot_id=slot_id,
            block_start_utc=_utc(6, 0),
            user_id=MAX_BIGINT + 1,
            source=RotationBlockSource.AUTO,
            state=RotationBlockState.UNCONFIRMED,
        )
    with pytest.raises(ValueError, match="user_id must be a positive integer"):
        RotationOptOutWrite(
            rotation_id=rot_id,
            user_id=MAX_BIGINT + 1,
            block_start_utc=_utc(6, 0),
            reason=RotationOptOutReason.COVER_REQUESTED,
        )

    # Previously uncovered record and descriptor DTOs.
    leader = RotationLeaderRecord(rotation_id=rot_id, user_id=10, promoted_at=now, sort_order=0)
    assert leader.sort_order == 0
    with pytest.raises(ValueError, match="non-negative integer"):
        RotationLeaderRecord(rotation_id=rot_id, user_id=10, promoted_at=now, sort_order=-1)

    opt_out_record = RotationOptOutRecord(
        rotation_id=rot_id,
        user_id=5,
        block_start_utc=_utc(7, 0),
        reason=RotationOptOutReason.CHECKIN_DECLINED,
        created_at=now,
    )
    assert opt_out_record.block_start_utc.tzinfo is UTC
    with pytest.raises(ValueError, match="RotationOptOutReason"):
        RotationOptOutRecord(
            rotation_id=rot_id,
            user_id=5,
            block_start_utc=_utc(7, 0),
            reason="checkin_declined",  # type: ignore[arg-type]
            created_at=now,
        )

    total = RotationPlaytimeTotalRecord(rotation_id=rot_id, user_id=5, total_seconds=3600, updated_at=now)
    assert total.total_seconds == 3600
    with pytest.raises(ValueError, match="non-negative integer"):
        RotationPlaytimeTotalRecord(rotation_id=rot_id, user_id=5, total_seconds=-5, updated_at=now)

    wake = NextWakeDescriptor(
        wake_kind=RotationWakeKind.CHECKIN_DUE,
        wake_at_utc=datetime(2026, 12, 19, 6, 45),
        rotation_id=rot_id,
        target_id=slot_id,
    )
    assert wake.wake_at_utc.tzinfo is UTC
    with pytest.raises(ValueError, match="RotationWakeKind"):
        NextWakeDescriptor(wake_kind="checkin_due", wake_at_utc=now)  # type: ignore[arg-type]

    prune_result = RotationPruneResult(deleted_blocks_count=3)
    assert prune_result.deleted_blocks_count == 3
    with pytest.raises(ValueError, match="non-negative integer"):
        RotationPruneResult(deleted_opt_outs_count=-1)

    closed_session = RotationPlaytimeSessionRecord(
        id=uuid4(),
        rotation_id=rot_id,
        server_id=1,
        slot_id=slot_id,
        user_id=5,
        started_at=_utc(6, 0, 0),
        ended_at=_utc(6, 5, 30),
        end_reason=RotationPlaytimeEndReason.DROPPED,
        created_at=now,
    )
    assert closed_session.is_active is False
    assert closed_session.elapsed_seconds(as_of_utc=_utc(7, 0, 0)) == 330

    future_session = RotationPlaytimeSessionRecord(
        id=uuid4(),
        rotation_id=rot_id,
        server_id=1,
        slot_id=slot_id,
        user_id=5,
        started_at=_utc(7, 0, 0),
        ended_at=None,
        end_reason=None,
        created_at=now,
    )
    assert future_session.elapsed_seconds(as_of_utc=_utc(7, 0, 0)) == 0
    assert future_session.elapsed_seconds(as_of_utc=_utc(6, 30, 0)) == 0
