from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from data.common.errors import (
    RotationPriorityNonMemberError,
    RotationShiftConflictError,
    RotationShiftOverlapError,
    RotationSlotAlreadyOpenError,
    RotationSlotSeedConflictError,
    RotationStatusConflictError,
    RotationSwapNoActiveHolderError,
)
from data.party.constants import PartyMembershipType
from data.rotation.constants import (
    RotationCheckinStatus,
    RotationShiftSource,
    RotationStatus,
)
from data.rotation.models import Rotation, RotationShift, RotationSlot
from data.rotation.types import (
    ApplyRotationSlotAssignResult,
    ApplyRotationSlotSwapResult,
    ApplyRotationSlotUnassignResult,
    ClearRotationSlotSeedResult,
    DisplacedRotationShift,
    SetRotationSlotSeedResult,
    UserShiftOverlapConflict,
)
from data.timeout.models import UserTimeout
from data.user_settings.models import UserSettings
from services.availability.errors import AvailabilityError, AvailabilityErrorCode
from services.availability.types import ProjectedUsersAvailability, UtcAvailabilityInterval
from services.rotation import overrides as rotation_overrides
from services.rotation.errors import RotationError, RotationErrorCode
from services.rotation.overrides import (
    assign_rotation_slot,
    swap_rotation_slots,
    unassign_rotation_slot,
)
from services.rotation.scheduling import ServerEligibilityState
from services.rotation.types import (
    RotationActionContext,
    RotationPrerequisiteCheck,
    RotationPrerequisiteFailure,
    RotationRef,
)
from tests.factories import (
    make_party_member,
    make_rotation,
    make_rotation_team,
)
from tests.services.rotation.helpers import (
    ADMIN_ID,
    ADMIN_ROLE_ID,
    BOT_ID,
    CHANNEL_ID_1,
    DEPARTED_ID,
    GUILD_ID,
    LEADER_ID,
    OTHER_GUILD_ID,
    USER_2_ID,
    USER_3_ID,
    USER_4_ID,
    make_guild_with_roles,
    make_member,
)
from utils.lock import KeyedAsyncLock

NOW = datetime(2026, 12, 16, 12, 0, 0, tzinfo=UTC)
BLOCKED_ROLE_ID = 888000000000000001


class _OverridesHarness:
    """In-memory stub harness for testing `services.rotation.overrides`."""

    def __init__(self, *, rotation: Rotation, now_utc: datetime = NOW) -> None:
        self.rotation = rotation
        self.now_utc = now_utc
        self.guild = make_guild_with_roles(
            guild_id=GUILD_ID,
            members=[
                make_member(user_id=ADMIN_ID, role_ids=(ADMIN_ROLE_ID,)),
                make_member(user_id=LEADER_ID),
                make_member(user_id=USER_2_ID),
                make_member(user_id=USER_3_ID),
                make_member(user_id=USER_4_ID),
            ],
        )
        self.guild.chunked = True
        self.active_timeouts: dict[int, UserTimeout] = {}
        self.blocked_role_ids: frozenset[int] = frozenset({BLOCKED_ROLE_ID})
        self.prereqs: dict[int, RotationPrerequisiteCheck] = {
            uid: RotationPrerequisiteCheck(
                user_id=uid,
                timezone="UTC",
                active_character_name=f"Char{uid}",
                missing=(),
            )
            for uid in (LEADER_ID, USER_2_ID, USER_3_ID, USER_4_ID)
        }
        self.user_settings: dict[int, UserSettings] = {
            LEADER_ID: UserSettings(user_id=LEADER_ID, timezone="UTC"),
            ADMIN_ID: UserSettings(user_id=ADMIN_ID, timezone="America/New_York"),
        }
        self.projected_intervals: dict[int, tuple[UtcAvailabilityInterval, ...]] = {}
        self.set_seed_calls: list[dict[str, object]] = []
        self.clear_seed_calls: list[dict[str, object]] = []
        self.assign_calls: list[dict[str, object]] = []
        self.unassign_calls: list[dict[str, object]] = []
        self.swap_calls: list[dict[str, object]] = []
        self.overlap_lookup_calls: list[dict[str, object]] = []
        self.recompute_calls: list[dict[str, object]] = []

        self.set_seed_error: Exception | None = None
        self.clear_seed_error: Exception | None = None
        self.assign_error: Exception | None = None
        self.unassign_error: Exception | None = None
        self.swap_error: Exception | None = None
        self.overlap_lookup_result: UserShiftOverlapConflict | None = None
        self.overlap_lookup_error: Exception | None = None
        self.set_seed_returns_none: bool = False
        self.clear_seed_returns_none: bool = False
        self.assign_returns_none: bool = False
        self.unassign_returns_none: bool = False
        self.swap_returns_none: bool = False

        self.assign_displaced: tuple[DisplacedRotationShift, ...] = ()
        self.assign_superseded_checkins: tuple[int, ...] = ()
        self.assign_cancelled_fills: tuple[int, ...] = ()
        self.unassign_superseded_checkins: tuple[int, ...] = ()
        self.unassign_cancelled_fills: tuple[int, ...] = ()
        self.swap_displaced: tuple[DisplacedRotationShift, ...] = ()
        self.swap_superseded_checkins: tuple[int, ...] = ()
        self.swap_cancelled_fills: tuple[int, ...] = ()
        self.swap_moved_from_a: tuple[int | None, datetime | None] = (
            USER_2_ID,
            now_utc + timedelta(hours=4),
        )
        self.swap_moved_from_b: tuple[int | None, datetime | None] = (
            USER_3_ID,
            now_utc + timedelta(hours=6),
        )

    def make_ctx(self, *, curr_time: datetime | None = None) -> RotationActionContext:
        return RotationActionContext(
            guild_id=GUILD_ID,
            guild=self.guild,
            curr_time=curr_time or self.now_utc,
            locks=KeyedAsyncLock(),
        )

    def _find_team_slot(self, *, slot_id: UUID) -> tuple[object, RotationSlot]:
        for team in self.rotation.teams:
            for slot in team.slots:
                if slot.id == slot_id:
                    return team, slot
        raise AssertionError(f"Slot {slot_id} not found in test rotation")

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def _load_rotation(
            *,
            ctx: RotationActionContext,
            rotation: RotationRef,
            action: str | None = None,
        ) -> Rotation:
            del ctx, rotation, action
            return self.rotation

        async def _ensure_leader(
            *,
            ctx: RotationActionContext,
            rotation: Rotation,
            actor: object,
            action: str,
        ) -> None:
            del ctx
            actor_id = getattr(actor, "id", None)
            if actor_id in rotation.party.leader_ids or actor_id == ADMIN_ID:
                return
            raise RotationError.permission_denied(action=action, alias=rotation.party.alias)

        async def _load_eligibility(*, ctx: RotationActionContext, now_utc: datetime) -> ServerEligibilityState:
            del ctx, now_utc
            return ServerEligibilityState(
                guild=self.guild,
                is_guild_chunked=bool(self.guild.chunked),
                active_timeouts=self.active_timeouts,
                blocked_role_ids=self.blocked_role_ids,
            )

        async def _eval_prereqs(
            *,
            user_ids: tuple[int, ...],
            curr_time: datetime,
        ) -> dict[int, RotationPrerequisiteCheck]:
            del curr_time
            return {uid: self.prereqs[uid] for uid in user_ids if uid in self.prereqs}

        async def _get_user_settings(*, user_id: int, use_cache: bool = True) -> UserSettings:
            del use_cache
            return self.user_settings.get(user_id, UserSettings(user_id=user_id, timezone=None))

        async def _resolve_avail(
            *,
            user_ids: tuple[int, ...],
            window_start_utc: datetime,
            window_end_utc: datetime,
        ) -> ProjectedUsersAvailability:
            return ProjectedUsersAvailability(
                window_start_utc=window_start_utc,
                window_end_utc=window_end_utc,
                intervals_by_user={uid: self.projected_intervals.get(uid, ()) for uid in user_ids},
                updated_at_by_user={},
                missing_timezone_user_ids=frozenset(),
                no_availability_user_ids=frozenset(),
                paused_user_ids=frozenset(),
                entries_by_user={},
            )

        async def _set_seed(
            *,
            rotation_id: UUID,
            server_id: int,
            slot_id: UUID,
            user_id: int,
            duration_seconds: int | None,
            curr_time: datetime,
        ) -> SetRotationSlotSeedResult | None:
            self.set_seed_calls.append(
                {
                    "rotation_id": rotation_id,
                    "server_id": server_id,
                    "slot_id": slot_id,
                    "user_id": user_id,
                    "duration_seconds": duration_seconds,
                    "curr_time": curr_time,
                }
            )
            if self.set_seed_error is not None:
                raise self.set_seed_error
            if self.set_seed_returns_none:
                return None
            team, slot = self._find_team_slot(slot_id=slot_id)
            prev = slot.seeded_user_id
            slot.seeded_user_id = user_id
            slot.seeded_duration_seconds = duration_seconds
            return SetRotationSlotSeedResult(
                rotation=self.rotation,
                team=team,  # type: ignore[arg-type]
                slot=slot,
                seeded_user_id=user_id,
                seeded_duration_seconds=duration_seconds,
                previous_seeded_user_id=prev,
            )

        async def _clear_seed(
            *,
            rotation_id: UUID,
            server_id: int,
            slot_id: UUID,
            curr_time: datetime,
        ) -> ClearRotationSlotSeedResult | None:
            self.clear_seed_calls.append(
                {
                    "rotation_id": rotation_id,
                    "server_id": server_id,
                    "slot_id": slot_id,
                    "curr_time": curr_time,
                }
            )
            if self.clear_seed_error is not None:
                raise self.clear_seed_error
            if self.clear_seed_returns_none:
                return None
            team, slot = self._find_team_slot(slot_id=slot_id)
            prev = slot.seeded_user_id
            cleared = prev is not None or slot.seeded_duration_seconds is not None
            slot.seeded_user_id = None
            slot.seeded_duration_seconds = None
            return ClearRotationSlotSeedResult(
                rotation=self.rotation,
                team=team,  # type: ignore[arg-type]
                slot=slot,
                cleared=cleared,
                previous_seeded_user_id=prev,
            )

        async def _apply_assign(
            *,
            rotation_id: UUID,
            server_id: int,
            slot_id: UUID,
            user_id: int,
            start_utc: datetime,
            end_utc: datetime,
            curr_time: datetime,
        ) -> ApplyRotationSlotAssignResult | None:
            self.assign_calls.append(
                {
                    "rotation_id": rotation_id,
                    "server_id": server_id,
                    "slot_id": slot_id,
                    "user_id": user_id,
                    "start_utc": start_utc,
                    "end_utc": end_utc,
                    "curr_time": curr_time,
                }
            )
            if self.assign_error is not None:
                raise self.assign_error
            if self.assign_returns_none:
                return None
            team, slot = self._find_team_slot(slot_id=slot_id)
            inserted = RotationShift(
                id=uuid4(),
                rotation_id=rotation_id,
                slot_id=slot_id,
                server_id=server_id,
                user_id=user_id,
                start_utc=start_utc,
                end_utc=end_utc,
                source=RotationShiftSource.MANUAL,
                checkin_status=(
                    RotationCheckinStatus.NOT_REQUIRED
                    if start_utc <= curr_time + timedelta(minutes=15)
                    else RotationCheckinStatus.PENDING
                ),
            )
            return ApplyRotationSlotAssignResult(
                rotation=self.rotation,
                team=team,  # type: ignore[arg-type]
                slot=slot,
                inserted_shift=inserted,
                displaced_shifts=self.assign_displaced,
                cancelled_fill_prompt_message_ids=self.assign_cancelled_fills,
                superseded_checkin_message_ids=self.assign_superseded_checkins,
            )

        async def _apply_unassign(
            *,
            rotation_id: UUID,
            server_id: int,
            slot_id: UUID,
            target_utc: datetime,
            is_now: bool,
            curr_time: datetime,
        ) -> ApplyRotationSlotUnassignResult | None:
            self.unassign_calls.append(
                {
                    "rotation_id": rotation_id,
                    "server_id": server_id,
                    "slot_id": slot_id,
                    "target_utc": target_utc,
                    "is_now": is_now,
                    "curr_time": curr_time,
                }
            )
            if self.unassign_error is not None:
                raise self.unassign_error
            if self.unassign_returns_none:
                return None
            team, slot = self._find_team_slot(slot_id=slot_id)
            vac_start = curr_time if is_now else target_utc
            return ApplyRotationSlotUnassignResult(
                rotation=self.rotation,
                team=team,  # type: ignore[arg-type]
                slot=slot,
                removed_user_id=USER_2_ID,
                vacated_start_utc=vac_start,
                vacated_end_utc=vac_start + timedelta(hours=3),
                opt_out_id=uuid4(),
                cancelled_fill_prompt_message_ids=self.unassign_cancelled_fills,
                superseded_checkin_message_ids=self.unassign_superseded_checkins,
            )

        async def _apply_swap(
            *,
            rotation_id: UUID,
            server_id: int,
            slot_a_id: UUID,
            slot_b_id: UUID,
            curr_time: datetime,
        ) -> ApplyRotationSlotSwapResult | None:
            self.swap_calls.append(
                {
                    "rotation_id": rotation_id,
                    "server_id": server_id,
                    "slot_a_id": slot_a_id,
                    "slot_b_id": slot_b_id,
                    "curr_time": curr_time,
                }
            )
            if self.swap_error is not None:
                raise self.swap_error
            if self.swap_returns_none:
                return None
            team_a, slot_a = self._find_team_slot(slot_id=slot_a_id)
            team_b, slot_b = self._find_team_slot(slot_id=slot_b_id)
            return ApplyRotationSlotSwapResult(
                rotation=self.rotation,
                team_a=team_a,  # type: ignore[arg-type]
                slot_a=slot_a,
                team_b=team_b,  # type: ignore[arg-type]
                slot_b=slot_b,
                moved_from_a_user_id=self.swap_moved_from_a[0],
                moved_from_a_end_utc=self.swap_moved_from_a[1],
                moved_from_b_user_id=self.swap_moved_from_b[0],
                moved_from_b_end_utc=self.swap_moved_from_b[1],
                displaced_shifts=self.swap_displaced,
                cancelled_fill_prompt_message_ids=self.swap_cancelled_fills,
                superseded_checkin_message_ids=self.swap_superseded_checkins,
            )

        async def _recompute_if_running(
            *,
            ctx: RotationActionContext,
            rotation: Rotation,
            now_utc: datetime,
        ) -> Rotation:
            del ctx
            self.recompute_calls.append({"rotation_id": rotation.id, "now_utc": now_utc})
            return rotation

        async def _find_overlap_conflict(
            *,
            server_id: int,
            user_id: int,
            start_utc: datetime,
            end_utc: datetime,
            exclude_rotation_id: UUID | None = None,
            exclude_slot_ids: tuple[UUID, ...] = (),
        ) -> UserShiftOverlapConflict | None:
            self.overlap_lookup_calls.append(
                {
                    "server_id": server_id,
                    "user_id": user_id,
                    "start_utc": start_utc,
                    "end_utc": end_utc,
                    "exclude_rotation_id": exclude_rotation_id,
                    "exclude_slot_ids": exclude_slot_ids,
                }
            )
            if self.overlap_lookup_error is not None:
                raise self.overlap_lookup_error
            return self.overlap_lookup_result

        monkeypatch.setattr(rotation_overrides, "load_rotation", _load_rotation)
        monkeypatch.setattr(rotation_overrides, "ensure_rotation_leader_or_admin", _ensure_leader)
        monkeypatch.setattr(rotation_overrides, "load_server_eligibility_state", _load_eligibility)
        monkeypatch.setattr(rotation_overrides, "evaluate_rotation_prerequisites", _eval_prereqs)
        monkeypatch.setattr(rotation_overrides, "get_user_settings", _get_user_settings)
        monkeypatch.setattr(rotation_overrides, "resolve_users_availability_in_utc", _resolve_avail)
        monkeypatch.setattr(rotation_overrides, "set_rotation_slot_seed", _set_seed)
        monkeypatch.setattr(rotation_overrides, "clear_rotation_slot_seed", _clear_seed)
        monkeypatch.setattr(rotation_overrides, "apply_rotation_slot_assign", _apply_assign)
        monkeypatch.setattr(rotation_overrides, "apply_rotation_slot_unassign", _apply_unassign)
        monkeypatch.setattr(rotation_overrides, "apply_rotation_slot_swap", _apply_swap)
        monkeypatch.setattr(rotation_overrides, "find_user_shift_overlap_conflict", _find_overlap_conflict)
        monkeypatch.setattr(rotation_overrides, "recompute_rotation_if_running_locked", _recompute_if_running)


def _make_test_rotation(
    *,
    status: RotationStatus = RotationStatus.STOPPED,
    horizon_end_utc: datetime | None = None,
    seeded_user_id: int | None = None,
) -> Rotation:
    rid = uuid4()
    t1_id = uuid4()
    t2_id = uuid4()
    return make_rotation(
        id=rid,
        server_id=GUILD_ID,
        alias="hene",
        name="Henesys",
        channel_id=CHANNEL_ID_1,
        created_by=ADMIN_ID,
        leader_ids=(LEADER_ID,),
        status=status,
        horizon_end_utc=horizon_end_utc,
        started_at=NOW - timedelta(hours=2) if status is RotationStatus.RUNNING else None,
        members=(
            make_party_member(party_id=rid, user_id=LEADER_ID, membership_type=PartyMembershipType.PERMANENT),
            make_party_member(party_id=rid, user_id=USER_2_ID, membership_type=PartyMembershipType.PERMANENT),
            make_party_member(party_id=rid, user_id=USER_3_ID, membership_type=PartyMembershipType.PERMANENT),
            make_party_member(party_id=rid, user_id=USER_4_ID, membership_type=PartyMembershipType.PERMANENT),
            make_party_member(party_id=rid, user_id=DEPARTED_ID, membership_type=PartyMembershipType.PERMANENT),
        ),
        teams=[
            make_rotation_team(
                id=t1_id,
                rotation_id=rid,
                name="Team 1",
                sort_order=1,
                slots=[
                    RotationSlot(
                        id=uuid4(),
                        rotation_id=rid,
                        team_id=t1_id,
                        name="Top",
                        sort_order=1,
                        seeded_user_id=seeded_user_id,
                        seeded_duration_seconds=3600 if seeded_user_id is not None else None,
                        priorities=[],
                    ),
                    RotationSlot(
                        id=uuid4(),
                        rotation_id=rid,
                        team_id=t1_id,
                        name="Bottom",
                        sort_order=2,
                        priorities=[],
                    ),
                ],
            ),
            make_rotation_team(
                id=t2_id,
                rotation_id=rid,
                name="Team 2",
                sort_order=2,
                slots=[
                    RotationSlot(
                        id=uuid4(),
                        rotation_id=rid,
                        team_id=t2_id,
                        name="Mid",
                        sort_order=1,
                        priorities=[],
                    ),
                ],
            ),
        ],
    )


async def test_assign_stopped_pre_start_seed_and_clear(monkeypatch: pytest.MonkeyPatch) -> None:
    rot = _make_test_rotation(status=RotationStatus.STOPPED, seeded_user_id=USER_3_ID)
    harness = _OverridesHarness(rotation=rot)
    harness.install(monkeypatch)
    # Remove leader timezone to verify omitted / "now" [when] does not require caller timezone.
    harness.user_settings.pop(LEADER_ID, None)

    outcome = await assign_rotation_slot(
        ctx=harness.make_ctx(),
        actor=make_member(user_id=LEADER_ID),
        rotation=RotationRef.by_channel(CHANNEL_ID_1),
        slot="Top",
        target=make_member(user_id=USER_2_ID),
        raw_duration="2h",
        raw_when=" NOW ",
    )
    assert outcome.mode == "seeded"
    assert outcome.target_user_id == USER_2_ID
    assert outcome.seeded_duration_seconds == 7200
    assert outcome.previous_seeded_user_id == USER_3_ID
    assert harness.recompute_calls == []

    # Clear seed while stopped.
    cleared = await unassign_rotation_slot(
        ctx=harness.make_ctx(),
        actor=make_member(user_id=LEADER_ID),
        rotation=RotationRef.by_channel(CHANNEL_ID_1),
        slot="Top",
    )
    assert cleared.mode == "seed_cleared"
    assert cleared.cleared_seed is True
    assert cleared.previous_seeded_user_id == USER_2_ID

    # Clearing an already-empty slot returns cleared_seed=False.
    cleared_again = await unassign_rotation_slot(
        ctx=harness.make_ctx(),
        actor=make_member(user_id=LEADER_ID),
        rotation=RotationRef.by_channel(CHANNEL_ID_1),
        slot="Top",
    )
    assert cleared_again.mode == "seed_cleared"
    assert cleared_again.cleared_seed is False


async def test_assign_stopped_rejects_future_when_and_duplicate_seed(monkeypatch: pytest.MonkeyPatch) -> None:
    rot = _make_test_rotation(status=RotationStatus.STOPPED)
    harness = _OverridesHarness(rotation=rot)
    harness.install(monkeypatch)

    with pytest.raises(RotationError) as when_err:
        await assign_rotation_slot(
            ctx=harness.make_ctx(),
            actor=make_member(user_id=LEADER_ID),
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            slot="Top",
            target=make_member(user_id=USER_2_ID),
            raw_when="in 1h",
        )
    assert when_err.value.code == RotationErrorCode.STOPPED_WHEN_NOT_ALLOWED

    with pytest.raises(RotationError) as unassign_when_err:
        await unassign_rotation_slot(
            ctx=harness.make_ctx(),
            actor=make_member(user_id=LEADER_ID),
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            slot="Top",
            raw_when="in 1h",
        )
    assert unassign_when_err.value.code == RotationErrorCode.STOPPED_WHEN_NOT_ALLOWED

    harness.set_seed_error = RotationSlotSeedConflictError(
        user_id=USER_2_ID,
        existing_slot_id=rot.teams[0].slots[1].id,
        existing_slot_name="Bottom",
        existing_team_name="Team 1",
    )
    with pytest.raises(RotationError) as dup_err:
        await assign_rotation_slot(
            ctx=harness.make_ctx(),
            actor=make_member(user_id=LEADER_ID),
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            slot="Top",
            target=make_member(user_id=USER_2_ID),
        )
    assert dup_err.value.code == RotationErrorCode.SLOT_SEED_DUPLICATE_USER
    assert dup_err.value.context.slot_name == "Bottom"

    harness.set_seed_error = RotationPriorityNonMemberError(non_member_user_ids=(USER_2_ID,))
    with pytest.raises(RotationError) as non_mem_err:
        await assign_rotation_slot(
            ctx=harness.make_ctx(),
            actor=make_member(user_id=LEADER_ID),
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            slot="Top",
            target=make_member(user_id=USER_2_ID),
        )
    assert non_mem_err.value.code == RotationErrorCode.TARGET_NOT_MEMBER


async def test_assign_target_eligibility_and_duration_guards(monkeypatch: pytest.MonkeyPatch) -> None:
    rot = _make_test_rotation(status=RotationStatus.STOPPED)
    harness = _OverridesHarness(rotation=rot)
    harness.install(monkeypatch)

    # Invalid duration is rejected upfront before acquiring locks.
    with pytest.raises(RotationError) as dur_err:
        await assign_rotation_slot(
            ctx=harness.make_ctx(),
            actor=make_member(user_id=LEADER_ID),
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            slot="Top",
            target=make_member(user_id=USER_2_ID),
            raw_duration="45m",
        )
    assert dur_err.value.code == RotationErrorCode.INVALID_SHIFT_DURATION

    # Non-leader rejected.
    with pytest.raises(RotationError) as perm_err:
        await assign_rotation_slot(
            ctx=harness.make_ctx(),
            actor=make_member(user_id=USER_2_ID),
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            slot="Top",
            target=make_member(user_id=USER_2_ID),
        )
    assert perm_err.value.code == RotationErrorCode.PERMISSION_DENIED

    # Bot target rejected.
    with pytest.raises(RotationError) as bot_err:
        await assign_rotation_slot(
            ctx=harness.make_ctx(),
            actor=make_member(user_id=LEADER_ID),
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            slot="Top",
            target=make_member(user_id=BOT_ID, bot=True),
        )
    assert bot_err.value.code == RotationErrorCode.BOT_TARGET

    # Wrong-guild member rejected.
    wrong_guild_member = make_member(user_id=USER_2_ID)
    wrong_guild_member.guild = SimpleNamespace(id=OTHER_GUILD_ID)
    with pytest.raises(RotationError) as wrong_guild_err:
        await assign_rotation_slot(
            ctx=harness.make_ctx(),
            actor=make_member(user_id=LEADER_ID),
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            slot="Top",
            target=wrong_guild_member,
        )
    assert wrong_guild_err.value.code == RotationErrorCode.MEMBER_NOT_FOUND

    # Non-roster member rejected.
    with pytest.raises(RotationError) as non_roster_err:
        await assign_rotation_slot(
            ctx=harness.make_ctx(),
            actor=make_member(user_id=LEADER_ID),
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            slot="Top",
            target=make_member(user_id=999000111),
        )
    assert non_roster_err.value.code == RotationErrorCode.TARGET_NOT_MEMBER

    # Departed member (when guild.chunked=True) rejected.
    with pytest.raises(RotationError) as departed_err:
        await assign_rotation_slot(
            ctx=harness.make_ctx(),
            actor=make_member(user_id=LEADER_ID),
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            slot="Top",
            target=make_member(user_id=DEPARTED_ID),
        )
    assert departed_err.value.code == RotationErrorCode.MEMBER_NOT_FOUND

    # Blocked role directly on target.roles rejected.
    with pytest.raises(RotationError) as blocked_err:
        await assign_rotation_slot(
            ctx=harness.make_ctx(),
            actor=make_member(user_id=LEADER_ID),
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            slot="Top",
            target=make_member(user_id=USER_2_ID, role_ids=(BLOCKED_ROLE_ID,)),
        )
    assert blocked_err.value.code == RotationErrorCode.TARGET_RESTRICTED

    # Active timeout rejected.
    harness.active_timeouts[USER_2_ID] = UserTimeout(
        server_id=GUILD_ID,
        user_id=USER_2_ID,
        expires_at=NOW + timedelta(hours=1),
    )
    with pytest.raises(RotationError) as timeout_err:
        await assign_rotation_slot(
            ctx=harness.make_ctx(),
            actor=make_member(user_id=LEADER_ID),
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            slot="Top",
            target=make_member(user_id=USER_2_ID),
        )
    assert timeout_err.value.code == RotationErrorCode.TARGET_RESTRICTED
    harness.active_timeouts.clear()

    # Missing prerequisites rejected.
    harness.prereqs[USER_2_ID] = RotationPrerequisiteCheck(
        user_id=USER_2_ID,
        missing=(RotationPrerequisiteFailure.MISSING_CHARACTER,),
    )
    with pytest.raises(RotationError) as prereq_err:
        await assign_rotation_slot(
            ctx=harness.make_ctx(),
            actor=make_member(user_id=LEADER_ID),
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            slot="Top",
            target=make_member(user_id=USER_2_ID),
        )
    assert prereq_err.value.code == RotationErrorCode.TARGET_PREREQUISITES_NOT_MET
    assert prereq_err.value.context.missing_prerequisites == (RotationPrerequisiteFailure.MISSING_CHARACTER,)


async def test_assign_running_immediate_midblock_clamp_and_recompute(monkeypatch: pytest.MonkeyPatch) -> None:
    midblock_now = datetime(2026, 12, 16, 14, 20, 0, tzinfo=UTC)
    rot = _make_test_rotation(
        status=RotationStatus.RUNNING,
        horizon_end_utc=midblock_now + timedelta(hours=24),
    )
    harness = _OverridesHarness(rotation=rot, now_utc=midblock_now)
    harness.assign_displaced = (
        DisplacedRotationShift(
            shift_id=uuid4(),
            team_id=rot.teams[0].id,
            team_name="Team 1",
            slot_id=rot.teams[0].slots[0].id,
            slot_name="Top",
            user_id=USER_3_ID,
            displaced_start_utc=midblock_now,
            displaced_end_utc=midblock_now + timedelta(hours=2),
            original_start_utc=midblock_now,
            original_end_utc=midblock_now + timedelta(hours=2),
        ),
    )
    harness.assign_superseded_checkins = (101,)
    harness.assign_cancelled_fills = (202,)
    harness.install(monkeypatch)

    # Off-schedule manual assignment with explicit 18h duration mid-block clamps end to floor_30m(now + 18h).
    outcome = await assign_rotation_slot(
        ctx=harness.make_ctx(curr_time=midblock_now),
        actor=make_member(user_id=LEADER_ID),
        rotation=RotationRef.by_channel(CHANNEL_ID_1),
        slot="Top",
        target=make_member(user_id=USER_2_ID),
        raw_duration="18h",
    )
    assert outcome.mode == "assigned"
    assert outcome.should_ping_target is True
    assert outcome.start_utc == midblock_now
    assert outcome.end_utc == datetime(2026, 12, 17, 8, 0, 0, tzinfo=UTC)
    assert outcome.end_utc - outcome.start_utc <= timedelta(hours=18)
    assert len(outcome.displaced_shifts) == 1
    assert outcome.superseded_checkin_message_ids == (101,)
    assert outcome.cancelled_fill_prompt_message_ids == (202,)
    assert len(harness.recompute_calls) == 1


async def test_assign_running_future_when_and_availability_derived_duration(monkeypatch: pytest.MonkeyPatch) -> None:
    rot = _make_test_rotation(
        status=RotationStatus.RUNNING,
        # Intentionally stale horizon in the past to verify stale-horizon safety.
        horizon_end_utc=NOW - timedelta(hours=1),
    )
    harness = _OverridesHarness(rotation=rot, now_utc=NOW)
    harness.projected_intervals[USER_2_ID] = (
        UtcAvailabilityInterval(
            start_utc=NOW + timedelta(hours=2),
            end_utc=NOW + timedelta(hours=6, minutes=15),
        ),
    )
    harness.install(monkeypatch)

    # Future [when] > 15m sets should_ping_target=False and uses continuous availability floored to 30m grid.
    outcome = await assign_rotation_slot(
        ctx=harness.make_ctx(),
        actor=make_member(user_id=LEADER_ID),
        rotation=RotationRef.by_channel(CHANNEL_ID_1),
        slot="Top",
        target=make_member(user_id=USER_2_ID),
        raw_when="in 2h",
    )
    assert outcome.mode == "assigned"
    assert outcome.should_ping_target is False
    assert outcome.start_utc == NOW + timedelta(hours=2)
    assert outcome.end_utc == NOW + timedelta(hours=6)

    # Omitted duration when target is off-schedule raises ASSIGN_OFF_SCHEDULE_DURATION_REQUIRED.
    harness.projected_intervals[USER_2_ID] = ()
    with pytest.raises(RotationError) as off_sched_err:
        await assign_rotation_slot(
            ctx=harness.make_ctx(),
            actor=make_member(user_id=LEADER_ID),
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            slot="Top",
            target=make_member(user_id=USER_2_ID),
        )
    assert off_sched_err.value.code == RotationErrorCode.ASSIGN_OFF_SCHEDULE_DURATION_REQUIRED

    # Missing caller timezone raises AvailabilityError.TIMEZONE_REQUIRED on non-now [when].
    harness.user_settings[LEADER_ID] = UserSettings(user_id=LEADER_ID, timezone=None)
    with pytest.raises(AvailabilityError) as tz_err:
        await assign_rotation_slot(
            ctx=harness.make_ctx(),
            actor=make_member(user_id=LEADER_ID),
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            slot="Top",
            target=make_member(user_id=USER_2_ID),
            raw_duration="1h",
            raw_when="in 2h",
        )
    assert tz_err.value.code == AvailabilityErrorCode.TIMEZONE_REQUIRED

    # Restore timezone and verify past-horizon [when] raises WHEN_OUTSIDE_HORIZON.
    harness.user_settings[LEADER_ID] = UserSettings(user_id=LEADER_ID, timezone="UTC")
    with pytest.raises(RotationError) as horizon_err:
        await assign_rotation_slot(
            ctx=harness.make_ctx(),
            actor=make_member(user_id=LEADER_ID),
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            slot="Top",
            target=make_member(user_id=USER_2_ID),
            raw_duration="1h",
            raw_when="in 30h",
        )
    assert horizon_err.value.code == RotationErrorCode.WHEN_OUTSIDE_HORIZON


async def test_assign_running_overlap_conflict_translation(monkeypatch: pytest.MonkeyPatch) -> None:
    rot = _make_test_rotation(status=RotationStatus.RUNNING, horizon_end_utc=NOW + timedelta(hours=24))
    harness = _OverridesHarness(rotation=rot)
    harness.assign_error = RotationShiftOverlapError(
        user_id=USER_2_ID,
        conflict_rotation_id=rot.id,
        conflict_alias="hene",
        conflict_team_name="Team 1",
        conflict_slot_name="Bottom",
        conflict_start_utc=NOW,
        conflict_end_utc=NOW + timedelta(hours=3),
        is_same_rotation=True,
    )
    harness.install(monkeypatch)

    with pytest.raises(RotationError) as err:
        await assign_rotation_slot(
            ctx=harness.make_ctx(),
            actor=make_member(user_id=LEADER_ID),
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            slot="Top",
            target=make_member(user_id=USER_2_ID),
            raw_duration="2h",
        )
    assert err.value.code == RotationErrorCode.SHIFT_OVERLAP_CONFLICT
    assert err.value.context.overlap_conflict is not None
    assert err.value.context.overlap_conflict.is_same_rotation is True
    assert err.value.context.overlap_conflict.conflict_slot_name == "Bottom"


async def test_assign_running_exclusion_race_translation(monkeypatch: pytest.MonkeyPatch) -> None:
    rot = _make_test_rotation(status=RotationStatus.RUNNING, horizon_end_utc=NOW + timedelta(hours=24))
    other_rot_id = uuid4()
    harness = _OverridesHarness(rotation=rot)
    harness.assign_error = RotationShiftConflictError(constraint_name="excl_rotation_shifts_server_user_time")
    harness.overlap_lookup_result = UserShiftOverlapConflict(
        rotation_id=other_rot_id,
        alias="leafre",
        team_id=uuid4(),
        team_name="Main",
        slot_id=uuid4(),
        slot_name="Left",
        start_utc=NOW,
        end_utc=NOW + timedelta(hours=2),
    )
    harness.install(monkeypatch)

    # 1. Cross-rotation exclusion race populates OverlapConflictContext via post-rollback lookup.
    with pytest.raises(RotationError) as race_err:
        await assign_rotation_slot(
            ctx=harness.make_ctx(),
            actor=make_member(user_id=LEADER_ID),
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            slot="Top",
            target=make_member(user_id=USER_2_ID),
            raw_duration="2h",
        )
    assert race_err.value.code == RotationErrorCode.SHIFT_OVERLAP_CONFLICT
    assert race_err.value.context.user_id == str(USER_2_ID)
    assert race_err.value.context.overlap_conflict is not None
    assert race_err.value.context.overlap_conflict.is_same_rotation is False
    assert race_err.value.context.overlap_conflict.conflict_alias == "leafre"
    assert race_err.value.context.overlap_conflict.conflict_team_name == "Main"
    assert race_err.value.context.overlap_conflict.conflict_slot_name == "Left"
    assert harness.overlap_lookup_calls == [
        {
            "server_id": GUILD_ID,
            "user_id": USER_2_ID,
            "start_utc": NOW,
            "end_utc": NOW + timedelta(hours=2),
            "exclude_rotation_id": rot.id,
            "exclude_slot_ids": (rot.teams[0].slots[0].id,),
        }
    ]

    # 2. When the blocking shift is no longer present, falls back to conflict=None cleanly.
    harness.overlap_lookup_result = None
    with pytest.raises(RotationError) as empty_err:
        await assign_rotation_slot(
            ctx=harness.make_ctx(),
            actor=make_member(user_id=LEADER_ID),
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            slot="Top",
            target=make_member(user_id=USER_2_ID),
            raw_duration="2h",
        )
    assert empty_err.value.code == RotationErrorCode.SHIFT_OVERLAP_CONFLICT
    assert empty_err.value.context.user_id == str(USER_2_ID)
    assert empty_err.value.context.overlap_conflict is None

    # 3. Transient post-rollback lookup errors still translate to SHIFT_OVERLAP_CONFLICT with conflict=None.
    harness.overlap_lookup_error = RuntimeError("transient db error")
    with pytest.raises(RotationError) as lookup_err:
        await assign_rotation_slot(
            ctx=harness.make_ctx(),
            actor=make_member(user_id=LEADER_ID),
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            slot="Top",
            target=make_member(user_id=USER_2_ID),
            raw_duration="2h",
        )
    assert lookup_err.value.code == RotationErrorCode.SHIFT_OVERLAP_CONFLICT
    assert lookup_err.value.context.user_id == str(USER_2_ID)
    assert lookup_err.value.context.overlap_conflict is None
    harness.overlap_lookup_error = None

    # 4. Unexpected slot-time exclusion conflicts propagate as RotationShiftConflictError.
    harness.assign_error = RotationShiftConflictError(constraint_name="excl_rotation_shifts_slot_time")
    with pytest.raises(RotationShiftConflictError) as slot_err:
        await assign_rotation_slot(
            ctx=harness.make_ctx(),
            actor=make_member(user_id=LEADER_ID),
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            slot="Top",
            target=make_member(user_id=USER_2_ID),
            raw_duration="2h",
        )
    assert slot_err.value.constraint_name == "excl_rotation_shifts_slot_time"


async def test_unassign_running_and_already_open_error(monkeypatch: pytest.MonkeyPatch) -> None:
    rot = _make_test_rotation(status=RotationStatus.RUNNING, horizon_end_utc=NOW + timedelta(hours=24))
    harness = _OverridesHarness(rotation=rot)
    harness.unassign_superseded_checkins = (555,)
    harness.unassign_cancelled_fills = (666,)
    harness.install(monkeypatch)

    outcome = await unassign_rotation_slot(
        ctx=harness.make_ctx(),
        actor=make_member(user_id=LEADER_ID),
        rotation=RotationRef.by_channel(CHANNEL_ID_1),
        slot="Top",
        raw_when="in 2h",
    )
    assert outcome.mode == "unassigned"
    assert outcome.removed_user_id == USER_2_ID
    assert outcome.vacated_start_utc == NOW + timedelta(hours=2)
    assert outcome.superseded_checkin_message_ids == (555,)
    assert outcome.cancelled_fill_prompt_message_ids == (666,)
    assert harness.unassign_calls[0]["is_now"] is False
    assert len(harness.recompute_calls) == 1

    harness.unassign_error = RotationSlotAlreadyOpenError(
        slot_id=rot.teams[0].slots[0].id,
        target_utc=NOW,
    )
    with pytest.raises(RotationError) as open_err:
        await unassign_rotation_slot(
            ctx=harness.make_ctx(),
            actor=make_member(user_id=LEADER_ID),
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            slot="Top",
        )
    assert open_err.value.code == RotationErrorCode.SLOT_ALREADY_OPEN


async def test_swap_rotation_slots_guards_and_outcomes(monkeypatch: pytest.MonkeyPatch) -> None:
    stopped_rot = _make_test_rotation(status=RotationStatus.STOPPED)
    stopped_harness = _OverridesHarness(rotation=stopped_rot)
    stopped_harness.install(monkeypatch)

    with pytest.raises(RotationError) as stopped_err:
        await swap_rotation_slots(
            ctx=stopped_harness.make_ctx(),
            actor=make_member(user_id=LEADER_ID),
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            slot_a="Top",
            slot_b="Bottom",
        )
    assert stopped_err.value.code == RotationErrorCode.SWAP_REQUIRES_RUNNING

    rot = _make_test_rotation(status=RotationStatus.RUNNING, horizon_end_utc=NOW + timedelta(hours=24))
    harness = _OverridesHarness(rotation=rot)
    harness.swap_displaced = (
        DisplacedRotationShift(
            shift_id=uuid4(),
            team_id=rot.teams[1].id,
            team_name="Team 2",
            slot_id=rot.teams[1].slots[0].id,
            slot_name="Mid",
            user_id=USER_4_ID,
            displaced_start_utc=NOW + timedelta(hours=2),
            displaced_end_utc=NOW + timedelta(hours=4),
            original_start_utc=NOW + timedelta(hours=2),
            original_end_utc=NOW + timedelta(hours=4),
        ),
    )
    harness.install(monkeypatch)

    # Same slot rejected.
    with pytest.raises(RotationError) as same_err:
        await swap_rotation_slots(
            ctx=harness.make_ctx(),
            actor=make_member(user_id=LEADER_ID),
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            slot_a="Top",
            slot_b="team 1:top",
        )
    assert same_err.value.code == RotationErrorCode.SWAP_SAME_SLOT

    # Cross-team two-holder swap pings only active swapped holders, never displaced upcoming players.
    outcome = await swap_rotation_slots(
        ctx=harness.make_ctx(),
        actor=make_member(user_id=LEADER_ID),
        rotation=RotationRef.by_channel(CHANNEL_ID_1),
        slot_a="Top",
        slot_b="Mid",
    )
    assert outcome.mention_user_ids == (USER_2_ID, USER_3_ID)
    assert USER_4_ID not in outcome.mention_user_ids
    assert len(outcome.displaced_shifts) == 1
    assert len(harness.recompute_calls) == 1

    # Single-holder move into OPEN slot pings only the 1 moved holder.
    harness.swap_moved_from_b = (None, None)
    move_outcome = await swap_rotation_slots(
        ctx=harness.make_ctx(),
        actor=make_member(user_id=LEADER_ID),
        rotation=RotationRef.by_channel(CHANNEL_ID_1),
        slot_a="Top",
        slot_b="Bottom",
    )
    assert move_outcome.mention_user_ids == (USER_2_ID,)

    # Neither slot active translates RotationSwapNoActiveHolderError.
    harness.swap_error = RotationSwapNoActiveHolderError(
        slot_a_id=rot.teams[0].slots[0].id,
        slot_b_id=rot.teams[0].slots[1].id,
    )
    with pytest.raises(RotationError) as no_holder_err:
        await swap_rotation_slots(
            ctx=harness.make_ctx(),
            actor=make_member(user_id=LEADER_ID),
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            slot_a="Top",
            slot_b="Bottom",
        )
    assert no_holder_err.value.code == RotationErrorCode.SWAP_NO_ACTIVE_HOLDER
    assert no_holder_err.value.context.slot_names == ("Top", "Bottom")
    assert no_holder_err.value.context.team_names == ("Team 1", "Team 1")

    # Single-team rotation omits team qualifiers on SWAP_SAME_SLOT and SWAP_NO_ACTIVE_HOLDER.
    single_team_rot = _make_test_rotation(status=RotationStatus.RUNNING, horizon_end_utc=NOW + timedelta(hours=24))
    single_team_rot.teams = [single_team_rot.teams[0]]
    single_harness = _OverridesHarness(rotation=single_team_rot)
    single_harness.install(monkeypatch)
    with pytest.raises(RotationError) as single_same_err:
        await swap_rotation_slots(
            ctx=single_harness.make_ctx(),
            actor=make_member(user_id=LEADER_ID),
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            slot_a="Top",
            slot_b="Top",
        )
    assert single_same_err.value.code == RotationErrorCode.SWAP_SAME_SLOT
    assert single_same_err.value.context.team_name is None

    single_harness.swap_error = RotationSwapNoActiveHolderError(
        slot_a_id=single_team_rot.teams[0].slots[0].id,
        slot_b_id=single_team_rot.teams[0].slots[1].id,
    )
    with pytest.raises(RotationError) as single_no_holder_err:
        await swap_rotation_slots(
            ctx=single_harness.make_ctx(),
            actor=make_member(user_id=LEADER_ID),
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            slot_a="Top",
            slot_b="Bottom",
        )
    assert single_no_holder_err.value.code == RotationErrorCode.SWAP_NO_ACTIVE_HOLDER
    assert single_no_holder_err.value.context.team_names == ()


async def test_override_horizon_snapping_omitted_duration_and_imminent_ping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Unexpired 18h stored horizon rejects [when] beyond 18h for both assign and unassign.
    rot = _make_test_rotation(status=RotationStatus.RUNNING, horizon_end_utc=NOW + timedelta(hours=18))
    harness = _OverridesHarness(rotation=rot, now_utc=NOW)
    harness.install(monkeypatch)

    with pytest.raises(RotationError) as assign_beyond_err:
        await assign_rotation_slot(
            ctx=harness.make_ctx(),
            actor=make_member(user_id=LEADER_ID),
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            slot="Top",
            target=make_member(user_id=USER_2_ID),
            raw_duration="1h",
            raw_when="in 20h",
        )
    assert assign_beyond_err.value.code == RotationErrorCode.WHEN_OUTSIDE_HORIZON

    with pytest.raises(RotationError) as unassign_beyond_err:
        await unassign_rotation_slot(
            ctx=harness.make_ctx(),
            actor=make_member(user_id=LEADER_ID),
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            slot="Top",
            raw_when="in 20h",
        )
    assert unassign_beyond_err.value.code == RotationErrorCode.WHEN_OUTSIDE_HORIZON
    assert unassign_beyond_err.value.context.horizon_end_utc == NOW + timedelta(hours=18)

    # [when] inside [now, horizon) that snaps onto horizon_end_utc via round_nearest_30m is rejected.
    with pytest.raises(RotationError) as snap_err:
        await assign_rotation_slot(
            ctx=harness.make_ctx(),
            actor=make_member(user_id=LEADER_ID),
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            slot="Top",
            target=make_member(user_id=USER_2_ID),
            raw_duration="1h",
            raw_when="in 17h 50m",
        )
    assert snap_err.value.code == RotationErrorCode.WHEN_OUTSIDE_HORIZON

    # Omitted duration with > 18h availability caps at floor_30m(assign_start + 18h).
    midblock_now = datetime(2026, 12, 16, 12, 20, 0, tzinfo=UTC)
    rot_24h = _make_test_rotation(status=RotationStatus.RUNNING, horizon_end_utc=midblock_now + timedelta(hours=24))
    mid_harness = _OverridesHarness(rotation=rot_24h, now_utc=midblock_now)
    mid_harness.projected_intervals[USER_2_ID] = (
        UtcAvailabilityInterval(
            start_utc=midblock_now,
            end_utc=midblock_now + timedelta(hours=22),
        ),
    )
    mid_harness.install(monkeypatch)

    # Future [when] starting in 10m (12:30 <= 12:20 + 15m) sets should_ping_target=True.
    imminent_outcome = await assign_rotation_slot(
        ctx=mid_harness.make_ctx(curr_time=midblock_now),
        actor=make_member(user_id=LEADER_ID),
        rotation=RotationRef.by_channel(CHANNEL_ID_1),
        slot="Top",
        target=make_member(user_id=USER_2_ID),
        raw_when="in 5m",
    )
    assert imminent_outcome.start_utc == datetime(2026, 12, 16, 12, 30, 0, tzinfo=UTC)
    assert imminent_outcome.end_utc == datetime(2026, 12, 17, 6, 30, 0, tzinfo=UTC)
    assert imminent_outcome.should_ping_target is True

    # Omitted duration while stopped persists seeded_duration_seconds=None.
    stopped_rot = _make_test_rotation(status=RotationStatus.STOPPED)
    stopped_harness = _OverridesHarness(rotation=stopped_rot)
    stopped_harness.install(monkeypatch)
    seeded = await assign_rotation_slot(
        ctx=stopped_harness.make_ctx(),
        actor=make_member(user_id=LEADER_ID),
        rotation=RotationRef.by_channel(CHANNEL_ID_1),
        slot="Top",
        target=make_member(user_id=USER_2_ID),
    )
    assert seeded.mode == "seeded"
    assert seeded.seeded_duration_seconds is None


async def test_override_status_conflicts_none_results_and_misc_guards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Stopped status conflict & None results on seed set/clear.
    stopped_rot = _make_test_rotation(status=RotationStatus.STOPPED)
    stopped_harness = _OverridesHarness(rotation=stopped_rot)
    stopped_harness.install(monkeypatch)

    stopped_harness.set_seed_error = RotationStatusConflictError(
        current_status=RotationStatus.RUNNING,
        expected_status=RotationStatus.STOPPED,
    )
    with pytest.raises(RotationError) as seed_conflict:
        await assign_rotation_slot(
            ctx=stopped_harness.make_ctx(),
            actor=make_member(user_id=LEADER_ID),
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            slot="Top",
            target=make_member(user_id=USER_2_ID),
        )
    assert seed_conflict.value.code == RotationErrorCode.ALREADY_RUNNING
    stopped_harness.set_seed_error = None

    stopped_harness.clear_seed_error = RotationStatusConflictError(
        current_status=RotationStatus.RUNNING,
        expected_status=RotationStatus.STOPPED,
    )
    with pytest.raises(RotationError) as clear_conflict:
        await unassign_rotation_slot(
            ctx=stopped_harness.make_ctx(),
            actor=make_member(user_id=LEADER_ID),
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            slot="Top",
        )
    assert clear_conflict.value.code == RotationErrorCode.ALREADY_RUNNING
    stopped_harness.clear_seed_error = None

    stopped_harness.set_seed_returns_none = True
    with pytest.raises(RotationError) as seed_none:
        await assign_rotation_slot(
            ctx=stopped_harness.make_ctx(),
            actor=make_member(user_id=LEADER_ID),
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            slot="Top",
            target=make_member(user_id=USER_2_ID),
        )
    assert seed_none.value.code == RotationErrorCode.SLOT_NOT_FOUND
    stopped_harness.set_seed_returns_none = False

    stopped_harness.clear_seed_returns_none = True
    with pytest.raises(RotationError) as clear_none:
        await unassign_rotation_slot(
            ctx=stopped_harness.make_ctx(),
            actor=make_member(user_id=LEADER_ID),
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            slot="Top",
        )
    assert clear_none.value.code == RotationErrorCode.SLOT_NOT_FOUND

    # Running status conflict, None results, immediate unassign, unchunked blocked-role fallback, and auth checks.
    rot = _make_test_rotation(status=RotationStatus.RUNNING, horizon_end_utc=NOW + timedelta(hours=24))
    harness = _OverridesHarness(rotation=rot)
    harness.guild.chunked = False
    harness.install(monkeypatch)

    # Non-leader rejected for unassign and swap.
    with pytest.raises(RotationError) as unassign_perm:
        await unassign_rotation_slot(
            ctx=harness.make_ctx(),
            actor=make_member(user_id=USER_2_ID),
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            slot="Top",
        )
    assert unassign_perm.value.code == RotationErrorCode.PERMISSION_DENIED

    with pytest.raises(RotationError) as swap_perm:
        await swap_rotation_slots(
            ctx=harness.make_ctx(),
            actor=make_member(user_id=USER_2_ID),
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            slot_a="Top",
            slot_b="Bottom",
        )
    assert swap_perm.value.code == RotationErrorCode.PERMISSION_DENIED

    # Missing caller timezone uses action="slot_unassign" for unassign_rotation_slot.
    harness.user_settings[LEADER_ID] = UserSettings(user_id=LEADER_ID, timezone=None)
    with pytest.raises(AvailabilityError) as unassign_tz_err:
        await unassign_rotation_slot(
            ctx=harness.make_ctx(),
            actor=make_member(user_id=LEADER_ID),
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            slot="Top",
            raw_when="in 1h",
        )
    assert unassign_tz_err.value.code == AvailabilityErrorCode.TIMEZONE_REQUIRED
    assert unassign_tz_err.value.context.action == "slot_unassign"
    harness.user_settings[LEADER_ID] = UserSettings(user_id=LEADER_ID, timezone="UTC")

    # Unchunked guild checks target.roles directly for blocked roles.
    uncached_blocked = make_member(user_id=USER_2_ID, role_ids=(BLOCKED_ROLE_ID,))
    with pytest.raises(RotationError) as blocked_err:
        await assign_rotation_slot(
            ctx=harness.make_ctx(),
            actor=make_member(user_id=LEADER_ID),
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            slot="Top",
            target=uncached_blocked,
            raw_duration="1h",
        )
    assert blocked_err.value.code == RotationErrorCode.TARGET_RESTRICTED

    # Immediate (is_now=True) unassign while RUNNING.
    immediate_unassign = await unassign_rotation_slot(
        ctx=harness.make_ctx(),
        actor=make_member(user_id=LEADER_ID),
        rotation=RotationRef.by_channel(CHANNEL_ID_1),
        slot="Top",
    )
    assert immediate_unassign.mode == "unassigned"
    assert harness.unassign_calls[-1]["is_now"] is True

    # Status conflicts and None results while RUNNING.
    harness.assign_error = RotationStatusConflictError(
        current_status=RotationStatus.STOPPED,
        expected_status=RotationStatus.RUNNING,
    )
    with pytest.raises(RotationError) as assign_stopped:
        await assign_rotation_slot(
            ctx=harness.make_ctx(),
            actor=make_member(user_id=LEADER_ID),
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            slot="Top",
            target=make_member(user_id=USER_2_ID),
            raw_duration="1h",
        )
    assert assign_stopped.value.code == RotationErrorCode.ALREADY_STOPPED
    harness.assign_error = None

    harness.unassign_error = RotationStatusConflictError(
        current_status=RotationStatus.STOPPED,
        expected_status=RotationStatus.RUNNING,
    )
    with pytest.raises(RotationError) as unassign_stopped:
        await unassign_rotation_slot(
            ctx=harness.make_ctx(),
            actor=make_member(user_id=LEADER_ID),
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            slot="Top",
        )
    assert unassign_stopped.value.code == RotationErrorCode.ALREADY_STOPPED
    harness.unassign_error = None

    harness.swap_error = RotationStatusConflictError(
        current_status=RotationStatus.STOPPED,
        expected_status=RotationStatus.RUNNING,
    )
    with pytest.raises(RotationError) as swap_stopped:
        await swap_rotation_slots(
            ctx=harness.make_ctx(),
            actor=make_member(user_id=LEADER_ID),
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            slot_a="Top",
            slot_b="Bottom",
        )
    assert swap_stopped.value.code == RotationErrorCode.SWAP_REQUIRES_RUNNING
    harness.swap_error = None

    harness.assign_returns_none = True
    with pytest.raises(RotationError) as assign_none:
        await assign_rotation_slot(
            ctx=harness.make_ctx(),
            actor=make_member(user_id=LEADER_ID),
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            slot="Top",
            target=make_member(user_id=USER_2_ID),
            raw_duration="1h",
        )
    assert assign_none.value.code == RotationErrorCode.SLOT_NOT_FOUND
    harness.assign_returns_none = False

    harness.unassign_returns_none = True
    with pytest.raises(RotationError) as unassign_none:
        await unassign_rotation_slot(
            ctx=harness.make_ctx(),
            actor=make_member(user_id=LEADER_ID),
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            slot="Top",
        )
    assert unassign_none.value.code == RotationErrorCode.SLOT_NOT_FOUND
    harness.unassign_returns_none = False

    harness.swap_returns_none = True
    with pytest.raises(RotationError) as swap_none:
        await swap_rotation_slots(
            ctx=harness.make_ctx(),
            actor=make_member(user_id=LEADER_ID),
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            slot_a="Top",
            slot_b="Bottom",
        )
    assert swap_none.value.code == RotationErrorCode.SLOT_NOT_FOUND
