"""Shared in-memory fake UoW and DTO builders for interactive rotation v2 service tests."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

from data.rotation_v2.constants import (
    RotationAccess,
    RotationBlockSource,
    RotationBlockState,
    RotationCheckinStatus,
    RotationFillReason,
    RotationFillStatus,
    RotationStatus,
)
from data.rotation_v2.errors import (
    RotationBlockConflictError,
    RotationExclusivityConflictKind,
    RotationFillConflictKind,
    RotationFillRequestConflictError,
    RotationNotFoundError,
    RotationPlaytimeSessionConflictError,
)
from data.rotation_v2.grid import BLOCK_STEP, floor_30m
from data.rotation_v2.types import (
    NextWakeDescriptor,
    RotationBlockRecord,
    RotationCheckinRecord,
    RotationFillRequestRecord,
    RotationLeaderRecord,
    RotationMemberRecord,
    RotationOptOutRecord,
    RotationPlaytimeSessionRecord,
    RotationPruneResult,
    RotationRecord,
    RotationSchedulingSnapshot,
    RotationSlotRecord,
    RotationTeamRecord,
    RunningRotationRef,
    ServerRotationMemberRef,
    UserRotationMembershipRef,
)
from services.rotation_v2.eligibility import LoadedSchedulingCandidates, MemberEligibilityResult
from services.rotation_v2.engine import EngineCandidateSpec
from services.rotation_v2.grid import iter_30m_blocks
from tests.services.rotation_v2.service_helpers import guard_post_commit

BASE = datetime(2026, 12, 23, 0, 0, 0, tzinfo=UTC)


def utc_at(hour: int, minute: int = 0) -> datetime:
    """Returns a UTC timestamp relative to the fixed test day."""
    return BASE + timedelta(hours=hour, minutes=minute)


def make_rotation(
    *,
    rotation_id: UUID | None = None,
    server_id: int = 100,
    channel_id: int = 200,
    alias: str = "main",
    status: RotationStatus = RotationStatus.RUNNING,
    horizon_end_utc: datetime | None = None,
    started_at: datetime | None = None,
) -> RotationRecord:
    """Builds a minimal `RotationRecord` for interactive shift tests."""
    return RotationRecord(
        id=rotation_id or uuid4(),
        server_id=server_id,
        channel_id=channel_id,
        name="Main",
        alias=alias,
        access=RotationAccess.PUBLIC,
        description=None,
        role_id=None,
        status=status,
        horizon_end_utc=(horizon_end_utc or utc_at(30, 0)) if status is RotationStatus.RUNNING else None,
        sticky_message_id=None,
        started_at=(started_at if started_at is not None else utc_at(0, 0))
        if status is RotationStatus.RUNNING
        else None,
        created_by=1,
        created_at=utc_at(0, 0),
        updated_at=utc_at(0, 0),
    )


def make_team(rotation_id: UUID, name: str = "Team 1", *, sort_order: int = 1) -> RotationTeamRecord:
    """Builds a `RotationTeamRecord` for tests."""
    return RotationTeamRecord(
        id=uuid4(),
        rotation_id=rotation_id,
        name=name,
        sort_order=sort_order,
        created_at=utc_at(0, 0),
        updated_at=utc_at(0, 0),
    )


def make_slot(
    rotation_id: UUID,
    team_id: UUID,
    name: str = "Top",
    *,
    sort_order: int = 1,
    priority_user_ids: tuple[int, ...] = (),
) -> RotationSlotRecord:
    """Builds a `RotationSlotRecord` for tests."""
    return RotationSlotRecord(
        id=uuid4(),
        rotation_id=rotation_id,
        team_id=team_id,
        name=name,
        sort_order=sort_order,
        seeded_user_id=None,
        seeded_block_count=None,
        priority_user_ids=priority_user_ids,
        created_at=utc_at(0, 0),
        updated_at=utc_at(0, 0),
    )


def make_block(
    rotation_id: UUID,
    slot_id: UUID,
    user_id: int,
    start_utc: datetime,
    *,
    server_id: int = 100,
    source: RotationBlockSource = RotationBlockSource.AUTO,
    state: RotationBlockState = RotationBlockState.UNCONFIRMED,
    starts_new_stint: bool = False,
) -> RotationBlockRecord:
    """Builds a `RotationBlockRecord` for tests."""
    return RotationBlockRecord(
        slot_id=slot_id,
        block_start_utc=start_utc,
        rotation_id=rotation_id,
        server_id=server_id,
        user_id=user_id,
        source=source,
        state=state,
        starts_new_stint=starts_new_stint,
        created_at=utc_at(0, 0),
        updated_at=utc_at(0, 0),
    )


def make_checkin(
    rotation_id: UUID,
    slot_id: UUID,
    user_id: int,
    *,
    shift_start_utc: datetime,
    shift_end_utc: datetime,
    pinged_at: datetime,
    deadline_at: datetime,
    status: RotationCheckinStatus = RotationCheckinStatus.PINGED,
    message_id: int | None = None,
) -> RotationCheckinRecord:
    """Builds a `RotationCheckinRecord` for tests."""
    return RotationCheckinRecord(
        id=uuid4(),
        rotation_id=rotation_id,
        slot_id=slot_id,
        user_id=user_id,
        shift_start_utc=shift_start_utc,
        shift_end_utc=shift_end_utc,
        status=status,
        message_id=message_id,
        pinged_at=pinged_at,
        deadline_at=deadline_at,
        resolved_at=None if status is RotationCheckinStatus.PINGED else pinged_at,
        created_at=pinged_at,
        updated_at=pinged_at,
    )


def make_fill(
    rotation_id: UUID,
    slot_id: UUID,
    *,
    gap_start_utc: datetime,
    gap_end_utc: datetime,
    current_target_block_utc: datetime | None = None,
    holder_user_id: int | None = None,
    requested_by_user_id: int | None = None,
    reason: RotationFillReason = RotationFillReason.COVER_REQUESTED,
    status: RotationFillStatus = RotationFillStatus.ACTIVE,
    pinged_user_ids: tuple[int, ...] = (),
    next_ping_at: datetime | None = None,
    prompt_message_id: int | None = None,
) -> RotationFillRequestRecord:
    """Builds a `RotationFillRequestRecord` for tests."""
    return RotationFillRequestRecord(
        id=uuid4(),
        rotation_id=rotation_id,
        slot_id=slot_id,
        holder_user_id=holder_user_id,
        requested_by_user_id=requested_by_user_id,
        reason=reason,
        gap_start_utc=gap_start_utc,
        gap_end_utc=gap_end_utc,
        current_target_block_utc=current_target_block_utc or gap_start_utc,
        status=status,
        pinged_user_ids=pinged_user_ids,
        next_ping_at=next_ping_at,
        prompt_message_id=prompt_message_id,
        created_at=utc_at(0, 0),
        updated_at=utc_at(0, 0),
    )


def make_session(
    rotation_id: UUID,
    slot_id: UUID,
    user_id: int,
    *,
    started_at: datetime,
    server_id: int = 100,
) -> RotationPlaytimeSessionRecord:
    """Builds an active `RotationPlaytimeSessionRecord` for tests."""
    return RotationPlaytimeSessionRecord(
        id=uuid4(),
        rotation_id=rotation_id,
        server_id=server_id,
        slot_id=slot_id,
        user_id=user_id,
        started_at=started_at,
        ended_at=None,
        end_reason=None,
        created_at=started_at,
    )


def make_candidate_loader(
    *,
    user_ids: tuple[int, ...],
    avail_start: datetime | None = None,
    avail_end: datetime | None = None,
) -> Any:
    """Returns a fake scheduling candidate loader covering `[avail_start, avail_end)`."""
    resolved_start = avail_start if avail_start is not None else utc_at(0, 0)
    resolved_end = avail_end if avail_end is not None else utc_at(36, 0)
    avail_blocks = frozenset(iter_30m_blocks(start_utc=resolved_start, end_utc=resolved_end))

    async def _load(**_kwargs: Any) -> LoadedSchedulingCandidates:
        return LoadedSchedulingCandidates(
            candidates=tuple(
                EngineCandidateSpec(
                    user_id=uid,
                    joined_at=utc_at(0, 0),
                    sort_order=uid,
                    character_level=100,
                    available_blocks=avail_blocks,
                )
                for uid in user_ids
            ),
            eligibility_by_user={uid: MemberEligibilityResult(user_id=uid, timezone="UTC") for uid in user_ids},
            ineligible_user_ids=frozenset(),
        )

    return _load


class _FakeUow:
    """Minimal async-context-manager wrapper for fake repository namespaces."""

    def __init__(self, **attrs: Any) -> None:
        self._is_committed = False
        self._rollback_cb: Any = attrs.pop("rollback")
        self._commit_cb: Any = attrs.pop("commit")
        for key, value in attrs.items():
            setattr(self, key, value)

    @property
    def is_committed(self) -> bool:
        return self._is_committed

    async def __aenter__(self) -> "_FakeUow":
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None

    async def commit(self) -> None:
        self._is_committed = True
        await self._commit_cb()

    async def rollback(self) -> None:
        await self._rollback_cb()


def build_shift_uow_factory(
    *,
    rotation: RotationRecord | None,
    other_rotations: tuple[RotationRecord, ...] = (),
    teams: tuple[RotationTeamRecord, ...] = (),
    slots: tuple[RotationSlotRecord, ...] = (),
    other_teams: tuple[RotationTeamRecord, ...] = (),
    other_slots: tuple[RotationSlotRecord, ...] = (),
    members: tuple[RotationMemberRecord, ...] = (),
    leaders: tuple[RotationLeaderRecord, ...] = (),
    blocks: list[RotationBlockRecord] | None = None,
    other_blocks: list[RotationBlockRecord] | None = None,
    checkins: list[RotationCheckinRecord] | None = None,
    fills: list[RotationFillRequestRecord] | None = None,
    sessions: list[RotationPlaytimeSessionRecord] | None = None,
    opt_outs: list[RotationOptOutRecord] | None = None,
    next_wake: NextWakeDescriptor | None = None,
    prune_result: RotationPruneResult | None = None,
) -> tuple[Any, dict[str, Any]]:
    """Creates an in-memory transactional fake UoW with post-commit guards across all shift repositories."""
    state: dict[str, Any] = {
        "rotation": rotation,
        "other_rotations": {r.id: r for r in other_rotations},
        "blocks": {(b.slot_id, b.block_start_utc): b for b in (blocks or [])},
        "other_blocks": list(other_blocks or []),
        "checkins": {c.id: c for c in (checkins or [])},
        "fills": {f.id: f for f in (fills or [])},
        "sessions": {s.id: s for s in (sessions or [])},
        "opt_outs": {(o.rotation_id, o.user_id, o.block_start_utc): o for o in (opt_outs or [])},
        "members": list(members),
        "slots": list(slots),
        "next_wake": next_wake,
        "prune_result": prune_result,
        "commits": 0,
        "rollbacks": 0,
        "lock_calls": 0,
    }

    def _build_uow() -> Any:
        committed = False

        async def _get_blocks(payload: Any) -> tuple[RotationBlockRecord, ...]:
            rows = [
                b
                for b in state["blocks"].values()
                if b.rotation_id == payload.rotation_id
                and payload.start_utc <= b.block_start_utc < payload.end_utc
                and (payload.slot_id is None or b.slot_id == payload.slot_id)
                and (payload.user_id is None or b.user_id == payload.user_id)
            ]
            return tuple(sorted(rows, key=lambda item: (item.block_start_utc, item.slot_id)))

        async def _get_user_server_blocks(
            *,
            server_id: int,
            user_id: int,
            start_utc: datetime,
            end_utc: datetime,
        ) -> tuple[RotationBlockRecord, ...]:
            rows = [
                b
                for b in (*state["blocks"].values(), *state["other_blocks"])
                if b.server_id == server_id and b.user_id == user_id and start_utc <= b.block_start_utc < end_utc
            ]
            return tuple(sorted(rows, key=lambda item: (item.block_start_utc, item.slot_id)))

        async def _upsert_blocks(payload: Any) -> tuple[RotationBlockRecord, ...]:
            # Enforce PostgreSQL non-deferrable (server_id, user_id, block_start_utc) uniqueness
            # against existing blocks on other slots/rotations and within the batch itself.
            staged: dict[tuple[UUID, datetime], RotationBlockRecord] = dict(state["blocks"])
            written: list[RotationBlockRecord] = []
            for write in payload.blocks:
                for existing in (*staged.values(), *state["other_blocks"]):
                    if (
                        existing.server_id == payload.server_id
                        and existing.user_id == write.user_id
                        and existing.block_start_utc == write.block_start_utc
                        and existing.slot_id != write.slot_id
                    ):
                        raise RotationBlockConflictError(
                            block_start_utc=write.block_start_utc,
                            conflict_kind=RotationExclusivityConflictKind.SERVER_USER,
                            user_id=write.user_id,
                            slot_id=existing.slot_id,
                            conflict_rotation_id=existing.rotation_id,
                        )
                row = RotationBlockRecord(
                    slot_id=write.slot_id,
                    block_start_utc=write.block_start_utc,
                    rotation_id=payload.rotation_id,
                    server_id=payload.server_id,
                    user_id=write.user_id,
                    source=write.source,
                    state=write.state,
                    starts_new_stint=write.starts_new_stint,
                    created_at=payload.curr_time,
                    updated_at=payload.curr_time,
                )
                staged[(write.slot_id, write.block_start_utc)] = row
                written.append(row)
            state["blocks"] = staged
            return tuple(written)

        async def _delete_blocks(payload: Any) -> tuple[RotationBlockRecord, ...]:
            deleted: list[RotationBlockRecord] = []
            for ts in payload.block_starts_utc:
                row = state["blocks"].pop((payload.slot_id, ts), None)
                if row is not None:
                    deleted.append(row)
            return tuple(deleted)

        async def _update_blocks_state(payload: Any) -> tuple[RotationBlockRecord, ...]:
            updated: list[RotationBlockRecord] = []
            for ts in payload.block_starts_utc:
                row = state["blocks"].get((payload.slot_id, ts))
                if row is not None:
                    new_row = replace(row, state=payload.new_state, updated_at=payload.curr_time)
                    state["blocks"][(payload.slot_id, ts)] = new_row
                    updated.append(new_row)
            return tuple(updated)

        async def _record_opt_outs(payload: Any) -> int:
            added = 0
            for item in payload.opt_outs:
                key = (item.rotation_id, item.user_id, item.block_start_utc)
                if key not in state["opt_outs"]:
                    state["opt_outs"][key] = RotationOptOutRecord(
                        rotation_id=item.rotation_id,
                        user_id=item.user_id,
                        block_start_utc=item.block_start_utc,
                        reason=item.reason,
                        created_at=payload.curr_time,
                    )
                    added += 1
            return added

        async def _delete_opt_outs(payload: Any) -> int:
            removed = 0
            for ts in payload.block_starts_utc:
                key = (payload.rotation_id, payload.user_id, ts)
                existing = state["opt_outs"].get(key)
                if existing is not None and (payload.reasons is None or existing.reason in payload.reasons):
                    del state["opt_outs"][key]
                    removed += 1
            return removed

        async def _snapshot(payload: Any) -> RotationSchedulingSnapshot:
            assert state["rotation"] is not None
            rot_blocks = tuple(
                b
                for b in state["blocks"].values()
                if b.rotation_id == payload.rotation_id
                and payload.window_start_utc <= b.block_start_utc < payload.window_end_utc
            )
            opts = tuple(
                o
                for o in state["opt_outs"].values()
                if o.rotation_id == payload.rotation_id
                and payload.window_start_utc <= o.block_start_utc < payload.window_end_utc
            )
            return RotationSchedulingSnapshot(
                rotation=state["rotation"],
                teams=teams,
                slots=slots,
                members=tuple(state["members"]),
                rotation_blocks=rot_blocks,
                other_running_server_blocks=tuple(state["other_blocks"]),
                opt_outs=opts,
            )

        async def _set_horizon(payload: Any) -> RotationRecord:
            assert state["rotation"] is not None
            state["rotation"] = replace(
                state["rotation"],
                horizon_end_utc=payload.horizon_end_utc,
                updated_at=payload.curr_time,
            )
            return state["rotation"]

        async def _list_user_memberships(
            *,
            user_id: int,
            curr_time: datetime,
            server_id: int | None = None,
        ) -> tuple[UserRotationMembershipRef, ...]:
            rot = state["rotation"]
            if rot is None or (server_id is not None and rot.server_id != server_id):
                return ()
            is_member = any(m.user_id == user_id for m in state["members"])
            has_blocks = any(
                b.user_id == user_id and b.block_start_utc + BLOCK_STEP > curr_time for b in state["blocks"].values()
            )
            return (
                UserRotationMembershipRef(
                    server_id=rot.server_id,
                    rotation_id=rot.id,
                    status=rot.status,
                    is_roster_member=is_member,
                    has_active_or_future_blocks=has_blocks,
                    started_at=rot.started_at,
                ),
            )

        async def _list_server_roster_members(*, server_id: int) -> tuple[ServerRotationMemberRef, ...]:
            rot = state["rotation"]
            if rot is None or rot.server_id != server_id:
                return ()
            return tuple(
                ServerRotationMemberRef(
                    rotation_id=rot.id,
                    user_id=member.user_id,
                    status=rot.status,
                    started_at=rot.started_at,
                )
                for member in state["members"]
            )

        async def _list_server_running_block_holders(
            *,
            server_id: int,
            curr_time: datetime,
        ) -> tuple[tuple[UUID, int], ...]:
            rot = state["rotation"]
            if rot is None or rot.server_id != server_id or rot.status is not RotationStatus.RUNNING:
                return ()
            active_block_start = floor_30m(ts=curr_time)
            pairs = {
                (block.rotation_id, block.user_id)
                for block in state["blocks"].values()
                if block.server_id == server_id
                and block.rotation_id == rot.id
                and block.block_start_utc >= active_block_start
            }
            return tuple(sorted(pairs))

        async def _list_running(*, server_id: int | None = None) -> tuple[RunningRotationRef, ...]:
            candidates: list[RotationRecord] = []
            if state["rotation"] is not None:
                candidates.append(state["rotation"])
            candidates.extend(state["other_rotations"].values())
            running = [
                rot
                for rot in candidates
                if rot.status is RotationStatus.RUNNING
                and rot.horizon_end_utc is not None
                and rot.started_at is not None
                and (server_id is None or rot.server_id == server_id)
            ]
            running.sort(key=lambda rot: (rot.started_at or utc_at(0, 0), rot.id))
            return tuple(
                RunningRotationRef(
                    rotation_id=rot.id,
                    server_id=rot.server_id,
                    channel_id=rot.channel_id,
                    alias=rot.alias,
                    horizon_end_utc=rot.horizon_end_utc,
                    sticky_message_id=rot.sticky_message_id,
                    started_at=rot.started_at,
                )
                for rot in running
                if rot.horizon_end_utc is not None and rot.started_at is not None
            )

        async def _remove_member(*, server_id: int, rotation_id: UUID, user_id: int) -> bool:
            rot = state["rotation"]
            if rot is None or rot.server_id != server_id or rot.id != rotation_id:
                return False
            before = len(state["members"])
            state["members"] = [m for m in state["members"] if m.user_id != user_id]
            return len(state["members"]) < before

        async def _set_slot_priorities(payload: Any) -> tuple[int, ...]:
            updated: list[RotationSlotRecord] = []
            for slot in state["slots"]:
                if slot.id == payload.slot_id and slot.rotation_id == payload.rotation_id:
                    updated.append(replace(slot, priority_user_ids=tuple(payload.user_ids)))
                else:
                    updated.append(slot)
            state["slots"] = updated
            return tuple(payload.user_ids)

        async def _clear_user_seeds(
            *,
            server_id: int,
            rotation_id: UUID,
            user_id: int,
            curr_time: datetime,
        ) -> tuple[UUID, ...]:
            del server_id, curr_time
            cleared: list[UUID] = []
            updated: list[RotationSlotRecord] = []
            for slot in state["slots"]:
                if slot.rotation_id == rotation_id and slot.seeded_user_id == user_id:
                    cleared.append(slot.id)
                    updated.append(replace(slot, seeded_user_id=None, seeded_block_count=None))
                else:
                    updated.append(slot)
            state["slots"] = updated
            return tuple(cleared)

        async def _get_active_for_user(*, server_id: int, user_id: int) -> RotationPlaytimeSessionRecord | None:
            for session in state["sessions"].values():
                if session.server_id == server_id and session.user_id == user_id and session.ended_at is None:
                    return session
            return None

        async def _create_checkin(payload: Any) -> RotationCheckinRecord:
            record = RotationCheckinRecord(
                id=uuid4(),
                rotation_id=payload.rotation_id,
                slot_id=payload.slot_id,
                user_id=payload.user_id,
                shift_start_utc=payload.shift_start_utc,
                shift_end_utc=payload.shift_end_utc,
                status=RotationCheckinStatus.PINGED,
                message_id=payload.message_id,
                pinged_at=payload.pinged_at,
                deadline_at=payload.deadline_at,
                resolved_at=None,
                created_at=payload.pinged_at,
                updated_at=payload.pinged_at,
            )
            state["checkins"][record.id] = record
            return record

        async def _resolve_checkin(payload: Any) -> RotationCheckinRecord:
            existing = state["checkins"][payload.checkin_id]
            if existing.status is not RotationCheckinStatus.PINGED:
                return existing
            updated = replace(
                existing,
                status=payload.status,
                resolved_at=payload.resolved_at,
                updated_at=payload.resolved_at,
            )
            state["checkins"][existing.id] = updated
            return updated

        async def _set_checkin_msg(
            *, checkin_id: UUID, message_id: int | None, curr_time: datetime
        ) -> RotationCheckinRecord:
            existing = state["checkins"][checkin_id]
            if existing.status is not RotationCheckinStatus.PINGED:
                return existing
            updated = replace(existing, message_id=message_id, updated_at=curr_time)
            state["checkins"][existing.id] = updated
            return updated

        async def _create_fill(payload: Any) -> RotationFillRequestRecord:
            # Mirror PostgreSQL active holder uniqueness and GiST gap overlap exclusion constraints.
            for existing in state["fills"].values():
                if existing.status is not RotationFillStatus.ACTIVE or existing.slot_id != payload.slot_id:
                    continue
                if payload.holder_user_id is not None and existing.holder_user_id is not None:
                    raise RotationFillRequestConflictError(
                        slot_id=payload.slot_id,
                        gap_start_utc=payload.gap_start_utc,
                        conflict_kind=RotationFillConflictKind.ACTIVE_HOLDER,
                    )
                if existing.gap_start_utc < payload.gap_end_utc and existing.gap_end_utc > payload.gap_start_utc:
                    raise RotationFillRequestConflictError(
                        slot_id=payload.slot_id,
                        gap_start_utc=payload.gap_start_utc,
                        conflict_kind=RotationFillConflictKind.SLOT_GAP,
                    )
            record = RotationFillRequestRecord(
                id=uuid4(),
                rotation_id=payload.rotation_id,
                slot_id=payload.slot_id,
                holder_user_id=payload.holder_user_id,
                requested_by_user_id=payload.requested_by_user_id,
                reason=payload.reason,
                gap_start_utc=payload.gap_start_utc,
                gap_end_utc=payload.gap_end_utc,
                current_target_block_utc=payload.current_target_block_utc,
                status=RotationFillStatus.ACTIVE,
                pinged_user_ids=(),
                next_ping_at=payload.next_ping_at,
                prompt_message_id=payload.prompt_message_id,
                created_at=payload.curr_time,
                updated_at=payload.curr_time,
            )
            state["fills"][record.id] = record
            return record

        async def _update_fill_progress(payload: Any) -> RotationFillRequestRecord:
            existing = state["fills"][payload.fill_request_id]
            updates: dict[str, Any] = {"updated_at": payload.curr_time}
            if payload.pinged_user_ids.__class__.__name__ != "UnsetType":
                updates["pinged_user_ids"] = tuple(payload.pinged_user_ids)
            if payload.current_target_block_utc.__class__.__name__ != "UnsetType":
                updates["current_target_block_utc"] = payload.current_target_block_utc
            if payload.next_ping_at.__class__.__name__ != "UnsetType":
                updates["next_ping_at"] = payload.next_ping_at
            if payload.prompt_message_id.__class__.__name__ != "UnsetType":
                updates["prompt_message_id"] = payload.prompt_message_id
            updated = replace(existing, **updates)
            state["fills"][existing.id] = updated
            return updated

        async def _close_fill(payload: Any) -> RotationFillRequestRecord:
            existing = state["fills"][payload.fill_request_id]
            if existing.status is not RotationFillStatus.ACTIVE:
                return existing
            updated = replace(existing, status=payload.status, next_ping_at=None, updated_at=payload.curr_time)
            state["fills"][existing.id] = updated
            return updated

        async def _get_rotation(payload: Any) -> RotationRecord | None:
            candidates: list[RotationRecord] = []
            if state["rotation"] is not None:
                candidates.append(state["rotation"])
            candidates.extend(state["other_rotations"].values())
            for candidate in candidates:
                if payload.server_id is not None and candidate.server_id != payload.server_id:
                    continue
                if payload.rotation_id is not None and candidate.id != payload.rotation_id:
                    continue
                if payload.alias is not None and candidate.alias != payload.alias:
                    continue
                if payload.channel_id is not None and candidate.channel_id != payload.channel_id:
                    continue
                return candidate
            return None

        async def _lock_rotation(*, server_id: int, rotation_id: UUID) -> RotationRecord | None:
            state["lock_calls"] += 1
            primary = state["rotation"]
            if primary is not None and primary.server_id == server_id and primary.id == rotation_id:
                return primary
            other = state["other_rotations"].get(rotation_id)
            if other is not None and other.server_id == server_id:
                return other
            return None

        async def _set_sticky_message_id(
            *,
            server_id: int,
            rotation_id: UUID,
            sticky_message_id: int | None,
            curr_time: datetime,
        ) -> RotationRecord:
            primary = state["rotation"]
            if primary is not None and primary.server_id == server_id and primary.id == rotation_id:
                updated = replace(primary, sticky_message_id=sticky_message_id, updated_at=curr_time)
                state["rotation"] = updated
                return updated
            other = state["other_rotations"].get(rotation_id)
            if other is not None and other.server_id == server_id:
                updated = replace(other, sticky_message_id=sticky_message_id, updated_at=curr_time)
                state["other_rotations"][rotation_id] = updated
                return updated
            raise RotationNotFoundError(rotation_id=rotation_id)

        async def _start_session(payload: Any) -> RotationPlaytimeSessionRecord:
            for existing in state["sessions"].values():
                if existing.ended_at is not None:
                    continue
                if existing.slot_id == payload.slot_id:
                    raise RotationPlaytimeSessionConflictError(
                        conflict_kind=RotationExclusivityConflictKind.SLOT,
                        slot_id=payload.slot_id,
                        user_id=payload.user_id,
                    )
                if existing.server_id == payload.server_id and existing.user_id == payload.user_id:
                    raise RotationPlaytimeSessionConflictError(
                        conflict_kind=RotationExclusivityConflictKind.SERVER_USER,
                        slot_id=payload.slot_id,
                        user_id=payload.user_id,
                    )
            record = RotationPlaytimeSessionRecord(
                id=uuid4(),
                rotation_id=payload.rotation_id,
                server_id=payload.server_id,
                slot_id=payload.slot_id,
                user_id=payload.user_id,
                started_at=payload.started_at,
                ended_at=None,
                end_reason=None,
                created_at=payload.started_at,
            )
            state["sessions"][record.id] = record
            return record

        async def _close_session(payload: Any) -> RotationPlaytimeSessionRecord:
            existing = state["sessions"][payload.session_id]
            updated = replace(existing, ended_at=payload.ended_at, end_reason=payload.end_reason)
            state["sessions"][existing.id] = updated
            return updated

        async def _get_active_for_slot(*, slot_id: UUID) -> RotationPlaytimeSessionRecord | None:
            return next(
                (s for s in state["sessions"].values() if s.slot_id == slot_id and s.ended_at is None),
                None,
            )

        async def _list_active_sessions(*, rotation_id: UUID) -> tuple[RotationPlaytimeSessionRecord, ...]:
            return tuple(s for s in state["sessions"].values() if s.rotation_id == rotation_id and s.ended_at is None)

        async def _commit() -> None:
            nonlocal committed
            committed = True
            state["commits"] += 1

        async def _rollback() -> None:
            state["rollbacks"] += 1

        async def _list_teams(*, server_id: int, rotation_id: UUID) -> tuple[RotationTeamRecord, ...]:
            del server_id
            return tuple(team for team in (*teams, *other_teams) if team.rotation_id == rotation_id)

        async def _count_teams(*, rotation_id: UUID) -> int:
            return sum(1 for team in (*teams, *other_teams) if team.rotation_id == rotation_id)

        async def _list_slots(
            *,
            server_id: int,
            rotation_id: UUID,
            team_id: UUID | None = None,
        ) -> tuple[RotationSlotRecord, ...]:
            del server_id
            return tuple(
                slot
                for slot in (*state["slots"], *other_slots)
                if slot.rotation_id == rotation_id and (team_id is None or slot.team_id == team_id)
            )

        async def _get_next_wake(*, as_of_utc: datetime) -> NextWakeDescriptor | None:
            del as_of_utc
            return state["next_wake"]

        async def _prune_history(payload: Any) -> RotationPruneResult:
            state["last_prune_payload"] = payload
            if state["prune_result"] is not None:
                return state["prune_result"]

            active_sessions = [
                sess for sess in state["sessions"].values() if sess.ended_at is None and sess.slot_id is not None
            ]
            block_keys_to_delete = [
                key
                for key, block in state["blocks"].items()
                if block.block_start_utc < payload.blocks_before_utc
                and not any(
                    sess.slot_id == block.slot_id
                    and sess.user_id == block.user_id
                    and block.block_start_utc + BLOCK_STEP > sess.started_at
                    for sess in active_sessions
                )
            ]
            for key in block_keys_to_delete:
                del state["blocks"][key]

            checkin_ids_to_delete = [
                cid
                for cid, checkin in state["checkins"].items()
                if checkin.status is not RotationCheckinStatus.PINGED
                and checkin.shift_end_utc < payload.checkins_before_utc
            ]
            for cid in checkin_ids_to_delete:
                del state["checkins"][cid]

            fill_ids_to_delete = [
                fid
                for fid, fill in state["fills"].items()
                if fill.status is not RotationFillStatus.ACTIVE and fill.gap_end_utc < payload.fills_before_utc
            ]
            for fid in fill_ids_to_delete:
                del state["fills"][fid]

            opt_out_keys_to_delete = [
                key for key, opt in state["opt_outs"].items() if opt.block_start_utc < payload.opt_outs_before_utc
            ]
            for key in opt_out_keys_to_delete:
                del state["opt_outs"][key]

            session_ids_to_delete = [
                sid
                for sid, sess in state["sessions"].items()
                if sess.ended_at is not None and sess.ended_at < payload.playtime_sessions_before_utc
            ]
            for sid in session_ids_to_delete:
                del state["sessions"][sid]

            return RotationPruneResult(
                deleted_blocks_count=len(block_keys_to_delete),
                deleted_checkins_count=len(checkin_ids_to_delete),
                deleted_fill_requests_count=len(fill_ids_to_delete),
                deleted_opt_outs_count=len(opt_out_keys_to_delete),
                deleted_playtime_sessions_count=len(session_ids_to_delete),
            )

        async def _get_slot(
            *,
            server_id: int,
            rotation_id: UUID,
            slot_id: UUID,
        ) -> RotationSlotRecord | None:
            del server_id
            return next(
                (slot for slot in (*slots, *other_slots) if slot.rotation_id == rotation_id and slot.id == slot_id),
                None,
            )

        uow = _FakeUow(
            rotations=SimpleNamespace(
                get=guard_post_commit(
                    "rotations.get",
                    lambda: committed,
                    AsyncMock(side_effect=_get_rotation),
                ),
                lock_for_update=guard_post_commit(
                    "rotations.lock_for_update",
                    lambda: committed,
                    AsyncMock(side_effect=_lock_rotation),
                ),
                set_horizon_end_utc=guard_post_commit(
                    "rotations.set_horizon_end_utc",
                    lambda: committed,
                    AsyncMock(side_effect=_set_horizon),
                ),
                set_sticky_message_id=guard_post_commit(
                    "rotations.set_sticky_message_id",
                    lambda: committed,
                    AsyncMock(side_effect=_set_sticky_message_id),
                ),
                list_running=guard_post_commit(
                    "rotations.list_running",
                    lambda: committed,
                    AsyncMock(side_effect=_list_running),
                ),
            ),
            structure=SimpleNamespace(
                list_teams=guard_post_commit(
                    "structure.list_teams",
                    lambda: committed,
                    AsyncMock(side_effect=_list_teams),
                ),
                count_teams=guard_post_commit(
                    "structure.count_teams",
                    lambda: committed,
                    AsyncMock(side_effect=_count_teams),
                ),
                list_slots=guard_post_commit(
                    "structure.list_slots",
                    lambda: committed,
                    AsyncMock(side_effect=_list_slots),
                ),
                get_slot=guard_post_commit(
                    "structure.get_slot",
                    lambda: committed,
                    AsyncMock(side_effect=_get_slot),
                ),
                set_slot_priorities=guard_post_commit(
                    "structure.set_slot_priorities",
                    lambda: committed,
                    AsyncMock(side_effect=_set_slot_priorities),
                ),
                clear_user_seeds=guard_post_commit(
                    "structure.clear_user_seeds",
                    lambda: committed,
                    AsyncMock(side_effect=_clear_user_seeds),
                ),
            ),
            roster=SimpleNamespace(
                list_leaders=guard_post_commit(
                    "roster.list_leaders", lambda: committed, AsyncMock(return_value=leaders)
                ),
                list_all_members=guard_post_commit(
                    "roster.list_all_members",
                    lambda: committed,
                    AsyncMock(side_effect=lambda **_kw: tuple(state["members"])),
                ),
                remove_member=guard_post_commit(
                    "roster.remove_member",
                    lambda: committed,
                    AsyncMock(side_effect=_remove_member),
                ),
                list_user_memberships=guard_post_commit(
                    "roster.list_user_memberships",
                    lambda: committed,
                    AsyncMock(side_effect=_list_user_memberships),
                ),
                list_server_roster_members=guard_post_commit(
                    "roster.list_server_roster_members",
                    lambda: committed,
                    AsyncMock(side_effect=_list_server_roster_members),
                ),
                list_server_running_block_holders=guard_post_commit(
                    "roster.list_server_running_block_holders",
                    lambda: committed,
                    AsyncMock(side_effect=_list_server_running_block_holders),
                ),
            ),
            schedule=SimpleNamespace(
                get_blocks=guard_post_commit(
                    "schedule.get_blocks", lambda: committed, AsyncMock(side_effect=_get_blocks)
                ),
                get_user_server_blocks=guard_post_commit(
                    "schedule.get_user_server_blocks",
                    lambda: committed,
                    AsyncMock(side_effect=_get_user_server_blocks),
                ),
                get_scheduling_snapshot=guard_post_commit(
                    "schedule.get_scheduling_snapshot",
                    lambda: committed,
                    AsyncMock(side_effect=_snapshot),
                ),
                upsert_blocks=guard_post_commit(
                    "schedule.upsert_blocks",
                    lambda: committed,
                    AsyncMock(side_effect=_upsert_blocks),
                ),
                delete_blocks=guard_post_commit(
                    "schedule.delete_blocks",
                    lambda: committed,
                    AsyncMock(side_effect=_delete_blocks),
                ),
                update_blocks_state=guard_post_commit(
                    "schedule.update_blocks_state",
                    lambda: committed,
                    AsyncMock(side_effect=_update_blocks_state),
                ),
                record_opt_outs=guard_post_commit(
                    "schedule.record_opt_outs",
                    lambda: committed,
                    AsyncMock(side_effect=_record_opt_outs),
                ),
                delete_opt_outs=guard_post_commit(
                    "schedule.delete_opt_outs",
                    lambda: committed,
                    AsyncMock(side_effect=_delete_opt_outs),
                ),
            ),
            checkins=SimpleNamespace(
                get=guard_post_commit(
                    "checkins.get",
                    lambda: committed,
                    AsyncMock(side_effect=lambda *, checkin_id: state["checkins"].get(checkin_id)),
                ),
                list_active_for_rotation=guard_post_commit(
                    "checkins.list_active",
                    lambda: committed,
                    AsyncMock(
                        side_effect=lambda *, rotation_id: tuple(
                            c
                            for c in state["checkins"].values()
                            if c.rotation_id == rotation_id and c.status is RotationCheckinStatus.PINGED
                        )
                    ),
                ),
                create=guard_post_commit("checkins.create", lambda: committed, AsyncMock(side_effect=_create_checkin)),
                resolve=guard_post_commit(
                    "checkins.resolve", lambda: committed, AsyncMock(side_effect=_resolve_checkin)
                ),
                set_message_id=guard_post_commit(
                    "checkins.set_message_id",
                    lambda: committed,
                    AsyncMock(side_effect=_set_checkin_msg),
                ),
            ),
            fills=SimpleNamespace(
                get=guard_post_commit(
                    "fills.get",
                    lambda: committed,
                    AsyncMock(side_effect=lambda *, fill_request_id: state["fills"].get(fill_request_id)),
                ),
                list_active_for_rotation=guard_post_commit(
                    "fills.list_active",
                    lambda: committed,
                    AsyncMock(
                        side_effect=lambda *, rotation_id: tuple(
                            f
                            for f in state["fills"].values()
                            if f.rotation_id == rotation_id and f.status is RotationFillStatus.ACTIVE
                        )
                    ),
                ),
                create=guard_post_commit("fills.create", lambda: committed, AsyncMock(side_effect=_create_fill)),
                update_progress=guard_post_commit(
                    "fills.update_progress",
                    lambda: committed,
                    AsyncMock(side_effect=_update_fill_progress),
                ),
                close=guard_post_commit("fills.close", lambda: committed, AsyncMock(side_effect=_close_fill)),
            ),
            playtime=SimpleNamespace(
                get_active_for_slot=guard_post_commit(
                    "playtime.get_active_for_slot",
                    lambda: committed,
                    AsyncMock(side_effect=_get_active_for_slot),
                ),
                get_active_for_user=guard_post_commit(
                    "playtime.get_active_for_user",
                    lambda: committed,
                    AsyncMock(side_effect=_get_active_for_user),
                ),
                list_active_for_rotation=guard_post_commit(
                    "playtime.list_active",
                    lambda: committed,
                    AsyncMock(side_effect=_list_active_sessions),
                ),
                start_session=guard_post_commit(
                    "playtime.start_session",
                    lambda: committed,
                    AsyncMock(side_effect=_start_session),
                ),
                close_session=guard_post_commit(
                    "playtime.close_session",
                    lambda: committed,
                    AsyncMock(side_effect=_close_session),
                ),
            ),
            wakes=SimpleNamespace(
                get_next_wake=guard_post_commit(
                    "wakes.get_next_wake",
                    lambda: committed,
                    AsyncMock(side_effect=_get_next_wake),
                ),
                prune_history=guard_post_commit(
                    "wakes.prune_history",
                    lambda: committed,
                    AsyncMock(side_effect=_prune_history),
                ),
            ),
            commit=_commit,
            rollback=_rollback,
        )
        return uow

    return _build_uow, state
