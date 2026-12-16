from datetime import UTC, datetime
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

import services.rotation.rotations as rotations_service
import services.rotation.teams as teams_service
from data.common.errors import (
    DuplicateRecordError,
    RotationLastSlotGuardError,
    RotationTeamCapacityError,
)
from data.party.constants import PartyKind
from data.rotation.constants import MAX_ROTATION_TEAMS, RotationStatus
from data.rotation.models import RotationSlot
from data.rotation.types import (
    CachedChannelBinding,
    CreateRotationTeamResult,
    DeleteRotationTeamResult,
    RenameRotationTeamResult,
    RotationTeamAutocompleteEntry,
)
from services.context import GuildContext
from services.rotation.errors import RotationError, RotationErrorCode
from services.rotation.teams import (
    add_rotation_team,
    delete_rotation_team,
    load_team_autocomplete_candidates,
    prepare_team_delete,
    rename_rotation_team,
)
from services.rotation.types import RotationRef, TeamRef
from tests.factories import make_rotation, make_rotation_team
from tests.services.rotation.helpers import (
    ADMIN_ID,
    ADMIN_ROLE_ID,
    CHANNEL_ID_1,
    GUILD_ID,
    LEADER_ID,
    USER_2_ID,
    make_guild_with_roles,
    make_member,
)

NOW = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)


def _make_slot(*, team_id, name: str = "Main") -> RotationSlot:
    return RotationSlot(
        id=uuid4(),
        team_id=team_id,
        name=name,
        sort_order=1,
        created_at=NOW,
        updated_at=NOW,
    )


def _make_ctx() -> GuildContext:
    admin = make_member(user_id=ADMIN_ID, role_ids=(ADMIN_ROLE_ID,))
    leader = make_member(user_id=LEADER_ID)
    member = make_member(user_id=USER_2_ID)
    guild = make_guild_with_roles(members=[admin, leader, member])
    return GuildContext(guild_id=GUILD_ID, guild=guild, curr_time=NOW)


async def test_add_rotation_team_validates_authorizes_and_translates_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _make_ctx()
    leader = make_member(user_id=LEADER_ID)
    outsider = make_member(user_id=USER_2_ID)
    team1 = make_rotation_team(name="Team 1")
    rotation = make_rotation(
        server_id=GUILD_ID,
        channel_id=CHANNEL_ID_1,
        leader_ids=(LEADER_ID,),
        teams=(team1,),
    )

    monkeypatch.setattr(teams_service, "load_rotation", AsyncMock(return_value=rotation))
    monkeypatch.setattr(rotations_service, "is_actor_server_admin", AsyncMock(return_value=False))

    # Validation errors fire before loading rotation.
    with pytest.raises(RotationError) as missing_err:
        await add_rotation_team(
            ctx=ctx,
            actor=leader,
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            name="   ",
        )
    assert missing_err.value.code == RotationErrorCode.TEAM_NAME_MISSING

    with pytest.raises(RotationError) as long_err:
        await add_rotation_team(
            ctx=ctx,
            actor=leader,
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            name="x" * 51,
        )
    assert long_err.value.code == RotationErrorCode.TEAM_NAME_TOO_LONG

    # Non-leader non-admin is rejected.
    with pytest.raises(RotationError) as perm_err:
        await add_rotation_team(
            ctx=ctx,
            actor=outsider,
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            name="Team 2",
        )
    assert perm_err.value.code == RotationErrorCode.PERMISSION_DENIED

    # DuplicateRecordError -> TEAM_ALREADY_EXISTS.
    monkeypatch.setattr(
        teams_service,
        "create_rotation_team",
        AsyncMock(side_effect=DuplicateRecordError("dup")),
    )
    with pytest.raises(RotationError) as dup_err:
        await add_rotation_team(
            ctx=ctx,
            actor=leader,
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            name="Team 1",
        )
    assert dup_err.value.code == RotationErrorCode.TEAM_ALREADY_EXISTS

    # RotationTeamCapacityError -> TEAM_CAPACITY_REACHED.
    monkeypatch.setattr(
        teams_service,
        "create_rotation_team",
        AsyncMock(side_effect=RotationTeamCapacityError(max_teams=MAX_ROTATION_TEAMS, current_count=25)),
    )
    with pytest.raises(RotationError) as cap_err:
        await add_rotation_team(
            ctx=ctx,
            actor=leader,
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            name="Team 26",
        )
    assert cap_err.value.code == RotationErrorCode.TEAM_CAPACITY_REACHED

    # Happy path.
    created_team = make_rotation_team(rotation_id=rotation.id, name="Team 2", sort_order=2)
    updated_rotation = make_rotation(
        id=rotation.id,
        server_id=GUILD_ID,
        channel_id=CHANNEL_ID_1,
        leader_ids=(LEADER_ID,),
        teams=(team1, created_team),
    )
    monkeypatch.setattr(
        teams_service,
        "create_rotation_team",
        AsyncMock(return_value=CreateRotationTeamResult(rotation=updated_rotation, team=created_team)),
    )
    outcome = await add_rotation_team(
        ctx=ctx,
        actor=leader,
        rotation=RotationRef.by_channel(CHANNEL_ID_1),
        name="  Team 2  ",
    )
    assert outcome.team.id == created_team.id
    assert outcome.team.name == "Team 2"
    assert outcome.rotation.id == rotation.id


async def test_rename_rotation_team_handles_noop_case_only_and_duplicates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _make_ctx()
    leader = make_member(user_id=LEADER_ID)
    team1 = make_rotation_team(name="Alpha")
    rotation = make_rotation(
        server_id=GUILD_ID,
        channel_id=CHANNEL_ID_1,
        leader_ids=(LEADER_ID,),
        teams=(team1,),
    )
    monkeypatch.setattr(teams_service, "load_rotation", AsyncMock(return_value=rotation))

    rename_mock = AsyncMock()
    monkeypatch.setattr(teams_service, "rename_rotation_team_record", rename_mock)

    # Exact same name -> no-op without DB call.
    noop = await rename_rotation_team(
        ctx=ctx,
        actor=leader,
        rotation=RotationRef.by_channel(CHANNEL_ID_1),
        team="alpha",
        new_name="Alpha",
    )
    assert noop.changed is False
    assert noop.previous_name == "Alpha"
    assert noop.team.name == "Alpha"
    rename_mock.assert_not_awaited()

    # Case-only rename -> calls DB mutation and reports changed=True.
    renamed_team = make_rotation_team(id=team1.id, rotation_id=rotation.id, name="ALPHA")
    updated_rotation = make_rotation(
        id=rotation.id,
        server_id=GUILD_ID,
        channel_id=CHANNEL_ID_1,
        leader_ids=(LEADER_ID,),
        teams=(renamed_team,),
    )
    rename_mock.return_value = RenameRotationTeamResult(
        rotation=updated_rotation,
        team=renamed_team,
        previous_name="Alpha",
    )
    case_res = await rename_rotation_team(
        ctx=ctx,
        actor=leader,
        rotation=RotationRef.by_channel(CHANNEL_ID_1),
        team=TeamRef.by_id(team1.id),
        new_name="ALPHA",
    )
    assert case_res.changed is True
    assert case_res.previous_name == "Alpha"
    assert case_res.team.name == "ALPHA"
    rename_mock.assert_awaited_once()

    # Duplicate collision -> TEAM_ALREADY_EXISTS.
    monkeypatch.setattr(
        teams_service,
        "rename_rotation_team_record",
        AsyncMock(side_effect=DuplicateRecordError("dup")),
    )
    with pytest.raises(RotationError) as dup_err:
        await rename_rotation_team(
            ctx=ctx,
            actor=leader,
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            team="Alpha",
            new_name="Beta",
        )
    assert dup_err.value.code == RotationErrorCode.TEAM_ALREADY_EXISTS


async def test_prepare_and_delete_rotation_team_enforces_running_last_slotted_team_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _make_ctx()
    leader = make_member(user_id=LEADER_ID)
    team1_id = uuid4()
    team2_id = uuid4()
    team1 = make_rotation_team(id=team1_id, name="Team 1", slots=(_make_slot(team_id=team1_id),))
    empty_team2 = make_rotation_team(id=team2_id, name="Team 2", slots=())
    running_rotation = make_rotation(
        server_id=GUILD_ID,
        channel_id=CHANNEL_ID_1,
        leader_ids=(LEADER_ID,),
        status=RotationStatus.RUNNING,
        teams=(team1, empty_team2),
    )
    monkeypatch.setattr(teams_service, "load_rotation", AsyncMock(return_value=running_rotation))

    # Deleting the only slotted team in a running rotation is blocked at prepare time.
    with pytest.raises(RotationError) as guard_err:
        await prepare_team_delete(
            ctx=ctx,
            actor=leader,
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            team="Team 1",
        )
    assert guard_err.value.code == RotationErrorCode.LAST_SLOTTED_TEAM_RUNNING

    # Deleting the empty second team is allowed.
    delete_ctx = await prepare_team_delete(
        ctx=ctx,
        actor=leader,
        rotation=RotationRef.by_channel(CHANNEL_ID_1),
        team="Team 2",
    )
    assert delete_ctx.team.id == team2_id
    assert delete_ctx.slot_count == 0

    # Authoritative guard translation under lock.
    monkeypatch.setattr(
        teams_service,
        "delete_rotation_team_record",
        AsyncMock(side_effect=RotationLastSlotGuardError(target_kind="team")),
    )
    with pytest.raises(RotationError) as lock_guard_err:
        await delete_rotation_team(
            ctx=ctx,
            actor=leader,
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            team_id=team1_id,
        )
    assert lock_guard_err.value.code == RotationErrorCode.LAST_SLOTTED_TEAM_RUNNING

    # Happy path delete.
    after_rotation = make_rotation(
        id=running_rotation.id,
        server_id=GUILD_ID,
        channel_id=CHANNEL_ID_1,
        leader_ids=(LEADER_ID,),
        status=RotationStatus.RUNNING,
        teams=(team1,),
    )
    monkeypatch.setattr(
        teams_service,
        "delete_rotation_team_record",
        AsyncMock(
            return_value=DeleteRotationTeamResult(
                rotation=after_rotation,
                deleted_team=empty_team2,
                deleted_slot_count=0,
            )
        ),
    )
    deleted = await delete_rotation_team(
        ctx=ctx,
        actor=leader,
        rotation=RotationRef.by_channel(CHANNEL_ID_1),
        team_id=team2_id,
    )
    assert deleted.deleted_team.id == team2_id
    assert deleted.deleted_slot_count == 0


async def test_load_team_autocomplete_candidates_fast_exits_and_maps_results(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _make_ctx()
    search_mock = AsyncMock(
        return_value=[
            RotationTeamAutocompleteEntry(team_id=uuid4(), name="Team 1", sort_order=1),
        ]
    )
    monkeypatch.setattr(teams_service, "search_rotation_teams_autocomplete", search_mock)

    # Unbound channel -> returns [] without hitting DB query.
    monkeypatch.setattr(teams_service, "get_cached_channel_binding", AsyncMock(return_value=None))
    assert await load_team_autocomplete_candidates(ctx=ctx, channel_id=CHANNEL_ID_1, query="team") == []
    search_mock.assert_not_awaited()

    # Channel bound to a non-rotation party -> returns [] without hitting DB query.
    party_binding = CachedChannelBinding(
        server_id=GUILD_ID,
        channel_id=CHANNEL_ID_1,
        party_id=uuid4(),
        party_kind=PartyKind.STANDARD,
        alias="p",
        rotation_status=None,
    )
    monkeypatch.setattr(teams_service, "get_cached_channel_binding", AsyncMock(return_value=party_binding))
    assert await load_team_autocomplete_candidates(ctx=ctx, channel_id=CHANNEL_ID_1, query="team") == []
    search_mock.assert_not_awaited()

    # Channel bound to a rotation -> queries and caps limit at MAX_ROTATION_TEAMS.
    rotation_binding = CachedChannelBinding(
        server_id=GUILD_ID,
        channel_id=CHANNEL_ID_1,
        party_id=uuid4(),
        party_kind=PartyKind.ROTATION,
        alias="hene",
        rotation_status=RotationStatus.STOPPED,
    )
    monkeypatch.setattr(teams_service, "get_cached_channel_binding", AsyncMock(return_value=rotation_binding))
    results = await load_team_autocomplete_candidates(ctx=ctx, channel_id=CHANNEL_ID_1, query="tea", limit=50)
    assert len(results) == 1
    assert results[0].name == "Team 1"
    search_mock.assert_awaited_once_with(
        server_id=GUILD_ID,
        channel_id=CHANNEL_ID_1,
        query="tea",
        limit=MAX_ROTATION_TEAMS,
        leader_user_id=None,
    )

    # leader_or_admin scope validates user/scope and applies leader_user_id for non-admins.
    with pytest.raises(ValueError, match="Unsupported channel autocomplete scope"):
        await load_team_autocomplete_candidates(ctx=ctx, channel_id=CHANNEL_ID_1, scope="admin")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="user is required"):
        await load_team_autocomplete_candidates(ctx=ctx, channel_id=CHANNEL_ID_1, scope="leader_or_admin")

    non_admin = make_member(user_id=USER_2_ID)
    admin_spy = AsyncMock(return_value=False)
    monkeypatch.setattr(rotations_service, "is_actor_server_admin", admin_spy)
    search_mock.reset_mock()
    await load_team_autocomplete_candidates(
        ctx=ctx,
        channel_id=CHANNEL_ID_1,
        user=non_admin,
        scope="leader_or_admin",
        query="ch",
    )
    admin_spy.assert_awaited_once_with(ctx=ctx, actor=non_admin)
    assert search_mock.await_args.kwargs["leader_user_id"] == USER_2_ID

    admin_user = make_member(user_id=ADMIN_ID, role_ids=(ADMIN_ROLE_ID,))
    monkeypatch.setattr(rotations_service, "is_actor_server_admin", AsyncMock(return_value=True))
    search_mock.reset_mock()
    await load_team_autocomplete_candidates(
        ctx=ctx,
        channel_id=CHANNEL_ID_1,
        user=admin_user,
        scope="leader_or_admin",
        query="ch",
    )
    assert search_mock.await_args.kwargs["leader_user_id"] is None
