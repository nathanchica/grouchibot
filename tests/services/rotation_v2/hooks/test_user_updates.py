"""Unit tests for Discord-free rotation v2 per-user hook reconciler."""

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from data.rotation_v2.constants import (
    RotationBlockSource,
    RotationBlockState,
    RotationCheckinStatus,
    RotationStatus,
)
from data.rotation_v2.types import UserRotationMembershipRef
from services.rotation_v2.constants import (
    RotationBlockVacateReason,
    RotationMemberRemoveReason,
)
from services.rotation_v2.eligibility import (
    LoadedSchedulingCandidates,
    MemberEligibilityResult,
    RotationEligibilityFailure,
    ServerMembershipSnapshot,
)
from services.rotation_v2.engine import EngineCandidateSpec
from services.rotation_v2.hooks import user_updates as user_updates_mod
from services.rotation_v2.hooks.user_updates import reconcile_user_update
from services.rotation_v2.members import RemoveMemberResult
from tests.services.rotation_v2.hooks.helpers import (
    make_empty_channel_cache,
    make_member,
    make_multi_server_uow_factory,
)
from tests.services.rotation_v2.shift_fakes import (
    build_shift_uow_factory,
    make_block,
    make_candidate_loader,
    make_checkin,
    make_rotation,
    make_slot,
    make_team,
    utc_at,
)


def _stub_eligibility(
    monkeypatch: pytest.MonkeyPatch,
    failures: tuple[RotationEligibilityFailure, ...] = (),
) -> AsyncMock:
    async def _load(**kwargs: Any) -> dict[int, MemberEligibilityResult]:
        return {
            uid: MemberEligibilityResult(
                user_id=uid,
                failures=failures,
                timezone=None if RotationEligibilityFailure.MISSING_TIMEZONE in failures else "UTC",
            )
            for uid in kwargs["user_ids"]
        }

    mock = AsyncMock(side_effect=_load)
    monkeypatch.setattr(user_updates_mod, "load_member_eligibility", mock)
    return mock


async def test_reconcile_user_update_validation_and_fast_exits(monkeypatch: pytest.MonkeyPatch):
    # Direct membership snapshot without server_id must be rejected.
    with pytest.raises(ValueError, match="membership cannot be provided without server_id"):
        await reconcile_user_update(
            user_id=10,
            membership=ServerMembershipSnapshot(server_id=100, is_complete=True),
        )

    # Warm empty channel cache exits before opening any UoW.
    empty_cache = make_empty_channel_cache(server_id=100)
    uow_factory = AsyncMock()
    summary = await reconcile_user_update(
        user_id=10,
        server_id=100,
        now_utc=utc_at(6, 0),
        channel_cache=empty_cache,
        uow_factory=uow_factory,
    )
    assert not summary.has_changes
    uow_factory.assert_not_called()

    # Empty memberships exits before warmup or eligibility queries.
    warmup_fn = AsyncMock()
    elig_mock = _stub_eligibility(monkeypatch)
    no_ref_factory = make_multi_server_uow_factory(memberships=())
    summary = await reconcile_user_update(
        user_id=10,
        server_id=100,
        now_utc=utc_at(6, 0),
        uow_factory=no_ref_factory,
        character_warmup_fn=warmup_fn,
    )
    assert not summary.has_changes
    warmup_fn.assert_not_awaited()
    elig_mock.assert_not_awaited()


async def test_reconcile_user_update_classicrank_warmup_behaviors(monkeypatch: pytest.MonkeyPatch):
    rot = make_rotation(server_id=100, status=RotationStatus.STOPPED)
    uow_factory, _ = build_shift_uow_factory(rotation=rot, members=(make_member(rot.id, 10),))
    _stub_eligibility(monkeypatch)

    # Fresh snapshot skips upstream warmup call.
    monkeypatch.setattr(
        user_updates_mod,
        "get_first_user_characters",
        AsyncMock(return_value={10: SimpleNamespace(name="Hero")}),
    )
    monkeypatch.setattr(
        user_updates_mod,
        "load_cached_classicrank_characters",
        AsyncMock(return_value={"hero": SimpleNamespace(fetched_at=utc_at(5, 55))}),
    )
    monkeypatch.setattr(
        user_updates_mod, "lookup_cached_classicrank_record", lambda **_: SimpleNamespace(fetched_at=utc_at(5, 55))
    )
    monkeypatch.setattr(user_updates_mod, "is_snapshot_fresh", lambda **_: True)
    warmup_mock = AsyncMock()
    monkeypatch.setattr(user_updates_mod, "warmup_classicrank_characters", warmup_mock)

    await reconcile_user_update(user_id=10, server_id=100, now_utc=utc_at(6, 0), uow_factory=uow_factory)
    warmup_mock.assert_not_awaited()

    # Stale snapshot triggers warmup; errors are isolated and logged.
    monkeypatch.setattr(user_updates_mod, "is_snapshot_fresh", lambda **_: False)
    warmup_mock.side_effect = RuntimeError("upstream down")
    await reconcile_user_update(user_id=10, server_id=100, now_utc=utc_at(6, 0), uow_factory=uow_factory)
    warmup_mock.assert_awaited_once()

    # Disabled warmup skips custom callback too.
    custom_warmup = AsyncMock()
    await reconcile_user_update(
        user_id=10,
        server_id=100,
        now_utc=utc_at(6, 0),
        uow_factory=uow_factory,
        character_warmup_fn=custom_warmup,
        enable_classicrank_warmup=False,
    )
    custom_warmup.assert_not_awaited()

    # Non-roster holder does not trigger warmup.
    non_roster_factory = make_multi_server_uow_factory(
        memberships=(
            UserRotationMembershipRef(
                server_id=100,
                rotation_id=rot.id,
                status=RotationStatus.STOPPED,
                is_roster_member=False,
                has_active_or_future_blocks=True,
            ),
        )
    )
    await reconcile_user_update(
        user_id=10,
        server_id=100,
        now_utc=utc_at(6, 0),
        uow_factory=non_roster_factory,
        character_warmup_fn=custom_warmup,
    )
    custom_warmup.assert_not_awaited()


@pytest.mark.parametrize(
    ("failure", "expected_reason"),
    [
        (RotationEligibilityFailure.NOT_IN_SERVER, RotationMemberRemoveReason.GUILD_LEFT),
        (RotationEligibilityFailure.TIMED_OUT, RotationMemberRemoveReason.RESTRICTED),
        (RotationEligibilityFailure.BLOCKED_ROLE, RotationMemberRemoveReason.RESTRICTED),
    ],
)
async def test_reconcile_user_update_hard_failures_evict_running_and_stopped(
    monkeypatch: pytest.MonkeyPatch,
    failure: RotationEligibilityFailure,
    expected_reason: RotationMemberRemoveReason,
):
    running_rot = make_rotation(server_id=100, status=RotationStatus.RUNNING, started_at=utc_at(4, 0))
    stopped_rot = make_rotation(server_id=100, status=RotationStatus.STOPPED, started_at=None)
    refs = (
        UserRotationMembershipRef(
            server_id=100,
            rotation_id=stopped_rot.id,
            status=RotationStatus.STOPPED,
            is_roster_member=True,
            has_active_or_future_blocks=False,
            started_at=None,
        ),
        UserRotationMembershipRef(
            server_id=100,
            rotation_id=running_rot.id,
            status=RotationStatus.RUNNING,
            is_roster_member=True,
            has_active_or_future_blocks=True,
            started_at=utc_at(4, 0),
        ),
    )
    _stub_eligibility(monkeypatch, failures=(failure,))
    evicted_calls: list[tuple[UUID, RotationMemberRemoveReason]] = []

    async def _fake_evict(**kwargs: Any) -> RemoveMemberResult:
        rid = kwargs["rotation"].rotation_id
        evicted_calls.append((rid, kwargs["reason"]))
        rot_obj = running_rot if rid == running_rot.id else stopped_rot
        return RemoveMemberResult(
            rotation=rot_obj,
            removed_user_id=kwargs["user_id"],
            reason=kwargs["reason"],
            self_removed=False,
            removed_from_roster=(kwargs["reason"] is RotationMemberRemoveReason.GUILD_LEFT),
            removed_priority_slot_ids=(),
            cleared_seed_slot_ids=(),
            vacated_blocks=(),
            closed_sessions=(),
            cancelled_checkin_ids=(),
            cancelled_checkin_message_ids=(5001,) if rid == running_rot.id else (),
            cancelled_fill_ids=(),
            cancelled_fill_message_ids=(6001,) if rid == running_rot.id else (),
        )

    monkeypatch.setattr(user_updates_mod, "evict_member_from_rotation", AsyncMock(side_effect=_fake_evict))
    summary = await reconcile_user_update(
        user_id=10,
        server_id=100,
        now_utc=utc_at(6, 0),
        uow_factory=make_multi_server_uow_factory(memberships=refs),
        enable_classicrank_warmup=False,
    )
    # Running rotation ordered before stopped rotation (NULLS LAST).
    assert evicted_calls == [
        (running_rot.id, expected_reason),
        (stopped_rot.id, expected_reason),
    ]
    assert summary.changed_rotation_ids == (running_rot.id, stopped_rot.id)
    assert summary.cancelled_checkin_message_ids == (5001,)
    assert summary.cancelled_fill_message_ids == (6001,)
    assert summary.has_discord_actions is True


@pytest.mark.parametrize(
    ("failures", "expected_vacate_reason"),
    [
        ((RotationEligibilityFailure.AVAILABILITY_PAUSED,), RotationBlockVacateReason.AVAILABILITY_CHANGED),
        ((RotationEligibilityFailure.MISSING_AVAILABILITY,), RotationBlockVacateReason.AVAILABILITY_CHANGED),
        ((RotationEligibilityFailure.MISSING_TIMEZONE,), RotationBlockVacateReason.ELIGIBILITY_LOST),
        ((RotationEligibilityFailure.MISSING_CHARACTER,), RotationBlockVacateReason.ELIGIBILITY_LOST),
        (
            (RotationEligibilityFailure.MISSING_TIMEZONE, RotationEligibilityFailure.AVAILABILITY_PAUSED),
            RotationBlockVacateReason.ELIGIBILITY_LOST,
        ),
    ],
)
async def test_reconcile_user_update_soft_failure_quietly_frees_only_future_unconfirmed_auto_blocks(
    monkeypatch: pytest.MonkeyPatch,
    failures: tuple[RotationEligibilityFailure, ...],
    expected_vacate_reason: RotationBlockVacateReason,
):
    now = utc_at(6, 10)  # auto_start = 6:30
    rot = make_rotation(
        server_id=100, status=RotationStatus.RUNNING, started_at=utc_at(4, 0), horizon_end_utc=utc_at(30, 0)
    )
    team = make_team(rot.id)
    slot = make_slot(rot.id, team.id)

    # Blocks owned by user 10:
    b_imminent_auto = make_block(
        rot.id, slot.id, 10, utc_at(6, 0), source=RotationBlockSource.AUTO, state=RotationBlockState.UNCONFIRMED
    )
    b_future_confirmed = make_block(
        rot.id, slot.id, 10, utc_at(6, 30), source=RotationBlockSource.AUTO, state=RotationBlockState.CONFIRMED
    )
    b_future_needs_cover = make_block(
        rot.id, slot.id, 10, utc_at(7, 0), source=RotationBlockSource.AUTO, state=RotationBlockState.NEEDS_COVER
    )
    b_future_manual = make_block(
        rot.id, slot.id, 10, utc_at(7, 30), source=RotationBlockSource.MANUAL, state=RotationBlockState.UNCONFIRMED
    )
    b_future_claim = make_block(
        rot.id, slot.id, 10, utc_at(8, 0), source=RotationBlockSource.CLAIM, state=RotationBlockState.CONFIRMED
    )
    b_future_seed = make_block(
        rot.id, slot.id, 10, utc_at(8, 30), source=RotationBlockSource.SEED, state=RotationBlockState.CONFIRMED
    )
    b_future_auto = make_block(
        rot.id, slot.id, 10, utc_at(9, 0), source=RotationBlockSource.AUTO, state=RotationBlockState.UNCONFIRMED
    )

    checkin = make_checkin(
        rot.id,
        slot.id,
        10,
        shift_start_utc=utc_at(9, 0),
        shift_end_utc=utc_at(9, 30),
        pinged_at=utc_at(8, 45),
        deadline_at=utc_at(8, 55),
        message_id=7777,
    )
    uow_factory, state = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=(make_member(rot.id, 10), make_member(rot.id, 20)),
        blocks=[
            b_imminent_auto,
            b_future_confirmed,
            b_future_needs_cover,
            b_future_manual,
            b_future_claim,
            b_future_seed,
            b_future_auto,
        ],
        checkins=[checkin],
    )
    _stub_eligibility(monkeypatch, failures=failures)
    loader = make_candidate_loader(user_ids=(20,), avail_start=utc_at(9, 0), avail_end=utc_at(9, 30))

    summary = await reconcile_user_update(
        user_id=10,
        server_id=100,
        now_utc=now,
        uow_factory=uow_factory,
        candidate_loader=loader,
        enable_classicrank_warmup=False,
    )
    assert len(summary.soft_reconciles) == 1
    soft = summary.soft_reconciles[0]
    assert soft.vacate_reason is expected_vacate_reason
    assert [b.block_start_utc for b in soft.vacated_blocks] == [utc_at(9, 0)]
    assert soft.cancelled_checkin_message_ids == (7777,)
    assert summary.cancelled_checkin_message_ids == (7777,)
    assert state["checkins"][checkin.id].status is RotationCheckinStatus.CANCELLED
    assert state["opt_outs"] == {}
    assert state["fills"] == {}
    assert state["blocks"][(slot.id, utc_at(9, 0))].user_id == 20
    # All protected blocks stay untouched on user 10.
    for ts in (utc_at(6, 0), utc_at(6, 30), utc_at(7, 0), utc_at(7, 30), utc_at(8, 0), utc_at(8, 30)):
        assert state["blocks"][(slot.id, ts)].user_id == 10


async def test_reconcile_user_update_eligible_trims_uncovered_and_fills_new_open_blocks(
    monkeypatch: pytest.MonkeyPatch,
):
    now = utc_at(6, 10)  # auto_start = 6:30
    rot = make_rotation(
        server_id=100, status=RotationStatus.RUNNING, started_at=utc_at(4, 0), horizon_end_utc=utc_at(12, 0)
    )
    team = make_team(rot.id)
    slot = make_slot(rot.id, team.id)

    # User 10 has unconfirmed AUTO at 8:00 (still covered) and 8:30 (no longer covered),
    # plus confirmed AUTO at 9:00 (no longer covered, MUST remain locked), and 9:30 is OPEN.
    b_800 = make_block(
        rot.id, slot.id, 10, utc_at(8, 0), source=RotationBlockSource.AUTO, state=RotationBlockState.UNCONFIRMED
    )
    b_830 = make_block(
        rot.id, slot.id, 10, utc_at(8, 30), source=RotationBlockSource.AUTO, state=RotationBlockState.UNCONFIRMED
    )
    b_900 = make_block(
        rot.id, slot.id, 10, utc_at(9, 0), source=RotationBlockSource.AUTO, state=RotationBlockState.CONFIRMED
    )
    uow_factory, state = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=(make_member(rot.id, 10), make_member(rot.id, 20)),
        blocks=[b_800, b_830, b_900],
    )
    _stub_eligibility(monkeypatch, failures=())

    # User 10 covers 8:00 and newly covers 9:30; user 20 covers 8:30.
    async def _loader(**kwargs: Any) -> LoadedSchedulingCandidates:
        candidates = (
            EngineCandidateSpec(
                user_id=10,
                joined_at=utc_at(0, 0),
                sort_order=10,
                available_blocks=frozenset({utc_at(8, 0), utc_at(9, 30)}),
            ),
            EngineCandidateSpec(
                user_id=20,
                joined_at=utc_at(0, 0),
                sort_order=20,
                available_blocks=frozenset({utc_at(8, 30)}),
            ),
        )
        return LoadedSchedulingCandidates(
            candidates=candidates,
            eligibility_by_user={
                10: MemberEligibilityResult(user_id=10, timezone="UTC"),
                20: MemberEligibilityResult(user_id=20, timezone="UTC"),
            },
            ineligible_user_ids=frozenset(),
            window_start_utc=kwargs["window_start_utc"],
            availability_end_utc=kwargs["availability_end_utc"],
        )

    summary = await reconcile_user_update(
        user_id=10,
        server_id=100,
        now_utc=now,
        uow_factory=uow_factory,
        candidate_loader=_loader,
        enable_classicrank_warmup=False,
    )
    assert summary.changed_rotation_ids == (rot.id,)
    soft = summary.soft_reconciles[0]
    assert soft.vacate_reason is RotationBlockVacateReason.AVAILABILITY_CHANGED
    assert [b.block_start_utc for b in soft.vacated_blocks] == [utc_at(8, 30)]
    assert state["blocks"][(slot.id, utc_at(8, 0))].user_id == 10
    assert state["blocks"][(slot.id, utc_at(8, 30))].user_id == 20
    assert state["blocks"][(slot.id, utc_at(9, 0))].user_id == 10
    assert state["blocks"][(slot.id, utc_at(9, 30))].user_id == 10
    assert state["opt_outs"] == {}


async def test_reconcile_user_update_eligible_preload_miss_falls_back_for_coverage(
    monkeypatch: pytest.MonkeyPatch,
):
    now = utc_at(6, 10)
    rot = make_rotation(
        server_id=100, status=RotationStatus.RUNNING, started_at=utc_at(4, 0), horizon_end_utc=utc_at(30, 0)
    )
    team = make_team(rot.id)
    slot = make_slot(rot.id, team.id)
    b_830 = make_block(
        rot.id, slot.id, 10, utc_at(8, 30), source=RotationBlockSource.AUTO, state=RotationBlockState.UNCONFIRMED
    )
    uow_factory, state = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=(make_member(rot.id, 10), make_member(rot.id, 20)),
        blocks=[b_830],
    )
    _stub_eligibility(monkeypatch, failures=())

    call_count = 0

    async def _loader(**kwargs: Any) -> LoadedSchedulingCandidates:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            # First preload misses user 10 (simulating concurrent join / stale window).
            return LoadedSchedulingCandidates(
                candidates=(),
                eligibility_by_user={20: MemberEligibilityResult(user_id=20, timezone="UTC")},
                ineligible_user_ids=frozenset(),
                window_start_utc=kwargs["window_start_utc"],
                availability_end_utc=kwargs["availability_end_utc"],
            )
        # Targeted fallback reload confirms user 10 does not cover 8:30.
        return LoadedSchedulingCandidates(
            candidates=(),
            eligibility_by_user={10: MemberEligibilityResult(user_id=10, timezone="UTC")},
            ineligible_user_ids=frozenset(),
            window_start_utc=kwargs["window_start_utc"],
            availability_end_utc=kwargs["availability_end_utc"],
        )

    summary = await reconcile_user_update(
        user_id=10,
        server_id=100,
        now_utc=now,
        uow_factory=uow_factory,
        candidate_loader=_loader,
        enable_classicrank_warmup=False,
    )
    assert call_count >= 2
    assert summary.changed_rotation_ids == (rot.id,)
    assert (slot.id, utc_at(8, 30)) not in state["blocks"]


async def test_reconcile_user_update_cross_server_error_isolation(monkeypatch: pytest.MonkeyPatch):
    rot_a = make_rotation(server_id=100, status=RotationStatus.RUNNING, started_at=utc_at(4, 0))
    rot_b = make_rotation(server_id=200, status=RotationStatus.RUNNING, started_at=utc_at(4, 0))
    refs = (
        UserRotationMembershipRef(
            server_id=100,
            rotation_id=rot_a.id,
            status=RotationStatus.RUNNING,
            is_roster_member=True,
            has_active_or_future_blocks=False,
            started_at=utc_at(4, 0),
        ),
        UserRotationMembershipRef(
            server_id=200,
            rotation_id=rot_b.id,
            status=RotationStatus.RUNNING,
            is_roster_member=True,
            has_active_or_future_blocks=False,
            started_at=utc_at(4, 0),
        ),
    )

    async def _flaky_elig(**kwargs: Any) -> dict[int, MemberEligibilityResult]:
        if kwargs["server_id"] == 100:
            raise RuntimeError("boom on server 100")
        return {
            10: MemberEligibilityResult(
                user_id=10,
                failures=(RotationEligibilityFailure.NOT_IN_SERVER,),
            )
        }

    monkeypatch.setattr(user_updates_mod, "load_member_eligibility", AsyncMock(side_effect=_flaky_elig))
    evict_mock = AsyncMock(
        return_value=RemoveMemberResult(
            rotation=rot_b,
            removed_user_id=10,
            reason=RotationMemberRemoveReason.GUILD_LEFT,
            self_removed=False,
            removed_from_roster=True,
            removed_priority_slot_ids=(),
            cleared_seed_slot_ids=(),
            vacated_blocks=(),
            closed_sessions=(),
            cancelled_checkin_ids=(),
            cancelled_checkin_message_ids=(),
            cancelled_fill_ids=(),
            cancelled_fill_message_ids=(),
        )
    )
    monkeypatch.setattr(user_updates_mod, "evict_member_from_rotation", evict_mock)

    summary = await reconcile_user_update(
        user_id=10,
        server_id=None,
        now_utc=utc_at(6, 0),
        uow_factory=make_multi_server_uow_factory(memberships=refs),
        enable_classicrank_warmup=False,
    )
    assert summary.changed_rotation_ids == (rot_b.id,)
    assert summary.failed_server_ids == (100,)
    evict_mock.assert_awaited_once()

    # CancelledError must never be swallowed.
    async def _cancel_elig(**_kwargs: Any) -> dict[int, MemberEligibilityResult]:
        raise asyncio.CancelledError

    monkeypatch.setattr(user_updates_mod, "load_member_eligibility", AsyncMock(side_effect=_cancel_elig))
    with pytest.raises(asyncio.CancelledError):
        await reconcile_user_update(
            user_id=10,
            server_id=None,
            now_utc=utc_at(6, 0),
            uow_factory=make_multi_server_uow_factory(memberships=refs),
            enable_classicrank_warmup=False,
        )


async def test_reconcile_user_update_runs_multiple_rotations_in_start_order(monkeypatch: pytest.MonkeyPatch):
    now = utc_at(6, 10)
    rot_earlier = make_rotation(server_id=100, status=RotationStatus.RUNNING, started_at=utc_at(3, 0))
    rot_later = make_rotation(server_id=100, status=RotationStatus.RUNNING, started_at=utc_at(5, 0))
    refs = (
        UserRotationMembershipRef(
            server_id=100,
            rotation_id=rot_later.id,
            status=RotationStatus.RUNNING,
            is_roster_member=True,
            has_active_or_future_blocks=False,
            started_at=utc_at(5, 0),
        ),
        UserRotationMembershipRef(
            server_id=100,
            rotation_id=rot_earlier.id,
            status=RotationStatus.RUNNING,
            is_roster_member=True,
            has_active_or_future_blocks=False,
            started_at=utc_at(3, 0),
        ),
    )
    _stub_eligibility(monkeypatch, failures=())
    order: list[UUID] = []

    async def _fake_eligible(**kwargs: Any) -> None:
        order.append(kwargs["rotation_id"])
        return None

    monkeypatch.setattr(
        user_updates_mod, "_reconcile_eligible_user_for_rotation", AsyncMock(side_effect=_fake_eligible)
    )
    await reconcile_user_update(
        user_id=10,
        server_id=100,
        now_utc=now,
        uow_factory=make_multi_server_uow_factory(memberships=refs),
        enable_classicrank_warmup=False,
    )
    assert order == [rot_earlier.id, rot_later.id]


@pytest.mark.parametrize("now", [utc_at(6, 16), utc_at(6, 26)])
@pytest.mark.parametrize("soft_failure", [True, False])
async def test_reconcile_user_update_does_not_split_inflight_imminent_checkin(
    monkeypatch: pytest.MonkeyPatch,
    now: Any,
    soft_failure: bool,
):
    # At both 06:16 (active check-in) and 06:26 (overdue check-in), auto_start is 07:00.
    # The 06:30-08:30 PINGED check-in spans auto_start and must never be split or cancelled;
    # the separate 10:00 future unconfirmed block must still be freed quietly.
    rot = make_rotation(
        server_id=100,
        status=RotationStatus.RUNNING,
        started_at=utc_at(4, 0),
        horizon_end_utc=utc_at(14, 0),
    )
    team = make_team(rot.id)
    slot = make_slot(rot.id, team.id)
    blocks = [
        make_block(
            rot.id, slot.id, 10, utc_at(6, 30), source=RotationBlockSource.AUTO, state=RotationBlockState.UNCONFIRMED
        ),
        make_block(
            rot.id, slot.id, 10, utc_at(7, 0), source=RotationBlockSource.AUTO, state=RotationBlockState.UNCONFIRMED
        ),
        make_block(
            rot.id, slot.id, 10, utc_at(7, 30), source=RotationBlockSource.AUTO, state=RotationBlockState.UNCONFIRMED
        ),
        make_block(
            rot.id, slot.id, 10, utc_at(8, 0), source=RotationBlockSource.AUTO, state=RotationBlockState.UNCONFIRMED
        ),
        make_block(
            rot.id, slot.id, 10, utc_at(10, 0), source=RotationBlockSource.AUTO, state=RotationBlockState.UNCONFIRMED
        ),
    ]
    checkin = make_checkin(
        rot.id,
        slot.id,
        10,
        shift_start_utc=utc_at(6, 30),
        shift_end_utc=utc_at(8, 30),
        pinged_at=utc_at(6, 15),
        deadline_at=utc_at(6, 25),
        message_id=8888,
    )
    uow_factory, state = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=(make_member(rot.id, 10), make_member(rot.id, 20)),
        blocks=blocks,
        checkins=[checkin],
    )
    failures = (RotationEligibilityFailure.AVAILABILITY_PAUSED,) if soft_failure else ()
    _stub_eligibility(monkeypatch, failures=failures)
    loader = make_candidate_loader(user_ids=(20,), avail_start=utc_at(10, 0), avail_end=utc_at(10, 30))

    summary = await reconcile_user_update(
        user_id=10,
        server_id=100,
        now_utc=now,
        uow_factory=uow_factory,
        candidate_loader=loader,
        enable_classicrank_warmup=False,
    )

    assert state["checkins"][checkin.id].status is RotationCheckinStatus.PINGED
    assert summary.cancelled_checkin_message_ids == ()
    for ts in (utc_at(6, 30), utc_at(7, 0), utc_at(7, 30), utc_at(8, 0)):
        assert state["blocks"][(slot.id, ts)].user_id == 10
    assert state["blocks"][(slot.id, utc_at(10, 0))].user_id == 20


async def test_reconcile_user_update_eligible_preload_miss_reloads_and_assigns_new_block(
    monkeypatch: pytest.MonkeyPatch,
):
    now = utc_at(6, 10)
    rot = make_rotation(
        server_id=100,
        status=RotationStatus.RUNNING,
        started_at=utc_at(4, 0),
        horizon_end_utc=utc_at(12, 0),
    )
    team = make_team(rot.id)
    slot = make_slot(rot.id, team.id)
    uow_factory, state = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=(make_member(rot.id, 10), make_member(rot.id, 20)),
        blocks=[],
    )
    _stub_eligibility(monkeypatch, failures=())

    call_count = 0

    async def _loader(**kwargs: Any) -> LoadedSchedulingCandidates:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            # First preload misses user 10 (e.g. concurrent join between Phase 1 and Phase 3).
            return LoadedSchedulingCandidates(
                candidates=(),
                eligibility_by_user={20: MemberEligibilityResult(user_id=20, timezone="UTC")},
                ineligible_user_ids=frozenset(),
                window_start_utc=kwargs["window_start_utc"],
                availability_end_utc=kwargs["availability_end_utc"],
            )
        # Reload triggered by dropping stale preload includes user 10 covering open block 09:30.
        return LoadedSchedulingCandidates(
            candidates=(
                EngineCandidateSpec(
                    user_id=10,
                    joined_at=utc_at(0, 0),
                    sort_order=10,
                    available_blocks=frozenset({utc_at(9, 30)}),
                ),
            ),
            eligibility_by_user={
                10: MemberEligibilityResult(user_id=10, timezone="UTC"),
                20: MemberEligibilityResult(user_id=20, timezone="UTC"),
            },
            ineligible_user_ids=frozenset(),
            window_start_utc=kwargs["window_start_utc"],
            availability_end_utc=kwargs["availability_end_utc"],
        )

    summary = await reconcile_user_update(
        user_id=10,
        server_id=100,
        now_utc=now,
        uow_factory=uow_factory,
        candidate_loader=_loader,
        enable_classicrank_warmup=False,
    )
    assert call_count >= 2
    assert summary.changed_rotation_ids == (rot.id,)
    assert state["blocks"][(slot.id, utc_at(9, 30))].user_id == 10


async def test_reconcile_user_update_skips_server_when_blocked_role_check_skipped(
    monkeypatch: pytest.MonkeyPatch,
):
    rot_100 = make_rotation(server_id=100, status=RotationStatus.RUNNING, started_at=utc_at(4, 0))
    rot_200 = make_rotation(server_id=200, status=RotationStatus.RUNNING, started_at=utc_at(4, 0))
    refs = (
        UserRotationMembershipRef(
            server_id=100,
            rotation_id=rot_100.id,
            status=RotationStatus.RUNNING,
            is_roster_member=True,
            has_active_or_future_blocks=False,
            started_at=utc_at(4, 0),
        ),
        UserRotationMembershipRef(
            server_id=200,
            rotation_id=rot_200.id,
            status=RotationStatus.RUNNING,
            is_roster_member=True,
            has_active_or_future_blocks=False,
            started_at=utc_at(4, 0),
        ),
    )

    async def _elig_with_skip(**kwargs: Any) -> dict[int, MemberEligibilityResult]:
        if kwargs["server_id"] == 100:
            # Simulates membership_provider returning None while server 100 has blocked roles configured.
            return {
                10: MemberEligibilityResult(
                    user_id=10,
                    timezone="UTC",
                    blocked_role_check_skipped=True,
                )
            }
        return {
            10: MemberEligibilityResult(
                user_id=10,
                failures=(RotationEligibilityFailure.BLOCKED_ROLE,),
            )
        }

    monkeypatch.setattr(user_updates_mod, "load_member_eligibility", AsyncMock(side_effect=_elig_with_skip))
    eligible_mock = AsyncMock(return_value=None)
    monkeypatch.setattr(user_updates_mod, "_reconcile_eligible_user_for_rotation", eligible_mock)
    evict_mock = AsyncMock(
        return_value=RemoveMemberResult(
            rotation=rot_200,
            removed_user_id=10,
            reason=RotationMemberRemoveReason.RESTRICTED,
            self_removed=False,
            removed_from_roster=False,
            removed_priority_slot_ids=(),
            cleared_seed_slot_ids=(),
            vacated_blocks=(),
            closed_sessions=(),
            cancelled_checkin_ids=(),
            cancelled_checkin_message_ids=(),
            cancelled_fill_ids=(),
            cancelled_fill_message_ids=(),
        )
    )
    monkeypatch.setattr(user_updates_mod, "evict_member_from_rotation", evict_mock)

    summary = await reconcile_user_update(
        user_id=10,
        server_id=None,
        now_utc=utc_at(6, 0),
        membership_provider=lambda sid: None if sid == 100 else ServerMembershipSnapshot(server_id=sid),
        uow_factory=make_multi_server_uow_factory(memberships=refs),
        enable_classicrank_warmup=False,
    )
    eligible_mock.assert_not_awaited()
    evict_mock.assert_awaited_once()
    assert summary.changed_rotation_ids == (rot_200.id,)


async def test_reconcile_user_update_evicts_timed_out_user_without_refill_when_membership_missing(
    monkeypatch: pytest.MonkeyPatch,
):
    rot = make_rotation(server_id=100, status=RotationStatus.RUNNING, started_at=utc_at(4, 0))
    refs = (
        UserRotationMembershipRef(
            server_id=100,
            rotation_id=rot.id,
            status=RotationStatus.RUNNING,
            is_roster_member=True,
            has_active_or_future_blocks=True,
            started_at=utc_at(4, 0),
        ),
    )

    async def _timed_out_with_skip(**_kwargs: Any) -> dict[int, MemberEligibilityResult]:
        return {
            10: MemberEligibilityResult(
                user_id=10,
                failures=(RotationEligibilityFailure.TIMED_OUT,),
                blocked_role_check_skipped=True,
            )
        }

    evict_mock = AsyncMock(
        return_value=RemoveMemberResult(
            rotation=rot,
            removed_user_id=10,
            reason=RotationMemberRemoveReason.RESTRICTED,
            self_removed=False,
            removed_from_roster=False,
            removed_priority_slot_ids=(),
            cleared_seed_slot_ids=(),
            vacated_blocks=(),
            closed_sessions=(),
            cancelled_checkin_ids=(),
            cancelled_checkin_message_ids=(),
            cancelled_fill_ids=(),
            cancelled_fill_message_ids=(),
        )
    )
    monkeypatch.setattr(user_updates_mod, "load_member_eligibility", AsyncMock(side_effect=_timed_out_with_skip))
    monkeypatch.setattr(user_updates_mod, "evict_member_from_rotation", evict_mock)

    summary = await reconcile_user_update(
        user_id=10,
        server_id=100,
        now_utc=utc_at(6, 10),
        membership=None,
        uow_factory=make_multi_server_uow_factory(memberships=refs),
        enable_classicrank_warmup=False,
    )
    assert summary.changed_rotation_ids == (rot.id,)
    evict_mock.assert_awaited_once()
    assert evict_mock.await_args is not None
    assert evict_mock.await_args.kwargs["reason"] is RotationMemberRemoveReason.RESTRICTED
    assert evict_mock.await_args.kwargs["reschedule_future"] is False
    assert evict_mock.await_args.kwargs["open_imminent_fills"] is False


async def test_reconcile_user_update_soft_failure_vacates_without_refill_when_membership_missing(
    monkeypatch: pytest.MonkeyPatch,
):
    now = utc_at(6, 10)  # auto_start = 6:30
    rot = make_rotation(
        server_id=100,
        status=RotationStatus.RUNNING,
        started_at=utc_at(4, 0),
        horizon_end_utc=utc_at(12, 0),
    )
    team = make_team(rot.id)
    slot = make_slot(rot.id, team.id)
    uow_factory, state = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=(make_member(rot.id, 10), make_member(rot.id, 20)),
        blocks=[
            make_block(
                rot.id, slot.id, 10, utc_at(8, 0), source=RotationBlockSource.AUTO, state=RotationBlockState.UNCONFIRMED
            ),
        ],
    )

    async def _soft_with_skip(**_kwargs: Any) -> dict[int, MemberEligibilityResult]:
        return {
            10: MemberEligibilityResult(
                user_id=10,
                failures=(RotationEligibilityFailure.AVAILABILITY_PAUSED,),
                blocked_role_check_skipped=True,
            )
        }

    loader = AsyncMock()
    monkeypatch.setattr(user_updates_mod, "load_member_eligibility", AsyncMock(side_effect=_soft_with_skip))

    summary = await reconcile_user_update(
        user_id=10,
        server_id=100,
        now_utc=now,
        membership=None,
        uow_factory=uow_factory,
        candidate_loader=loader,
        enable_classicrank_warmup=False,
    )
    assert summary.changed_rotation_ids == (rot.id,)
    assert state["blocks"] == {}
    loader.assert_not_awaited()


async def test_reconcile_user_update_skips_incomplete_snapshot_absent_user_with_blocked_roles(
    monkeypatch: pytest.MonkeyPatch,
):
    rot = make_rotation(server_id=100, status=RotationStatus.RUNNING, started_at=utc_at(4, 0))
    refs = (
        UserRotationMembershipRef(
            server_id=100,
            rotation_id=rot.id,
            status=RotationStatus.RUNNING,
            is_roster_member=True,
            has_active_or_future_blocks=False,
            started_at=utc_at(4, 0),
        ),
    )

    async def _incomplete_skip(**_kwargs: Any) -> dict[int, MemberEligibilityResult]:
        return {
            10: MemberEligibilityResult(
                user_id=10,
                timezone="UTC",
                blocked_role_check_skipped=True,
            )
        }

    eligible_mock = AsyncMock(return_value=None)
    monkeypatch.setattr(user_updates_mod, "load_member_eligibility", AsyncMock(side_effect=_incomplete_skip))
    monkeypatch.setattr(user_updates_mod, "_reconcile_eligible_user_for_rotation", eligible_mock)

    incomplete = ServerMembershipSnapshot(
        server_id=100,
        is_complete=False,
        member_role_ids_by_user={20: frozenset()},
    )
    summary = await reconcile_user_update(
        user_id=10,
        server_id=100,
        now_utc=utc_at(6, 10),
        membership=incomplete,
        uow_factory=make_multi_server_uow_factory(memberships=refs),
        enable_classicrank_warmup=False,
    )
    assert not summary.has_changes
    eligible_mock.assert_not_awaited()


async def test_reconcile_user_update_non_roster_holder_avoids_locked_roster_reload(
    monkeypatch: pytest.MonkeyPatch,
):
    now = utc_at(6, 10)
    rot = make_rotation(
        server_id=100,
        status=RotationStatus.RUNNING,
        started_at=utc_at(4, 0),
        horizon_end_utc=utc_at(12, 0),
    )
    team = make_team(rot.id)
    slot = make_slot(rot.id, team.id)
    _stub_eligibility(monkeypatch, failures=())

    # Case 1: Non-roster holder with only a confirmed block skips candidate loading and locking entirely.
    confirmed_factory, confirmed_state = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=(make_member(rot.id, 20),),
        blocks=[
            make_block(
                rot.id, slot.id, 10, utc_at(8, 0), source=RotationBlockSource.MANUAL, state=RotationBlockState.CONFIRMED
            ),
        ],
    )
    no_call_loader = AsyncMock()
    summary_confirmed = await reconcile_user_update(
        user_id=10,
        server_id=100,
        now_utc=now,
        uow_factory=confirmed_factory,
        candidate_loader=no_call_loader,
        enable_classicrank_warmup=False,
    )
    assert not summary_confirmed.has_changes
    assert confirmed_state["lock_calls"] == 0
    no_call_loader.assert_not_awaited()

    # Case 2: Non-roster holder with an uncovered unconfirmed AUTO block vacates and refills using
    # the unlocked preload (targeted fallback checks only user 10, never the full roster under lock).
    auto_factory, auto_state = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=(make_member(rot.id, 20), make_member(rot.id, 21)),
        blocks=[
            make_block(
                rot.id, slot.id, 10, utc_at(8, 0), source=RotationBlockSource.AUTO, state=RotationBlockState.UNCONFIRMED
            ),
        ],
    )
    loader_member_calls: list[list[int]] = []

    async def _tracking_loader(**kwargs: Any) -> LoadedSchedulingCandidates:
        member_ids = [member.user_id for member in kwargs["members"]]
        loader_member_calls.append(member_ids)
        if member_ids == [10]:
            return LoadedSchedulingCandidates(
                candidates=(),
                eligibility_by_user={10: MemberEligibilityResult(user_id=10, timezone="UTC")},
                ineligible_user_ids=frozenset(),
                window_start_utc=kwargs["window_start_utc"],
                availability_end_utc=kwargs["availability_end_utc"],
            )
        return LoadedSchedulingCandidates(
            candidates=(
                EngineCandidateSpec(
                    user_id=20,
                    joined_at=utc_at(0, 0),
                    sort_order=20,
                    available_blocks=frozenset({utc_at(8, 0)}),
                ),
            ),
            eligibility_by_user={
                20: MemberEligibilityResult(user_id=20, timezone="UTC"),
                21: MemberEligibilityResult(user_id=21, timezone="UTC"),
            },
            ineligible_user_ids=frozenset(),
            window_start_utc=kwargs["window_start_utc"],
            availability_end_utc=kwargs["availability_end_utc"],
        )

    summary_auto = await reconcile_user_update(
        user_id=10,
        server_id=100,
        now_utc=now,
        uow_factory=auto_factory,
        candidate_loader=_tracking_loader,
        enable_classicrank_warmup=False,
    )
    assert summary_auto.changed_rotation_ids == (rot.id,)
    assert auto_state["blocks"][(slot.id, utc_at(8, 0))].user_id == 20
    # Full roster [20, 21] was loaded only once (outside lock); targeted fallback checked only [10].
    assert loader_member_calls == [[20, 21], [10]]


async def test_reconcile_user_update_classicrank_warmup_skips_out_of_bounds_name(monkeypatch: pytest.MonkeyPatch):
    rot = make_rotation(server_id=100, status=RotationStatus.STOPPED)
    uow_factory, _ = build_shift_uow_factory(rotation=rot, members=(make_member(rot.id, 10),))
    _stub_eligibility(monkeypatch)
    monkeypatch.setattr(
        user_updates_mod,
        "get_first_user_characters",
        AsyncMock(return_value={10: SimpleNamespace(name="X" * 100)}),
    )
    load_cached_mock = AsyncMock()
    warmup_mock = AsyncMock()
    monkeypatch.setattr(user_updates_mod, "load_cached_classicrank_characters", load_cached_mock)
    monkeypatch.setattr(user_updates_mod, "warmup_classicrank_characters", warmup_mock)

    await reconcile_user_update(user_id=10, server_id=100, now_utc=utc_at(6, 0), uow_factory=uow_factory)
    load_cached_mock.assert_not_awaited()
    warmup_mock.assert_not_awaited()


async def test_reconcile_user_update_blocked_role_skip_trims_uncovered_without_refill_when_membership_missing(
    monkeypatch: pytest.MonkeyPatch,
):
    now = utc_at(6, 10)  # auto_start = 06:30
    rot = make_rotation(
        server_id=100,
        status=RotationStatus.RUNNING,
        started_at=utc_at(4, 0),
        horizon_end_utc=utc_at(12, 0),
    )
    team = make_team(rot.id)
    slot = make_slot(rot.id, team.id)
    uow_factory, state = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=(make_member(rot.id, 10), make_member(rot.id, 20)),
        blocks=[
            make_block(
                rot.id, slot.id, 10, utc_at(8, 0), source=RotationBlockSource.AUTO, state=RotationBlockState.UNCONFIRMED
            ),
            make_block(
                rot.id, slot.id, 10, utc_at(9, 0), source=RotationBlockSource.AUTO, state=RotationBlockState.UNCONFIRMED
            ),
            make_block(
                rot.id,
                slot.id,
                10,
                utc_at(9, 30),
                source=RotationBlockSource.MANUAL,
                state=RotationBlockState.UNCONFIRMED,
            ),
        ],
    )
    monkeypatch.setattr(
        user_updates_mod,
        "load_member_eligibility",
        AsyncMock(
            return_value={
                10: MemberEligibilityResult(
                    user_id=10,
                    timezone="UTC",
                    blocked_role_check_skipped=True,
                )
            }
        ),
    )
    loader_calls: list[tuple[list[int], ServerMembershipSnapshot | None]] = []

    async def _loader(**kwargs: Any) -> LoadedSchedulingCandidates:
        member_ids = [member.user_id for member in kwargs["members"]]
        loader_calls.append((member_ids, kwargs["membership"]))
        return LoadedSchedulingCandidates(
            candidates=(
                EngineCandidateSpec(
                    user_id=10,
                    joined_at=utc_at(0, 0),
                    sort_order=0,
                    available_blocks=frozenset({utc_at(9, 0)}),
                ),
            ),
            eligibility_by_user={10: MemberEligibilityResult(user_id=10, timezone="UTC")},
            ineligible_user_ids=frozenset(),
            window_start_utc=kwargs["window_start_utc"],
            availability_end_utc=kwargs["availability_end_utc"],
        )

    summary = await reconcile_user_update(
        user_id=10,
        server_id=100,
        now_utc=now,
        membership=None,
        uow_factory=uow_factory,
        candidate_loader=_loader,
        enable_classicrank_warmup=False,
    )
    # 08:00 (uncovered AUTO) is freed without refilling teammates; 09:00 (covered) and 09:30 (MANUAL) stay.
    assert summary.changed_rotation_ids == (rot.id,)
    assert summary.soft_reconciles[0].vacate_reason is RotationBlockVacateReason.AVAILABILITY_CHANGED
    assert [b.block_start_utc for b in summary.soft_reconciles[0].vacated_blocks] == [utc_at(8, 0)]
    assert sorted(state["blocks"]) == [(slot.id, utc_at(9, 0)), (slot.id, utc_at(9, 30))]
    assert loader_calls == [([10], None)]


async def test_reconcile_user_update_blocked_role_skip_incomplete_snapshot_trims_and_refills_teammates(
    monkeypatch: pytest.MonkeyPatch,
):
    now = utc_at(6, 10)  # auto_start = 06:30
    rot = make_rotation(
        server_id=100,
        status=RotationStatus.RUNNING,
        started_at=utc_at(4, 0),
        horizon_end_utc=utc_at(12, 0),
    )
    team = make_team(rot.id)
    slot = make_slot(rot.id, team.id)
    incomplete = ServerMembershipSnapshot(
        server_id=100,
        is_complete=False,
        member_role_ids_by_user={20: frozenset()},
    )
    monkeypatch.setattr(
        user_updates_mod,
        "load_member_eligibility",
        AsyncMock(
            return_value={
                10: MemberEligibilityResult(
                    user_id=10,
                    timezone="UTC",
                    blocked_role_check_skipped=True,
                )
            }
        ),
    )

    # Case 1: All future unconfirmed AUTO blocks are still covered -> no teammate preload or row lock.
    covered_factory, covered_state = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=(make_member(rot.id, 10), make_member(rot.id, 20)),
        blocks=[
            make_block(
                rot.id, slot.id, 10, utc_at(8, 0), source=RotationBlockSource.AUTO, state=RotationBlockState.UNCONFIRMED
            ),
        ],
    )
    covered_calls: list[tuple[list[int], ServerMembershipSnapshot | None]] = []

    async def _covered_loader(**kwargs: Any) -> LoadedSchedulingCandidates:
        member_ids = [member.user_id for member in kwargs["members"]]
        covered_calls.append((member_ids, kwargs["membership"]))
        return LoadedSchedulingCandidates(
            candidates=(
                EngineCandidateSpec(
                    user_id=10,
                    joined_at=utc_at(0, 0),
                    sort_order=0,
                    available_blocks=frozenset({utc_at(8, 0)}),
                ),
            ),
            eligibility_by_user={10: MemberEligibilityResult(user_id=10, timezone="UTC")},
            ineligible_user_ids=frozenset(),
            window_start_utc=kwargs["window_start_utc"],
            availability_end_utc=kwargs["availability_end_utc"],
        )

    covered_summary = await reconcile_user_update(
        user_id=10,
        server_id=100,
        now_utc=now,
        membership=incomplete,
        uow_factory=covered_factory,
        candidate_loader=_covered_loader,
        enable_classicrank_warmup=False,
    )
    assert not covered_summary.has_changes
    assert covered_state["lock_calls"] == 0
    assert covered_calls == [([10], None)]

    # Case 2: Uncovered block is vacated and refilled by verified teammate 20 (never back to user 10).
    trim_factory, trim_state = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=(make_member(rot.id, 10), make_member(rot.id, 20)),
        blocks=[
            make_block(
                rot.id, slot.id, 10, utc_at(8, 0), source=RotationBlockSource.AUTO, state=RotationBlockState.UNCONFIRMED
            ),
            make_block(
                rot.id, slot.id, 10, utc_at(9, 0), source=RotationBlockSource.AUTO, state=RotationBlockState.UNCONFIRMED
            ),
        ],
    )
    trim_calls: list[tuple[list[int], ServerMembershipSnapshot | None]] = []

    async def _trim_loader(**kwargs: Any) -> LoadedSchedulingCandidates:
        member_ids = [member.user_id for member in kwargs["members"]]
        trim_calls.append((member_ids, kwargs["membership"]))
        if member_ids == [10]:
            return LoadedSchedulingCandidates(
                candidates=(
                    EngineCandidateSpec(
                        user_id=10,
                        joined_at=utc_at(0, 0),
                        sort_order=0,
                        available_blocks=frozenset({utc_at(9, 0)}),
                    ),
                ),
                eligibility_by_user={10: MemberEligibilityResult(user_id=10, timezone="UTC")},
                ineligible_user_ids=frozenset(),
                window_start_utc=kwargs["window_start_utc"],
                availability_end_utc=kwargs["availability_end_utc"],
            )
        return LoadedSchedulingCandidates(
            candidates=(
                EngineCandidateSpec(
                    user_id=20,
                    joined_at=utc_at(0, 5),
                    sort_order=1,
                    available_blocks=frozenset({utc_at(8, 0)}),
                ),
            ),
            eligibility_by_user={20: MemberEligibilityResult(user_id=20, timezone="UTC")},
            ineligible_user_ids=frozenset(),
            window_start_utc=kwargs["window_start_utc"],
            availability_end_utc=kwargs["availability_end_utc"],
        )

    trim_summary = await reconcile_user_update(
        user_id=10,
        server_id=100,
        now_utc=now,
        membership=incomplete,
        uow_factory=trim_factory,
        candidate_loader=_trim_loader,
        enable_classicrank_warmup=False,
    )
    assert trim_summary.changed_rotation_ids == (rot.id,)
    assert trim_state["blocks"][(slot.id, utc_at(8, 0))].user_id == 20
    assert trim_state["blocks"][(slot.id, utc_at(9, 0))].user_id == 10
    assert trim_calls == [([10], None), ([20], incomplete)]
