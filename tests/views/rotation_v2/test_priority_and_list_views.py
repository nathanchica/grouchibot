"""Tests for `views/rotation_v2/priority_view.py` and `views/rotation_v2/list_view.py`."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import discord
import pytest

from data.rotation_v2.constants import RotationAccess, RotationStatus
from data.rotation_v2.types import RotationListEntry, RotationListPage
from services.rotation_v2.common import RotationActor
from services.rotation_v2.errors import RotationV2ServiceError
from services.rotation_v2.slots import UpdateSlotPrioritiesResult
from tests.views.rotation_v2.helpers import make_rotation, make_slot, make_team
from utils.constants import GENERIC_ERROR
from views.context import ViewContext
from views.rotation_v2.list_view import RotationListView
from views.rotation_v2.priority_view import (
    SlotPriorityEditorView,
    _InvalidPrioritySelectionError,
    _resolve_selected_user_ids,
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
    interaction.response.edit_message = AsyncMock()
    interaction.response.send_message = AsyncMock()
    interaction.edit_original_response = AsyncMock()
    interaction.followup = MagicMock()
    interaction.followup.send = AsyncMock()
    return interaction


def _make_list_page(*, page: int = 0, total_pages: int = 2, total_count: int = 3) -> RotationListPage:
    entry = RotationListEntry(
        rotation_id=uuid4(),
        server_id=100,
        channel_id=200,
        name="Main",
        alias="main",
        access=RotationAccess.PUBLIC,
        status=RotationStatus.RUNNING,
        team_count=1,
        slot_count=2,
        member_count=5,
        leader_ids=(1,),
    )
    return RotationListPage(
        entries=(entry,),
        page=page,
        page_size=2,
        total_count=total_count,
        total_pages=total_pages,
    )


async def test_priority_editor_update_clear_done_and_bot_snapback():
    rot = make_rotation()
    team = make_team(rotation_id=rot.id)
    slot = make_slot(rotation_id=rot.id, team_id=team.id, priority_user_ids=(10,))
    view = SlotPriorityEditorView(
        view_ctx=ViewContext(author_id=1),
        rotation=rot,
        team=team,
        slot=slot,
        display_names={"10": "Alice"},
    )
    assert [dv.id for dv in view.user_select.default_values] == [10]
    assert view.clear_button.disabled is False

    # Bot pick snaps selection back and sends ephemeral warning.
    bot_user = SimpleNamespace(id=999, bot=True, system=False)
    with (
        patch("views.rotation_v2.common.edit_view_from_interaction", new=AsyncMock()) as mock_edit,
        patch("views.rotation_v2.priority_view.send_ephemeral_notice", new=AsyncMock()) as mock_notice,
    ):
        await view.apply_selected_values(interaction=_make_interaction(), selected_values=(bot_user,))
    mock_edit.assert_awaited_once()
    mock_notice.assert_awaited_once()
    assert view.priority_user_ids == (10,)

    # Valid update persists and resolves display names.
    updated_slot = make_slot(rotation_id=rot.id, team_id=team.id, slot_id=slot.id, priority_user_ids=(10, 20))
    update_res = UpdateSlotPrioritiesResult(
        rotation=rot,
        team=team,
        slot=updated_slot,
        previous_priority_user_ids=(10,),
        priority_user_ids=(10, 20),
        changed=True,
    )
    user10 = SimpleNamespace(id=10, bot=False, system=False, display_name="Alice")
    user20 = SimpleNamespace(id=20, bot=False, system=False, display_name="Bob")
    with (
        patch(
            "views.rotation_v2.priority_view.resolve_rotation_actor",
            new=AsyncMock(return_value=RotationActor(user_id=1)),
        ),
        patch("views.rotation_v2.priority_view.set_slot_priorities", new=AsyncMock(return_value=update_res)),
        patch(
            "views.rotation_v2.priority_view.resolve_display_names",
            new=AsyncMock(return_value={"10": "Alice", "20": "Bob"}),
        ),
        patch("views.rotation_v2.common.edit_view_from_interaction", new=AsyncMock()),
    ):
        await view.apply_selected_values(interaction=_make_interaction(), selected_values=(user10, user20))
    assert view.priority_user_ids == (10, 20)
    assert view.display_names["20"] == "Bob"

    # Non-roster recoverable error snaps back without closing editor.
    non_member_err = RotationV2ServiceError.priority_not_roster_member(non_member_user_ids=(99,), alias=rot.alias)
    user99 = SimpleNamespace(id=99, bot=False, system=False, display_name="Carol")
    with (
        patch(
            "views.rotation_v2.priority_view.resolve_rotation_actor",
            new=AsyncMock(return_value=RotationActor(user_id=1)),
        ),
        patch("views.rotation_v2.priority_view.set_slot_priorities", new=AsyncMock(side_effect=non_member_err)),
        patch("views.rotation_v2.common.edit_view_from_interaction", new=AsyncMock()),
        patch("views.rotation_v2.priority_view.send_ephemeral_notice", new=AsyncMock()) as mock_err_notice,
    ):
        await view.apply_selected_values(interaction=_make_interaction(), selected_values=(user99,))
    mock_err_notice.assert_awaited_once()
    assert view.priority_user_ids == (10, 20)
    assert view.is_finished() is False

    # Clear empties pool and disables Clear button.
    cleared_slot = make_slot(rotation_id=rot.id, team_id=team.id, slot_id=slot.id, priority_user_ids=())
    clear_res = UpdateSlotPrioritiesResult(
        rotation=rot,
        team=team,
        slot=cleared_slot,
        previous_priority_user_ids=(10, 20),
        priority_user_ids=(),
        changed=True,
    )
    with (
        patch(
            "views.rotation_v2.priority_view.resolve_rotation_actor",
            new=AsyncMock(return_value=RotationActor(user_id=1)),
        ),
        patch("views.rotation_v2.priority_view.set_slot_priorities", new=AsyncMock(return_value=clear_res)),
        patch("views.rotation_v2.common.edit_view_from_interaction", new=AsyncMock()),
    ):
        await view.clear_priorities(interaction=_make_interaction())
    assert view.priority_user_ids == ()
    assert view.clear_button.disabled is True

    # Done closes the editor cleanly.
    with patch("views.rotation_v2.priority_view.edit_view_from_interaction", new=AsyncMock()):
        await view.close_editor(interaction=_make_interaction())
    assert view.is_finished() is True
    assert view.user_select.disabled is True


async def test_priority_editor_terminal_errors_and_timeout():
    rot = make_rotation()
    team = make_team(rotation_id=rot.id)
    slot = make_slot(rotation_id=rot.id, team_id=team.id)

    missing_view = SlotPriorityEditorView(view_ctx=ViewContext(author_id=1), rotation=rot, team=team, slot=slot)
    with (
        patch(
            "views.rotation_v2.priority_view.resolve_rotation_actor",
            new=AsyncMock(return_value=RotationActor(user_id=1)),
        ),
        patch(
            "views.rotation_v2.priority_view.set_slot_priorities",
            new=AsyncMock(side_effect=RotationV2ServiceError.slot_not_found(slot_name=slot.name)),
        ),
        patch("views.rotation_v2.common.edit_view_from_interaction", new=AsyncMock()),
        patch("views.rotation_v2.priority_view.send_ephemeral_notice", new=AsyncMock()),
    ):
        await missing_view.apply_selected_values(interaction=_make_interaction(), selected_values=())
    assert missing_view.is_finished() is True

    timeout_view = SlotPriorityEditorView(view_ctx=ViewContext(author_id=1), rotation=rot, team=team, slot=slot)
    with patch("views.rotation_v2.priority_view.safe_edit_layout_view", new=AsyncMock()) as mock_safe:
        await timeout_view.on_timeout()
    mock_safe.assert_awaited_once()
    assert timeout_view.done_button.disabled is True


async def test_rotation_list_view_pagination_and_single_page_stop():
    single = RotationListView(
        view_ctx=ViewContext(author_id=1),
        list_page=_make_list_page(page=0, total_pages=1, total_count=1),
    )
    assert single.is_finished() is True

    paged = RotationListView(
        view_ctx=ViewContext(author_id=1),
        list_page=_make_list_page(page=0, total_pages=2, total_count=3),
    )
    assert paged.prev_button.disabled is True
    assert paged.next_button.disabled is False

    page2 = _make_list_page(page=1, total_pages=2, total_count=3)
    with (
        patch("views.rotation_v2.list_view.defer_and_authorize_caller_interaction", new=AsyncMock(return_value=True)),
        patch("views.rotation_v2.list_view.list_rotations", new=AsyncMock(return_value=page2)) as mock_list,
        patch("views.rotation_v2.common.edit_view_from_interaction", new=AsyncMock()) as mock_edit,
    ):
        await paged.next_button.callback(_make_interaction())

    mock_list.assert_awaited_once()
    mock_edit.assert_awaited_once()
    assert paged.page == 1
    assert paged.prev_button.disabled is False
    assert paged.next_button.disabled is True

    with patch("views.rotation_v2.list_view.safe_edit_layout_view", new=AsyncMock()) as mock_timeout:
        await paged.on_timeout()
    mock_timeout.assert_awaited_once()
    assert paged.prev_button.disabled is True


async def test_resolve_selected_user_ids_validates_raw_ids_via_guild():
    guild = MagicMock(spec=discord.Guild)

    with pytest.raises(ValueError, match="positive"):
        await _resolve_selected_user_ids(values=(0,), guild=guild)
    with pytest.raises(ValueError, match="positive"):
        await _resolve_selected_user_ids(values=("0",), guild=guild)
    with pytest.raises(TypeError):
        await _resolve_selected_user_ids(values=("²",), guild=guild)
    with pytest.raises(TypeError):
        await _resolve_selected_user_ids(values=(True,), guild=guild)

    bot_member = SimpleNamespace(id=888, bot=True, system=False, display_name="Bot")
    with patch("views.rotation_v2.priority_view.lookup_guild_member", new=AsyncMock(return_value=bot_member)):
        with pytest.raises(_InvalidPrioritySelectionError, match="Bots and system accounts"):
            await _resolve_selected_user_ids(values=("888",), guild=guild)
        with pytest.raises(_InvalidPrioritySelectionError, match="Bots and system accounts"):
            await _resolve_selected_user_ids(values=(888,), guild=guild)

    system_member = SimpleNamespace(id=777, bot=False, system=True, display_name="System")
    with (
        patch("views.rotation_v2.priority_view.lookup_guild_member", new=AsyncMock(return_value=system_member)),
        pytest.raises(_InvalidPrioritySelectionError, match="Bots and system accounts"),
    ):
        await _resolve_selected_user_ids(values=("777",), guild=guild)

    with (
        patch("views.rotation_v2.priority_view.lookup_guild_member", new=AsyncMock(return_value=None)),
        pytest.raises(_InvalidPrioritySelectionError, match="no longer a member of this server"),
    ):
        await _resolve_selected_user_ids(values=("555",), guild=guild)

    valid_member = SimpleNamespace(id=20, bot=False, system=False, display_name="Bob")
    with patch(
        "views.rotation_v2.priority_view.lookup_guild_member",
        new=AsyncMock(return_value=valid_member),
    ) as mock_lookup:
        resolved_ids, resolved_names = await _resolve_selected_user_ids(values=("20", "20"), guild=guild)
    assert resolved_ids == (20,)
    assert resolved_names == {"20": "Bob"}
    mock_lookup.assert_awaited_once_with(guild=guild, user_id=20)


async def test_priority_editor_rejects_raw_string_bot_and_non_member_ids():
    rot = make_rotation()
    team = make_team(rotation_id=rot.id)
    slot = make_slot(rotation_id=rot.id, team_id=team.id, priority_user_ids=(10,))
    view = SlotPriorityEditorView(
        view_ctx=ViewContext(author_id=1),
        rotation=rot,
        team=team,
        slot=slot,
        display_names={"10": "Alice"},
    )

    bot_member = SimpleNamespace(id=888, bot=True, system=False, display_name="Bot")
    with (
        patch("views.rotation_v2.priority_view.lookup_guild_member", new=AsyncMock(return_value=bot_member)),
        patch("views.rotation_v2.priority_view.set_slot_priorities", new=AsyncMock()) as mock_set,
        patch("views.rotation_v2.common.edit_view_from_interaction", new=AsyncMock()) as mock_edit,
        patch("views.rotation_v2.priority_view.send_ephemeral_notice", new=AsyncMock()) as mock_notice,
    ):
        await view.apply_selected_values(interaction=_make_interaction(), selected_values=("888",))
    mock_set.assert_not_awaited()
    mock_edit.assert_awaited_once()
    assert mock_notice.await_args is not None
    assert "Bots and system accounts" in mock_notice.await_args.kwargs["message"]
    assert view.priority_user_ids == (10,)

    with (
        patch("views.rotation_v2.priority_view.lookup_guild_member", new=AsyncMock(return_value=None)),
        patch("views.rotation_v2.priority_view.set_slot_priorities", new=AsyncMock()) as mock_set_missing,
        patch("views.rotation_v2.common.edit_view_from_interaction", new=AsyncMock()) as mock_edit_missing,
        patch("views.rotation_v2.priority_view.send_ephemeral_notice", new=AsyncMock()) as mock_notice_missing,
    ):
        await view.apply_selected_values(interaction=_make_interaction(), selected_values=("555",))
    mock_set_missing.assert_not_awaited()
    mock_edit_missing.assert_awaited_once()
    assert mock_notice_missing.await_args is not None
    assert "no longer a member of this server" in mock_notice_missing.await_args.kwargs["message"]
    assert view.priority_user_ids == (10,)

    # Malformed payloads raising ValueError ("0") or TypeError ("²") snap back with GENERIC_ERROR.
    for bad_values in (("0",), ("²",)):
        with (
            patch("views.rotation_v2.priority_view.set_slot_priorities", new=AsyncMock()) as mock_set_bad,
            patch("views.rotation_v2.common.edit_view_from_interaction", new=AsyncMock()) as mock_edit_bad,
            patch("views.rotation_v2.priority_view.send_ephemeral_notice", new=AsyncMock()) as mock_notice_bad,
        ):
            await view.apply_selected_values(interaction=_make_interaction(), selected_values=bad_values)
        mock_set_bad.assert_not_awaited()
        mock_edit_bad.assert_awaited_once()
        assert mock_notice_bad.await_args is not None
        assert mock_notice_bad.await_args.kwargs["message"] == GENERIC_ERROR
        assert view.priority_user_ids == (10,)
        assert view.is_finished() is False


async def test_list_view_stops_when_shrunk_to_one_page_and_guards_disabled_edit():
    paged = RotationListView(
        view_ctx=ViewContext(author_id=1),
        list_page=_make_list_page(page=0, total_pages=2, total_count=3),
    )
    assert paged.is_finished() is False
    paged.set_page_data(list_page=_make_list_page(page=0, total_pages=1, total_count=1))
    assert paged.is_finished() is True

    # If the view times out while list_rotations is in flight, skip editing after await.
    racing = RotationListView(
        view_ctx=ViewContext(author_id=1),
        list_page=_make_list_page(page=0, total_pages=2, total_count=3),
    )

    async def _slow_list(**_kwargs):
        racing.disable_all()
        return _make_list_page(page=1, total_pages=2, total_count=3)

    with (
        patch("views.rotation_v2.list_view.defer_and_authorize_caller_interaction", new=AsyncMock(return_value=True)),
        patch("views.rotation_v2.list_view.list_rotations", new=_slow_list),
        patch("views.rotation_v2.common.edit_view_from_interaction", new=AsyncMock()) as mock_edit,
    ):
        await racing.next_button.callback(_make_interaction())
    mock_edit.assert_not_awaited()

    # Concurrent on_timeout waits for _update_lock and disables controls without resurrection.
    locked_view = RotationListView(
        view_ctx=ViewContext(author_id=1),
        list_page=_make_list_page(page=0, total_pages=2, total_count=3),
    )
    started = asyncio.Event()
    release = asyncio.Event()

    async def _blocking_list(**_kwargs):
        started.set()
        await release.wait()
        return _make_list_page(page=1, total_pages=2, total_count=3)

    with (
        patch("views.rotation_v2.list_view.defer_and_authorize_caller_interaction", new=AsyncMock(return_value=True)),
        patch("views.rotation_v2.list_view.list_rotations", new=_blocking_list),
        patch("views.rotation_v2.common.edit_view_from_interaction", new=AsyncMock()) as mock_page_edit,
        patch("views.rotation_v2.list_view.safe_edit_layout_view", new=AsyncMock()) as mock_timeout_edit,
    ):
        page_task = asyncio.create_task(locked_view.next_button.callback(_make_interaction()))
        await started.wait()
        timeout_task = asyncio.create_task(locked_view.on_timeout())
        release.set()
        await page_task
        await timeout_task
    mock_page_edit.assert_awaited_once()
    mock_timeout_edit.assert_awaited_once()
    assert locked_view._disabled is True
    assert locked_view.prev_button.disabled is True
    assert locked_view.next_button.disabled is True


async def test_priority_editor_sends_notice_even_if_edit_raises_not_found():
    rot = make_rotation()
    team = make_team(rotation_id=rot.id)
    slot = make_slot(rotation_id=rot.id, team_id=team.id)
    http_response = MagicMock()
    http_response.status = 404
    http_response.reason = "Not Found"
    not_found = discord.NotFound(http_response, "Unknown Message")

    view = SlotPriorityEditorView(view_ctx=ViewContext(author_id=1), rotation=rot, team=team, slot=slot)
    with (
        patch(
            "views.rotation_v2.priority_view.resolve_rotation_actor",
            new=AsyncMock(return_value=RotationActor(user_id=1)),
        ),
        patch(
            "views.rotation_v2.priority_view.set_slot_priorities",
            new=AsyncMock(side_effect=RotationV2ServiceError.permission_denied(action="slot_priority")),
        ),
        patch("views.rotation_v2.common.edit_view_from_interaction", new=AsyncMock(side_effect=not_found)),
        patch("views.rotation_v2.priority_view.send_ephemeral_notice", new=AsyncMock()) as mock_notice,
    ):
        await view.apply_selected_values(interaction=_make_interaction(), selected_values=())
    mock_notice.assert_awaited_once()
    assert view.is_finished() is True


async def test_priority_editor_isolates_name_lookup_and_sends_fallback_on_edit_failure():
    rot = make_rotation()
    team = make_team(rotation_id=rot.id)
    slot = make_slot(rotation_id=rot.id, team_id=team.id, priority_user_ids=(10,))
    updated_slot = make_slot(rotation_id=rot.id, team_id=team.id, slot_id=slot.id, priority_user_ids=(10, 20))
    update_res = UpdateSlotPrioritiesResult(
        rotation=rot,
        team=team,
        slot=updated_slot,
        previous_priority_user_ids=(10,),
        priority_user_ids=(10, 20),
        changed=True,
    )
    http_response = MagicMock()
    http_response.status = 404
    http_response.reason = "Not Found"
    not_found = discord.NotFound(http_response, "Unknown Message")

    view = SlotPriorityEditorView(view_ctx=ViewContext(author_id=1), rotation=rot, team=team, slot=slot)
    user10 = SimpleNamespace(id=10, bot=False, system=False, display_name="Alice")
    user20 = SimpleNamespace(id=20, bot=False, system=False, display_name="Bob")
    with (
        patch(
            "views.rotation_v2.priority_view.resolve_rotation_actor",
            new=AsyncMock(return_value=RotationActor(user_id=1)),
        ),
        patch("views.rotation_v2.priority_view.set_slot_priorities", new=AsyncMock(return_value=update_res)),
        patch("views.rotation_v2.priority_view.resolve_display_names", new=AsyncMock(side_effect=RuntimeError("boom"))),
        patch("views.rotation_v2.common.edit_view_from_interaction", new=AsyncMock(side_effect=not_found)),
        patch("views.rotation_v2.common.send_ephemeral_notice", new=AsyncMock()) as mock_fallback,
    ):
        await view.apply_selected_values(interaction=_make_interaction(), selected_values=(user10, user20))
    assert view.priority_user_ids == (10, 20)
    mock_fallback.assert_awaited_once()
