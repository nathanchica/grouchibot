"""Unit tests for `handlers.rotation_v2.common` and autocomplete handlers."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import discord

from data.rotation_v2.cache import RotationChannelCache
from data.rotation_v2.constants import RotationAccess, RotationStatus
from data.rotation_v2.types import (
    RotationListEntry,
    RotationSlotAutocompleteEntry,
    RotationTeamAutocompleteEntry,
)
from handlers.rotation_v2 import common as common_mod
from handlers.rotation_v2.common import (
    execute_bound_rotation_command,
    format_handled_rotation_error,
    handle_slash_rotation_alias_autocomplete,
    handle_slash_rotation_slot_autocomplete,
    handle_slash_rotation_team_autocomplete,
    publish_public_rotation_view,
    resolve_channel_cache,
    resolve_channel_rotation_ref,
    resolve_optional_alias_rotation_ref,
    send_deferred_ephemeral_embed,
)
from handlers.rotation_v2.validation import RotationDiscordValidationError
from services.errors import AdminPermissionError
from services.rotation_v2.common import RotationActor
from services.rotation_v2.errors import RotationV2ServiceError
from tests.handlers.rotation_v2.helpers import make_binding, make_interaction, make_rotation
from utils.constants import ADMIN_PERMISSION_ERROR
from utils.interactions import DeferredNoticeMode
from views.rotation_v2.shift_views import StaticShiftCardView


def test_ref_resolution_and_error_formatting() -> None:
    interaction = make_interaction(channel_id=200)
    assert resolve_channel_rotation_ref(interaction=interaction, action="view").channel_id == 200
    assert resolve_optional_alias_rotation_ref(interaction=interaction, alias="main", action="view").alias == "main"
    assert resolve_optional_alias_rotation_ref(interaction=interaction, alias=None, action="view").channel_id == 200

    assert format_handled_rotation_error(error=AdminPermissionError()) == ADMIN_PERMISSION_ERROR
    assert format_handled_rotation_error(error=RotationDiscordValidationError("Bad channel.")) == "Bad channel."
    service_err = RotationV2ServiceError.channel_not_bound(channel_id=200, action="view")
    assert format_handled_rotation_error(error=service_err) is not None
    assert format_handled_rotation_error(error=RuntimeError("boom")) is None


async def test_autocomplete_handlers_format_alias_team_and_multi_team_slots() -> None:
    interaction = make_interaction(channel_id=200)
    interaction.namespace = SimpleNamespace(team=None)
    alias_entries = (
        RotationListEntry(
            rotation_id=uuid4(),
            server_id=100,
            channel_id=200,
            name="Public Rot",
            alias="pub",
            access=RotationAccess.PUBLIC,
            status=RotationStatus.RUNNING,
            team_count=1,
            slot_count=1,
            member_count=2,
            leader_ids=(1,),
        ),
        RotationListEntry(
            rotation_id=uuid4(),
            server_id=100,
            channel_id=201,
            name="Secret Rot",
            alias="priv",
            access=RotationAccess.PRIVATE,
            status=RotationStatus.STOPPED,
            team_count=1,
            slot_count=0,
            member_count=0,
            leader_ids=(1,),
        ),
    )
    team_entries = (RotationTeamAutocompleteEntry(team_id=uuid4(), name="ch19", sort_order=1),)
    t1, t2 = uuid4(), uuid4()
    slot_entries_multi = (
        RotationSlotAutocompleteEntry(
            slot_id=uuid4(),
            team_id=t1,
            team_name="ch19",
            slot_name="Top",
            team_sort_order=1,
            slot_sort_order=1,
        ),
        RotationSlotAutocompleteEntry(
            slot_id=uuid4(),
            team_id=t2,
            team_name="ch20",
            slot_name="Top",
            team_sort_order=2,
            slot_sort_order=1,
        ),
    )
    slot_entries_single = (slot_entries_multi[0],)

    with (
        patch.object(common_mod, "resolve_rotation_actor", new=AsyncMock(return_value=RotationActor(user_id=10))),
        patch.object(common_mod, "search_rotations_autocomplete", new=AsyncMock(return_value=alias_entries)),
        patch.object(common_mod, "search_teams_autocomplete", new=AsyncMock(return_value=team_entries)),
        patch.object(common_mod, "search_slots_autocomplete", new=AsyncMock(return_value=slot_entries_multi)),
    ):
        alias_choices = await handle_slash_rotation_alias_autocomplete(interaction=interaction, current="")
        assert [c.value for c in alias_choices] == ["pub", "priv"]
        assert "🔒" in alias_choices[1].name

        team_choices = await handle_slash_rotation_team_autocomplete(interaction=interaction, current="ch")
        assert [(c.name, c.value) for c in team_choices] == [("ch19", "ch19")]

        slot_choices_multi = await handle_slash_rotation_slot_autocomplete(interaction=interaction, current="top")
        assert [(c.name, c.value) for c in slot_choices_multi] == [
            ("[ch19] Top", str(slot_entries_multi[0].slot_id)),
            ("[ch20] Top", str(slot_entries_multi[1].slot_id)),
        ]

    single_cache = RotationChannelCache()
    single_cache.put_server_bindings(server_id=100, bindings=(make_binding(rotation=make_rotation()),))
    with (
        patch.object(common_mod, "resolve_rotation_actor", new=AsyncMock(return_value=RotationActor(user_id=10))),
        patch.object(common_mod, "search_slots_autocomplete", new=AsyncMock(return_value=slot_entries_single)),
        patch.object(common_mod, "resolve_has_multiple_teams", new=AsyncMock(return_value=False)),
    ):
        slot_choices_single = await handle_slash_rotation_slot_autocomplete(
            interaction=interaction,
            current="top",
            channel_cache=single_cache,
        )
        assert [(c.name, c.value) for c in slot_choices_single] == [("Top", "Top")]


async def test_slot_autocomplete_multi_team_single_page_and_namespace_team() -> None:
    rot = make_rotation()
    cache = RotationChannelCache()
    cache.put_server_bindings(server_id=100, bindings=(make_binding(rotation=rot),))
    t1 = uuid4()
    only_team_one = (
        RotationSlotAutocompleteEntry(
            slot_id=uuid4(),
            team_id=t1,
            team_name="ch19",
            slot_name="Top",
            team_sort_order=1,
            slot_sort_order=1,
        ),
    )

    interaction = make_interaction(channel_id=rot.channel_id)
    interaction.namespace = SimpleNamespace(team=None)
    with (
        patch.object(common_mod, "resolve_rotation_actor", new=AsyncMock(return_value=RotationActor(user_id=10))),
        patch.object(common_mod, "search_slots_autocomplete", new=AsyncMock(return_value=only_team_one)),
        patch.object(common_mod, "resolve_has_multiple_teams", new=AsyncMock(return_value=True)) as count_mock,
    ):
        choices = await handle_slash_rotation_slot_autocomplete(
            interaction=interaction,
            current="top",
            channel_cache=cache,
        )
    count_mock.assert_awaited_once()
    assert [(c.name, c.value) for c in choices] == [("[ch19] Top", str(only_team_one[0].slot_id))]

    # Namespace `team` filter is forwarded to search_slots_autocomplete and keeps single-team output concise.
    interaction.namespace = SimpleNamespace(team="ch19")
    search_mock = AsyncMock(return_value=only_team_one)
    with (
        patch.object(common_mod, "resolve_rotation_actor", new=AsyncMock(return_value=RotationActor(user_id=10))),
        patch.object(common_mod, "search_slots_autocomplete", new=search_mock),
        patch.object(common_mod, "resolve_has_multiple_teams", new=AsyncMock(return_value=True)) as skipped_count,
    ):
        scoped_choices = await handle_slash_rotation_slot_autocomplete(
            interaction=interaction,
            current="top",
            channel_cache=cache,
        )
    assert search_mock.await_args is not None
    assert search_mock.await_args.kwargs["team"] == "ch19"
    skipped_count.assert_not_awaited()
    assert [(c.name, c.value) for c in scoped_choices] == [("Top", "Top")]


async def test_execute_bound_command_preserves_default_ephemeral_when_deferred_mode_none() -> None:
    interaction = make_interaction(channel_id=200)
    interaction.response.is_done.return_value = True
    log = SimpleNamespace(exception=lambda *a, **k: None)

    with (
        patch.object(common_mod, "ensure_interaction_deferred", new=AsyncMock(return_value=DeferredNoticeMode.NONE)),
        patch.object(common_mod, "resolve_rotation_actor", new=AsyncMock(return_value=RotationActor(user_id=10))),
        patch.object(common_mod, "resolve_rotation_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        result = await execute_bound_rotation_command(
            interaction=interaction,
            action="start",
            command_label="/rotation start",
            log=log,  # type: ignore[arg-type]
            default_ephemeral=False,
            operation=AsyncMock(return_value="ok"),
        )
    assert result is not None
    _guild_id, _actor, outcome, _color, is_ephemeral = result
    assert outcome == "ok"
    assert is_ephemeral is False


def test_resolve_channel_cache_prefers_explicit_runtime_over_global() -> None:
    global_cache = RotationChannelCache()
    runtime_cache = RotationChannelCache()
    explicit_cache = RotationChannelCache()
    runtime = SimpleNamespace(channel_cache=runtime_cache)

    with patch.object(common_mod, "get_rotation_channel_cache", return_value=global_cache):
        assert resolve_channel_cache(runtime=runtime) is runtime_cache  # type: ignore[arg-type]
        assert resolve_channel_cache(channel_cache=explicit_cache, runtime=runtime) is explicit_cache  # type: ignore[arg-type]
        with patch.object(common_mod, "get_rotation_v2_runtime", return_value=None):
            assert resolve_channel_cache() is global_cache


async def test_public_and_deferred_ephemeral_helpers() -> None:
    interaction = make_interaction(channel_id=200)
    interaction.response.is_done.return_value = True
    logger = SimpleNamespace(warning=lambda *a, **k: None)

    await send_deferred_ephemeral_embed(
        interaction=interaction,
        description="Private note",
        embed_color=0x112233,
        is_ephemeral=False,
        log=logger,  # type: ignore[arg-type]
    )
    interaction.delete_original_response.assert_awaited_once()
    interaction.followup.send.assert_awaited_once()

    view = StaticShiftCardView(card_text="Hello")
    await publish_public_rotation_view(
        interaction=interaction,
        view=view,
        is_ephemeral=True,
        ephemeral_confirmation="Posted.",
        log=logger,  # type: ignore[arg-type]
    )
    interaction.channel.send.assert_awaited_once()
    interaction.edit_original_response.assert_awaited_once()


async def test_deferred_ephemeral_aborts_on_placeholder_delete_failure_and_publish_isolates_edit() -> None:
    interaction = make_interaction(channel_id=200)
    interaction.response.is_done.return_value = True
    interaction.delete_original_response.side_effect = discord.HTTPException(
        SimpleNamespace(status=500, reason="err"),  # type: ignore[arg-type]
        {"code": 0, "message": "err"},
    )
    logger = SimpleNamespace(warning=lambda *a, **k: None, debug=lambda *a, **k: None)

    await send_deferred_ephemeral_embed(
        interaction=interaction,
        description="Private note",
        embed_color=0x112233,
        is_ephemeral=False,
        log=logger,  # type: ignore[arg-type]
    )
    interaction.followup.send.assert_not_awaited()

    # If channel.send succeeds and edit_original_response fails, do not post a duplicate followup card.
    pub_ix = make_interaction(channel_id=200)
    pub_ix.response.is_done.return_value = True
    pub_ix.channel.send = AsyncMock(return_value=MagicMock(id=321))
    pub_ix.edit_original_response.side_effect = discord.HTTPException(
        SimpleNamespace(status=500, reason="err"),  # type: ignore[arg-type]
        {"code": 0, "message": "err"},
    )
    await publish_public_rotation_view(
        interaction=pub_ix,
        view=StaticShiftCardView(card_text="Hello"),
        is_ephemeral=True,
        ephemeral_confirmation="Posted.",
        log=logger,  # type: ignore[arg-type]
    )
    pub_ix.channel.send.assert_awaited_once()
    pub_ix.followup.send.assert_not_awaited()

    # If channel.send raises HTTPException, fall back to edit_original_response without mentions.
    fallback_ix = make_interaction(channel_id=200)
    fallback_ix.response.is_done.return_value = True
    fallback_ix.channel.send = AsyncMock(
        side_effect=discord.HTTPException(
            SimpleNamespace(status=403, reason="forbidden"),  # type: ignore[arg-type]
            {"code": 50013, "message": "missing perms"},
        )
    )
    await publish_public_rotation_view(
        interaction=fallback_ix,
        view=StaticShiftCardView(card_text="Fallback"),
        is_ephemeral=True,
        ephemeral_confirmation="Posted.",
        log=logger,  # type: ignore[arg-type]
    )
    fallback_ix.edit_original_response.assert_awaited_once()
    fallback_ix.followup.send.assert_not_awaited()
