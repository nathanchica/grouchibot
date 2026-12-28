"""Tests for `views/rotation_v2/delete_view.py` and `views/rotation_v2/launcher_view.py`."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from data.rotation_v2.constants import RotationStatus
from services.rotation_v2.common import RotationActor
from services.rotation_v2.effects import EffectDispatchResult
from services.rotation_v2.errors import RotationV2ServiceError
from services.rotation_v2.rotations import (
    DeleteRotationResult,
    EditRotationResult,
    RotationDeleteContext,
)
from services.rotation_v2.slots import DeleteSlotResult, SlotDeleteContext
from services.rotation_v2.teams import DeleteTeamResult, TeamDeleteContext
from tests.views.rotation_v2.helpers import make_rotation, make_slot, make_summary, make_team
from utils.interactions import DeferredNoticeMode
from views.common import ViewContext
from views.rotation_v2.delete_view import (
    RotationDeleteConfirmView,
    SlotDeleteConfirmView,
    TeamDeleteConfirmView,
)
from views.rotation_v2.launcher_view import RotationEditLauncherView
from views.rotation_v2.modals import EditRotationModal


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
    interaction.response.send_modal = AsyncMock()
    interaction.edit_original_response = AsyncMock()
    interaction.followup = MagicMock()
    interaction.followup.send = AsyncMock()
    return interaction


async def test_rotation_delete_confirm_runs_role_cleanup_and_callback():
    summary = make_summary()
    cleanup = AsyncMock(return_value=("role_delete_missing_permissions",))
    confirmed = AsyncMock()
    view = RotationDeleteConfirmView(
        view_ctx=ViewContext(author_id=1),
        context=RotationDeleteContext(summary=summary),
        on_deleted_role_cleanup=cleanup,
        on_confirmed=confirmed,
    )
    interaction = _make_interaction()
    result = DeleteRotationResult(
        rotation=summary.rotation,
        closed_sessions=(),
        effect_result=EffectDispatchResult(),
        deleted_fill_message_ids=(),
        deleted_checkin_message_ids=(),
    )

    with (
        patch("views.rotation_v2.delete_view.defer_and_authorize_caller_interaction", new=AsyncMock(return_value=True)),
        patch(
            "views.rotation_v2.delete_view.resolve_rotation_actor",
            new=AsyncMock(return_value=RotationActor(user_id=1, is_server_admin=True)),
        ),
        patch("views.rotation_v2.delete_view.delete_rotation", new=AsyncMock(return_value=result)),
        patch("views.rotation_v2.common.edit_view_from_interaction", new=AsyncMock()) as mock_edit,
    ):
        await view.confirm_button.callback(interaction)

    cleanup.assert_awaited_once_with(interaction, result)
    confirmed.assert_awaited_once_with(interaction, result)
    mock_edit.assert_awaited_once()
    assert view.is_finished() is True
    assert view.confirm_button.disabled is True


async def test_team_delete_keeps_controls_on_last_slotted_team_error():
    rot = make_rotation(status=RotationStatus.RUNNING)
    team = make_team(rotation_id=rot.id, name="Team Alpha")
    view = TeamDeleteConfirmView(
        view_ctx=ViewContext(author_id=1),
        context=TeamDeleteContext(rotation=rot, team=team, slot_count=2),
    )
    interaction = _make_interaction()
    err = RotationV2ServiceError.last_slotted_team_running(alias=rot.alias, team_name=team.name)

    with (
        patch("views.rotation_v2.delete_view.defer_and_authorize_caller_interaction", new=AsyncMock(return_value=True)),
        patch(
            "views.rotation_v2.delete_view.resolve_rotation_actor",
            new=AsyncMock(return_value=RotationActor(user_id=1)),
        ),
        patch("views.rotation_v2.delete_view.delete_team", new=AsyncMock(side_effect=err)),
        patch("views.rotation_v2.delete_view.send_ephemeral_notice", new=AsyncMock()) as mock_notice,
    ):
        await view.confirm_button.callback(interaction)

    mock_notice.assert_awaited_once()
    assert view.is_finished() is False
    assert view.confirm_button.disabled is False

    # Successful retry finishes the view cleanly.
    res = DeleteTeamResult(
        rotation=rot,
        deleted_team=team,
        deleted_slot_count=2,
        closed_sessions=(),
        fill_result=None,
        effect_result=EffectDispatchResult(),
        deleted_fill_message_ids=(),
        deleted_checkin_message_ids=(),
    )
    with (
        patch("views.rotation_v2.delete_view.defer_and_authorize_caller_interaction", new=AsyncMock(return_value=True)),
        patch(
            "views.rotation_v2.delete_view.resolve_rotation_actor",
            new=AsyncMock(return_value=RotationActor(user_id=1)),
        ),
        patch("views.rotation_v2.delete_view.delete_team", new=AsyncMock(return_value=res)),
        patch("views.rotation_v2.common.edit_view_from_interaction", new=AsyncMock()),
    ):
        await view.confirm_button.callback(interaction)
    assert view.is_finished() is True


async def test_slot_delete_confirm_and_unavailable_handling():
    rot = make_rotation()
    team = make_team(rotation_id=rot.id)
    slot = make_slot(rotation_id=rot.id, team_id=team.id, name="Left Rope")
    on_unavail = AsyncMock()
    view = SlotDeleteConfirmView(
        view_ctx=ViewContext(author_id=1),
        context=SlotDeleteContext(rotation=rot, team=team, slot=slot, priority_count=3),
        on_unavailable=on_unavail,
    )
    interaction = _make_interaction()
    with (
        patch("views.rotation_v2.delete_view.defer_and_authorize_caller_interaction", new=AsyncMock(return_value=True)),
        patch(
            "views.rotation_v2.delete_view.resolve_rotation_actor",
            new=AsyncMock(return_value=RotationActor(user_id=1)),
        ),
        patch(
            "views.rotation_v2.delete_view.delete_slot",
            new=AsyncMock(side_effect=RotationV2ServiceError.slot_not_found(slot_name=slot.name)),
        ),
        patch("views.rotation_v2.common.edit_view_from_interaction", new=AsyncMock()),
    ):
        await view.confirm_button.callback(interaction)
    on_unavail.assert_awaited_once_with(interaction)
    assert view.is_finished() is True

    ok_view = SlotDeleteConfirmView(
        view_ctx=ViewContext(author_id=1),
        context=SlotDeleteContext(rotation=rot, team=team, slot=slot, priority_count=1),
    )
    res = DeleteSlotResult(
        rotation=rot,
        team=team,
        deleted_slot=slot,
        closed_session=None,
        fill_result=None,
        effect_result=EffectDispatchResult(),
        deleted_fill_message_ids=(),
        deleted_checkin_message_ids=(),
    )
    with (
        patch("views.rotation_v2.delete_view.defer_and_authorize_caller_interaction", new=AsyncMock(return_value=True)),
        patch(
            "views.rotation_v2.delete_view.resolve_rotation_actor",
            new=AsyncMock(return_value=RotationActor(user_id=1)),
        ),
        patch("views.rotation_v2.delete_view.delete_slot", new=AsyncMock(return_value=res)),
        patch("views.rotation_v2.common.edit_view_from_interaction", new=AsyncMock()),
    ):
        await ok_view.confirm_button.callback(_make_interaction())
    assert ok_view.is_finished() is True


async def test_edit_launcher_opens_modal_handles_submit_cancel_and_timeout():
    rot = make_rotation()
    sync_cb = AsyncMock(return_value=("role_rename_missing_permissions",))
    submitted_cb = AsyncMock()
    view = RotationEditLauncherView(
        view_ctx=ViewContext(author_id=1),
        rotation=rot,
        on_edited_role_sync=sync_cb,
        on_edit_submitted=submitted_cb,
    )
    interaction = _make_interaction()
    with patch("views.rotation_v2.launcher_view.authorize_caller_interaction", new=AsyncMock(return_value=True)):
        await view.edit_button.callback(interaction)

    interaction.response.send_modal.assert_awaited_once()
    sent_modal = interaction.response.send_modal.await_args.args[0]
    assert isinstance(sent_modal, EditRotationModal)
    assert sent_modal.rotation_id == rot.id

    edited_rot = make_rotation(rotation_id=rot.id, alias="newa", name="Updated")
    edit_res = EditRotationResult(
        previous=rot,
        rotation=edited_rot,
        changed=True,
        alias_changed=True,
        effect_result=EffectDispatchResult(),
    )
    assert sent_modal.on_edited_role_sync is not None
    warnings = await sent_modal.on_edited_role_sync(interaction, edit_res)
    assert warnings == ("role_rename_missing_permissions",)
    with patch("views.rotation_v2.common.edit_view_from_interaction", new=AsyncMock()) as mock_edit:
        await view.handle_edit_submitted(interaction, edit_res)
    mock_edit.assert_awaited_once()
    submitted_cb.assert_awaited_once_with(interaction, edit_res)
    assert view.is_finished() is True

    # Missing rotation and cancel paths.
    missing_view = RotationEditLauncherView(view_ctx=ViewContext(author_id=1), rotation=rot)
    with (
        patch("views.rotation_v2.launcher_view.send_deferred_ephemeral_notice", new=AsyncMock()) as mock_notice,
        patch("views.rotation_v2.launcher_view.safe_edit_layout_view", new=AsyncMock()) as mock_safe,
    ):
        await missing_view.handle_rotation_missing(interaction)
    mock_notice.assert_awaited_once()
    mock_safe.assert_awaited_once()
    assert missing_view.is_finished() is True

    cancel_view = RotationEditLauncherView(view_ctx=ViewContext(author_id=1), rotation=rot)
    with (
        patch("views.rotation_v2.launcher_view.authorize_caller_interaction", new=AsyncMock(return_value=True)),
        patch("views.rotation_v2.launcher_view.edit_view_from_interaction", new=AsyncMock()),
    ):
        await cancel_view.cancel_button.callback(_make_interaction())
    assert cancel_view.is_finished() is True

    timeout_view = RotationEditLauncherView(view_ctx=ViewContext(author_id=1), rotation=rot)
    with patch("views.rotation_v2.launcher_view.safe_edit_layout_view", new=AsyncMock()) as mock_timeout_edit:
        await timeout_view.on_timeout()
    mock_timeout_edit.assert_awaited_once()
    assert timeout_view.edit_button.disabled is True


async def test_delete_and_launcher_post_commit_error_isolation_and_missing_interaction_edit():
    summary = make_summary()
    rot = summary.rotation
    team = make_team(rotation_id=rot.id)
    slot = make_slot(rotation_id=rot.id, team_id=team.id)
    http_response = MagicMock()
    http_response.status = 404
    http_response.reason = "Not Found"
    not_found = discord.NotFound(http_response, "Unknown Message")

    # Delete view still runs on_confirmed when editing the confirmation card raises NotFound.
    confirmed = AsyncMock()
    del_view = RotationDeleteConfirmView(
        view_ctx=ViewContext(author_id=1),
        context=RotationDeleteContext(summary=summary),
        on_confirmed=confirmed,
    )
    del_res = DeleteRotationResult(
        rotation=rot,
        closed_sessions=(),
        effect_result=EffectDispatchResult(),
        deleted_fill_message_ids=(),
        deleted_checkin_message_ids=(),
    )
    with (
        patch("views.rotation_v2.delete_view.defer_and_authorize_caller_interaction", new=AsyncMock(return_value=True)),
        patch(
            "views.rotation_v2.delete_view.resolve_rotation_actor",
            new=AsyncMock(return_value=RotationActor(user_id=1, is_server_admin=True)),
        ),
        patch("views.rotation_v2.delete_view.delete_rotation", new=AsyncMock(return_value=del_res)),
        patch("views.rotation_v2.common.edit_view_from_interaction", new=AsyncMock(side_effect=not_found)),
        patch("views.rotation_v2.common.send_ephemeral_notice", new=AsyncMock()) as mock_del_fallback,
    ):
        await del_view.confirm_button.callback(_make_interaction())
    confirmed.assert_awaited_once()
    mock_del_fallback.assert_awaited_once()

    # Delete view isolates exceptions raised by on_unavailable.
    slot_del_view = SlotDeleteConfirmView(
        view_ctx=ViewContext(author_id=1),
        context=SlotDeleteContext(rotation=rot, team=team, slot=slot, priority_count=0),
        on_unavailable=AsyncMock(side_effect=RuntimeError("boom")),
    )
    with (
        patch("views.rotation_v2.delete_view.defer_and_authorize_caller_interaction", new=AsyncMock(return_value=True)),
        patch(
            "views.rotation_v2.delete_view.resolve_rotation_actor",
            new=AsyncMock(return_value=RotationActor(user_id=1)),
        ),
        patch(
            "views.rotation_v2.delete_view.delete_slot",
            new=AsyncMock(side_effect=RotationV2ServiceError.slot_not_found(slot_name=slot.name)),
        ),
        patch("views.rotation_v2.common.edit_view_from_interaction", new=AsyncMock()),
    ):
        await slot_del_view.confirm_button.callback(_make_interaction())
    assert slot_del_view.is_finished() is True

    # Launcher still runs on_edit_submitted when editing the launcher card raises NotFound.
    submitted_cb = AsyncMock()
    launcher = RotationEditLauncherView(
        view_ctx=ViewContext(author_id=1),
        rotation=rot,
        on_edit_submitted=submitted_cb,
    )
    edit_res = EditRotationResult(
        previous=rot,
        rotation=rot,
        changed=False,
        alias_changed=False,
        effect_result=EffectDispatchResult(),
    )
    with (
        patch("views.rotation_v2.common.edit_view_from_interaction", new=AsyncMock(side_effect=not_found)),
        patch("views.rotation_v2.common.send_ephemeral_notice", new=AsyncMock()) as mock_edit_fallback,
    ):
        await launcher.handle_edit_submitted(_make_interaction(), edit_res)
    submitted_cb.assert_awaited_once()
    mock_edit_fallback.assert_awaited_once()

    # Late Cancel and on_timeout after handle_edit_submitted must not overwrite Rotation Updated.
    late_cancel_inter = _make_interaction()
    with (
        patch("views.rotation_v2.launcher_view.authorize_caller_interaction", new=AsyncMock(return_value=True)),
        patch("views.rotation_v2.launcher_view.edit_view_from_interaction", new=AsyncMock()) as mock_cancel_edit,
        patch("views.rotation_v2.launcher_view.safe_edit_layout_view", new=AsyncMock()) as mock_timeout_edit,
    ):
        await launcher.cancel_button.callback(late_cancel_inter)
        await launcher.on_timeout()
    mock_cancel_edit.assert_not_awaited()
    mock_timeout_edit.assert_not_awaited()
    assert "Rotation Updated" in str(launcher.to_components())

    # Clicking Edit after timeout does not open a modal.
    expired_launcher = RotationEditLauncherView(view_ctx=ViewContext(author_id=1), rotation=rot)
    edit_after_timeout_inter = _make_interaction()
    with (
        patch("views.rotation_v2.launcher_view.safe_edit_layout_view", new=AsyncMock()),
        patch("views.rotation_v2.launcher_view.authorize_caller_interaction", new=AsyncMock(return_value=True)),
    ):
        await expired_launcher.on_timeout()
        await expired_launcher.edit_button.callback(edit_after_timeout_inter)
    edit_after_timeout_inter.response.send_modal.assert_not_awaited()
    edit_after_timeout_inter.response.defer.assert_awaited_once()

    # Ephemeral launcher with self.interaction=None still disables controls via the active MESSAGE_UPDATE interaction.
    orphan_launcher = RotationEditLauncherView(
        view_ctx=ViewContext(author_id=1),
        rotation=rot,
        is_ephemeral=True,
        interaction=None,
    )
    active_inter = _make_interaction()
    active_inter.response.is_done = MagicMock(return_value=True)
    with (
        patch("views.rotation_v2.launcher_view.send_deferred_ephemeral_notice", new=AsyncMock()) as mock_notice,
        patch(
            "views.rotation_v2.launcher_view.safe_edit_view_from_interaction",
            new=AsyncMock(return_value=True),
        ) as mock_edit,
    ):
        await orphan_launcher.handle_rotation_missing(
            active_inter,
            deferred_mode=DeferredNoticeMode.MESSAGE_UPDATE,
        )
    mock_notice.assert_awaited_once()
    mock_edit.assert_awaited_once()
    assert orphan_launcher.edit_button.disabled is True


async def test_edit_launcher_rejects_stale_cancelled_and_concurrent_modal_submissions():
    rot = make_rotation()
    edited_rot = make_rotation(rotation_id=rot.id, alias="newa", name="Updated")
    edit_res = EditRotationResult(
        previous=rot,
        rotation=edited_rot,
        changed=True,
        alias_changed=True,
        effect_result=EffectDispatchResult(),
    )

    async def _open_modal(launcher: RotationEditLauncherView) -> EditRotationModal:
        inter = _make_interaction()
        with patch("views.rotation_v2.launcher_view.authorize_caller_interaction", new=AsyncMock(return_value=True)):
            await launcher.edit_button.callback(inter)
        assert inter.response.send_modal.await_args is not None
        modal = inter.response.send_modal.await_args.args[0]
        assert isinstance(modal, EditRotationModal)
        return modal

    # 1. Modal opened before Cancel is rejected without calling edit_rotation and preserves cancelled state.
    cancel_launcher = RotationEditLauncherView(view_ctx=ViewContext(author_id=1), rotation=rot)
    cancelled_modal = await _open_modal(cancel_launcher)
    with (
        patch("views.rotation_v2.launcher_view.authorize_caller_interaction", new=AsyncMock(return_value=True)),
        patch("views.rotation_v2.launcher_view.edit_view_from_interaction", new=AsyncMock()),
    ):
        await cancel_launcher.cancel_button.callback(_make_interaction())
    assert "Edit Cancelled" in str(cancel_launcher.to_components())

    with (
        patch("views.rotation_v2.modals.precheck_interaction_guild_caller", new=AsyncMock(return_value=True)),
        patch("views.rotation_v2.modals.authorize_caller_interaction", new=AsyncMock(return_value=True)),
        patch("views.rotation_v2.modals.edit_rotation", new=AsyncMock(return_value=edit_res)) as mock_edit_cancelled,
        patch("views.rotation_v2.modals.send_deferred_ephemeral_notice", new=AsyncMock()) as mock_cancelled_notice,
    ):
        await cancelled_modal.on_submit(_make_interaction())
    mock_edit_cancelled.assert_not_awaited()
    assert mock_cancelled_notice.await_args is not None
    assert "already cancelled" in mock_cancelled_notice.await_args.kwargs["message"]
    assert "Edit Cancelled" in str(cancel_launcher.to_components())

    # 2. Opening modal 1 then modal 2 rejects stale modal 1, allows modal 2, and rejects modal 1 after completion.
    supersede_launcher = RotationEditLauncherView(view_ctx=ViewContext(author_id=1), rotation=rot)
    modal_1 = await _open_modal(supersede_launcher)
    modal_2 = await _open_modal(supersede_launcher)
    with (
        patch("views.rotation_v2.modals.precheck_interaction_guild_caller", new=AsyncMock(return_value=True)),
        patch("views.rotation_v2.modals.authorize_caller_interaction", new=AsyncMock(return_value=True)),
        patch("views.rotation_v2.modals.edit_rotation", new=AsyncMock(return_value=edit_res)) as mock_edit_stale,
        patch("views.rotation_v2.modals.send_deferred_ephemeral_notice", new=AsyncMock()) as mock_stale_notice,
    ):
        await modal_1.on_submit(_make_interaction())
    mock_edit_stale.assert_not_awaited()
    assert mock_stale_notice.await_args is not None
    assert "outdated" in mock_stale_notice.await_args.kwargs["message"]

    with (
        patch("views.rotation_v2.modals.precheck_interaction_guild_caller", new=AsyncMock(return_value=True)),
        patch("views.rotation_v2.modals.authorize_caller_interaction", new=AsyncMock(return_value=True)),
        patch(
            "views.rotation_v2.modals.resolve_rotation_actor",
            new=AsyncMock(return_value=RotationActor(user_id=1)),
        ),
        patch("views.rotation_v2.modals.edit_rotation", new=AsyncMock(return_value=edit_res)) as mock_edit_m2,
        patch("views.rotation_v2.common.edit_view_from_interaction", new=AsyncMock()),
    ):
        await modal_2.on_submit(_make_interaction())
    mock_edit_m2.assert_awaited_once()
    assert "Rotation Updated" in str(supersede_launcher.to_components())

    with (
        patch("views.rotation_v2.modals.precheck_interaction_guild_caller", new=AsyncMock(return_value=True)),
        patch("views.rotation_v2.modals.authorize_caller_interaction", new=AsyncMock(return_value=True)),
        patch("views.rotation_v2.modals.edit_rotation", new=AsyncMock(return_value=edit_res)) as mock_edit_done,
        patch("views.rotation_v2.modals.send_deferred_ephemeral_notice", new=AsyncMock()) as mock_done_notice,
    ):
        await modal_1.on_submit(_make_interaction())
    mock_edit_done.assert_not_awaited()
    assert mock_done_notice.await_args is not None
    assert "already been completed" in mock_done_notice.await_args.kwargs["message"]

    # 3. While a modal submission is in flight, Cancel/Edit are deferred and timeout is deferred until commit.
    busy_launcher = RotationEditLauncherView(view_ctx=ViewContext(author_id=1), rotation=rot)
    busy_modal = await _open_modal(busy_launcher)
    started = asyncio.Event()
    release = asyncio.Event()

    async def _slow_edit(**_kwargs: object) -> EditRotationResult:
        started.set()
        await release.wait()
        return edit_res

    with (
        patch("views.rotation_v2.modals.precheck_interaction_guild_caller", new=AsyncMock(return_value=True)),
        patch("views.rotation_v2.modals.authorize_caller_interaction", new=AsyncMock(return_value=True)),
        patch(
            "views.rotation_v2.modals.resolve_rotation_actor",
            new=AsyncMock(return_value=RotationActor(user_id=1)),
        ),
        patch("views.rotation_v2.modals.edit_rotation", new=_slow_edit),
        patch("views.rotation_v2.launcher_view.authorize_caller_interaction", new=AsyncMock(return_value=True)),
        patch("views.rotation_v2.launcher_view.edit_view_from_interaction", new=AsyncMock()) as mock_busy_cancel,
        patch("views.rotation_v2.common.edit_view_from_interaction", new=AsyncMock()) as mock_busy_update,
        patch("views.rotation_v2.launcher_view.safe_edit_layout_view", new=AsyncMock()) as mock_busy_timeout,
    ):
        submit_task = asyncio.create_task(busy_modal.on_submit(_make_interaction()))
        await started.wait()

        cancel_inter = _make_interaction()
        edit_inter = _make_interaction()
        await busy_launcher.cancel_button.callback(cancel_inter)
        await busy_launcher.edit_button.callback(edit_inter)
        await busy_launcher.on_timeout()

        cancel_inter.response.defer.assert_awaited_once()
        edit_inter.response.defer.assert_awaited_once()
        edit_inter.response.send_modal.assert_not_awaited()
        mock_busy_cancel.assert_not_awaited()
        mock_busy_timeout.assert_not_awaited()

        release.set()
        await submit_task

    mock_busy_update.assert_awaited_once()
    mock_busy_timeout.assert_not_awaited()
    assert "Rotation Updated" in str(busy_launcher.to_components())

    # 4. Recoverable service error releases _is_busy so the launcher stays usable.
    retry_launcher = RotationEditLauncherView(view_ctx=ViewContext(author_id=1), rotation=rot)
    retry_modal = await _open_modal(retry_launcher)
    with (
        patch("views.rotation_v2.modals.precheck_interaction_guild_caller", new=AsyncMock(return_value=True)),
        patch("views.rotation_v2.modals.authorize_caller_interaction", new=AsyncMock(return_value=True)),
        patch(
            "views.rotation_v2.modals.resolve_rotation_actor",
            new=AsyncMock(return_value=RotationActor(user_id=1)),
        ),
        patch(
            "views.rotation_v2.modals.edit_rotation",
            new=AsyncMock(side_effect=RotationV2ServiceError.alias_already_exists(alias="dup")),
        ),
        patch("views.rotation_v2.modals.send_deferred_ephemeral_notice", new=AsyncMock()) as mock_retry_err,
    ):
        await retry_modal.on_submit(_make_interaction())
    mock_retry_err.assert_awaited_once()
    assert retry_launcher._is_busy is False
    assert retry_launcher.is_finished() is False

    # 5. A modal opened before on_timeout() still succeeds after timeout and updates the launcher.
    timeout_launcher = RotationEditLauncherView(view_ctx=ViewContext(author_id=1), rotation=rot)
    pre_timeout_modal = await _open_modal(timeout_launcher)
    with patch("views.rotation_v2.launcher_view.safe_edit_layout_view", new=AsyncMock()):
        await timeout_launcher.on_timeout()
    with (
        patch("views.rotation_v2.modals.precheck_interaction_guild_caller", new=AsyncMock(return_value=True)),
        patch("views.rotation_v2.modals.authorize_caller_interaction", new=AsyncMock(return_value=True)),
        patch(
            "views.rotation_v2.modals.resolve_rotation_actor",
            new=AsyncMock(return_value=RotationActor(user_id=1)),
        ),
        patch("views.rotation_v2.modals.edit_rotation", new=AsyncMock(return_value=edit_res)),
        patch("views.rotation_v2.common.edit_view_from_interaction", new=AsyncMock()) as mock_post_timeout_edit,
    ):
        await pre_timeout_modal.on_submit(_make_interaction())
    mock_post_timeout_edit.assert_awaited_once()
    assert "Rotation Updated" in str(timeout_launcher.to_components())

    # 6. Direct late handle_edit_submitted calls after cancel or completion are ignored.
    late_cb = AsyncMock()
    after_cancel = RotationEditLauncherView(
        view_ctx=ViewContext(author_id=1),
        rotation=rot,
        on_edit_submitted=late_cb,
    )
    with (
        patch("views.rotation_v2.launcher_view.authorize_caller_interaction", new=AsyncMock(return_value=True)),
        patch("views.rotation_v2.launcher_view.edit_view_from_interaction", new=AsyncMock()),
    ):
        await after_cancel.cancel_button.callback(_make_interaction())
    with patch("views.rotation_v2.common.edit_view_from_interaction", new=AsyncMock()) as mock_ignored_edit:
        await after_cancel.handle_edit_submitted(_make_interaction(), edit_res)
    mock_ignored_edit.assert_not_awaited()
    late_cb.assert_not_awaited()
    assert "Edit Cancelled" in str(after_cancel.to_components())

    repeat_cb = AsyncMock()
    after_done = RotationEditLauncherView(
        view_ctx=ViewContext(author_id=1),
        rotation=rot,
        on_edit_submitted=repeat_cb,
    )
    with patch("views.rotation_v2.common.edit_view_from_interaction", new=AsyncMock()) as mock_repeat_edit:
        await after_done.handle_edit_submitted(_make_interaction(), edit_res)
        await after_done.handle_edit_submitted(_make_interaction(), edit_res)
    mock_repeat_edit.assert_awaited_once()
    repeat_cb.assert_awaited_once()
