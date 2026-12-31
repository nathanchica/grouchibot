"""Tests for `views/rotation_v2/lifecycle_views.py` and `views/rotation_v2/override_views.py`."""

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from data.rotation_v2.constants import RotationPlaytimeEndReason, RotationStatus
from services.rotation_v2.common import RotationActor
from services.rotation_v2.constants import RotationStopReason
from services.rotation_v2.effects import EffectDispatchResult
from services.rotation_v2.errors import RotationV2ServiceError
from services.rotation_v2.lifecycle import AcceptedSeedShift, StartRotationResult, StopRotationResult
from services.rotation_v2.overrides.assign import AssignSlotResult
from services.rotation_v2.overrides.common import DisplacedShiftSpan
from services.rotation_v2.overrides.swap import SwapSlotsResult
from services.rotation_v2.overrides.unassign import SlotUnassignContext, UnassignSlotResult
from services.rotation_v2.vacate import VacateBlocksResult
from tests.views.rotation_v2.helpers import (
    BASE_NOW,
    BASE_WINDOW_START,
    make_block,
    make_rotation,
    make_session,
    make_slot,
    make_team,
)
from views.context import ViewContext
from views.rotation_v2.lifecycle_views import build_rotation_started_view, build_rotation_stopped_view
from views.rotation_v2.override_views import (
    RotationSlotUnassignConfirmView,
    build_rotation_slot_assigned_view,
    build_rotation_slot_unassigned_view,
    build_rotation_slots_swapped_view,
)


def _make_interaction(*, user_id: int = 1, guild_id: int = 100) -> MagicMock:
    interaction = MagicMock(spec=discord.Interaction)
    interaction.user = SimpleNamespace(id=user_id)
    interaction.guild = SimpleNamespace(id=guild_id, chunked=False, members=[])
    interaction.client = MagicMock()
    interaction.message = MagicMock()
    interaction.response = MagicMock()
    interaction.response.is_done = MagicMock(return_value=False)
    interaction.response.defer = AsyncMock()
    interaction.response.send_message = AsyncMock()
    interaction.edit_original_response = AsyncMock()
    interaction.followup = MagicMock()
    interaction.followup.send = AsyncMock()
    return interaction


def _make_unassign_context() -> SlotUnassignContext:
    rot = make_rotation()
    team = make_team(rotation_id=rot.id)
    slot = make_slot(rotation_id=rot.id, team_id=team.id)
    return SlotUnassignContext(
        rotation=rot,
        team=team,
        slot=slot,
        start_utc=BASE_WINDOW_START,
        end_utc=BASE_WINDOW_START + timedelta(hours=1),
        explicit_block_count=2,
        affected_spans=(
            DisplacedShiftSpan(
                slot_id=slot.id,
                slot_name=slot.name,
                team_name=team.name,
                user_id=10,
                start_utc=BASE_WINDOW_START,
                end_utc=BASE_WINDOW_START + timedelta(hours=1),
                block_count=2,
            ),
        ),
        affected_block_count=2,
        has_active_or_imminent_blocks=True,
        has_future_blocks=False,
    )


def test_lifecycle_views_allowed_mentions():
    rot = make_rotation()
    team = make_team(rotation_id=rot.id)
    slot = make_slot(rotation_id=rot.id, team_id=team.id)
    sess = make_session(rotation_id=rot.id, slot_id=slot.id, user_id=10)
    seed = AcceptedSeedShift(
        slot=slot,
        team_name=team.name,
        user_id=10,
        start_utc=BASE_NOW,
        end_utc=BASE_WINDOW_START + timedelta(hours=1),
        block_count=2,
        session=sess,
    )
    start_view, allowed = build_rotation_started_view(
        result=StartRotationResult(
            rotation=rot,
            accepted_seeds=(seed,),
            skipped_seeds=(),
            fill_result=None,
            opened_fills=(),
            has_imminent_open_gaps=False,
            effect_result=EffectDispatchResult(),
        ),
    )
    assert start_view.timeout is None
    assert not isinstance(allowed.users, bool)
    assert [u.id for u in allowed.users] == [10]

    stopped_rot = make_rotation(status=RotationStatus.STOPPED)
    stop_view = build_rotation_stopped_view(
        result=StopRotationResult(
            rotation=stopped_rot,
            reason=RotationStopReason.MANUAL,
            closed_sessions=(),
            deleted_block_count=4,
            cancelled_checkin_ids=(),
            cancelled_fill_ids=(),
            cancelled_checkin_message_ids=(),
            cancelled_fill_message_ids=(),
            effect_result=EffectDispatchResult(),
        )
    )
    assert stop_view.timeout is None
    assert stop_view.to_components()


def test_override_static_views_ping_only_expected_users():
    rot = make_rotation()
    team = make_team(rotation_id=rot.id)
    slot_a = make_slot(rotation_id=rot.id, team_id=team.id, name="Top")
    slot_b = make_slot(rotation_id=rot.id, team_id=team.id, name="Bottom")
    displaced = DisplacedShiftSpan(
        slot_id=slot_b.id,
        slot_name=slot_b.name,
        team_name=team.name,
        user_id=99,
        start_utc=BASE_WINDOW_START,
        end_utc=BASE_WINDOW_START + timedelta(hours=1),
        block_count=2,
    )

    # Immediate assign pings target only, never displaced user 99.
    assign_now = AssignSlotResult(
        rotation=rot,
        team=team,
        slot=slot_a,
        assigned_user_id=10,
        start_utc=BASE_WINDOW_START,
        end_utc=BASE_WINDOW_START + timedelta(hours=1),
        block_count=2,
        is_immediate=True,
        is_imminent=False,
        starts_new_stint=True,
        written_blocks=(),
        displaced_blocks=(),
        displaced_spans=(displaced,),
        closed_sessions=(),
        started_session=None,
        deferred_playtime_conflict=False,
        cancelled_checkin_ids=(),
        cancelled_checkin_message_ids=(),
        closed_fill_ids=(),
        closed_fill_message_ids=(),
        opened_fills=(),
    )
    _, now_mentions = build_rotation_slot_assigned_view(result=assign_now)
    assert not isinstance(now_mentions.users, bool)
    assert [u.id for u in now_mentions.users] == [10]

    # Future assign (>15m) sends no pings at all.
    assign_future = AssignSlotResult(
        rotation=rot,
        team=team,
        slot=slot_a,
        assigned_user_id=10,
        start_utc=BASE_WINDOW_START + timedelta(hours=2),
        end_utc=BASE_WINDOW_START + timedelta(hours=3),
        block_count=2,
        is_immediate=False,
        is_imminent=False,
        starts_new_stint=True,
        written_blocks=(),
        displaced_blocks=(),
        displaced_spans=(displaced,),
        closed_sessions=(),
        started_session=None,
        deferred_playtime_conflict=False,
        cancelled_checkin_ids=(),
        cancelled_checkin_message_ids=(),
        closed_fill_ids=(),
        closed_fill_message_ids=(),
        opened_fills=(),
    )
    _, future_mentions = build_rotation_slot_assigned_view(result=assign_future)
    assert future_mentions.users is False

    # Swap pings strictly moved holders (10 and 20), never displaced user 99.
    swap_res = SwapSlotsResult(
        rotation=rot,
        team_a=team,
        slot_a=slot_a,
        team_b=team,
        slot_b=slot_b,
        moved_from_a_user_id=10,
        moved_from_a_end_utc=BASE_WINDOW_START + timedelta(hours=1),
        moved_from_b_user_id=20,
        moved_from_b_end_utc=BASE_WINDOW_START + timedelta(hours=2),
        written_blocks=(),
        displaced_blocks=(),
        displaced_spans=(displaced,),
        closed_sessions=(),
        started_sessions=(),
        deferred_playtime_conflict_slot_ids=(),
        cancelled_checkin_ids=(),
        cancelled_checkin_message_ids=(),
        closed_fill_ids=(),
        closed_fill_message_ids=(),
        migrated_fills=(),
        opened_fills=(),
        fill_result=None,
    )
    _, swap_mentions = build_rotation_slots_swapped_view(result=swap_res)
    assert {u.id for u in swap_mentions.users} == {10, 20}  # type: ignore[union-attr]

    # Unassign card is always non-pinging.
    unassign_res = UnassignSlotResult(
        rotation=rot,
        team=team,
        slot=slot_a,
        start_utc=BASE_WINDOW_START,
        end_utc=BASE_WINDOW_START + timedelta(hours=1),
        affected_spans=(displaced,),
        vacate_result=VacateBlocksResult(
            rotation=rot,
            vacated_blocks=(make_block(rotation_id=rot.id, slot_id=slot_a.id),),
        ),
    )
    unassign_view = build_rotation_slot_unassigned_view(result=unassign_res)
    assert unassign_view.timeout is None
    assert unassign_view.to_components()


async def test_unassign_confirm_view_confirm_and_cancel():
    context = _make_unassign_context()
    confirmed_cb = AsyncMock()
    view = RotationSlotUnassignConfirmView(
        view_ctx=ViewContext(author_id=1),
        context=context,
        on_confirmed=confirmed_cb,
    )
    interaction = _make_interaction(user_id=1)
    result = UnassignSlotResult(
        rotation=context.rotation,
        team=context.team,
        slot=context.slot,
        start_utc=context.start_utc,
        end_utc=context.end_utc,
        affected_spans=context.affected_spans,
        vacate_result=VacateBlocksResult(rotation=context.rotation),
    )

    with (
        patch(
            "views.rotation_v2.override_views.defer_and_authorize_caller_interaction",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "views.rotation_v2.override_views.resolve_rotation_actor",
            new=AsyncMock(return_value=RotationActor(user_id=1, is_server_admin=False)),
        ),
        patch("views.rotation_v2.override_views.unassign_slot", new=AsyncMock(return_value=result)) as mock_unassign,
        patch("views.rotation_v2.common.edit_view_from_interaction", new=AsyncMock()) as mock_edit,
    ):
        await view.confirm_button.callback(interaction)

    mock_unassign.assert_awaited_once()
    mock_edit.assert_awaited_once()
    confirmed_cb.assert_awaited_once_with(interaction, result)
    assert view.confirm_button.disabled is True
    assert view.cancel_button.disabled is True
    assert view.is_finished() is True

    # Cancel flow disables controls without calling unassign_slot.
    cancel_view = RotationSlotUnassignConfirmView(view_ctx=ViewContext(author_id=1), context=_make_unassign_context())
    cancel_interaction = _make_interaction(user_id=1)
    with (
        patch("views.rotation_v2.override_views.authorize_caller_interaction", new=AsyncMock(return_value=True)),
        patch("views.rotation_v2.override_views.edit_view_from_interaction", new=AsyncMock()) as mock_cancel_edit,
    ):
        await cancel_view.cancel_button.callback(cancel_interaction)
    mock_cancel_edit.assert_awaited_once()
    assert cancel_view.is_finished() is True


async def test_unassign_confirm_view_error_routing_and_timeout_race():
    context = _make_unassign_context()
    unavailable_cb = AsyncMock()
    view = RotationSlotUnassignConfirmView(
        view_ctx=ViewContext(author_id=1),
        context=context,
        on_unavailable=unavailable_cb,
    )
    interaction = _make_interaction(user_id=1)
    with (
        patch(
            "views.rotation_v2.override_views.defer_and_authorize_caller_interaction",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "views.rotation_v2.override_views.resolve_rotation_actor",
            new=AsyncMock(return_value=RotationActor(user_id=1)),
        ),
        patch(
            "views.rotation_v2.override_views.unassign_slot",
            new=AsyncMock(side_effect=RotationV2ServiceError.slot_not_found(slot_name=context.slot.name)),
        ),
        patch("views.rotation_v2.common.edit_view_from_interaction", new=AsyncMock()),
    ):
        await view.confirm_button.callback(interaction)
    unavailable_cb.assert_awaited_once_with(interaction)
    assert view.is_finished() is True

    # Permission denied closes the view and sends an ephemeral notice.
    perm_view = RotationSlotUnassignConfirmView(view_ctx=ViewContext(author_id=1), context=_make_unassign_context())
    with (
        patch(
            "views.rotation_v2.override_views.defer_and_authorize_caller_interaction",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "views.rotation_v2.override_views.resolve_rotation_actor",
            new=AsyncMock(return_value=RotationActor(user_id=1)),
        ),
        patch(
            "views.rotation_v2.override_views.unassign_slot",
            new=AsyncMock(side_effect=RotationV2ServiceError.permission_denied(action="slot_unassign")),
        ),
        patch("views.rotation_v2.common.edit_view_from_interaction", new=AsyncMock()),
        patch("views.rotation_v2.override_views.send_ephemeral_notice", new=AsyncMock()) as mock_notice,
    ):
        await perm_view.confirm_button.callback(_make_interaction(user_id=1))
    mock_notice.assert_awaited_once()
    assert perm_view.is_finished() is True

    # Timeout firing while a transient failure is in flight finalizes once the request unwinds.
    race_view = RotationSlotUnassignConfirmView(view_ctx=ViewContext(author_id=1), context=_make_unassign_context())
    started = asyncio.Event()
    release = asyncio.Event()

    async def _slow_fail(**_kwargs):
        started.set()
        await release.wait()
        raise RuntimeError("transient db error")

    with (
        patch(
            "views.rotation_v2.override_views.defer_and_authorize_caller_interaction",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "views.rotation_v2.override_views.resolve_rotation_actor",
            new=AsyncMock(return_value=RotationActor(user_id=1)),
        ),
        patch("views.rotation_v2.override_views.unassign_slot", new=_slow_fail),
        patch("views.rotation_v2.override_views.send_ephemeral_notice", new=AsyncMock()),
        patch("views.rotation_v2.override_views.safe_edit_layout_view", new=AsyncMock()) as mock_safe_edit,
    ):
        task = asyncio.create_task(race_view.confirm_button.callback(_make_interaction(user_id=1)))
        await started.wait()
        await race_view.on_timeout()
        mock_safe_edit.assert_not_awaited()
        release.set()
        await task
    mock_safe_edit.assert_awaited_once()
    assert race_view.confirm_button.disabled is True
    assert RotationPlaytimeEndReason.UNASSIGNED.value == "unassigned"


async def test_unassign_confirm_view_isolates_unavailable_and_post_commit_edit_errors():
    context = _make_unassign_context()
    http_response = MagicMock()
    http_response.status = 404
    http_response.reason = "Not Found"
    not_found = discord.NotFound(http_response, "Unknown Message")

    unavail_view = RotationSlotUnassignConfirmView(
        view_ctx=ViewContext(author_id=1),
        context=context,
        on_unavailable=AsyncMock(side_effect=RuntimeError("boom")),
    )
    with (
        patch(
            "views.rotation_v2.override_views.defer_and_authorize_caller_interaction",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "views.rotation_v2.override_views.resolve_rotation_actor",
            new=AsyncMock(return_value=RotationActor(user_id=1)),
        ),
        patch(
            "views.rotation_v2.override_views.unassign_slot",
            new=AsyncMock(side_effect=RotationV2ServiceError.slot_not_found(slot_name=context.slot.name)),
        ),
        patch("views.rotation_v2.common.edit_view_from_interaction", new=AsyncMock()),
    ):
        await unavail_view.confirm_button.callback(_make_interaction(user_id=1))
    assert unavail_view.is_finished() is True

    confirmed_cb = AsyncMock()
    ok_view = RotationSlotUnassignConfirmView(
        view_ctx=ViewContext(author_id=1),
        context=context,
        on_confirmed=confirmed_cb,
    )
    result = UnassignSlotResult(
        rotation=context.rotation,
        team=context.team,
        slot=context.slot,
        start_utc=context.start_utc,
        end_utc=context.end_utc,
        affected_spans=context.affected_spans,
        vacate_result=VacateBlocksResult(rotation=context.rotation),
    )
    with (
        patch(
            "views.rotation_v2.override_views.defer_and_authorize_caller_interaction",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "views.rotation_v2.override_views.resolve_rotation_actor",
            new=AsyncMock(return_value=RotationActor(user_id=1)),
        ),
        patch("views.rotation_v2.override_views.unassign_slot", new=AsyncMock(return_value=result)),
        patch("views.rotation_v2.common.edit_view_from_interaction", new=AsyncMock(side_effect=not_found)),
        patch("views.rotation_v2.common.send_ephemeral_notice", new=AsyncMock()) as mock_unassign_fallback,
    ):
        await ok_view.confirm_button.callback(_make_interaction(user_id=1))
    confirmed_cb.assert_awaited_once()
    mock_unassign_fallback.assert_awaited_once()
