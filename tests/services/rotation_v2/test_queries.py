"""Unit tests for `services.rotation_v2.queries`."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from data.rotation_v2.cache import RotationChannelCache
from data.rotation_v2.constants import (
    RotationAccess,
    RotationBlockSource,
    RotationBlockState,
    RotationStatus,
)
from data.rotation_v2.types import (
    CachedRotationChannelBinding,
    RotationBlockRecord,
    RotationLeaderRecord,
    RotationListEntry,
    RotationListPage,
    RotationMemberRecord,
    RotationMembersPage,
    RotationPlaytimeTotalRecord,
    RotationRecord,
    RotationSlotAutocompleteEntry,
    RotationSlotRecord,
    RotationSummary,
    RotationTeamAutocompleteEntry,
    RotationTeamRecord,
)
from services.availability.errors import AvailabilityError
from services.availability.types import AvailableUserWindow
from services.rotation_v2 import queries as queries_mod
from services.rotation_v2.common import RotationActor, RotationRef, TeamRef
from services.rotation_v2.errors import RotationV2ErrorCode, RotationV2ServiceError
from services.rotation_v2.queries import (
    get_rotation_availability,
    get_rotation_schedule,
    get_rotation_view,
    list_rotation_roster_page,
    list_rotations,
    search_rotations_autocomplete,
    search_slots_autocomplete,
    search_teams_autocomplete,
)
from utils.constants import MAX_BIGINT

NOW = datetime(2026, 12, 22, 6, 12, 0, tzinfo=UTC)
FLOOR_NOW = datetime(2026, 12, 22, 6, 0, 0, tzinfo=UTC)


def _rotation(*, status: RotationStatus = RotationStatus.STOPPED) -> RotationRecord:
    return RotationRecord(
        id=uuid4(),
        server_id=100,
        channel_id=200,
        name="Main",
        alias="main",
        access=RotationAccess.PUBLIC,
        description=None,
        role_id=None,
        status=status,
        horizon_end_utc=FLOOR_NOW + timedelta(hours=24) if status is RotationStatus.RUNNING else None,
        sticky_message_id=None,
        started_at=FLOOR_NOW if status is RotationStatus.RUNNING else None,
        created_by=1,
        created_at=FLOOR_NOW,
        updated_at=FLOOR_NOW,
    )


def _team(rotation_id, name: str, sort_order: int = 1) -> RotationTeamRecord:
    return RotationTeamRecord(
        id=uuid4(),
        rotation_id=rotation_id,
        name=name,
        sort_order=sort_order,
        created_at=FLOOR_NOW,
        updated_at=FLOOR_NOW,
    )


def _slot(rotation_id, team_id, name: str, sort_order: int = 1) -> RotationSlotRecord:
    return RotationSlotRecord(
        id=uuid4(),
        rotation_id=rotation_id,
        team_id=team_id,
        name=name,
        sort_order=sort_order,
        seeded_user_id=None,
        seeded_block_count=None,
        priority_user_ids=(),
        created_at=FLOOR_NOW,
        updated_at=FLOOR_NOW,
    )


def _make_uow(
    *,
    rotation: RotationRecord,
    teams: tuple[RotationTeamRecord, ...] = (),
    slots: tuple[RotationSlotRecord, ...] = (),
    members: tuple[RotationMemberRecord, ...] = (),
    leaders: tuple[RotationLeaderRecord, ...] = (),
    blocks: tuple[RotationBlockRecord, ...] = (),
    totals: tuple[RotationPlaytimeTotalRecord, ...] = (),
) -> Any:
    list_entry = RotationListEntry(
        rotation_id=rotation.id,
        server_id=100,
        channel_id=200,
        name=rotation.name,
        alias=rotation.alias,
        access=rotation.access,
        status=rotation.status,
        team_count=len(teams),
        slot_count=len(slots),
        member_count=len(members),
        leader_ids=tuple(leader.user_id for leader in leaders),
    )
    list_page = RotationListPage(entries=(list_entry,), page=0, page_size=25, total_count=1, total_pages=1)
    summary = RotationSummary(rotation=rotation, leader_ids=(), member_count=len(members), teams=())

    class _UoW:
        def __init__(self) -> None:
            self.rotations = SimpleNamespace(
                get=AsyncMock(return_value=rotation),
                list_page=AsyncMock(return_value=list_page),
                list_channel_bindings=AsyncMock(
                    return_value=(
                        CachedRotationChannelBinding(
                            server_id=100,
                            channel_id=rotation.channel_id,
                            rotation_id=rotation.id,
                            alias=rotation.alias,
                            status=rotation.status,
                        ),
                    )
                ),
                get_summary=AsyncMock(return_value=summary),
            )
            self.roster = SimpleNamespace(
                list_leaders=AsyncMock(return_value=leaders),
                list_all_members=AsyncMock(return_value=members),
                list_members_page=AsyncMock(
                    return_value=RotationMembersPage(
                        members=members,
                        page=0,
                        page_size=15,
                        total_count=len(members),
                        total_pages=1,
                    )
                ),
            )
            self.structure = SimpleNamespace(
                list_teams=AsyncMock(return_value=teams),
                list_slots=AsyncMock(return_value=slots),
                search_teams=AsyncMock(
                    return_value=tuple(
                        RotationTeamAutocompleteEntry(team_id=t.id, name=t.name, sort_order=t.sort_order) for t in teams
                    )
                ),
                search_slots=AsyncMock(
                    return_value=tuple(
                        RotationSlotAutocompleteEntry(
                            slot_id=s.id,
                            team_id=s.team_id,
                            team_name=teams[0].name if teams else "Team 1",
                            slot_name=s.name,
                            team_sort_order=1,
                            slot_sort_order=s.sort_order,
                        )
                        for s in slots
                    )
                ),
            )
            self.schedule = SimpleNamespace(
                get_blocks=AsyncMock(return_value=blocks),
            )
            self.playtime = SimpleNamespace(
                get_totals=AsyncMock(return_value=totals),
            )

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        @property
        def is_committed(self) -> bool:
            return False

        async def commit(self) -> None:
            return None

    return _UoW()


async def test_list_view_and_roster_page_with_classicrank_fallback(monkeypatch: pytest.MonkeyPatch):
    rot = _rotation()
    m1 = RotationMemberRecord(rotation_id=rot.id, user_id=10, joined_at=FLOOR_NOW, sort_order=1)
    m2 = RotationMemberRecord(rotation_id=rot.id, user_id=20, joined_at=FLOOR_NOW, sort_order=2)
    l1 = RotationLeaderRecord(rotation_id=rot.id, user_id=10, promoted_at=FLOOR_NOW, sort_order=1)
    t1 = RotationPlaytimeTotalRecord(rotation_id=rot.id, user_id=10, total_seconds=3600, updated_at=FLOOR_NOW)
    uow = _make_uow(rotation=rot, members=(m1, m2), leaders=(l1,), totals=(t1,))

    page = await list_rotations(server_id=100, uow_factory=lambda: uow)
    assert page.total_count == 1

    view = await get_rotation_view(
        server_id=100,
        rotation=RotationRef.by_id(rot.id),
        viewer_user_id=10,
        now_utc=NOW,
        uow_factory=lambda: uow,
    )
    assert view.rotation == rot
    # RotationRef.by_id skips the redundant rotations.get SELECT and queries get_summary directly.
    uow.rotations.get.assert_not_awaited()

    missing_chan_uow = _make_uow(rotation=rot, members=(m1, m2), leaders=(l1,), totals=(t1,))
    missing_chan_uow.rotations.get_summary.return_value = None
    with pytest.raises(RotationV2ServiceError) as exc:
        await get_rotation_view(
            server_id=100,
            rotation=RotationRef.by_channel(200),
            viewer_user_id=10,
            now_utc=NOW,
            uow_factory=lambda: missing_chan_uow,
        )
    assert exc.value.code is RotationV2ErrorCode.CHANNEL_NOT_BOUND

    monkeypatch.setattr(
        queries_mod,
        "get_first_user_characters",
        AsyncMock(return_value={10: SimpleNamespace(name="Hero"), 20: SimpleNamespace(name="Mage")}),
    )
    monkeypatch.setattr(
        queries_mod,
        "load_character_levels_by_user",
        AsyncMock(return_value={}),
    )

    roster_page = await list_rotation_roster_page(
        server_id=100,
        rotation=RotationRef.by_id(rot.id),
        uow_factory=lambda: uow,
    )
    assert len(roster_page.entries) == 2
    assert roster_page.entries[0].is_leader is True
    assert roster_page.entries[0].primary_character_name == "Hero"
    assert roster_page.entries[0].primary_character_level is None
    assert roster_page.entries[0].total_playtime_seconds == 3600
    assert roster_page.entries[1].is_leader is False
    assert roster_page.entries[1].total_playtime_seconds == 0

    # include_character_info=False skips character/ClassicRank lookups; empty roster short-circuits.
    chars_mock = AsyncMock()
    monkeypatch.setattr(queries_mod, "get_first_user_characters", chars_mock)
    no_char_page = await list_rotation_roster_page(
        server_id=100,
        rotation=RotationRef.by_id(rot.id),
        include_character_info=False,
        uow_factory=lambda: uow,
    )
    assert no_char_page.entries[0].primary_character_name is None
    chars_mock.assert_not_awaited()

    empty_uow = _make_uow(rotation=rot, members=(), leaders=())
    empty_page = await list_rotation_roster_page(
        server_id=100,
        rotation=RotationRef.by_id(rot.id),
        uow_factory=lambda: empty_uow,
    )
    assert empty_page.entries == ()
    assert empty_page.total_pages == 1
    empty_uow.roster.list_leaders.assert_not_awaited()

    # Invalid pagination (including > MAX_BIGINT) rejected before opening UoW; invalid alias_prefix skips UoW.
    bad_factory = lambda: (_ for _ in ()).throw(AssertionError("UoW should not open"))  # noqa: E731
    with pytest.raises(ValueError, match="page must be a non-negative integer"):
        await list_rotation_roster_page(
            server_id=100,
            rotation=RotationRef.by_id(rot.id),
            page=-1,
            uow_factory=bad_factory,
        )
    with pytest.raises(ValueError, match="page must be a non-negative integer"):
        await list_rotation_roster_page(
            server_id=100,
            rotation=RotationRef.by_id(rot.id),
            page=MAX_BIGINT + 1,
            uow_factory=bad_factory,
        )
    with pytest.raises(ValueError, match="page_size must be a positive integer"):
        await list_rotation_roster_page(
            server_id=100,
            rotation=RotationRef.by_id(rot.id),
            page_size=MAX_BIGINT + 1,
            uow_factory=bad_factory,
        )
    invalid_prefix_page = await list_rotations(
        server_id=100,
        alias_prefix="bad alias!",
        uow_factory=bad_factory,
    )
    assert invalid_prefix_page.entries == ()
    assert invalid_prefix_page.total_count == 0
    with pytest.raises(ValueError, match="Unsupported rotation status"):
        await list_rotations(
            server_id=100,
            status="running",  # type: ignore[arg-type]
            uow_factory=bad_factory,
        )


async def test_rotation_availability_timezone_and_ranking(monkeypatch: pytest.MonkeyPatch):
    rot = _rotation()
    m1 = RotationMemberRecord(rotation_id=rot.id, user_id=1, joined_at=FLOOR_NOW, sort_order=1)
    m2 = RotationMemberRecord(rotation_id=rot.id, user_id=2, joined_at=FLOOR_NOW, sort_order=2)
    m3 = RotationMemberRecord(rotation_id=rot.id, user_id=3, joined_at=FLOOR_NOW, sort_order=3)
    uow = _make_uow(rotation=rot, members=(m1, m2, m3))

    monkeypatch.setattr(queries_mod, "get_user_settings", AsyncMock(return_value=SimpleNamespace(timezone=None)))
    with pytest.raises(AvailabilityError):
        await get_rotation_availability(
            server_id=100,
            rotation=RotationRef.by_id(rot.id),
            requester_user_id=99,
            now_utc=NOW,
            uow_factory=lambda: uow,
        )

    monkeypatch.setattr(queries_mod, "get_user_settings", AsyncMock(return_value=SimpleNamespace(timezone="UTC")))
    monkeypatch.setattr(
        queries_mod,
        "resolve_available_users_at_utc",
        AsyncMock(
            return_value=(
                AvailableUserWindow(
                    user_id=1,
                    available_until_utc=NOW + timedelta(hours=1),
                    remaining=timedelta(hours=1),
                    extends_beyond_lookahead=False,
                ),
                AvailableUserWindow(
                    user_id=2,
                    available_until_utc=NOW + timedelta(hours=2),
                    remaining=timedelta(hours=2),
                    extends_beyond_lookahead=False,
                ),
                AvailableUserWindow(
                    user_id=3,
                    available_until_utc=NOW + timedelta(hours=3),
                    remaining=timedelta(hours=3),
                    extends_beyond_lookahead=False,
                ),
            )
        ),
    )
    monkeypatch.setattr(
        queries_mod,
        "get_first_user_characters",
        AsyncMock(return_value={1: SimpleNamespace(name="LowChar"), 2: SimpleNamespace(name="HighChar")}),
    )
    monkeypatch.setattr(
        queries_mod,
        "load_character_levels_by_user",
        AsyncMock(return_value={1: 120, 2: 180}),
    )

    avail = await get_rotation_availability(
        server_id=100,
        rotation=RotationRef.by_id(rot.id),
        requester_user_id=99,
        raw_when="in 1h",
        now_utc=NOW,
        uow_factory=lambda: uow,
    )
    assert avail.is_now is False
    assert avail.lookahead_days == 7
    assert [entry.user_id for entry in avail.entries] == [2, 1, 3]
    assert avail.entries[0].character_level == 180

    # Tie-breaking: unscanned character ahead of no character, and extends_beyond_lookahead ahead of bounded.
    monkeypatch.setattr(
        queries_mod,
        "resolve_available_users_at_utc",
        AsyncMock(
            return_value=(
                AvailableUserWindow(
                    user_id=1,
                    available_until_utc=NOW + timedelta(hours=1),
                    remaining=timedelta(hours=1),
                    extends_beyond_lookahead=False,
                ),
                AvailableUserWindow(
                    user_id=2,
                    available_until_utc=NOW + timedelta(hours=1),
                    remaining=timedelta(hours=1),
                    extends_beyond_lookahead=True,
                ),
                AvailableUserWindow(
                    user_id=3,
                    available_until_utc=NOW + timedelta(hours=5),
                    remaining=timedelta(hours=5),
                    extends_beyond_lookahead=False,
                ),
            )
        ),
    )
    monkeypatch.setattr(
        queries_mod,
        "get_first_user_characters",
        AsyncMock(return_value={1: SimpleNamespace(name="UnscannedA"), 2: SimpleNamespace(name="UnscannedB")}),
    )
    monkeypatch.setattr(queries_mod, "load_character_levels_by_user", AsyncMock(return_value={}))
    tie_avail = await get_rotation_availability(
        server_id=100,
        rotation=RotationRef.by_id(rot.id),
        requester_user_id=99,
        now_utc=NOW,
        lookahead_days=5,
        uow_factory=lambda: uow,
    )
    assert tie_avail.lookahead_days == 5
    assert [entry.user_id for entry in tie_avail.entries] == [2, 1, 3]

    # Empty roster and zero available users return empty results cleanly.
    empty_uow = _make_uow(rotation=rot, members=())
    empty_avail = await get_rotation_availability(
        server_id=100,
        rotation=RotationRef.by_id(rot.id),
        requester_user_id=99,
        now_utc=NOW,
        uow_factory=lambda: empty_uow,
    )
    assert empty_avail.total_member_count == 0
    assert empty_avail.entries == ()

    monkeypatch.setattr(queries_mod, "resolve_available_users_at_utc", AsyncMock(return_value=()))
    none_avail = await get_rotation_availability(
        server_id=100,
        rotation=RotationRef.by_id(rot.id),
        requester_user_id=99,
        now_utc=NOW,
        uow_factory=lambda: uow,
    )
    assert none_avail.total_member_count == 3
    assert none_avail.entries == ()


async def test_rotation_schedule_stopped_and_running():
    stopped = _rotation(status=RotationStatus.STOPPED)
    t1 = _team(stopped.id, "ch19", 1)
    s1 = _slot(stopped.id, t1.id, "Top", 1)

    stopped_uow = _make_uow(rotation=stopped, teams=(t1,), slots=(s1,))
    stopped_view = await get_rotation_schedule(
        server_id=100,
        rotation=RotationRef.by_id(stopped.id),
        now_utc=NOW,
        window_hours=2,
        uow_factory=lambda: stopped_uow,
    )
    assert stopped_view.window_start_utc == FLOOR_NOW
    assert stopped_view.window_end_utc == FLOOR_NOW + timedelta(hours=2)
    assert stopped_view.rows[0].runs == ()
    assert len(stopped_view.rows[0].open_gaps) == 1

    running = _rotation(status=RotationStatus.RUNNING)
    rt1 = _team(running.id, "ch19", 1)
    rs1 = _slot(running.id, rt1.id, "Top", 1)
    b1 = RotationBlockRecord(
        slot_id=rs1.id,
        block_start_utc=FLOOR_NOW,
        rotation_id=running.id,
        server_id=100,
        user_id=5,
        source=RotationBlockSource.AUTO,
        state=RotationBlockState.CONFIRMED,
        starts_new_stint=False,
        created_at=FLOOR_NOW,
        updated_at=FLOOR_NOW,
    )
    b2 = RotationBlockRecord(
        slot_id=rs1.id,
        block_start_utc=FLOOR_NOW + timedelta(minutes=30),
        rotation_id=running.id,
        server_id=100,
        user_id=5,
        source=RotationBlockSource.AUTO,
        state=RotationBlockState.CONFIRMED,
        starts_new_stint=False,
        created_at=FLOOR_NOW,
        updated_at=FLOOR_NOW,
    )
    running_uow = _make_uow(rotation=running, teams=(rt1,), slots=(rs1,), blocks=(b1, b2))
    running_view = await get_rotation_schedule(
        server_id=100,
        rotation=RotationRef.by_id(running.id),
        now_utc=NOW,
        window_hours=2,
        uow_factory=lambda: running_uow,
    )
    assert len(running_view.rows[0].runs) == 1
    assert running_view.rows[0].runs[0].block_count == 2
    assert len(running_view.rows[0].open_gaps) == 1
    assert running_view.rows[0].open_gaps[0].start_utc == FLOOR_NOW + timedelta(hours=1)
    assert running_uow.schedule.get_blocks.await_args.args[0].team_id == rt1.id

    # Zero teams with no filter returns empty; explicit team on zero teams raises TEAM_NOT_FOUND.
    no_teams_uow = _make_uow(rotation=running, teams=(), slots=())
    no_teams_view = await get_rotation_schedule(
        server_id=100,
        rotation=RotationRef.by_id(running.id),
        now_utc=NOW,
        uow_factory=lambda: no_teams_uow,
    )
    assert no_teams_view.selected_team is None
    assert no_teams_view.rows == ()
    with pytest.raises(RotationV2ServiceError) as exc:
        await get_rotation_schedule(
            server_id=100,
            rotation=RotationRef.by_id(running.id),
            team="ch19",
            now_utc=NOW,
            uow_factory=lambda: no_teams_uow,
        )
    assert exc.value.code is RotationV2ErrorCode.TEAM_NOT_FOUND

    no_slots_uow = _make_uow(rotation=running, teams=(rt1,), slots=())
    no_slots_view = await get_rotation_schedule(
        server_id=100,
        rotation=RotationRef.by_id(running.id),
        team="CH19",
        now_utc=NOW,
        uow_factory=lambda: no_slots_uow,
    )
    assert no_slots_view.selected_team == rt1
    assert no_slots_view.rows == ()


async def test_autocomplete_helpers():
    rot = _rotation()
    t1 = _team(rot.id, "ch19", 1)
    s1 = _slot(rot.id, t1.id, "Top", 1)
    uow = _make_uow(rotation=rot, teams=(t1,), slots=(s1,))
    uow.structure.search_teams.return_value = (
        RotationTeamAutocompleteEntry(team_id=t1.id, name=t1.name, sort_order=t1.sort_order),
    )

    # Invalid status is rejected even when admin_only=True hides results from non-admins.
    with pytest.raises(ValueError, match="Unsupported rotation status"):
        await search_rotations_autocomplete(
            server_id=100,
            actor=RotationActor(user_id=2, is_server_admin=False),
            admin_only=True,
            status="running",  # type: ignore[arg-type]
            uow_factory=lambda: (_ for _ in ()).throw(AssertionError("UoW should not open")),
        )

    # leader_or_admin_only=True without actor raises ValueError.
    with pytest.raises(ValueError, match="actor is required"):
        await search_teams_autocomplete(
            server_id=100,
            channel_id=200,
            actor=None,
            leader_or_admin_only=True,
            uow_factory=lambda: uow,
        )

    # Admin-only hides suggestions from non-admins.
    assert (
        await search_rotations_autocomplete(
            server_id=100,
            actor=RotationActor(user_id=2, is_server_admin=False),
            admin_only=True,
            uow_factory=lambda: uow,
        )
        == ()
    )
    assert (
        len(
            await search_rotations_autocomplete(
                server_id=100,
                actor=RotationActor(user_id=1, is_server_admin=True),
                admin_only=True,
                limit=50,
                uow_factory=lambda: uow,
            )
        )
        == 1
    )

    # Invalid alias prefix short-circuits before opening a DB session.
    assert (
        await search_rotations_autocomplete(
            server_id=100,
            actor=RotationActor(user_id=1, is_server_admin=True),
            prefix="bad alias!",
            uow_factory=lambda: (_ for _ in ()).throw(AssertionError("UoW should not open")),
        )
        == ()
    )

    # Cache miss in channel autocomplete uses the injected uow_factory loader.
    cold_cache = RotationChannelCache()
    assert (
        len(
            await search_teams_autocomplete(
                server_id=100,
                channel_id=200,
                channel_cache=cold_cache,
                uow_factory=lambda: uow,
            )
        )
        == 1
    )
    uow.rotations.list_channel_bindings.assert_awaited_once_with(server_id=100)

    # Unbound channel returns () immediately via cache.
    cache = RotationChannelCache()
    assert cache.put_server_bindings(server_id=100, bindings=()) is True
    assert (
        await search_teams_autocomplete(
            server_id=100,
            channel_id=200,
            channel_cache=cache,
            uow_factory=lambda: uow,
        )
        == ()
    )

    binding = CachedRotationChannelBinding(
        server_id=100,
        channel_id=200,
        rotation_id=rot.id,
        alias=rot.alias,
        status=rot.status,
    )
    assert cache.put_server_bindings(server_id=100, bindings=(binding,)) is True

    # Non-leader denied on leader_or_admin_only (checked authoritatively by channel_id, not cached rotation_id).
    stale_binding = CachedRotationChannelBinding(
        server_id=100,
        channel_id=200,
        rotation_id=uuid4(),
        alias="stale",
        status=rot.status,
    )
    stale_cache = RotationChannelCache()
    assert stale_cache.put_server_bindings(server_id=100, bindings=(stale_binding,)) is True
    assert (
        await search_teams_autocomplete(
            server_id=100,
            channel_id=200,
            actor=RotationActor(user_id=9, is_server_admin=False),
            leader_or_admin_only=True,
            channel_cache=stale_cache,
            uow_factory=lambda: uow,
        )
        == ()
    )
    assert uow.rotations.get.await_args.args[0].channel_id == 200
    assert uow.rotations.get.await_args.args[0].rotation_id is None

    assert (
        await search_slots_autocomplete(
            server_id=100,
            channel_id=200,
            actor=RotationActor(user_id=9, is_server_admin=False),
            leader_or_admin_only=True,
            team="CH19",
            channel_cache=stale_cache,
            uow_factory=lambda: uow,
        )
        == ()
    )
    uow.rotations.get.reset_mock()
    assert (
        len(
            await search_teams_autocomplete(
                server_id=100,
                channel_id=200,
                actor=RotationActor(user_id=1, is_server_admin=True),
                leader_or_admin_only=True,
                channel_cache=cache,
                uow_factory=lambda: uow,
            )
        )
        == 1
    )
    # Server admins bypass leader lookup so rotations.get is skipped.
    uow.rotations.get.assert_not_awaited()

    assert (
        len(
            await search_slots_autocomplete(
                server_id=100,
                channel_id=200,
                actor=RotationActor(user_id=1, is_server_admin=True),
                leader_or_admin_only=True,
                channel_cache=cache,
                uow_factory=lambda: uow,
            )
        )
        == 1
    )
    uow.rotations.get.assert_not_awaited()

    # Blank or invisible-only team filters are treated as unfiltered for both str and TeamRef.
    assert (
        len(
            await search_slots_autocomplete(
                server_id=100,
                channel_id=200,
                team="   ",
                channel_cache=cache,
                uow_factory=lambda: uow,
            )
        )
        == 1
    )
    assert uow.structure.search_slots.await_args.args[0].team_id is None
    assert (
        len(
            await search_slots_autocomplete(
                server_id=100,
                channel_id=200,
                team="\u200b",
                channel_cache=cache,
                uow_factory=lambda: uow,
            )
        )
        == 1
    )
    assert uow.structure.search_slots.await_args.args[0].team_id is None
    assert (
        len(
            await search_slots_autocomplete(
                server_id=100,
                channel_id=200,
                team=TeamRef.by_name("   "),
                channel_cache=cache,
                uow_factory=lambda: uow,
            )
        )
        == 1
    )
    assert uow.structure.search_slots.await_args.args[0].team_id is None

    # Missing team name filter returns () gracefully; TeamRef.by_id passes team_id directly.
    assert (
        await search_slots_autocomplete(
            server_id=100,
            channel_id=200,
            team="unknown",
            channel_cache=cache,
            uow_factory=lambda: uow,
        )
        == ()
    )
    assert (
        len(
            await search_slots_autocomplete(
                server_id=100,
                channel_id=200,
                team="CH19",
                channel_cache=cache,
                uow_factory=lambda: uow,
            )
        )
        == 1
    )
    assert (
        len(
            await search_slots_autocomplete(
                server_id=100,
                channel_id=200,
                team=TeamRef.by_id(t1.id),
                channel_cache=cache,
                uow_factory=lambda: uow,
            )
        )
        == 1
    )
    assert uow.structure.search_slots.await_args.args[0].team_id == t1.id

    with pytest.raises(ValueError, match="limit must be a positive integer"):
        await search_rotations_autocomplete(
            server_id=100,
            actor=RotationActor(user_id=1),
            limit=0,
            uow_factory=lambda: uow,
        )
