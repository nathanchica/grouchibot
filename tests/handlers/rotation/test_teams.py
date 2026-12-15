import logging
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy.exc import OperationalError

from data.metrics.constants import MetricOutcome
from handlers.common import get_command_metric_outcome
from handlers.rotation.teams import (
    handle_slash_rotation_team_add,
    handle_slash_rotation_team_remove,
    handle_slash_rotation_team_rename,
)
from services.errors import AdminPermissionError
from services.rotation.errors import RotationError
from services.rotation.types import (
    CreateRotationTeamOutcome,
    RenameRotationTeamOutcome,
    RotationRef,
    TeamDeleteContext,
)
from tests.factories import make_rotation_team
from tests.handlers.rotation.helpers import (
    assert_allowed_mentions_none,
    make_interaction,
    make_test_rotation,
)
from utils.constants import ADMIN_PERMISSION_ERROR, GENERIC_ERROR, GUILD_ONLY_ERROR
from views.rotation.delete_view import TeamDeleteConfirmView


async def test_handle_slash_rotation_team_add_rename_and_remove_happy_paths():
    rotation = make_test_rotation()
    team = make_rotation_team(rotation_id=rotation.id, name="ch19", sort_order=2)

    # /rotation team add
    add_ix = make_interaction()
    add_outcome = CreateRotationTeamOutcome(rotation=rotation, team=team)
    with (
        patch("handlers.rotation.teams.add_rotation_team", new=AsyncMock(return_value=add_outcome)) as mock_add,
        patch("handlers.rotation.common.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_slash_rotation_team_add(interaction=add_ix, name="ch19")
    add_ix.response.defer.assert_awaited_once_with(ephemeral=True)
    assert mock_add.await_args.kwargs["rotation"] == RotationRef.by_channel(555)
    assert mock_add.await_args.kwargs["name"] == "ch19"
    add_kwargs = assert_allowed_mentions_none(add_ix.edit_original_response)
    assert "Added team **ch19**" in add_kwargs["embed"].description
    assert add_kwargs["embed"].color.value == 0x112233

    # /rotation team rename (changed)
    renamed_team = make_rotation_team(id=team.id, rotation_id=rotation.id, name="CH19", sort_order=2)
    rename_ix = make_interaction()
    rename_outcome = RenameRotationTeamOutcome(
        rotation=rotation,
        team=renamed_team,
        previous_name="ch19",
        changed=True,
    )
    with (
        patch("handlers.rotation.teams.rename_rotation_team", new=AsyncMock(return_value=rename_outcome)) as mock_ren,
        patch("handlers.rotation.common.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_slash_rotation_team_rename(interaction=rename_ix, team="ch19", name="CH19")
    assert mock_ren.await_args.kwargs["team"] == "ch19"
    assert mock_ren.await_args.kwargs["new_name"] == "CH19"
    rename_kwargs = assert_allowed_mentions_none(rename_ix.edit_original_response)
    assert "Renamed team **ch19** to **CH19**" in rename_kwargs["embed"].description

    # /rotation team rename (no-op unchanged)
    noop_ix = make_interaction()
    noop_outcome = RenameRotationTeamOutcome(
        rotation=rotation,
        team=renamed_team,
        previous_name="CH19",
        changed=False,
    )
    with (
        patch("handlers.rotation.teams.rename_rotation_team", new=AsyncMock(return_value=noop_outcome)),
        patch("handlers.rotation.common.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_slash_rotation_team_rename(interaction=noop_ix, team="CH19", name="CH19")
    noop_kwargs = assert_allowed_mentions_none(noop_ix.edit_original_response)
    assert "already has that name" in noop_kwargs["embed"].description

    # /rotation team remove mounts TeamDeleteConfirmView
    rem_ix = make_interaction()
    del_ctx = TeamDeleteContext(rotation=rotation, team=team, slot_count=3)
    with (
        patch("handlers.rotation.teams.prepare_team_delete", new=AsyncMock(return_value=del_ctx)) as mock_prep,
        patch("handlers.rotation.common.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_slash_rotation_team_remove(interaction=rem_ix, team="ch19")
    assert mock_prep.await_args.kwargs["rotation"] == RotationRef.by_channel(555)
    assert mock_prep.await_args.kwargs["team"] == "ch19"
    rem_kwargs = assert_allowed_mentions_none(rem_ix.edit_original_response)
    view = rem_kwargs["view"]
    assert isinstance(view, TeamDeleteConfirmView)
    assert view.team_id == team.id
    assert view.slot_count == 3
    assert view.is_ephemeral is True
    assert view.interaction is rem_ix
    assert view.author_id == rem_ix.user.id


async def test_handle_slash_rotation_team_error_routing(caplog: pytest.LogCaptureFixture):
    # DM interaction is rejected upfront without calling service.
    dm_ix = make_interaction(guild_id=None, raw_guild_id=None)
    with patch("handlers.rotation.teams.add_rotation_team", new=AsyncMock()) as mock_add:
        await handle_slash_rotation_team_add(interaction=dm_ix, name="ch19")
    mock_add.assert_not_awaited()
    assert get_command_metric_outcome(target=dm_ix) is MetricOutcome.REJECTED
    assert dm_ix.response.send_message.await_args.args[0] == GUILD_ONLY_ERROR

    # Missing channel ID resolves to CHANNEL_NOT_BOUND and marks REJECTED.
    no_chan_ix = make_interaction(channel_id=None, raw_channel_id=None)
    await handle_slash_rotation_team_add(interaction=no_chan_ix, name="ch19")
    assert get_command_metric_outcome(target=no_chan_ix) is MetricOutcome.REJECTED
    assert "not bound to a rotation" in no_chan_ix.edit_original_response.await_args.kwargs["content"]

    # Domain RotationError marks REJECTED and renders formatted error copy.
    domain_ix = make_interaction()
    with patch(
        "handlers.rotation.teams.prepare_team_delete",
        new=AsyncMock(side_effect=RotationError.last_slotted_team_running(team_name="ch19", alias="hene")),
    ):
        await handle_slash_rotation_team_remove(interaction=domain_ix, team="ch19")
    assert get_command_metric_outcome(target=domain_ix) is MetricOutcome.REJECTED
    assert (
        "last team with slots while the rotation is running"
        in domain_ix.edit_original_response.await_args.kwargs["content"]
    )

    # AdminPermissionError marks REJECTED with ADMIN_PERMISSION_ERROR.
    perm_ix = make_interaction()
    with patch(
        "handlers.rotation.teams.rename_rotation_team",
        new=AsyncMock(side_effect=AdminPermissionError()),
    ):
        await handle_slash_rotation_team_rename(interaction=perm_ix, team="ch19", name="ch20")
    assert get_command_metric_outcome(target=perm_ix) is MetricOutcome.REJECTED
    assert perm_ix.edit_original_response.await_args.kwargs["content"] == ADMIN_PERMISSION_ERROR

    # Unexpected runtime exception marks ERROR and sanitizes to GENERIC_ERROR.
    err_ix = make_interaction()
    with (
        caplog.at_level(logging.ERROR, logger="handlers.rotation.teams"),
        patch("handlers.rotation.teams.add_rotation_team", new=AsyncMock(side_effect=RuntimeError("secret details"))),
    ):
        await handle_slash_rotation_team_add(interaction=err_ix, name="ch19")
    assert get_command_metric_outcome(target=err_ix) is MetricOutcome.ERROR
    assert err_ix.edit_original_response.await_args.kwargs["content"] == GENERIC_ERROR

    # Database error marks DB_ERROR and sanitizes to GENERIC_ERROR.
    db_ix = make_interaction()
    with (
        caplog.at_level(logging.ERROR, logger="handlers.rotation.teams"),
        patch(
            "handlers.rotation.teams.prepare_team_delete",
            new=AsyncMock(side_effect=OperationalError("SELECT 1", {}, RuntimeError("db down"))),
        ),
    ):
        await handle_slash_rotation_team_remove(interaction=db_ix, team="ch19")
    assert get_command_metric_outcome(target=db_ix) is MetricOutcome.DB_ERROR
    assert db_ix.edit_original_response.await_args.kwargs["content"] == GENERIC_ERROR
