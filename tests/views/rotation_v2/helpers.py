"""Shared DTO builders for `tests/views/rotation_v2/`."""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from data.rotation_v2.constants import (
    RotationAccess,
    RotationBlockSource,
    RotationBlockState,
    RotationCheckinStatus,
    RotationFillReason,
    RotationFillStatus,
    RotationPlaytimeEndReason,
    RotationStatus,
)
from data.rotation_v2.types import (
    RotationBlockRecord,
    RotationCheckinRecord,
    RotationFillRequestRecord,
    RotationPlaytimeSessionRecord,
    RotationRecord,
    RotationSlotRecord,
    RotationSlotSummary,
    RotationSummary,
    RotationTeamRecord,
    RotationTeamSummary,
)
from services.rotation_v2.grid import BlockGapSpan
from services.rotation_v2.queries import RotationScheduleSlotRow, RotationScheduleViewResult
from services.rotation_v2.types import RotationShiftRun

BASE_NOW = datetime(2026, 12, 27, 12, 12, tzinfo=UTC)
BASE_WINDOW_START = datetime(2026, 12, 27, 12, 0, tzinfo=UTC)
BASE_WINDOW_END = BASE_WINDOW_START + timedelta(hours=12)


def make_rotation(
    *,
    rotation_id: UUID | None = None,
    server_id: int = 100,
    channel_id: int = 200,
    name: str = "Main Boss Rotation",
    alias: str = "boss",
    access: RotationAccess = RotationAccess.PUBLIC,
    description: str | None = "24/7 map hold",
    role_id: int | None = 300,
    status: RotationStatus = RotationStatus.RUNNING,
    started_at: datetime | None = BASE_NOW,
    horizon_end_utc: datetime | None = BASE_WINDOW_START + timedelta(hours=24),
) -> RotationRecord:
    return RotationRecord(
        id=rotation_id or uuid4(),
        server_id=server_id,
        channel_id=channel_id,
        name=name,
        alias=alias,
        access=access,
        description=description,
        role_id=role_id,
        status=status,
        horizon_end_utc=horizon_end_utc if status is RotationStatus.RUNNING else None,
        sticky_message_id=None,
        started_at=started_at if status is RotationStatus.RUNNING else None,
        created_by=1,
        created_at=BASE_NOW - timedelta(days=1),
        updated_at=BASE_NOW,
    )


def make_team(
    *,
    rotation_id: UUID,
    team_id: UUID | None = None,
    name: str = "Team 1",
    sort_order: int = 0,
) -> RotationTeamRecord:
    return RotationTeamRecord(
        id=team_id or uuid4(),
        rotation_id=rotation_id,
        name=name,
        sort_order=sort_order,
        created_at=BASE_NOW,
        updated_at=BASE_NOW,
    )


def make_slot(
    *,
    rotation_id: UUID,
    team_id: UUID,
    slot_id: UUID | None = None,
    name: str = "Top Platform",
    sort_order: int = 0,
    seeded_user_id: int | None = None,
    seeded_block_count: int | None = None,
    priority_user_ids: tuple[int, ...] = (),
) -> RotationSlotRecord:
    return RotationSlotRecord(
        id=slot_id or uuid4(),
        rotation_id=rotation_id,
        team_id=team_id,
        name=name,
        sort_order=sort_order,
        seeded_user_id=seeded_user_id,
        seeded_block_count=seeded_block_count,
        priority_user_ids=priority_user_ids,
        created_at=BASE_NOW,
        updated_at=BASE_NOW,
    )


def make_block(
    *,
    rotation_id: UUID,
    slot_id: UUID,
    user_id: int = 10,
    start_utc: datetime = BASE_WINDOW_START,
    source: RotationBlockSource = RotationBlockSource.AUTO,
    state: RotationBlockState = RotationBlockState.CONFIRMED,
    starts_new_stint: bool = False,
) -> RotationBlockRecord:
    return RotationBlockRecord(
        slot_id=slot_id,
        block_start_utc=start_utc,
        rotation_id=rotation_id,
        server_id=100,
        user_id=user_id,
        source=source,
        state=state,
        starts_new_stint=starts_new_stint,
        created_at=BASE_NOW,
        updated_at=BASE_NOW,
    )


def make_session(
    *,
    rotation_id: UUID,
    slot_id: UUID | None,
    user_id: int = 10,
    started_at: datetime = BASE_NOW,
    ended_at: datetime | None = None,
    end_reason: RotationPlaytimeEndReason | None = None,
) -> RotationPlaytimeSessionRecord:
    return RotationPlaytimeSessionRecord(
        id=uuid4(),
        rotation_id=rotation_id,
        server_id=100,
        slot_id=slot_id,
        user_id=user_id,
        started_at=started_at,
        ended_at=ended_at,
        end_reason=end_reason,
        created_at=started_at,
    )


def make_checkin(
    *,
    rotation_id: UUID,
    slot_id: UUID,
    user_id: int = 10,
    shift_start_utc: datetime = BASE_WINDOW_START + timedelta(hours=1),
    shift_end_utc: datetime = BASE_WINDOW_START + timedelta(hours=3),
    status: RotationCheckinStatus = RotationCheckinStatus.PINGED,
) -> RotationCheckinRecord:
    return RotationCheckinRecord(
        id=uuid4(),
        rotation_id=rotation_id,
        slot_id=slot_id,
        user_id=user_id,
        shift_start_utc=shift_start_utc,
        shift_end_utc=shift_end_utc,
        status=status,
        message_id=555,
        pinged_at=shift_start_utc - timedelta(minutes=15),
        deadline_at=shift_start_utc - timedelta(minutes=5),
        resolved_at=None if status is RotationCheckinStatus.PINGED else BASE_NOW,
        created_at=BASE_NOW,
        updated_at=BASE_NOW,
    )


def make_fill(
    *,
    rotation_id: UUID,
    slot_id: UUID,
    holder_user_id: int | None = 10,
    reason: RotationFillReason = RotationFillReason.COVER_REQUESTED,
    gap_start_utc: datetime = BASE_WINDOW_START,
    gap_end_utc: datetime = BASE_WINDOW_START + timedelta(hours=1),
    status: RotationFillStatus = RotationFillStatus.ACTIVE,
) -> RotationFillRequestRecord:
    return RotationFillRequestRecord(
        id=uuid4(),
        rotation_id=rotation_id,
        slot_id=slot_id,
        holder_user_id=holder_user_id,
        requested_by_user_id=holder_user_id,
        reason=reason,
        gap_start_utc=gap_start_utc,
        gap_end_utc=gap_end_utc,
        current_target_block_utc=gap_start_utc,
        status=status,
        pinged_user_ids=(),
        next_ping_at=None,
        prompt_message_id=None,
        created_at=BASE_NOW,
        updated_at=BASE_NOW,
    )


def make_summary(
    *,
    rotation: RotationRecord | None = None,
    leader_ids: tuple[int, ...] = (1,),
    member_count: int = 5,
    teams: tuple[RotationTeamSummary, ...] | None = None,
) -> RotationSummary:
    rot = rotation or make_rotation()
    if teams is None:
        team_id = uuid4()
        teams = (
            RotationTeamSummary(
                team_id=team_id,
                name="Team 1",
                sort_order=0,
                slot_count=1,
                slots=(
                    RotationSlotSummary(
                        slot_id=uuid4(),
                        team_id=team_id,
                        name="Top Platform",
                        sort_order=0,
                        active_user_id=10 if rot.status is RotationStatus.RUNNING else None,
                        active_state=RotationBlockState.CONFIRMED if rot.status is RotationStatus.RUNNING else None,
                        priority_count=2,
                    ),
                ),
                active_slot_count=1 if rot.status is RotationStatus.RUNNING else 0,
            ),
        )
    return RotationSummary(
        rotation=rot,
        leader_ids=leader_ids,
        member_count=member_count,
        teams=teams,
        is_member=False,
    )


def make_schedule_result(
    *,
    status: RotationStatus = RotationStatus.RUNNING,
    team_count: int = 1,
    include_slots: bool = True,
    now_utc: datetime = BASE_NOW,
    window_start_utc: datetime = BASE_WINDOW_START,
    window_end_utc: datetime = BASE_WINDOW_END,
) -> RotationScheduleViewResult:
    rotation = make_rotation(status=status)
    teams = tuple(make_team(rotation_id=rotation.id, name=f"Team {i + 1}", sort_order=i) for i in range(team_count))
    selected_team = teams[0] if teams else None
    rows: tuple[RotationScheduleSlotRow, ...] = ()
    if selected_team is not None and include_slots:
        slot_a = make_slot(
            rotation_id=rotation.id,
            team_id=selected_team.id,
            name="Top Platform",
            sort_order=0,
            seeded_user_id=10 if status is RotationStatus.STOPPED else None,
            seeded_block_count=4 if status is RotationStatus.STOPPED else None,
        )
        slot_b = make_slot(
            rotation_id=rotation.id,
            team_id=selected_team.id,
            name="Bottom Platform",
            sort_order=1,
        )
        if status is RotationStatus.RUNNING:
            runs_a = (
                RotationShiftRun(
                    rotation_id=rotation.id,
                    slot_id=slot_a.id,
                    user_id=10,
                    start_utc=window_start_utc,
                    end_utc=window_start_utc + timedelta(hours=3),
                    state=RotationBlockState.CONFIRMED,
                    sources=(RotationBlockSource.AUTO,),
                ),
                RotationShiftRun(
                    rotation_id=rotation.id,
                    slot_id=slot_a.id,
                    user_id=20,
                    start_utc=window_start_utc + timedelta(hours=3),
                    end_utc=window_start_utc + timedelta(hours=5),
                    state=RotationBlockState.NEEDS_COVER,
                    sources=(RotationBlockSource.CLAIM,),
                ),
                RotationShiftRun(
                    rotation_id=rotation.id,
                    slot_id=slot_a.id,
                    user_id=30,
                    start_utc=window_start_utc + timedelta(hours=6),
                    end_utc=window_start_utc + timedelta(hours=9),
                    state=RotationBlockState.UNCONFIRMED,
                    sources=(RotationBlockSource.AUTO,),
                ),
            )
            gaps_a = (
                BlockGapSpan(
                    start_utc=window_start_utc + timedelta(hours=5),
                    end_utc=window_start_utc + timedelta(hours=6),
                ),
                BlockGapSpan(
                    start_utc=window_start_utc + timedelta(hours=9),
                    end_utc=window_end_utc,
                ),
            )
            runs_b = ()
            gaps_b = (BlockGapSpan(start_utc=window_start_utc, end_utc=window_end_utc),)
        else:
            runs_a = ()
            gaps_a = (BlockGapSpan(start_utc=window_start_utc, end_utc=window_end_utc),)
            runs_b = ()
            gaps_b = (BlockGapSpan(start_utc=window_start_utc, end_utc=window_end_utc),)
        rows = (
            RotationScheduleSlotRow(slot=slot_a, runs=runs_a, open_gaps=gaps_a),
            RotationScheduleSlotRow(slot=slot_b, runs=runs_b, open_gaps=gaps_b),
        )
    return RotationScheduleViewResult(
        rotation=rotation,
        teams=teams,
        selected_team=selected_team,
        window_start_utc=window_start_utc,
        window_end_utc=window_end_utc,
        now_utc=now_utc,
        rows=rows,
    )
