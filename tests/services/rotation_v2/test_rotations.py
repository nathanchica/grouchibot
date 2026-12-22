"""Unit tests for `services.rotation_v2.rotations`."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from data.rotation_v2.cache import RotationChannelCache
from data.rotation_v2.constants import (
    RotationAccess,
    RotationCheckinStatus,
    RotationFillReason,
    RotationFillStatus,
    RotationPlaytimeEndReason,
    RotationStatus,
)
from data.rotation_v2.errors import (
    RotationAliasAlreadyExistsError,
    RotationChannelAlreadyBoundError,
    RotationRoleAlreadyAssignedError,
)
from data.rotation_v2.types import (
    RosterBatchResult,
    RotationCheckinRecord,
    RotationFillRequestRecord,
    RotationLeaderRecord,
    RotationPlaytimeSessionRecord,
    RotationRecord,
    RotationSummary,
    RotationTeamRecord,
)
from services.rotation_v2.common import RotationActor, RotationRef
from services.rotation_v2.effects import RotationEffectDispatcher, StickyBoardEffect
from services.rotation_v2.errors import RotationV2ErrorCode, RotationV2ServiceError
from services.rotation_v2.rotations import (
    CreateRotationSpec,
    EditRotationSpec,
    create_rotation,
    delete_rotation,
    edit_rotation,
    move_rotation_channel,
    prepare_rotation_delete,
    prepare_rotation_edit,
    set_rotation_role_id,
)
from services.rotation_v2.sticky import StickyBoardStore
from tests.services.rotation_v2.service_helpers import guard_post_commit

NOW = datetime(2026, 12, 22, 6, 0, 0, tzinfo=UTC)


def _rotation(
    *,
    alias: str = "main",
    channel_id: int = 200,
    status: RotationStatus = RotationStatus.STOPPED,
    sticky_message_id: int | None = None,
    description: str | None = None,
) -> RotationRecord:
    return RotationRecord(
        id=uuid4(),
        server_id=100,
        channel_id=channel_id,
        name="Main",
        alias=alias,
        access=RotationAccess.PUBLIC,
        description=description,
        role_id=None,
        status=status,
        horizon_end_utc=datetime(2026, 12, 23, 6, 0, 0, tzinfo=UTC) if status is RotationStatus.RUNNING else None,
        sticky_message_id=sticky_message_id,
        started_at=NOW if status is RotationStatus.RUNNING else None,
        created_by=1,
        created_at=NOW,
        updated_at=NOW,
    )


def _make_uow(
    *,
    rotation: RotationRecord | None = None,
    leaders: tuple[RotationLeaderRecord, ...] = (),
    active_fills: tuple[RotationFillRequestRecord, ...] = (),
    active_checkins: tuple[RotationCheckinRecord, ...] = (),
) -> Any:
    events: list[str] = []
    committed = False

    def _is_committed() -> bool:
        return committed

    class _UoW:
        def __init__(self) -> None:
            self.events = events
            self.rotations = SimpleNamespace(
                get=AsyncMock(return_value=rotation),
                lock_for_update=AsyncMock(return_value=rotation),
                create=AsyncMock(),
                update=AsyncMock(),
                delete=AsyncMock(),
                set_sticky_message_id=AsyncMock(),
                get_summary=AsyncMock(),
            )
            self.roster = SimpleNamespace(
                add_leaders=AsyncMock(),
                list_leaders=AsyncMock(return_value=leaders),
            )
            self.structure = SimpleNamespace(
                create_team=AsyncMock(),
            )
            self.playtime = SimpleNamespace(
                close_all_for_rotation=AsyncMock(return_value=()),
            )
            self.fills = SimpleNamespace(
                list_active_for_rotation=AsyncMock(return_value=active_fills),
                update_progress=AsyncMock(),
            )
            self.checkins = SimpleNamespace(
                list_active_for_rotation=AsyncMock(return_value=active_checkins),
                set_message_id=AsyncMock(),
            )

        async def __aenter__(self):
            for repo in (self.rotations, self.roster, self.structure, self.playtime, self.fills, self.checkins):
                for attr, val in vars(repo).items():
                    if isinstance(val, AsyncMock) and val.side_effect is None:
                        setattr(repo, attr, guard_post_commit(attr, _is_committed, val))
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        @property
        def is_committed(self) -> bool:
            return committed

        async def commit(self) -> None:
            nonlocal committed
            committed = True
            events.append("commit")

    return _UoW()


async def test_create_rotation_and_conflict_translation():
    created_rot = _rotation()
    default_team = RotationTeamRecord(
        id=uuid4(),
        rotation_id=created_rot.id,
        name="Team 1",
        sort_order=1,
        created_at=NOW,
        updated_at=NOW,
    )
    uow = _make_uow()
    uow.rotations.create.return_value = created_rot
    uow.roster.add_leaders.return_value = RosterBatchResult(
        rotation_id=created_rot.id,
        changed_user_ids=(1,),
        skipped_user_ids=(),
    )
    uow.structure.create_team.return_value = default_team

    cache = RotationChannelCache(uow_factory=lambda: uow)
    assert cache.put_server_bindings(server_id=100, bindings=()) is True
    dispatcher = RotationEffectDispatcher(channel_cache=cache, sticky_store=StickyBoardStore())

    res = await create_rotation(
        server_id=100,
        actor=RotationActor(user_id=1, is_server_admin=True),
        spec=CreateRotationSpec(channel_id=200, name=" Main ", alias=" MAIN ", description="  Desc  "),
        now_utc=NOW,
        dispatcher=dispatcher,
        uow_factory=lambda: uow,
    )
    assert res.rotation == created_rot
    assert res.default_team == default_team
    assert res.leader_ids == (1,)
    assert res.effect_result.dispatched_channel_effects == 1
    assert cache.peek_binding(server_id=100, channel_id=200) is not None

    # Non-admin denied before touching DB; invalid access rejected before opening DB/lock.
    bad_factory = lambda: (_ for _ in ()).throw(AssertionError("UoW should not open"))  # noqa: E731
    with pytest.raises(ValueError, match="Unsupported rotation access"):
        await create_rotation(
            server_id=100,
            actor=RotationActor(user_id=1, is_server_admin=True),
            spec=CreateRotationSpec(channel_id=200, name="Main", alias="main", access="public"),  # type: ignore[arg-type]
            dispatcher=dispatcher,
            uow_factory=bad_factory,
        )
    with pytest.raises(RotationV2ServiceError) as exc:
        await create_rotation(
            server_id=100,
            actor=RotationActor(user_id=2, is_server_admin=False),
            spec=CreateRotationSpec(channel_id=200, name="Main", alias="main"),
            dispatcher=dispatcher,
            uow_factory=lambda: _make_uow(),
        )
    assert exc.value.code is RotationV2ErrorCode.PERMISSION_DENIED

    # Translate alias, channel, and role conflicts.
    for raised, expected in (
        (RotationAliasAlreadyExistsError(server_id=100, alias="main"), RotationV2ErrorCode.ALIAS_ALREADY_EXISTS),
        (
            RotationChannelAlreadyBoundError(server_id=100, channel_id=200, owner_alias="other"),
            RotationV2ErrorCode.CHANNEL_ALREADY_BOUND,
        ),
        (RotationRoleAlreadyAssignedError(server_id=100, role_id=500), RotationV2ErrorCode.ROLE_ALREADY_ASSIGNED),
    ):
        err_uow = _make_uow()
        err_uow.rotations.create.side_effect = raised

        def _err_factory(u=err_uow):
            return u

        with pytest.raises(RotationV2ServiceError) as exc:
            await create_rotation(
                server_id=100,
                actor=RotationActor(user_id=1, is_server_admin=True),
                spec=CreateRotationSpec(channel_id=200, name="Main", alias="main", role_id=500),
                dispatcher=RotationEffectDispatcher(channel_cache=RotationChannelCache(uow_factory=_err_factory)),
                uow_factory=_err_factory,
            )
        assert exc.value.code is expected


async def test_set_role_edit_and_prepare_edit():
    rot = _rotation(description="Old")
    leader = RotationLeaderRecord(rotation_id=rot.id, user_id=2, promoted_at=NOW, sort_order=1)

    uow = _make_uow(rotation=rot, leaders=(leader,))
    uow.rotations.update.return_value = replace(rot, role_id=777)
    updated_role = await set_rotation_role_id(
        server_id=100,
        rotation_id=rot.id,
        role_id=777,
        now_utc=NOW,
        uow_factory=lambda: uow,
    )
    assert updated_role.role_id == 777

    # No-op role update stays uncommitted.
    noop_role_uow = _make_uow(rotation=replace(rot, role_id=777))
    noop_role = await set_rotation_role_id(
        server_id=100,
        rotation_id=rot.id,
        role_id=777,
        now_utc=NOW,
        uow_factory=lambda: noop_role_uow,
    )
    assert noop_role.role_id == 777
    assert noop_role_uow.is_committed is False

    # Missing rotation and role conflict translate properly.
    missing_role_uow = _make_uow(rotation=None)
    with pytest.raises(RotationV2ServiceError) as exc:
        await set_rotation_role_id(
            server_id=100,
            rotation_id=rot.id,
            role_id=777,
            now_utc=NOW,
            uow_factory=lambda: missing_role_uow,
        )
    assert exc.value.code is RotationV2ErrorCode.ROTATION_NOT_FOUND

    conflict_role_uow = _make_uow(rotation=rot)
    conflict_role_uow.rotations.update.side_effect = RotationRoleAlreadyAssignedError(server_id=100, role_id=888)
    with pytest.raises(RotationV2ServiceError) as exc:
        await set_rotation_role_id(
            server_id=100,
            rotation_id=rot.id,
            role_id=888,
            now_utc=NOW,
            uow_factory=lambda: conflict_role_uow,
        )
    assert exc.value.code is RotationV2ErrorCode.ROLE_ALREADY_ASSIGNED

    prep_uow = _make_uow(rotation=rot, leaders=(leader,))
    edit_ctx = await prepare_rotation_edit(
        server_id=100,
        actor=RotationActor(user_id=2),
        rotation=RotationRef.by_id(rot.id),
        uow_factory=lambda: prep_uow,
    )
    assert edit_ctx.rotation == rot

    # Invalid runtime access value (including raw string) fails before opening UoW/lock.
    with pytest.raises(ValueError, match="Unsupported rotation access"):
        await edit_rotation(
            server_id=100,
            actor=RotationActor(user_id=2),
            rotation=RotationRef.by_id(rot.id),
            spec=EditRotationSpec(access="public"),  # type: ignore[arg-type]
            now_utc=NOW,
            dispatcher=RotationEffectDispatcher(channel_cache=RotationChannelCache()),
            uow_factory=lambda: (_ for _ in ()).throw(AssertionError("UoW should not open")),
        )

    # No-op edit stays uncommitted with no effects.
    noop_uow = _make_uow(rotation=rot, leaders=(leader,))
    cache = RotationChannelCache(uow_factory=lambda: noop_uow)
    dispatcher = RotationEffectDispatcher(channel_cache=cache)
    noop = await edit_rotation(
        server_id=100,
        actor=RotationActor(user_id=2),
        rotation=RotationRef.by_id(rot.id),
        spec=EditRotationSpec(name="Main", description="Old"),
        now_utc=NOW,
        dispatcher=dispatcher,
        uow_factory=lambda: noop_uow,
    )
    assert noop.changed is False
    assert noop.alias_changed is False
    assert noop_uow.is_committed is False

    # Alias change emits PutChannelBindingEffect.
    alias_uow = _make_uow(rotation=rot, leaders=(leader,))
    alias_uow.rotations.update.return_value = replace(rot, alias="newa")
    cache2 = RotationChannelCache(uow_factory=lambda: alias_uow)
    assert cache2.put_server_bindings(server_id=100, bindings=()) is True
    dispatcher2 = RotationEffectDispatcher(channel_cache=cache2)
    edited = await edit_rotation(
        server_id=100,
        actor=RotationActor(user_id=2),
        rotation=RotationRef.by_id(rot.id),
        spec=EditRotationSpec(alias="NEWA"),
        now_utc=NOW,
        dispatcher=dispatcher2,
        uow_factory=lambda: alias_uow,
    )
    assert edited.changed is True
    assert edited.alias_changed is True
    assert edited.effect_result.dispatched_channel_effects == 1
    binding = cache2.peek_binding(server_id=100, channel_id=rot.channel_id)
    assert binding is not None and binding.alias == "newa"

    # Non-alias edit (access + clearing description via whitespace) emits zero channel effects.
    clear_desc_uow = _make_uow(rotation=rot, leaders=(leader,))
    clear_desc_uow.rotations.update.return_value = replace(rot, access=RotationAccess.PRIVATE, description=None)
    cleared_edit = await edit_rotation(
        server_id=100,
        actor=RotationActor(user_id=2),
        rotation=RotationRef.by_id(rot.id),
        spec=EditRotationSpec(access=RotationAccess.PRIVATE, description="   "),
        now_utc=NOW,
        dispatcher=dispatcher2,
        uow_factory=lambda: clear_desc_uow,
    )
    assert cleared_edit.changed is True
    assert cleared_edit.alias_changed is False
    assert cleared_edit.effect_result.dispatched_channel_effects == 0
    assert clear_desc_uow.rotations.update.await_args.args[0].description is None

    # prepare_rotation_edit denies non-leaders and handles missing rotations.
    denied_prep_uow = _make_uow(rotation=rot, leaders=(leader,))
    with pytest.raises(RotationV2ServiceError) as exc:
        await prepare_rotation_edit(
            server_id=100,
            actor=RotationActor(user_id=99),
            rotation=RotationRef.by_id(rot.id),
            uow_factory=lambda: denied_prep_uow,
        )
    assert exc.value.code is RotationV2ErrorCode.PERMISSION_DENIED
    missing_prep_uow = _make_uow(rotation=None)
    with pytest.raises(RotationV2ServiceError) as exc:
        await prepare_rotation_edit(
            server_id=100,
            actor=RotationActor(user_id=2),
            rotation=RotationRef.by_id(rot.id),
            uow_factory=lambda: missing_prep_uow,
        )
    assert exc.value.code is RotationV2ErrorCode.ROTATION_NOT_FOUND

    # Edit alias conflict translates to ALIAS_ALREADY_EXISTS.
    dup_alias_uow = _make_uow(rotation=rot, leaders=(leader,))
    dup_alias_uow.rotations.update.side_effect = RotationAliasAlreadyExistsError(server_id=100, alias="taken")
    with pytest.raises(RotationV2ServiceError) as exc:
        await edit_rotation(
            server_id=100,
            actor=RotationActor(user_id=2),
            rotation=RotationRef.by_id(rot.id),
            spec=EditRotationSpec(alias="taken"),
            now_utc=NOW,
            dispatcher=RotationEffectDispatcher(channel_cache=RotationChannelCache(uow_factory=lambda: dup_alias_uow)),
            uow_factory=lambda: dup_alias_uow,
        )
    assert exc.value.code is RotationV2ErrorCode.ALIAS_ALREADY_EXISTS


async def test_move_channel_and_delete_rotation_cascade_contract():
    rot = _rotation(channel_id=200, status=RotationStatus.RUNNING, sticky_message_id=999)
    moved_rot = replace(rot, channel_id=205)
    cleared_rot = replace(moved_rot, sticky_message_id=None)

    active_fill = RotationFillRequestRecord(
        id=uuid4(),
        rotation_id=rot.id,
        slot_id=uuid4(),
        holder_user_id=5,
        requested_by_user_id=5,
        reason=RotationFillReason.COVER_REQUESTED,
        gap_start_utc=NOW,
        gap_end_utc=NOW + timedelta(hours=1),
        current_target_block_utc=NOW,
        status=RotationFillStatus.ACTIVE,
        pinged_user_ids=(),
        next_ping_at=None,
        prompt_message_id=555,
        created_at=NOW,
        updated_at=NOW,
    )
    active_checkin = RotationCheckinRecord(
        id=uuid4(),
        rotation_id=rot.id,
        slot_id=uuid4(),
        user_id=5,
        shift_start_utc=NOW + timedelta(minutes=30),
        shift_end_utc=NOW + timedelta(hours=1),
        status=RotationCheckinStatus.PINGED,
        message_id=666,
        pinged_at=NOW,
        deadline_at=NOW + timedelta(minutes=25),
        resolved_at=None,
        created_at=NOW,
        updated_at=NOW,
    )
    uow = _make_uow(rotation=rot, active_fills=(active_fill,), active_checkins=(active_checkin,))
    uow.rotations.update.return_value = moved_rot
    uow.rotations.set_sticky_message_id.return_value = cleared_rot
    uow.fills.update_progress.return_value = replace(active_fill, prompt_message_id=None)
    uow.checkins.set_message_id.return_value = replace(active_checkin, message_id=None)

    sticky_effects: list[StickyBoardEffect] = []

    async def _on_sticky(effect: StickyBoardEffect) -> None:
        sticky_effects.append(effect)

    cache = RotationChannelCache(uow_factory=lambda: uow)
    assert cache.put_server_bindings(server_id=100, bindings=()) is True
    dispatcher = RotationEffectDispatcher(
        channel_cache=cache,
        sticky_store=StickyBoardStore(),
        sticky_handler=_on_sticky,
    )

    move_res = await move_rotation_channel(
        server_id=100,
        actor=RotationActor(user_id=1, is_server_admin=True),
        rotation=RotationRef.by_id(rot.id),
        new_channel_id=205,
        now_utc=NOW,
        dispatcher=dispatcher,
        uow_factory=lambda: uow,
    )
    assert move_res.changed is True
    assert move_res.previous_channel_id == 200
    assert move_res.rotation.sticky_message_id is None
    assert move_res.cleared_fill_message_ids == (555,)
    assert move_res.cleared_checkin_message_ids == (666,)
    assert len(move_res.repost_fills) == 1
    assert move_res.repost_fills[0].id == active_fill.id
    assert move_res.repost_fills[0].prompt_message_id is None
    assert len(move_res.repost_checkins) == 1
    assert move_res.repost_checkins[0].id == active_checkin.id
    assert move_res.repost_checkins[0].message_id is None
    assert uow.fills.update_progress.await_args.args[0].prompt_message_id is None
    assert uow.checkins.set_message_id.await_args.kwargs["message_id"] is None
    assert len(sticky_effects) == 2
    assert sticky_effects[0].remove is True and sticky_effects[0].channel_id == 200
    assert sticky_effects[1].remove is False and sticky_effects[1].channel_id == 205

    # Moving a running rotation with sticky_message_id=None still removes/cancels on the old channel.
    sticky_effects.clear()
    running_no_sticky = _rotation(channel_id=200, status=RotationStatus.RUNNING, sticky_message_id=None)
    no_sticky_uow = _make_uow(rotation=running_no_sticky)
    no_sticky_uow.rotations.update.return_value = replace(running_no_sticky, channel_id=210)
    await move_rotation_channel(
        server_id=100,
        actor=RotationActor(user_id=1, is_server_admin=True),
        rotation=RotationRef.by_id(running_no_sticky.id),
        new_channel_id=210,
        now_utc=NOW,
        dispatcher=dispatcher,
        uow_factory=lambda: no_sticky_uow,
    )
    assert len(sticky_effects) == 2
    assert sticky_effects[0].remove is True and sticky_effects[0].channel_id == 200
    assert sticky_effects[1].remove is False and sticky_effects[1].channel_id == 210

    # Moving to the same channel is a no-op; moving a stopped rotation skips sticky effects;
    # bound target channel raises CHANNEL_ALREADY_BOUND.
    sticky_effects.clear()
    same_chan_uow = _make_uow(rotation=rot)
    same_res = await move_rotation_channel(
        server_id=100,
        actor=RotationActor(user_id=1, is_server_admin=True),
        rotation=RotationRef.by_id(rot.id),
        new_channel_id=200,
        now_utc=NOW,
        dispatcher=dispatcher,
        uow_factory=lambda: same_chan_uow,
    )
    assert same_res.changed is False
    assert same_chan_uow.is_committed is False

    stopped_rot = _rotation(channel_id=200, status=RotationStatus.STOPPED, sticky_message_id=None)
    stopped_move_uow = _make_uow(rotation=stopped_rot)
    stopped_move_uow.rotations.update.return_value = replace(stopped_rot, channel_id=220)
    stopped_res = await move_rotation_channel(
        server_id=100,
        actor=RotationActor(user_id=1, is_server_admin=True),
        rotation=RotationRef.by_id(stopped_rot.id),
        new_channel_id=220,
        now_utc=NOW,
        dispatcher=dispatcher,
        uow_factory=lambda: stopped_move_uow,
    )
    assert stopped_res.changed is True
    assert sticky_effects == []

    # Moving a stopped rotation with a stale sticky_message_id clears it and emits only remove=True.
    stopped_with_sticky = _rotation(channel_id=200, status=RotationStatus.STOPPED, sticky_message_id=444)
    stale_sticky_uow = _make_uow(rotation=stopped_with_sticky)
    stale_sticky_uow.rotations.update.return_value = replace(stopped_with_sticky, channel_id=225)
    stale_sticky_uow.rotations.set_sticky_message_id.return_value = replace(
        stopped_with_sticky,
        channel_id=225,
        sticky_message_id=None,
    )
    stale_res = await move_rotation_channel(
        server_id=100,
        actor=RotationActor(user_id=1, is_server_admin=True),
        rotation=RotationRef.by_id(stopped_with_sticky.id),
        new_channel_id=225,
        now_utc=NOW,
        dispatcher=dispatcher,
        uow_factory=lambda: stale_sticky_uow,
    )
    assert stale_res.rotation.sticky_message_id is None
    assert len(sticky_effects) == 1
    assert sticky_effects[0].remove is True and sticky_effects[0].sticky_message_id == 444

    bound_uow = _make_uow(rotation=rot)
    bound_uow.rotations.update.side_effect = RotationChannelAlreadyBoundError(
        server_id=100,
        channel_id=230,
        owner_alias="other",
    )
    with pytest.raises(RotationV2ServiceError) as exc:
        await move_rotation_channel(
            server_id=100,
            actor=RotationActor(user_id=1, is_server_admin=True),
            rotation=RotationRef.by_id(rot.id),
            new_channel_id=230,
            now_utc=NOW,
            dispatcher=dispatcher,
            uow_factory=lambda: bound_uow,
        )
    assert exc.value.code is RotationV2ErrorCode.CHANNEL_ALREADY_BOUND

    # Already-terminal prompts are neither marked cleared nor reposted.
    terminal_fill = replace(active_fill, id=uuid4(), prompt_message_id=556)
    terminal_checkin = replace(active_checkin, id=uuid4(), message_id=667)
    expired_fill = replace(active_fill, id=uuid4(), prompt_message_id=557, gap_end_utc=NOW)
    expired_checkin = replace(active_checkin, id=uuid4(), message_id=668, deadline_at=NOW)
    race_uow = _make_uow(
        rotation=rot,
        active_fills=(active_fill, terminal_fill, expired_fill),
        active_checkins=(active_checkin, terminal_checkin, expired_checkin),
    )
    race_uow.rotations.update.return_value = moved_rot
    race_uow.rotations.set_sticky_message_id.return_value = cleared_rot
    race_uow.fills.update_progress.side_effect = [
        replace(active_fill, prompt_message_id=None),
        replace(terminal_fill, status=RotationFillStatus.FILLED),
        replace(expired_fill, prompt_message_id=None),
    ]
    race_uow.checkins.set_message_id.side_effect = [
        replace(active_checkin, message_id=None),
        replace(terminal_checkin, status=RotationCheckinStatus.CONFIRMED),
        replace(expired_checkin, message_id=None),
    ]
    race_move_res = await move_rotation_channel(
        server_id=100,
        actor=RotationActor(user_id=1, is_server_admin=True),
        rotation=RotationRef.by_id(rot.id),
        new_channel_id=205,
        now_utc=NOW,
        dispatcher=dispatcher,
        uow_factory=lambda: race_uow,
    )
    # Expired active rows clear their old message IDs for deletion, but are not reposted.
    assert race_move_res.cleared_fill_message_ids == (555, 557)
    assert race_move_res.cleared_checkin_message_ids == (666, 668)
    assert [f.id for f in race_move_res.repost_fills] == [active_fill.id]
    assert [c.id for c in race_move_res.repost_checkins] == [active_checkin.id]

    # Non-admins are denied on move_rotation_channel and delete_rotation before opening UoW.
    bad_factory = lambda: (_ for _ in ()).throw(AssertionError("UoW should not open"))  # noqa: E731
    with pytest.raises(RotationV2ServiceError) as exc:
        await move_rotation_channel(
            server_id=100,
            actor=RotationActor(user_id=2, is_server_admin=False),
            rotation=RotationRef.by_id(rot.id),
            new_channel_id=205,
            now_utc=NOW,
            dispatcher=dispatcher,
            uow_factory=bad_factory,
        )
    assert exc.value.code is RotationV2ErrorCode.PERMISSION_DENIED
    with pytest.raises(RotationV2ServiceError) as exc:
        await delete_rotation(
            server_id=100,
            actor=RotationActor(user_id=2, is_server_admin=False),
            rotation=RotationRef.by_id(rot.id),
            now_utc=NOW,
            dispatcher=dispatcher,
            uow_factory=bad_factory,
        )
    assert exc.value.code is RotationV2ErrorCode.PERMISSION_DENIED

    # prepare_rotation_delete returns summary directly for RotationRef.by_id without rotations.get.
    summary = RotationSummary(rotation=rot, leader_ids=(), member_count=0, teams=())
    prep_del_uow = _make_uow(rotation=rot)
    prep_del_uow.rotations.get_summary.return_value = summary
    del_ctx = await prepare_rotation_delete(
        server_id=100,
        actor=RotationActor(user_id=1, is_server_admin=True),
        rotation=RotationRef.by_id(rot.id),
        now_utc=NOW,
        uow_factory=lambda: prep_del_uow,
    )
    assert del_ctx.summary == summary
    prep_del_uow.rotations.get.assert_not_awaited()

    # prepare_rotation_delete rejects non-admins and maps missing summary by channel to CHANNEL_NOT_BOUND.
    with pytest.raises(RotationV2ServiceError) as exc:
        await prepare_rotation_delete(
            server_id=100,
            actor=RotationActor(user_id=2, is_server_admin=False),
            rotation=RotationRef.by_id(rot.id),
            now_utc=NOW,
            uow_factory=lambda: prep_del_uow,
        )
    assert exc.value.code is RotationV2ErrorCode.PERMISSION_DENIED
    missing_sum_uow = _make_uow(rotation=rot)
    missing_sum_uow.rotations.get_summary.return_value = None
    with pytest.raises(RotationV2ServiceError) as exc:
        await prepare_rotation_delete(
            server_id=100,
            actor=RotationActor(user_id=1, is_server_admin=True),
            rotation=RotationRef.by_id(rot.id),
            now_utc=NOW,
            uow_factory=lambda: missing_sum_uow,
        )
    assert exc.value.code is RotationV2ErrorCode.ROTATION_NOT_FOUND
    with pytest.raises(RotationV2ServiceError) as exc:
        await prepare_rotation_delete(
            server_id=100,
            actor=RotationActor(user_id=1, is_server_admin=True),
            rotation=RotationRef.by_channel(200),
            now_utc=NOW,
            uow_factory=lambda: missing_sum_uow,
        )
    assert exc.value.code is RotationV2ErrorCode.CHANNEL_NOT_BOUND

    # Deleting a stopped rotation skips fill/check-in queries while still closing active sessions.
    stopped_del_uow = _make_uow(rotation=stopped_rot)
    stopped_del_uow.rotations.delete.return_value = stopped_rot
    await delete_rotation(
        server_id=100,
        actor=RotationActor(user_id=1, is_server_admin=True),
        rotation=RotationRef.by_id(stopped_rot.id),
        now_utc=NOW,
        dispatcher=dispatcher,
        uow_factory=lambda: stopped_del_uow,
    )
    stopped_del_uow.playtime.close_all_for_rotation.assert_awaited_once()
    stopped_del_uow.fills.list_active_for_rotation.assert_not_awaited()
    stopped_del_uow.checkins.list_active_for_rotation.assert_not_awaited()

    # delete_rotation closes active playtime sessions BEFORE deleting the rotation.
    sticky_effects.clear()
    call_order: list[str] = []
    session = RotationPlaytimeSessionRecord(
        id=uuid4(),
        rotation_id=rot.id,
        server_id=100,
        slot_id=uuid4(),
        user_id=5,
        started_at=NOW,
        ended_at=NOW,
        end_reason=RotationPlaytimeEndReason.ROTATION_STOPPED,
        created_at=NOW,
    )
    del_uow = _make_uow(rotation=rot, active_fills=(active_fill,), active_checkins=(active_checkin,))

    async def _close_all(**_kwargs):
        call_order.append("close_all")
        return (session,)

    async def _delete_rot(**_kwargs):
        call_order.append("delete")
        return rot

    del_uow.playtime.close_all_for_rotation.side_effect = _close_all
    del_uow.rotations.delete.side_effect = _delete_rot

    del_res = await delete_rotation(
        server_id=100,
        actor=RotationActor(user_id=1, is_server_admin=True),
        rotation=RotationRef.by_id(rot.id),
        now_utc=NOW,
        dispatcher=dispatcher,
        uow_factory=lambda: del_uow,
    )
    assert call_order == ["close_all", "delete"]
    assert del_res.closed_sessions == (session,)
    assert del_res.deleted_fill_message_ids == (555,)
    assert del_res.deleted_checkin_message_ids == (666,)
    assert len(sticky_effects) == 1
    assert sticky_effects[0].remove is True
    assert sticky_effects[0].sticky_message_id == 999
