"""Unit tests for `services.rotation_v2.common`."""

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from data.rotation_v2.cache import RotationChannelCache
from data.rotation_v2.constants import RotationAccess, RotationStatus
from data.rotation_v2.types import (
    RotationLeaderRecord,
    RotationRecord,
    RotationSlotRecord,
    RotationTeamRecord,
)
from data.rotation_v2.uow import UowRetryOutcome
from services.rotation_v2 import common as common_mod
from services.rotation_v2.common import (
    RotationActor,
    RotationRef,
    SlotRef,
    TeamRef,
    ensure_leader_or_admin_in_uow,
    ensure_server_admin,
    ensure_user_in_roster_in_uow,
    resolve_rotation_in_uow,
    resolve_slot_from_lists,
    resolve_team_from_list,
    run_uow_with_post_commit_effects,
    to_channel_binding,
    validate_rotation_alias,
    validate_rotation_description,
    validate_rotation_name,
    validate_slot_name,
    validate_team_name,
    validate_unique_user_ids,
)
from services.rotation_v2.effects import RotationEffectDispatcher, StickyBoardEffect
from services.rotation_v2.errors import RotationV2ErrorCode, RotationV2ServiceError

NOW = datetime(2026, 12, 22, 6, 0, 0, tzinfo=UTC)


def _rotation(*, alias: str = "main", channel_id: int = 200) -> RotationRecord:
    return RotationRecord(
        id=uuid4(),
        server_id=100,
        channel_id=channel_id,
        name="Main",
        alias=alias,
        access=RotationAccess.PUBLIC,
        description=None,
        role_id=None,
        status=RotationStatus.STOPPED,
        horizon_end_utc=None,
        sticky_message_id=None,
        started_at=None,
        created_by=1,
        created_at=NOW,
        updated_at=NOW,
    )


def _team(*, rotation_id, name: str, sort_order: int = 1) -> RotationTeamRecord:
    return RotationTeamRecord(
        id=uuid4(),
        rotation_id=rotation_id,
        name=name,
        sort_order=sort_order,
        created_at=NOW,
        updated_at=NOW,
    )


def _slot(*, rotation_id, team_id, name: str, sort_order: int = 1) -> RotationSlotRecord:
    return RotationSlotRecord(
        id=uuid4(),
        rotation_id=rotation_id,
        team_id=team_id,
        name=name,
        sort_order=sort_order,
        seeded_user_id=None,
        seeded_block_count=None,
        priority_user_ids=(),
        created_at=NOW,
        updated_at=NOW,
    )


def test_refs_and_actor_validation():
    actor = RotationActor(user_id=42, is_server_admin=True)
    assert actor.user_id == 42
    with pytest.raises(ValueError, match="user_id"):
        RotationActor(user_id=0)

    rid = uuid4()
    assert RotationRef.by_id(rid).rotation_id == rid
    assert RotationRef.by_alias("main").alias == "main"
    assert RotationRef.by_channel(200).channel_id == 200
    with pytest.raises(ValueError, match="exactly one"):
        RotationRef()
    with pytest.raises(ValueError, match="exactly one"):
        RotationRef(rotation_id=rid, alias="main")
    with pytest.raises(ValueError, match="channel_id"):
        RotationRef.by_channel(0)

    tid = uuid4()
    assert TeamRef.by_id(tid).team_id == tid
    assert TeamRef.by_name("ch19").name == "ch19"
    with pytest.raises(ValueError, match="exactly one"):
        TeamRef()

    sid = uuid4()
    assert SlotRef.by_id(sid).slot_id == sid
    assert SlotRef.by_name("Top").name == "Top"
    with pytest.raises(ValueError, match="exactly one"):
        SlotRef()


def test_string_and_user_id_validators():
    assert validate_rotation_name(name="  My   Rotation  ") == "My Rotation"
    with pytest.raises(RotationV2ServiceError) as exc:
        validate_rotation_name(name="   ")
    assert exc.value.code is RotationV2ErrorCode.INVALID_NAME

    assert validate_rotation_alias(alias="  Main_1 ", check_reserved=True) == "main_1"
    assert validate_rotation_alias(alias="cover", check_reserved=False) == "cover"
    with pytest.raises(RotationV2ServiceError) as exc:
        validate_rotation_alias(alias="cover", check_reserved=True)
    assert exc.value.code is RotationV2ErrorCode.ALIAS_RESERVED
    with pytest.raises(RotationV2ServiceError) as exc:
        validate_rotation_alias(alias="bad alias!")
    assert exc.value.code is RotationV2ErrorCode.INVALID_ALIAS

    assert validate_rotation_description(description=None) is None
    assert validate_rotation_description(description="   ") is None
    assert validate_rotation_description(description="  Hello   world ") == "Hello world"
    with pytest.raises(RotationV2ServiceError) as exc:
        validate_rotation_description(description="x" * 201)
    assert exc.value.code is RotationV2ErrorCode.INVALID_DESCRIPTION

    assert validate_team_name(name="  Team   1 ") == "Team 1"
    with pytest.raises(RotationV2ServiceError) as exc:
        validate_team_name(name="x" * 51)
    assert exc.value.code is RotationV2ErrorCode.INVALID_TEAM_NAME

    assert validate_slot_name(name="  Top   Plat ") == "Top Plat"
    with pytest.raises(RotationV2ServiceError) as exc:
        validate_slot_name(name="x" * 31)
    assert exc.value.code is RotationV2ErrorCode.INVALID_SLOT_NAME

    assert validate_unique_user_ids(user_ids=[2, 1, 2, 3]) == (2, 1, 3)
    with pytest.raises(ValueError, match="at least 1"):
        validate_unique_user_ids(user_ids=[], min_length=1)


def test_authorization_and_team_slot_resolution():
    ensure_server_admin(actor=RotationActor(user_id=1, is_server_admin=True), action="create")
    with pytest.raises(RotationV2ServiceError) as exc:
        ensure_server_admin(actor=RotationActor(user_id=2, is_server_admin=False), action="create")
    assert exc.value.code is RotationV2ErrorCode.PERMISSION_DENIED
    assert exc.value.context.requires_admin is True

    rot = _rotation()
    t1 = _team(rotation_id=rot.id, name="ch19", sort_order=1)
    t2 = _team(rotation_id=rot.id, name="ch20", sort_order=2)
    s1 = _slot(rotation_id=rot.id, team_id=t1.id, name="Top", sort_order=1)
    s2 = _slot(rotation_id=rot.id, team_id=t2.id, name="Top", sort_order=1)
    s3 = _slot(rotation_id=rot.id, team_id=t1.id, name="Bottom", sort_order=2)

    assert resolve_team_from_list(teams=(t1, t2), team="  CH19 ", alias="main") == t1
    assert resolve_team_from_list(teams=(t1, t2), team=TeamRef.by_id(t2.id), alias="main") == t2
    with pytest.raises(RotationV2ServiceError) as exc:
        resolve_team_from_list(teams=(t1, t2), team="missing", alias="main")
    assert exc.value.code is RotationV2ErrorCode.TEAM_NOT_FOUND
    with pytest.raises(RotationV2ServiceError) as exc:
        resolve_team_from_list(teams=(t1, t2), team="   ", alias="main")
    assert exc.value.code is RotationV2ErrorCode.TEAM_NOT_FOUND
    assert exc.value.context.team_name is None

    assert resolve_slot_from_lists(teams=(t1, t2), slots=(s1, s2, s3), slot="bottom", alias="main") == (t1, s3)
    with pytest.raises(RotationV2ServiceError) as exc:
        resolve_slot_from_lists(teams=(t1, t2), slots=(s1, s2, s3), slot="   ", alias="main")
    assert exc.value.code is RotationV2ErrorCode.SLOT_NOT_FOUND
    assert exc.value.context.slot_name is None
    assert resolve_slot_from_lists(teams=(t1, t2), slots=(s1, s2, s3), slot="top", team="ch20", alias="main") == (
        t2,
        s2,
    )
    with pytest.raises(RotationV2ServiceError) as exc:
        resolve_slot_from_lists(teams=(t1, t2), slots=(s1, s2, s3), slot="top", alias="main")
    assert exc.value.code is RotationV2ErrorCode.SLOT_AMBIGUOUS
    assert exc.value.context.matching_team_names == ("ch19", "ch20")

    # Unicode pairs where str.casefold() differs from PostgreSQL lower() prefer exact match.
    t_sharp = _team(rotation_id=rot.id, name="Straße", sort_order=3)
    t_ss = _team(rotation_id=rot.id, name="Strasse", sort_order=4)
    assert resolve_team_from_list(teams=(t_sharp, t_ss), team="Strasse", alias="main") == t_ss
    assert resolve_team_from_list(teams=(t_sharp, t_ss), team="STRASSE", alias="main") == t_ss

    s_sharp = _slot(rotation_id=rot.id, team_id=t1.id, name="Straße", sort_order=3)
    s_ss = _slot(rotation_id=rot.id, team_id=t1.id, name="Strasse", sort_order=4)
    assert resolve_slot_from_lists(teams=(t1,), slots=(s_sharp, s_ss), slot="Strasse", team="ch19", alias="main") == (
        t1,
        s_ss,
    )

    # Cross-team case-variant names must always report SLOT_AMBIGUOUS instead of picking exact case.
    s_t1_cap = _slot(rotation_id=rot.id, team_id=t1.id, name="CaseSlot", sort_order=7)
    s_t2_low = _slot(rotation_id=rot.id, team_id=t2.id, name="caseslot", sort_order=7)
    with pytest.raises(RotationV2ServiceError) as exc:
        resolve_slot_from_lists(teams=(t1, t2), slots=(s_t1_cap, s_t2_low), slot="CaseSlot", alias="main")
    assert exc.value.code is RotationV2ErrorCode.SLOT_AMBIGUOUS
    assert exc.value.context.matching_team_names == ("ch19", "ch20")

    # Within the same team, exact-case matching disambiguates duplicate lower() keys.
    s_same_cap = _slot(rotation_id=rot.id, team_id=t1.id, name="CaseSlot", sort_order=7)
    s_same_low = _slot(rotation_id=rot.id, team_id=t1.id, name="caseslot", sort_order=8)
    assert resolve_slot_from_lists(teams=(t1,), slots=(s_same_cap, s_same_low), slot="caseslot", alias="main") == (
        t1,
        s_same_low,
    )

    # Duplicate team names in ambiguous slot errors are deduplicated preserving order.
    s_dup_a = _slot(rotation_id=rot.id, team_id=t1.id, name="Dup", sort_order=5)
    s_dup_b = _slot(rotation_id=rot.id, team_id=t1.id, name="DUP", sort_order=6)
    with pytest.raises(RotationV2ServiceError) as exc:
        resolve_slot_from_lists(teams=(t1,), slots=(s_dup_a, s_dup_b), slot="dup", alias="main")
    assert exc.value.code is RotationV2ErrorCode.SLOT_AMBIGUOUS
    assert exc.value.context.matching_team_names == ("ch19",)

    binding = to_channel_binding(rotation=rot)
    assert binding.rotation_id == rot.id
    assert binding.channel_id == rot.channel_id
    assert binding.alias == rot.alias


async def test_run_uow_with_post_commit_effects(monkeypatch: pytest.MonkeyPatch):
    rot = _rotation()
    sticky = StickyBoardEffect(server_id=100, channel_id=200, rotation_id=rot.id)
    dispatched: list[StickyBoardEffect] = []

    async def _on_sticky(effect: StickyBoardEffect) -> None:
        dispatched.append(effect)

    dispatcher = RotationEffectDispatcher(channel_cache=RotationChannelCache(), sticky_handler=_on_sticky)

    class _UoW:
        def __init__(self, *, commit: bool) -> None:
            self._should_commit = commit
            self._committed = False

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        @property
        def is_committed(self) -> bool:
            return self._committed

        async def commit(self) -> None:
            self._committed = True

    def _make_uow(*, commit: bool) -> Any:
        return _UoW(commit=commit)

    async def _uncommitted_empty(_uow):
        return "noop", ()

    value, eff = await run_uow_with_post_commit_effects(
        operation=_uncommitted_empty,
        dispatcher=dispatcher,
        uow_factory=lambda: _make_uow(commit=False),
        operation_name="test.noop",
    )
    assert value == "noop"
    assert eff is None
    assert dispatched == []

    async def _uncommitted_with_effects(_uow):
        return "oops", (sticky,)

    with pytest.raises(RuntimeError, match="Uncommitted rotation v2 mutation"):
        await run_uow_with_post_commit_effects(
            operation=_uncommitted_with_effects,
            dispatcher=dispatcher,
            uow_factory=lambda: _make_uow(commit=False),
            operation_name="test.uncommitted_effects",
        )
    assert dispatched == []

    monkeypatch.setattr(
        common_mod,
        "run_uow_with_retry_outcome",
        AsyncMock(
            return_value=UowRetryOutcome(
                value=("ambig", (sticky,)),
                committed=False,
                had_ambiguous_commit=True,
            )
        ),
    )
    ambig_value, ambig_eff = await run_uow_with_post_commit_effects(
        operation=_uncommitted_with_effects,
        dispatcher=dispatcher,
        uow_factory=lambda: _make_uow(commit=False),
        operation_name="test.ambiguous",
    )
    assert ambig_value == "ambig"
    assert ambig_eff is not None and ambig_eff.skipped_effects == 1
    assert dispatched == []

    monkeypatch.undo()

    async def _committed_op(uow):
        await uow.commit()
        return "ok", (sticky,)

    value, eff = await run_uow_with_post_commit_effects(
        operation=_committed_op,
        dispatcher=dispatcher,
        uow_factory=lambda: _make_uow(commit=True),
        operation_name="test.ok",
    )
    assert value == "ok"
    assert eff is not None and eff.dispatched_sticky_effects == 1
    assert dispatched == [sticky]


async def test_resolve_rotation_in_uow_and_leader_check():
    rot = _rotation(alias="main", channel_id=200)
    drifted = _rotation(alias="other", channel_id=201)
    uow: Any = SimpleNamespace(
        rotations=SimpleNamespace(
            get=AsyncMock(return_value=rot),
            lock_for_update=AsyncMock(return_value=rot),
        ),
        roster=SimpleNamespace(
            list_leaders=AsyncMock(return_value=()),
        ),
    )

    assert await resolve_rotation_in_uow(uow=uow, server_id=100, ref=RotationRef.by_alias("MAIN"), lock=True) == rot

    # Drift during lock wait on alias/channel lookup raises not_found / channel_not_bound.
    uow.rotations.lock_for_update.return_value = drifted
    with pytest.raises(RotationV2ServiceError) as exc:
        await resolve_rotation_in_uow(uow=uow, server_id=100, ref=RotationRef.by_alias("main"), lock=True)
    assert exc.value.code is RotationV2ErrorCode.ROTATION_NOT_FOUND
    with pytest.raises(RotationV2ServiceError) as exc:
        await resolve_rotation_in_uow(uow=uow, server_id=100, ref=RotationRef.by_channel(200), lock=True)
    assert exc.value.code is RotationV2ErrorCode.CHANNEL_NOT_BOUND

    # Admin bypasses leader lookup and returns None.
    assert (
        await ensure_leader_or_admin_in_uow(
            uow=uow,
            rotation=rot,
            actor=RotationActor(user_id=9, is_server_admin=True),
            action="edit",
        )
        is None
    )
    uow.roster.list_leaders.assert_not_awaited()

    # Non-leader on leaderless rotation reports is_leaderless=True.
    with pytest.raises(RotationV2ServiceError) as exc:
        await ensure_leader_or_admin_in_uow(
            uow=uow,
            rotation=rot,
            actor=RotationActor(user_id=9, is_server_admin=False),
            action="edit",
        )
    assert exc.value.code is RotationV2ErrorCode.PERMISSION_DENIED
    assert exc.value.context.is_leaderless is True

    leader_row = RotationLeaderRecord(rotation_id=rot.id, user_id=9, promoted_at=NOW, sort_order=1)
    uow.roster.list_leaders.return_value = (leader_row,)
    returned_leaders = await ensure_leader_or_admin_in_uow(
        uow=uow,
        rotation=rot,
        actor=RotationActor(user_id=9, is_server_admin=False),
        action="edit",
    )
    assert returned_leaders == (leader_row,)


async def test_ensure_user_in_roster_in_uow():
    rot = _rotation(alias="main", channel_id=200)
    member_ref = SimpleNamespace(rotation_id=rot.id, is_roster_member=True)
    non_member_ref = SimpleNamespace(rotation_id=rot.id, is_roster_member=False)
    uow: Any = SimpleNamespace(
        roster=SimpleNamespace(list_user_memberships=AsyncMock(return_value=(member_ref,))),
    )

    await ensure_user_in_roster_in_uow(
        uow=uow,
        server_id=100,
        rotation=rot,
        user_id=42,
        curr_time=NOW,
        action="claim",
    )

    uow.roster.list_user_memberships.return_value = (non_member_ref,)
    with pytest.raises(RotationV2ServiceError) as exc:
        await ensure_user_in_roster_in_uow(
            uow=uow,
            server_id=100,
            rotation=rot,
            user_id=42,
            curr_time=NOW,
            action="claim",
        )
    assert exc.value.code is RotationV2ErrorCode.USER_NOT_IN_ROSTER
    assert exc.value.context.user_id == 42
    assert exc.value.context.alias == "main"
    assert exc.value.context.action == "claim"
