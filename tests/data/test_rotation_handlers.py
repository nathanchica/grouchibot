from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError

from data import client
from data.common.errors import (
    DuplicateRecordError,
    PartyCapacityError,
    PartyChannelAlreadyAssignedError,
    PartyLeaderCapacityError,
)
from data.party.constants import (
    PARTY_ALIAS_MAX_LENGTH,
    PARTY_DESCRIPTION_MAX_LENGTH,
    PARTY_MAX_LEADERS,
    PARTY_MAX_MEMBERS,
    PARTY_NAME_MAX_LENGTH,
    PartyAccess,
    PartyCategory,
    PartyKind,
    PartyMembershipType,
)
from data.party.models import Party, PartyLeader, PartyMember
from data.party.validators import PartyFieldErrorType
from data.rotation import cache as rotation_cache
from data.rotation.constants import ROTATION_DEFAULT_TEAM_NAME, RotationCheckinStatus, RotationStatus
from data.rotation.executors import (
    common as common_executors,
)
from data.rotation.executors import (
    roster as roster_executors,
)
from data.rotation.executors import (
    rotations as rotation_executors,
)
from data.rotation.models import Rotation, RotationTeam
from data.rotation.mutations.roster import (
    create_rotation_leaders,
    create_rotation_members,
    delete_rotation_leaders,
    remove_rotation_member,
)
from data.rotation.mutations.rotations import (
    create_rotation,
    delete_rotation,
    update_rotation,
)
from data.rotation.queries import (
    get_rotation,
    get_rotation_members,
    get_rotation_summary,
    get_rotations,
)
from data.rotation.types import (
    CachedChannelBinding,
    RotationListEntry,
    RotationSummary,
    RotationTeamSummary,
    VacatedRotationShift,
)
from data.rotation.validators import CreateRotationInput, UpdateRotationInput


class _StatefulFakeSession:
    def __init__(self) -> None:
        self.expired_all_calls: int = 0
        self.expire_all = MagicMock(side_effect=self._on_expire_all)

    def _on_expire_all(self) -> None:
        self.expired_all_calls += 1


@pytest.fixture(autouse=True)
def _fake_client(monkeypatch: pytest.MonkeyPatch) -> _StatefulFakeSession:
    rotation_cache.clear_rotation_channel_cache()
    fake_session = _StatefulFakeSession()

    @asynccontextmanager
    async def _fake_session_ctx() -> AsyncIterator[_StatefulFakeSession]:
        yield fake_session

    monkeypatch.setattr(client, "get_session", _fake_session_ctx)
    monkeypatch.setattr(client, "get_transaction", _fake_session_ctx)
    return fake_session


def _make_rotation(
    *,
    curr_time: datetime,
    alias: str = "hene",
    channel_id: int = 555,
    status: RotationStatus = RotationStatus.STOPPED,
    leader_ids: list[int] | None = None,
    member_ids: list[int] | None = None,
) -> Rotation:
    rid = uuid4()
    party = Party(
        id=rid,
        server_id=111,
        name="Henesys",
        alias=alias,
        category=PartyCategory.TRAINING,
        access=PartyAccess.PUBLIC,
        party_kind=PartyKind.ROTATION,
        channel_id=channel_id,
        created_by=222,
        created_at=curr_time,
        updated_at=curr_time,
        leaders=[PartyLeader(party_id=rid, user_id=uid, promoted_at=curr_time) for uid in (leader_ids or [222])],
        members=[
            PartyMember(
                party_id=rid,
                user_id=uid,
                membership_type=PartyMembershipType.PERMANENT,
                joined_at=curr_time,
            )
            for uid in (member_ids or [])
        ],
    )
    return Rotation(
        id=rid,
        server_id=111,
        party_kind=PartyKind.ROTATION,
        status=status,
        created_at=curr_time,
        updated_at=curr_time,
        party=party,
        teams=[RotationTeam(rotation_id=rid, name=ROTATION_DEFAULT_TEAM_NAME)],
    )


def _integrity_error(*, sqlstate: str, constraint_name: str | None = None) -> IntegrityError:
    orig = Exception("integrity error")
    orig.sqlstate = sqlstate  # type: ignore[attr-defined]
    if constraint_name is not None:
        orig.diag = type("Diag", (), {"constraint_name": constraint_name})()  # type: ignore[attr-defined]
    return IntegrityError("stmt", {}, orig)


async def test_rotation_query_handlers(monkeypatch: pytest.MonkeyPatch):
    t0 = datetime(2026, 12, 14, 12, 0, 0, tzinfo=UTC)
    rotation = _make_rotation(curr_time=t0)
    select_mock = AsyncMock(return_value=rotation)
    monkeypatch.setattr(rotation_executors, "select_rotation", select_mock)

    assert await get_rotation(server_id="111", alias=" HENE ") is rotation
    assert select_mock.await_args.kwargs["alias"] == "hene"
    assert await get_rotation(server_id="111", channel_id="555") is rotation
    assert select_mock.await_args.kwargs["channel_id"] == 555

    with pytest.raises(ValueError, match="One of rotation_id, alias, or channel_id"):
        await get_rotation(server_id=111)
    with pytest.raises(ValueError, match="Provide only one"):
        await get_rotation(server_id=111, rotation_id=uuid4(), alias="hene")
    with pytest.raises(ValueError, match="server_id is required"):
        await get_rotation(channel_id=555)

    # Impossible alias_prefix short-circuits before hitting executors
    count_mock = AsyncMock(return_value=1)
    monkeypatch.setattr(rotation_executors, "count_rotations", count_mock)
    invalid_prefix_page = await get_rotations(server_id=111, alias_prefix="bad prefix!")
    assert invalid_prefix_page.entries == ()
    assert invalid_prefix_page.total_count == 0
    count_mock.assert_not_awaited()

    entry = RotationListEntry(
        rotation_id=rotation.id,
        server_id=111,
        name="Henesys",
        alias="hene",
        access=PartyAccess.PUBLIC,
        channel_id=555,
        status=RotationStatus.STOPPED,
        team_count=1,
        slot_count=0,
        member_count=0,
        leader_ids=(222,),
    )
    select_page_mock = AsyncMock(return_value=[entry])
    monkeypatch.setattr(rotation_executors, "select_rotations_page", select_page_mock)
    page = await get_rotations(server_id=111, alias_prefix="he", status="stopped")
    assert page.entries == (entry,)
    assert count_mock.await_args.kwargs["status"] == RotationStatus.STOPPED
    assert select_page_mock.await_args.kwargs["status"] == RotationStatus.STOPPED

    # Summary
    summary = RotationSummary(
        rotation_id=rotation.id,
        server_id=111,
        name="Henesys",
        alias="hene",
        access=PartyAccess.PUBLIC,
        description=None,
        role_id=None,
        channel_id=555,
        status=RotationStatus.STOPPED,
        horizon_end_utc=None,
        sticky_message_id=None,
        started_at=None,
        leader_ids=(222,),
        member_count=0,
        teams=(RotationTeamSummary(team_id=uuid4(), name="Team 1", sort_order=1, slot_count=0),),
        is_member=False,
    )
    monkeypatch.setattr(rotation_executors, "select_rotation_summary", AsyncMock(return_value=summary))
    assert await get_rotation_summary(server_id=111, channel_id=555, member_user_id=222) is summary

    # Members missing vs paginated
    monkeypatch.setattr(common_executors, "resolve_rotation_id", AsyncMock(return_value=None))
    assert await get_rotation_members(server_id=111, channel_id=555) is None

    monkeypatch.setattr(common_executors, "resolve_rotation_id", AsyncMock(return_value=rotation.id))
    monkeypatch.setattr(roster_executors, "count_rotation_members", AsyncMock(return_value=1))
    member = PartyMember(party_id=rotation.id, user_id=222, membership_type=PartyMembershipType.PERMANENT)
    monkeypatch.setattr(roster_executors, "select_rotation_members_page", AsyncMock(return_value=[member]))
    members_page = await get_rotation_members(server_id=111, channel_id=555)
    assert members_page is not None
    assert members_page.members == (member,)
    assert members_page.total_count == 1


async def test_create_rotation_provisions_defaults_and_syncs_cache(monkeypatch: pytest.MonkeyPatch):
    t0 = datetime(2026, 12, 14, 12, 0, 0, tzinfo=UTC)
    monkeypatch.setattr(common_executors, "select_all_channel_bindings", AsyncMock(return_value=[]))
    await rotation_cache.load_rotation_channel_cache()
    monkeypatch.setattr(common_executors, "select_channel_binding_by_channel_id", AsyncMock(return_value=None))
    insert_mock = AsyncMock(side_effect=lambda *, session, rotation: rotation)
    monkeypatch.setattr(rotation_executors, "insert_rotation", insert_mock)

    created = await create_rotation(
        server_id="111",
        name="  Henesys   Map ",
        alias=" HENE ",
        creator_id="222",
        channel_id="555",
        curr_time=t0,
        role_id="888",
    )
    assert created.party.party_kind is PartyKind.ROTATION
    assert created.party.category is PartyCategory.TRAINING
    assert created.party.name == "Henesys Map"
    assert created.party.alias == "hene"
    assert created.party.channel_id == 555
    assert created.party.role_id == 888
    assert created.party.leader_ids == [222]
    assert created.party.members == []
    assert created.status is RotationStatus.STOPPED
    assert [team.name for team in created.teams] == [ROTATION_DEFAULT_TEAM_NAME]

    cached = rotation_cache.peek_cached_channel_binding(server_id=111, channel_id=555)
    assert cached == CachedChannelBinding(
        server_id=111,
        channel_id=555,
        party_id=created.id,
        party_kind=PartyKind.ROTATION,
        alias="hene",
        rotation_status=RotationStatus.STOPPED,
    )

    # Channel conflict pre-check preserves owner_alias and owner_party_kind
    monkeypatch.setattr(
        common_executors,
        "select_channel_binding_by_channel_id",
        AsyncMock(
            return_value=CachedChannelBinding(
                server_id=111,
                channel_id=555,
                party_id=uuid4(),
                party_kind=PartyKind.ROTATION,
                alias="other",
                rotation_status=RotationStatus.RUNNING,
            )
        ),
    )
    with pytest.raises(PartyChannelAlreadyAssignedError) as conflict_exc:
        await create_rotation(
            server_id=111,
            name="Henesys",
            alias="hene2",
            creator_id=222,
            channel_id=555,
            curr_time=t0,
        )
    assert conflict_exc.value.owner_alias == "other"
    assert conflict_exc.value.owner_party_kind == "rotation"

    # Unique violation translations
    monkeypatch.setattr(common_executors, "select_channel_binding_by_channel_id", AsyncMock(return_value=None))
    monkeypatch.setattr(
        rotation_executors,
        "insert_rotation",
        AsyncMock(side_effect=_integrity_error(sqlstate="23505", constraint_name="uq_parties_server_id_alias")),
    )
    with pytest.raises(DuplicateRecordError, match="alias 'hene'"):
        await create_rotation(
            server_id=111,
            name="Henesys",
            alias="hene",
            creator_id=222,
            channel_id=555,
            curr_time=t0,
        )

    monkeypatch.setattr(
        rotation_executors,
        "insert_rotation",
        AsyncMock(side_effect=_integrity_error(sqlstate="23505", constraint_name="uq_parties_server_channel_id")),
    )
    with pytest.raises(PartyChannelAlreadyAssignedError) as race_exc:
        await create_rotation(
            server_id=111,
            name="Henesys",
            alias="hene",
            creator_id=222,
            channel_id=555,
            curr_time=t0,
        )
    assert race_exc.value.channel_id == 555
    assert race_exc.value.owner_alias is None
    assert race_exc.value.owner_party_kind is None


async def test_update_and_delete_rotation_cache_and_validation(monkeypatch: pytest.MonkeyPatch):
    t0 = datetime(2026, 12, 14, 12, 0, 0, tzinfo=UTC)
    rotation = _make_rotation(curr_time=t0, status=RotationStatus.RUNNING)
    monkeypatch.setattr(
        common_executors,
        "select_all_channel_bindings",
        AsyncMock(
            return_value=[
                CachedChannelBinding(
                    server_id=111,
                    channel_id=555,
                    party_id=rotation.id,
                    party_kind=PartyKind.ROTATION,
                    alias="hene",
                    rotation_status=RotationStatus.RUNNING,
                )
            ]
        ),
    )
    await rotation_cache.load_rotation_channel_cache()
    monkeypatch.setattr(common_executors, "lock_rotation_for_update", AsyncMock(return_value=rotation))

    # Reject channel_id=None
    with pytest.raises(ValidationError):
        await update_rotation(
            rotation_id=rotation.id,
            server_id=111,
            curr_time=t0,
            channel_id=None,  # type: ignore[arg-type]
        )

    # No-op fast path skips DB updates
    update_party_mock = AsyncMock(return_value=True)
    touch_mock = AsyncMock()
    monkeypatch.setattr(rotation_executors, "update_rotation_party_row", update_party_mock)
    monkeypatch.setattr(common_executors, "touch_rotation_updated_at", touch_mock)
    assert await update_rotation(rotation_id=rotation.id, server_id=111, curr_time=t0) is rotation
    update_party_mock.assert_not_awaited()
    touch_mock.assert_not_awaited()

    # Channel move clears sticky_message_id and updates channel cache
    monkeypatch.setattr(common_executors, "select_channel_binding_by_channel_id", AsyncMock(return_value=None))
    moved_rotation = _make_rotation(curr_time=t0, alias="hene2", channel_id=666, status=RotationStatus.RUNNING)
    moved_rotation.id = rotation.id
    moved_rotation.party.id = rotation.id
    monkeypatch.setattr(rotation_executors, "select_rotation", AsyncMock(return_value=moved_rotation))

    updated = await update_rotation(
        rotation_id=rotation.id,
        server_id=111,
        curr_time=t0,
        alias="hene2",
        channel_id=666,
    )
    assert updated is moved_rotation
    assert touch_mock.await_args.kwargs["clear_sticky_message_id"] is True
    assert rotation_cache.peek_cached_channel_binding(server_id=111, channel_id=666) == CachedChannelBinding(
        server_id=111,
        channel_id=666,
        party_id=rotation.id,
        party_kind=PartyKind.ROTATION,
        alias="hene2",
        rotation_status=RotationStatus.RUNNING,
    )

    # Delete removes from cache; missing returns None
    monkeypatch.setattr(rotation_executors, "delete_rotation_row", AsyncMock(return_value=moved_rotation))
    deleted = await delete_rotation(rotation_id=rotation.id, server_id=111)
    assert deleted is moved_rotation
    assert rotation_cache.peek_cached_channel_binding(server_id=111, channel_id=666) is None

    monkeypatch.setattr(rotation_executors, "delete_rotation_row", AsyncMock(return_value=None))
    assert await delete_rotation(rotation_id=rotation.id, server_id=111) is None


async def test_rotation_members_and_shared_removal_cleanup(monkeypatch: pytest.MonkeyPatch):
    t0 = datetime(2026, 12, 14, 12, 0, 0, tzinfo=UTC)
    rotation = _make_rotation(curr_time=t0, member_ids=[222])
    monkeypatch.setattr(common_executors, "lock_rotation_for_update", AsyncMock(return_value=rotation))

    # Add members: deduplicates and skips existing
    ins_members_mock = AsyncMock()
    touch_mock = AsyncMock()
    monkeypatch.setattr(roster_executors, "insert_rotation_member_rows", ins_members_mock)
    monkeypatch.setattr(common_executors, "touch_rotation_updated_at", touch_mock)
    reloaded = _make_rotation(curr_time=t0, member_ids=[222, 333, 444])
    reloaded.id = rotation.id
    reloaded.party.id = rotation.id
    monkeypatch.setattr(rotation_executors, "select_rotation", AsyncMock(return_value=reloaded))

    add_res = await create_rotation_members(
        rotation_id=rotation.id,
        server_id=111,
        user_ids=[222, 333, 444, 333],
        curr_time=t0,
    )
    assert add_res is not None
    assert add_res.created_user_ids == (333, 444)
    assert add_res.skipped_user_ids == (222,)
    assert len(ins_members_mock.await_args.kwargs["members"]) == 2

    # Capacity guard
    full_rotation = _make_rotation(curr_time=t0, member_ids=list(range(1, PARTY_MAX_MEMBERS + 1)))
    monkeypatch.setattr(common_executors, "lock_rotation_for_update", AsyncMock(return_value=full_rotation))
    with pytest.raises(PartyCapacityError):
        await create_rotation_members(
            rotation_id=full_rotation.id,
            server_id=111,
            user_ids=[999999],
            curr_time=t0,
        )

    # Stray temporary rows are not counted toward capacity and are converted when re-added
    near_full_rotation = _make_rotation(curr_time=t0, member_ids=list(range(1, PARTY_MAX_MEMBERS)))
    near_full_rotation.party.members.append(
        PartyMember(
            party_id=near_full_rotation.id,
            user_id=888888,
            membership_type=PartyMembershipType.TEMPORARY,
            joined_at=t0 - timedelta(hours=1),
            expires_at=t0 + timedelta(hours=1),
        )
    )
    monkeypatch.setattr(common_executors, "lock_rotation_for_update", AsyncMock(return_value=near_full_rotation))
    ins_members_mock.reset_mock()
    conv_res = await create_rotation_members(
        rotation_id=near_full_rotation.id,
        server_id=111,
        user_ids=[888888],
        curr_time=t0,
    )
    assert conv_res is not None
    assert conv_res.created_user_ids == (888888,)
    assert conv_res.skipped_user_ids == ()
    assert [row.user_id for row in ins_members_mock.await_args.kwargs["members"]] == [888888]

    # Shared removal helper: no-op skips touch & reload
    monkeypatch.setattr(common_executors, "lock_rotation_for_update", AsyncMock(return_value=rotation))
    monkeypatch.setattr(roster_executors, "delete_rotation_member_row", AsyncMock(return_value=False))
    monkeypatch.setattr(roster_executors, "delete_rotation_slot_priorities_for_user", AsyncMock(return_value=0))
    monkeypatch.setattr(roster_executors, "clear_rotation_slot_seeds_for_user", AsyncMock(return_value=[]))
    monkeypatch.setattr(roster_executors, "vacate_rotation_shifts_for_user", AsyncMock(return_value=[]))
    touch_mock.reset_mock()

    noop_rem = await remove_rotation_member(
        rotation_id=rotation.id,
        server_id=111,
        user_id=999,
        curr_time=t0,
    )
    assert noop_rem is not None
    assert noop_rem.removed is False
    assert noop_rem.rotation is rotation
    touch_mock.assert_not_awaited()

    # Shared removal helper: cleans up all 4 domains even if member row was already absent
    seed_slot_id = uuid4()
    vacated_shift = VacatedRotationShift(
        shift_id=uuid4(),
        slot_id=seed_slot_id,
        user_id=333,
        original_start_utc=t0 - timedelta(hours=1),
        original_end_utc=t0 + timedelta(hours=1),
        vacated_start_utc=t0,
        vacated_end_utc=t0 + timedelta(hours=1),
        was_active=True,
        checkin_status=RotationCheckinStatus.CONFIRMED,
    )
    monkeypatch.setattr(roster_executors, "delete_rotation_member_row", AsyncMock(return_value=False))
    monkeypatch.setattr(roster_executors, "delete_rotation_slot_priorities_for_user", AsyncMock(return_value=2))
    monkeypatch.setattr(roster_executors, "clear_rotation_slot_seeds_for_user", AsyncMock(return_value=[seed_slot_id]))
    monkeypatch.setattr(roster_executors, "vacate_rotation_shifts_for_user", AsyncMock(return_value=[vacated_shift]))

    rem_res = await remove_rotation_member(
        rotation_id=rotation.id,
        server_id=111,
        user_id=333,
        curr_time=t0,
    )
    assert rem_res is not None
    assert rem_res.removed is False
    assert rem_res.priorities_deleted == 2
    assert rem_res.cleared_seed_slot_ids == (seed_slot_id,)
    assert rem_res.vacated_shifts == (vacated_shift,)
    touch_mock.assert_awaited_once()


async def test_rotation_leaders_create_and_delete(monkeypatch: pytest.MonkeyPatch):
    t0 = datetime(2026, 12, 14, 12, 0, 0, tzinfo=UTC)
    rotation = _make_rotation(curr_time=t0, leader_ids=[222])
    monkeypatch.setattr(common_executors, "lock_rotation_for_update", AsyncMock(return_value=rotation))
    monkeypatch.setattr(roster_executors, "insert_rotation_leader_rows", AsyncMock())
    monkeypatch.setattr(common_executors, "touch_rotation_updated_at", AsyncMock())
    monkeypatch.setattr(rotation_executors, "select_rotation", AsyncMock(return_value=rotation))

    promote_res = await create_rotation_leaders(
        rotation_id=rotation.id,
        server_id=111,
        user_ids=[222, 333, 333],
        curr_time=t0,
    )
    assert promote_res is not None
    assert promote_res.created_user_ids == (333,)
    assert promote_res.skipped_user_ids == (222,)

    full_leaders = _make_rotation(curr_time=t0, leader_ids=list(range(1, PARTY_MAX_LEADERS + 1)))
    monkeypatch.setattr(common_executors, "lock_rotation_for_update", AsyncMock(return_value=full_leaders))
    with pytest.raises(PartyLeaderCapacityError):
        await create_rotation_leaders(
            rotation_id=full_leaders.id,
            server_id=111,
            user_ids=[999999],
            curr_time=t0,
        )

    # Demoting the last leader is allowed (leaderless rotation)
    monkeypatch.setattr(common_executors, "lock_rotation_for_update", AsyncMock(return_value=rotation))
    monkeypatch.setattr(roster_executors, "delete_rotation_leader_rows", AsyncMock(return_value=[222]))
    demote_res = await delete_rotation_leaders(
        rotation_id=rotation.id,
        server_id=111,
        user_ids=[222, 999],
        curr_time=t0,
    )
    assert demote_res is not None
    assert demote_res.deleted_user_ids == (222,)
    assert demote_res.skipped_user_ids == (999,)


def test_rotation_data_validators_emit_structured_custom_errors() -> None:
    t0 = datetime(2026, 12, 14, 12, 0, 0, tzinfo=UTC)
    rid = uuid4()

    with pytest.raises(ValidationError) as create_exc:
        CreateRotationInput(
            server_id=111,
            name="   ",
            alias="create",
            creator_id=222,
            channel_id=555,
            curr_time=t0,
            description="x" * (PARTY_DESCRIPTION_MAX_LENGTH + 1),
        )
    create_errors = create_exc.value.errors()
    assert [(err["type"], err["loc"], err.get("ctx")) for err in create_errors] == [
        (PartyFieldErrorType.NAME_MISSING, ("name",), {"max_length": PARTY_NAME_MAX_LENGTH}),
        (PartyFieldErrorType.ALIAS_RESERVED, ("alias",), {"alias": "create"}),
        (PartyFieldErrorType.DESCRIPTION_TOO_LONG, ("description",), {"field_name": "description", "max_length": 50}),
    ]

    with pytest.raises(ValidationError) as missing_alias_exc:
        CreateRotationInput(
            server_id=111,
            name="Henesys",
            alias="   ",
            creator_id=222,
            channel_id=555,
            curr_time=t0,
        )
    assert [(err["type"], err["loc"], err.get("ctx")) for err in missing_alias_exc.value.errors()] == [
        (PartyFieldErrorType.ALIAS_MISSING, ("alias",), {"max_length": PARTY_ALIAS_MAX_LENGTH}),
    ]

    # UpdateRotationInput should emit clean PartyFieldErrorType entries with zero UnsetType union noise.
    with pytest.raises(ValidationError) as update_exc:
        UpdateRotationInput(
            rotation_id=rid,
            server_id=111,
            curr_time=t0,
            name="n" * (PARTY_NAME_MAX_LENGTH + 1),
            alias="bad alias!",
            description="d" * (PARTY_DESCRIPTION_MAX_LENGTH + 1),
        )
    update_errors = update_exc.value.errors()
    assert [(err["type"], err["loc"], err.get("ctx")) for err in update_errors] == [
        (PartyFieldErrorType.NAME_TOO_LONG, ("name",), {"max_length": PARTY_NAME_MAX_LENGTH}),
        (
            PartyFieldErrorType.ALIAS_INVALID_FORMAT,
            ("alias",),
            {"alias": "bad alias!", "max_length": PARTY_ALIAS_MAX_LENGTH},
        ),
        (PartyFieldErrorType.DESCRIPTION_TOO_LONG, ("description",), {"field_name": "description", "max_length": 50}),
    ]
