import asyncio
import logging
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import discord
import pytest

from data.availability.types import WeeklyAvailabilityWindow
from data.classicrank.constants import CLASSICRANK_DEFAULT_WORLD
from data.classicrank.models import ClassicRankCharacterRecord
from data.party.constants import PartyKind
from data.rotation.cache import CachedChannelBinding
from data.rotation.constants import (
    RotationCheckinStatus,
    RotationShiftSource,
    RotationStatus,
)
from data.rotation.models import RotationShift, RotationSlot
from data.rotation.types import (
    GuildRotationMemberEntry,
    RemoveRotationMemberResult,
    RotationSchedulingSnapshot,
    RunningRotationRef,
    SyncRotationShiftsResult,
    UserRotationRef,
    VacatedRotationShift,
    VacateRotationShiftsForUsersResult,
)
from data.user_characters.models import UserCharacter
from data.user_settings.models import UserSettings
from services.availability import projection as availability_projection
from services.classicrank import warmup as classicrank_warmup
from services.classicrank.constants import CLASSICRANK_SNAPSHOT_TTL_SECONDS
from services.classicrank.errors import ClassicRankError
from services.context import GuildContext
from services.rotation import hooks as rotation_hooks
from services.rotation import scheduling as rotation_scheduling
from services.rotation.hooks import (
    RotationRecomputeWorker,
    reconcile_departed_guild_members,
    reconcile_offline_departures_for_bot,
    reconcile_server_config_update,
    reconcile_user_update_across_rotations,
)
from services.rotation.types import (
    OfflineDepartureReconcileSummary,
    RecomputeRotationScheduleResult,
    RotationHookReconcileSummary,
    VacatedGapEvent,
)
from services.rotation_hooks import (
    clear_rotation_hook_listeners,
    notify_rotation_server_config_updated,
    notify_rotation_user_updated,
    register_rotation_hook_listeners,
)
from tests.factories import (
    make_party_member,
    make_rotation,
    make_rotation_team,
    make_server_config,
    make_timeout,
)
from tests.services.rotation.helpers import (
    CHANNEL_ID_1,
    GUILD_ID,
    LEADER_ID,
    OTHER_GUILD_ID,
    USER_2_ID,
    USER_3_ID,
    InMemoryRotationDataStore,
    make_member,
    seed_eligible_user,
)
from utils.lock import KeyedAsyncLock

NOW = datetime(2026, 12, 15, 12, 5, 0, tzinfo=UTC)
ALL_DAY_UTC = tuple(WeeklyAvailabilityWindow(day_of_week=day, start_minute=0, end_minute=1440) for day in range(7))
BLOCKED_ROLE_ID = 888000000000000001


def _make_bot(*, guilds: dict[int, MagicMock] | None = None) -> MagicMock:
    bot = MagicMock(spec=discord.Client)
    guild_map = guilds or {}
    bot.get_guild = MagicMock(side_effect=lambda gid: guild_map.get(gid))
    bot.guilds = list(guild_map.values())
    return bot


def _make_guild(
    *,
    guild_id: int,
    members: dict[int, MagicMock] | None = None,
    chunked: bool = True,
) -> MagicMock:
    guild = MagicMock(spec=discord.Guild)
    guild.id = guild_id
    guild.chunked = chunked
    member_map = members or {}
    guild.get_member = MagicMock(side_effect=lambda uid: member_map.get(uid))
    return guild


def _make_character(*, user_id: int = USER_2_ID, name: str = "HeroOne") -> UserCharacter:
    return UserCharacter(
        id=uuid4(),
        user_id=user_id,
        name=name,
        normalized_name=name.lower(),
        created_at=NOW - timedelta(days=2),
    )


def _make_cr_record(*, name: str = "HeroOne", level: int = 120, fetched_at: datetime) -> ClassicRankCharacterRecord:
    return ClassicRankCharacterRecord(
        world=CLASSICRANK_DEFAULT_WORLD,
        normalized_name=name.lower(),
        name=name,
        display_name=name,
        level=level,
        job="Hero",
        fame=0,
        overall_rank=10,
        fetched_at=fetched_at,
    )


def _make_vacated_shift(
    *,
    slot_id: UUID | None = None,
    user_id: int = USER_2_ID,
    orig_start: datetime,
    orig_end: datetime,
    vac_start: datetime,
    was_active: bool,
    checkin_message_id: int | None = None,
) -> VacatedRotationShift:
    return VacatedRotationShift(
        shift_id=uuid4(),
        slot_id=slot_id or uuid4(),
        user_id=user_id,
        original_start_utc=orig_start,
        original_end_utc=orig_end,
        vacated_start_utc=vac_start,
        vacated_end_utc=orig_end,
        was_active=was_active,
        checkin_status=RotationCheckinStatus.NOT_REQUIRED if was_active else RotationCheckinStatus.PENDING,
        checkin_message_id=checkin_message_id,
    )


def _make_recompute_result(
    *,
    rotation_id: UUID | None = None,
    server_id: int = GUILD_ID,
    deleted_count: int = 0,
    updated_count: int = 0,
    inserted_count: int = 1,
    horizon_extended: bool = False,
) -> RecomputeRotationScheduleResult:
    return RecomputeRotationScheduleResult(
        rotation=make_rotation(
            id=rotation_id or uuid4(),
            server_id=server_id,
            channel_id=CHANNEL_ID_1,
            status=RotationStatus.RUNNING,
        ),
        horizon_end_utc=NOW + timedelta(hours=24),
        deleted_count=deleted_count,
        updated_count=updated_count,
        inserted_count=inserted_count,
        horizon_extended=horizon_extended,
    )


def test_hook_dtos_and_defaults() -> None:
    rot_id = uuid4()
    slot_id = uuid4()
    gap = VacatedGapEvent(
        server_id=GUILD_ID,
        rotation_id=rot_id,
        slot_id=slot_id,
        user_id=USER_2_ID,
        vacated_start_utc=NOW,
        vacated_end_utc=NOW + timedelta(hours=2),
        was_active=True,
        reason="restricted",
        checkin_message_id=12345,
    )
    assert gap.reason == "restricted"
    assert gap.checkin_message_id == 12345

    reconcile_summary = RotationHookReconcileSummary()
    assert reconcile_summary.recomputed_rotation_ids == ()
    assert reconcile_summary.vacated_gaps == ()

    offline_summary = OfflineDepartureReconcileSummary()
    assert offline_summary.guilds_checked == 0
    assert offline_summary.departed_users_cleaned == 0
    assert offline_summary.rotations_updated == 0
    assert offline_summary.vacated_gaps == ()


async def test_reconcile_user_update_fast_exits_when_not_on_any_rotation(monkeypatch: pytest.MonkeyPatch) -> None:
    bot = _make_bot()
    locks = KeyedAsyncLock[int]()
    acquire_spy = MagicMock(wraps=locks.acquire)
    monkeypatch.setattr(locks, "acquire", acquire_spy)

    get_user_rotations_mock = AsyncMock(return_value=[])
    get_chars_mock = AsyncMock()
    get_settings_mock = AsyncMock()
    monkeypatch.setattr(rotation_hooks, "get_user_rotations", get_user_rotations_mock)
    monkeypatch.setattr(rotation_hooks, "get_first_user_characters", get_chars_mock)
    monkeypatch.setattr(rotation_hooks, "get_user_settings", get_settings_mock)

    summary = await reconcile_user_update_across_rotations(
        bot=bot,
        user_id=USER_2_ID,
        curr_time=NOW,
        locks=locks,
    )

    assert summary == RotationHookReconcileSummary()
    get_user_rotations_mock.assert_awaited_once_with(user_id=USER_2_ID, curr_time=NOW, server_id=None)
    get_chars_mock.assert_not_awaited()
    get_settings_mock.assert_not_awaited()
    acquire_spy.assert_not_called()


@pytest.mark.parametrize(
    ("snapshot_age_seconds", "should_lookup"),
    [
        (None, True),
        (CLASSICRANK_SNAPSHOT_TTL_SECONDS, True),
        (CLASSICRANK_SNAPSHOT_TTL_SECONDS - 1, False),
    ],
)
async def test_reconcile_user_update_classicrank_warmup_runs_outside_lock(
    monkeypatch: pytest.MonkeyPatch,
    snapshot_age_seconds: int | None,
    should_lookup: bool,
) -> None:
    rot_id = uuid4()
    guild = _make_guild(guild_id=GUILD_ID, members={USER_2_ID: make_member(user_id=USER_2_ID, guild_id=GUILD_ID)})
    bot = _make_bot(guilds={GUILD_ID: guild})
    locks = KeyedAsyncLock[int]()
    lock_events: list[str] = []
    acquire_spy = MagicMock(wraps=locks.acquire)
    monkeypatch.setattr(locks, "acquire", acquire_spy)

    char = _make_character(user_id=USER_2_ID, name="HeroOne")
    cached_map = (
        {}
        if snapshot_age_seconds is None
        else {
            "heroone": _make_cr_record(
                name="HeroOne",
                fetched_at=NOW - timedelta(seconds=snapshot_age_seconds),
            )
        }
    )

    async def _lookup_cr(*, names, world, curr_time):
        assert acquire_spy.call_count == 0  # Warmup must run before any per-server lock is acquired.
        lock_events.append(f"lookup:{tuple(names)}")
        return MagicMock()

    async def _recompute_locked(*, ctx, rotation_id, now_utc, eligibility=None):
        assert eligibility is expected_eligibility
        lock_events.append(f"recompute:{rotation_id}")
        return _make_recompute_result(rotation_id=rotation_id)

    expected_eligibility = rotation_scheduling.ServerEligibilityState(
        guild=guild,
        is_guild_chunked=True,
        active_timeouts={},
        blocked_role_ids=frozenset(),
    )
    monkeypatch.setattr(
        rotation_hooks,
        "get_user_rotations",
        AsyncMock(
            return_value=[
                UserRotationRef(
                    server_id=GUILD_ID,
                    rotation_id=rot_id,
                    status=RotationStatus.RUNNING,
                    started_at=NOW - timedelta(hours=1),
                    is_roster_member=True,
                    has_active_or_future_shift=False,
                )
            ]
        ),
    )
    monkeypatch.setattr(rotation_hooks, "get_first_user_characters", AsyncMock(return_value={USER_2_ID: char}))
    monkeypatch.setattr(rotation_hooks, "load_cached_classicrank_characters", AsyncMock(return_value=cached_map))
    lookup_mock = AsyncMock(side_effect=_lookup_cr)
    monkeypatch.setattr(classicrank_warmup, "lookup_classicrank_characters", lookup_mock)
    monkeypatch.setattr(
        rotation_hooks,
        "get_user_settings",
        AsyncMock(return_value=UserSettings(user_id=USER_2_ID, timezone="UTC")),
    )
    monkeypatch.setattr(
        rotation_hooks,
        "load_server_eligibility_state",
        AsyncMock(return_value=expected_eligibility),
    )
    monkeypatch.setattr(rotation_hooks, "recompute_running_rotation_locked", AsyncMock(side_effect=_recompute_locked))

    summary = await reconcile_user_update_across_rotations(
        bot=bot,
        user_id=USER_2_ID,
        curr_time=NOW,
        locks=locks,
    )

    assert summary.recomputed_rotation_ids == (rot_id,)
    assert summary.changed_rotation_ids == (rot_id,)
    if should_lookup:
        lookup_mock.assert_awaited_once()
        assert lookup_mock.await_args.kwargs["names"] == ("HeroOne",)
        assert lookup_mock.await_args.kwargs["curr_time"] == NOW
        assert lock_events == ["lookup:('HeroOne',)", f"recompute:{rot_id}"]
    else:
        lookup_mock.assert_not_awaited()
        assert lock_events == [f"recompute:{rot_id}"]


@pytest.mark.parametrize(
    "raised_exc",
    [
        ClassicRankError.upstream_unavailable(status_code=503),
        RuntimeError("unexpected boom"),
    ],
)
async def test_reconcile_user_update_suppresses_classicrank_warmup_errors(
    monkeypatch: pytest.MonkeyPatch,
    raised_exc: Exception,
) -> None:
    rot_id = uuid4()
    guild = _make_guild(guild_id=GUILD_ID, members={USER_2_ID: make_member(user_id=USER_2_ID, guild_id=GUILD_ID)})
    bot = _make_bot(guilds={GUILD_ID: guild})
    char = _make_character(user_id=USER_2_ID, name="HeroOne")

    monkeypatch.setattr(
        rotation_hooks,
        "get_user_rotations",
        AsyncMock(
            return_value=[
                UserRotationRef(
                    server_id=GUILD_ID,
                    rotation_id=rot_id,
                    status=RotationStatus.RUNNING,
                    started_at=NOW - timedelta(hours=1),
                    is_roster_member=True,
                    has_active_or_future_shift=False,
                )
            ]
        ),
    )
    monkeypatch.setattr(rotation_hooks, "get_first_user_characters", AsyncMock(return_value={USER_2_ID: char}))
    monkeypatch.setattr(rotation_hooks, "load_cached_classicrank_characters", AsyncMock(return_value={}))
    monkeypatch.setattr(classicrank_warmup, "lookup_classicrank_characters", AsyncMock(side_effect=raised_exc))
    monkeypatch.setattr(
        rotation_hooks,
        "get_user_settings",
        AsyncMock(return_value=UserSettings(user_id=USER_2_ID, timezone="UTC")),
    )
    monkeypatch.setattr(
        rotation_hooks,
        "load_server_eligibility_state",
        AsyncMock(
            return_value=rotation_scheduling.ServerEligibilityState(
                guild=guild,
                is_guild_chunked=True,
                active_timeouts={},
                blocked_role_ids=frozenset(),
            )
        ),
    )
    recompute_mock = AsyncMock(return_value=_make_recompute_result(rotation_id=rot_id))
    monkeypatch.setattr(rotation_hooks, "recompute_running_rotation_locked", recompute_mock)

    summary = await reconcile_user_update_across_rotations(bot=bot, user_id=USER_2_ID, curr_time=NOW)
    assert summary.recomputed_rotation_ids == (rot_id,)
    recompute_mock.assert_awaited_once()


async def test_reconcile_user_update_warms_stopped_roster_member_without_recomputing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot = _make_bot()
    char = _make_character(user_id=USER_2_ID, name="HeroOne")

    monkeypatch.setattr(
        rotation_hooks,
        "get_user_rotations",
        AsyncMock(
            return_value=[
                UserRotationRef(
                    server_id=GUILD_ID,
                    rotation_id=uuid4(),
                    status=RotationStatus.STOPPED,
                    started_at=None,
                    is_roster_member=True,
                    has_active_or_future_shift=False,
                )
            ]
        ),
    )
    monkeypatch.setattr(rotation_hooks, "get_first_user_characters", AsyncMock(return_value={USER_2_ID: char}))
    monkeypatch.setattr(rotation_hooks, "load_cached_classicrank_characters", AsyncMock(return_value={}))
    lookup_mock = AsyncMock(return_value=MagicMock())
    monkeypatch.setattr(classicrank_warmup, "lookup_classicrank_characters", lookup_mock)
    recompute_mock = AsyncMock()
    monkeypatch.setattr(rotation_hooks, "recompute_running_rotation_locked", recompute_mock)

    summary = await reconcile_user_update_across_rotations(bot=bot, user_id=USER_2_ID, curr_time=NOW)
    assert summary == RotationHookReconcileSummary()
    lookup_mock.assert_awaited_once()
    assert lookup_mock.await_args.kwargs["names"] == ("HeroOne",)
    recompute_mock.assert_not_awaited()


async def test_reconcile_user_update_orders_rotations_deterministically(monkeypatch: pytest.MonkeyPatch) -> None:
    rot_earlier = UUID("00000000-0000-0000-0000-000000000002")
    rot_later_a = UUID("00000000-0000-0000-0000-000000000001")
    rot_later_b = UUID("00000000-0000-0000-0000-000000000003")
    rot_other_server = UUID("00000000-0000-0000-0000-000000000004")

    guild_1 = _make_guild(guild_id=GUILD_ID, members={USER_2_ID: make_member(user_id=USER_2_ID, guild_id=GUILD_ID)})
    guild_2 = _make_guild(
        guild_id=OTHER_GUILD_ID,
        members={USER_2_ID: make_member(user_id=USER_2_ID, guild_id=OTHER_GUILD_ID)},
    )
    bot = _make_bot(guilds={GUILD_ID: guild_1, OTHER_GUILD_ID: guild_2})

    t_early = NOW - timedelta(hours=4)
    t_late = NOW - timedelta(hours=2)
    # Intentionally provide out-of-order refs to verify deterministic sorting.
    monkeypatch.setattr(
        rotation_hooks,
        "get_user_rotations",
        AsyncMock(
            return_value=[
                UserRotationRef(
                    server_id=GUILD_ID,
                    rotation_id=rot_later_b,
                    status=RotationStatus.RUNNING,
                    started_at=t_late,
                    is_roster_member=False,
                    has_active_or_future_shift=True,
                ),
                UserRotationRef(
                    server_id=GUILD_ID,
                    rotation_id=rot_earlier,
                    status=RotationStatus.RUNNING,
                    started_at=t_early,
                    is_roster_member=False,
                    has_active_or_future_shift=True,
                ),
                UserRotationRef(
                    server_id=GUILD_ID,
                    rotation_id=rot_later_a,
                    status=RotationStatus.RUNNING,
                    started_at=t_late,
                    is_roster_member=False,
                    has_active_or_future_shift=True,
                ),
                UserRotationRef(
                    server_id=OTHER_GUILD_ID,
                    rotation_id=rot_other_server,
                    status=RotationStatus.RUNNING,
                    started_at=t_early,
                    is_roster_member=False,
                    has_active_or_future_shift=True,
                ),
            ]
        ),
    )
    lookup_mock = AsyncMock()
    monkeypatch.setattr(classicrank_warmup, "lookup_classicrank_characters", lookup_mock)
    monkeypatch.setattr(
        rotation_hooks,
        "get_first_user_characters",
        AsyncMock(return_value={USER_2_ID: _make_character(user_id=USER_2_ID)}),
    )
    monkeypatch.setattr(
        rotation_hooks,
        "get_user_settings",
        AsyncMock(return_value=UserSettings(user_id=USER_2_ID, timezone="UTC")),
    )
    monkeypatch.setattr(
        rotation_hooks,
        "load_server_eligibility_state",
        AsyncMock(
            side_effect=lambda *, ctx, now_utc: rotation_scheduling.ServerEligibilityState(
                guild=ctx.guild,
                is_guild_chunked=True,
                active_timeouts={},
                blocked_role_ids=frozenset(),
            )
        ),
    )
    recomputed_order: list[UUID] = []

    async def _recompute(*, ctx, rotation_id, now_utc, eligibility=None):
        recomputed_order.append(rotation_id)
        return _make_recompute_result(rotation_id=rotation_id, server_id=ctx.guild_id)

    monkeypatch.setattr(rotation_hooks, "recompute_running_rotation_locked", AsyncMock(side_effect=_recompute))

    schedule_changed_calls: list[tuple[UUID, ...]] = []
    summary = await reconcile_user_update_across_rotations(
        bot=bot,
        user_id=USER_2_ID,
        curr_time=NOW,
        on_schedule_changed=schedule_changed_calls.append,
    )

    # Non-member shift holder skips ClassicRank warmup.
    lookup_mock.assert_not_awaited()
    assert recomputed_order == [rot_earlier, rot_later_a, rot_later_b, rot_other_server]
    assert summary.recomputed_rotation_ids == (rot_earlier, rot_later_a, rot_later_b, rot_other_server)
    assert schedule_changed_calls == [(rot_earlier, rot_later_a, rot_later_b, rot_other_server)]


@pytest.mark.parametrize(
    ("scenario", "expected_reason"),
    [
        ("timeout", "restricted"),
        ("blocked_role", "restricted"),
        ("cleared_timezone", "ineligible"),
        ("no_characters", "ineligible"),
        ("departed", "departed"),
    ],
)
async def test_reconcile_user_update_vacates_and_records_immediate_gaps(
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
    expected_reason: str,
) -> None:
    rot_id = uuid4()
    slot_active = uuid4()
    slot_imminent = uuid4()
    slot_later = uuid4()

    role_ids = (BLOCKED_ROLE_ID,) if scenario == "blocked_role" else ()
    members = {} if scenario == "departed" else {USER_2_ID: make_member(user_id=USER_2_ID, role_ids=role_ids)}
    guild = _make_guild(guild_id=GUILD_ID, members=members, chunked=True)
    bot = _make_bot(guilds={GUILD_ID: guild})

    active_vacated = _make_vacated_shift(
        slot_id=slot_active,
        orig_start=NOW - timedelta(minutes=30),
        orig_end=NOW + timedelta(hours=1),
        vac_start=NOW,
        was_active=True,
    )
    imminent_vacated = _make_vacated_shift(
        slot_id=slot_imminent,
        orig_start=NOW + timedelta(minutes=15),
        orig_end=NOW + timedelta(hours=2),
        vac_start=NOW + timedelta(minutes=15),
        was_active=False,
        checkin_message_id=987654321,
    )
    # Beyond 15m lead: vacated from DB, but not emitted as an immediate VacatedGapEvent.
    later_vacated = _make_vacated_shift(
        slot_id=slot_later,
        orig_start=NOW + timedelta(minutes=25),
        orig_end=NOW + timedelta(hours=3),
        vac_start=NOW + timedelta(minutes=25),
        was_active=False,
    )

    monkeypatch.setattr(
        rotation_hooks,
        "get_user_rotations",
        AsyncMock(
            return_value=[
                UserRotationRef(
                    server_id=GUILD_ID,
                    rotation_id=rot_id,
                    status=RotationStatus.RUNNING,
                    started_at=NOW - timedelta(hours=2),
                    is_roster_member=True,
                    has_active_or_future_shift=True,
                )
            ]
        ),
    )
    chars = {} if scenario == "no_characters" else {USER_2_ID: _make_character(user_id=USER_2_ID)}
    monkeypatch.setattr(rotation_hooks, "get_first_user_characters", AsyncMock(return_value=chars))
    monkeypatch.setattr(
        rotation_hooks,
        "load_cached_classicrank_characters",
        AsyncMock(return_value={"heroone": _make_cr_record(fetched_at=NOW)}),
    )
    tz = None if scenario == "cleared_timezone" else "UTC"
    monkeypatch.setattr(
        rotation_hooks,
        "get_user_settings",
        AsyncMock(return_value=UserSettings(user_id=USER_2_ID, timezone=tz)),
    )
    timeouts = {USER_2_ID: make_timeout(expires_at=NOW + timedelta(hours=1))} if scenario == "timeout" else {}
    blocked = frozenset({BLOCKED_ROLE_ID}) if scenario == "blocked_role" else frozenset()
    monkeypatch.setattr(
        rotation_hooks,
        "load_server_eligibility_state",
        AsyncMock(
            return_value=rotation_scheduling.ServerEligibilityState(
                guild=guild,
                is_guild_chunked=True,
                active_timeouts=timeouts,
                blocked_role_ids=blocked,
            )
        ),
    )
    vacate_mock = AsyncMock(
        return_value=VacateRotationShiftsForUsersResult(
            rotation=make_rotation(id=rot_id, server_id=GUILD_ID, channel_id=CHANNEL_ID_1),
            vacated_shifts=(active_vacated, imminent_vacated, later_vacated),
        )
    )
    monkeypatch.setattr(rotation_hooks, "vacate_rotation_shifts_for_users", vacate_mock)
    monkeypatch.setattr(
        rotation_hooks,
        "recompute_running_rotation_locked",
        AsyncMock(return_value=_make_recompute_result(rotation_id=rot_id)),
    )

    captured_gaps: list[tuple[VacatedGapEvent, ...]] = []
    summary = await reconcile_user_update_across_rotations(
        bot=bot,
        user_id=USER_2_ID,
        curr_time=NOW,
        on_vacated_gaps=captured_gaps.append,
    )

    vacate_mock.assert_awaited_once_with(
        rotation_id=rot_id,
        server_id=GUILD_ID,
        user_ids=(USER_2_ID,),
        curr_time=NOW,
    )
    assert len(summary.vacated_gaps) == 2
    assert [gap.slot_id for gap in summary.vacated_gaps] == [slot_active, slot_imminent]
    assert all(gap.reason == expected_reason for gap in summary.vacated_gaps)
    assert summary.vacated_gaps[0].was_active is True
    assert summary.vacated_gaps[1].checkin_message_id == 987654321
    assert captured_gaps == [summary.vacated_gaps]


async def test_reconcile_user_update_paused_availability_preserves_locked_shifts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Integration: pausing availability recomputes >= ceil_30m(now + 15m) without vacating locked shifts."""
    store = InMemoryRotationDataStore()
    store.server_configs[GUILD_ID] = make_server_config(server_id=GUILD_ID)
    seed_eligible_user(
        store=store,
        user_id=USER_2_ID,
        character_name="HeroPaused",
        curr_time=NOW,
        timezone="UTC",
        weekly_windows=ALL_DAY_UTC,
        is_paused=True,
    )
    seed_eligible_user(
        store=store,
        user_id=USER_3_ID,
        character_name="HeroThree",
        curr_time=NOW,
        timezone="UTC",
        weekly_windows=ALL_DAY_UTC,
        is_paused=False,
    )
    store.classicrank_by_key["heropaused"] = _make_cr_record(name="HeroPaused", level=150, fetched_at=NOW)
    store.classicrank_by_key["herothree"] = _make_cr_record(name="HeroThree", level=140, fetched_at=NOW)

    rot_id = uuid4()
    team = make_rotation_team(rotation_id=rot_id, name="Team 1", sort_order=1)
    slot_active = RotationSlot(id=uuid4(), rotation_id=rot_id, team_id=team.id, name="Top", sort_order=1)
    slot_manual = RotationSlot(id=uuid4(), rotation_id=rot_id, team_id=team.id, name="Mid", sort_order=2)
    slot_fill = RotationSlot(id=uuid4(), rotation_id=rot_id, team_id=team.id, name="Bot", sort_order=3)
    slot_pinged = RotationSlot(id=uuid4(), rotation_id=rot_id, team_id=team.id, name="Left", sort_order=4)
    slot_confirmed = RotationSlot(id=uuid4(), rotation_id=rot_id, team_id=team.id, name="Right", sort_order=5)
    slot_seeking = RotationSlot(id=uuid4(), rotation_id=rot_id, team_id=team.id, name="Boss", sort_order=6)
    team.slots = [slot_active, slot_manual, slot_fill, slot_pinged, slot_confirmed, slot_seeking]

    rot = make_rotation(
        id=rot_id,
        server_id=GUILD_ID,
        channel_id=CHANNEL_ID_1,
        status=RotationStatus.RUNNING,
        started_at=NOW - timedelta(hours=1),
        horizon_end_utc=NOW + timedelta(hours=2),
        teams=[team],
        members=[
            make_party_member(party_id=rot_id, user_id=USER_2_ID, joined_at=NOW - timedelta(days=1)),
            make_party_member(party_id=rot_id, user_id=USER_3_ID, joined_at=NOW - timedelta(days=1)),
        ],
    )

    locked_shifts = (
        RotationShift(
            id=uuid4(),
            rotation_id=rot_id,
            slot_id=slot_active.id,
            server_id=GUILD_ID,
            user_id=USER_2_ID,
            start_utc=NOW - timedelta(minutes=30),
            end_utc=NOW + timedelta(minutes=25),
            source=RotationShiftSource.AUTO,
            checkin_status=RotationCheckinStatus.CONFIRMED,
        ),
        RotationShift(
            id=uuid4(),
            rotation_id=rot_id,
            slot_id=slot_manual.id,
            server_id=GUILD_ID,
            user_id=USER_2_ID,
            start_utc=NOW + timedelta(minutes=25),
            end_utc=NOW + timedelta(minutes=55),
            source=RotationShiftSource.MANUAL,
            checkin_status=RotationCheckinStatus.NOT_REQUIRED,
        ),
        RotationShift(
            id=uuid4(),
            rotation_id=rot_id,
            slot_id=slot_fill.id,
            server_id=GUILD_ID,
            user_id=USER_2_ID,
            start_utc=NOW + timedelta(minutes=55),
            end_utc=NOW + timedelta(minutes=85),
            source=RotationShiftSource.FILL,
            checkin_status=RotationCheckinStatus.NOT_REQUIRED,
        ),
        RotationShift(
            id=uuid4(),
            rotation_id=rot_id,
            slot_id=slot_pinged.id,
            server_id=GUILD_ID,
            user_id=USER_2_ID,
            start_utc=NOW + timedelta(minutes=85),
            end_utc=NOW + timedelta(minutes=115),
            source=RotationShiftSource.AUTO,
            checkin_status=RotationCheckinStatus.PINGED,
        ),
        RotationShift(
            id=uuid4(),
            rotation_id=rot_id,
            slot_id=slot_confirmed.id,
            server_id=GUILD_ID,
            user_id=USER_2_ID,
            start_utc=NOW + timedelta(minutes=115),
            end_utc=NOW + timedelta(minutes=145),
            source=RotationShiftSource.AUTO,
            checkin_status=RotationCheckinStatus.CONFIRMED,
        ),
        RotationShift(
            id=uuid4(),
            rotation_id=rot_id,
            slot_id=slot_seeking.id,
            server_id=GUILD_ID,
            user_id=USER_2_ID,
            start_utc=NOW + timedelta(minutes=145),
            end_utc=NOW + timedelta(minutes=175),
            source=RotationShiftSource.AUTO,
            checkin_status=RotationCheckinStatus.SEEKING_FILL,
        ),
    )
    # Unlocked future shift for USER_2_ID starting at ceil_30m(12:05 + 15m) = 12:30.
    unlocked_future_shift = RotationShift(
        id=uuid4(),
        rotation_id=rot_id,
        slot_id=slot_active.id,
        server_id=GUILD_ID,
        user_id=USER_2_ID,
        start_utc=datetime(2026, 12, 15, 12, 30, 0, tzinfo=UTC),
        end_utc=NOW + timedelta(hours=2),
        source=RotationShiftSource.AUTO,
        checkin_status=RotationCheckinStatus.PENDING,
    )
    all_shifts = (*locked_shifts, unlocked_future_shift)

    guild = _make_guild(
        guild_id=GUILD_ID,
        members={
            USER_2_ID: make_member(user_id=USER_2_ID, guild_id=GUILD_ID),
            USER_3_ID: make_member(user_id=USER_3_ID, guild_id=GUILD_ID),
        },
    )
    bot = _make_bot(guilds={GUILD_ID: guild})

    monkeypatch.setattr(
        rotation_hooks,
        "get_user_rotations",
        AsyncMock(
            return_value=[
                UserRotationRef(
                    server_id=GUILD_ID,
                    rotation_id=rot_id,
                    status=RotationStatus.RUNNING,
                    started_at=rot.started_at,
                    is_roster_member=True,
                    has_active_or_future_shift=True,
                )
            ]
        ),
    )
    monkeypatch.setattr(
        rotation_hooks,
        "get_first_user_characters",
        AsyncMock(side_effect=store.get_first_user_characters),
    )
    monkeypatch.setattr(
        rotation_hooks,
        "load_cached_classicrank_characters",
        AsyncMock(return_value=store.classicrank_by_key),
    )
    monkeypatch.setattr(
        rotation_hooks,
        "get_user_settings",
        AsyncMock(return_value=UserSettings(user_id=USER_2_ID, timezone="UTC")),
    )
    vacate_spy = AsyncMock()
    monkeypatch.setattr(rotation_hooks, "vacate_rotation_shifts_for_users", vacate_spy)

    # Wire scheduling boundary to use our in-memory snapshot and capture the sync diff.
    monkeypatch.setattr(rotation_scheduling, "get_cached_server_timeouts", AsyncMock(return_value={}))
    monkeypatch.setattr(rotation_scheduling, "get_cached_server_config", store.get_server_config)
    monkeypatch.setattr(rotation_scheduling, "get_first_user_characters", store.get_first_user_characters)
    monkeypatch.setattr(availability_projection, "get_users_availability", store.get_users_availability)
    monkeypatch.setattr(
        rotation_scheduling,
        "load_cached_classicrank_characters",
        AsyncMock(return_value=store.classicrank_by_key),
    )
    monkeypatch.setattr(
        rotation_scheduling,
        "get_rotation_scheduling_snapshot",
        AsyncMock(
            return_value=RotationSchedulingSnapshot(
                rotation=rot,
                rotation_shifts=all_shifts,
                other_running_server_shifts=(),
                opt_outs=(),
            )
        ),
    )
    sync_calls: list[dict[str, object]] = []

    async def _sync_shifts(**kwargs):
        sync_calls.append(kwargs)
        return SyncRotationShiftsResult(rotation=rot, deleted_count=len(kwargs["delete_shift_ids"]), updated_count=0)

    monkeypatch.setattr(rotation_scheduling, "sync_rotation_shifts", AsyncMock(side_effect=_sync_shifts))

    summary = await reconcile_user_update_across_rotations(bot=bot, user_id=USER_2_ID, curr_time=NOW)

    vacate_spy.assert_not_awaited()
    assert summary.vacated_gaps == ()
    assert summary.recomputed_rotation_ids == (rot_id,)
    assert len(sync_calls) == 1
    deleted_ids = set(sync_calls[0]["delete_shift_ids"])  # type: ignore[arg-type]
    assert unlocked_future_shift.id in deleted_ids
    for locked_shift in locked_shifts:
        assert locked_shift.id not in deleted_ids


async def test_reconcile_server_config_update_vacates_blocked_holders_and_recomputes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rot_1 = UUID("00000000-0000-0000-0000-000000000001")
    rot_2 = UUID("00000000-0000-0000-0000-000000000002")
    guild = _make_guild(
        guild_id=GUILD_ID,
        members={
            USER_2_ID: make_member(user_id=USER_2_ID, guild_id=GUILD_ID, role_ids=(BLOCKED_ROLE_ID,)),
            USER_3_ID: make_member(user_id=USER_3_ID, guild_id=GUILD_ID, role_ids=()),
        },
    )
    bot = _make_bot(guilds={GUILD_ID: guild})

    monkeypatch.setattr(
        rotation_hooks,
        "get_running_rotations_for_server",
        AsyncMock(
            return_value=[
                RunningRotationRef(rotation_id=rot_2, started_at=NOW - timedelta(hours=1)),
                RunningRotationRef(rotation_id=rot_1, started_at=NOW - timedelta(hours=2)),
            ]
        ),
    )
    expected_eligibility = rotation_scheduling.ServerEligibilityState(
        guild=guild,
        is_guild_chunked=True,
        active_timeouts={},
        blocked_role_ids=frozenset({BLOCKED_ROLE_ID}),
    )
    monkeypatch.setattr(
        rotation_hooks,
        "load_server_eligibility_state",
        AsyncMock(return_value=expected_eligibility),
    )
    monkeypatch.setattr(
        rotation_hooks,
        "get_rotation_scheduled_holder_ids",
        AsyncMock(side_effect=[[USER_2_ID, USER_3_ID], [USER_3_ID]]),
    )
    vacated_shift = _make_vacated_shift(
        orig_start=NOW - timedelta(minutes=10),
        orig_end=NOW + timedelta(hours=1),
        vac_start=NOW,
        was_active=True,
    )
    vacate_mock = AsyncMock(
        return_value=VacateRotationShiftsForUsersResult(
            rotation=make_rotation(id=rot_1, server_id=GUILD_ID, channel_id=CHANNEL_ID_1),
            vacated_shifts=(vacated_shift,),
        )
    )
    monkeypatch.setattr(rotation_hooks, "vacate_rotation_shifts_for_users", vacate_mock)
    recomputed_order: list[UUID] = []

    async def _recompute(*, ctx, rotation_id, now_utc, eligibility=None):
        assert eligibility is expected_eligibility
        recomputed_order.append(rotation_id)
        return _make_recompute_result(rotation_id=rotation_id)

    monkeypatch.setattr(rotation_hooks, "recompute_running_rotation_locked", AsyncMock(side_effect=_recompute))

    summary = await reconcile_server_config_update(bot=bot, server_id=GUILD_ID, curr_time=NOW)

    vacate_mock.assert_awaited_once_with(
        rotation_id=rot_1,
        server_id=GUILD_ID,
        user_ids=(USER_2_ID,),
        curr_time=NOW,
    )
    assert recomputed_order == [rot_1, rot_2]
    assert summary.recomputed_rotation_ids == (rot_1, rot_2)
    assert len(summary.vacated_gaps) == 1
    assert summary.vacated_gaps[0].reason == "restricted"


async def test_reconcile_departed_guild_members_cleans_roster_and_non_roster_holders(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rot_stopped = UUID("00000000-0000-0000-0000-000000000001")
    rot_running = UUID("00000000-0000-0000-0000-000000000002")
    bot = _make_bot()

    # Empty user_ids fast-exits without querying DB.
    get_roster_mock = AsyncMock()
    monkeypatch.setattr(rotation_hooks, "get_guild_rotation_roster_members", get_roster_mock)
    empty_summary = await reconcile_departed_guild_members(
        ctx=GuildContext(guild_id=GUILD_ID, bot=bot),
        user_ids=(),
        curr_time=NOW,
    )
    assert empty_summary == RotationHookReconcileSummary()
    get_roster_mock.assert_not_awaited()

    monkeypatch.setattr(
        rotation_hooks,
        "get_guild_rotation_roster_members",
        AsyncMock(
            return_value=[
                GuildRotationMemberEntry(
                    rotation_id=rot_stopped,
                    status=RotationStatus.STOPPED,
                    started_at=None,
                    user_id=USER_2_ID,
                ),
                GuildRotationMemberEntry(
                    rotation_id=rot_running,
                    status=RotationStatus.RUNNING,
                    started_at=NOW - timedelta(hours=1),
                    user_id=USER_2_ID,
                ),
            ]
        ),
    )
    monkeypatch.setattr(
        rotation_hooks,
        "get_running_rotations_for_server",
        AsyncMock(return_value=[RunningRotationRef(rotation_id=rot_running, started_at=NOW - timedelta(hours=1))]),
    )
    # USER_3_ID is not on roster but holds a shift in rot_running.
    monkeypatch.setattr(
        rotation_hooks,
        "get_rotation_scheduled_holder_ids",
        AsyncMock(return_value=[USER_3_ID]),
    )

    vacated_active = _make_vacated_shift(
        user_id=USER_3_ID,
        orig_start=NOW - timedelta(minutes=15),
        orig_end=NOW + timedelta(hours=1),
        vac_start=NOW,
        was_active=True,
    )

    async def _remove_member(*, rotation_id, server_id, user_id, curr_time):
        if rotation_id == rot_stopped:
            return RemoveRotationMemberResult(
                rotation=make_rotation(id=rot_stopped, server_id=GUILD_ID, channel_id=CHANNEL_ID_1),
                removed=True,
            )
        return RemoveRotationMemberResult(
            rotation=make_rotation(
                id=rot_running,
                server_id=GUILD_ID,
                channel_id=CHANNEL_ID_1,
                status=RotationStatus.RUNNING,
                started_at=NOW - timedelta(hours=1),
                horizon_end_utc=NOW + timedelta(hours=24),
            ),
            removed=(user_id == USER_2_ID),
            vacated_shifts=(vacated_active,) if user_id == USER_3_ID else (),
        )

    remove_mock = AsyncMock(side_effect=_remove_member)
    monkeypatch.setattr(rotation_hooks, "remove_rotation_member", remove_mock)
    recompute_mock = AsyncMock(return_value=_make_recompute_result(rotation_id=rot_running))
    monkeypatch.setattr(rotation_hooks, "recompute_running_rotation_locked", recompute_mock)

    summary = await reconcile_departed_guild_members(
        ctx=GuildContext(guild_id=GUILD_ID, bot=bot),
        user_ids=(USER_2_ID, USER_3_ID, USER_2_ID),
        curr_time=NOW,
    )

    assert [call.kwargs["rotation_id"] for call in remove_mock.await_args_list] == [
        rot_running,
        rot_running,
        rot_stopped,
    ]
    recompute_mock.assert_awaited_once()
    assert summary.recomputed_rotation_ids == (rot_running,)
    assert len(summary.vacated_gaps) == 1
    assert summary.vacated_gaps[0].user_id == USER_3_ID
    assert summary.vacated_gaps[0].reason == "departed"


async def test_reconcile_offline_departures_for_bot_skips_unchunked_and_zero_rotation_guilds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rot_id = uuid4()
    guild_unchunked = _make_guild(guild_id=101, members={}, chunked=False)
    guild_no_rotations = _make_guild(guild_id=102, members={}, chunked=True)
    guild_failing = _make_guild(guild_id=103, members={}, chunked=True)
    guild_active = _make_guild(
        guild_id=GUILD_ID,
        members={LEADER_ID: make_member(user_id=LEADER_ID, guild_id=GUILD_ID)},
        chunked=True,
    )
    bot = _make_bot(
        guilds={
            101: guild_unchunked,
            102: guild_no_rotations,
            103: guild_failing,
            GUILD_ID: guild_active,
        }
    )

    def _peek_bindings(*, server_id: int):
        if server_id == 102:
            return {
                1: CachedChannelBinding(
                    server_id=102,
                    channel_id=1,
                    party_id=uuid4(),
                    party_kind=PartyKind.STANDARD,
                    alias="std",
                    rotation_status=None,
                )
            }
        if server_id == GUILD_ID:
            return {
                CHANNEL_ID_1: CachedChannelBinding(
                    server_id=GUILD_ID,
                    channel_id=CHANNEL_ID_1,
                    party_id=rot_id,
                    party_kind=PartyKind.ROTATION,
                    alias="rot",
                    rotation_status=RotationStatus.RUNNING,
                )
            }
        return None

    monkeypatch.setattr(rotation_hooks, "peek_cached_server_channel_bindings", _peek_bindings)

    async def _get_roster(*, server_id: int):
        if server_id == 103:
            raise RuntimeError("transient db error")
        return [
            GuildRotationMemberEntry(
                rotation_id=rot_id,
                status=RotationStatus.RUNNING,
                started_at=NOW - timedelta(hours=1),
                user_id=LEADER_ID,
            ),
            GuildRotationMemberEntry(
                rotation_id=rot_id,
                status=RotationStatus.RUNNING,
                started_at=NOW - timedelta(hours=1),
                user_id=USER_2_ID,
            ),
        ]

    get_roster_mock = AsyncMock(side_effect=_get_roster)
    monkeypatch.setattr(rotation_hooks, "get_guild_rotation_roster_members", get_roster_mock)
    monkeypatch.setattr(
        rotation_hooks,
        "get_user_rotations",
        AsyncMock(
            return_value=[
                UserRotationRef(
                    server_id=GUILD_ID,
                    rotation_id=rot_id,
                    status=RotationStatus.RUNNING,
                    started_at=NOW - timedelta(hours=1),
                    is_roster_member=True,
                    has_active_or_future_shift=True,
                )
            ]
        ),
    )
    vacated_shift = _make_vacated_shift(
        user_id=USER_2_ID,
        orig_start=NOW - timedelta(minutes=5),
        orig_end=NOW + timedelta(hours=1),
        vac_start=NOW,
        was_active=True,
    )
    monkeypatch.setattr(
        rotation_hooks,
        "remove_rotation_member",
        AsyncMock(
            return_value=RemoveRotationMemberResult(
                rotation=make_rotation(
                    id=rot_id,
                    server_id=GUILD_ID,
                    channel_id=CHANNEL_ID_1,
                    status=RotationStatus.RUNNING,
                ),
                removed=True,
                vacated_shifts=(vacated_shift,),
            )
        ),
    )
    monkeypatch.setattr(
        rotation_hooks,
        "recompute_running_rotation_locked",
        AsyncMock(return_value=_make_recompute_result(rotation_id=rot_id)),
    )

    received_gaps: list[tuple[VacatedGapEvent, ...]] = []
    received_changed: list[tuple[UUID, ...]] = []
    summary = await reconcile_offline_departures_for_bot(
        bot=bot,
        curr_time=NOW,
        on_vacated_gaps=received_gaps.append,
        on_schedule_changed=received_changed.append,
    )

    # Guild 101 (unchunked) and guild 102 (warm zero-rotation cache) were skipped before querying DB.
    assert [call.kwargs["server_id"] for call in get_roster_mock.await_args_list] == [103, GUILD_ID]
    assert summary.guilds_checked == 2
    assert summary.departed_users_cleaned == 1
    assert summary.rotations_updated == 1
    assert len(summary.vacated_gaps) == 1
    assert summary.vacated_gaps[0].user_id == USER_2_ID
    assert summary.vacated_gaps[0].reason == "departed"
    assert received_gaps == [summary.vacated_gaps]
    assert received_changed == [(rot_id,)]


def test_worker_constructor_validation() -> None:
    bot = _make_bot()
    for bad_value in (0, -1.0, True, float("nan"), float("inf")):
        with pytest.raises(ValueError, match="uninitialized_retry_seconds"):
            RotationRecomputeWorker(bot=bot, uninitialized_retry_seconds=bad_value)  # type: ignore[arg-type]


async def test_worker_startup_idle_sleep_coalescing_and_shutdown(monkeypatch: pytest.MonkeyPatch) -> None:
    bot = _make_bot()
    ready_gate = asyncio.Event()
    offline_done = asyncio.Event()
    user_calls: list[tuple[int, int | None]] = []
    server_calls: list[int] = []
    reconcile_done = asyncio.Event()

    async def _wait_ready() -> None:
        await ready_gate.wait()

    async def _offline(**kwargs):
        offline_done.set()
        return OfflineDepartureReconcileSummary()

    async def _reconcile_user(*, bot, user_id, server_id=None, **kwargs):
        user_calls.append((user_id, server_id))
        if len(user_calls) >= 2:
            reconcile_done.set()
        return RotationHookReconcileSummary()

    async def _reconcile_server(*, bot, server_id, **kwargs):
        server_calls.append(server_id)
        return RotationHookReconcileSummary()

    monkeypatch.setattr(rotation_hooks, "reconcile_offline_departures_for_bot", AsyncMock(side_effect=_offline))
    monkeypatch.setattr(
        rotation_hooks,
        "reconcile_user_update_across_rotations",
        AsyncMock(side_effect=_reconcile_user),
    )
    monkeypatch.setattr(rotation_hooks, "reconcile_server_config_update", AsyncMock(side_effect=_reconcile_server))

    worker = RotationRecomputeWorker(
        bot=bot,
        wait_until_ready_fn=_wait_ready,
        is_client_initialized_fn=lambda: True,
        now_fn=lambda: NOW,
    )
    worker.start()
    worker.start()  # Idempotent.
    assert worker.is_running is True

    await asyncio.sleep(0)
    assert not offline_done.is_set()

    ready_gate.set()
    await asyncio.wait_for(offline_done.wait(), timeout=1.0)
    # Idle worker performs zero extra calls while sleeping.
    await asyncio.sleep(0.02)
    assert user_calls == []
    assert server_calls == []

    # Verify queue coalescing & server-scoped -> global upgrade via services/rotation_hooks.py.
    register_rotation_hook_listeners(
        on_user_updated=worker.enqueue_user_update,
        on_server_config_updated=worker.enqueue_server_config_update,
    )
    try:
        notify_rotation_server_config_updated(server_id=GUILD_ID)
        notify_rotation_server_config_updated(server_id=GUILD_ID)
        notify_rotation_user_updated(user_id=USER_2_ID, server_id=GUILD_ID)
        notify_rotation_user_updated(user_id=USER_2_ID, server_id=None)  # Upgrades to global None.
        notify_rotation_user_updated(user_id=USER_2_ID, server_id=OTHER_GUILD_ID)  # Keeps global None.
        notify_rotation_user_updated(user_id=USER_3_ID, server_id=GUILD_ID)
        notify_rotation_user_updated(user_id=USER_3_ID, server_id=GUILD_ID)

        await asyncio.wait_for(reconcile_done.wait(), timeout=1.0)
        await asyncio.sleep(0)
    finally:
        clear_rotation_hook_listeners(
            on_user_updated=worker.enqueue_user_update,
            on_server_config_updated=worker.enqueue_server_config_update,
        )

    assert server_calls == [GUILD_ID]
    assert user_calls == [(USER_2_ID, None), (USER_3_ID, GUILD_ID)]

    await worker.aclose()
    assert worker.is_running is False
    await worker.aclose()  # Idempotent.
    worker.enqueue_user_update(USER_2_ID)  # Safe no-op after close.
    worker.enqueue_server_config_update(GUILD_ID)
    assert worker.has_pending_work is False
    with pytest.raises(RuntimeError, match="closed RotationRecomputeWorker"):
        worker.start()


async def test_worker_isolates_item_errors_and_skips_startup_when_uninitialized(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    bot = _make_bot()
    initialized = False
    processed: list[int] = []
    done = asyncio.Event()

    offline_mock = AsyncMock(return_value=OfflineDepartureReconcileSummary())
    monkeypatch.setattr(rotation_hooks, "reconcile_offline_departures_for_bot", offline_mock)

    async def _reconcile_user(*, bot, user_id, server_id=None, **kwargs):
        if user_id == USER_2_ID:
            raise RuntimeError("boom on first user")
        processed.append(user_id)
        done.set()
        return RotationHookReconcileSummary()

    monkeypatch.setattr(
        rotation_hooks,
        "reconcile_user_update_across_rotations",
        AsyncMock(side_effect=_reconcile_user),
    )

    worker = RotationRecomputeWorker(
        bot=bot,
        is_client_initialized_fn=lambda: initialized,
        uninitialized_retry_seconds=0.01,
    )
    worker.enqueue_user_update(USER_2_ID, GUILD_ID)
    worker.enqueue_user_update(USER_3_ID, GUILD_ID)

    with caplog.at_level(logging.ERROR, logger="services.rotation.hooks"):
        worker.start()
        await asyncio.sleep(0.02)
        offline_mock.assert_not_awaited()
        assert processed == []

        initialized = True
        await asyncio.wait_for(done.wait(), timeout=1.0)
        await worker.aclose()

    assert processed == [USER_3_ID]
    assert "Rotation user hook reconciliation failed" in caplog.text


async def test_reconcile_callbacks_support_async_and_isolate_errors(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    rot_id = uuid4()
    guild = _make_guild(
        guild_id=GUILD_ID,
        members={USER_2_ID: make_member(user_id=USER_2_ID, guild_id=GUILD_ID)},
    )
    bot = _make_bot(guilds={GUILD_ID: guild})

    monkeypatch.setattr(
        rotation_hooks,
        "get_running_rotations_for_server",
        AsyncMock(return_value=[RunningRotationRef(rotation_id=rot_id, started_at=NOW - timedelta(hours=1))]),
    )
    monkeypatch.setattr(
        rotation_hooks,
        "load_server_eligibility_state",
        AsyncMock(
            return_value=rotation_scheduling.ServerEligibilityState(
                guild=guild,
                is_guild_chunked=True,
                active_timeouts={USER_2_ID: make_timeout(expires_at=NOW + timedelta(hours=1))},
                blocked_role_ids=frozenset(),
            )
        ),
    )
    monkeypatch.setattr(rotation_hooks, "get_rotation_scheduled_holder_ids", AsyncMock(return_value=[USER_2_ID]))
    monkeypatch.setattr(
        rotation_hooks,
        "vacate_rotation_shifts_for_users",
        AsyncMock(
            return_value=VacateRotationShiftsForUsersResult(
                rotation=make_rotation(id=rot_id, server_id=GUILD_ID, channel_id=CHANNEL_ID_1),
                vacated_shifts=(
                    _make_vacated_shift(
                        orig_start=NOW - timedelta(minutes=5),
                        orig_end=NOW + timedelta(hours=1),
                        vac_start=NOW,
                        was_active=True,
                    ),
                ),
            )
        ),
    )
    monkeypatch.setattr(
        rotation_hooks,
        "recompute_running_rotation_locked",
        AsyncMock(return_value=_make_recompute_result(rotation_id=rot_id)),
    )

    async def _failing_vacated_cb(_gaps: tuple[VacatedGapEvent, ...]) -> None:
        raise RuntimeError("vacated cb failure")

    received_rotations: list[tuple[UUID, ...]] = []

    async def _async_schedule_cb(rot_ids: tuple[UUID, ...]) -> None:
        received_rotations.append(rot_ids)

    with caplog.at_level(logging.ERROR, logger="services.rotation.hooks"):
        summary = await reconcile_server_config_update(
            bot=bot,
            server_id=GUILD_ID,
            curr_time=NOW,
            on_vacated_gaps=_failing_vacated_cb,
            on_schedule_changed=_async_schedule_cb,
        )

    assert summary.recomputed_rotation_ids == (rot_id,)
    assert len(summary.vacated_gaps) == 1
    assert received_rotations == [(rot_id,)]
    assert "Rotation vacated-gaps callback failed" in caplog.text


async def test_noop_recompute_skips_schedule_changed_callback_unless_vacated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rot_id = uuid4()
    guild = _make_guild(guild_id=GUILD_ID, members={USER_2_ID: make_member(user_id=USER_2_ID, guild_id=GUILD_ID)})
    bot = _make_bot(guilds={GUILD_ID: guild})

    monkeypatch.setattr(
        rotation_hooks,
        "get_user_rotations",
        AsyncMock(
            return_value=[
                UserRotationRef(
                    server_id=GUILD_ID,
                    rotation_id=rot_id,
                    status=RotationStatus.RUNNING,
                    started_at=NOW - timedelta(hours=1),
                    is_roster_member=True,
                    has_active_or_future_shift=False,
                )
            ]
        ),
    )
    monkeypatch.setattr(
        rotation_hooks,
        "get_first_user_characters",
        AsyncMock(return_value={USER_2_ID: _make_character(user_id=USER_2_ID)}),
    )
    monkeypatch.setattr(
        rotation_hooks,
        "load_cached_classicrank_characters",
        AsyncMock(return_value={"heroone": _make_cr_record(fetched_at=NOW)}),
    )
    monkeypatch.setattr(
        rotation_hooks,
        "get_user_settings",
        AsyncMock(return_value=UserSettings(user_id=USER_2_ID, timezone="UTC")),
    )
    monkeypatch.setattr(
        rotation_hooks,
        "load_server_eligibility_state",
        AsyncMock(
            return_value=rotation_scheduling.ServerEligibilityState(
                guild=guild,
                is_guild_chunked=True,
                active_timeouts={},
                blocked_role_ids=frozenset(),
            )
        ),
    )
    monkeypatch.setattr(
        rotation_hooks,
        "recompute_running_rotation_locked",
        AsyncMock(return_value=_make_recompute_result(rotation_id=rot_id, inserted_count=0)),
    )

    schedule_changed_calls: list[tuple[UUID, ...]] = []
    noop_summary = await reconcile_user_update_across_rotations(
        bot=bot,
        user_id=USER_2_ID,
        curr_time=NOW,
        on_schedule_changed=schedule_changed_calls.append,
    )
    assert noop_summary.recomputed_rotation_ids == (rot_id,)
    assert noop_summary.changed_rotation_ids == ()
    assert schedule_changed_calls == []

    # When a shift is vacated, on_schedule_changed still fires even if recompute inserts 0 new shifts.
    monkeypatch.setattr(
        rotation_hooks,
        "get_user_settings",
        AsyncMock(return_value=UserSettings(user_id=USER_2_ID, timezone=None)),
    )
    monkeypatch.setattr(
        rotation_hooks,
        "vacate_rotation_shifts_for_users",
        AsyncMock(
            return_value=VacateRotationShiftsForUsersResult(
                rotation=make_rotation(id=rot_id, server_id=GUILD_ID, channel_id=CHANNEL_ID_1),
                vacated_shifts=(
                    _make_vacated_shift(
                        orig_start=NOW + timedelta(minutes=30),
                        orig_end=NOW + timedelta(hours=1),
                        vac_start=NOW + timedelta(minutes=30),
                        was_active=False,
                    ),
                ),
            )
        ),
    )
    vacated_summary = await reconcile_user_update_across_rotations(
        bot=bot,
        user_id=USER_2_ID,
        curr_time=NOW,
        on_schedule_changed=schedule_changed_calls.append,
    )
    assert vacated_summary.changed_rotation_ids == (rot_id,)
    assert schedule_changed_calls == [(rot_id,)]


async def test_reconcile_user_update_scoped_invalid_tz_skips_settings_and_isolates_server_errors(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    rot_stopped = uuid4()
    bot = _make_bot()

    # Non-roster shift holder on a stopped rotation fast-exits without loading characters.
    monkeypatch.setattr(
        rotation_hooks,
        "get_user_rotations",
        AsyncMock(
            return_value=[
                UserRotationRef(
                    server_id=GUILD_ID,
                    rotation_id=rot_stopped,
                    status=RotationStatus.STOPPED,
                    started_at=None,
                    is_roster_member=False,
                    has_active_or_future_shift=True,
                )
            ]
        ),
    )
    chars_mock = AsyncMock()
    monkeypatch.setattr(rotation_hooks, "get_first_user_characters", chars_mock)
    assert await reconcile_user_update_across_rotations(bot=bot, user_id=USER_2_ID, curr_time=NOW) == (
        RotationHookReconcileSummary()
    )
    chars_mock.assert_not_awaited()

    # Scoped update with invalid whitespace timezone vacates as "ineligible".
    rot_1 = UUID("00000000-0000-0000-0000-000000000001")
    rot_2 = UUID("00000000-0000-0000-0000-000000000002")
    guild_1 = _make_guild(guild_id=GUILD_ID, members={USER_2_ID: make_member(user_id=USER_2_ID, guild_id=GUILD_ID)})
    guild_2 = _make_guild(
        guild_id=OTHER_GUILD_ID,
        members={USER_2_ID: make_member(user_id=USER_2_ID, guild_id=OTHER_GUILD_ID)},
    )
    bot = _make_bot(guilds={GUILD_ID: guild_1, OTHER_GUILD_ID: guild_2})

    get_user_rotations_mock = AsyncMock(
        return_value=[
            UserRotationRef(
                server_id=GUILD_ID,
                rotation_id=rot_1,
                status=RotationStatus.RUNNING,
                started_at=NOW - timedelta(hours=1),
                is_roster_member=True,
                has_active_or_future_shift=True,
            )
        ]
    )
    monkeypatch.setattr(rotation_hooks, "get_user_rotations", get_user_rotations_mock)
    monkeypatch.setattr(
        rotation_hooks,
        "get_first_user_characters",
        AsyncMock(return_value={USER_2_ID: _make_character(user_id=USER_2_ID)}),
    )
    monkeypatch.setattr(
        rotation_hooks,
        "load_cached_classicrank_characters",
        AsyncMock(return_value={"heroone": _make_cr_record(fetched_at=NOW)}),
    )
    monkeypatch.setattr(
        rotation_hooks,
        "get_user_settings",
        AsyncMock(return_value=UserSettings(user_id=USER_2_ID, timezone="   ")),
    )
    monkeypatch.setattr(
        rotation_hooks,
        "load_server_eligibility_state",
        AsyncMock(
            return_value=rotation_scheduling.ServerEligibilityState(
                guild=guild_1,
                is_guild_chunked=True,
                active_timeouts={},
                blocked_role_ids=frozenset(),
            )
        ),
    )
    monkeypatch.setattr(
        rotation_hooks,
        "vacate_rotation_shifts_for_users",
        AsyncMock(
            return_value=VacateRotationShiftsForUsersResult(
                rotation=make_rotation(id=rot_1, server_id=GUILD_ID, channel_id=CHANNEL_ID_1),
                vacated_shifts=(
                    _make_vacated_shift(
                        orig_start=NOW - timedelta(minutes=5),
                        orig_end=NOW + timedelta(hours=1),
                        vac_start=NOW,
                        was_active=True,
                    ),
                ),
            )
        ),
    )
    monkeypatch.setattr(
        rotation_hooks,
        "recompute_running_rotation_locked",
        AsyncMock(return_value=_make_recompute_result(rotation_id=rot_1)),
    )

    scoped_summary = await reconcile_user_update_across_rotations(
        bot=bot,
        user_id=USER_2_ID,
        server_id=GUILD_ID,
        curr_time=NOW,
    )
    get_user_rotations_mock.assert_awaited_once_with(user_id=USER_2_ID, curr_time=NOW, server_id=GUILD_ID)
    assert scoped_summary.vacated_gaps[0].reason == "ineligible"

    # When first_char is None, get_user_settings is skipped; multi-server global updates isolate per-server errors.
    monkeypatch.setattr(
        rotation_hooks,
        "get_user_rotations",
        AsyncMock(
            return_value=[
                UserRotationRef(
                    server_id=OTHER_GUILD_ID,
                    rotation_id=rot_2,
                    status=RotationStatus.RUNNING,
                    started_at=NOW - timedelta(hours=1),
                    is_roster_member=True,
                    has_active_or_future_shift=False,
                ),
                UserRotationRef(
                    server_id=GUILD_ID,
                    rotation_id=rot_1,
                    status=RotationStatus.RUNNING,
                    started_at=NOW - timedelta(hours=1),
                    is_roster_member=True,
                    has_active_or_future_shift=False,
                ),
            ]
        ),
    )
    monkeypatch.setattr(rotation_hooks, "get_first_user_characters", AsyncMock(return_value={}))
    settings_mock = AsyncMock()
    monkeypatch.setattr(rotation_hooks, "get_user_settings", settings_mock)
    monkeypatch.setattr(
        rotation_hooks,
        "vacate_rotation_shifts_for_users",
        AsyncMock(
            return_value=VacateRotationShiftsForUsersResult(
                rotation=make_rotation(id=rot_2, server_id=OTHER_GUILD_ID, channel_id=CHANNEL_ID_1),
                vacated_shifts=(),
            )
        ),
    )

    async def _load_eligibility_or_fail(*, ctx, now_utc):
        if ctx.guild_id == GUILD_ID:
            raise RuntimeError("guild 1 db error")
        return rotation_scheduling.ServerEligibilityState(
            guild=ctx.guild,
            is_guild_chunked=True,
            active_timeouts={},
            blocked_role_ids=frozenset(),
        )

    monkeypatch.setattr(
        rotation_hooks,
        "load_server_eligibility_state",
        AsyncMock(side_effect=_load_eligibility_or_fail),
    )
    monkeypatch.setattr(
        rotation_hooks,
        "recompute_running_rotation_locked",
        AsyncMock(return_value=_make_recompute_result(rotation_id=rot_2, server_id=OTHER_GUILD_ID)),
    )

    with caplog.at_level(logging.ERROR, logger="services.rotation.hooks"):
        multi_summary = await reconcile_user_update_across_rotations(bot=bot, user_id=USER_2_ID, curr_time=NOW)

    settings_mock.assert_not_awaited()
    assert multi_summary.recomputed_rotation_ids == (rot_2,)
    assert "Rotation user hook reconciliation failed" in caplog.text


async def test_reconcile_server_config_update_fast_exit_and_deleted_rotation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot = _make_bot(guilds={GUILD_ID: _make_guild(guild_id=GUILD_ID)})
    monkeypatch.setattr(rotation_hooks, "get_running_rotations_for_server", AsyncMock(return_value=[]))
    load_elig_mock = AsyncMock()
    monkeypatch.setattr(rotation_hooks, "load_server_eligibility_state", load_elig_mock)

    assert await reconcile_server_config_update(bot=bot, server_id=GUILD_ID, curr_time=NOW) == (
        RotationHookReconcileSummary()
    )
    load_elig_mock.assert_not_awaited()

    rot_id = uuid4()
    monkeypatch.setattr(
        rotation_hooks,
        "get_running_rotations_for_server",
        AsyncMock(return_value=[RunningRotationRef(rotation_id=rot_id, started_at=NOW - timedelta(hours=1))]),
    )
    monkeypatch.setattr(
        rotation_hooks,
        "load_server_eligibility_state",
        AsyncMock(
            return_value=rotation_scheduling.ServerEligibilityState(
                guild=bot.get_guild(GUILD_ID),
                is_guild_chunked=True,
                active_timeouts={},
                blocked_role_ids=frozenset(),
            )
        ),
    )
    monkeypatch.setattr(rotation_hooks, "get_rotation_scheduled_holder_ids", AsyncMock(return_value=None))
    recompute_mock = AsyncMock()
    monkeypatch.setattr(rotation_hooks, "recompute_running_rotation_locked", recompute_mock)

    summary = await reconcile_server_config_update(bot=bot, server_id=GUILD_ID, curr_time=NOW)
    assert summary == RotationHookReconcileSummary()
    recompute_mock.assert_not_awaited()


async def test_reconcile_departed_single_user_fast_path_and_deleted_rotation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rot_id = uuid4()
    bot = _make_bot()

    get_user_rotations_mock = AsyncMock(
        return_value=[
            UserRotationRef(
                server_id=GUILD_ID,
                rotation_id=rot_id,
                status=RotationStatus.RUNNING,
                started_at=NOW - timedelta(hours=1),
                is_roster_member=True,
                has_active_or_future_shift=False,
            )
        ]
    )
    get_roster_mock = AsyncMock()
    monkeypatch.setattr(rotation_hooks, "get_user_rotations", get_user_rotations_mock)
    monkeypatch.setattr(rotation_hooks, "get_guild_rotation_roster_members", get_roster_mock)
    monkeypatch.setattr(rotation_hooks, "remove_rotation_member", AsyncMock(return_value=None))
    recompute_mock = AsyncMock()
    monkeypatch.setattr(rotation_hooks, "recompute_running_rotation_locked", recompute_mock)

    summary = await reconcile_departed_guild_members(
        ctx=GuildContext(guild_id=GUILD_ID, bot=bot),
        user_ids=(USER_2_ID,),
        curr_time=NOW,
    )

    get_user_rotations_mock.assert_awaited_once_with(user_id=USER_2_ID, curr_time=NOW, server_id=GUILD_ID)
    get_roster_mock.assert_not_awaited()
    recompute_mock.assert_not_awaited()
    assert summary == RotationHookReconcileSummary()


async def test_reconcile_offline_departures_uses_actual_locked_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    rot_id = uuid4()
    guild = _make_guild(guild_id=GUILD_ID, members={}, chunked=True)
    bot = _make_bot(guilds={GUILD_ID: guild})

    monkeypatch.setattr(rotation_hooks, "peek_cached_server_channel_bindings", lambda *, server_id: None)
    monkeypatch.setattr(
        rotation_hooks,
        "get_guild_rotation_roster_members",
        AsyncMock(
            return_value=[
                GuildRotationMemberEntry(
                    rotation_id=rot_id,
                    status=RotationStatus.RUNNING,
                    started_at=NOW - timedelta(hours=1),
                    user_id=USER_2_ID,
                )
            ]
        ),
    )
    monkeypatch.setattr(
        rotation_hooks,
        "get_user_rotations",
        AsyncMock(
            return_value=[
                UserRotationRef(
                    server_id=GUILD_ID,
                    rotation_id=rot_id,
                    status=RotationStatus.RUNNING,
                    started_at=NOW - timedelta(hours=1),
                    is_roster_member=False,
                    has_active_or_future_shift=False,
                )
            ]
        ),
    )
    # Concurrent leave already removed USER_2_ID before the lock was acquired, and recompute was a no-op.
    monkeypatch.setattr(
        rotation_hooks,
        "remove_rotation_member",
        AsyncMock(return_value=RemoveRotationMemberResult(rotation=make_rotation(id=rot_id), removed=False)),
    )
    monkeypatch.setattr(
        rotation_hooks,
        "recompute_running_rotation_locked",
        AsyncMock(return_value=_make_recompute_result(rotation_id=rot_id, inserted_count=0)),
    )

    summary = await reconcile_offline_departures_for_bot(bot=bot, curr_time=NOW)
    assert summary == OfflineDepartureReconcileSummary(
        guilds_checked=1,
        departed_users_cleaned=0,
        rotations_updated=0,
        vacated_gaps=(),
    )


async def test_worker_scoped_servers_invalid_ids_reenqueue_and_aclose_clears_pending(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    bot = _make_bot()
    worker = RotationRecomputeWorker(bot=bot, is_client_initialized_fn=lambda: True, now_fn=lambda: NOW)

    for bad_id in (0, -5, True):
        with pytest.raises(ValueError, match="user_id"):
            worker.enqueue_user_update(bad_id)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="server_id"):
            worker.enqueue_user_update(USER_2_ID, bad_id)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="server_id"):
            worker.enqueue_server_config_update(bad_id)  # type: ignore[arg-type]

    # Pending items queued before aclose() are cleared on shutdown.
    worker.enqueue_user_update(USER_2_ID, GUILD_ID)
    worker.enqueue_server_config_update(GUILD_ID)
    assert worker.has_pending_work is True
    await worker.aclose()
    assert worker.has_pending_work is False

    # Verify multi-server scoped sorting, per-server error isolation, and pop-before-await re-enqueue.
    monkeypatch.setattr(
        rotation_hooks,
        "reconcile_offline_departures_for_bot",
        AsyncMock(return_value=OfflineDepartureReconcileSummary()),
    )
    calls: list[tuple[int, int | None]] = []
    first_call_entered = asyncio.Event()
    release_first_call = asyncio.Event()
    all_done = asyncio.Event()

    async def _reconcile_user(*, bot, user_id, server_id=None, **kwargs):
        calls.append((user_id, server_id))
        if len(calls) == 1:
            first_call_entered.set()
            await release_first_call.wait()
            raise RuntimeError("scoped failure")
        if len(calls) >= 3:
            all_done.set()
        return RotationHookReconcileSummary()

    monkeypatch.setattr(
        rotation_hooks,
        "reconcile_user_update_across_rotations",
        AsyncMock(side_effect=_reconcile_user),
    )

    worker2 = RotationRecomputeWorker(bot=bot, is_client_initialized_fn=lambda: True, now_fn=lambda: NOW)
    worker2.enqueue_user_update(USER_2_ID, OTHER_GUILD_ID)
    worker2.enqueue_user_update(USER_2_ID, GUILD_ID)

    with caplog.at_level(logging.ERROR, logger="services.rotation.hooks"):
        worker2.start()
        await asyncio.wait_for(first_call_entered.wait(), timeout=1.0)
        # Re-enqueue USER_2_ID while _process_user_update is already running for USER_2_ID.
        worker2.enqueue_user_update(USER_2_ID, GUILD_ID)
        release_first_call.set()
        await asyncio.wait_for(all_done.wait(), timeout=1.0)
        await worker2.aclose()

    assert calls == [
        (USER_2_ID, min(GUILD_ID, OTHER_GUILD_ID)),
        (USER_2_ID, max(GUILD_ID, OTHER_GUILD_ID)),
        (USER_2_ID, GUILD_ID),
    ]
    assert f"in server {min(GUILD_ID, OTHER_GUILD_ID)}" in caplog.text
