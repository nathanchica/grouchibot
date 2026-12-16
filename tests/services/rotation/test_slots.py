from datetime import UTC, datetime
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

import services.rotation.rotations as rotations_service
import services.rotation.scheduling as rotation_scheduling
import services.rotation.slots as slots_service
from data.common.errors import (
    DuplicateRecordError,
    RotationLastSlotGuardError,
    RotationPriorityNonMemberError,
    RotationSlotCapacityError,
)
from data.party.constants import PartyKind
from data.rotation.constants import (
    MAX_SLOT_PRIORITIES,
    MAX_TEAM_SLOTS,
    RotationStatus,
)
from data.rotation.models import RotationSlot, RotationSlotPriority
from data.rotation.types import (
    CachedChannelBinding,
    CreateRotationSlotResult,
    DeleteRotationSlotResult,
    RenameRotationSlotResult,
    RotationSlotAutocompleteEntry,
    RotationSlotSummary,
    RotationSummary,
    RotationTeamInspectorSnapshot,
    RotationTeamSummary,
    SetRotationSlotPrioritiesResult,
)
from services.context import GuildContext
from services.rotation.errors import RotationError, RotationErrorCode
from services.rotation.slots import (
    add_rotation_slot,
    delete_rotation_slot,
    load_rotation_team_inspector,
    load_slot_autocomplete_candidates,
    load_slot_priority_editor,
    prepare_slot_delete,
    rename_rotation_slot,
    update_slot_priorities,
)
from services.rotation.types import RotationRef, SlotRef
from tests.factories import make_rotation, make_rotation_team
from tests.services.rotation.helpers import (
    ADMIN_ID,
    ADMIN_ROLE_ID,
    BOT_ID,
    CHANNEL_ID_1,
    GUILD_ID,
    LEADER_ID,
    USER_2_ID,
    USER_3_ID,
    make_guild_with_roles,
    make_member,
)

NOW = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)


def _make_slot(
    *,
    team_id,
    name: str = "Main",
    sort_order: int = 1,
    priority_user_ids: tuple[int, ...] = (),
) -> RotationSlot:
    slot_id = uuid4()
    return RotationSlot(
        id=slot_id,
        team_id=team_id,
        name=name,
        sort_order=sort_order,
        priorities=[RotationSlotPriority(slot_id=slot_id, user_id=uid, added_at=NOW) for uid in priority_user_ids],
        created_at=NOW,
        updated_at=NOW,
    )


def _make_ctx() -> GuildContext:
    admin = make_member(user_id=ADMIN_ID, role_ids=(ADMIN_ROLE_ID,))
    leader = make_member(user_id=LEADER_ID, display_name="LeaderUser")
    m2 = make_member(user_id=USER_2_ID, display_name="MemberTwo")
    m3 = make_member(user_id=USER_3_ID, display_name="MemberThree")
    guild = make_guild_with_roles(members=[admin, leader, m2, m3])
    return GuildContext(guild_id=GUILD_ID, guild=guild, curr_time=NOW)


async def test_add_rotation_slot_handles_zero_one_multi_team_and_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _make_ctx()
    leader = make_member(user_id=LEADER_ID)
    outsider = make_member(user_id=USER_2_ID)

    monkeypatch.setattr(rotations_service, "is_actor_server_admin", AsyncMock(return_value=False))

    # Validation checks fire before loading rotation.
    with pytest.raises(RotationError) as missing_err:
        await add_rotation_slot(
            ctx=ctx,
            actor=leader,
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            name="  ",
        )
    assert missing_err.value.code == RotationErrorCode.SLOT_NAME_MISSING

    with pytest.raises(RotationError) as long_err:
        await add_rotation_slot(
            ctx=ctx,
            actor=leader,
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            name="s" * 31,
        )
    assert long_err.value.code == RotationErrorCode.SLOT_NAME_TOO_LONG

    # 0 teams -> NO_TEAMS_CONFIGURED.
    zero_team_rot = make_rotation(
        server_id=GUILD_ID,
        channel_id=CHANNEL_ID_1,
        leader_ids=(LEADER_ID,),
        teams=(),
    )
    monkeypatch.setattr(slots_service, "load_rotation", AsyncMock(return_value=zero_team_rot))
    with pytest.raises(RotationError) as perm_err:
        await add_rotation_slot(
            ctx=ctx,
            actor=outsider,
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            name="Main",
        )
    assert perm_err.value.code == RotationErrorCode.PERMISSION_DENIED

    with pytest.raises(RotationError) as no_teams_err:
        await add_rotation_slot(
            ctx=ctx,
            actor=leader,
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            name="Main",
        )
    assert no_teams_err.value.code == RotationErrorCode.NO_TEAMS_CONFIGURED

    # 1 team -> auto-targets sole team when team=None.
    team1 = make_rotation_team(name="Team 1")
    one_team_rot = make_rotation(
        server_id=GUILD_ID,
        channel_id=CHANNEL_ID_1,
        leader_ids=(LEADER_ID,),
        teams=(team1,),
    )
    created_slot = _make_slot(team_id=team1.id, name="Main")
    monkeypatch.setattr(slots_service, "load_rotation", AsyncMock(return_value=one_team_rot))
    create_mock = AsyncMock(return_value=CreateRotationSlotResult(rotation=one_team_rot, team=team1, slot=created_slot))
    monkeypatch.setattr(slots_service, "create_rotation_slot", create_mock)
    outcome = await add_rotation_slot(
        ctx=ctx,
        actor=leader,
        rotation=RotationRef.by_channel(CHANNEL_ID_1),
        name="  Main  ",
    )
    assert outcome.slot.name == "Main"
    assert create_mock.call_args.kwargs["team_id"] == team1.id

    # 2+ teams -> TEAM_REQUIRED_MULTI_TEAM when team=None; resolves when team provided.
    team2 = make_rotation_team(name="Team 2", sort_order=2)
    multi_team_rot = make_rotation(
        server_id=GUILD_ID,
        channel_id=CHANNEL_ID_1,
        leader_ids=(LEADER_ID,),
        teams=(team1, team2),
    )
    monkeypatch.setattr(slots_service, "load_rotation", AsyncMock(return_value=multi_team_rot))
    with pytest.raises(RotationError) as multi_err:
        await add_rotation_slot(
            ctx=ctx,
            actor=leader,
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            name="Main",
        )
    assert multi_err.value.code == RotationErrorCode.TEAM_REQUIRED_MULTI_TEAM

    # Duplicate and capacity error translations.
    monkeypatch.setattr(
        slots_service,
        "create_rotation_slot",
        AsyncMock(side_effect=DuplicateRecordError("dup")),
    )
    with pytest.raises(RotationError) as dup_err:
        await add_rotation_slot(
            ctx=ctx,
            actor=leader,
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            name="Main",
            team="Team 2",
        )
    assert dup_err.value.code == RotationErrorCode.SLOT_ALREADY_EXISTS

    monkeypatch.setattr(
        slots_service,
        "create_rotation_slot",
        AsyncMock(
            side_effect=RotationSlotCapacityError(max_slots=MAX_TEAM_SLOTS, current_count=25, team_name="Team 2")
        ),
    )
    with pytest.raises(RotationError) as cap_err:
        await add_rotation_slot(
            ctx=ctx,
            actor=leader,
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            name="Overflow",
            team="Team 2",
        )
    assert cap_err.value.code == RotationErrorCode.SLOT_CAPACITY_REACHED


async def test_rename_and_delete_rotation_slot_and_running_last_slot_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _make_ctx()
    leader = make_member(user_id=LEADER_ID)
    team1_id = uuid4()
    slot1 = _make_slot(team_id=team1_id, name="Left")
    team1 = make_rotation_team(id=team1_id, name="Alpha", slots=(slot1,))
    running_rot = make_rotation(
        server_id=GUILD_ID,
        channel_id=CHANNEL_ID_1,
        leader_ids=(LEADER_ID,),
        status=RotationStatus.RUNNING,
        teams=(team1,),
    )
    monkeypatch.setattr(slots_service, "load_rotation", AsyncMock(return_value=running_rot))

    # No-op rename skips DB write.
    rename_mock = AsyncMock()
    monkeypatch.setattr(slots_service, "rename_rotation_slot_record", rename_mock)
    noop = await rename_rotation_slot(
        ctx=ctx,
        actor=leader,
        rotation=RotationRef.by_channel(CHANNEL_ID_1),
        slot="Alpha:left",
        new_name="Left",
    )
    assert noop.changed is False
    rename_mock.assert_not_awaited()

    # Case-only rename executes DB write.
    renamed_slot = _make_slot(team_id=team1_id, name="LEFT")
    rename_mock.return_value = RenameRotationSlotResult(
        rotation=running_rot,
        team=team1,
        slot=renamed_slot,
        previous_name="Left",
    )
    case_res = await rename_rotation_slot(
        ctx=ctx,
        actor=leader,
        rotation=RotationRef.by_channel(CHANNEL_ID_1),
        slot="Left",
        new_name="LEFT",
    )
    assert case_res.changed is True
    assert case_res.slot.name == "LEFT"

    # Running last-slot guard in prepare_slot_delete & delete_rotation_slot.
    with pytest.raises(RotationError) as prep_guard:
        await prepare_slot_delete(
            ctx=ctx,
            actor=leader,
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            slot="Left",
        )
    assert prep_guard.value.code == RotationErrorCode.LAST_SLOT_RUNNING

    monkeypatch.setattr(
        slots_service,
        "delete_rotation_slot_record",
        AsyncMock(side_effect=RotationLastSlotGuardError(target_kind="slot")),
    )
    with pytest.raises(RotationError) as del_guard:
        await delete_rotation_slot(
            ctx=ctx,
            actor=leader,
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            slot_id=slot1.id,
        )
    assert del_guard.value.code == RotationErrorCode.LAST_SLOT_RUNNING

    # Deleting when 2 slots exist succeeds.
    slot2 = _make_slot(team_id=team1_id, name="Right", sort_order=2, priority_user_ids=(USER_2_ID,))
    two_slot_team = make_rotation_team(id=team1_id, name="Alpha", slots=(slot1, slot2))
    two_slot_rot = make_rotation(
        id=running_rot.id,
        server_id=GUILD_ID,
        channel_id=CHANNEL_ID_1,
        leader_ids=(LEADER_ID,),
        status=RotationStatus.RUNNING,
        teams=(two_slot_team,),
    )
    monkeypatch.setattr(slots_service, "load_rotation", AsyncMock(return_value=two_slot_rot))
    del_ctx = await prepare_slot_delete(
        ctx=ctx,
        actor=leader,
        rotation=RotationRef.by_channel(CHANNEL_ID_1),
        slot=SlotRef.by_id(slot2.id),
    )
    assert del_ctx.priority_count == 1

    recompute_mock = AsyncMock(return_value=None)
    monkeypatch.setattr(rotation_scheduling, "recompute_running_rotation_locked", recompute_mock)
    monkeypatch.setattr(
        slots_service,
        "delete_rotation_slot_record",
        AsyncMock(
            return_value=DeleteRotationSlotResult(
                rotation=running_rot,
                team=team1,
                deleted_slot=slot2,
            )
        ),
    )
    deleted = await delete_rotation_slot(
        ctx=ctx,
        actor=leader,
        rotation=RotationRef.by_channel(CHANNEL_ID_1),
        slot_id=slot2.id,
    )
    assert deleted.deleted_slot.id == slot2.id
    assert deleted.deleted_priority_count == 1
    recompute_mock.assert_awaited_once()


async def test_slot_priorities_editor_and_update_validates_and_resolves_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _make_ctx()
    leader = make_member(user_id=LEADER_ID)
    bot_user = make_member(user_id=BOT_ID, bot=True)
    team1_id = uuid4()
    slot1 = _make_slot(team_id=team1_id, name="Main", priority_user_ids=(USER_2_ID,))
    team1 = make_rotation_team(id=team1_id, name="Alpha", slots=(slot1,))
    rotation = make_rotation(
        server_id=GUILD_ID,
        channel_id=CHANNEL_ID_1,
        leader_ids=(LEADER_ID,),
        teams=(team1,),
    )
    monkeypatch.setattr(slots_service, "load_rotation", AsyncMock(return_value=rotation))

    editor = await load_slot_priority_editor(
        ctx=ctx,
        actor=leader,
        rotation=RotationRef.by_channel(CHANNEL_ID_1),
        slot="Main",
    )
    assert editor.priority_user_ids == (USER_2_ID,)
    assert editor.display_names[str(USER_2_ID)] == "MemberTwo"

    # Bot target rejection.
    with pytest.raises(RotationError) as bot_err:
        await update_slot_priorities(
            ctx=ctx,
            actor=leader,
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            slot_id=slot1.id,
            user_ids=[bot_user],
        )
    assert bot_err.value.code == RotationErrorCode.BOT_TARGET

    # Capacity > 25 rejection.
    with pytest.raises(RotationError) as cap_err:
        await update_slot_priorities(
            ctx=ctx,
            actor=leader,
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            slot_id=slot1.id,
            user_ids=list(range(1, MAX_SLOT_PRIORITIES + 2)),
        )
    assert cap_err.value.code == RotationErrorCode.PRIORITY_CAPACITY_REACHED

    # Non-roster member error translation.
    monkeypatch.setattr(
        slots_service,
        "set_rotation_slot_priorities",
        AsyncMock(side_effect=RotationPriorityNonMemberError(non_member_user_ids=(USER_3_ID,))),
    )
    with pytest.raises(RotationError) as non_member_err:
        await update_slot_priorities(
            ctx=ctx,
            actor=leader,
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            slot_id=slot1.id,
            user_ids=[USER_3_ID],
        )
    assert non_member_err.value.code == RotationErrorCode.PRIORITY_NOT_ROSTER_MEMBER

    # Happy path with deduplication.
    monkeypatch.setattr(
        slots_service,
        "set_rotation_slot_priorities",
        AsyncMock(
            return_value=SetRotationSlotPrioritiesResult(
                rotation=rotation,
                slot=slot1,
                priority_user_ids=(USER_2_ID, USER_3_ID),
                previous_priority_user_ids=(USER_2_ID,),
            )
        ),
    )
    updated = await update_slot_priorities(
        ctx=ctx,
        actor=leader,
        rotation=RotationRef.by_channel(CHANNEL_ID_1),
        slot_id=slot1.id,
        user_ids=[USER_2_ID, USER_3_ID, USER_2_ID],
    )
    assert updated.priority_user_ids == (USER_2_ID, USER_3_ID)
    assert updated.display_names[str(USER_3_ID)] == "MemberThree"


async def test_load_slot_autocomplete_and_team_inspector(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _make_ctx()
    search_mock = AsyncMock(
        return_value=(
            2,
            [
                RotationSlotAutocompleteEntry(
                    slot_id=uuid4(),
                    team_id=uuid4(),
                    team_name="Team 1",
                    slot_name="Main",
                    team_sort_order=1,
                    slot_sort_order=1,
                )
            ],
        )
    )
    monkeypatch.setattr(slots_service, "search_rotation_slots_autocomplete", search_mock)

    # Unbound channel fast-exit.
    monkeypatch.setattr(slots_service, "get_cached_channel_binding", AsyncMock(return_value=None))
    empty = await load_slot_autocomplete_candidates(ctx=ctx, channel_id=CHANNEL_ID_1, query="m")
    assert empty.is_multi_team is False
    assert empty.entries == ()
    search_mock.assert_not_awaited()

    # Bound rotation channel.
    monkeypatch.setattr(
        slots_service,
        "get_cached_channel_binding",
        AsyncMock(
            return_value=CachedChannelBinding(
                server_id=GUILD_ID,
                channel_id=CHANNEL_ID_1,
                party_id=uuid4(),
                party_kind=PartyKind.ROTATION,
                alias="hene",
                rotation_status=RotationStatus.STOPPED,
            )
        ),
    )
    auto_res = await load_slot_autocomplete_candidates(ctx=ctx, channel_id=CHANNEL_ID_1, query="m")
    assert auto_res.is_multi_team is True
    assert len(auto_res.entries) == 1
    assert search_mock.await_args.kwargs["leader_user_id"] is None

    # leader_or_admin scope validates user/scope and applies leader_user_id for non-admins.
    with pytest.raises(ValueError, match="Unsupported channel autocomplete scope"):
        await load_slot_autocomplete_candidates(ctx=ctx, channel_id=CHANNEL_ID_1, scope="admin")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="user is required"):
        await load_slot_autocomplete_candidates(ctx=ctx, channel_id=CHANNEL_ID_1, scope="leader_or_admin")

    non_admin = make_member(user_id=USER_2_ID)
    monkeypatch.setattr(rotations_service, "is_actor_server_admin", AsyncMock(return_value=False))
    search_mock.reset_mock()
    search_mock.return_value = (0, [])
    denied_res = await load_slot_autocomplete_candidates(
        ctx=ctx,
        channel_id=CHANNEL_ID_1,
        user=non_admin,
        scope="leader_or_admin",
        query="m",
    )
    assert denied_res.is_multi_team is False
    assert denied_res.entries == ()
    assert search_mock.await_args.kwargs["leader_user_id"] == USER_2_ID

    admin_user = make_member(user_id=ADMIN_ID, role_ids=(ADMIN_ROLE_ID,))
    monkeypatch.setattr(rotations_service, "is_actor_server_admin", AsyncMock(return_value=True))
    search_mock.reset_mock()
    search_mock.return_value = (2, [])
    admin_res = await load_slot_autocomplete_candidates(
        ctx=ctx,
        channel_id=CHANNEL_ID_1,
        user=admin_user,
        scope="leader_or_admin",
        query="m",
    )
    assert admin_res.is_multi_team is True
    assert search_mock.await_args.kwargs["leader_user_id"] is None

    # Team inspector resolves leaders + seeded/active holders via one atomic snapshot query.
    rot_id = uuid4()
    team_id = uuid4()
    other_team_id = uuid4()
    team_summary = RotationTeamSummary(team_id=team_id, name="Team 1", sort_order=1, slot_count=1)
    other_team_summary = RotationTeamSummary(
        team_id=other_team_id,
        name="Team 2",
        sort_order=2,
        slot_count=1,
        slots=(
            RotationSlotSummary(
                slot_id=uuid4(),
                team_id=other_team_id,
                name="Side",
                sort_order=1,
                seeded_user_id=ADMIN_ID,
            ),
        ),
    )
    summary = RotationSummary(
        rotation_id=rot_id,
        server_id=GUILD_ID,
        name="Henesys",
        alias="hene",
        access="public",
        description=None,
        role_id=None,
        channel_id=CHANNEL_ID_1,
        status=RotationStatus.RUNNING,
        horizon_end_utc=None,
        sticky_message_id=None,
        started_at=NOW,
        leader_ids=(LEADER_ID,),
        member_count=3,
        teams=(team_summary, other_team_summary),
    )
    slot_summary = RotationSlotSummary(
        slot_id=uuid4(),
        team_id=team_id,
        name="Main",
        sort_order=1,
        seeded_user_id=USER_2_ID,
        active_user_id=USER_3_ID,
    )
    inspector_mock = AsyncMock(
        return_value=RotationTeamInspectorSnapshot(
            summary=summary,
            team=team_summary,
            slots=(slot_summary,),
        )
    )
    monkeypatch.setattr(slots_service, "get_rotation_team_inspector", inspector_mock)

    inspector = await load_rotation_team_inspector(
        ctx=ctx,
        rotation=RotationRef.by_channel(CHANNEL_ID_1),
        team_id=team_id,
    )
    assert inspector_mock.call_args.kwargs["as_of_utc"] == NOW
    assert inspector_mock.call_args.kwargs["team_id"] == team_id
    assert inspector.team.team_id == team_id
    assert len(inspector.slots) == 1
    assert inspector.display_names[str(LEADER_ID)] == "LeaderUser"
    assert str(ADMIN_ID) in inspector.display_names
    assert inspector.display_names[str(USER_2_ID)] == "MemberTwo"
    assert inspector.display_names[str(USER_3_ID)] == "MemberThree"

    # Missing or concurrently deleted team raises TEAM_NOT_FOUND with team_name.
    monkeypatch.setattr(
        slots_service,
        "get_rotation_team_inspector",
        AsyncMock(
            return_value=RotationTeamInspectorSnapshot(
                summary=summary,
                team=None,
                slots=(),
                missing_team_name="Team 1",
            )
        ),
    )
    with pytest.raises(RotationError) as missing_team:
        await load_rotation_team_inspector(
            ctx=ctx,
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            team_id=team_id,
        )
    assert missing_team.value.code == RotationErrorCode.TEAM_NOT_FOUND
    assert missing_team.value.context.team_name == "Team 1"

    # Missing rotation returns None from data query -> ROTATION_NOT_FOUND (or CHANNEL_NOT_BOUND for channel lookup).
    monkeypatch.setattr(slots_service, "get_rotation_team_inspector", AsyncMock(return_value=None))
    with pytest.raises(RotationError) as missing_rot:
        await load_rotation_team_inspector(
            ctx=ctx,
            rotation=RotationRef.by_id(rot_id),
            team_id=team_id,
        )
    assert missing_rot.value.code == RotationErrorCode.ROTATION_NOT_FOUND

    with pytest.raises(RotationError) as unbound_rot:
        await load_rotation_team_inspector(
            ctx=ctx,
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            team_id=team_id,
        )
    assert unbound_rot.value.code == RotationErrorCode.CHANNEL_NOT_BOUND
