import logging
from datetime import UTC, datetime
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from sqlalchemy.exc import OperationalError

from data.metrics.constants import MetricOutcome
from data.rotation.models import RotationSlot
from handlers.common import get_command_metric_outcome
from handlers.rotation.slots import (
    handle_slash_rotation_slot_add,
    handle_slash_rotation_slot_priority,
    handle_slash_rotation_slot_remove,
    handle_slash_rotation_slot_rename,
)
from services.errors import AdminPermissionError
from services.rotation.errors import RotationError
from services.rotation.types import (
    CreateRotationSlotOutcome,
    RenameRotationSlotOutcome,
    RotationRef,
    SlotDeleteContext,
    SlotPriorityEditorData,
)
from tests.factories import make_rotation_team
from tests.handlers.rotation.helpers import (
    assert_allowed_mentions_none,
    make_interaction,
    make_test_rotation,
)
from utils.constants import ADMIN_PERMISSION_ERROR, GENERIC_ERROR, GUILD_ONLY_ERROR
from views.rotation.delete_view import SlotDeleteConfirmView
from views.rotation.priority_view import SlotPriorityEditorView


def _make_slot(*, team_id, name: str = "Top Platform", sort_order: int = 1) -> RotationSlot:
    now = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)
    return RotationSlot(
        id=uuid4(),
        team_id=team_id,
        name=name,
        sort_order=sort_order,
        created_at=now,
        updated_at=now,
    )


async def test_handle_slash_rotation_slot_add_rename_remove_and_priority_happy_paths():
    rotation = make_test_rotation()
    team = make_rotation_team(rotation_id=rotation.id, name="ch19", sort_order=1)
    slot = _make_slot(team_id=team.id, name="Top Platform")

    # /rotation slot add (omitted and explicit team)
    add_ix = make_interaction()
    add_outcome = CreateRotationSlotOutcome(rotation=rotation, team=team, slot=slot)
    with (
        patch("handlers.rotation.slots.add_rotation_slot", new=AsyncMock(return_value=add_outcome)) as mock_add,
        patch("handlers.rotation.common.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_slash_rotation_slot_add(interaction=add_ix, name="Top Platform", team="ch19")
    add_ix.response.defer.assert_awaited_once_with(ephemeral=True)
    assert mock_add.await_args.kwargs["rotation"] == RotationRef.by_channel(555)
    assert mock_add.await_args.kwargs["name"] == "Top Platform"
    assert mock_add.await_args.kwargs["team"] == "ch19"
    add_kwargs = assert_allowed_mentions_none(add_ix.edit_original_response)
    assert "Added slot **Top Platform** to team **ch19**" in add_kwargs["embed"].description
    assert add_kwargs["embed"].color.value == 0x112233

    # /rotation slot rename
    renamed_slot = _make_slot(team_id=team.id, name="Top")
    rename_ix = make_interaction()
    rename_outcome = RenameRotationSlotOutcome(
        rotation=rotation,
        team=team,
        slot=renamed_slot,
        previous_name="Top Platform",
        changed=True,
    )
    with (
        patch("handlers.rotation.slots.rename_rotation_slot", new=AsyncMock(return_value=rename_outcome)) as mock_ren,
        patch("handlers.rotation.common.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_slash_rotation_slot_rename(
            interaction=rename_ix,
            slot=str(slot.id),
            name="Top",
            team=None,
        )
    assert mock_ren.await_args.kwargs["slot"] == str(slot.id)
    assert mock_ren.await_args.kwargs["new_name"] == "Top"
    assert mock_ren.await_args.kwargs["team"] is None
    rename_kwargs = assert_allowed_mentions_none(rename_ix.edit_original_response)
    assert "Renamed slot **Top Platform** to **Top**" in rename_kwargs["embed"].description

    # /rotation slot remove mounts SlotDeleteConfirmView
    rem_ix = make_interaction()
    del_ctx = SlotDeleteContext(rotation=rotation, team=team, slot=slot, priority_count=2)
    with (
        patch("handlers.rotation.slots.prepare_slot_delete", new=AsyncMock(return_value=del_ctx)) as mock_prep,
        patch("handlers.rotation.common.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_slash_rotation_slot_remove(interaction=rem_ix, slot="Top Platform", team="ch19")
    assert mock_prep.await_args.kwargs["slot"] == "Top Platform"
    assert mock_prep.await_args.kwargs["team"] == "ch19"
    rem_kwargs = assert_allowed_mentions_none(rem_ix.edit_original_response)
    del_view = rem_kwargs["view"]
    assert isinstance(del_view, SlotDeleteConfirmView)
    assert del_view.slot_id == slot.id
    assert del_view.team_id == team.id
    assert del_view.priority_count == 2
    assert del_view.is_ephemeral is True
    assert del_view.interaction is rem_ix
    assert del_view.author_id == rem_ix.user.id

    # /rotation slot priority mounts SlotPriorityEditorView
    prio_ix = make_interaction()
    editor_data = SlotPriorityEditorData(
        rotation=rotation,
        team=team,
        slot=slot,
        priority_user_ids=(222, 333),
        display_names={"222": "Alice", "333": "Bob"},
    )
    with (
        patch("handlers.rotation.slots.load_slot_priority_editor", new=AsyncMock(return_value=editor_data)) as mock_ed,
        patch("handlers.rotation.common.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_slash_rotation_slot_priority(interaction=prio_ix, slot="Top Platform", team="ch19")
    assert mock_ed.await_args.kwargs["rotation"] == RotationRef.by_channel(555)
    assert mock_ed.await_args.kwargs["slot"] == "Top Platform"
    assert mock_ed.await_args.kwargs["team"] == "ch19"
    prio_kwargs = assert_allowed_mentions_none(prio_ix.edit_original_response)
    prio_view = prio_kwargs["view"]
    assert isinstance(prio_view, SlotPriorityEditorView)
    assert prio_view.slot_id == slot.id
    assert prio_view.priority_user_ids == (222, 333)
    assert prio_view.display_names == {"222": "Alice", "333": "Bob"}
    assert prio_view.is_ephemeral is True
    assert prio_view.interaction is prio_ix
    assert prio_view.author_id == prio_ix.user.id


async def test_handle_slash_rotation_slot_error_routing(caplog: pytest.LogCaptureFixture):
    # DM interaction is rejected upfront without calling service.
    dm_ix = make_interaction(guild_id=None, raw_guild_id=None)
    with patch("handlers.rotation.slots.add_rotation_slot", new=AsyncMock()) as mock_add:
        await handle_slash_rotation_slot_add(interaction=dm_ix, name="Top")
    mock_add.assert_not_awaited()
    assert get_command_metric_outcome(target=dm_ix) is MetricOutcome.REJECTED
    assert dm_ix.response.send_message.await_args.args[0] == GUILD_ONLY_ERROR

    # Missing channel ID resolves to CHANNEL_NOT_BOUND and marks REJECTED.
    no_chan_ix = make_interaction(channel_id=None, raw_channel_id=None)
    await handle_slash_rotation_slot_priority(interaction=no_chan_ix, slot="Top")
    assert get_command_metric_outcome(target=no_chan_ix) is MetricOutcome.REJECTED
    assert "not bound to a rotation" in no_chan_ix.edit_original_response.await_args.kwargs["content"]

    # Domain errors across slot operations mark REJECTED and format user messages.
    multi_team_ix = make_interaction()
    with patch(
        "handlers.rotation.slots.add_rotation_slot",
        new=AsyncMock(
            side_effect=RotationError.team_required_multi_team(
                alias="hene",
                available_team_names=("ch19", "ch20"),
            )
        ),
    ):
        await handle_slash_rotation_slot_add(interaction=multi_team_ix, name="Top")
    assert get_command_metric_outcome(target=multi_team_ix) is MetricOutcome.REJECTED
    assert "ch19" in multi_team_ix.edit_original_response.await_args.kwargs["content"]

    ambig_ix = make_interaction()
    with patch(
        "handlers.rotation.slots.load_slot_priority_editor",
        new=AsyncMock(
            side_effect=RotationError.slot_ambiguous(
                slot_name="Top",
                matching_team_names=("ch19", "ch20"),
            )
        ),
    ):
        await handle_slash_rotation_slot_priority(interaction=ambig_ix, slot="Top")
    assert get_command_metric_outcome(target=ambig_ix) is MetricOutcome.REJECTED
    assert "multiple teams" in ambig_ix.edit_original_response.await_args.kwargs["content"].lower()

    last_slot_ix = make_interaction()
    with patch(
        "handlers.rotation.slots.prepare_slot_delete",
        new=AsyncMock(side_effect=RotationError.last_slot_running(slot_name="Top", team_name="ch19", alias="hene")),
    ):
        await handle_slash_rotation_slot_remove(interaction=last_slot_ix, slot="Top")
    assert get_command_metric_outcome(target=last_slot_ix) is MetricOutcome.REJECTED
    assert "last slot while the rotation is running" in last_slot_ix.edit_original_response.await_args.kwargs["content"]

    # AdminPermissionError marks REJECTED.
    perm_ix = make_interaction()
    with patch(
        "handlers.rotation.slots.rename_rotation_slot",
        new=AsyncMock(side_effect=AdminPermissionError()),
    ):
        await handle_slash_rotation_slot_rename(interaction=perm_ix, slot="Top", name="Bottom")
    assert get_command_metric_outcome(target=perm_ix) is MetricOutcome.REJECTED
    assert perm_ix.edit_original_response.await_args.kwargs["content"] == ADMIN_PERMISSION_ERROR

    # Unexpected runtime exception marks ERROR and sanitizes to GENERIC_ERROR.
    err_ix = make_interaction()
    with (
        caplog.at_level(logging.ERROR, logger="handlers.rotation.slots"),
        patch("handlers.rotation.slots.load_slot_priority_editor", new=AsyncMock(side_effect=RuntimeError("boom"))),
    ):
        await handle_slash_rotation_slot_priority(interaction=err_ix, slot="Top")
    assert get_command_metric_outcome(target=err_ix) is MetricOutcome.ERROR
    assert err_ix.edit_original_response.await_args.kwargs["content"] == GENERIC_ERROR

    # Database error marks DB_ERROR and sanitizes to GENERIC_ERROR.
    db_ix = make_interaction()
    with (
        caplog.at_level(logging.ERROR, logger="handlers.rotation.slots"),
        patch(
            "handlers.rotation.slots.prepare_slot_delete",
            new=AsyncMock(side_effect=OperationalError("SELECT 1", {}, RuntimeError("db down"))),
        ),
    ):
        await handle_slash_rotation_slot_remove(interaction=db_ix, slot="Top")
    assert get_command_metric_outcome(target=db_ix) is MetricOutcome.DB_ERROR
    assert db_ix.edit_original_response.await_args.kwargs["content"] == GENERIC_ERROR
