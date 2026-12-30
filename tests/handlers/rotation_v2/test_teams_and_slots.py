"""Unit tests for `handlers.rotation_v2.teams` and `handlers.rotation_v2.slots`."""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from data.rotation_v2.cache import RotationChannelCache
from data.rotation_v2.constants import RotationStatus
from handlers.rotation_v2 import slots as slots_mod
from handlers.rotation_v2 import teams as teams_mod
from handlers.rotation_v2.slots import (
    handle_slash_rotation_slot_add,
    handle_slash_rotation_slot_assign,
    handle_slash_rotation_slot_priority,
    handle_slash_rotation_slot_remove,
    handle_slash_rotation_slot_rename,
    handle_slash_rotation_slot_swap,
    handle_slash_rotation_slot_unassign,
)
from handlers.rotation_v2.teams import (
    handle_slash_rotation_team_add,
    handle_slash_rotation_team_remove,
    handle_slash_rotation_team_rename,
)
from services.rotation_v2.common import RotationActor, SlotRef
from services.rotation_v2.errors import RotationV2ServiceError
from services.rotation_v2.overrides.assign import AssignSlotResult
from services.rotation_v2.overrides.seeds import ClearSlotSeedResult, SetSlotSeedResult
from services.rotation_v2.overrides.swap import SwapSlotsResult
from services.rotation_v2.overrides.unassign import SlotUnassignContext, UnassignSlotResult
from services.rotation_v2.slots import (
    CreateSlotResult,
    RenameSlotResult,
    SlotDeleteContext,
    SlotPriorityEditorContext,
)
from services.rotation_v2.teams import CreateTeamResult, RenameTeamResult, TeamDeleteContext
from services.rotation_v2.vacate import VacateBlocksResult
from tests.handlers.rotation_v2.helpers import (
    NOW,
    make_binding,
    make_interaction,
    make_opened_fill,
    make_rotation,
    make_slot,
    make_team,
)


def _member(user_id: int = 42) -> MagicMock:
    m = MagicMock(spec=discord.Member)
    m.id = user_id
    m.bot = False
    m.system = False
    m.roles = []
    m.guild = SimpleNamespace(id=100)
    return m


async def test_team_and_slot_crud_handlers() -> None:
    bot = MagicMock()
    rot = make_rotation(status=RotationStatus.STOPPED)
    team = make_team(rotation_id=rot.id)
    slot = make_slot(rotation_id=rot.id, team_id=team.id)

    with (
        patch(
            "handlers.rotation_v2.common.resolve_rotation_actor", new=AsyncMock(return_value=RotationActor(user_id=10))
        ),
        patch("handlers.rotation_v2.common.resolve_rotation_embed_color", new=AsyncMock(return_value=0x111111)),
        patch.object(teams_mod, "add_team", new=AsyncMock(return_value=CreateTeamResult(rotation=rot, team=team))),
        patch.object(
            teams_mod,
            "rename_team",
            new=AsyncMock(return_value=RenameTeamResult(rotation=rot, team=team, previous_name="Old", changed=True)),
        ),
        patch.object(
            teams_mod,
            "prepare_team_delete",
            new=AsyncMock(return_value=TeamDeleteContext(rotation=rot, team=team, slot_count=1)),
        ),
        patch.object(
            slots_mod, "add_slot", new=AsyncMock(return_value=CreateSlotResult(rotation=rot, team=team, slot=slot))
        ),
        patch.object(
            slots_mod,
            "rename_slot",
            new=AsyncMock(
                return_value=RenameSlotResult(rotation=rot, team=team, slot=slot, previous_name="Old", changed=True)
            ),
        ),
        patch.object(
            slots_mod,
            "prepare_slot_delete",
            new=AsyncMock(return_value=SlotDeleteContext(rotation=rot, team=team, slot=slot, priority_count=0)),
        ),
        patch.object(
            slots_mod,
            "prepare_slot_priority_editor",
            new=AsyncMock(
                return_value=SlotPriorityEditorContext(rotation=rot, team=team, slot=slot, priority_user_ids=(42,))
            ),
        ),
        patch.object(slots_mod, "resolve_display_names", new=AsyncMock(return_value={"42": "Alice"})),
    ):
        await handle_slash_rotation_team_add(interaction=make_interaction(), name="ch19")
        await handle_slash_rotation_team_rename(interaction=make_interaction(), team="Old", name="ch19")
        await handle_slash_rotation_team_remove(bot=bot, interaction=make_interaction(), team="ch19")
        await handle_slash_rotation_slot_add(bot=bot, interaction=make_interaction(), name="Top")
        await handle_slash_rotation_slot_rename(interaction=make_interaction(), slot="Old", name="Top")
        await handle_slash_rotation_slot_remove(bot=bot, interaction=make_interaction(), slot="Top")
        prio_ix = make_interaction()
        await handle_slash_rotation_slot_priority(bot=bot, interaction=prio_ix, slot="Top")
        prio_ix.edit_original_response.assert_awaited_once()


async def test_slot_assign_stopped_seed_validation_and_running_override() -> None:
    bot = MagicMock()
    stopped_rot = make_rotation(status=RotationStatus.STOPPED)
    running_rot = make_rotation(status=RotationStatus.RUNNING)
    team = make_team(rotation_id=stopped_rot.id)
    slot = make_slot(rotation_id=stopped_rot.id, team_id=team.id)
    member = _member(42)

    stopped_cache = RotationChannelCache()
    stopped_cache.put_server_bindings(server_id=100, bindings=(make_binding(rotation=stopped_rot),))

    seed_res = SetSlotSeedResult(
        rotation=stopped_rot,
        team=team,
        slot=slot,
        previous_seeded_user_id=None,
        previous_seeded_block_count=None,
        changed=True,
    )
    # Stopped rotation rejects `when` and `until` after authoritative status check.
    with (
        patch(
            "handlers.rotation_v2.common.resolve_rotation_actor", new=AsyncMock(return_value=RotationActor(user_id=10))
        ),
        patch("handlers.rotation_v2.common.resolve_rotation_embed_color", new=AsyncMock(return_value=0x111111)),
        patch.object(slots_mod, "resolve_has_multiple_teams", new=AsyncMock(return_value=False)),
        patch.object(slots_mod, "set_slot_seed", new=AsyncMock(return_value=seed_res)) as seed_mock,
        patch.object(
            slots_mod,
            "assign_slot",
            new=AsyncMock(side_effect=RotationV2ServiceError.rotation_not_running(alias="main")),
        ),
    ):
        # Stopped rotation rejects `when` and `until`.
        bad_when_ix = make_interaction()
        await handle_slash_rotation_slot_assign(
            bot=bot,
            interaction=bad_when_ix,
            slot="Top",
            user=member,
            when="in 2h",
            channel_cache=stopped_cache,
        )
        assert (
            "only applies while the rotation is running"
            in bad_when_ix.edit_original_response.await_args.kwargs["content"]
        )

        bad_until_ix = make_interaction()
        await handle_slash_rotation_slot_assign(
            bot=bot,
            interaction=bad_until_ix,
            slot="Top",
            user=member,
            duration="until 9:00",
            channel_cache=stopped_cache,
        )
        assert "cannot use `until`" in bad_until_ix.edit_original_response.await_args.kwargs["content"]

        # Valid stopped seed saves and replies ephemerally.
        ok_seed_ix = make_interaction()
        await handle_slash_rotation_slot_assign(
            bot=bot,
            interaction=ok_seed_ix,
            slot="Top",
            user=member,
            duration="1h",
            channel_cache=stopped_cache,
        )
        seed_mock.assert_awaited_once()
        assert seed_mock.await_args is not None
        assert seed_mock.await_args.kwargs["block_count"] == 2

    # Running rotation assign falls back to stopped seed on race with stop.
    running_cache = RotationChannelCache()
    running_cache.put_server_bindings(server_id=100, bindings=(make_binding(rotation=running_rot),))
    with (
        patch(
            "handlers.rotation_v2.common.resolve_rotation_actor", new=AsyncMock(return_value=RotationActor(user_id=10))
        ),
        patch("handlers.rotation_v2.common.resolve_rotation_embed_color", new=AsyncMock(return_value=0x111111)),
        patch.object(slots_mod, "resolve_has_multiple_teams", new=AsyncMock(return_value=False)),
        patch.object(
            slots_mod,
            "assign_slot",
            new=AsyncMock(side_effect=RotationV2ServiceError.rotation_not_running(alias="main")),
        ),
        patch.object(slots_mod, "set_slot_seed", new=AsyncMock(return_value=seed_res)) as fallback_seed_mock,
    ):
        await handle_slash_rotation_slot_assign(
            bot=bot,
            interaction=make_interaction(),
            slot="Top",
            user=member,
            channel_cache=running_cache,
        )
        fallback_seed_mock.assert_awaited_once()

    # Normal running assign cleans up prompts, posts public card, and delivers opened fills.
    runtime = MagicMock()
    runtime.dispatcher = MagicMock()
    runtime.delivery = MagicMock(delete_channel_messages=AsyncMock(), deliver_opened_fills=AsyncMock())
    opened = make_opened_fill(rotation=running_rot, slot=slot, team_name=team.name)
    assign_res = AssignSlotResult(
        rotation=running_rot,
        team=team,
        slot=slot,
        assigned_user_id=42,
        start_utc=NOW,
        end_utc=NOW + timedelta(hours=1),
        block_count=2,
        is_immediate=True,
        is_imminent=True,
        starts_new_stint=True,
        written_blocks=(),
        closed_fill_message_ids=(10,),
        cancelled_checkin_message_ids=(11,),
        opened_fills=(opened,),
    )
    with (
        patch(
            "handlers.rotation_v2.common.resolve_rotation_actor", new=AsyncMock(return_value=RotationActor(user_id=10))
        ),
        patch("handlers.rotation_v2.common.resolve_rotation_embed_color", new=AsyncMock(return_value=0x111111)),
        patch.object(slots_mod, "resolve_has_multiple_teams", new=AsyncMock(return_value=False)),
        patch.object(slots_mod, "assign_slot", new=AsyncMock(return_value=assign_res)),
    ):
        await handle_slash_rotation_slot_assign(
            bot=bot,
            interaction=make_interaction(),
            slot="Top",
            user=member,
            runtime=runtime,
            channel_cache=running_cache,
        )
    runtime.delivery.delete_channel_messages.assert_awaited_once()
    runtime.delivery.deliver_opened_fills.assert_awaited_once()


async def test_slot_unassign_and_swap_handlers() -> None:
    bot = MagicMock()
    stopped_rot = make_rotation(status=RotationStatus.STOPPED)
    running_rot = make_rotation(status=RotationStatus.RUNNING)
    team = make_team(rotation_id=running_rot.id)
    slot_a = make_slot(rotation_id=running_rot.id, team_id=team.id, name="Top")
    slot_b = make_slot(rotation_id=running_rot.id, team_id=team.id, name="Bottom")
    runtime = MagicMock()
    runtime.dispatcher = MagicMock()
    runtime.delivery = MagicMock(delete_channel_messages=AsyncMock(), deliver_opened_fills=AsyncMock())

    # Stopped unassign clears seed ephemerally.
    stopped_cache = RotationChannelCache()
    stopped_cache.put_server_bindings(server_id=100, bindings=(make_binding(rotation=stopped_rot),))
    clear_res = ClearSlotSeedResult(
        rotation=stopped_rot,
        team=team,
        slot=slot_a,
        cleared=True,
        previous_seeded_user_id=42,
        previous_seeded_block_count=2,
    )
    with (
        patch(
            "handlers.rotation_v2.common.resolve_rotation_actor", new=AsyncMock(return_value=RotationActor(user_id=10))
        ),
        patch("handlers.rotation_v2.common.resolve_rotation_embed_color", new=AsyncMock(return_value=0x111111)),
        patch.object(slots_mod, "resolve_has_multiple_teams", new=AsyncMock(return_value=False)),
        patch.object(slots_mod, "clear_slot_seed", new=AsyncMock(return_value=clear_res)) as clear_mock,
    ):
        await handle_slash_rotation_slot_unassign(
            bot=bot,
            interaction=make_interaction(),
            slot="Top",
            channel_cache=stopped_cache,
        )
        clear_mock.assert_awaited_once()

    # Running unassign renders confirmation view whose on_confirmed posts public card via runtime.delivery
    # targeting result.rotation.channel_id and delivers fills.
    runtime.delivery.send_public_view = AsyncMock(return_value=MagicMock(id=999))
    running_cache = RotationChannelCache()
    running_cache.put_server_bindings(server_id=100, bindings=(make_binding(rotation=running_rot),))
    unassign_ctx = SlotUnassignContext(
        rotation=running_rot,
        team=team,
        slot=slot_a,
        start_utc=NOW,
        end_utc=NOW + timedelta(hours=1),
        explicit_block_count=None,
        affected_spans=(),
        affected_block_count=2,
        has_active_or_imminent_blocks=True,
        has_future_blocks=False,
    )
    opened = make_opened_fill(rotation=running_rot, slot=slot_a, team_name=team.name)
    unassign_res = UnassignSlotResult(
        rotation=running_rot,
        team=team,
        slot=slot_a,
        start_utc=NOW,
        end_utc=NOW + timedelta(hours=1),
        affected_spans=(),
        vacate_result=VacateBlocksResult(
            rotation=running_rot,
            vacated_blocks=(),
            closed_sessions=(),
            cancelled_checkin_ids=(),
            cancelled_checkin_message_ids=(),
            cancelled_fill_ids=(),
            cancelled_fill_message_ids=(),
            opened_fills=(opened,),
        ),
    )
    unassign_ix = make_interaction()
    with (
        patch(
            "handlers.rotation_v2.common.resolve_rotation_actor", new=AsyncMock(return_value=RotationActor(user_id=10))
        ),
        patch("handlers.rotation_v2.common.resolve_rotation_embed_color", new=AsyncMock(return_value=0x111111)),
        patch.object(slots_mod, "resolve_has_multiple_teams", new=AsyncMock(return_value=False)),
        patch.object(slots_mod, "prepare_slot_unassign", new=AsyncMock(return_value=unassign_ctx)),
    ):
        await handle_slash_rotation_slot_unassign(
            bot=bot,
            interaction=unassign_ix,
            slot=str(slot_a.id),
            runtime=runtime,
            channel_cache=running_cache,
        )
    confirm_view = unassign_ix.edit_original_response.await_args.kwargs["view"]
    await confirm_view.on_confirmed(unassign_ix, unassign_res)
    unassign_ix.channel.send.assert_not_awaited()
    runtime.delivery.send_public_view.assert_awaited_once()
    assert runtime.delivery.send_public_view.await_args is not None
    assert runtime.delivery.send_public_view.await_args.kwargs["channel_id"] == running_rot.channel_id
    runtime.delivery.deliver_opened_fills.assert_awaited_once()

    # Swap converts UUID slot strings into SlotRef.by_id and delivers both migrated and newly opened fills.
    runtime.delivery.deliver_opened_fills.reset_mock()
    migrated = make_opened_fill(rotation=running_rot, slot=slot_b, team_name=team.name, holder_user_id=42)
    swap_res = SwapSlotsResult(
        rotation=running_rot,
        team_a=team,
        slot_a=slot_a,
        team_b=team,
        slot_b=slot_b,
        moved_from_a_user_id=42,
        moved_from_a_end_utc=NOW + timedelta(hours=1),
        moved_from_b_user_id=None,
        moved_from_b_end_utc=None,
        written_blocks=(),
        migrated_fills=(migrated,),
        opened_fills=(opened,),
    )
    swap_mock = AsyncMock(return_value=swap_res)
    with (
        patch(
            "handlers.rotation_v2.common.resolve_rotation_actor", new=AsyncMock(return_value=RotationActor(user_id=10))
        ),
        patch("handlers.rotation_v2.common.resolve_rotation_embed_color", new=AsyncMock(return_value=0x111111)),
        patch.object(slots_mod, "resolve_has_multiple_teams", new=AsyncMock(return_value=False)),
        patch.object(slots_mod, "swap_slots", new=swap_mock),
    ):
        await handle_slash_rotation_slot_swap(
            bot=bot,
            interaction=make_interaction(),
            slot_a=str(slot_a.id),
            slot_b=str(slot_b.id),
            runtime=runtime,
        )
    assert swap_mock.await_args is not None
    assert swap_mock.await_args.kwargs["slot_a"] == SlotRef.by_id(slot_a.id)
    assert swap_mock.await_args.kwargs["slot_b"] == SlotRef.by_id(slot_b.id)
    assert runtime.delivery.deliver_opened_fills.await_args.kwargs["opened_fills"] == (migrated, opened)


async def test_stale_stopped_cache_delegates_running_only_options_to_service_first() -> None:
    bot = MagicMock()
    stopped_rot = make_rotation(status=RotationStatus.STOPPED)
    stopped_cache = RotationChannelCache()
    stopped_cache.put_server_bindings(server_id=100, bindings=(make_binding(rotation=stopped_rot),))
    member = _member(42)

    assign_mock = AsyncMock(side_effect=RotationV2ServiceError.permission_denied(action="slot_assign"))
    unassign_mock = AsyncMock(side_effect=RotationV2ServiceError.permission_denied(action="slot_unassign"))
    with (
        patch(
            "handlers.rotation_v2.common.resolve_rotation_actor", new=AsyncMock(return_value=RotationActor(user_id=99))
        ),
        patch("handlers.rotation_v2.common.resolve_rotation_embed_color", new=AsyncMock(return_value=0x111111)),
        patch.object(slots_mod, "assign_slot", new=assign_mock),
        patch.object(slots_mod, "prepare_slot_unassign", new=unassign_mock),
    ):
        await handle_slash_rotation_slot_assign(
            bot=bot,
            interaction=make_interaction(),
            slot="Top",
            user=member,
            when="in 2h",
            channel_cache=stopped_cache,
        )
        await handle_slash_rotation_slot_unassign(
            bot=bot,
            interaction=make_interaction(),
            slot="Top",
            duration="1h",
            channel_cache=stopped_cache,
        )

    assign_mock.assert_awaited_once()
    unassign_mock.assert_awaited_once()


async def test_slot_assign_cross_mode_defer_fallbacks() -> None:
    bot = MagicMock()
    running_rot = make_rotation(status=RotationStatus.RUNNING)
    stopped_rot = make_rotation(status=RotationStatus.STOPPED)
    team = make_team(rotation_id=running_rot.id)
    slot = make_slot(rotation_id=running_rot.id, team_id=team.id)
    member = _member(42)

    running_cache = RotationChannelCache()
    running_cache.put_server_bindings(server_id=100, bindings=(make_binding(rotation=running_rot),))
    stopped_cache = RotationChannelCache()
    stopped_cache.put_server_bindings(server_id=100, bindings=(make_binding(rotation=stopped_rot),))

    seed_res = SetSlotSeedResult(
        rotation=stopped_rot,
        team=team,
        slot=slot,
        previous_seeded_user_id=None,
        previous_seeded_block_count=None,
        changed=True,
    )
    assign_res = AssignSlotResult(
        rotation=running_rot,
        team=team,
        slot=slot,
        assigned_user_id=42,
        start_utc=NOW,
        end_utc=NOW + timedelta(hours=1),
        block_count=2,
        is_immediate=True,
        is_imminent=True,
        starts_new_stint=True,
        written_blocks=(),
        closed_fill_message_ids=(),
        cancelled_checkin_message_ids=(),
        opened_fills=(),
    )

    # Public defer -> stopped-seed fallback sends deferred ephemeral notice with is_ephemeral=False.
    with (
        patch(
            "handlers.rotation_v2.common.resolve_rotation_actor", new=AsyncMock(return_value=RotationActor(user_id=10))
        ),
        patch("handlers.rotation_v2.common.resolve_rotation_embed_color", new=AsyncMock(return_value=0x111111)),
        patch.object(slots_mod, "resolve_has_multiple_teams", new=AsyncMock(return_value=False)),
        patch.object(
            slots_mod,
            "execute_bound_rotation_command",
            new=AsyncMock(return_value=(100, RotationActor(user_id=10), seed_res, 0x111111, False)),
        ),
        patch.object(slots_mod, "send_deferred_ephemeral_embed", new=AsyncMock()) as eph_mock,
    ):
        await handle_slash_rotation_slot_assign(
            bot=bot,
            interaction=make_interaction(),
            slot="Top",
            user=member,
            channel_cache=running_cache,
        )
    eph_mock.assert_awaited_once()
    assert eph_mock.await_args is not None
    assert eph_mock.await_args.kwargs["is_ephemeral"] is False

    # Ephemeral defer -> running-assign fallback publishes publicly with is_ephemeral=True.
    with (
        patch(
            "handlers.rotation_v2.common.resolve_rotation_actor", new=AsyncMock(return_value=RotationActor(user_id=10))
        ),
        patch("handlers.rotation_v2.common.resolve_rotation_embed_color", new=AsyncMock(return_value=0x111111)),
        patch.object(slots_mod, "resolve_has_multiple_teams", new=AsyncMock(return_value=False)),
        patch.object(
            slots_mod,
            "execute_bound_rotation_command",
            new=AsyncMock(return_value=(100, RotationActor(user_id=10), assign_res, 0x111111, True)),
        ),
        patch.object(slots_mod, "publish_public_rotation_view", new=AsyncMock()) as pub_mock,
    ):
        await handle_slash_rotation_slot_assign(
            bot=bot,
            interaction=make_interaction(),
            slot="Top",
            user=member,
            channel_cache=stopped_cache,
        )
    pub_mock.assert_awaited_once()
    assert pub_mock.await_args is not None
    assert pub_mock.await_args.kwargs["is_ephemeral"] is True
