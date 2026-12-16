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
    execute_bound_rotation_command,
    handle_slash_rotation_alias_autocomplete,
    handle_slash_rotation_slot_autocomplete,
    handle_slash_rotation_team_autocomplete,
    is_positive_snowflake,
)
from services.errors import AdminPermissionError, DatabaseUnavailableError
from services.rotation.errors import RotationError
from services.rotation.types import RotationRef, SlotAutocompleteResult, TeamAutocompleteCandidate
from tests.handlers.rotation.helpers import make_bot, make_interaction
from utils.constants import ADMIN_PERMISSION_ERROR, GENERIC_ERROR, GUILD_ONLY_ERROR
from utils.interactions import DeferredNoticeMode, set_interaction_deferred_mode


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


def test_is_positive_snowflake():
    assert is_positive_snowflake(1) is True
    assert is_positive_snowflake(123456789012345678) is True
    assert is_positive_snowflake(0) is False
    assert is_positive_snowflake(-5) is False
    assert is_positive_snowflake(True) is False
    assert is_positive_snowflake(False) is False
    assert is_positive_snowflake(None) is False
    assert is_positive_snowflake("123") is False


async def test_execute_bound_rotation_command_deferral_and_error_routing():
    log = logging.getLogger("tests.handlers.rotation.test_common")
    bot = make_bot()

    # DM rejected before deferring.
    dm_ix = make_interaction(guild_id=None)
    assert (
        await execute_bound_rotation_command(
            interaction=dm_ix,
            action="start",
            command_label="/rotation start",
            log=log,
            operation=AsyncMock(),
            bot=bot,
            default_ephemeral=False,
        )
        is None
    )
    dm_ix.response.send_message.assert_awaited_once_with(GUILD_ONLY_ERROR, ephemeral=True)

    # Public deferral forwards bot and returns is_ephemeral=False.
    pub_ix = make_interaction()
    with patch("handlers.rotation.common.get_embed_color", new=AsyncMock(return_value=0xABCDEF)):
        res = await execute_bound_rotation_command(
            interaction=pub_ix,
            action="start",
            command_label="/rotation start",
            log=log,
            operation=AsyncMock(return_value="ok"),
            bot=bot,
            default_ephemeral=False,
        )
    assert res is not None
    ctx, result, embed_color, is_ephemeral = res
    assert ctx.bot is bot
    assert result == "ok"
    assert embed_color == 0xABCDEF
    assert is_ephemeral is False
    pub_ix.response.defer.assert_awaited_once_with(ephemeral=False)

    # Externally deferred interaction without stored mode falls back to default_ephemeral.
    ext_ix = make_interaction(response_done=True)
    with patch("handlers.rotation.common.get_embed_color", new=AsyncMock(return_value=0x123456)):
        ext_res = await execute_bound_rotation_command(
            interaction=ext_ix,
            action="stop",
            command_label="/rotation stop",
            log=log,
            operation=AsyncMock(return_value=RotationRef.by_channel(555)),
            default_ephemeral=False,
        )
    assert ext_res is not None
    assert ext_res[3] is False

    # Error routing respects public vs ephemeral deferral mode.
    for exc, expected_outcome, expected_msg in (
        (AdminPermissionError(), MetricOutcome.REJECTED, ADMIN_PERMISSION_ERROR),
        (RotationError.already_running(alias="hene"), MetricOutcome.REJECTED, "already running"),
        (DatabaseUnavailableError("down"), MetricOutcome.DB_ERROR, GENERIC_ERROR),
        (RuntimeError("boom"), MetricOutcome.ERROR, GENERIC_ERROR),
    ):
        err_ix = make_interaction(response_done=True)
        set_interaction_deferred_mode(interaction=err_ix, mode=DeferredNoticeMode.PUBLIC_THINKING)
        assert (
            await execute_bound_rotation_command(
                interaction=err_ix,
                action="start",
                command_label="/rotation start",
                log=log,
                operation=AsyncMock(side_effect=exc),
                default_ephemeral=False,
            )
            is None
        )
        assert get_command_metric_outcome(target=err_ix) is expected_outcome
        err_ix.delete_original_response.assert_awaited_once()
        assert expected_msg.lower() in err_ix.followup.send.await_args.args[0].lower()
