import asyncio
import logging
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from discord import app_commands

from data.metrics.constants import MetricOutcome
from data.party.constants import PartyAccess
from data.rotation.constants import RotationStatus
from data.rotation.types import RotationListEntry
from handlers.common import get_command_metric_outcome
from handlers.rotation.common import handle_slash_rotation_alias_autocomplete
from tests.handlers.rotation.helpers import make_interaction


async def test_autocomplete_returns_formatted_choices_and_handles_errors(caplog: pytest.LogCaptureFixture):
    # DM interaction returns [].
    dm_ix = make_interaction(guild_id=None, raw_guild_id=None)
    assert await handle_slash_rotation_alias_autocomplete(interaction=dm_ix, current="h", scope="all") == []

    # Formats private lock, truncates long names at 100 chars, and caps at 25 choices.
    entries = [
        RotationListEntry(
            rotation_id=uuid4(),
            server_id=111,
            name="Private " + ("X" * 120),
            alias="hene",
            access=PartyAccess.PRIVATE,
            channel_id=555,
            status=RotationStatus.RUNNING,
            team_count=1,
            slot_count=1,
            member_count=4,
            leader_ids=(222,),
        )
    ] + [
        RotationListEntry(
            rotation_id=uuid4(),
            server_id=111,
            name=f"Rotation {idx}",
            alias=f"r{idx}",
            access=PartyAccess.PUBLIC,
            channel_id=556 + idx,
            status=RotationStatus.STOPPED,
            team_count=1,
            slot_count=0,
            member_count=0,
            leader_ids=(),
        )
        for idx in range(30)
    ]
    ix = make_interaction(guild_id=None, raw_guild_id=111)
    with patch(
        "handlers.rotation.common.load_rotation_autocomplete_candidates",
        new=AsyncMock(return_value=entries),
    ) as mock_load:
        choices = await handle_slash_rotation_alias_autocomplete(
            interaction=ix,
            current="he",
            scope="admin",
        )

    assert len(choices) == 25
    assert choices[0].value == "hene"
    assert choices[0].name.startswith("hene 🔒 - Private ")
    assert len(choices[0].name) == 100
    assert choices[0].name.endswith("…")
    assert choices[1] == app_commands.Choice(name="r0 - Rotation 0", value="r0")
    assert mock_load.await_args.kwargs["scope"] == "admin"
    assert mock_load.await_args.kwargs["prefix"] == "he"

    # Timeout logs warning without traceback and marks DB_ERROR.
    timeout_ix = make_interaction()

    async def _slow(*args, **kwargs):
        await asyncio.sleep(5)

    with (
        caplog.at_level(logging.WARNING, logger="handlers.rotation.common"),
        patch("handlers.common.AUTOCOMPLETE_LOOKUP_TIMEOUT_SECONDS", 0.01),
        patch("handlers.rotation.common.load_rotation_autocomplete_candidates", new=_slow),
    ):
        timed_out = await handle_slash_rotation_alias_autocomplete(
            interaction=timeout_ix,
            current="he",
            scope="all",
        )
    assert timed_out == []
    assert get_command_metric_outcome(target=timeout_ix) is MetricOutcome.DB_ERROR

    # Unexpected error marks ERROR and returns [].
    err_ix = make_interaction()
    with (
        caplog.at_level(logging.WARNING, logger="handlers.rotation.common"),
        patch(
            "handlers.rotation.common.load_rotation_autocomplete_candidates",
            new=AsyncMock(side_effect=RuntimeError("boom")),
        ),
    ):
        errored = await handle_slash_rotation_alias_autocomplete(
            interaction=err_ix,
            current="he",
            scope="all",
        )
    assert errored == []
    assert get_command_metric_outcome(target=err_ix) is MetricOutcome.ERROR
