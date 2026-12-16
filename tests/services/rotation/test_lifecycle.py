import logging
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import discord
import pytest

from data.availability.constants import AvailabilityOverrideMode
from data.availability.types import AvailabilityOverride, OverrideAvailabilityWindow, WeeklyAvailabilityWindow
from data.classicrank.models import ClassicRankCharacterRecord
from data.common.errors import RotationNoSlotsError, RotationStatusConflictError
from data.metrics.constants import MetricName, MetricUserType
from data.party.constants import PartyMembershipType
from data.rotation.constants import (
    RotationCheckinStatus,
    RotationShiftSource,
    RotationStatus,
)
from data.rotation.models import Rotation, RotationShift, RotationSlot
from data.rotation.types import (
    RotationSchedulingSnapshot,
    RotationShiftWrite,
    StartRotationResult,
    StopRotationResult,
)
from data.timeout.models import UserTimeout
from services.availability import projection as availability_projection
from services.rotation import lifecycle as rotation_lifecycle
from services.rotation import scheduling as rotation_scheduling
from services.rotation.errors import RotationError, RotationErrorCode
from services.rotation.lifecycle import (
    auto_stop_unreachable_rotation,
    is_unreachable_channel_error,
    start_server_rotation,
    stop_server_rotation,
)
from services.rotation.types import RotationActionContext, RotationPrerequisiteFailure, RotationRef
from tests.factories import (
    make_party_member,
    make_rotation,
    make_rotation_team,
    make_server_config,
)
from tests.services.rotation.helpers import (
    ADMIN_ID,
    ADMIN_ROLE_ID,
    CHANNEL_ID_1,
    DEPARTED_ID,
    GUILD_ID,
    LEADER_ID,
    USER_2_ID,
    USER_3_ID,
    USER_4_ID,
    InMemoryRotationDataStore,
    make_guild_with_roles,
    make_member,
    make_text_channel,
    make_thread_channel,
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
USER_8_ID = 200000000000000008
USER_9_ID = 200000000000000009


class _StartStopDataHarness:
    """In-memory data-layer stub for start, stop, and auto-stop scheduling tests."""

    def __init__(self, *, store: InMemoryRotationDataStore, now_utc: datetime = NOW) -> None:
        self.store = store
        self.now_utc = now_utc
        self.other_server_shifts: list[RotationShift] = []
        self.historical_shifts: list[RotationShift] = []
        self.active_timeouts: dict[int, UserTimeout] = {}
        self.start_calls: list[dict[str, object]] = []
        self.stop_calls: list[dict[str, object]] = []
        self.start_exception: Exception | None = None
        self.stop_exception: Exception | None = None
        self.stop_result_override: StopRotationResult | None = None
        self.missing_stop_result: bool = False

    async def get_cached_server_timeouts(self, *, server_id: int, curr_time: datetime) -> dict[int, UserTimeout]:
        del server_id, curr_time
        return self.active_timeouts

    async def get_scheduling_snapshot(
        self,
        *,
        rotation_id: UUID,
        server_id: int,
        window_start_utc: datetime,
        window_end_utc: datetime,
        history_start_utc: datetime,
        probe_end_utc: datetime | None = None,
    ) -> RotationSchedulingSnapshot | None:
        del window_start_utc, window_end_utc, history_start_utc, probe_end_utc
        rotation = await self.store.get_rotation(server_id=server_id, rotation_id=rotation_id)
        if rotation is None:
            return None
        return RotationSchedulingSnapshot(
            rotation=rotation,
            rotation_shifts=tuple(self.historical_shifts),
            other_running_server_shifts=tuple(self.other_server_shifts),
            opt_outs=(),
        )

    async def start_rotation_schedule(
        self,
        *,
        rotation_id: UUID,
        server_id: int,
        started_at: datetime,
        horizon_end_utc: datetime,
        new_shifts: tuple[RotationShiftWrite, ...] = (),
    ) -> StartRotationResult | None:
        self.start_calls.append(
            {
                "rotation_id": rotation_id,
                "server_id": server_id,
                "started_at": started_at,
                "horizon_end_utc": horizon_end_utc,
                "new_shifts": list(new_shifts),
            }
        )
        if self.start_exception is not None:
            raise self.start_exception

        rot = self.store.rotations.get(UUID(str(rotation_id)))
        if rot is None or rot.server_id != int(server_id):
            return None

        cleared_slot_ids: list[UUID] = []
        for team in rot.teams:
            for slot in team.slots:
                if slot.seeded_user_id is not None or slot.seeded_duration_seconds is not None:
                    cleared_slot_ids.append(slot.id)
                    slot.seeded_user_id = None
                    slot.seeded_duration_seconds = None

        rot.status = RotationStatus.RUNNING
        rot.started_at = started_at
        rot.horizon_end_utc = horizon_end_utc
        rot.sticky_message_id = None

        inserted = tuple(
            RotationShift(
                id=uuid4(),
                rotation_id=rot.id,
                server_id=rot.server_id,
                slot_id=write.slot_id,
                user_id=write.user_id,
                start_utc=write.start_utc,
                end_utc=write.end_utc,
                source=write.source,
                checkin_status=write.checkin_status,
                created_at=started_at,
                updated_at=started_at,
            )
            for write in new_shifts
        )
        return StartRotationResult(
            rotation=rot,
            cleared_seed_slot_ids=tuple(cleared_slot_ids),
            inserted_shifts=inserted,
        )

    async def stop_rotation_schedule(
        self,
        *,
        rotation_id: UUID,
        server_id: int,
        curr_time: datetime,
        allow_already_stopped: bool = False,
    ) -> StopRotationResult | None:
        self.stop_calls.append(
            {
                "rotation_id": rotation_id,
                "server_id": server_id,
                "curr_time": curr_time,
                "allow_already_stopped": allow_already_stopped,
            }
        )
        if self.stop_exception is not None:
            raise self.stop_exception
        if self.missing_stop_result:
            return None
        if self.stop_result_override is not None:
            return self.stop_result_override

        rot = self.store.rotations.get(UUID(str(rotation_id)))
        if rot is None or rot.server_id != int(server_id):
            return None

        was_running = rot.status is RotationStatus.RUNNING
        if not was_running and not allow_already_stopped:
            raise RotationStatusConflictError(
                current_status=rot.status,
                expected_status=RotationStatus.RUNNING,
            )

        previous_sticky = rot.sticky_message_id
        if was_running:
            rot.status = RotationStatus.STOPPED
            rot.horizon_end_utc = None
            rot.sticky_message_id = None
        return StopRotationResult(
            rotation=rot,
            was_running=was_running,
            truncated_shift_count=1 if was_running else 0,
            deleted_future_shift_count=4 if was_running else 0,
            cancelled_fill_request_ids=(uuid4(),) if was_running else (),
            deleted_opt_out_count=2 if was_running else 0,
            previous_sticky_message_id=previous_sticky if was_running else None,
        )


def _patch_start_stop_deps(
    *,
    monkeypatch: pytest.MonkeyPatch,
    harness: _StartStopDataHarness,
) -> tuple[list[dict[str, object]], AsyncMock]:
    store = harness.store
    patch_rotation_data_layer(monkeypatch=monkeypatch, store=store)
    monkeypatch.setattr(rotation_scheduling, "get_cached_server_timeouts", harness.get_cached_server_timeouts)
    monkeypatch.setattr(rotation_scheduling, "get_cached_server_config", store.get_server_config)
    monkeypatch.setattr(rotation_scheduling, "get_first_user_characters", store.get_first_user_characters)
    monkeypatch.setattr(rotation_lifecycle, "get_first_user_characters", store.get_first_user_characters)
    monkeypatch.setattr(availability_projection, "get_users_availability", store.get_users_availability)
    monkeypatch.setattr(rotation_lifecycle, "get_rotation_scheduling_snapshot", harness.get_scheduling_snapshot)
    monkeypatch.setattr(rotation_lifecycle, "start_rotation_schedule", harness.start_rotation_schedule)
    monkeypatch.setattr(rotation_lifecycle, "stop_rotation_schedule", harness.stop_rotation_schedule)

    metrics: list[dict[str, object]] = []
    monkeypatch.setattr(
        rotation_lifecycle,
        "increment_metric",
        lambda **kwargs: metrics.append(kwargs),
    )

    display_names_mock = AsyncMock(
        side_effect=lambda *, guild, bot, user_ids, existing=None: {str(uid): f"Name {uid}" for uid in user_ids}
    )
    monkeypatch.setattr(rotation_lifecycle, "resolve_display_names", display_names_mock)
    return metrics, display_names_mock


def _make_http_exception(*, cls: type[discord.HTTPException], status: int, code: int) -> discord.HTTPException:
    response = MagicMock()
    response.status = status
    response.reason = "Error"
    return cls(response, {"code": code, "message": "Discord API error"})


def test_is_unreachable_channel_error_matrix() -> None:
    assert is_unreachable_channel_error(
        exc=_make_http_exception(cls=discord.NotFound, status=404, code=10003),
    )
    assert is_unreachable_channel_error(
        exc=_make_http_exception(cls=discord.Forbidden, status=403, code=50001),
    )
    assert is_unreachable_channel_error(
        exc=_make_http_exception(cls=discord.Forbidden, status=403, code=50013),
    )
    assert is_unreachable_channel_error(
        exc=_make_http_exception(cls=discord.HTTPException, status=400, code=50083),
    )

    # Non-channel Discord HTTP errors and generic exceptions must not trigger auto-stop.
    assert not is_unreachable_channel_error(
        exc=_make_http_exception(cls=discord.NotFound, status=404, code=10008),
    )
    assert not is_unreachable_channel_error(
        exc=_make_http_exception(cls=discord.Forbidden, status=403, code=50007),
    )
    assert not is_unreachable_channel_error(
        exc=_make_http_exception(cls=discord.HTTPException, status=500, code=0),
    )
    assert not is_unreachable_channel_error(
        exc=_make_http_exception(cls=discord.HTTPException, status=429, code=0),
    )
    assert not is_unreachable_channel_error(exc=RuntimeError("network glitch"))


def _make_slot(
    *,
    team_id: UUID,
    name: str,
    sort_order: int,
    seeded_user_id: int | None = None,
    seeded_duration_seconds: int | None = None,
) -> RotationSlot:
    return RotationSlot(
        id=uuid4(),
        team_id=team_id,
        name=name,
        sort_order=sort_order,
        seeded_user_id=seeded_user_id,
        seeded_duration_seconds=seeded_duration_seconds,
        created_at=NOW,
        updated_at=NOW,
    )


def _make_ctx(
    *,
    guild: discord.Guild,
    bot: MagicMock | None = None,
    curr_time: datetime = NOW,
) -> RotationActionContext:
    resolved_bot = bot if bot is not None else MagicMock(spec=discord.Client)
    if bot is None:
        resolved_bot.get_guild = MagicMock(return_value=guild)
        resolved_bot.fetch_channel = AsyncMock(side_effect=AssertionError("unexpected fetch_channel"))
    return RotationActionContext(
        bot=resolved_bot,
        guild_id=GUILD_ID,
        guild=guild,
        locks=KeyedAsyncLock(),
        curr_time=curr_time,
    )


def _make_stopped_rotation(
    *,
    status: RotationStatus = RotationStatus.STOPPED,
    slots_per_team: tuple[int, ...] = (1,),
    member_ids: tuple[int, ...] = (LEADER_ID, USER_2_ID),
) -> Rotation:
    rot_id = uuid4()
    teams = []
    for team_idx, slot_count in enumerate(slots_per_team):
        team_id = uuid4()
        slots = [
            _make_slot(team_id=team_id, name=f"Slot {team_idx + 1}-{slot_idx + 1}", sort_order=slot_idx)
            for slot_idx in range(slot_count)
        ]
        teams.append(
            make_rotation_team(
                id=team_id,
                rotation_id=rot_id,
                name=f"Team {team_idx + 1}",
                sort_order=team_idx,
                slots=slots,
                created_at=NOW,
                updated_at=NOW,
            )
        )
    members = tuple(
        make_party_member(party_id=rot_id, user_id=uid, joined_at=NOW - timedelta(days=5)) for uid in member_ids
    )
    return make_rotation(
        id=rot_id,
        server_id=GUILD_ID,
        name="Alpha Boss",
        alias="alpha",
        channel_id=CHANNEL_ID_1,
        leader_ids=(LEADER_ID,),
        members=members,
        status=status,
        horizon_end_utc=(NOW + timedelta(hours=24)) if status is RotationStatus.RUNNING else None,
        started_at=(NOW - timedelta(hours=1)) if status is RotationStatus.RUNNING else None,
        sticky_message_id=987654321 if status is RotationStatus.RUNNING else None,
        teams=teams,
        created_at=NOW - timedelta(days=5),
        updated_at=NOW,
    )


async def test_start_server_rotation_preconditions_and_channel_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    store = InMemoryRotationDataStore(admin_role_ids=(ADMIN_ROLE_ID,))
    store.server_configs[GUILD_ID] = make_server_config(server_id=GUILD_ID, admin_role_ids=(ADMIN_ROLE_ID,))
    harness = _StartStopDataHarness(store=store)
    _patch_start_stop_deps(monkeypatch=monkeypatch, harness=harness)

    channel = make_text_channel(channel_id=CHANNEL_ID_1)
    members = [
        make_member(user_id=LEADER_ID),
        make_member(user_id=USER_2_ID),
    ]
    guild = make_guild_with_roles(members=members, channels=(channel,))
    guild.chunked = True
    ctx = _make_ctx(guild=guild)

    # Non-leader non-admin rejected cleanly.
    rot = _make_stopped_rotation()
    store.rotations[rot.id] = rot
    with pytest.raises(RotationError) as denied:
        await start_server_rotation(ctx=ctx, actor=members[1], rotation=RotationRef.by_alias("alpha"))
    assert denied.value.code is RotationErrorCode.PERMISSION_DENIED

    # No teams configured -> NO_TEAMS_CONFIGURED.
    rot_no_teams = _make_stopped_rotation(slots_per_team=())
    store.rotations[rot_no_teams.id] = rot_no_teams
    with pytest.raises(RotationError) as no_teams:
        await start_server_rotation(ctx=ctx, actor=members[0], rotation=RotationRef.by_id(rot_no_teams.id))
    assert no_teams.value.code is RotationErrorCode.NO_TEAMS_CONFIGURED

    # Teams exist but 0 total slots -> NO_SLOTS_CONFIGURED.
    rot_no_slots = _make_stopped_rotation(slots_per_team=(0,))
    store.rotations[rot_no_slots.id] = rot_no_slots
    with pytest.raises(RotationError) as no_slots:
        await start_server_rotation(ctx=ctx, actor=members[0], rotation=RotationRef.by_id(rot_no_slots.id))
    assert no_slots.value.code is RotationErrorCode.NO_SLOTS_CONFIGURED

    # Already running -> ALREADY_RUNNING.
    rot_running = _make_stopped_rotation(status=RotationStatus.RUNNING)
    store.rotations[rot_running.id] = rot_running
    with pytest.raises(RotationError) as running_err:
        await start_server_rotation(ctx=ctx, actor=members[0], rotation=RotationRef.by_id(rot_running.id))
    assert running_err.value.code is RotationErrorCode.ALREADY_RUNNING

    # Locked thread -> CHANNEL_LOCKED.
    locked_thread = make_thread_channel(channel_id=CHANNEL_ID_1, archived=False, locked=True)
    guild_locked = make_guild_with_roles(members=members, channels=(locked_thread,))
    guild_locked.chunked = True
    with pytest.raises(RotationError) as locked_err:
        await start_server_rotation(
            ctx=_make_ctx(guild=guild_locked),
            actor=members[0],
            rotation=RotationRef.by_id(rot.id),
        )
    assert locked_err.value.code is RotationErrorCode.CHANNEL_LOCKED

    # Missing view/send permissions -> CHANNEL_MISSING_PERMISSIONS.
    restricted_channel = make_text_channel(channel_id=CHANNEL_ID_1, send_messages=False)
    guild_no_perms = make_guild_with_roles(members=members, channels=(restricted_channel,))
    guild_no_perms.chunked = True
    with pytest.raises(RotationError) as perms_err:
        await start_server_rotation(
            ctx=_make_ctx(guild=guild_no_perms),
            actor=members[0],
            rotation=RotationRef.by_id(rot.id),
        )
    assert perms_err.value.code is RotationErrorCode.CHANNEL_MISSING_PERMISSIONS

    # Uncached archived unlocked thread resolves via bot.fetch_channel fallback outside the server lock and starts!
    archived_thread = make_thread_channel(channel_id=CHANNEL_ID_1, archived=True, locked=False)
    seed_eligible_user(
        store=store,
        user_id=USER_2_ID,
        character_name="ThreadRunner",
        curr_time=NOW,
        timezone="UTC",
        weekly_windows=ALL_DAY_UTC,
    )
    guild_uncached = make_guild_with_roles(members=members, channels=())
    guild_uncached.chunked = True
    ctx_uncached = _make_ctx(guild=guild_uncached)
    fetch_lock_states: list[bool] = []

    async def _fetch_archived_thread(channel_id: int) -> discord.Thread:
        fetch_lock_states.append(ctx_uncached.locks.is_locked(GUILD_ID))
        assert channel_id == CHANNEL_ID_1
        return archived_thread

    ctx_uncached.bot.fetch_channel = AsyncMock(side_effect=_fetch_archived_thread)
    outcome = await start_server_rotation(
        ctx=ctx_uncached,
        actor=members[0],
        rotation=RotationRef.by_id(rot.id),
    )
    ctx_uncached.bot.fetch_channel.assert_awaited_once_with(CHANNEL_ID_1)
    assert fetch_lock_states == [False]
    assert outcome.rotation.status is RotationStatus.RUNNING


async def test_start_server_rotation_revalidates_moved_channel_outside_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = InMemoryRotationDataStore(admin_role_ids=(ADMIN_ROLE_ID,))
    store.server_configs[GUILD_ID] = make_server_config(server_id=GUILD_ID, admin_role_ids=(ADMIN_ROLE_ID,))
    harness = _StartStopDataHarness(store=store)
    _patch_start_stop_deps(monkeypatch=monkeypatch, harness=harness)

    moved_channel_id = CHANNEL_ID_1 + 100
    rot = _make_stopped_rotation()
    store.rotations[rot.id] = rot

    members = [make_member(user_id=LEADER_ID), make_member(user_id=USER_2_ID)]
    seed_eligible_user(
        store=store,
        user_id=USER_2_ID,
        character_name="Runner",
        curr_time=NOW,
        timezone="UTC",
        weekly_windows=ALL_DAY_UTC,
    )
    guild = make_guild_with_roles(members=members, channels=())
    guild.chunked = True
    ctx = _make_ctx(guild=guild)

    # Simulate the bound channel changing between the pre-lock load_rotation and the locked snapshot read.
    orig_get_snapshot = harness.get_scheduling_snapshot
    moved_once = False

    async def _moving_snapshot(**kwargs: object) -> RotationSchedulingSnapshot | None:
        nonlocal moved_once
        if not moved_once:
            moved_once = True
            rot.party.channel_id = moved_channel_id
        return await orig_get_snapshot(**kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(rotation_lifecycle, "get_rotation_scheduling_snapshot", _moving_snapshot)

    fetched_channels: list[tuple[int, bool]] = []
    threads = {
        CHANNEL_ID_1: make_thread_channel(channel_id=CHANNEL_ID_1, archived=True, locked=False),
        moved_channel_id: make_thread_channel(channel_id=moved_channel_id, archived=True, locked=False),
    }

    async def _track_fetch(channel_id: int) -> discord.Thread:
        fetched_channels.append((channel_id, ctx.locks.is_locked(GUILD_ID)))
        return threads[channel_id]

    ctx.bot.fetch_channel = AsyncMock(side_effect=_track_fetch)

    outcome = await start_server_rotation(
        ctx=ctx,
        actor=members[0],
        rotation=RotationRef.by_id(rot.id),
    )

    assert fetched_channels == [(CHANNEL_ID_1, False), (moved_channel_id, False)]
    assert outcome.rotation.status is RotationStatus.RUNNING


async def test_start_server_rotation_seeds_auto_fill_mentions_and_names_outside_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = InMemoryRotationDataStore(admin_role_ids=(ADMIN_ROLE_ID,))
    store.server_configs[GUILD_ID] = make_server_config(server_id=GUILD_ID, admin_role_ids=(ADMIN_ROLE_ID,))
    harness = _StartStopDataHarness(store=store)
    metrics, _ = _patch_start_stop_deps(monkeypatch=monkeypatch, harness=harness)

    rot = _make_stopped_rotation(
        slots_per_team=(4,),
        member_ids=(LEADER_ID, USER_2_ID, USER_3_ID, USER_4_ID),
    )
    # Slot 0: Alice seeded for 2h explicit.
    rot.teams[0].slots[0].seeded_user_id = USER_2_ID
    rot.teams[0].slots[0].seeded_duration_seconds = 7200
    # Slot 1: Bob seeded with no explicit duration (continuous avail [12:00, 16:00) -> 4h).
    rot.teams[0].slots[1].seeded_user_id = USER_3_ID
    rot.teams[0].slots[1].seeded_duration_seconds = None
    # Slot 2: Unseeded, Charlie available at NOW -> auto-filled at T-0.
    # Slot 3: Unseeded, nobody left at NOW -> OPEN.
    store.rotations[rot.id] = rot

    seed_eligible_user(
        store=store,
        user_id=USER_2_ID,
        character_name="Alice",
        curr_time=NOW,
        timezone="UTC",
        weekly_windows=ALL_DAY_UTC,
    )
    # Bob available 12:00..16:00 UTC today (Tuesday = day_of_week=1 for 2026-12-15).
    seed_eligible_user(
        store=store,
        user_id=USER_3_ID,
        character_name="Bob",
        curr_time=NOW,
        timezone="UTC",
        weekly_windows=(WeeklyAvailabilityWindow(day_of_week=1, start_minute=720, end_minute=960),),
    )
    seed_eligible_user(
        store=store,
        user_id=USER_4_ID,
        character_name="Charlie",
        curr_time=NOW,
        timezone="UTC",
        weekly_windows=(WeeklyAvailabilityWindow(day_of_week=1, start_minute=720, end_minute=900),),
    )

    members = [
        make_member(user_id=LEADER_ID),
        make_member(user_id=USER_2_ID),
        make_member(user_id=USER_3_ID),
        make_member(user_id=USER_4_ID),
    ]
    channel = make_text_channel(channel_id=CHANNEL_ID_1)
    guild = make_guild_with_roles(members=members, channels=(channel,))
    guild.chunked = True
    ctx = _make_ctx(guild=guild)

    lock_states_during_name_lookup: list[bool] = []

    async def _track_lock_resolve_names(**kwargs: object) -> dict[str, str]:
        lock_states_during_name_lookup.append(ctx.locks.is_locked(GUILD_ID))
        user_ids: tuple[int, ...] = kwargs["user_ids"]  # type: ignore[assignment]
        return {str(uid): f"Display {uid}" for uid in user_ids}

    monkeypatch.setattr(rotation_lifecycle, "resolve_display_names", _track_lock_resolve_names)

    outcome = await start_server_rotation(ctx=ctx, actor=members[0], rotation=RotationRef.by_alias("alpha"))

    assert outcome.started_at == NOW
    assert outcome.horizon_end_utc == NOW + timedelta(hours=24)
    assert outcome.skipped_seeds == ()
    assert lock_states_during_name_lookup == [False]
    assert outcome.rotation.status is RotationStatus.RUNNING
    assert all(
        slot.seeded_user_id is None and slot.seeded_duration_seconds is None for slot in outcome.rotation.teams[0].slots
    )

    assignments = outcome.initial_assignments
    assert len(assignments) == 4
    # Slot 0: Alice seeded 2h
    assert assignments[0].user_id == USER_2_ID
    assert assignments[0].start_utc == NOW
    assert assignments[0].end_utc == NOW + timedelta(hours=2)
    assert assignments[0].was_seeded is True
    assert assignments[0].is_imminent is False
    # Slot 1: Bob seeded over continuous avail 4h
    assert assignments[1].user_id == USER_3_ID
    assert assignments[1].start_utc == NOW
    assert assignments[1].end_utc == NOW + timedelta(hours=4)
    assert assignments[1].was_seeded is True
    assert assignments[1].is_imminent is False
    # Slot 2: Charlie auto-filled at T-0
    assert assignments[2].user_id == USER_4_ID
    assert assignments[2].start_utc == NOW
    assert assignments[2].was_seeded is False
    assert assignments[2].is_imminent is False
    # Slot 3: OPEN
    assert assignments[3].user_id is None
    assert assignments[3].start_utc is None
    assert assignments[3].was_seeded is False

    assert outcome.mention_user_ids == (USER_2_ID, USER_3_ID, USER_4_ID)
    assert outcome.display_names == {
        str(USER_2_ID): f"Display {USER_2_ID}",
        str(USER_3_ID): f"Display {USER_3_ID}",
        str(USER_4_ID): f"Display {USER_4_ID}",
    }

    written_manual = [
        write
        for write in harness.start_calls[0]["new_shifts"]  # type: ignore[attr-defined]
        if write.source is RotationShiftSource.MANUAL
    ]
    assert len(written_manual) == 2
    assert all(write.checkin_status is RotationCheckinStatus.NOT_REQUIRED for write in written_manual)

    assert len(metrics) == 1
    assert metrics[0]["metric_key"] == MetricName.ROTATION_STARTED
    assert metrics[0]["server_id"] == GUILD_ID


async def test_start_server_rotation_midblock_18h_clamp_off_schedule_fallback_and_imminent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mid_now = datetime(2026, 12, 15, 12, 25, 0, tzinfo=UTC)
    store = InMemoryRotationDataStore(admin_role_ids=(ADMIN_ROLE_ID,))
    store.server_configs[GUILD_ID] = make_server_config(server_id=GUILD_ID, admin_role_ids=(ADMIN_ROLE_ID,))
    harness = _StartStopDataHarness(store=store, now_utc=mid_now)
    _patch_start_stop_deps(monkeypatch=monkeypatch, harness=harness)

    rot = _make_stopped_rotation(
        slots_per_team=(3,),
        member_ids=(LEADER_ID, USER_2_ID, USER_3_ID, USER_4_ID),
    )
    # Slot 0: explicit 20h duration mid-block -> clamped to floor_30m(12:25 + 18h) = next day 06:00 UTC.
    rot.teams[0].slots[0].seeded_user_id = USER_2_ID
    rot.teams[0].slots[0].seeded_duration_seconds = 20 * 3600
    # Slot 1: no duration, off-schedule at 12:25 -> fallback round_nearest_30m(12:25 + 1h) = 13:30 UTC.
    rot.teams[0].slots[1].seeded_user_id = USER_3_ID
    rot.teams[0].slots[1].seeded_duration_seconds = None
    # Slot 2: unseeded, USER_4 available starting at 12:30 (< 10m imminent!) -> auto NOT_REQUIRED & mentioned.
    store.rotations[rot.id] = rot

    seed_eligible_user(
        store=store,
        user_id=USER_2_ID,
        character_name="Alice",
        curr_time=mid_now,
        timezone="UTC",
        weekly_windows=ALL_DAY_UTC,
    )
    # Off-schedule at 12:25 (only available 18:00..22:00 UTC on Tuesday).
    seed_eligible_user(
        store=store,
        user_id=USER_3_ID,
        character_name="OffSched",
        curr_time=mid_now,
        timezone="UTC",
        weekly_windows=(WeeklyAvailabilityWindow(day_of_week=1, start_minute=1080, end_minute=1320),),
    )
    # Starts availability at 12:30 (750 minutes) until 15:00 (900 minutes).
    seed_eligible_user(
        store=store,
        user_id=USER_4_ID,
        character_name="ImminentUser",
        curr_time=mid_now,
        timezone="UTC",
        weekly_windows=(WeeklyAvailabilityWindow(day_of_week=1, start_minute=750, end_minute=900),),
    )

    members = [
        make_member(user_id=LEADER_ID),
        make_member(user_id=USER_2_ID),
        make_member(user_id=USER_3_ID),
        make_member(user_id=USER_4_ID),
    ]
    guild = make_guild_with_roles(members=members, channels=(make_text_channel(channel_id=CHANNEL_ID_1),))
    guild.chunked = True

    outcome = await start_server_rotation(
        ctx=_make_ctx(guild=guild, curr_time=mid_now),
        actor=members[0],
        rotation=RotationRef.by_id(rot.id),
    )

    assert outcome.horizon_end_utc == datetime(2026, 12, 16, 12, 30, 0, tzinfo=UTC)
    slot0, slot1, slot2 = outcome.initial_assignments
    assert slot0.user_id == USER_2_ID
    assert slot0.start_utc == mid_now
    assert slot0.end_utc == datetime(2026, 12, 16, 6, 0, 0, tzinfo=UTC)
    assert slot0.end_utc - slot0.start_utc <= timedelta(hours=18)
    assert slot0.was_seeded is True

    assert slot1.user_id == USER_3_ID
    assert slot1.start_utc == mid_now
    assert slot1.end_utc == datetime(2026, 12, 15, 13, 30, 0, tzinfo=UTC)
    assert slot1.was_seeded is True

    assert slot2.user_id == USER_4_ID
    assert slot2.start_utc == datetime(2026, 12, 15, 12, 30, 0, tzinfo=UTC)
    assert slot2.is_imminent is True
    assert slot2.was_seeded is False

    assert outcome.mention_user_ids == (USER_2_ID, USER_3_ID, USER_4_ID)


async def test_start_server_rotation_skipped_seeds_and_cross_rotation_trimming(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = InMemoryRotationDataStore(admin_role_ids=(ADMIN_ROLE_ID,))
    store.server_configs[GUILD_ID] = make_server_config(
        server_id=GUILD_ID,
        admin_role_ids=(ADMIN_ROLE_ID,),
        blocked_role_ids=(BLOCKED_ROLE_ID,),
    )
    harness = _StartStopDataHarness(store=store)
    metrics, _ = _patch_start_stop_deps(monkeypatch=monkeypatch, harness=harness)

    rot_id = uuid4()
    team_id = uuid4()
    # Build 9 seeded slots covering every skip reason, duplicate seed, and cross-rotation trim.
    slots = [
        _make_slot(
            team_id=team_id, name="NotMember", sort_order=0, seeded_user_id=USER_9_ID, seeded_duration_seconds=3600
        ),
        _make_slot(
            team_id=team_id, name="Departed", sort_order=1, seeded_user_id=DEPARTED_ID, seeded_duration_seconds=3600
        ),
        _make_slot(
            team_id=team_id, name="TimedOut", sort_order=2, seeded_user_id=USER_2_ID, seeded_duration_seconds=3600
        ),
        _make_slot(
            team_id=team_id, name="BlockedRole", sort_order=3, seeded_user_id=USER_3_ID, seeded_duration_seconds=3600
        ),
        _make_slot(
            team_id=team_id, name="MissingPrereq", sort_order=4, seeded_user_id=USER_4_ID, seeded_duration_seconds=3600
        ),
        _make_slot(
            team_id=team_id, name="AlreadyBooked", sort_order=5, seeded_user_id=USER_5_ID, seeded_duration_seconds=3600
        ),
        _make_slot(
            team_id=team_id,
            name="TrimmedSeed",
            sort_order=6,
            seeded_user_id=USER_6_ID,
            seeded_duration_seconds=6 * 3600,
        ),
        _make_slot(
            team_id=team_id, name="DupFirst", sort_order=7, seeded_user_id=USER_7_ID, seeded_duration_seconds=3600
        ),
        _make_slot(
            team_id=team_id, name="DupSecond", sort_order=8, seeded_user_id=USER_7_ID, seeded_duration_seconds=3600
        ),
    ]
    team = make_rotation_team(
        id=team_id, rotation_id=rot_id, name="Alpha", sort_order=0, slots=slots, created_at=NOW, updated_at=NOW
    )
    members_data = [
        make_party_member(party_id=rot_id, user_id=LEADER_ID, joined_at=NOW - timedelta(days=2)),
        make_party_member(
            party_id=rot_id,
            user_id=USER_9_ID,
            membership_type=PartyMembershipType.TEMPORARY,
            joined_at=NOW,
            expires_at=NOW + timedelta(hours=2),
        ),
        *(
            make_party_member(party_id=rot_id, user_id=uid, joined_at=NOW - timedelta(days=2))
            for uid in (DEPARTED_ID, USER_2_ID, USER_3_ID, USER_4_ID, USER_5_ID, USER_6_ID, USER_7_ID)
        ),
    ]
    rot = make_rotation(
        id=rot_id,
        server_id=GUILD_ID,
        name="Seed Matrix",
        alias="matrix",
        channel_id=CHANNEL_ID_1,
        leader_ids=(LEADER_ID,),
        members=members_data,
        status=RotationStatus.STOPPED,
        teams=[team],
        created_at=NOW - timedelta(days=2),
        updated_at=NOW,
    )
    store.rotations[rot.id] = rot

    # Restrictions, missing prereqs, and eligibility.
    harness.active_timeouts[USER_2_ID] = UserTimeout(
        server_id=GUILD_ID,
        user_id=USER_2_ID,
        moderator_id=ADMIN_ID,
        expires_at=NOW + timedelta(hours=1),
    )
    # USER_4_ID has no character/timezone/availability -> MissingPrereq.
    for uid, name in (
        (DEPARTED_ID, "Dep"),
        (USER_2_ID, "TimedOut"),
        (USER_3_ID, "Blocked"),
        (USER_5_ID, "Booked"),
        (USER_6_ID, "Trimmed"),
        (USER_7_ID, "DupUser"),
        (USER_9_ID, "TempUser"),
    ):
        seed_eligible_user(
            store=store,
            user_id=uid,
            character_name=name,
            curr_time=NOW,
            timezone="UTC",
            weekly_windows=ALL_DAY_UTC,
        )
        store.classicrank_by_key[name.lower()] = ClassicRankCharacterRecord(
            world="global",
            normalized_name=name.lower(),
            name=name,
            display_name=name,
            level=60,
            fame=10,
            fetched_at=NOW,
        )

    # Other running server shifts: USER_5 booked at [12:00, 12:30), USER_6 booked at [14:00, 16:00).
    other_rot_id = uuid4()
    harness.other_server_shifts = [
        RotationShift(
            id=uuid4(),
            rotation_id=other_rot_id,
            server_id=GUILD_ID,
            slot_id=uuid4(),
            user_id=USER_5_ID,
            start_utc=NOW,
            end_utc=NOW + timedelta(minutes=30),
            source=RotationShiftSource.AUTO,
            checkin_status=RotationCheckinStatus.NOT_REQUIRED,
        ),
        RotationShift(
            id=uuid4(),
            rotation_id=other_rot_id,
            server_id=GUILD_ID,
            slot_id=uuid4(),
            user_id=USER_6_ID,
            start_utc=NOW + timedelta(hours=2),
            end_utc=NOW + timedelta(hours=4),
            source=RotationShiftSource.AUTO,
            checkin_status=RotationCheckinStatus.NOT_REQUIRED,
        ),
    ]

    discord_members = [
        make_member(user_id=LEADER_ID),
        make_member(user_id=USER_2_ID),
        make_member(user_id=USER_3_ID, role_ids=(BLOCKED_ROLE_ID,)),
        make_member(user_id=USER_4_ID),
        make_member(user_id=USER_5_ID),
        make_member(user_id=USER_6_ID),
        make_member(user_id=USER_7_ID),
        make_member(user_id=USER_9_ID),
    ]
    guild = make_guild_with_roles(members=discord_members, channels=(make_text_channel(channel_id=CHANNEL_ID_1),))
    guild.chunked = True

    outcome = await start_server_rotation(
        ctx=_make_ctx(guild=guild),
        actor=discord_members[0],
        rotation=RotationRef.by_id(rot.id),
    )

    skipped_by_slot = {w.slot_name: w for w in outcome.skipped_seeds}
    assert set(skipped_by_slot) == {
        "NotMember",
        "Departed",
        "TimedOut",
        "BlockedRole",
        "MissingPrereq",
        "AlreadyBooked",
        "DupSecond",
    }
    assert skipped_by_slot["NotMember"].reason == "not_member"
    assert skipped_by_slot["Departed"].reason == "departed"
    assert skipped_by_slot["TimedOut"].reason == "restricted"
    assert skipped_by_slot["BlockedRole"].reason == "restricted"
    assert skipped_by_slot["MissingPrereq"].reason == "prerequisites_not_met"
    assert set(skipped_by_slot["MissingPrereq"].missing_prerequisites) == {
        RotationPrerequisiteFailure.MISSING_TIMEZONE,
        RotationPrerequisiteFailure.MISSING_CHARACTER,
        RotationPrerequisiteFailure.MISSING_AVAILABILITY,
    }
    assert skipped_by_slot["AlreadyBooked"].reason == "already_booked"
    assert skipped_by_slot["DupSecond"].reason == "already_booked"

    # TrimmedSeed (USER_6) was trimmed to conflict at NOW + 2h; DupFirst (USER_7) accepted for 1h.
    manual_by_user = {
        write.user_id: write
        for write in harness.start_calls[0]["new_shifts"]  # type: ignore[attr-defined]
        if write.source is RotationShiftSource.MANUAL
    }
    assert manual_by_user[USER_6_ID].end_utc == NOW + timedelta(hours=2)
    assert manual_by_user[USER_7_ID].end_utc == NOW + timedelta(hours=1)
    assert str(USER_9_ID) in outcome.display_names
    assert str(DEPARTED_ID) in outcome.display_names
    assert len(metrics) == 1


async def test_start_server_rotation_translates_db_conflict_and_no_slots_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = InMemoryRotationDataStore(admin_role_ids=(ADMIN_ROLE_ID,))
    store.server_configs[GUILD_ID] = make_server_config(server_id=GUILD_ID, admin_role_ids=(ADMIN_ROLE_ID,))
    harness = _StartStopDataHarness(store=store)
    _patch_start_stop_deps(monkeypatch=monkeypatch, harness=harness)

    rot = _make_stopped_rotation()
    store.rotations[rot.id] = rot
    actor = make_member(user_id=LEADER_ID)
    guild = make_guild_with_roles(
        members=[actor, make_member(user_id=USER_2_ID)], channels=(make_text_channel(channel_id=CHANNEL_ID_1),)
    )
    guild.chunked = True
    ctx = _make_ctx(guild=guild)

    harness.start_exception = RotationStatusConflictError(
        current_status=RotationStatus.RUNNING,
        expected_status=RotationStatus.STOPPED,
    )
    with pytest.raises(RotationError) as conflict_err:
        await start_server_rotation(ctx=ctx, actor=actor, rotation=RotationRef.by_id(rot.id))
    assert conflict_err.value.code is RotationErrorCode.ALREADY_RUNNING

    harness.start_exception = RotationNoSlotsError()
    with pytest.raises(RotationError) as no_slots_err:
        await start_server_rotation(ctx=ctx, actor=actor, rotation=RotationRef.by_id(rot.id))
    assert no_slots_err.value.code is RotationErrorCode.NO_SLOTS_CONFIGURED


async def test_stop_server_rotation_happy_path_permissions_and_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    store = InMemoryRotationDataStore(admin_role_ids=(ADMIN_ROLE_ID,))
    store.server_configs[GUILD_ID] = make_server_config(server_id=GUILD_ID, admin_role_ids=(ADMIN_ROLE_ID,))
    harness = _StartStopDataHarness(store=store)
    metrics, _ = _patch_start_stop_deps(monkeypatch=monkeypatch, harness=harness)

    rot_stopped = _make_stopped_rotation(status=RotationStatus.STOPPED)
    rot_running = _make_stopped_rotation(status=RotationStatus.RUNNING)
    store.rotations[rot_stopped.id] = rot_stopped
    store.rotations[rot_running.id] = rot_running

    leader = make_member(user_id=LEADER_ID)
    non_leader = make_member(user_id=USER_2_ID)
    guild = make_guild_with_roles(members=[leader, non_leader])
    ctx = _make_ctx(guild=guild)

    with pytest.raises(RotationError) as denied:
        await stop_server_rotation(ctx=ctx, actor=non_leader, rotation=RotationRef.by_id(rot_running.id))
    assert denied.value.code is RotationErrorCode.PERMISSION_DENIED

    with pytest.raises(RotationError) as already_stopped:
        await stop_server_rotation(ctx=ctx, actor=leader, rotation=RotationRef.by_id(rot_stopped.id))
    assert already_stopped.value.code is RotationErrorCode.ALREADY_STOPPED

    outcome = await stop_server_rotation(ctx=ctx, actor=leader, rotation=RotationRef.by_id(rot_running.id))
    assert outcome.rotation.status is RotationStatus.STOPPED
    assert outcome.stopped_at == NOW
    assert outcome.truncated_shift_count == 1
    assert outcome.deleted_future_shift_count == 4
    assert outcome.cancelled_fill_request_count == 1
    assert outcome.deleted_opt_out_count == 2
    assert outcome.previous_sticky_message_id == 987654321
    assert harness.stop_calls[-1]["allow_already_stopped"] is False
    assert len(metrics) == 1
    assert metrics[0]["metric_key"] == MetricName.ROTATION_STOPPED
    assert metrics[0]["server_id"] == GUILD_ID


async def test_auto_stop_unreachable_rotation_idempotency_logging_and_metrics(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = InMemoryRotationDataStore(admin_role_ids=(ADMIN_ROLE_ID,))
    harness = _StartStopDataHarness(store=store)
    metrics, _ = _patch_start_stop_deps(monkeypatch=monkeypatch, harness=harness)

    rot_running = _make_stopped_rotation(status=RotationStatus.RUNNING)
    rot_stopped = _make_stopped_rotation(status=RotationStatus.STOPPED)
    store.rotations[rot_running.id] = rot_running
    store.rotations[rot_stopped.id] = rot_stopped

    guild = make_guild_with_roles()
    ctx = _make_ctx(guild=guild)

    # Running rotation -> auto-stopped, warning logged with reason, system metric incremented.
    with caplog.at_level(logging.WARNING, logger=rotation_lifecycle.__name__):
        outcome = await auto_stop_unreachable_rotation(
            ctx=ctx,
            rotation_id=rot_running.id,
            reason="channel_deleted (10003)",
        )
    assert outcome.stopped is True
    assert outcome.rotation_id == rot_running.id
    assert outcome.alias == "alpha"
    assert outcome.channel_id == CHANNEL_ID_1
    assert harness.stop_calls[-1]["allow_already_stopped"] is True
    assert "channel_deleted (10003)" in caplog.text
    assert len(metrics) == 1
    assert metrics[0]["metric_key"] == MetricName.ROTATION_AUTO_STOPPED
    assert metrics[0]["user_type"] == MetricUserType.SYSTEM

    # Already stopped rotation -> idempotent no-op with zero warnings and zero new metrics.
    caplog.clear()
    metrics.clear()
    noop = await auto_stop_unreachable_rotation(
        ctx=ctx,
        rotation_id=rot_stopped.id,
        reason="channel_deleted",
    )
    assert noop.stopped is False
    assert noop.rotation_id == rot_stopped.id
    assert noop.alias == "alpha"
    assert caplog.text == ""
    assert metrics == []

    # Deleted / missing rotation -> returns stopped=False cleanly without error.
    missing_id = uuid4()
    harness.missing_stop_result = True
    missing_outcome = await auto_stop_unreachable_rotation(
        ctx=ctx,
        rotation_id=missing_id,
        reason="missing_access",
    )
    assert missing_outcome.stopped is False
    assert missing_outcome.rotation_id == missing_id
    assert missing_outcome.alias is None
    assert missing_outcome.channel_id is None
    assert metrics == []


async def test_start_server_rotation_unchunked_guild_seed_and_historical_fairness_and_single_load(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = InMemoryRotationDataStore(admin_role_ids=(ADMIN_ROLE_ID,))
    store.server_configs[GUILD_ID] = make_server_config(server_id=GUILD_ID, admin_role_ids=(ADMIN_ROLE_ID,))
    harness = _StartStopDataHarness(store=store)
    _patch_start_stop_deps(monkeypatch=monkeypatch, harness=harness)

    # Track cache/DB calls to verify start_server_rotation avoids redundant eligibility/character loads
    # and scopes unbounded future overrides + paused reads strictly to seeded user IDs.
    timeout_calls = 0
    avail_calls: list[dict[str, object]] = []
    db_avail_calls: list[dict[str, object]] = []
    first_char_calls = 0

    orig_timeouts = harness.get_cached_server_timeouts
    orig_resolve_avail = rotation_lifecycle.resolve_users_availability_in_utc
    orig_store_avail = store.get_users_availability
    orig_store_chars = store.get_first_user_characters

    async def _counting_timeouts(*, server_id: int, curr_time: datetime) -> dict[int, UserTimeout]:
        nonlocal timeout_calls
        timeout_calls += 1
        return await orig_timeouts(server_id=server_id, curr_time=curr_time)

    async def _counting_avail(**kwargs: object):
        avail_calls.append(dict(kwargs))
        return await orig_resolve_avail(**kwargs)  # type: ignore[arg-type]

    async def _counting_db_avail(**kwargs: object):
        db_avail_calls.append(dict(kwargs))
        return await orig_store_avail(**kwargs)  # type: ignore[arg-type]

    async def _counting_chars(**kwargs: object):
        nonlocal first_char_calls
        first_char_calls += 1
        return await orig_store_chars(**kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(rotation_scheduling, "get_cached_server_timeouts", _counting_timeouts)
    monkeypatch.setattr(rotation_lifecycle, "resolve_users_availability_in_utc", _counting_avail)
    monkeypatch.setattr(rotation_scheduling, "resolve_users_availability_in_utc", _counting_avail)
    monkeypatch.setattr(availability_projection, "get_users_availability", _counting_db_avail)
    monkeypatch.setattr(rotation_lifecycle, "get_first_user_characters", _counting_chars)
    monkeypatch.setattr(rotation_scheduling, "get_first_user_characters", _counting_chars)
    monkeypatch.setattr(
        rotation_lifecycle,
        "evaluate_rotation_prerequisites",
        AsyncMock(side_effect=AssertionError("unexpected duplicate evaluate_rotation_prerequisites DB query")),
    )

    rot = _make_stopped_rotation(
        slots_per_team=(2,),
        member_ids=(LEADER_ID, USER_2_ID, USER_3_ID, USER_4_ID),
    )
    # Slot 0: Uncached member USER_2 seeded while guild.chunked=False -> must NOT be skipped as departed.
    rot.teams[0].slots[0].seeded_user_id = USER_2_ID
    rot.teams[0].slots[0].seeded_duration_seconds = 3600
    # Slot 1: Unseeded; USER_3 (lv 200, 0 recent hours) vs USER_4 (lv 250, 10h historical shift) -> USER_3 wins!
    store.rotations[rot.id] = rot

    for uid, name, level in (
        (USER_2_ID, "UnchunkedSeed", 50),
        (USER_3_ID, "LowRecent", 200),
        (USER_4_ID, "HighPast", 250),
    ):
        seed_eligible_user(
            store=store,
            user_id=uid,
            character_name=name,
            curr_time=NOW,
            timezone="UTC",
            weekly_windows=ALL_DAY_UTC,
        )
        store.classicrank_by_key[name.lower()] = ClassicRankCharacterRecord(
            world="global",
            normalized_name=name.lower(),
            name=name,
            display_name=name,
            level=level,
            fame=10,
            fetched_at=NOW,
        )

    harness.historical_shifts = [
        RotationShift(
            id=uuid4(),
            rotation_id=rot.id,
            server_id=GUILD_ID,
            slot_id=rot.teams[0].slots[1].id,
            user_id=USER_4_ID,
            start_utc=NOW - timedelta(days=2),
            end_utc=NOW - timedelta(days=2) + timedelta(hours=10),
            source=RotationShiftSource.AUTO,
            checkin_status=RotationCheckinStatus.NOT_REQUIRED,
        )
    ]

    # Omit USER_2 from discord_members while guild.chunked = False.
    guild = make_guild_with_roles(
        members=[make_member(user_id=LEADER_ID), make_member(user_id=USER_3_ID), make_member(user_id=USER_4_ID)],
        channels=(make_text_channel(channel_id=CHANNEL_ID_1),),
    )
    guild.chunked = False

    outcome = await start_server_rotation(
        ctx=_make_ctx(guild=guild),
        actor=make_member(user_id=LEADER_ID),
        rotation=RotationRef.by_id(rot.id),
    )

    assert outcome.skipped_seeds == ()
    assert outcome.initial_assignments[0].user_id == USER_2_ID
    assert outcome.initial_assignments[0].was_seeded is True
    assert outcome.initial_assignments[1].user_id == USER_3_ID
    assert outcome.initial_assignments[1].was_seeded is False
    assert timeout_calls == 1
    assert first_char_calls == 1
    assert len(avail_calls) == 2
    assert len(db_avail_calls) == 2

    non_seeded_call = next(call for call in avail_calls if not call.get("include_future_overrides", False))
    seeded_call = next(call for call in avail_calls if call.get("include_future_overrides", False))
    assert set(non_seeded_call["user_ids"]) == {LEADER_ID, USER_3_ID, USER_4_ID}  # type: ignore[arg-type]
    assert non_seeded_call.get("include_paused", False) is False
    assert set(seeded_call["user_ids"]) == {USER_2_ID}  # type: ignore[arg-type]
    assert seeded_call.get("include_paused", False) is True

    db_non_seeded_call = next(call for call in db_avail_calls if call.get("override_end_date") is not None)
    db_seeded_call = next(call for call in db_avail_calls if call.get("override_end_date") is None)
    assert set(db_non_seeded_call["user_ids"]) == {LEADER_ID, USER_3_ID, USER_4_ID}  # type: ignore[arg-type]
    assert db_non_seeded_call.get("include_paused", False) is False
    assert set(db_seeded_call["user_ids"]) == {USER_2_ID}  # type: ignore[arg-type]
    assert db_seeded_call.get("include_paused", False) is True


async def test_start_server_rotation_reuses_snapshots_for_paused_and_future_override_seeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = InMemoryRotationDataStore(admin_role_ids=(ADMIN_ROLE_ID,))
    store.server_configs[GUILD_ID] = make_server_config(server_id=GUILD_ID, admin_role_ids=(ADMIN_ROLE_ID,))
    harness = _StartStopDataHarness(store=store)
    _patch_start_stop_deps(monkeypatch=monkeypatch, harness=harness)
    monkeypatch.setattr(
        rotation_lifecycle,
        "evaluate_rotation_prerequisites",
        AsyncMock(side_effect=AssertionError("unexpected duplicate evaluate_rotation_prerequisites DB query")),
    )

    rot_id = uuid4()
    team_id = uuid4()
    # Slot 0: paused with weekly windows -> AVAILABILITY_PAUSED.
    # Slot 1: paused with empty schedule -> MISSING_AVAILABILITY.
    # Slot 2: unpaused with only an override 10 days out -> eligible via 1h off-schedule fallback.
    slots = [
        _make_slot(team_id=team_id, name="PausedWithSchedule", sort_order=0, seeded_user_id=USER_2_ID),
        _make_slot(team_id=team_id, name="PausedEmpty", sort_order=1, seeded_user_id=USER_3_ID),
        _make_slot(team_id=team_id, name="FutureOverride", sort_order=2, seeded_user_id=USER_4_ID),
    ]
    team = make_rotation_team(
        id=team_id, rotation_id=rot_id, name="Alpha", sort_order=0, slots=slots, created_at=NOW, updated_at=NOW
    )
    members_data = tuple(
        make_party_member(party_id=rot_id, user_id=uid, joined_at=NOW - timedelta(days=2))
        for uid in (LEADER_ID, USER_2_ID, USER_3_ID, USER_4_ID)
    )
    rot = make_rotation(
        id=rot_id,
        server_id=GUILD_ID,
        name="Parity",
        alias="parity",
        channel_id=CHANNEL_ID_1,
        leader_ids=(LEADER_ID,),
        members=members_data,
        status=RotationStatus.STOPPED,
        teams=[team],
        created_at=NOW - timedelta(days=2),
        updated_at=NOW,
    )
    store.rotations[rot.id] = rot

    seed_eligible_user(
        store=store,
        user_id=USER_2_ID,
        character_name="PausedSched",
        curr_time=NOW,
        timezone="UTC",
        weekly_windows=ALL_DAY_UTC,
        is_paused=True,
    )
    seed_eligible_user(
        store=store,
        user_id=USER_3_ID,
        character_name="PausedEmpty",
        curr_time=NOW,
        timezone="UTC",
        weekly_windows=(),
        is_paused=True,
    )
    seed_eligible_user(
        store=store,
        user_id=USER_4_ID,
        character_name="FutureOv",
        curr_time=NOW,
        timezone="UTC",
        weekly_windows=(),
        overrides=(
            AvailabilityOverride(
                override_date=(NOW + timedelta(days=10)).date(),
                override_mode=AvailabilityOverrideMode.REPLACE,
                windows=(OverrideAvailabilityWindow(start_minute=600, end_minute=720),),
            ),
        ),
    )

    members = [make_member(user_id=uid) for uid in (LEADER_ID, USER_2_ID, USER_3_ID, USER_4_ID)]
    guild = make_guild_with_roles(members=members, channels=(make_text_channel(channel_id=CHANNEL_ID_1),))
    guild.chunked = True

    outcome = await start_server_rotation(
        ctx=_make_ctx(guild=guild),
        actor=members[0],
        rotation=RotationRef.by_id(rot.id),
    )

    skipped_by_slot = {w.slot_name: w for w in outcome.skipped_seeds}
    assert skipped_by_slot["PausedWithSchedule"].missing_prerequisites == (
        RotationPrerequisiteFailure.AVAILABILITY_PAUSED,
    )
    assert skipped_by_slot["PausedEmpty"].missing_prerequisites == (RotationPrerequisiteFailure.MISSING_AVAILABILITY,)
    assert "FutureOverride" not in skipped_by_slot
    assert outcome.initial_assignments[2].user_id == USER_4_ID
    assert outcome.initial_assignments[2].was_seeded is True
    assert outcome.initial_assignments[2].end_utc == NOW + timedelta(hours=1)
