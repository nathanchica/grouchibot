"""Unit tests for Discord-free rotation v2 guild and offline departure hook reconcilers."""

from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from data.rotation_v2.cache import RotationChannelCache
from data.rotation_v2.constants import (
    RotationBlockSource,
    RotationBlockState,
    RotationFillReason,
    RotationFillStatus,
    RotationStatus,
)
from data.rotation_v2.types import RunningRotationRef, ServerRotationMemberRef
from services.rotation_v2.constants import RotationMemberRemoveReason
from services.rotation_v2.eligibility import ServerMembershipSnapshot
from services.rotation_v2.hooks import common as hooks_common_mod
from services.rotation_v2.hooks import departures as departures_mod
from services.rotation_v2.hooks.common import load_server_member_and_holder_map_in_uow
from services.rotation_v2.hooks.departures import (
    reconcile_departed_guild_members,
    reconcile_offline_departures,
)
from tests.services.rotation_v2.hooks.helpers import make_binding, make_member
from tests.services.rotation_v2.shift_fakes import (
    build_shift_uow_factory,
    make_block,
    make_candidate_loader,
    make_fill,
    make_rotation,
    make_slot,
    make_team,
    utc_at,
)


def _stub_server_config(monkeypatch: pytest.MonkeyPatch, *, blocked_role_ids: tuple[int, ...] = ()) -> AsyncMock:
    mock = AsyncMock(return_value=SimpleNamespace(blocked_role_ids=frozenset(blocked_role_ids)))
    monkeypatch.setattr(departures_mod, "get_server_config", mock)
    return mock


async def test_reconcile_departed_guild_members_single_and_batch(monkeypatch: pytest.MonkeyPatch):
    _stub_server_config(monkeypatch)
    now = utc_at(6, 10)
    rot = make_rotation(
        server_id=100, status=RotationStatus.RUNNING, started_at=utc_at(4, 0), horizon_end_utc=utc_at(10, 0)
    )
    team = make_team(rot.id)
    slot = make_slot(rot.id, team.id)
    b_10 = make_block(
        rot.id, slot.id, 10, utc_at(8, 0), source=RotationBlockSource.AUTO, state=RotationBlockState.UNCONFIRMED
    )
    b_30 = make_block(
        rot.id, slot.id, 30, utc_at(8, 30), source=RotationBlockSource.MANUAL, state=RotationBlockState.UNCONFIRMED
    )
    uow_factory, state = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=(make_member(rot.id, 10), make_member(rot.id, 20)),
        blocks=[b_10, b_30],
    )
    loader = make_candidate_loader(user_ids=(20,), avail_start=utc_at(8, 0), avail_end=utc_at(9, 0))

    # Empty user_ids fast-exits cleanly.
    empty = await reconcile_departed_guild_members(
        server_id=100,
        user_ids=(),
        now_utc=now,
        uow_factory=uow_factory,
    )
    assert not empty.has_changes

    # Batch path evicts both roster member 10 and non-roster holder 30 with GUILD_LEFT.
    summary = await reconcile_departed_guild_members(
        server_id=100,
        user_ids=(10, 30, 10),
        now_utc=now,
        uow_factory=uow_factory,
        candidate_loader=loader,
    )
    assert {ev.removed_user_id for ev in summary.evictions} == {10, 30}
    assert all(ev.reason is RotationMemberRemoveReason.GUILD_LEFT for ev in summary.evictions)
    assert state["blocks"][(slot.id, utc_at(8, 0))].user_id == 20
    assert state["blocks"][(slot.id, utc_at(8, 30))].user_id == 20


async def test_reconcile_offline_departures_skips_incomplete_and_isolates_guild_errors():
    now = utc_at(6, 10)
    rot_100 = make_rotation(
        server_id=100, status=RotationStatus.RUNNING, started_at=utc_at(4, 0), horizon_end_utc=utc_at(10, 0)
    )
    team_100 = make_team(rot_100.id)
    slot_100 = make_slot(rot_100.id, team_100.id)
    uow_100, _ = build_shift_uow_factory(
        rotation=rot_100,
        teams=(team_100,),
        slots=(slot_100,),
        members=(make_member(rot_100.id, 10), make_member(rot_100.id, 20)),
        blocks=[
            make_block(
                rot_100.id,
                slot_100.id,
                10,
                utc_at(8, 0),
                source=RotationBlockSource.AUTO,
                state=RotationBlockState.UNCONFIRMED,
            ),
        ],
    )
    cache = RotationChannelCache()
    cache.put_server_bindings(
        server_id=100,
        bindings=(make_binding(server_id=100, channel_id=201, rotation_id=rot_100.id),),
    )
    cache.put_server_bindings(server_id=300, bindings=())  # Known empty server skipped.

    # Incomplete snapshot for server 100 must never evict anyone.
    incomplete_summary = await reconcile_offline_departures(
        server_memberships=(ServerMembershipSnapshot(server_id=100, is_complete=False, member_role_ids_by_user={}),),
        now_utc=now,
        channel_cache=cache,
        uow_factory=uow_100,
    )
    assert incomplete_summary.guilds_checked == 0
    assert incomplete_summary.departed_users_cleaned == 0

    # Complete snapshot for server 100 + failing server 200 isolates the failure and cleans server 100.
    def _multi_factory() -> Any:
        base_uow = uow_100()
        orig_list_members = base_uow.roster.list_server_roster_members
        orig_list_running = base_uow.rotations.list_running

        async def _list_members(*, server_id: int) -> tuple[ServerRotationMemberRef, ...]:
            if server_id == 200:
                raise RuntimeError("db error on 200")
            return await orig_list_members(server_id=server_id)

        async def _list_running(*, server_id: int | None = None) -> tuple[RunningRotationRef, ...]:
            if server_id == 200:
                raise RuntimeError("db error on 200")
            return await orig_list_running(server_id=server_id)

        base_uow.roster.list_server_roster_members = AsyncMock(side_effect=_list_members)
        base_uow.rotations.list_running = AsyncMock(side_effect=_list_running)
        return base_uow

    offline_summary = await reconcile_offline_departures(
        server_memberships=(
            ServerMembershipSnapshot(server_id=100, is_complete=False, member_role_ids_by_user={}),
            ServerMembershipSnapshot(server_id=100, is_complete=True, member_role_ids_by_user={20: frozenset()}),
            ServerMembershipSnapshot(server_id=200, is_complete=True, member_role_ids_by_user={}),
            ServerMembershipSnapshot(server_id=300, is_complete=True, member_role_ids_by_user={}),
        ),
        now_utc=now,
        channel_cache=cache,
        uow_factory=_multi_factory,
        candidate_loader=make_candidate_loader(user_ids=(20,), avail_start=utc_at(8, 0), avail_end=utc_at(9, 0)),
    )
    assert offline_summary.guilds_checked == 2
    assert offline_summary.departed_users_cleaned == 1
    assert offline_summary.rotations_updated == 1
    assert offline_summary.failed_server_ids == (200,)
    assert offline_summary.reconcile_summary.evictions[0].removed_user_id == 10


async def test_reconcile_departed_single_user_uses_fast_path_and_offline_scans_once(monkeypatch: pytest.MonkeyPatch):
    now = utc_at(6, 10)
    rot = make_rotation(
        server_id=100,
        status=RotationStatus.RUNNING,
        started_at=utc_at(4, 0),
        horizon_end_utc=utc_at(10, 0),
    )
    team = make_team(rot.id)
    slot = make_slot(rot.id, team.id)
    base_factory, _ = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=(make_member(rot.id, 10), make_member(rot.id, 20)),
    )
    list_memberships_calls = 0
    list_server_roster_calls = 0

    def _counting_factory() -> Any:
        uow = base_factory()
        orig_memberships = uow.roster.list_user_memberships
        orig_server_roster = uow.roster.list_server_roster_members

        async def _memberships(**kwargs: Any) -> Any:
            nonlocal list_memberships_calls
            list_memberships_calls += 1
            return await orig_memberships(**kwargs)

        async def _server_roster(**kwargs: Any) -> Any:
            nonlocal list_server_roster_calls
            list_server_roster_calls += 1
            return await orig_server_roster(**kwargs)

        uow.roster.list_user_memberships = AsyncMock(side_effect=_memberships)
        uow.roster.list_server_roster_members = AsyncMock(side_effect=_server_roster)
        return uow

    _stub_server_config(monkeypatch)
    # Single departed user must use list_user_memberships and never scan list_server_roster_members.
    single_summary = await reconcile_departed_guild_members(
        server_id=100,
        user_ids=(10,),
        now_utc=now,
        uow_factory=_counting_factory,
    )
    assert [ev.removed_user_id for ev in single_summary.evictions] == [10]
    assert list_memberships_calls >= 1
    assert list_server_roster_calls == 0

    # Offline departures must scan list_server_roster_members exactly once per checked guild.
    monkeypatch.setattr(hooks_common_mod, "evict_member_from_rotation", AsyncMock(return_value=None))
    await reconcile_offline_departures(
        server_memberships=(ServerMembershipSnapshot(server_id=100, is_complete=True, member_role_ids_by_user={}),),
        now_utc=now,
        uow_factory=_counting_factory,
    )
    assert list_server_roster_calls == 1


async def test_batch_eviction_adjacent_imminent_holders_coalesces_fills_and_carries_pings(
    monkeypatch: pytest.MonkeyPatch,
):
    _stub_server_config(monkeypatch)
    # At 06:16, current_block is 06:00 and auto_start is 07:00, so both 06:00 and 06:30 target 06:30.
    now = utc_at(6, 16)
    rot = make_rotation(
        server_id=100,
        status=RotationStatus.RUNNING,
        started_at=utc_at(4, 0),
        horizon_end_utc=utc_at(10, 0),
    )
    team = make_team(rot.id)
    slot = make_slot(rot.id, team.id)
    b_11 = make_block(
        rot.id,
        slot.id,
        11,
        utc_at(6, 0),
        source=RotationBlockSource.AUTO,
        state=RotationBlockState.CONFIRMED,
    )
    b_10 = make_block(
        rot.id,
        slot.id,
        10,
        utc_at(6, 30),
        source=RotationBlockSource.AUTO,
        state=RotationBlockState.CONFIRMED,
    )
    uow_factory, state = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=(make_member(rot.id, 10), make_member(rot.id, 11), make_member(rot.id, 20)),
        blocks=[b_11, b_10],
    )
    loader = make_candidate_loader(user_ids=(20,), avail_start=utc_at(6, 0), avail_end=utc_at(7, 30))

    summary = await reconcile_departed_guild_members(
        server_id=100,
        user_ids=(10, 11),
        now_utc=now,
        uow_factory=uow_factory,
        candidate_loader=loader,
    )

    active_fills = [fill for fill in state["fills"].values() if fill.status is RotationFillStatus.ACTIVE]
    assert len(active_fills) == 1
    assert active_fills[0].gap_start_utc == utc_at(6, 0)
    assert active_fills[0].gap_end_utc == utc_at(7, 0)

    # Only the superseding active fill remains in summary.opened_fills and per-eviction opened_fills,
    # with user 20 carried forward into initial_ping_user_ids.
    assert len(summary.opened_fills) == 1
    opened = summary.opened_fills[0]
    assert opened.fill_request.id == active_fills[0].id
    assert opened.fill_request.gap_start_utc == utc_at(6, 0)
    assert opened.fill_request.gap_end_utc == utc_at(7, 0)
    assert opened.initial_ping_user_ids == (20,)
    eviction_opened = [item for ev in summary.evictions for item in ev.opened_fills]
    assert eviction_opened == [opened]


async def test_reconcile_offline_departures_counts_departures_per_guild():
    now = utc_at(6, 10)
    rot_100 = make_rotation(
        server_id=100,
        status=RotationStatus.RUNNING,
        started_at=utc_at(4, 0),
        horizon_end_utc=utc_at(10, 0),
    )
    rot_200 = make_rotation(
        server_id=200,
        status=RotationStatus.RUNNING,
        started_at=utc_at(4, 0),
        horizon_end_utc=utc_at(10, 0),
    )
    # Same user_id (10) belongs to rotations in both server 100 and server 200.
    factory_100, _ = build_shift_uow_factory(rotation=rot_100, members=(make_member(rot_100.id, 10),))
    factory_200, _ = build_shift_uow_factory(rotation=rot_200, members=(make_member(rot_200.id, 10),))

    def _routing_factory() -> Any:
        uow_100 = factory_100()
        uow_200 = factory_200()

        async def _list_server_roster(*, server_id: int) -> tuple[ServerRotationMemberRef, ...]:
            if server_id == 100:
                return await uow_100.roster.list_server_roster_members(server_id=100)
            return await uow_200.roster.list_server_roster_members(server_id=200)

        async def _list_running_holders(*, server_id: int, curr_time: Any) -> tuple[tuple[Any, int], ...]:
            if server_id == 100:
                return await uow_100.roster.list_server_running_block_holders(server_id=100, curr_time=curr_time)
            return await uow_200.roster.list_server_running_block_holders(server_id=200, curr_time=curr_time)

        async def _list_running(*, server_id: int | None = None) -> tuple[RunningRotationRef, ...]:
            if server_id == 100:
                return await uow_100.rotations.list_running(server_id=100)
            return await uow_200.rotations.list_running(server_id=200)

        async def _lock_for_update(*, server_id: int, rotation_id: Any) -> Any:
            target = uow_100 if server_id == 100 else uow_200
            return await target.rotations.lock_for_update(server_id=server_id, rotation_id=rotation_id)

        async def _get(*args: Any, **kwargs: Any) -> Any:
            payload = args[0] if args else kwargs["payload"]
            target = uow_100 if payload.server_id == 100 else uow_200
            return await target.rotations.get(payload)

        async def _list_slots(*, server_id: int, rotation_id: Any) -> Any:
            target = uow_100 if server_id == 100 else uow_200
            return await target.structure.list_slots(server_id=server_id, rotation_id=rotation_id)

        async def _remove_member(*, server_id: int, rotation_id: Any, user_id: int) -> bool:
            target = uow_100 if server_id == 100 else uow_200
            return await target.roster.remove_member(server_id=server_id, rotation_id=rotation_id, user_id=user_id)

        async def _clear_user_seeds(**kwargs: Any) -> Any:
            target = uow_100 if kwargs["server_id"] == 100 else uow_200
            return await target.structure.clear_user_seeds(**kwargs)

        async def _get_blocks(payload: Any) -> Any:
            target = uow_100 if payload.server_id == 100 else uow_200
            return await target.schedule.get_blocks(payload)

        async def _get_active_for_user(**kwargs: Any) -> Any:
            target = uow_100 if kwargs["server_id"] == 100 else uow_200
            return await target.playtime.get_active_for_user(**kwargs)

        async def _commit() -> None:
            await uow_100.commit()
            await uow_200.commit()

        async def _rollback() -> None:
            await uow_100.rollback()
            await uow_200.rollback()

        uow = SimpleNamespace(
            rotations=SimpleNamespace(
                list_running=AsyncMock(side_effect=_list_running),
                lock_for_update=AsyncMock(side_effect=_lock_for_update),
                get=AsyncMock(side_effect=_get),
            ),
            structure=SimpleNamespace(
                list_slots=AsyncMock(side_effect=_list_slots),
                clear_user_seeds=AsyncMock(side_effect=_clear_user_seeds),
            ),
            roster=SimpleNamespace(
                list_server_roster_members=AsyncMock(side_effect=_list_server_roster),
                list_server_running_block_holders=AsyncMock(side_effect=_list_running_holders),
                remove_member=AsyncMock(side_effect=_remove_member),
            ),
            schedule=SimpleNamespace(get_blocks=AsyncMock(side_effect=_get_blocks)),
            playtime=SimpleNamespace(get_active_for_user=AsyncMock(side_effect=_get_active_for_user)),
            is_committed=True,
            commit=AsyncMock(side_effect=_commit),
            rollback=AsyncMock(side_effect=_rollback),
        )

        class _Ctx:
            async def __aenter__(self) -> Any:
                return uow

            async def __aexit__(self, *_args: object) -> None:
                return None

        return _Ctx()

    summary = await reconcile_offline_departures(
        server_memberships=(
            ServerMembershipSnapshot(server_id=100, is_complete=True, member_role_ids_by_user={}),
            ServerMembershipSnapshot(server_id=200, is_complete=True, member_role_ids_by_user={}),
        ),
        now_utc=now,
        uow_factory=_routing_factory,
    )
    assert summary.guilds_checked == 2
    assert summary.departed_users_cleaned == 2
    assert summary.rotations_updated == 2


async def test_load_server_member_and_holder_map_overwrites_stale_stopped_status():
    rot = make_rotation(
        server_id=100,
        status=RotationStatus.RUNNING,
        started_at=utc_at(5, 0),
        horizon_end_utc=utc_at(10, 0),
    )
    get_blocks_mock = AsyncMock(return_value=())
    holder_pairs_mock = AsyncMock(return_value=((rot.id, 42),))
    uow: Any = SimpleNamespace(
        roster=SimpleNamespace(
            list_server_roster_members=AsyncMock(
                return_value=(
                    ServerRotationMemberRef(
                        rotation_id=rot.id,
                        user_id=10,
                        status=RotationStatus.STOPPED,
                        started_at=None,
                    ),
                )
            ),
            list_server_running_block_holders=holder_pairs_mock,
        ),
        rotations=SimpleNamespace(
            list_running=AsyncMock(
                return_value=(
                    RunningRotationRef(
                        rotation_id=rot.id,
                        server_id=100,
                        channel_id=rot.channel_id,
                        alias=rot.alias,
                        horizon_end_utc=utc_at(10, 0),
                        sticky_message_id=None,
                        started_at=utc_at(5, 0),
                    ),
                )
            )
        ),
        schedule=SimpleNamespace(get_blocks=get_blocks_mock),
    )

    rotation_meta, _ = await load_server_member_and_holder_map_in_uow(
        uow=uow,
        server_id=100,
        now_utc=utc_at(6, 0),
        scan_running_holders=False,
    )
    assert rotation_meta[rot.id] == (RotationStatus.RUNNING, utc_at(5, 0))
    holder_pairs_mock.assert_not_awaited()
    get_blocks_mock.assert_not_awaited()

    rotation_meta_with_holders, users_by_rotation = await load_server_member_and_holder_map_in_uow(
        uow=uow,
        server_id=100,
        now_utc=utc_at(6, 0),
        scan_running_holders=True,
    )
    assert rotation_meta_with_holders[rot.id] == (RotationStatus.RUNNING, utc_at(5, 0))
    assert users_by_rotation[rot.id] == {10, 42}
    holder_pairs_mock.assert_awaited_once_with(server_id=100, curr_time=utc_at(6, 0))
    get_blocks_mock.assert_not_awaited()


async def test_batch_eviction_adjacent_imminent_holders_caps_initial_ping_batch_at_10(
    monkeypatch: pytest.MonkeyPatch,
):
    _stub_server_config(monkeypatch)
    now = utc_at(6, 16)  # current_block=06:00, auto_start=07:00, target_block=06:30.
    rot = make_rotation(
        server_id=100,
        status=RotationStatus.RUNNING,
        started_at=utc_at(4, 0),
        horizon_end_utc=utc_at(10, 0),
    )
    team = make_team(rot.id)
    slot = make_slot(rot.id, team.id)
    candidate_ids = tuple(range(101, 116))  # 15 eligible candidates.
    uow_factory, state = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=(
            make_member(rot.id, 10),
            make_member(rot.id, 11),
            *(make_member(rot.id, uid) for uid in candidate_ids),
        ),
        blocks=[
            make_block(
                rot.id, slot.id, 11, utc_at(6, 0), source=RotationBlockSource.AUTO, state=RotationBlockState.CONFIRMED
            ),
            make_block(
                rot.id, slot.id, 10, utc_at(6, 30), source=RotationBlockSource.AUTO, state=RotationBlockState.CONFIRMED
            ),
        ],
    )
    loader = make_candidate_loader(user_ids=candidate_ids, avail_start=utc_at(6, 0), avail_end=utc_at(7, 30))

    summary = await reconcile_departed_guild_members(
        server_id=100,
        user_ids=(10, 11),
        now_utc=now,
        uow_factory=uow_factory,
        candidate_loader=loader,
    )
    active_fills = [fill for fill in state["fills"].values() if fill.status is RotationFillStatus.ACTIVE]
    assert len(active_fills) == 1
    assert len(summary.opened_fills) == 1
    opened = summary.opened_fills[0]
    assert opened.fill_request.gap_start_utc == utc_at(6, 0)
    assert opened.fill_request.gap_end_utc == utc_at(7, 0)
    assert opened.initial_ping_user_ids == tuple(range(101, 111))
    assert opened.fill_request.pinged_user_ids == tuple(range(101, 111))
    assert opened.remaining_candidate_count == 5
    assert opened.has_more_candidates is True
    assert opened.fill_request.next_ping_at == now + timedelta(minutes=5)


async def test_batch_eviction_preserves_previously_sent_pings_while_dropping_unsent_batch_pings(
    monkeypatch: pytest.MonkeyPatch,
):
    _stub_server_config(monkeypatch)
    now = utc_at(6, 16)
    rot = make_rotation(
        server_id=100,
        status=RotationStatus.RUNNING,
        started_at=utc_at(4, 0),
        horizon_end_utc=utc_at(10, 0),
    )
    team = make_team(rot.id)
    slot = make_slot(rot.id, team.id)
    candidate_ids = tuple(range(101, 116))  # 15 candidates.
    preexisting_fill = make_fill(
        rot.id,
        slot.id,
        gap_start_utc=utc_at(6, 0),
        gap_end_utc=utc_at(6, 30),
        current_target_block_utc=utc_at(6, 30),
        holder_user_id=None,
        reason=RotationFillReason.MEMBER_REMOVED,
        pinged_user_ids=(101, 102),
        next_ping_at=now + timedelta(minutes=5),
        prompt_message_id=9001,
    )
    uow_factory, state = build_shift_uow_factory(
        rotation=rot,
        teams=(team,),
        slots=(slot,),
        members=(
            make_member(rot.id, 10),
            make_member(rot.id, 11),
            *(make_member(rot.id, uid) for uid in candidate_ids),
        ),
        # 06:00 is already OPEN with preexisting_fill; 06:30 and 07:00 hold 10 and 11 (only 06:30 is imminent).
        blocks=[
            make_block(
                rot.id, slot.id, 10, utc_at(6, 30), source=RotationBlockSource.AUTO, state=RotationBlockState.CONFIRMED
            ),
            make_block(
                rot.id, slot.id, 11, utc_at(7, 0), source=RotationBlockSource.AUTO, state=RotationBlockState.UNCONFIRMED
            ),
        ],
        fills=[preexisting_fill],
    )
    loader = make_candidate_loader(user_ids=candidate_ids, avail_start=utc_at(6, 0), avail_end=utc_at(7, 30))

    summary = await reconcile_departed_guild_members(
        server_id=100,
        user_ids=(10, 11),
        now_utc=now,
        uow_factory=uow_factory,
        candidate_loader=loader,
    )
    assert len(summary.opened_fills) == 1
    opened = summary.opened_fills[0]
    assert state["fills"][preexisting_fill.id].status is RotationFillStatus.CANCELLED
    assert opened.initial_ping_user_ids == tuple(range(103, 113))
    assert opened.fill_request.pinged_user_ids == tuple(range(101, 113))
    assert opened.remaining_candidate_count == 3
    assert opened.has_more_candidates is True


async def test_reconcile_departed_skips_refills_and_pings_when_blocked_roles_and_no_membership(
    monkeypatch: pytest.MonkeyPatch,
):
    _stub_server_config(monkeypatch, blocked_role_ids=(999,))
    now = utc_at(6, 10)
    rot = make_rotation(
        server_id=100,
        status=RotationStatus.RUNNING,
        started_at=utc_at(4, 0),
        horizon_end_utc=utc_at(10, 0),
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
                rot.id, slot.id, 10, utc_at(6, 0), source=RotationBlockSource.AUTO, state=RotationBlockState.CONFIRMED
            ),
            make_block(
                rot.id, slot.id, 10, utc_at(8, 0), source=RotationBlockSource.AUTO, state=RotationBlockState.UNCONFIRMED
            ),
        ],
    )
    loader = AsyncMock()

    summary = await reconcile_departed_guild_members(
        server_id=100,
        user_ids=(10,),
        now_utc=now,
        membership=None,
        uow_factory=uow_factory,
        candidate_loader=loader,
    )
    assert [ev.removed_user_id for ev in summary.evictions] == [10]
    assert state["members"] == [make_member(rot.id, 20)]
    assert state["blocks"] == {}
    assert state["fills"] == {}
    assert summary.opened_fills == ()
    loader.assert_not_awaited()


async def test_reconcile_departed_checks_blocked_roles_even_when_only_stopped_in_phase1(
    monkeypatch: pytest.MonkeyPatch,
):
    config_mock = _stub_server_config(monkeypatch, blocked_role_ids=(999,))
    now = utc_at(6, 10)
    rot = make_rotation(server_id=100, status=RotationStatus.STOPPED)
    uow_factory, state = build_shift_uow_factory(
        rotation=rot,
        members=(make_member(rot.id, 10), make_member(rot.id, 20)),
    )
    evict_mock = AsyncMock(return_value=())
    monkeypatch.setattr(departures_mod, "evict_users_for_rotation", evict_mock)

    await reconcile_departed_guild_members(
        server_id=100,
        user_ids=(10,),
        now_utc=now,
        membership=None,
        uow_factory=uow_factory,
    )
    config_mock.assert_awaited_once_with(server_id=100, use_cache=True)
    evict_mock.assert_awaited_once()
    assert evict_mock.await_args is not None
    assert evict_mock.await_args.kwargs["reschedule_future"] is False
    assert evict_mock.await_args.kwargs["open_imminent_fills"] is False
    assert state["members"] == [make_member(rot.id, 10), make_member(rot.id, 20)]
