"""Unit tests for `services.rotation_v2.eligibility`."""

from datetime import UTC, date, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from data.availability.constants import AvailabilityOverrideMode
from data.availability.types import (
    AvailabilityOverride,
    OverrideAvailabilityWindow,
    UserAvailabilityBatchEntry,
    UserAvailabilitySnapshot,
    WeeklyAvailabilityWindow,
)
from data.classicrank.models import ClassicRankCharacterRecord
from data.rotation_v2.constants import RotationOptOutReason
from data.rotation_v2.types import RotationMemberRecord, RotationOptOutRecord
from data.server_config.models import ServerConfig, ServerConfigRole
from data.timeout.models import UserTimeout
from data.user_characters.models import UserCharacter
from domain.server_config.constants import DEFAULT_EMBED_COLOR
from services.rotation_v2 import eligibility as eligibility_mod
from services.rotation_v2.eligibility import (
    LoadedSchedulingCandidates,
    RotationEligibilityFailure,
    ServerMembershipSnapshot,
    evaluate_member_eligibility_from_snapshots,
    load_member_eligibility,
    load_scheduling_candidates,
)
from services.rotation_v2.engine import EngineCandidateSpec
from services.rotation_v2.grid import iter_30m_blocks

BASE_DAY = datetime(2026, 12, 22, 0, 0, 0, tzinfo=UTC)


def _utc(hour: int, minute: int = 0) -> datetime:
    return BASE_DAY + timedelta(hours=hour, minutes=minute)


def _entry(
    *,
    user_id: int,
    timezone: str | None = "UTC",
    weekly_windows: tuple[WeeklyAvailabilityWindow, ...] = (
        WeeklyAvailabilityWindow(day_of_week=1, start_minute=0, end_minute=1440),
    ),
    overrides: tuple[AvailabilityOverride, ...] = (),
    is_paused: bool = False,
    updated_at: datetime | None = BASE_DAY,
) -> UserAvailabilityBatchEntry:
    return UserAvailabilityBatchEntry(
        user_id=user_id,
        timezone=timezone,
        availability=UserAvailabilitySnapshot(
            user_id=user_id,
            weekly_windows=weekly_windows,
            overrides=overrides,
            is_paused=is_paused,
            updated_at=updated_at,
        ),
    )


def _char(*, user_id: int, name: str) -> UserCharacter:
    return UserCharacter(
        id=user_id,
        user_id=user_id,
        name=name,
        normalized_name=name.lower(),
        created_at=BASE_DAY,
    )


def _cr_record(*, name: str, level: int) -> ClassicRankCharacterRecord:
    return ClassicRankCharacterRecord(
        world="windia",
        normalized_name=name.lower(),
        name=name,
        display_name=name,
        level=level,
        fame=0,
        fetched_at=BASE_DAY,
        created_at=BASE_DAY,
        updated_at=BASE_DAY,
    )


def test_evaluate_member_eligibility_covers_all_rules_and_overrides():
    now = _utc(6, 0)
    membership = ServerMembershipSnapshot(
        server_id=100,
        is_complete=True,
        member_role_ids_by_user={
            1: frozenset(),
            2: frozenset(),
            3: frozenset(),
            4: frozenset(),
            5: frozenset({999}),
            6: frozenset(),
            7: frozenset(),
        },
    )
    availability_entries = {
        1: _entry(user_id=1),
        2: _entry(user_id=2, timezone=None),
        3: _entry(user_id=3, is_paused=True),
        4: _entry(
            user_id=4,
            weekly_windows=(),
            overrides=(
                AvailabilityOverride(
                    override_date=date(2026, 12, 22),
                    override_mode=AvailabilityOverrideMode.REPLACE,
                    windows=(),
                ),
            ),
        ),
        5: _entry(user_id=5),
        6: _entry(user_id=6),
        7: _entry(
            user_id=7,
            weekly_windows=(),
            overrides=(
                AvailabilityOverride(
                    override_date=date(2026, 12, 21),
                    override_mode=AvailabilityOverrideMode.REPLACE,
                    # Overnight spillover ending at 10:00 on 2026-12-22 (1440 + 600 = 2040).
                    windows=(OverrideAvailabilityWindow(start_minute=1320, end_minute=2040),),
                ),
            ),
        ),
        8: _entry(user_id=8),
    }
    first_chars = {uid: _char(user_id=uid, name=f"Char{uid}") for uid in (1, 2, 3, 4, 5, 7, 8)}

    results = evaluate_member_eligibility_from_snapshots(
        server_id=100,
        user_ids=(1, 2, 3, 4, 5, 6, 7, 8),
        availability_entries_by_user=availability_entries,
        first_characters_by_user=first_chars,
        active_timeout_user_ids=(6,),
        blocked_role_ids=(999,),
        now_utc=now,
        membership=membership,
        character_levels_by_user={1: 120},
    )

    assert results[1].is_eligible is True
    assert results[1].primary_character_level == 120
    assert results[1].blocked_role_check_skipped is False
    assert results[2].failures == (RotationEligibilityFailure.MISSING_TIMEZONE,)
    assert results[2].has_soft_failure is True
    assert results[2].has_hard_restriction is False
    assert results[3].failures == (RotationEligibilityFailure.AVAILABILITY_PAUSED,)
    assert results[4].failures == (RotationEligibilityFailure.MISSING_AVAILABILITY,)
    assert results[5].failures == (RotationEligibilityFailure.BLOCKED_ROLE,)
    assert results[5].has_hard_restriction is True
    assert set(results[6].failures) == {
        RotationEligibilityFailure.MISSING_CHARACTER,
        RotationEligibilityFailure.TIMED_OUT,
    }
    assert results[7].is_eligible is True
    assert results[8].failures == (RotationEligibilityFailure.NOT_IN_SERVER,)

    # Missing membership snapshot with configured blocked roles must flag blocked_role_check_skipped.
    skipped_res = evaluate_member_eligibility_from_snapshots(
        server_id=100,
        user_ids=(1,),
        availability_entries_by_user=availability_entries,
        first_characters_by_user=first_chars,
        active_timeout_user_ids=(),
        blocked_role_ids=(999,),
        now_utc=now,
        membership=None,
    )
    assert skipped_res[1].is_eligible is True
    assert skipped_res[1].blocked_role_check_skipped is True

    # Missing membership snapshot without configured blocked roles does not flag a skipped check.
    no_roles_res = evaluate_member_eligibility_from_snapshots(
        server_id=100,
        user_ids=(1,),
        availability_entries_by_user=availability_entries,
        first_characters_by_user=first_chars,
        active_timeout_user_ids=(),
        blocked_role_ids=(),
        now_utc=now,
        membership=None,
    )
    assert no_roles_res[1].blocked_role_check_skipped is False

    # Incomplete membership snapshots never flag absent users as departed, and mark per-user
    # blocked_role_check_skipped when blocked roles are configured.
    partial_membership = ServerMembershipSnapshot(server_id=100, is_complete=False, member_role_ids_by_user={})
    partial_res = evaluate_member_eligibility_from_snapshots(
        server_id=100,
        user_ids=(8,),
        availability_entries_by_user=availability_entries,
        first_characters_by_user=first_chars,
        active_timeout_user_ids=(),
        blocked_role_ids=(),
        now_utc=now,
        membership=partial_membership,
    )
    assert partial_res[8].is_eligible is True
    assert partial_res[8].blocked_role_check_skipped is False

    partial_with_roles = ServerMembershipSnapshot(
        server_id=100,
        is_complete=False,
        member_role_ids_by_user={
            1: frozenset(),
            5: frozenset({999}),
        },
    )
    partial_roles_res = evaluate_member_eligibility_from_snapshots(
        server_id=100,
        user_ids=(1, 5, 8),
        availability_entries_by_user=availability_entries,
        first_characters_by_user=first_chars,
        active_timeout_user_ids=(),
        blocked_role_ids=(999,),
        now_utc=now,
        membership=partial_with_roles,
    )
    assert partial_roles_res[1].is_eligible is True
    assert partial_roles_res[1].blocked_role_check_skipped is False
    assert partial_roles_res[5].failures == (RotationEligibilityFailure.BLOCKED_ROLE,)
    assert partial_roles_res[5].blocked_role_check_skipped is False
    assert partial_roles_res[8].is_eligible is True
    assert partial_roles_res[8].blocked_role_check_skipped is True

    with pytest.raises(ValueError, match=r"membership\.server_id"):
        evaluate_member_eligibility_from_snapshots(
            server_id=200,
            user_ids=(1,),
            availability_entries_by_user=availability_entries,
            first_characters_by_user=first_chars,
            active_timeout_user_ids=(),
            blocked_role_ids=(),
            now_utc=now,
            membership=membership,
        )


async def test_load_member_eligibility_and_scheduling_candidates(monkeypatch: pytest.MonkeyPatch):
    rot_id = uuid4()
    members = (
        RotationMemberRecord(rotation_id=rot_id, user_id=1, joined_at=_utc(0, 0), sort_order=1),
        RotationMemberRecord(rotation_id=rot_id, user_id=2, joined_at=_utc(0, 5), sort_order=2),
        RotationMemberRecord(rotation_id=rot_id, user_id=3, joined_at=_utc(0, 10), sort_order=3),
    )
    opt_outs = (
        RotationOptOutRecord(
            rotation_id=rot_id,
            user_id=1,
            block_start_utc=_utc(7, 30),
            reason=RotationOptOutReason.COVER_REQUESTED,
            created_at=_utc(0, 0),
        ),
    )
    entries = [
        _entry(user_id=1, weekly_windows=(WeeklyAvailabilityWindow(day_of_week=1, start_minute=420, end_minute=540),)),
        _entry(user_id=2, timezone=None),
        _entry(user_id=3, weekly_windows=(WeeklyAvailabilityWindow(day_of_week=1, start_minute=420, end_minute=540),)),
    ]
    chars = {
        1: _char(user_id=1, name="Alpha"),
        2: _char(user_id=2, name="Beta"),
        3: _char(user_id=3, name="Gamma"),
    }
    config = ServerConfig(
        server_id=100,
        embed_color=DEFAULT_EMBED_COLOR,
        roles=[ServerConfigRole(server_id=100, role_id=777, role_type="blocked", sort_order=0)],
    )
    timeouts = [
        UserTimeout(server_id=100, user_id=3, moderator_id=9, created_at=BASE_DAY, expires_at=_utc(12, 0)),
    ]
    cr_mock = AsyncMock(return_value={"alpha": _cr_record(name="Alpha", level=145)})

    avail_mock = AsyncMock(return_value=entries)
    timeouts_mock = AsyncMock(return_value=timeouts)
    config_mock = AsyncMock(return_value=config)
    monkeypatch.setattr(eligibility_mod, "get_users_availability", avail_mock)
    monkeypatch.setattr(eligibility_mod, "get_first_user_characters", AsyncMock(return_value=chars))
    monkeypatch.setattr(eligibility_mod, "get_user_timeouts", timeouts_mock)
    monkeypatch.setattr(eligibility_mod, "get_server_config", config_mock)
    monkeypatch.setattr(eligibility_mod, "load_cached_classicrank_characters", cr_mock)

    elig = await load_member_eligibility(
        server_id=100,
        user_ids=(1, 2, 3),
        now_utc=_utc(6, 0),
        include_character_levels=True,
    )
    assert elig[1].is_eligible is True
    assert elig[1].primary_character_level == 145
    assert elig[2].failures == (RotationEligibilityFailure.MISSING_TIMEZONE,)
    assert elig[3].failures == (RotationEligibilityFailure.TIMED_OUT,)
    # Standalone eligibility checks keep override_end_date unbounded.
    assert avail_mock.await_args is not None
    assert avail_mock.await_args.kwargs["override_end_date"] is None

    avail_mock.reset_mock()
    cr_mock.reset_mock()
    real_project = eligibility_mod.project_user_availability_in_utc
    projected_calls: list[tuple[datetime, datetime]] = []

    def _spy_project(**kwargs: Any):
        projected_calls.append((kwargs["window_start_utc"], kwargs["window_end_utc"]))
        return real_project(**kwargs)

    monkeypatch.setattr(eligibility_mod, "project_user_availability_in_utc", _spy_project)
    loaded = await load_scheduling_candidates(
        server_id=100,
        members=members,
        opt_outs=opt_outs,
        window_start_utc=_utc(7, 0),
        availability_end_utc=_utc(10, 0),
        now_utc=_utc(6, 0),
        use_cache=False,
    )
    # Scheduling loads bound override_end_date to the projection horizon + buffer,
    # and skip any follow-up query when all members already have weekly windows.
    avail_mock.assert_awaited_once()
    assert avail_mock.await_args is not None
    assert avail_mock.await_args.kwargs["override_end_date"] == _utc(10, 0).date() + timedelta(days=2)
    assert loaded.ineligible_user_ids == frozenset({2, 3})
    assert loaded.window_start_utc == _utc(7, 0)
    assert loaded.availability_end_utc == _utc(10, 0)
    assert loaded.covers_window(window_start_utc=_utc(7, 0), availability_end_utc=_utc(10, 0)) is True
    assert loaded.covers_window(window_start_utc=_utc(6, 30), availability_end_utc=_utc(10, 0)) is False
    # Projection runs only for eligible member 1 and strictly over [window_start, availability_end).
    assert projected_calls == [(_utc(7, 0), _utc(10, 0))]
    assert timeouts_mock.await_args is not None
    assert timeouts_mock.await_args.kwargs["use_cache"] is False
    assert config_mock.await_args is not None
    assert config_mock.await_args.kwargs["use_cache"] is False
    assert len(loaded.candidates) == 1
    cand = loaded.candidates[0]
    assert cand.user_id == 1
    assert cand.character_level == 145
    assert cand.available_blocks == frozenset({_utc(7, 0), _utc(7, 30), _utc(8, 0), _utc(8, 30)})
    assert cand.opt_out_blocks == frozenset({_utc(7, 30)})
    # ClassicRank should only be queried for the single eligible member with available blocks.
    cr_mock.assert_awaited_once()
    assert cr_mock.await_args is not None
    assert tuple(cr_mock.await_args.kwargs["character_names"]) == ("Alpha",)


async def test_eligibility_edge_cases_and_future_window_override_anchor(monkeypatch: pytest.MonkeyPatch):
    rot_id = uuid4()
    # User 1 has timezone=None but an upcoming non-day-off override -> only MISSING_TIMEZONE, not MISSING_AVAILABILITY.
    # User 2 is paused with only a day-off override -> MISSING_AVAILABILITY rather than AVAILABILITY_PAUSED.
    entries_snapshot = {
        1: _entry(
            user_id=1,
            timezone=None,
            weekly_windows=(),
            overrides=(
                AvailabilityOverride(
                    override_date=date(2026, 12, 23),
                    override_mode=AvailabilityOverrideMode.REPLACE,
                    windows=(OverrideAvailabilityWindow(start_minute=60, end_minute=180),),
                ),
            ),
        ),
        2: _entry(
            user_id=2,
            is_paused=True,
            weekly_windows=(),
            overrides=(
                AvailabilityOverride(
                    override_date=date(2026, 12, 22),
                    override_mode=AvailabilityOverrideMode.REPLACE,
                    windows=(),
                ),
            ),
        ),
    }
    # User 3 has a synthetic empty ADD override -> treated as MISSING_AVAILABILITY.
    # User 4 has a malformed IANA timezone string -> treated as MISSING_TIMEZONE.
    entries_snapshot[3] = _entry(
        user_id=3,
        weekly_windows=(),
        overrides=(
            AvailabilityOverride(
                override_date=date(2026, 12, 22),
                override_mode=AvailabilityOverrideMode.ADD,
                windows=(),
            ),
        ),
    )
    entries_snapshot[4] = _entry(user_id=4, timezone="Invalid/Zone")
    chars = {
        1: _char(user_id=1, name="NoTz"),
        2: _char(user_id=2, name="PausedDayOff"),
        3: _char(user_id=3, name="EmptyAdd"),
        4: _char(user_id=4, name="BadTz"),
    }
    res = evaluate_member_eligibility_from_snapshots(
        server_id=100,
        user_ids=(1, 2, 3, 4),
        availability_entries_by_user=entries_snapshot,
        first_characters_by_user=chars,
        active_timeout_user_ids=(),
        blocked_role_ids=(),
        now_utc=_utc(6, 0),
    )
    assert res[1].failures == (RotationEligibilityFailure.MISSING_TIMEZONE,)
    assert res[2].failures == (RotationEligibilityFailure.MISSING_AVAILABILITY,)
    assert res[3].failures == (RotationEligibilityFailure.MISSING_AVAILABILITY,)
    assert res[4].failures == (RotationEligibilityFailure.MISSING_TIMEZONE,)

    # Future window_start_utc (>2 days after now_utc) must still anchor override loading at <= now_utc,
    # keeping a user with an active override today eligible while returning 0 blocks (and skipping ClassicRank).
    future_now = _utc(6, 0)
    today_override_entry = _entry(
        user_id=10,
        timezone="UTC",
        weekly_windows=(),
        overrides=(
            AvailabilityOverride(
                override_date=date(2026, 12, 22),
                override_mode=AvailabilityOverrideMode.REPLACE,
                windows=(OverrideAvailabilityWindow(start_minute=360, end_minute=480),),
            ),
        ),
    )
    avail_query_mock = AsyncMock(return_value=[today_override_entry])
    cr_mock = AsyncMock(return_value={})
    config = ServerConfig(server_id=100, embed_color=DEFAULT_EMBED_COLOR, roles=[])
    monkeypatch.setattr(eligibility_mod, "get_users_availability", avail_query_mock)
    monkeypatch.setattr(
        eligibility_mod, "get_first_user_characters", AsyncMock(return_value={10: _char(user_id=10, name="TodayOnly")})
    )
    monkeypatch.setattr(eligibility_mod, "get_user_timeouts", AsyncMock(return_value=[]))
    monkeypatch.setattr(eligibility_mod, "get_server_config", AsyncMock(return_value=config))
    monkeypatch.setattr(eligibility_mod, "load_cached_classicrank_characters", cr_mock)

    loaded = await load_scheduling_candidates(
        server_id=100,
        members=(RotationMemberRecord(rotation_id=rot_id, user_id=10, joined_at=_utc(0, 0), sort_order=1),),
        opt_outs=(),
        window_start_utc=future_now + timedelta(days=3),
        availability_end_utc=future_now + timedelta(days=4),
        now_utc=future_now,
    )
    assert avail_query_mock.await_args is not None
    assert avail_query_mock.await_args.kwargs["override_start_date"] <= future_now.date() - timedelta(days=1)
    assert loaded.ineligible_user_ids == frozenset()
    assert loaded.candidates == ()
    assert loaded.eligibility_by_user[10].is_eligible is True
    cr_mock.assert_not_awaited()

    # Empty-input early returns still validate now_utc via ensure_utc_datetime.
    bad_now: Any = "2026-12-22T06:00:00Z"
    with pytest.raises(TypeError, match="Expected datetime"):
        await load_member_eligibility(server_id=100, user_ids=(), now_utc=bad_now)
    with pytest.raises(TypeError, match="Expected datetime"):
        await load_scheduling_candidates(
            server_id=100,
            members=(),
            opt_outs=(),
            window_start_utc=_utc(7, 0),
            availability_end_utc=_utc(8, 0),
            now_utc=bad_now,
        )

    # Window ordering, snowflake validation, and LoadedSchedulingCandidates window invariants.
    with pytest.raises(ValueError, match="availability_end_utc must be after window_start_utc"):
        await load_scheduling_candidates(
            server_id=100,
            members=(),
            opt_outs=(),
            window_start_utc=_utc(8, 0),
            availability_end_utc=_utc(8, 0),
            now_utc=_utc(6, 0),
        )
    with pytest.raises(ValueError, match="member user_id"):
        ServerMembershipSnapshot(server_id=100, member_role_ids_by_user={True: frozenset()})
    with pytest.raises(ValueError, match="role_id"):
        ServerMembershipSnapshot(server_id=100, member_role_ids_by_user={1: frozenset({0})})
    with pytest.raises(ValueError, match="active_timeout_user_id"):
        evaluate_member_eligibility_from_snapshots(
            server_id=100,
            user_ids=(1,),
            availability_entries_by_user=entries_snapshot,
            first_characters_by_user=chars,
            active_timeout_user_ids=(True,),
            blocked_role_ids=(),
            now_utc=_utc(6, 0),
        )
    with pytest.raises(ValueError, match="both be provided or both be None"):
        LoadedSchedulingCandidates(
            candidates=(),
            eligibility_by_user={},
            ineligible_user_ids=frozenset(),
            window_start_utc=_utc(7, 0),
        )
    with pytest.raises(ValueError, match="availability_end_utc must be after window_start_utc"):
        LoadedSchedulingCandidates(
            candidates=(),
            eligibility_by_user={},
            ineligible_user_ids=frozenset(),
            window_start_utc=_utc(8, 0),
            availability_end_utc=_utc(7, 0),
        )

    # LoadedSchedulingCandidates freezes eligibility_by_user, coerces candidates and ineligible_user_ids,
    # and rejects duplicate candidate user_ids.
    mutable_elig = {1: eligibility_mod.MemberEligibilityResult(user_id=1)}
    cand_1 = EngineCandidateSpec(user_id=1, joined_at=_utc(0, 0), sort_order=1)
    frozen_loaded = LoadedSchedulingCandidates(
        candidates=[cand_1],  # type: ignore[arg-type]
        eligibility_by_user=mutable_elig,
        ineligible_user_ids=set({2}),  # type: ignore[arg-type]
    )
    mutable_elig[99] = eligibility_mod.MemberEligibilityResult(user_id=99)
    assert isinstance(frozen_loaded.candidates, tuple)
    assert frozen_loaded.candidates == (cand_1,)
    assert 99 not in frozen_loaded.eligibility_by_user
    assert isinstance(frozen_loaded.ineligible_user_ids, frozenset)
    with pytest.raises(TypeError):
        frozen_loaded.eligibility_by_user[3] = eligibility_mod.MemberEligibilityResult(user_id=3)  # type: ignore[index]
    with pytest.raises(ValueError, match="unique user_id"):
        LoadedSchedulingCandidates(
            candidates=(cand_1, cand_1),
            eligibility_by_user={},
            ineligible_user_ids=frozenset(),
        )

    # load_member_eligibility validates user_ids before firing any DB/cache queries.
    avail_query_mock.reset_mock()
    for bad_ids in ((0,), (True,)):
        with pytest.raises(ValueError, match="user_id"):
            await load_member_eligibility(server_id=100, user_ids=bad_ids, now_utc=_utc(6, 0))
    avail_query_mock.assert_not_awaited()


async def test_load_scheduling_candidates_bounds_overrides_and_falls_back_for_far_future(
    monkeypatch: pytest.MonkeyPatch,
):
    rot_id = uuid4()
    now = _utc(6, 0)
    window_start = _utc(7, 0)
    availability_end = _utc(24, 0) + timedelta(hours=18)
    expected_override_end = max(availability_end, now).date() + timedelta(days=2)
    far_future_date = now.date() + timedelta(days=20)
    members = (
        RotationMemberRecord(rotation_id=rot_id, user_id=1, joined_at=_utc(0, 0), sort_order=1),
        RotationMemberRecord(rotation_id=rot_id, user_id=2, joined_at=_utc(0, 5), sort_order=2),
        RotationMemberRecord(rotation_id=rot_id, user_id=3, joined_at=_utc(0, 10), sort_order=3),
        RotationMemberRecord(rotation_id=rot_id, user_id=4, joined_at=_utc(0, 15), sort_order=4),
        RotationMemberRecord(rotation_id=rot_id, user_id=5, joined_at=_utc(0, 20), sort_order=5),
    )
    bounded_entries = [
        _entry(user_id=1, weekly_windows=(WeeklyAvailabilityWindow(day_of_week=1, start_minute=420, end_minute=540),)),
        _entry(user_id=2, weekly_windows=(), overrides=(), is_paused=False),
        _entry(user_id=3, weekly_windows=(), overrides=(), is_paused=True),
        _entry(user_id=4, weekly_windows=(), overrides=(), is_paused=False),
        # User 5 has no availability profile row (updated_at=None), so overrides cannot exist.
        _entry(user_id=5, weekly_windows=(), overrides=(), is_paused=False, updated_at=None),
    ]
    far_override = AvailabilityOverride(
        override_date=far_future_date,
        override_mode=AvailabilityOverrideMode.REPLACE,
        windows=(OverrideAvailabilityWindow(start_minute=360, end_minute=480),),
    )
    future_entries = [
        _entry(user_id=2, weekly_windows=(), overrides=(far_override,), is_paused=False),
        _entry(user_id=3, weekly_windows=(), overrides=(far_override,), is_paused=True),
        _entry(user_id=4, weekly_windows=(), overrides=(), is_paused=False),
    ]
    chars = {uid: _char(user_id=uid, name=f"Char{uid}") for uid in (1, 2, 3, 4, 5)}
    config = ServerConfig(server_id=100, embed_color=DEFAULT_EMBED_COLOR, roles=[])
    avail_mock = AsyncMock(side_effect=[bounded_entries, future_entries])
    cr_mock = AsyncMock(return_value={})
    monkeypatch.setattr(eligibility_mod, "get_users_availability", avail_mock)
    monkeypatch.setattr(eligibility_mod, "get_first_user_characters", AsyncMock(return_value=chars))
    monkeypatch.setattr(eligibility_mod, "get_user_timeouts", AsyncMock(return_value=[]))
    monkeypatch.setattr(eligibility_mod, "get_server_config", AsyncMock(return_value=config))
    monkeypatch.setattr(eligibility_mod, "load_cached_classicrank_characters", cr_mock)

    loaded = await load_scheduling_candidates(
        server_id=100,
        members=members,
        opt_outs=(),
        window_start_utc=window_start,
        availability_end_utc=availability_end,
        now_utc=now,
    )

    assert avail_mock.await_count == 2
    first_call = avail_mock.await_args_list[0].kwargs
    assert tuple(first_call["user_ids"]) == (1, 2, 3, 4, 5)
    assert first_call["override_end_date"] == expected_override_end
    assert first_call["include_paused"] is True

    second_call = avail_mock.await_args_list[1].kwargs
    # Profile-less member 5 is excluded from the follow-up override query.
    assert tuple(second_call["user_ids"]) == (2, 3, 4)
    assert second_call["override_start_date"] == expected_override_end + timedelta(days=1)
    assert second_call["override_end_date"] is None
    assert second_call["include_paused"] is True

    # User 2 stays eligible via its far-future override but has 0 blocks in the bounded window.
    assert loaded.eligibility_by_user[2].is_eligible is True
    assert loaded.eligibility_by_user[3].failures == (RotationEligibilityFailure.AVAILABILITY_PAUSED,)
    assert loaded.eligibility_by_user[4].failures == (RotationEligibilityFailure.MISSING_AVAILABILITY,)
    assert loaded.eligibility_by_user[5].failures == (RotationEligibilityFailure.MISSING_AVAILABILITY,)
    assert loaded.ineligible_user_ids == frozenset({3, 4, 5})
    assert [candidate.user_id for candidate in loaded.candidates] == [1]
    cr_mock.assert_awaited_once()
    assert cr_mock.await_args is not None
    assert tuple(cr_mock.await_args.kwargs["character_names"]) == ("Char1",)

    # When only profile-less members miss availability, the follow-up query is skipped entirely.
    avail_mock.reset_mock()
    avail_mock.side_effect = None
    avail_mock.return_value = [
        _entry(user_id=5, weekly_windows=(), overrides=(), is_paused=False, updated_at=None),
    ]
    profileless_loaded = await load_scheduling_candidates(
        server_id=100,
        members=(members[4],),
        opt_outs=(),
        window_start_utc=window_start,
        availability_end_utc=availability_end,
        now_utc=now,
    )
    avail_mock.assert_awaited_once()
    assert profileless_loaded.eligibility_by_user[5].failures == (RotationEligibilityFailure.MISSING_AVAILABILITY,)


async def test_load_scheduling_candidates_dst_spring_forward_and_fall_back(
    monkeypatch: pytest.MonkeyPatch,
):
    rot_id = uuid4()
    config = ServerConfig(server_id=100, embed_color=DEFAULT_EMBED_COLOR, roles=[])
    monkeypatch.setattr(
        eligibility_mod, "get_first_user_characters", AsyncMock(return_value={1: _char(user_id=1, name="Dst")})
    )
    monkeypatch.setattr(eligibility_mod, "get_user_timeouts", AsyncMock(return_value=[]))
    monkeypatch.setattr(eligibility_mod, "get_server_config", AsyncMock(return_value=config))
    monkeypatch.setattr(eligibility_mod, "load_cached_classicrank_characters", AsyncMock(return_value={}))

    # Spring forward: Sunday 2026-03-08 in America/New_York skips 02:00-03:00 local time.
    # Sunday 01:00-04:00 (60..240m) covers [06:00 UTC, 08:00 UTC) -> 4 full 30-minute blocks.
    spring_start = datetime(2026, 3, 8, 5, 0, tzinfo=UTC)
    spring_end = datetime(2026, 3, 8, 10, 0, tzinfo=UTC)
    monkeypatch.setattr(
        eligibility_mod,
        "get_users_availability",
        AsyncMock(
            return_value=[
                _entry(
                    user_id=1,
                    timezone="America/New_York",
                    weekly_windows=(WeeklyAvailabilityWindow(day_of_week=6, start_minute=60, end_minute=240),),
                )
            ]
        ),
    )
    spring_loaded = await load_scheduling_candidates(
        server_id=100,
        members=(RotationMemberRecord(rotation_id=rot_id, user_id=1, joined_at=spring_start, sort_order=1),),
        opt_outs=(),
        window_start_utc=spring_start,
        availability_end_utc=spring_end,
        now_utc=spring_start,
    )
    assert len(spring_loaded.candidates) == 1
    assert spring_loaded.candidates[0].available_blocks == frozenset(
        iter_30m_blocks(
            start_utc=datetime(2026, 3, 8, 6, 0, tzinfo=UTC), end_utc=datetime(2026, 3, 8, 8, 0, tzinfo=UTC)
        )
    )

    # Fall back: Sunday 2026-11-01 in America/New_York repeats 01:00-02:00 local time.
    # Sunday 01:00-03:00 (60..180m) covers [05:00 UTC, 08:00 UTC) -> 6 full 30-minute blocks.
    fall_start = datetime(2026, 11, 1, 4, 0, tzinfo=UTC)
    fall_end = datetime(2026, 11, 1, 10, 0, tzinfo=UTC)
    monkeypatch.setattr(
        eligibility_mod,
        "get_users_availability",
        AsyncMock(
            return_value=[
                _entry(
                    user_id=1,
                    timezone="America/New_York",
                    weekly_windows=(WeeklyAvailabilityWindow(day_of_week=6, start_minute=60, end_minute=180),),
                )
            ]
        ),
    )
    fall_loaded = await load_scheduling_candidates(
        server_id=100,
        members=(RotationMemberRecord(rotation_id=rot_id, user_id=1, joined_at=fall_start, sort_order=1),),
        opt_outs=(),
        window_start_utc=fall_start,
        availability_end_utc=fall_end,
        now_utc=fall_start,
    )
    assert len(fall_loaded.candidates) == 1
    assert fall_loaded.candidates[0].available_blocks == frozenset(
        iter_30m_blocks(
            start_utc=datetime(2026, 11, 1, 5, 0, tzinfo=UTC), end_utc=datetime(2026, 11, 1, 8, 0, tzinfo=UTC)
        )
    )


async def test_load_scheduling_candidates_skips_unverified_absent_members_on_incomplete_snapshot(
    monkeypatch: pytest.MonkeyPatch,
):
    rot_id = uuid4()
    now = _utc(6, 0)
    members = (
        RotationMemberRecord(rotation_id=rot_id, user_id=1, joined_at=_utc(0, 0), sort_order=1),
        RotationMemberRecord(rotation_id=rot_id, user_id=2, joined_at=_utc(0, 5), sort_order=2),
    )
    weekly = (WeeklyAvailabilityWindow(day_of_week=1, start_minute=420, end_minute=540),)
    entries = [_entry(user_id=1, weekly_windows=weekly), _entry(user_id=2, weekly_windows=weekly)]
    chars = {1: _char(user_id=1, name="PresentClean"), 2: _char(user_id=2, name="AbsentUnverified")}
    config = ServerConfig(
        server_id=100,
        embed_color=DEFAULT_EMBED_COLOR,
        roles=[ServerConfigRole(server_id=100, role_id=999, role_type="blocked", sort_order=0)],
    )
    monkeypatch.setattr(eligibility_mod, "get_users_availability", AsyncMock(return_value=entries))
    monkeypatch.setattr(eligibility_mod, "get_first_user_characters", AsyncMock(return_value=chars))
    monkeypatch.setattr(eligibility_mod, "get_user_timeouts", AsyncMock(return_value=[]))
    monkeypatch.setattr(eligibility_mod, "get_server_config", AsyncMock(return_value=config))
    monkeypatch.setattr(eligibility_mod, "load_cached_classicrank_characters", AsyncMock(return_value={}))

    incomplete_membership = ServerMembershipSnapshot(
        server_id=100,
        is_complete=False,
        member_role_ids_by_user={1: frozenset()},
    )
    loaded = await load_scheduling_candidates(
        server_id=100,
        members=members,
        opt_outs=(),
        window_start_utc=_utc(7, 0),
        availability_end_utc=_utc(10, 0),
        now_utc=now,
        membership=incomplete_membership,
    )
    assert loaded.eligibility_by_user[1].blocked_role_check_skipped is False
    assert loaded.eligibility_by_user[2].blocked_role_check_skipped is True
    assert [candidate.user_id for candidate in loaded.candidates] == [1]
