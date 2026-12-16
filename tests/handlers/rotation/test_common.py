import asyncio
import logging
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from discord import app_commands

from data.metrics.constants import MetricOutcome
from data.party.constants import PartyAccess, PartyKind
from data.rotation.constants import (
    ROTATION_SLOT_NAME_MAX_LENGTH,
    ROTATION_TEAM_NAME_MAX_LENGTH,
    RotationStatus,
)
from data.rotation.types import CachedChannelBinding, RotationListEntry, RotationSlotAutocompleteEntry
from handlers.common import get_command_metric_outcome
from handlers.rotation.common import (
    handle_slash_rotation_alias_autocomplete,
    handle_slash_rotation_slot_autocomplete,
    handle_slash_rotation_team_autocomplete,
)
from services.rotation.types import SlotAutocompleteResult, TeamAutocompleteCandidate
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


async def test_team_autocomplete_formatting_fast_exit_and_timeout(caplog: pytest.LogCaptureFixture):
    # DM and channel-less interactions return [] without calling the service loader.
    dm_ix = make_interaction(guild_id=None, raw_guild_id=None)
    no_chan_ix = make_interaction(channel_id=None, raw_channel_id=None)
    with patch("handlers.rotation.common.load_team_autocomplete_candidates", new=AsyncMock()) as mock_load:
        assert await handle_slash_rotation_team_autocomplete(interaction=dm_ix, current="ch") == []
        assert await handle_slash_rotation_team_autocomplete(interaction=no_chan_ix, current="ch") == []
    mock_load.assert_not_awaited()

    # Formats choices in sort order, truncates >100-char synthetic names, caps at 25, and uses raw_channel_id fallback.
    entries = [
        TeamAutocompleteCandidate(team_id=uuid4(), name="T" * 120, sort_order=1),
        *[TeamAutocompleteCandidate(team_id=uuid4(), name=f"ch{idx + 1}", sort_order=idx + 2) for idx in range(30)],
    ]
    ix = make_interaction(channel_id=None, raw_channel_id=888)
    with patch(
        "handlers.rotation.common.load_team_autocomplete_candidates",
        new=AsyncMock(return_value=entries),
    ) as mock_load:
        choices = await handle_slash_rotation_team_autocomplete(interaction=ix, current="ch")

    assert len(choices) == 25
    assert len(choices[0].name) == 100
    assert choices[0].name.endswith("…")
    assert choices[0].value == "T" * 120
    assert choices[1] == app_commands.Choice(name="ch1", value="ch1")
    assert mock_load.await_args.kwargs["channel_id"] == 888
    assert mock_load.await_args.kwargs["user"] is ix.user
    assert mock_load.await_args.kwargs["scope"] == "leader_or_admin"
    assert mock_load.await_args.kwargs["query"] == "ch"

    # Unbound channel fast-exit returns [] with zero DB autocomplete query or admin checks.
    unbound_ix = make_interaction(channel_id=999)
    with (
        patch("services.rotation.teams.get_cached_channel_binding", new=AsyncMock(return_value=None)),
        patch("services.rotation.rotations.is_actor_server_admin", new=AsyncMock()) as mock_admin,
        patch("services.rotation.teams.search_rotation_teams_autocomplete", new=AsyncMock()) as mock_search,
    ):
        assert await handle_slash_rotation_team_autocomplete(interaction=unbound_ix, current="ch") == []
    mock_admin.assert_not_awaited()
    mock_search.assert_not_awaited()

    # Non-leader/non-admin in a bound rotation channel queries with leader_user_id and gets [] when unauthorized.
    bound_ix = make_interaction(channel_id=555, actor_id=333)
    bound_binding = CachedChannelBinding(
        server_id=111,
        channel_id=555,
        party_id=uuid4(),
        party_kind=PartyKind.ROTATION,
        alias="hene",
        rotation_status=RotationStatus.STOPPED,
    )
    with (
        patch("services.rotation.teams.get_cached_channel_binding", new=AsyncMock(return_value=bound_binding)),
        patch("services.rotation.rotations.is_actor_server_admin", new=AsyncMock(return_value=False)),
        patch(
            "services.rotation.teams.search_rotation_teams_autocomplete",
            new=AsyncMock(return_value=[]),
        ) as mock_search,
    ):
        assert await handle_slash_rotation_team_autocomplete(interaction=bound_ix, current="ch") == []
    assert mock_search.await_args.kwargs["leader_user_id"] == 333

    # Timeout marks DB_ERROR; unexpected error marks ERROR.
    timeout_ix = make_interaction()

    async def _slow(*args, **kwargs):
        await asyncio.sleep(5)

    with (
        caplog.at_level(logging.WARNING, logger="handlers.rotation.common"),
        patch("handlers.common.AUTOCOMPLETE_LOOKUP_TIMEOUT_SECONDS", 0.01),
        patch("handlers.rotation.common.load_team_autocomplete_candidates", new=_slow),
    ):
        assert await handle_slash_rotation_team_autocomplete(interaction=timeout_ix, current="ch") == []
    assert get_command_metric_outcome(target=timeout_ix) is MetricOutcome.DB_ERROR

    err_ix = make_interaction()
    with (
        caplog.at_level(logging.WARNING, logger="handlers.rotation.common"),
        patch(
            "handlers.rotation.common.load_team_autocomplete_candidates",
            new=AsyncMock(side_effect=RuntimeError("boom")),
        ),
    ):
        assert await handle_slash_rotation_team_autocomplete(interaction=err_ix, current="ch") == []
    assert get_command_metric_outcome(target=err_ix) is MetricOutcome.ERROR


async def test_slot_autocomplete_single_vs_multi_team_fast_exit_and_timeout(caplog: pytest.LogCaptureFixture):
    # DM and channel-less interactions return [] without calling the service loader.
    dm_ix = make_interaction(guild_id=None, raw_guild_id=None)
    no_chan_ix = make_interaction(channel_id=None, raw_channel_id=None)
    with patch("handlers.rotation.common.load_slot_autocomplete_candidates", new=AsyncMock()) as mock_load:
        assert await handle_slash_rotation_slot_autocomplete(interaction=dm_ix, current="top") == []
        assert await handle_slash_rotation_slot_autocomplete(interaction=no_chan_ix, current="top") == []
    mock_load.assert_not_awaited()

    # 1-team rotation emits bare slot_name choices capped at 25.
    single_team_id = uuid4()
    single_result = SlotAutocompleteResult(
        is_multi_team=False,
        entries=tuple(
            RotationSlotAutocompleteEntry(
                slot_id=uuid4(),
                team_id=single_team_id,
                team_name="Team 1",
                slot_name=f"Slot {idx}",
                team_sort_order=1,
                slot_sort_order=idx + 1,
            )
            for idx in range(30)
        ),
    )
    single_ix = make_interaction()
    with patch(
        "handlers.rotation.common.load_slot_autocomplete_candidates",
        new=AsyncMock(return_value=single_result),
    ) as mock_single:
        single_choices = await handle_slash_rotation_slot_autocomplete(interaction=single_ix, current="Slot")

    assert len(single_choices) == 25
    assert single_choices[0] == app_commands.Choice(name="Slot 0", value="Slot 0")
    assert mock_single.await_args.kwargs["user"] is single_ix.user
    assert mock_single.await_args.kwargs["scope"] == "leader_or_admin"
    assert mock_single.await_args.kwargs["query"] == "Slot"

    # Multi-team rotation emits `[team] slot` labels (<= 83 chars at max lengths) and UUID values.
    max_team = "T" * ROTATION_TEAM_NAME_MAX_LENGTH
    max_slot = "S" * ROTATION_SLOT_NAME_MAX_LENGTH
    first_slot_id = uuid4()
    multi_result = SlotAutocompleteResult(
        is_multi_team=True,
        entries=(
            RotationSlotAutocompleteEntry(
                slot_id=first_slot_id,
                team_id=uuid4(),
                team_name=max_team,
                slot_name=max_slot,
                team_sort_order=1,
                slot_sort_order=1,
            ),
            RotationSlotAutocompleteEntry(
                slot_id=uuid4(),
                team_id=uuid4(),
                team_name="Team:Alpha",
                slot_name="Top:Left",
                team_sort_order=2,
                slot_sort_order=1,
            ),
            *[
                RotationSlotAutocompleteEntry(
                    slot_id=uuid4(),
                    team_id=uuid4(),
                    team_name="ch20",
                    slot_name=f"Platform {idx}",
                    team_sort_order=3,
                    slot_sort_order=idx + 1,
                )
                for idx in range(28)
            ],
        ),
    )
    multi_ix = make_interaction()
    with patch(
        "handlers.rotation.common.load_slot_autocomplete_candidates",
        new=AsyncMock(return_value=multi_result),
    ):
        multi_choices = await handle_slash_rotation_slot_autocomplete(interaction=multi_ix, current="S")

    assert len(multi_choices) == 25
    assert multi_choices[0].name == f"[{max_team}] {max_slot}"
    assert len(multi_choices[0].name) == 83
    assert multi_choices[0].value == str(first_slot_id)
    assert len(multi_choices[0].value) == 36
    assert multi_choices[1].name == "[Team:Alpha] Top:Left"

    # Unbound channel fast-exit returns [] with zero DB autocomplete query or admin checks.
    unbound_ix = make_interaction(channel_id=999)
    with (
        patch("services.rotation.slots.get_cached_channel_binding", new=AsyncMock(return_value=None)),
        patch("services.rotation.rotations.is_actor_server_admin", new=AsyncMock()) as mock_admin,
        patch("services.rotation.slots.search_rotation_slots_autocomplete", new=AsyncMock()) as mock_search,
    ):
        assert await handle_slash_rotation_slot_autocomplete(interaction=unbound_ix, current="top") == []
    mock_admin.assert_not_awaited()
    mock_search.assert_not_awaited()

    # Non-leader/non-admin in a bound rotation channel queries with leader_user_id and gets [] when unauthorized.
    bound_ix = make_interaction(channel_id=555, actor_id=333)
    bound_binding = CachedChannelBinding(
        server_id=111,
        channel_id=555,
        party_id=uuid4(),
        party_kind=PartyKind.ROTATION,
        alias="hene",
        rotation_status=RotationStatus.STOPPED,
    )
    with (
        patch("services.rotation.slots.get_cached_channel_binding", new=AsyncMock(return_value=bound_binding)),
        patch("services.rotation.rotations.is_actor_server_admin", new=AsyncMock(return_value=False)),
        patch(
            "services.rotation.slots.search_rotation_slots_autocomplete",
            new=AsyncMock(return_value=(0, [])),
        ) as mock_search,
    ):
        assert await handle_slash_rotation_slot_autocomplete(interaction=bound_ix, current="top") == []
    assert mock_search.await_args.kwargs["leader_user_id"] == 333

    # Timeout marks DB_ERROR; unexpected error marks ERROR.
    timeout_ix = make_interaction()

    async def _slow(*args, **kwargs):
        await asyncio.sleep(5)

    with (
        caplog.at_level(logging.WARNING, logger="handlers.rotation.common"),
        patch("handlers.common.AUTOCOMPLETE_LOOKUP_TIMEOUT_SECONDS", 0.01),
        patch("handlers.rotation.common.load_slot_autocomplete_candidates", new=_slow),
    ):
        assert await handle_slash_rotation_slot_autocomplete(interaction=timeout_ix, current="top") == []
    assert get_command_metric_outcome(target=timeout_ix) is MetricOutcome.DB_ERROR

    err_ix = make_interaction()
    with (
        caplog.at_level(logging.WARNING, logger="handlers.rotation.common"),
        patch(
            "handlers.rotation.common.load_slot_autocomplete_candidates",
            new=AsyncMock(side_effect=RuntimeError("boom")),
        ),
    ):
        assert await handle_slash_rotation_slot_autocomplete(interaction=err_ix, current="top") == []
    assert get_command_metric_outcome(target=err_ix) is MetricOutcome.ERROR
