import logging
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import discord
import portion
import pytest

from data.availability.types import WeeklyAvailabilityWindow
from data.classicrank.models import ClassicRankCharacterRecord
from data.common.errors import RotationStatusConflictError
from data.party.constants import PartyMembershipType
from data.rotation.constants import (
    RotationCheckinStatus,
    RotationOptOutReason,
    RotationShiftSource,
    RotationStatus,
)
from data.rotation.models import RotationOptOut, RotationShift, RotationSlot
from data.rotation.types import (
    CreateRotationSlotResult,
    DeleteRotationSlotResult,
    DeleteRotationTeamResult,
    RotationSchedulingSnapshot,
    RotationShiftEndUpdate,
    SetRotationSlotPrioritiesResult,
    SyncRotationShiftsResult,
)
from data.timeout.models import UserTimeout
from services.availability import projection as availability_projection
from services.context import GuildContext
from services.rotation import members as rotation_members
from services.rotation import scheduling as rotation_scheduling
from services.rotation import slots as rotation_slots
from services.rotation import teams as rotation_teams
from services.rotation.members import (
    add_members_to_rotation,
    join_server_rotation,
    leave_server_rotation,
    remove_member_from_rotation,
)
from services.rotation.scheduling import (
    ServerEligibilityState,
    filter_eligible_roster_members,
    load_engine_candidates,
    recompute_rotation_if_running_locked,
    recompute_running_rotation,
    recompute_running_rotation_locked,
    resolve_rotation_effective_horizon_end,
)
from services.rotation.slots import add_rotation_slot, delete_rotation_slot, update_slot_priorities
from services.rotation.teams import delete_rotation_team
from services.rotation.types import (
    AutoStopRotationOutcome,
    InitialSlotAssignment,
    RecomputeRotationScheduleResult,
    RotationActionContext,
    RotationPrerequisiteFailure,
    RotationRef,
    SkippedSeedWarning,
    StartRotationOutcome,
    StopRotationOutcome,
)
from tests.factories import (
    make_party_member,
    make_rotation,
    make_rotation_team,
    make_server_config,
)
from tests.services.rotation.helpers import (
    ADMIN_ROLE_ID,
    CHANNEL_ID_1,
    GUILD_ID,
    LEADER_ID,
    USER_2_ID,
    USER_3_ID,
    USER_4_ID,
    InMemoryRotationDataStore,
    make_guild_with_roles,
    make_member,
    patch_rotation_data_layer,
    seed_eligible_user,
)
from utils.lock import KeyedAsyncLock

NOW = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)
ALL_DAY_UTC = tuple(WeeklyAvailabilityWindow(day_of_week=day, start_minute=0, end_minute=1440) for day in range(7))
BLOCKED_ROLE_ID = 888000000000000001
USER_5_ID = 200000000000000005
USER_6_ID = 200000000000000006
USER_7_ID = 200000000000000007


def _patch_scheduling_deps(*, monkeypatch: pytest.MonkeyPatch, store: InMemoryRotationDataStore) -> None:
    patch_rotation_data_layer(monkeypatch=monkeypatch, store=store)
    monkeypatch.setattr(rotation_scheduling, "get_cached_server_timeouts", AsyncMock(return_value={}))
    monkeypatch.setattr(rotation_scheduling, "get_cached_server_config", store.get_server_config)
    monkeypatch.setattr(rotation_scheduling, "get_first_user_characters", store.get_first_user_characters)
    monkeypatch.setattr(availability_projection, "get_users_availability", store.get_users_availability)


def test_scheduling_and_lifecycle_dtos() -> None:
    rot = make_rotation(server_id=GUILD_ID, channel_id=CHANNEL_ID_1)
    team_id = rot.teams[0].id
    slot_id = uuid4()
    warning = SkippedSeedWarning(
        team_name="Team 1",
        slot_name="Top",
        user_id=USER_2_ID,
        reason="prerequisites_not_met",
        missing_prerequisites=(RotationPrerequisiteFailure.MISSING_TIMEZONE,),
    )
    assignment = InitialSlotAssignment(
        team_id=team_id,
        team_name="Team 1",
        team_sort_order=1,
        slot_id=slot_id,
        slot_name="Top",
        slot_sort_order=1,
        user_id=USER_2_ID,
        start_utc=NOW,
        end_utc=NOW + timedelta(hours=2),
        is_imminent=False,
        was_seeded=True,
    )
    start_outcome = StartRotationOutcome(
        rotation=rot,
        started_at=NOW,
        horizon_end_utc=NOW + timedelta(hours=24),
        initial_assignments=(assignment,),
        mention_user_ids=(USER_2_ID,),
        skipped_seeds=(warning,),
        display_names={str(USER_2_ID): "PlayerTwo"},
    )
    stop_outcome = StopRotationOutcome(
        rotation=rot,
        stopped_at=NOW,
        truncated_shift_count=1,
        deleted_future_shift_count=2,
        cancelled_fill_request_count=1,
        deleted_opt_out_count=3,
        previous_sticky_message_id=999,
    )
    auto_stop = AutoStopRotationOutcome(
        stopped=True,
        rotation_id=rot.id,
        alias="hene",
        channel_id=CHANNEL_ID_1,
    )
    recompute = RecomputeRotationScheduleResult(
        rotation=rot,
        horizon_end_utc=NOW + timedelta(hours=24),
        deleted_count=1,
        updated_count=1,
        inserted_count=2,
    )

    assert start_outcome.mention_user_ids == (USER_2_ID,)
    assert start_outcome.skipped_seeds == (warning,)
    assert stop_outcome.previous_sticky_message_id == 999
    assert auto_stop.stopped is True
    assert recompute.inserted_count == 2


async def test_filter_eligible_roster_members_chunked_timeouts_and_blocked_roles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rot_id = uuid4()
    members = (
        make_party_member(party_id=rot_id, user_id=USER_2_ID, joined_at=NOW),
        make_party_member(party_id=rot_id, user_id=USER_3_ID, joined_at=NOW),
        make_party_member(party_id=rot_id, user_id=USER_4_ID, joined_at=NOW),
        make_party_member(party_id=rot_id, user_id=USER_5_ID, joined_at=NOW),
        make_party_member(
            party_id=rot_id,
            user_id=USER_6_ID,
            membership_type=PartyMembershipType.TEMPORARY,
            joined_at=NOW,
        ),
    )

    u2 = make_member(user_id=USER_2_ID)
    u3 = make_member(user_id=USER_3_ID)
    u4 = make_member(user_id=USER_4_ID, role_ids=(BLOCKED_ROLE_ID,))
    # USER_5_ID is omitted from guild cache to represent a departed/uncached member.

    timeouts = {
        USER_3_ID: UserTimeout(
            server_id=GUILD_ID,
            user_id=USER_3_ID,
            moderator_id=1,
            expires_at=NOW + timedelta(hours=1),
        )
    }
    config = make_server_config(server_id=GUILD_ID, blocked_role_ids=(BLOCKED_ROLE_ID,))
    monkeypatch.setattr(rotation_scheduling, "get_cached_server_timeouts", AsyncMock(return_value=timeouts))
    monkeypatch.setattr(rotation_scheduling, "get_cached_server_config", AsyncMock(return_value=config))

    # Case 1: guild.chunked=True excludes departed, timed-out, blocked-role, and temporary members.
    chunked_guild = make_guild_with_roles(members=[u2, u3, u4])
    chunked_guild.chunked = True
    bot = MagicMock(spec=discord.Client)
    bot.get_guild = MagicMock(return_value=chunked_guild)
    ctx_via_bot = RotationActionContext(guild_id=GUILD_ID, guild=None, bot=bot, curr_time=NOW)

    eligible_chunked = await filter_eligible_roster_members(
        ctx=ctx_via_bot,
        members=members,
        now_utc=NOW,
    )
    assert [m.user_id for m in eligible_chunked] == [USER_2_ID]
    bot.get_guild.assert_called_once_with(GUILD_ID)

    # Case 2: guild.chunked=False keeps uncached USER_5_ID while excluding cached blocked/timed-out users.
    unchunked_guild = make_guild_with_roles(members=[u2, u3, u4])
    unchunked_guild.chunked = False
    ctx_unchunked = RotationActionContext(guild_id=GUILD_ID, guild=unchunked_guild, curr_time=NOW)

    eligible_unchunked = await filter_eligible_roster_members(
        ctx=ctx_unchunked,
        members=members,
        now_utc=NOW,
    )
    assert [m.user_id for m in eligible_unchunked] == [USER_2_ID, USER_5_ID]


async def test_load_engine_candidates_filters_prereqs_and_loads_cached_levels_and_opt_outs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = InMemoryRotationDataStore()
    _patch_scheduling_deps(monkeypatch=monkeypatch, store=store)

    rot_id = uuid4()
    # USER_2_ID: eligible + cached ClassicRank level 185 + opt-out window.
    seed_eligible_user(
        store=store,
        user_id=USER_2_ID,
        character_name="HeroTwo",
        curr_time=NOW,
        timezone="UTC",
        weekly_windows=ALL_DAY_UTC,
    )
    store.classicrank_by_key["herotwo"] = ClassicRankCharacterRecord(
        world="global",
        normalized_name="herotwo",
        name="HeroTwo",
        display_name="HeroTwo",
        level=185,
        fame=10,
        fetched_at=NOW,
    )
    # USER_3_ID: eligible + unscanned ClassicRank (level=None).
    seed_eligible_user(
        store=store,
        user_id=USER_3_ID,
        character_name="UnscannedThree",
        curr_time=NOW,
        timezone="UTC",
        weekly_windows=ALL_DAY_UTC,
    )
    # USER_4_ID: missing character.
    seed_eligible_user(
        store=store,
        user_id=USER_4_ID,
        character_name="Ignored",
        curr_time=NOW,
        timezone="UTC",
        weekly_windows=ALL_DAY_UTC,
        with_character=False,
    )
    # USER_5_ID: paused availability.
    seed_eligible_user(
        store=store,
        user_id=USER_5_ID,
        character_name="PausedFive",
        curr_time=NOW,
        timezone="UTC",
        weekly_windows=ALL_DAY_UTC,
        is_paused=True,
    )
    # USER_6_ID: missing timezone.
    seed_eligible_user(
        store=store,
        user_id=USER_6_ID,
        character_name="NoTzSix",
        curr_time=NOW,
        timezone=None,
        weekly_windows=ALL_DAY_UTC,
    )
    # USER_7_ID: empty availability (no weekly windows or overrides).
    seed_eligible_user(
        store=store,
        user_id=USER_7_ID,
        character_name="NoAvailSeven",
        curr_time=NOW,
        timezone="UTC",
        weekly_windows=(),
        overrides=(),
    )
    # Out-of-window user: weekly window only on Saturday (weekday=5), outside [Tue 12:00, Wed 12:30).
    out_of_window_uid = 200000000000000008
    seed_eligible_user(
        store=store,
        user_id=out_of_window_uid,
        character_name="SaturdayOnly",
        curr_time=NOW,
        timezone="UTC",
        weekly_windows=(WeeklyAvailabilityWindow(day_of_week=5, start_minute=0, end_minute=1440),),
    )

    all_user_ids = (USER_2_ID, USER_3_ID, USER_4_ID, USER_5_ID, USER_6_ID, USER_7_ID, out_of_window_uid)
    members = tuple(
        make_party_member(party_id=rot_id, user_id=uid, joined_at=NOW + timedelta(minutes=idx))
        for idx, uid in enumerate(all_user_ids)
    )
    opt_out = RotationOptOut(
        id=uuid4(),
        rotation_id=rot_id,
        user_id=USER_2_ID,
        start_utc=NOW + timedelta(hours=2),
        end_utc=NOW + timedelta(hours=4),
        reason=RotationOptOutReason.COVER_REQUESTED,
    )

    guild = make_guild_with_roles(members=[make_member(user_id=uid) for uid in all_user_ids])
    guild.chunked = True
    ctx = RotationActionContext(guild_id=GUILD_ID, guild=guild, curr_time=NOW)
    probe_end = NOW + timedelta(hours=24, minutes=30)

    candidates = await load_engine_candidates(
        ctx=ctx,
        members=members,
        window_start_utc=NOW,
        probe_end_utc=probe_end,
        opt_outs=(opt_out,),
        now_utc=NOW,
    )

    assert [c.user_id for c in candidates] == [USER_2_ID, USER_3_ID]
    c2, c3 = candidates
    assert c2.character_level == 185
    assert c2.classicrank_tier == 0
    assert c2.availability == portion.closedopen(NOW, probe_end)
    assert c2.opt_outs == portion.closedopen(NOW + timedelta(hours=2), NOW + timedelta(hours=4))

    assert c3.character_level is None
    assert c3.classicrank_tier == 1
    assert c3.availability == portion.closedopen(NOW, probe_end)
    assert c3.opt_outs.empty
    # Verify only cached ClassicRank reads ran for the 2 qualified characters.
    assert len(store.classicrank_query_calls) == 1
    assert store.classicrank_query_calls[0]["use_cache"] is True
    assert store.classicrank_query_calls[0]["names"] == ["HeroTwo", "UnscannedThree"]


async def test_recompute_running_rotation_commits_diff_and_skips_noop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = InMemoryRotationDataStore()
    _patch_scheduling_deps(monkeypatch=monkeypatch, store=store)

    seed_eligible_user(
        store=store,
        user_id=USER_2_ID,
        character_name="HeroTwo",
        curr_time=NOW,
        timezone="UTC",
        weekly_windows=ALL_DAY_UTC,
    )

    rot_id = uuid4()
    team_id = uuid4()
    slot_id = uuid4()
    horizon_end = NOW + timedelta(hours=24)
    slot = RotationSlot(
        id=slot_id,
        rotation_id=rot_id,
        team_id=team_id,
        name="Top",
        sort_order=1,
    )
    team = make_rotation_team(
        id=team_id,
        rotation_id=rot_id,
        name="Team 1",
        sort_order=1,
        slots=(slot,),
    )
    member = make_party_member(party_id=rot_id, user_id=USER_2_ID, joined_at=NOW)
    rotation = make_rotation(
        id=rot_id,
        server_id=GUILD_ID,
        channel_id=CHANNEL_ID_1,
        status=RotationStatus.RUNNING,
        started_at=NOW - timedelta(hours=1),
        horizon_end_utc=horizon_end,
        members=(member,),
        teams=(team,),
    )

    # Create an active locked shift [NOW - 30m, NOW + 30m) and an outdated unlocked shift [NOW + 30m, NOW + 2h).
    active_shift = RotationShift(
        id=uuid4(),
        rotation_id=rot_id,
        slot_id=slot_id,
        server_id=GUILD_ID,
        user_id=USER_2_ID,
        start_utc=NOW - timedelta(minutes=30),
        end_utc=NOW + timedelta(minutes=30),
        source=RotationShiftSource.AUTO,
        checkin_status=RotationCheckinStatus.CONFIRMED,
    )
    stale_future_shift = RotationShift(
        id=uuid4(),
        rotation_id=rot_id,
        slot_id=slot_id,
        server_id=GUILD_ID,
        user_id=USER_3_ID,
        start_utc=NOW + timedelta(minutes=30),
        end_utc=NOW + timedelta(hours=2),
        source=RotationShiftSource.AUTO,
        checkin_status=RotationCheckinStatus.PENDING,
    )
    snapshot = RotationSchedulingSnapshot(
        rotation=rotation,
        rotation_shifts=(active_shift, stale_future_shift),
        other_running_server_shifts=(),
        opt_outs=(),
    )

    snapshot_mock = AsyncMock(return_value=snapshot)
    sync_mock = AsyncMock(
        return_value=SyncRotationShiftsResult(
            rotation=rotation,
            deleted_count=1,
            updated_count=0,
            inserted_shifts=(
                RotationShift(
                    id=uuid4(),
                    rotation_id=rot_id,
                    slot_id=slot_id,
                    server_id=GUILD_ID,
                    user_id=USER_2_ID,
                    start_utc=NOW + timedelta(minutes=30),
                    end_utc=NOW + timedelta(hours=17, minutes=30),
                    source=RotationShiftSource.AUTO,
                    checkin_status=RotationCheckinStatus.PENDING,
                ),
            ),
        )
    )
    monkeypatch.setattr(rotation_scheduling, "get_rotation_scheduling_snapshot", snapshot_mock)
    monkeypatch.setattr(rotation_scheduling, "sync_rotation_shifts", sync_mock)

    guild = make_guild_with_roles(members=[make_member(user_id=USER_2_ID)])
    guild.chunked = True
    locks = KeyedAsyncLock[int]()
    ctx = GuildContext(guild_id=GUILD_ID, guild=guild, curr_time=NOW)
    monkeypatch.setattr(
        rotation_scheduling,
        "to_rotation_ctx",
        lambda *, ctx: RotationActionContext(
            guild_id=ctx.guild_id,
            guild=ctx.guild,
            bot=ctx.bot,
            curr_time=ctx.curr_time,
            locks=locks,
        ),
    )

    result = await recompute_running_rotation(ctx=ctx, rotation_id=rot_id)
    assert result is not None
    assert result.deleted_count == 1
    assert result.inserted_count == 1
    assert result.horizon_end_utc == horizon_end
    assert not locks.is_locked(GUILD_ID)

    # Verify +30m probe passed to snapshot query and expected diff sent to sync_rotation_shifts.
    snap_kwargs = snapshot_mock.await_args.kwargs
    assert snap_kwargs["window_start_utc"] == NOW
    assert snap_kwargs["window_end_utc"] == horizon_end
    assert snap_kwargs["history_start_utc"] == NOW - timedelta(days=7)
    assert snap_kwargs["probe_end_utc"] == horizon_end + timedelta(minutes=30)

    sync_kwargs = sync_mock.await_args.kwargs
    assert sync_kwargs["horizon_end_utc"] is None
    assert sync_kwargs["delete_shift_ids"] == (stale_future_shift.id,)
    assert len(sync_kwargs["new_shifts"]) >= 1
    # Active [NOW - 30m, NOW + 30m) is locked, so new auto shift starts at NOW + 30m (ceil_30m(now + 15m)).
    assert sync_kwargs["new_shifts"][0].start_utc == NOW + timedelta(minutes=30)

    # Case 2: No-op recompute skips sync_rotation_shifts completely.
    sync_mock.reset_mock()
    unchanged_shifts = tuple(
        RotationShift(
            id=uuid4(),
            rotation_id=rot_id,
            slot_id=slot_id,
            server_id=GUILD_ID,
            user_id=USER_2_ID,
            start_utc=start_utc,
            end_utc=end_utc,
            source=RotationShiftSource.AUTO,
            checkin_status=RotationCheckinStatus.CONFIRMED,
        )
        for start_utc, end_utc in (
            (NOW - timedelta(minutes=30), NOW + timedelta(minutes=30)),
            (NOW + timedelta(minutes=30), horizon_end),
        )
    )
    snapshot_mock.return_value = RotationSchedulingSnapshot(
        rotation=rotation,
        rotation_shifts=unchanged_shifts,
    )
    async with locks.acquire(GUILD_ID):
        noop_result = await recompute_running_rotation_locked(
            ctx=RotationActionContext(guild_id=GUILD_ID, guild=guild, curr_time=NOW, locks=locks),
            rotation_id=rot_id,
            now_utc=NOW,
        )
    assert noop_result is not None
    assert noop_result.deleted_count == 0
    assert noop_result.updated_count == 0
    assert noop_result.inserted_count == 0
    sync_mock.assert_not_awaited()

    # Case 3: Stopped or missing rotation returns None without writing.
    stopped_rot = make_rotation(
        id=rot_id,
        server_id=GUILD_ID,
        channel_id=CHANNEL_ID_1,
        status=RotationStatus.STOPPED,
        horizon_end_utc=None,
    )
    snapshot_mock.return_value = RotationSchedulingSnapshot(rotation=stopped_rot)
    assert await recompute_running_rotation(ctx=ctx, rotation_id=rot_id) is None
    snapshot_mock.return_value = None
    assert await recompute_running_rotation(ctx=ctx, rotation_id=rot_id) is None
    sync_mock.assert_not_awaited()


async def test_recompute_running_rotation_extends_horizon_and_respects_other_server_shifts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = InMemoryRotationDataStore()
    _patch_scheduling_deps(monkeypatch=monkeypatch, store=store)

    seed_eligible_user(
        store=store,
        user_id=USER_2_ID,
        character_name="HeroTwo",
        curr_time=NOW,
        timezone="UTC",
        weekly_windows=ALL_DAY_UTC,
    )

    rot_id = uuid4()
    other_rot_id = uuid4()
    team_id = uuid4()
    slot_id = uuid4()
    old_horizon = NOW + timedelta(hours=23)
    extended_horizon = NOW + timedelta(hours=24)
    slot = RotationSlot(
        id=slot_id,
        rotation_id=rot_id,
        team_id=team_id,
        name="Top",
        sort_order=1,
    )
    team = make_rotation_team(id=team_id, rotation_id=rot_id, name="Team 1", sort_order=1, slots=(slot,))
    member = make_party_member(party_id=rot_id, user_id=USER_2_ID, joined_at=NOW)
    rotation = make_rotation(
        id=rot_id,
        server_id=GUILD_ID,
        channel_id=CHANNEL_ID_1,
        status=RotationStatus.RUNNING,
        started_at=NOW - timedelta(hours=1),
        horizon_end_utc=old_horizon,
        members=(member,),
        teams=(team,),
    )

    # USER_2_ID is booked in another running rotation over [NOW, NOW + 2h), so recompute must leave that gap OPEN.
    other_shift = RotationShift(
        id=uuid4(),
        rotation_id=other_rot_id,
        slot_id=uuid4(),
        server_id=GUILD_ID,
        user_id=USER_2_ID,
        start_utc=NOW,
        end_utc=NOW + timedelta(hours=2),
        source=RotationShiftSource.AUTO,
        checkin_status=RotationCheckinStatus.CONFIRMED,
    )
    snapshot = RotationSchedulingSnapshot(
        rotation=rotation,
        rotation_shifts=(),
        other_running_server_shifts=(other_shift,),
    )
    monkeypatch.setattr(
        rotation_scheduling,
        "get_rotation_scheduling_snapshot",
        AsyncMock(return_value=snapshot),
    )
    sync_mock = AsyncMock(
        return_value=SyncRotationShiftsResult(
            rotation=rotation,
            deleted_count=0,
            updated_count=0,
            inserted_shifts=(),
        )
    )
    monkeypatch.setattr(rotation_scheduling, "sync_rotation_shifts", sync_mock)

    guild = make_guild_with_roles(members=[make_member(user_id=USER_2_ID)])
    guild.chunked = True
    ctx = RotationActionContext(guild_id=GUILD_ID, guild=guild, curr_time=NOW)
    result = await recompute_running_rotation_locked(
        ctx=ctx,
        rotation_id=rot_id,
        now_utc=NOW,
        recompute_start_utc=NOW + timedelta(minutes=30),
        extend_horizon_end_utc=extended_horizon,
    )

    assert result is not None
    assert result.horizon_end_utc == extended_horizon
    sync_kwargs = sync_mock.await_args.kwargs
    assert sync_kwargs["horizon_end_utc"] == extended_horizon
    assert sync_kwargs["new_shifts"][0].start_utc == NOW + timedelta(hours=2)


async def test_filter_eligible_roster_members_empty_and_no_guild_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    timeouts_mock = AsyncMock(
        return_value={
            USER_3_ID: UserTimeout(
                server_id=GUILD_ID,
                user_id=USER_3_ID,
                moderator_id=1,
                expires_at=NOW + timedelta(hours=1),
            )
        }
    )
    config_mock = AsyncMock(return_value=make_server_config(server_id=GUILD_ID, blocked_role_ids=(BLOCKED_ROLE_ID,)))
    monkeypatch.setattr(rotation_scheduling, "get_cached_server_timeouts", timeouts_mock)
    monkeypatch.setattr(rotation_scheduling, "get_cached_server_config", config_mock)

    ctx = RotationActionContext(guild_id=GUILD_ID, guild=None, bot=None, curr_time=NOW)
    assert await filter_eligible_roster_members(ctx=ctx, members=(), now_utc=NOW) == ()
    timeouts_mock.assert_not_awaited()
    config_mock.assert_not_awaited()

    rot_id = uuid4()
    members = (
        make_party_member(party_id=rot_id, user_id=USER_2_ID, joined_at=NOW),
        make_party_member(party_id=rot_id, user_id=USER_3_ID, joined_at=NOW),
    )
    eligible = await filter_eligible_roster_members(ctx=ctx, members=members, now_utc=NOW)
    assert [m.user_id for m in eligible] == [USER_2_ID]


async def test_recompute_running_rotation_edge_cases_and_straddling_end_updates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = InMemoryRotationDataStore()
    _patch_scheduling_deps(monkeypatch=monkeypatch, store=store)
    seed_eligible_user(
        store=store,
        user_id=USER_2_ID,
        character_name="HeroTwo",
        curr_time=NOW,
        timezone="UTC",
        weekly_windows=ALL_DAY_UTC,
    )

    rot_id = uuid4()
    team_id = uuid4()
    slot_id = uuid4()
    slot = RotationSlot(id=slot_id, rotation_id=rot_id, team_id=team_id, name="Top", sort_order=1)
    team = make_rotation_team(id=team_id, rotation_id=rot_id, name="Team 1", sort_order=1, slots=(slot,))
    member = make_party_member(party_id=rot_id, user_id=USER_2_ID, joined_at=NOW)
    guild = make_guild_with_roles(members=[make_member(user_id=USER_2_ID)])
    guild.chunked = True
    ctx = RotationActionContext(guild_id=GUILD_ID, guild=guild, curr_time=NOW)

    def _make_rot(*, horizon_end_utc: datetime) -> object:
        return make_rotation(
            id=rot_id,
            server_id=GUILD_ID,
            channel_id=CHANNEL_ID_1,
            status=RotationStatus.RUNNING,
            started_at=NOW - timedelta(hours=1),
            horizon_end_utc=horizon_end_utc,
            members=(member,),
            teams=(team,),
        )

    # 1. Stored horizon ahead of query_horizon triggers snapshot reload and keeps post-horizon shifts.
    extended_horizon = NOW + timedelta(hours=26)
    rot_ahead = _make_rot(horizon_end_utc=extended_horizon)
    snapshot_mock = AsyncMock(return_value=RotationSchedulingSnapshot(rotation=rot_ahead))
    sync_mock = AsyncMock(
        return_value=SyncRotationShiftsResult(rotation=rot_ahead, deleted_count=0, updated_count=0, inserted_shifts=())
    )
    monkeypatch.setattr(rotation_scheduling, "get_rotation_scheduling_snapshot", snapshot_mock)
    monkeypatch.setattr(rotation_scheduling, "sync_rotation_shifts", sync_mock)

    reload_res = await recompute_running_rotation_locked(ctx=ctx, rotation_id=rot_id, now_utc=NOW)
    assert reload_res is not None
    assert reload_res.horizon_end_utc == extended_horizon
    assert snapshot_mock.await_count == 2
    assert snapshot_mock.await_args_list[1].kwargs["window_end_utc"] == extended_horizon

    # 2. Stale current_horizon <= recompute_start_utc auto-recovers to default 24h horizon.
    stale_horizon = NOW + timedelta(minutes=15)
    default_horizon = NOW + timedelta(hours=24)
    rot_stale = _make_rot(horizon_end_utc=stale_horizon)
    snapshot_mock.reset_mock()
    sync_mock.reset_mock()
    snapshot_mock.return_value = RotationSchedulingSnapshot(rotation=rot_stale)
    stale_res = await recompute_running_rotation_locked(ctx=ctx, rotation_id=rot_id, now_utc=NOW)
    assert stale_res is not None
    assert stale_res.horizon_end_utc == default_horizon
    assert sync_mock.await_args.kwargs["horizon_end_utc"] == default_horizon

    # 3. target_recompute_start >= target_horizon short-circuits cleanly without crashing SchedulingRequest.
    rot_default = _make_rot(horizon_end_utc=default_horizon)
    snapshot_mock.return_value = RotationSchedulingSnapshot(rotation=rot_default)
    sync_mock.reset_mock()
    boundary_res = await recompute_running_rotation_locked(
        ctx=ctx,
        rotation_id=rot_id,
        now_utc=NOW,
        recompute_start_utc=default_horizon,
    )
    assert boundary_res is not None
    assert (boundary_res.deleted_count, boundary_res.updated_count, boundary_res.inserted_count) == (0, 0, 0)
    sync_mock.assert_not_awaited()

    # 4. Past/short extend_horizon_end_utc preserves current_horizon without failing snapshot validation.
    rot_short = _make_rot(horizon_end_utc=NOW + timedelta(hours=12))
    snapshot_mock.return_value = RotationSchedulingSnapshot(rotation=rot_short)
    past_extend_res = await recompute_running_rotation_locked(
        ctx=ctx,
        rotation_id=rot_id,
        now_utc=NOW,
        extend_horizon_end_utc=NOW - timedelta(minutes=30),
    )
    assert past_extend_res is not None
    assert past_extend_res.horizon_end_utc == NOW + timedelta(hours=12)

    # 5. Post-horizon unlocked shift (start_utc >= target_horizon) is not deleted when target_horizon < query_horizon,
    #    and a straddling unlocked auto shift produces RotationShiftEndUpdate.
    straddling_shift = RotationShift(
        id=uuid4(),
        rotation_id=rot_id,
        slot_id=slot_id,
        server_id=GUILD_ID,
        user_id=USER_2_ID,
        start_utc=NOW + timedelta(minutes=15),
        end_utc=NOW + timedelta(hours=2),
        source=RotationShiftSource.AUTO,
        checkin_status=RotationCheckinStatus.PENDING,
    )
    post_horizon_shift = RotationShift(
        id=uuid4(),
        rotation_id=rot_id,
        slot_id=slot_id,
        server_id=GUILD_ID,
        user_id=USER_2_ID,
        start_utc=NOW + timedelta(hours=12),
        end_utc=NOW + timedelta(hours=14),
        source=RotationShiftSource.AUTO,
        checkin_status=RotationCheckinStatus.PENDING,
    )
    snapshot_mock.return_value = RotationSchedulingSnapshot(
        rotation=rot_short,
        rotation_shifts=(straddling_shift, post_horizon_shift),
    )
    sync_mock.reset_mock()
    straddle_res = await recompute_running_rotation_locked(ctx=ctx, rotation_id=rot_id, now_utc=NOW)
    assert straddle_res is not None
    assert sync_mock.await_args.kwargs["delete_shift_ids"] == ()
    assert sync_mock.await_args.kwargs["end_updates"] == (
        RotationShiftEndUpdate(shift_id=straddling_shift.id, new_end_utc=NOW + timedelta(hours=12)),
    )

    # 6. sync_rotation_shifts returning None or raising RotationStatusConflictError returns None.
    sync_mock.return_value = None
    assert await recompute_running_rotation_locked(ctx=ctx, rotation_id=rot_id, now_utc=NOW) is None

    sync_mock.side_effect = RotationStatusConflictError(
        current_status=RotationStatus.STOPPED,
        expected_status=RotationStatus.RUNNING,
    )
    assert await recompute_running_rotation_locked(ctx=ctx, rotation_id=rot_id, now_utc=NOW) is None


async def test_recompute_rotation_if_running_locked_refresh_and_error_isolation(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    guild = make_guild_with_roles()
    ctx = RotationActionContext(bot=MagicMock(spec=discord.Client), guild_id=GUILD_ID, guild=guild, curr_time=NOW)
    stopped_rot = make_rotation(
        id=uuid4(),
        server_id=GUILD_ID,
        channel_id=CHANNEL_ID_1,
        leader_ids=(LEADER_ID,),
        status=RotationStatus.STOPPED,
    )
    running_rot = make_rotation(
        id=uuid4(),
        server_id=GUILD_ID,
        channel_id=CHANNEL_ID_1,
        leader_ids=(LEADER_ID,),
        status=RotationStatus.RUNNING,
    )
    refreshed_rot = make_rotation(
        id=running_rot.id,
        server_id=GUILD_ID,
        channel_id=CHANNEL_ID_1,
        leader_ids=(LEADER_ID,),
        status=RotationStatus.RUNNING,
        horizon_end_utc=NOW + timedelta(hours=25),
    )

    recompute_mock = AsyncMock(
        return_value=RecomputeRotationScheduleResult(
            rotation=refreshed_rot,
            horizon_end_utc=NOW + timedelta(hours=25),
            deleted_count=0,
            updated_count=0,
            inserted_count=1,
        )
    )
    monkeypatch.setattr(rotation_scheduling, "recompute_running_rotation_locked", recompute_mock)

    # Stopped rotation skips recompute and returns original object.
    assert await recompute_rotation_if_running_locked(ctx=ctx, rotation=stopped_rot, now_utc=NOW) is stopped_rot
    recompute_mock.assert_not_awaited()

    # Running rotation returns refreshed rotation from RecomputeRotationScheduleResult.
    result = await recompute_rotation_if_running_locked(ctx=ctx, rotation=running_rot, now_utc=NOW)
    assert result is refreshed_rot
    recompute_mock.assert_awaited_once_with(ctx=ctx, rotation_id=running_rot.id, now_utc=NOW)

    # None result falls back to original rotation.
    recompute_mock.reset_mock()
    recompute_mock.return_value = None
    assert await recompute_rotation_if_running_locked(ctx=ctx, rotation=running_rot, now_utc=NOW) is running_rot

    # Unexpected exception is logged and isolated so committed mutations still complete.
    recompute_mock.side_effect = RuntimeError("db glitch")
    with caplog.at_level(logging.ERROR, logger=rotation_scheduling.__name__):
        fallback = await recompute_rotation_if_running_locked(ctx=ctx, rotation=running_rot, now_utc=NOW)
    assert fallback is running_rot
    assert "Live schedule recompute failed after committed mutation" in caplog.text


async def test_live_recompute_wired_into_all_four_member_mutations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = InMemoryRotationDataStore(admin_role_ids=(ADMIN_ROLE_ID,))
    store.server_configs[GUILD_ID] = make_server_config(server_id=GUILD_ID, admin_role_ids=(ADMIN_ROLE_ID,))
    patch_rotation_data_layer(monkeypatch=monkeypatch, store=store)
    monkeypatch.setattr(rotation_members, "increment_metric", lambda **kwargs: None)
    monkeypatch.setattr(rotation_members, "schedule_classicrank_warmup", lambda **kwargs: None)

    recompute_calls: list[dict[str, object]] = []
    refreshed_horizon = NOW + timedelta(hours=26)

    async def _fake_recompute(
        *, ctx: RotationActionContext, rotation_id, now_utc: datetime, **kwargs: object
    ) -> RecomputeRotationScheduleResult | None:
        assert ctx.locks.is_locked(ctx.guild_id)
        recompute_calls.append({"rotation_id": rotation_id, "now_utc": now_utc})
        current = store.rotations.get(rotation_id)
        if current is None:
            return None
        updated_rot = make_rotation(
            id=current.id,
            server_id=current.server_id,
            channel_id=current.party.channel_id or CHANNEL_ID_1,
            leader_ids=tuple(current.party.leader_ids),
            members=tuple(current.party.members),
            status=current.status,
            horizon_end_utc=refreshed_horizon,
        )
        return RecomputeRotationScheduleResult(
            rotation=updated_rot,
            horizon_end_utc=refreshed_horizon,
            deleted_count=0,
            updated_count=0,
            inserted_count=1,
        )

    monkeypatch.setattr(rotation_scheduling, "recompute_running_rotation_locked", _fake_recompute)

    seed_eligible_user(store=store, user_id=USER_2_ID, character_name="JoinerTwo", curr_time=NOW)
    seed_eligible_user(store=store, user_id=USER_3_ID, character_name="AdderThree", curr_time=NOW)
    leader = make_member(user_id=LEADER_ID)
    m2 = make_member(user_id=USER_2_ID)
    m3 = make_member(user_id=USER_3_ID)
    m4 = make_member(user_id=USER_4_ID)  # lacks prerequisites -> ineligible for member add no-op
    guild = make_guild_with_roles(members=[leader, m2, m3, m4])
    ctx = GuildContext(guild_id=GUILD_ID, guild=guild, curr_time=NOW)

    for status, expect_recompute in ((RotationStatus.RUNNING, True), (RotationStatus.STOPPED, False)):
        rot_id = uuid4()
        rot = make_rotation(
            id=rot_id,
            server_id=GUILD_ID,
            channel_id=CHANNEL_ID_1,
            leader_ids=(LEADER_ID,),
            members=(make_party_member(party_id=rot_id, user_id=LEADER_ID, joined_at=NOW),),
            status=status,
        )
        store.rotations[rot_id] = rot
        expected_calls = [{"rotation_id": rot_id, "now_utc": NOW}] if expect_recompute else []

        # 1. join_server_rotation
        recompute_calls.clear()
        join_res = await join_server_rotation(ctx=ctx, actor=m2, rotation=RotationRef.by_id(rot_id))
        assert recompute_calls == expected_calls
        assert join_res.rotation.horizon_end_utc == (refreshed_horizon if expect_recompute else None)

        # 2. leave_server_rotation
        recompute_calls.clear()
        leave_res = await leave_server_rotation(ctx=ctx, actor=m2, rotation=RotationRef.by_id(rot_id))
        assert recompute_calls == expected_calls
        assert leave_res.rotation.horizon_end_utc == (refreshed_horizon if expect_recompute else None)

        # 3a. add_members_to_rotation with 0 eligible -> never calls recompute even when RUNNING
        recompute_calls.clear()
        await add_members_to_rotation(ctx=ctx, actor=leader, rotation=RotationRef.by_id(rot_id), targets=(m4,))
        assert recompute_calls == []

        # 3b. add_members_to_rotation with eligible added_user_ids -> calls recompute only when RUNNING
        recompute_calls.clear()
        add_res = await add_members_to_rotation(
            ctx=ctx, actor=leader, rotation=RotationRef.by_id(rot_id), targets=(m3,)
        )
        assert recompute_calls == expected_calls
        assert add_res.rotation.horizon_end_utc == (refreshed_horizon if expect_recompute else None)

        # 4. remove_member_from_rotation
        recompute_calls.clear()
        remove_res = await remove_member_from_rotation(
            ctx=ctx, actor=leader, rotation=RotationRef.by_id(rot_id), target=m3
        )
        assert recompute_calls == expected_calls
        assert remove_res.rotation.horizon_end_utc == (refreshed_horizon if expect_recompute else None)


async def test_live_recompute_wired_into_team_and_slot_mutations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    leader = make_member(user_id=LEADER_ID)
    m2 = make_member(user_id=USER_2_ID)
    guild = make_guild_with_roles(members=[leader, m2])
    ctx = GuildContext(guild_id=GUILD_ID, guild=guild, curr_time=NOW)

    recompute_calls: list[dict[str, object]] = []
    refreshed_horizon = NOW + timedelta(hours=26)

    async def _track_recompute(
        *, ctx: RotationActionContext, rotation_id, now_utc: datetime, **kwargs: object
    ) -> RecomputeRotationScheduleResult:
        assert ctx.locks.is_locked(ctx.guild_id)
        recompute_calls.append({"rotation_id": rotation_id, "now_utc": now_utc})
        refreshed_rot = make_rotation(
            id=rotation_id,
            server_id=GUILD_ID,
            channel_id=CHANNEL_ID_1,
            leader_ids=(LEADER_ID,),
            status=RotationStatus.RUNNING,
            horizon_end_utc=refreshed_horizon,
        )
        return RecomputeRotationScheduleResult(
            rotation=refreshed_rot,
            horizon_end_utc=refreshed_horizon,
            deleted_count=0,
            updated_count=0,
            inserted_count=1,
        )

    monkeypatch.setattr(rotation_scheduling, "recompute_running_rotation_locked", _track_recompute)

    for status, expect_recompute in ((RotationStatus.RUNNING, True), (RotationStatus.STOPPED, False)):
        rot_id = uuid4()
        team1_id = uuid4()
        team2_id = uuid4()
        slot1 = RotationSlot(id=uuid4(), team_id=team1_id, name="Main", sort_order=1, created_at=NOW, updated_at=NOW)
        slot2 = RotationSlot(id=uuid4(), team_id=team2_id, name="Side", sort_order=1, created_at=NOW, updated_at=NOW)
        team1 = make_rotation_team(id=team1_id, rotation_id=rot_id, name="Team 1", sort_order=1, slots=(slot1,))
        team2 = make_rotation_team(id=team2_id, rotation_id=rot_id, name="Team 2", sort_order=2, slots=(slot2,))
        empty_team = make_rotation_team(id=uuid4(), rotation_id=rot_id, name="Empty", sort_order=3, slots=())
        rot = make_rotation(
            id=rot_id,
            server_id=GUILD_ID,
            channel_id=CHANNEL_ID_1,
            leader_ids=(LEADER_ID,),
            status=status,
            teams=(team1, team2, empty_team),
        )
        expected_calls = [{"rotation_id": rot_id, "now_utc": NOW}] if expect_recompute else []

        # 5a. delete_rotation_team with deleted_slot_count == 0 -> skips recompute even when RUNNING
        monkeypatch.setattr(rotation_teams, "load_rotation", AsyncMock(return_value=rot))
        monkeypatch.setattr(rotation_teams, "ensure_rotation_leader_or_admin", AsyncMock())
        monkeypatch.setattr(
            rotation_teams,
            "delete_rotation_team_record",
            AsyncMock(
                return_value=DeleteRotationTeamResult(rotation=rot, deleted_team=empty_team, deleted_slot_count=0)
            ),
        )
        recompute_calls.clear()
        await delete_rotation_team(ctx=ctx, actor=leader, rotation=RotationRef.by_id(rot_id), team_id=empty_team.id)
        assert recompute_calls == []

        # 5b. delete_rotation_team with deleted_slot_count > 0 -> invokes recompute only when RUNNING
        monkeypatch.setattr(
            rotation_teams,
            "delete_rotation_team_record",
            AsyncMock(return_value=DeleteRotationTeamResult(rotation=rot, deleted_team=team2, deleted_slot_count=1)),
        )
        recompute_calls.clear()
        del_team_res = await delete_rotation_team(
            ctx=ctx, actor=leader, rotation=RotationRef.by_id(rot_id), team_id=team2.id
        )
        assert recompute_calls == expected_calls
        assert del_team_res.rotation.horizon_end_utc == (refreshed_horizon if expect_recompute else None)

        # 6. add_rotation_slot -> invokes recompute only when RUNNING
        monkeypatch.setattr(rotation_slots, "load_rotation", AsyncMock(return_value=rot))
        monkeypatch.setattr(rotation_slots, "ensure_rotation_leader_or_admin", AsyncMock())
        new_slot = RotationSlot(
            id=uuid4(), team_id=team1_id, name="Added", sort_order=2, created_at=NOW, updated_at=NOW
        )
        monkeypatch.setattr(
            rotation_slots,
            "create_rotation_slot",
            AsyncMock(return_value=CreateRotationSlotResult(rotation=rot, team=team1, slot=new_slot)),
        )
        recompute_calls.clear()
        add_slot_res = await add_rotation_slot(
            ctx=ctx, actor=leader, rotation=RotationRef.by_id(rot_id), name="Added", team="Team 1"
        )
        assert recompute_calls == expected_calls
        assert add_slot_res.rotation.horizon_end_utc == (refreshed_horizon if expect_recompute else None)

        # 7. delete_rotation_slot -> invokes recompute only when RUNNING
        monkeypatch.setattr(
            rotation_slots,
            "delete_rotation_slot_record",
            AsyncMock(return_value=DeleteRotationSlotResult(rotation=rot, team=team1, deleted_slot=slot1)),
        )
        recompute_calls.clear()
        del_slot_res = await delete_rotation_slot(
            ctx=ctx, actor=leader, rotation=RotationRef.by_id(rot_id), slot_id=slot1.id
        )
        assert recompute_calls == expected_calls
        assert del_slot_res.rotation.horizon_end_utc == (refreshed_horizon if expect_recompute else None)

        # 8a. update_slot_priorities unchanged (same set in different order) -> skips recompute even when RUNNING
        monkeypatch.setattr(
            rotation_slots,
            "set_rotation_slot_priorities",
            AsyncMock(
                return_value=SetRotationSlotPrioritiesResult(
                    rotation=rot,
                    slot=slot1,
                    priority_user_ids=(USER_2_ID, LEADER_ID),
                    previous_priority_user_ids=(LEADER_ID, USER_2_ID),
                )
            ),
        )
        recompute_calls.clear()
        await update_slot_priorities(
            ctx=ctx,
            actor=leader,
            rotation=RotationRef.by_id(rot_id),
            slot_id=slot1.id,
            user_ids=(USER_2_ID, LEADER_ID),
        )
        assert recompute_calls == []

        # 8b. update_slot_priorities changed -> invokes recompute only when RUNNING
        monkeypatch.setattr(
            rotation_slots,
            "set_rotation_slot_priorities",
            AsyncMock(
                return_value=SetRotationSlotPrioritiesResult(
                    rotation=rot,
                    slot=slot1,
                    priority_user_ids=(USER_2_ID,),
                    previous_priority_user_ids=(),
                )
            ),
        )
        recompute_calls.clear()
        prio_res = await update_slot_priorities(
            ctx=ctx,
            actor=leader,
            rotation=RotationRef.by_id(rot_id),
            slot_id=slot1.id,
            user_ids=(USER_2_ID,),
        )
        assert recompute_calls == expected_calls
        assert prio_res.rotation.horizon_end_utc == (refreshed_horizon if expect_recompute else None)


def test_resolve_rotation_effective_horizon_end_and_member_restriction_fallback() -> None:
    default_horizon = NOW + timedelta(hours=24)
    active_horizon = NOW + timedelta(hours=18)
    stale_horizon = NOW + timedelta(minutes=15)

    assert resolve_rotation_effective_horizon_end(current_horizon=None, now_utc=NOW) == default_horizon
    assert resolve_rotation_effective_horizon_end(current_horizon=stale_horizon, now_utc=NOW) == default_horizon
    assert resolve_rotation_effective_horizon_end(current_horizon=active_horizon, now_utc=NOW) == active_horizon

    unchunked_guild = make_guild_with_roles(guild_id=GUILD_ID, members=[])
    unchunked_guild.chunked = False
    state = ServerEligibilityState(
        guild=unchunked_guild,
        is_guild_chunked=False,
        active_timeouts={},
        blocked_role_ids=frozenset({BLOCKED_ROLE_ID}),
    )
    assert state.check_restriction(user_id=USER_2_ID) is None
    assert (
        state.check_restriction(
            user_id=USER_2_ID,
            member=make_member(user_id=USER_2_ID, role_ids=(BLOCKED_ROLE_ID,)),
        )
        == "restricted"
    )


async def test_recompute_result_has_changes_and_preloaded_eligibility(monkeypatch: pytest.MonkeyPatch) -> None:
    rot = make_rotation(id=uuid4(), server_id=GUILD_ID, channel_id=CHANNEL_ID_1, status=RotationStatus.RUNNING)
    noop = RecomputeRotationScheduleResult(
        rotation=rot,
        horizon_end_utc=NOW + timedelta(hours=24),
        deleted_count=0,
        updated_count=0,
        inserted_count=0,
    )
    assert noop.horizon_extended is False
    assert noop.has_changes is False

    horizon_only = RecomputeRotationScheduleResult(
        rotation=rot,
        horizon_end_utc=NOW + timedelta(hours=24),
        deleted_count=0,
        updated_count=0,
        inserted_count=0,
        horizon_extended=True,
    )
    assert horizon_only.has_changes is True

    team = make_rotation_team(rotation_id=rot.id, name="Team 1", sort_order=1)
    slot = RotationSlot(id=uuid4(), rotation_id=rot.id, team_id=team.id, name="Top", sort_order=1)
    team.slots = [slot]
    rot.teams = [team]
    rot.horizon_end_utc = NOW + timedelta(hours=24)

    preloaded = rotation_scheduling.ServerEligibilityState(
        guild=None,
        is_guild_chunked=False,
        active_timeouts={},
        blocked_role_ids=frozenset(),
    )
    load_candidates_mock = AsyncMock(return_value=())
    monkeypatch.setattr(rotation_scheduling, "load_engine_candidates", load_candidates_mock)
    monkeypatch.setattr(
        rotation_scheduling,
        "get_rotation_scheduling_snapshot",
        AsyncMock(
            return_value=RotationSchedulingSnapshot(
                rotation=rot,
                rotation_shifts=(),
                other_running_server_shifts=(),
                opt_outs=(),
            )
        ),
    )

    ctx = RotationActionContext(guild_id=GUILD_ID, bot=MagicMock())
    res = await recompute_running_rotation_locked(
        ctx=ctx,
        rotation_id=rot.id,
        now_utc=NOW,
        eligibility=preloaded,
    )

    assert res is not None
    assert res.has_changes is False
    assert load_candidates_mock.await_args.kwargs["eligibility"] is preloaded
