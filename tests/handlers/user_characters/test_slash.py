import asyncio
import logging
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from discord import app_commands

from data.common.errors import DatabaseUnavailableError
from data.metrics.constants import MetricOutcome
from data.user_characters.models import UserCharacter
from domain.classicrank.constants import CLASSICRANK_SITE_URL
from domain.classicrank.errors import ClassicRankError
from domain.classicrank.models import (
    ClassicRankBatchLookupResult,
    ClassicRankCharacter,
    ClassicRankLookupResult,
    ClassicRankLookupSource,
)
from domain.errors import AdminPermissionError
from domain.server_config.constants import EmbedColor
from domain.user_characters.errors import UserCharactersError
from domain.user_characters.models import (
    FoundCharacterRegistration,
    MissingCharacterRegistration,
    UnregisteredServerMemberEntry,
    UnregisteredServerMembersSnapshot,
)
from handlers.common import get_command_metric_outcome
from handlers.user_characters.slash import (
    handle_slash_characters_add,
    handle_slash_characters_list,
    handle_slash_characters_noreg,
    handle_slash_characters_remove,
    handle_slash_characters_remove_autocomplete,
    handle_slash_characters_view,
    handle_slash_characters_view_autocomplete,
    handle_slash_characters_who,
)
from services.context import GuildContext
from services.user_characters.types import (
    CharacterOwnerLookupResult,
    RemoveUserCharacterResult,
    ServerCharacterEntry,
    ServerCharactersSnapshot,
    UserCharactersSnapshot,
)
from tests.handlers.helpers import assert_allowed_mentions_none
from utils.constants import ADMIN_PERMISSION_ERROR, GENERIC_ERROR, GUILD_ONLY_ERROR
from utils.interactions import DeferredNoticeMode, set_interaction_deferred_mode
from views.roster import CharacterRosterView
from views.user_characters.character_view import CharacterView
from views.user_characters.confirm_view import CharacterRegisterConfirmView
from views.user_characters.formatting import (
    format_character_removed_message,
    format_classicrank_error_message,
    format_user_characters_error_message,
)
from views.user_characters.list_view import ServerCharactersListView
from views.user_characters.noreg_view import UnregisteredMembersListView


def _make_interaction(
    *,
    guild_id: int | None = 111,
    raw_guild_id: int | None = None,
    actor_id: int = 222,
    response_done: bool = False,
) -> MagicMock:
    interaction = MagicMock(spec=discord.Interaction)
    if guild_id is None:
        interaction.guild = None
        interaction.guild_id = raw_guild_id
    else:
        guild = MagicMock(spec=discord.Guild)
        guild.id = guild_id
        interaction.guild = guild
        interaction.guild_id = guild_id

    user = MagicMock(spec=discord.Member)
    user.id = actor_id
    user.display_name = "Alice"
    user.display_avatar = MagicMock()
    user.display_avatar.url = "https://cdn.discordapp.com/avatars/222/abc.png"
    interaction.user = user
    interaction.client = MagicMock(spec=discord.Client)

    interaction.response = MagicMock()
    interaction.response.is_done = MagicMock(return_value=response_done)
    interaction.response.defer = AsyncMock()
    interaction.response.send_message = AsyncMock()
    interaction.edit_original_response = AsyncMock()
    interaction.followup = MagicMock()
    interaction.followup.send = AsyncMock()
    return interaction


async def test_handle_slash_characters_remove_autocomplete_cases():
    dm_interaction = _make_interaction(guild_id=None, raw_guild_id=None)
    assert await handle_slash_characters_remove_autocomplete(interaction=dm_interaction, current="he") == []

    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    hero = UserCharacter(id=1, user_id=222, name="Hero", normalized_name="hero", created_at=t0)
    guild_only_id_interaction = _make_interaction(guild_id=None, raw_guild_id=111)
    with patch(
        "handlers.user_characters.slash.search_user_character_candidates",
        new=AsyncMock(return_value=[hero]),
    ) as mock_search:
        choices = await handle_slash_characters_remove_autocomplete(
            interaction=guild_only_id_interaction,
            current="he",
        )

    assert mock_search.await_args is not None
    assert mock_search.await_args.kwargs["user"] is guild_only_id_interaction.user
    assert mock_search.await_args.kwargs["actor"] is guild_only_id_interaction.user
    assert isinstance(mock_search.await_args.kwargs["ctx"], GuildContext)
    assert mock_search.await_args.kwargs["ctx"].guild_id == 111
    assert mock_search.await_args.kwargs["query"] == "he"
    assert mock_search.await_args.kwargs["use_cache"] is True
    assert len(choices) == 1
    assert isinstance(choices[0], app_commands.Choice)
    assert choices[0].name == "Hero"
    assert choices[0].value == "Hero"

    error_interaction = _make_interaction(guild_id=111)
    with patch(
        "handlers.user_characters.slash.search_user_character_candidates",
        new=AsyncMock(side_effect=DatabaseUnavailableError("db down")),
    ):
        err_choices = await handle_slash_characters_remove_autocomplete(
            interaction=error_interaction,
            current="he",
        )
    assert err_choices == []
    assert get_command_metric_outcome(target=error_interaction) is MetricOutcome.DB_ERROR


async def test_handle_slash_characters_add_cases():
    dm_interaction = _make_interaction(guild_id=None)
    await handle_slash_characters_add(interaction=dm_interaction, character_name="Hero")
    dm_interaction.response.send_message.assert_awaited_once_with(GUILD_ONLY_ERROR, ephemeral=True)
    assert get_command_metric_outcome(target=dm_interaction) is MetricOutcome.REJECTED

    # Pre-defer validation rejects ephemerally without calling defer
    bad_interaction = _make_interaction(guild_id=111)
    await handle_slash_characters_add(interaction=bad_interaction, character_name="   ")
    bad_interaction.response.defer.assert_not_awaited()
    bad_interaction.response.send_message.assert_awaited_once()
    assert bad_interaction.response.send_message.await_args.kwargs["ephemeral"] is True
    assert_allowed_mentions_none(bad_interaction.response.send_message)
    assert get_command_metric_outcome(target=bad_interaction) is MetricOutcome.REJECTED

    # When already deferred ephemerally (e.g. by GrouchiCommandTree), validation edits original response
    from utils.interactions import DeferredNoticeMode, set_interaction_deferred_mode

    deferred_bad = _make_interaction(guild_id=111, response_done=True)
    set_interaction_deferred_mode(interaction=deferred_bad, mode=DeferredNoticeMode.EPHEMERAL_THINKING)
    await handle_slash_characters_add(interaction=deferred_bad, character_name="   ")
    deferred_bad.response.defer.assert_not_awaited()
    deferred_bad.response.send_message.assert_not_awaited()
    bad_kwargs = assert_allowed_mentions_none(deferred_bad.edit_original_response)
    assert "content" in bad_kwargs
    assert get_command_metric_outcome(target=deferred_bad) is MetricOutcome.REJECTED

    # FOUND ClassicRank profile edits original ephemeral response with CharacterRegisterConfirmView
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    prepared_found = FoundCharacterRegistration(
        character_name="Asianeu",
        lookup_result=ClassicRankLookupResult(
            character=ClassicRankCharacter(
                world="windia",
                name="Asianeu",
                display_name="Asianeu",
                level=94,
                job="Hunter",
                fame=220,
                photo_url="https://classicrank.com/api/avatar/windia/Asianeu",
                profile_url="https://classicrank.com/user/windia/Asianeu",
            ),
            fetched_at=t0,
            source=ClassicRankLookupSource.API,
        ),
    )
    ok_interaction = _make_interaction(guild_id=111, actor_id=222)
    with (
        patch(
            "handlers.user_characters.slash.prepare_add_user_character",
            new=AsyncMock(return_value=prepared_found),
        ) as mock_prepare,
        patch(
            "handlers.user_characters.slash.get_embed_color",
            new=AsyncMock(return_value=EmbedColor.BLURPLE.hex_value),
        ) as mock_color,
    ):
        await handle_slash_characters_add(interaction=ok_interaction, character_name="  asianeu ")

    ok_interaction.response.defer.assert_awaited_once_with(ephemeral=True)
    mock_prepare.assert_awaited_once()
    assert mock_prepare.await_args is not None
    assert mock_prepare.await_args.kwargs["user"] is ok_interaction.user
    assert mock_prepare.await_args.kwargs["raw_name"] == "asianeu"
    assert isinstance(mock_prepare.await_args.kwargs["ctx"], GuildContext)
    assert mock_prepare.await_args.kwargs["ctx"].guild_id == 111
    mock_color.assert_awaited_once_with(guild_id=111)
    ok_interaction.followup.send.assert_not_awaited()
    kwargs = assert_allowed_mentions_none(ok_interaction.edit_original_response)
    assert ok_interaction.edit_original_response.await_args.args == ()
    found_view = kwargs["view"]
    assert isinstance(found_view, CharacterRegisterConfirmView)
    assert found_view.prepared is prepared_found
    assert found_view.author_id == 222
    assert found_view.embed_color == EmbedColor.BLURPLE.hex_value
    assert found_view.is_ephemeral is True
    assert found_view.interaction is ok_interaction
    assert found_view.message is None
    assert found_view.thumbnail is not None
    found_view.stop()

    # NOT_FOUND ClassicRank lookup still sends ephemeral CharacterRegisterConfirmView without thumbnail
    prepared_missing = MissingCharacterRegistration(character_name="Dark Knight")
    missing_lookup_interaction = _make_interaction(guild_id=111, actor_id=222)
    with (
        patch(
            "handlers.user_characters.slash.prepare_add_user_character",
            new=AsyncMock(return_value=prepared_missing),
        ),
        patch(
            "handlers.user_characters.slash.get_embed_color",
            new=AsyncMock(return_value=EmbedColor.GOLD.hex_value),
        ),
    ):
        await handle_slash_characters_add(
            interaction=missing_lookup_interaction,
            character_name="  Dark   Knight ",
        )

    missing_lookup_interaction.response.defer.assert_awaited_once_with(ephemeral=True)
    missing_kwargs = assert_allowed_mentions_none(missing_lookup_interaction.edit_original_response)
    missing_view = missing_kwargs["view"]
    assert isinstance(missing_view, CharacterRegisterConfirmView)
    assert isinstance(missing_view.prepared, MissingCharacterRegistration)
    assert missing_view.character_name == "Dark Knight"
    assert missing_view.is_ephemeral is True
    assert missing_view.interaction is missing_lookup_interaction
    assert missing_view.thumbnail is None
    assert missing_view.message is None
    missing_view.stop()

    # Edit failure stops the view and propagates
    send_fail_interaction = _make_interaction(guild_id=111, actor_id=222)
    send_fail_interaction.edit_original_response = AsyncMock(side_effect=RuntimeError("discord edit failed"))
    with (
        patch(
            "handlers.user_characters.slash.prepare_add_user_character",
            new=AsyncMock(return_value=prepared_missing),
        ),
        patch(
            "handlers.user_characters.slash.get_embed_color",
            new=AsyncMock(return_value=EmbedColor.BLURPLE.hex_value),
        ),
    ):
        try:
            await handle_slash_characters_add(interaction=send_fail_interaction, character_name="Dark Knight")
        except RuntimeError as exc:
            assert str(exc) == "discord edit failed"
        else:
            raise AssertionError("Expected RuntimeError from edit_original_response")
    failed_view = send_fail_interaction.edit_original_response.await_args.kwargs["view"]
    assert isinstance(failed_view, CharacterRegisterConfirmView)
    assert failed_view.is_finished() is True

    # Post-defer domain rejection edits ephemeral deferred response
    for domain_err in (
        UserCharactersError.already_exists(name="Dark Knight"),
        UserCharactersError.already_registered_by_other(name="Dark Knight"),
        UserCharactersError.capacity_reached(max_characters=10, current_count=10),
    ):
        dup_interaction = _make_interaction(guild_id=111)
        with (
            patch(
                "handlers.user_characters.slash.prepare_add_user_character",
                new=AsyncMock(side_effect=domain_err),
            ),
            patch("handlers.user_characters.slash.edit_ephemeral_deferred_error", new=AsyncMock()) as mock_err_edit,
        ):
            await handle_slash_characters_add(interaction=dup_interaction, character_name="Dark Knight")
        assert get_command_metric_outcome(target=dup_interaction) is MetricOutcome.REJECTED
        mock_err_edit.assert_awaited_once_with(
            interaction=dup_interaction,
            message=format_user_characters_error_message(error=domain_err),
        )

    # Post-defer DB error marks DB_ERROR and edits ephemeral deferred response with GENERIC_ERROR
    db_interaction = _make_interaction(guild_id=111)
    with (
        patch(
            "handlers.user_characters.slash.prepare_add_user_character",
            new=AsyncMock(side_effect=DatabaseUnavailableError("db down")),
        ),
        patch("handlers.user_characters.slash.edit_ephemeral_deferred_error", new=AsyncMock()) as mock_err_edit,
    ):
        await handle_slash_characters_add(interaction=db_interaction, character_name="Hero")
    assert get_command_metric_outcome(target=db_interaction) is MetricOutcome.DB_ERROR
    mock_err_edit.assert_awaited_once_with(interaction=db_interaction, message=GENERIC_ERROR)


async def test_handle_slash_characters_remove_cases():
    dm_interaction = _make_interaction(guild_id=None)
    await handle_slash_characters_remove(interaction=dm_interaction, character_name="Hero")
    dm_interaction.response.send_message.assert_awaited_once_with(GUILD_ONLY_ERROR, ephemeral=True)
    assert get_command_metric_outcome(target=dm_interaction) is MetricOutcome.REJECTED

    bad_interaction = _make_interaction(guild_id=111)
    await handle_slash_characters_remove(interaction=bad_interaction, character_name="x" * 26)
    bad_interaction.response.defer.assert_not_awaited()
    assert bad_interaction.response.send_message.await_args.kwargs["ephemeral"] is True
    assert get_command_metric_outcome(target=bad_interaction) is MetricOutcome.REJECTED

    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    result = RemoveUserCharacterResult(
        character=UserCharacter(id=1, user_id=222, name="Hero", normalized_name="hero", created_at=t0),
    )
    ok_interaction = _make_interaction(guild_id=111, actor_id=222)
    with patch(
        "handlers.user_characters.slash.remove_user_character",
        new=AsyncMock(return_value=result),
    ) as mock_remove:
        await handle_slash_characters_remove(interaction=ok_interaction, character_name="  Hero ")

    ok_interaction.response.defer.assert_awaited_once_with(ephemeral=True)
    assert mock_remove.await_args is not None
    assert mock_remove.await_args.kwargs["raw_name"] == "Hero"
    ok_interaction.followup.send.assert_not_awaited()
    kwargs = assert_allowed_mentions_none(ok_interaction.edit_original_response)
    assert kwargs["content"] == format_character_removed_message(result=result)

    missing_err = UserCharactersError.character_not_found(name="Ghost")
    missing_interaction = _make_interaction(guild_id=111)
    with (
        patch("handlers.user_characters.slash.remove_user_character", new=AsyncMock(side_effect=missing_err)),
        patch("handlers.user_characters.slash.edit_ephemeral_deferred_error", new=AsyncMock()) as mock_err_edit,
    ):
        await handle_slash_characters_remove(interaction=missing_interaction, character_name="Ghost")
    assert get_command_metric_outcome(target=missing_interaction) is MetricOutcome.REJECTED
    mock_err_edit.assert_awaited_once_with(
        interaction=missing_interaction,
        message=format_user_characters_error_message(error=missing_err),
    )

    err_interaction = _make_interaction(guild_id=111)
    with (
        patch("handlers.user_characters.slash.remove_user_character", new=AsyncMock(side_effect=RuntimeError("boom"))),
        patch("handlers.user_characters.slash.edit_ephemeral_deferred_error", new=AsyncMock()) as mock_err_edit,
    ):
        await handle_slash_characters_remove(interaction=err_interaction, character_name="Hero")
    assert get_command_metric_outcome(target=err_interaction) is MetricOutcome.ERROR
    mock_err_edit.assert_awaited_once_with(interaction=err_interaction, message=GENERIC_ERROR)


async def test_handle_slash_characters_list_cases():
    dm_interaction = _make_interaction(guild_id=None)
    await handle_slash_characters_list(interaction=dm_interaction)
    dm_interaction.response.send_message.assert_awaited_once_with(GUILD_ONLY_ERROR, ephemeral=True)
    assert get_command_metric_outcome(target=dm_interaction) is MetricOutcome.REJECTED

    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)

    # Omitting `user` lists all characters registered in the server via CharacterRosterView.
    server_snap = ServerCharactersSnapshot(
        server_id=111,
        entries=tuple(
            ServerCharacterEntry(
                user_id=222 + i,
                display_name=f"Player{i}",
                character=UserCharacter(
                    id=i + 1,
                    user_id=222 + i,
                    name=f"Char{i}",
                    normalized_name=f"char{i}",
                    created_at=t0,
                ),
                classicrank_character=ClassicRankCharacter(
                    world="windia",
                    name=f"Char{i}",
                    display_name=f"Char{i}",
                    level=180 - i,
                    fame=10,
                ),
            )
            for i in range(16)
        ),
    )
    server_interaction = _make_interaction(guild_id=111, actor_id=222)
    server_interaction.guild.name = "Windia Guild"
    sent_msg = MagicMock(spec=discord.Message)
    server_interaction.followup.send = AsyncMock(return_value=sent_msg)
    with (
        patch(
            "handlers.user_characters.slash.load_server_characters",
            new=AsyncMock(return_value=server_snap),
        ) as mock_server_load,
        patch(
            "handlers.user_characters.slash.get_embed_color",
            new=AsyncMock(return_value=EmbedColor.BLURPLE.hex_value),
        ) as mock_color,
    ):
        await handle_slash_characters_list(interaction=server_interaction)

    server_interaction.response.defer.assert_awaited_once_with()
    mock_server_load.assert_awaited_once()
    assert mock_server_load.await_args is not None
    assert isinstance(mock_server_load.await_args.kwargs["ctx"], GuildContext)
    assert mock_server_load.await_args.kwargs["ctx"].guild_id == 111
    mock_color.assert_awaited_once_with(guild_id=111)
    server_kwargs = assert_allowed_mentions_none(server_interaction.followup.send)
    assert server_kwargs["wait"] is True
    assert "embed" not in server_kwargs
    roster_view = server_kwargs["view"]
    assert isinstance(roster_view, ServerCharactersListView)
    assert isinstance(roster_view, CharacterRosterView)
    rows = [child for child in roster_view.container.children if isinstance(child, discord.ui.ActionRow)]
    assert len(rows) == 4
    assert list(rows[0].children) == [roster_view.role_select]
    assert list(rows[1].children) == [roster_view.job_select]
    assert list(rows[2].children) == [roster_view.character_select]
    assert list(rows[3].children) == [roster_view.prev_button, roster_view.next_button]
    assert roster_view.header_text == "## Windia Guild"
    assert roster_view.embed_color == EmbedColor.BLURPLE.hex_value
    assert roster_view.message is sent_msg
    assert roster_view.total_count == 16
    assert roster_view.total_pages == 2
    roster_view.stop()

    # Followup send failure stops the server roster view and propagates.
    send_fail_interaction = _make_interaction(guild_id=111, actor_id=222)
    send_fail_interaction.followup.send = AsyncMock(side_effect=RuntimeError("discord send failed"))
    with (
        patch("handlers.user_characters.slash.load_server_characters", new=AsyncMock(return_value=server_snap)),
        patch(
            "handlers.user_characters.slash.get_embed_color",
            new=AsyncMock(return_value=EmbedColor.BLURPLE.hex_value),
        ),
    ):
        try:
            await handle_slash_characters_list(interaction=send_fail_interaction)
        except RuntimeError as exc:
            assert str(exc) == "discord send failed"
        else:
            raise AssertionError("Expected RuntimeError from followup.send")
    assert send_fail_interaction.followup.send.await_args is not None
    failed_roster_view = send_fail_interaction.followup.send.await_args.kwargs["view"]
    assert isinstance(failed_roster_view, CharacterRosterView)
    assert failed_roster_view.is_finished() is True

    # Server characters DB error marks DB_ERROR and sends ephemeral followup error.
    server_err_interaction = _make_interaction(guild_id=111, actor_id=222)
    with (
        patch(
            "handlers.user_characters.slash.load_server_characters",
            new=AsyncMock(side_effect=DatabaseUnavailableError("db down")),
        ),
        patch("handlers.user_characters.slash.send_ephemeral_followup_error", new=AsyncMock()) as mock_err_followup,
    ):
        await handle_slash_characters_list(interaction=server_err_interaction)
    assert get_command_metric_outcome(target=server_err_interaction) is MetricOutcome.DB_ERROR
    mock_err_followup.assert_awaited_once_with(interaction=server_err_interaction, message=GENERIC_ERROR)

    # Explicitly passing `user=self` preserves the per-user embed with `is_self=True`.
    self_lookup = ClassicRankBatchLookupResult(
        results=(
            (
                "grouchi",
                ClassicRankLookupResult(
                    character=ClassicRankCharacter(
                        world="windia",
                        name="grouchi",
                        display_name="grouchi",
                        level=60,
                        job="Bandit",
                        fame=10,
                        profile_url="https://classicrank.com/user/windia/grouchi",
                    ),
                    fetched_at=t0,
                    source=ClassicRankLookupSource.API,
                ),
            ),
        ),
        missing_names=("Hero",),
    )
    self_snap = UserCharactersSnapshot(
        user_id=222,
        characters=(
            UserCharacter(id=1, user_id=222, name="grouchi", normalized_name="grouchi", created_at=t0),
            UserCharacter(id=2, user_id=222, name="Hero", normalized_name="hero", created_at=t0),
        ),
        classicrank_lookup=self_lookup,
    )
    self_interaction = _make_interaction(guild_id=111, actor_id=222)
    with (
        patch(
            "handlers.user_characters.slash.load_user_characters", new=AsyncMock(return_value=self_snap)
        ) as mock_load,
        patch(
            "handlers.user_characters.slash.get_embed_color",
            new=AsyncMock(return_value=EmbedColor.BLURPLE.hex_value),
        ) as mock_color,
    ):
        await handle_slash_characters_list(interaction=self_interaction, user=self_interaction.user)

    self_interaction.response.defer.assert_awaited_once_with()
    mock_load.assert_awaited_once()
    assert mock_load.await_args is not None
    assert mock_load.await_args.kwargs["user"] is self_interaction.user
    assert mock_load.await_args.kwargs["use_cache"] is True
    assert mock_load.await_args.kwargs["include_classicrank"] is True
    assert isinstance(mock_load.await_args.kwargs["ctx"], GuildContext)
    assert mock_load.await_args.kwargs["ctx"].guild_id == 111
    mock_color.assert_awaited_once_with(guild_id=111)
    kwargs = assert_allowed_mentions_none(self_interaction.followup.send)
    embed = kwargs["embed"]
    assert isinstance(embed, discord.Embed)
    assert embed.color is not None and embed.color.value == EmbedColor.BLURPLE.hex_value
    assert embed.author.name == "Alice's Characters"
    assert embed.description == (
        "**1.** [grouchi](https://classicrank.com/user/windia/grouchi) (Bandit Lv. 60)\n"
        "**2.** Hero\n\n"
        "-# Character info source: [ClassicRank](https://classicrank.com)"
    )
    assert embed.footer.text == "2/10 characters"

    other_member = MagicMock(spec=discord.Member)
    other_member.id = 333
    other_member.display_name = "Bob"
    other_member.display_avatar = MagicMock()
    other_member.display_avatar.url = "https://cdn.discordapp.com/avatars/333/xyz.png"
    other_snap = UserCharactersSnapshot(user_id=333, characters=())
    other_interaction = _make_interaction(guild_id=111, actor_id=222)
    with (
        patch(
            "handlers.user_characters.slash.load_user_characters",
            new=AsyncMock(return_value=other_snap),
        ) as mock_other_load,
        patch("handlers.user_characters.slash.get_embed_color", new=AsyncMock(return_value=EmbedColor.GOLD.hex_value)),
    ):
        await handle_slash_characters_list(interaction=other_interaction, user=other_member)

    mock_other_load.assert_awaited_once()
    assert mock_other_load.await_args is not None
    assert mock_other_load.await_args.kwargs["user"] is other_member
    assert mock_other_load.await_args.kwargs["use_cache"] is True
    assert mock_other_load.await_args.kwargs["include_classicrank"] is True
    assert isinstance(mock_other_load.await_args.kwargs["ctx"], GuildContext)
    assert mock_other_load.await_args.kwargs["ctx"].guild_id == 111
    other_embed = other_interaction.followup.send.await_args.kwargs["embed"]
    assert other_embed.author.name == "Bob's Characters"
    assert other_embed.description == "<@333> hasn't registered any characters yet."

    err_interaction = _make_interaction(guild_id=111, actor_id=222)
    with (
        patch(
            "handlers.user_characters.slash.load_user_characters",
            new=AsyncMock(side_effect=DatabaseUnavailableError("db down")),
        ),
        patch("handlers.user_characters.slash.send_ephemeral_followup_error", new=AsyncMock()) as mock_err_followup,
    ):
        await handle_slash_characters_list(interaction=err_interaction, user=other_member)
    assert get_command_metric_outcome(target=err_interaction) is MetricOutcome.DB_ERROR
    mock_err_followup.assert_awaited_once_with(interaction=err_interaction, message=GENERIC_ERROR)


async def test_handle_slash_characters_view_autocomplete_cases():
    dm_interaction = _make_interaction(guild_id=None, raw_guild_id=None)
    assert await handle_slash_characters_view_autocomplete(interaction=dm_interaction, current="as") == []

    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    valid_char = UserCharacter(id=1, user_id=222, name="Asianeu", normalized_name="asianeu", created_at=t0)
    spaced_char = UserCharacter(id=2, user_id=222, name="Dark Knight", normalized_name="dark knight", created_at=t0)
    guild_interaction = _make_interaction(guild_id=111)
    with patch(
        "handlers.user_characters.slash.search_user_character_candidates",
        new=AsyncMock(return_value=[valid_char, spaced_char]),
    ) as mock_search:
        choices = await handle_slash_characters_view_autocomplete(
            interaction=guild_interaction,
            current="a",
        )

    mock_search.assert_awaited_once_with(
        user=guild_interaction.user,
        query="a",
        use_cache=True,
    )
    assert [(c.name, c.value) for c in choices] == [("Asianeu", "Asianeu")]

    # Unregistered valid input echoes the normalized typed name when no registered choice matches
    for raw_query, expected_name in (
        ("Outsider", "Outsider"),
        ("  Outsider  ", "Outsider"),
    ):
        with patch(
            "handlers.user_characters.slash.search_user_character_candidates",
            new=AsyncMock(return_value=[]),
        ):
            fallback_choices = await handle_slash_characters_view_autocomplete(
                interaction=guild_interaction,
                current=raw_query,
            )
        assert [(c.name, c.value) for c in fallback_choices] == [(expected_name, expected_name)]

    # If only invalid registered names (such as spaced names) match query, valid typed input still echoes
    with patch(
        "handlers.user_characters.slash.search_user_character_candidates",
        new=AsyncMock(return_value=[spaced_char]),
    ):
        spaced_fallback = await handle_slash_characters_view_autocomplete(
            interaction=guild_interaction,
            current="Dark",
        )
    assert [(c.name, c.value) for c in spaced_fallback] == [("Dark", "Dark")]

    # Blank or invalid ClassicRank typed inputs return [] instead of suggesting invalid choices
    for invalid_query in ("", "   ", "Dark Knight", "foo/bar", "x" * 26):
        with patch(
            "handlers.user_characters.slash.search_user_character_candidates",
            new=AsyncMock(return_value=[]),
        ):
            invalid_choices = await handle_slash_characters_view_autocomplete(
                interaction=guild_interaction,
                current=invalid_query,
            )
        assert invalid_choices == []

    error_interaction = _make_interaction(guild_id=111)
    with patch(
        "handlers.user_characters.slash.search_user_character_candidates",
        new=AsyncMock(side_effect=DatabaseUnavailableError("db down")),
    ):
        err_choices = await handle_slash_characters_view_autocomplete(
            interaction=error_interaction,
            current="as",
        )
    assert err_choices == []
    assert get_command_metric_outcome(target=error_interaction) is MetricOutcome.DB_ERROR


async def test_handle_slash_characters_view_cases(caplog):
    dm_interaction = _make_interaction(guild_id=None)
    await handle_slash_characters_view(interaction=dm_interaction, character_name="Asianeu")
    dm_interaction.response.send_message.assert_awaited_once_with(GUILD_ONLY_ERROR, ephemeral=True)
    assert get_command_metric_outcome(target=dm_interaction) is MetricOutcome.REJECTED

    # Pre-defer INVALID_NAME rejects ephemerally without calling defer
    bad_interaction = _make_interaction(guild_id=111)
    await handle_slash_characters_view(interaction=bad_interaction, character_name="Dark Knight")
    bad_interaction.response.defer.assert_not_awaited()
    bad_interaction.response.send_message.assert_awaited_once()
    assert bad_interaction.response.send_message.await_args.kwargs["ephemeral"] is True
    assert_allowed_mentions_none(bad_interaction.response.send_message)
    assert get_command_metric_outcome(target=bad_interaction) is MetricOutcome.REJECTED

    # Success for fresh and stale fallback results
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    for source, expected_footer in (
        (ClassicRankLookupSource.API, f"-# Source: [ClassicRank]({CLASSICRANK_SITE_URL}) (2026-12-09 12:00 UTC)"),
        (
            ClassicRankLookupSource.STALE_FALLBACK,
            f"-# Source: [ClassicRank]({CLASSICRANK_SITE_URL}) (2026-12-09 12:00 UTC)",
        ),
    ):
        lookup_res = ClassicRankLookupResult(
            character=ClassicRankCharacter(
                world="windia",
                name="Asianeu",
                display_name="Asianeu",
                level=94,
                job="Hunter",
                fame=220,
                photo_url="https://classicrank.com/api/avatar/windia/Asianeu",
                profile_url="https://classicrank.com/user/windia/Asianeu",
            ),
            fetched_at=t0,
            source=source,
        )
        ok_interaction = _make_interaction(guild_id=111, actor_id=222)
        with (
            patch(
                "handlers.user_characters.slash.lookup_classicrank_character",
                new=AsyncMock(return_value=lookup_res),
            ) as mock_lookup,
            patch(
                "handlers.user_characters.slash.get_embed_color",
                new=AsyncMock(return_value=EmbedColor.BLURPLE.hex_value),
            ) as mock_color,
        ):
            await handle_slash_characters_view(interaction=ok_interaction, character_name="  Asianeu ")

        ok_interaction.response.defer.assert_awaited_once_with()
        mock_lookup.assert_awaited_once_with(name="Asianeu")
        mock_color.assert_awaited_once_with(guild_id=111)
        kwargs = assert_allowed_mentions_none(ok_interaction.followup.send)
        assert "embed" not in kwargs
        view = kwargs["view"]
        assert isinstance(view, CharacterView)
        assert view.result is lookup_res
        assert view.embed_color == EmbedColor.BLURPLE.hex_value
        assert view.thumbnail is not None
        assert view.thumbnail.media.url == "https://classicrank.com/api/avatar/windia/Asianeu"
        footer_display = view.container.children[-1]
        assert isinstance(footer_display, discord.ui.TextDisplay)
        assert footer_display.content == expected_footer
        assert "ephemeral" not in kwargs

    # Post-defer NOT_FOUND sets REJECTED
    not_found_err = ClassicRankError.not_found(name="MissingChar", world="windia")
    not_found_interaction = _make_interaction(guild_id=111)
    with (
        patch("handlers.user_characters.slash.lookup_classicrank_character", new=AsyncMock(side_effect=not_found_err)),
        patch("handlers.user_characters.slash.send_ephemeral_followup_error", new=AsyncMock()) as mock_err_followup,
    ):
        await handle_slash_characters_view(interaction=not_found_interaction, character_name="MissingChar")
    assert get_command_metric_outcome(target=not_found_interaction) is MetricOutcome.REJECTED
    mock_err_followup.assert_awaited_once_with(
        interaction=not_found_interaction,
        message=format_classicrank_error_message(error=not_found_err),
    )

    # Post-defer non-auth API errors set ERROR and log warning
    for api_err in (
        ClassicRankError.rate_limited(retry_after_seconds=12.0),
        ClassicRankError.upstream_unavailable(status_code=503, reason="outage"),
        ClassicRankError.invalid_response(reason="bad_json"),
    ):
        caplog.clear()
        api_interaction = _make_interaction(guild_id=111)
        with (
            patch("handlers.user_characters.slash.lookup_classicrank_character", new=AsyncMock(side_effect=api_err)),
            patch("handlers.user_characters.slash.send_ephemeral_followup_error", new=AsyncMock()) as mock_err_followup,
            caplog.at_level("WARNING", logger="handlers.user_characters.common"),
        ):
            await handle_slash_characters_view(interaction=api_interaction, character_name="Asianeu")
        assert get_command_metric_outcome(target=api_interaction) is MetricOutcome.ERROR
        assert any(api_err.code.value in rec.message for rec in caplog.records)
        mock_err_followup.assert_awaited_once_with(
            interaction=api_interaction,
            message=format_classicrank_error_message(error=api_err),
        )

    # AUTH_FAILED sets ERROR without emitting duplicate warning from handler
    caplog.clear()
    auth_err = ClassicRankError.auth_failed(status_code=401, reason="invalid_key")
    auth_interaction = _make_interaction(guild_id=111)
    with (
        patch("handlers.user_characters.slash.lookup_classicrank_character", new=AsyncMock(side_effect=auth_err)),
        patch("handlers.user_characters.slash.send_ephemeral_followup_error", new=AsyncMock()) as mock_err_followup,
        caplog.at_level("WARNING", logger="handlers.user_characters.common"),
    ):
        await handle_slash_characters_view(interaction=auth_interaction, character_name="Asianeu")
    assert get_command_metric_outcome(target=auth_interaction) is MetricOutcome.ERROR
    assert caplog.records == []
    mock_err_followup.assert_awaited_once_with(
        interaction=auth_interaction,
        message=format_classicrank_error_message(error=auth_err),
    )

    # Unexpected exception sets ERROR/DB_ERROR and sends GENERIC_ERROR
    boom_interaction = _make_interaction(guild_id=111)
    with (
        patch(
            "handlers.user_characters.slash.lookup_classicrank_character",
            new=AsyncMock(side_effect=RuntimeError("boom")),
        ),
        patch("handlers.user_characters.slash.send_ephemeral_followup_error", new=AsyncMock()) as mock_err_followup,
    ):
        await handle_slash_characters_view(interaction=boom_interaction, character_name="Asianeu")
    assert get_command_metric_outcome(target=boom_interaction) is MetricOutcome.ERROR
    mock_err_followup.assert_awaited_once_with(interaction=boom_interaction, message=GENERIC_ERROR)


def _make_target(*, user_id: int = 555, bot: bool = False) -> MagicMock:
    target = MagicMock(spec=discord.Member)
    target.id = user_id
    target.bot = bot
    target.system = False
    return target


async def test_handle_slash_characters_admin_target_add_and_remove():
    target = _make_target()
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)

    # admin add targets the member and passes target_user to the ephemeral confirm view
    prepared = MissingCharacterRegistration(character_name="Unscanned")
    interaction = _make_interaction(guild_id=111, actor_id=222)
    with (
        patch(
            "handlers.user_characters.slash.prepare_add_user_character",
            new=AsyncMock(return_value=prepared),
        ) as mock_prepare,
        patch(
            "handlers.user_characters.slash.get_embed_color",
            new=AsyncMock(return_value=EmbedColor.BLURPLE.hex_value),
        ),
    ):
        await handle_slash_characters_add(interaction=interaction, character_name="Unscanned", user=target)
    interaction.response.defer.assert_awaited_once_with(ephemeral=True)
    assert mock_prepare.await_args is not None
    assert mock_prepare.await_args.kwargs["user"] is target
    assert mock_prepare.await_args.kwargs["actor"] is interaction.user
    assert mock_prepare.await_args.kwargs["raw_name"] == "Unscanned"
    view = interaction.edit_original_response.await_args.kwargs["view"]
    assert isinstance(view, CharacterRegisterConfirmView)
    assert view.is_ephemeral is True
    assert view.interaction is interaction
    assert view.target_user is target
    assert view.author_id == 222
    view.stop()

    # admin remove targets the member and edits the ephemeral response with the target-aware message
    removed = RemoveUserCharacterResult(
        character=UserCharacter(id=1, user_id=555, name="Hero", normalized_name="hero", created_at=t0),
    )
    interaction = _make_interaction(guild_id=111, actor_id=222)
    with patch(
        "handlers.user_characters.slash.remove_user_character",
        new=AsyncMock(return_value=removed),
    ) as mock_remove:
        await handle_slash_characters_remove(interaction=interaction, character_name="Hero", user=target)
    interaction.response.defer.assert_awaited_once_with(ephemeral=True)
    assert mock_remove.await_args is not None
    assert mock_remove.await_args.kwargs["user"] is target
    assert mock_remove.await_args.kwargs["actor"] is interaction.user
    kwargs = assert_allowed_mentions_none(interaction.edit_original_response)
    assert kwargs["content"] == format_character_removed_message(result=removed, target_user_id=555)

    # domain rejection on admin remove names the target ephemerally via edit_ephemeral_deferred_error
    interaction = _make_interaction(guild_id=111, actor_id=222)
    with (
        patch(
            "handlers.user_characters.slash.remove_user_character",
            new=AsyncMock(side_effect=UserCharactersError.character_not_found(name="Ghost")),
        ),
        patch("handlers.user_characters.slash.edit_ephemeral_deferred_error", new=AsyncMock()) as mock_err,
    ):
        await handle_slash_characters_remove(interaction=interaction, character_name="Ghost", user=target)
    assert get_command_metric_outcome(target=interaction) is MetricOutcome.REJECTED
    assert mock_err.await_args is not None
    assert "<@555>" in mock_err.await_args.kwargs["message"]


async def test_handle_slash_characters_admin_target_rejections_and_self():
    from utils.constants import ADMIN_PERMISSION_ERROR

    target = _make_target()

    for handler, service_name in (
        (handle_slash_characters_add, "prepare_add_user_character"),
        (handle_slash_characters_remove, "remove_user_character"),
    ):
        # non-admin (including bot, non-Member, or bad-name inputs) defers ephemerally and gets ADMIN_PERMISSION_ERROR
        plain_user = MagicMock(spec=discord.User)
        plain_user.id = 778
        for passed_target, raw_name in (
            (target, "Hero"),
            (_make_target(user_id=556, bot=True), "Hero"),
            (plain_user, "Hero"),
            (target, "   "),
            (target, "x" * 200),
        ):
            interaction = _make_interaction(guild_id=111, actor_id=222)
            with (
                patch(
                    f"handlers.user_characters.slash.{service_name}",
                    new=AsyncMock(side_effect=AdminPermissionError()),
                ) as mock_service,
                patch("handlers.user_characters.slash.edit_ephemeral_deferred_error", new=AsyncMock()) as mock_err,
            ):
                await handler(interaction=interaction, character_name=raw_name, user=passed_target)
            interaction.response.defer.assert_awaited_once_with(ephemeral=True)
            mock_service.assert_awaited_once()
            mock_err.assert_awaited_once_with(interaction=interaction, message=ADMIN_PERMISSION_ERROR)
            assert get_command_metric_outcome(target=interaction) is MetricOutcome.REJECTED

        # UserCharactersError rejections (MEMBER_NOT_FOUND, BOT_TARGET) edit ephemeral deferred response
        for err, expected_msg in (
            (UserCharactersError.member_not_found(user_id=777, action="admin"), "Could not find server member <@777>."),
            (UserCharactersError.bot_target(user_id=556, action="admin"), "Bots cannot have registered characters."),
        ):
            interaction = _make_interaction(guild_id=111, actor_id=222)
            with (
                patch(
                    f"handlers.user_characters.slash.{service_name}",
                    new=AsyncMock(side_effect=err),
                ),
                patch("handlers.user_characters.slash.edit_ephemeral_deferred_error", new=AsyncMock()) as mock_err,
            ):
                await handler(interaction=interaction, character_name="Hero", user=target)
            mock_err.assert_awaited_once_with(interaction=interaction, message=expected_msg)
            assert get_command_metric_outcome(target=interaction) is MetricOutcome.REJECTED

        # DatabaseUnavailableError marks DB_ERROR and edits ephemeral deferred response with GENERIC_ERROR
        interaction = _make_interaction(guild_id=111, actor_id=222)
        with (
            patch(
                f"handlers.user_characters.slash.{service_name}",
                new=AsyncMock(side_effect=DatabaseUnavailableError("db down")),
            ),
            patch("handlers.user_characters.slash.edit_ephemeral_deferred_error", new=AsyncMock()) as mock_err,
        ):
            await handler(interaction=interaction, character_name="Hero", user=target)
        assert get_command_metric_outcome(target=interaction) is MetricOutcome.DB_ERROR
        mock_err.assert_awaited_once_with(interaction=interaction, message=GENERIC_ERROR)

    # self passed as user: validates pre-defer on bad name, and passes target_user=None
    bad_self = _make_interaction(guild_id=111, actor_id=222)
    await handle_slash_characters_add(interaction=bad_self, character_name="   ", user=bad_self.user)
    bad_self.response.defer.assert_not_awaited()
    assert bad_self.response.send_message.await_args.kwargs["ephemeral"] is True

    interaction = _make_interaction(guild_id=111, actor_id=222)
    removed = RemoveUserCharacterResult(
        character=UserCharacter(
            id=1,
            user_id=222,
            name="Hero",
            normalized_name="hero",
            created_at=datetime(2026, 12, 9, tzinfo=UTC),
        ),
    )
    with patch(
        "handlers.user_characters.slash.remove_user_character",
        new=AsyncMock(return_value=removed),
    ) as mock_remove:
        await handle_slash_characters_remove(interaction=interaction, character_name="Hero", user=interaction.user)
    assert mock_remove.await_args is not None
    assert mock_remove.await_args.kwargs["user"] is interaction.user
    assert mock_remove.await_args.kwargs["actor"] is interaction.user
    assert interaction.edit_original_response.await_args.kwargs["content"] == format_character_removed_message(
        result=removed
    )


async def test_handle_slash_characters_remove_autocomplete_uses_namespace_user():
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    hero = UserCharacter(id=1, user_id=555, name="Hero", normalized_name="hero", created_at=t0)

    for raw_user, expected in (
        (_make_target(user_id=555), 555),
        (555, 555),
        ("555", 555),
    ):
        interaction = _make_interaction(guild_id=111, actor_id=222)
        interaction.namespace = MagicMock()
        interaction.namespace.user = raw_user
        with patch(
            "handlers.user_characters.slash.search_user_character_candidates",
            new=AsyncMock(return_value=[hero]),
        ) as mock_search:
            choices = await handle_slash_characters_remove_autocomplete(interaction=interaction, current="he")
        assert mock_search.await_args is not None
        assert mock_search.await_args.kwargs["user"] == expected
        assert mock_search.await_args.kwargs["actor"] is interaction.user
        assert isinstance(mock_search.await_args.kwargs["ctx"], GuildContext)
        assert mock_search.await_args.kwargs["ctx"].guild_id == 111
        assert mock_search.await_args.kwargs["query"] == "he"
        assert mock_search.await_args.kwargs["use_cache"] is True
        assert [c.value for c in choices] == ["Hero"]

    # Namespace user equal to caller falls back to the caller
    interaction = _make_interaction(guild_id=111, actor_id=222)
    interaction.namespace = MagicMock()
    interaction.namespace.user = _make_target(user_id=222)
    with patch(
        "handlers.user_characters.slash.search_user_character_candidates",
        new=AsyncMock(return_value=[]),
    ) as mock_search:
        await handle_slash_characters_remove_autocomplete(interaction=interaction, current="")
    assert mock_search.await_args is not None
    assert mock_search.await_args.kwargs["user"] is interaction.user
    assert mock_search.await_args.kwargs["actor"] is interaction.user

    # Non-admins get no suggestions for other members and no error outcome is recorded

    interaction = _make_interaction(guild_id=111, actor_id=222)
    interaction.namespace = MagicMock()
    interaction.namespace.user = _make_target(user_id=555)
    with patch(
        "handlers.user_characters.slash.search_user_character_candidates",
        new=AsyncMock(side_effect=AdminPermissionError()),
    ):
        denied = await handle_slash_characters_remove_autocomplete(interaction=interaction, current="he")
    assert denied == []
    assert get_command_metric_outcome(target=interaction) is not MetricOutcome.ERROR


async def test_character_autocomplete_timeout_returns_empty_marks_db_error_and_warns(
    caplog: pytest.LogCaptureFixture,
):
    for handler, expected_msg in (
        (handle_slash_characters_remove_autocomplete, "Timed out loading character autocomplete candidates"),
        (handle_slash_characters_view_autocomplete, "Timed out loading character view autocomplete candidates"),
    ):
        caplog.clear()
        timeout_ix = _make_interaction(guild_id=111)
        with (
            caplog.at_level(logging.WARNING, logger="handlers.user_characters.slash"),
            patch(
                "handlers.user_characters.slash.search_user_character_candidates",
                new=AsyncMock(side_effect=TimeoutError("cold start")),
            ),
        ):
            choices = await handler(interaction=timeout_ix, current="he")
        assert choices == []
        assert get_command_metric_outcome(target=timeout_ix) is MetricOutcome.DB_ERROR
        assert any(
            rec.levelno == logging.WARNING and rec.exc_info is None and expected_msg in rec.message
            for rec in caplog.records
        )
        assert not any(rec.levelno >= logging.ERROR for rec in caplog.records)

        caplog.clear()
        slow_ix = _make_interaction(guild_id=111)
        blocker = asyncio.Event()

        async def slow_search(*, _event: asyncio.Event = blocker, **_kwargs: object) -> list[UserCharacter]:
            await _event.wait()
            return []

        with (
            caplog.at_level(logging.WARNING, logger="handlers.user_characters.slash"),
            patch("handlers.common.AUTOCOMPLETE_LOOKUP_TIMEOUT_SECONDS", 0.01),
            patch("handlers.user_characters.slash.search_user_character_candidates", new=slow_search),
        ):
            slow_choices = await handler(interaction=slow_ix, current="he")
        assert slow_choices == []
        assert get_command_metric_outcome(target=slow_ix) is MetricOutcome.DB_ERROR
        assert any(
            rec.levelno == logging.WARNING and rec.exc_info is None and expected_msg in rec.message
            for rec in caplog.records
        )


async def test_handle_slash_characters_noreg_cases():
    dm_interaction = _make_interaction(guild_id=None)
    await handle_slash_characters_noreg(interaction=dm_interaction)
    dm_interaction.response.send_message.assert_awaited_once_with(GUILD_ONLY_ERROR, ephemeral=True)
    assert get_command_metric_outcome(target=dm_interaction) is MetricOutcome.REJECTED

    role = MagicMock(spec=discord.Role)
    role.id = 500
    snap = UnregisteredServerMembersSnapshot(
        server_id=111,
        entries=tuple(UnregisteredServerMemberEntry(user_id=100 + i, display_name=f"Member{i}") for i in range(26)),
        role_id=500,
        eligible_member_count=30,
    )

    # Default ephemeral reply edits the deferred ephemeral response without pinging.
    eph_interaction = _make_interaction(guild_id=111, actor_id=222)
    with (
        patch(
            "handlers.user_characters.slash.load_unregistered_server_members",
            new=AsyncMock(return_value=snap),
        ) as mock_load,
        patch(
            "handlers.user_characters.slash.get_embed_color",
            new=AsyncMock(return_value=EmbedColor.BLURPLE.hex_value),
        ) as mock_color,
    ):
        await handle_slash_characters_noreg(interaction=eph_interaction, role=role)

    eph_interaction.response.defer.assert_awaited_once_with(ephemeral=True)
    assert mock_load.await_args is not None
    assert isinstance(mock_load.await_args.kwargs["ctx"], GuildContext)
    assert mock_load.await_args.kwargs["ctx"].guild_id == 111
    assert mock_load.await_args.kwargs["actor"] is eph_interaction.user
    assert mock_load.await_args.kwargs["role"] is role
    mock_color.assert_awaited_once_with(guild_id=111)
    eph_interaction.followup.send.assert_not_awaited()
    eph_kwargs = assert_allowed_mentions_none(eph_interaction.edit_original_response)
    eph_view = eph_kwargs["view"]
    assert isinstance(eph_view, UnregisteredMembersListView)
    assert eph_view.is_ephemeral is True
    assert eph_view.interaction is eph_interaction
    assert eph_view.message is None
    assert eph_view.total_count == 26
    assert eph_view.total_pages == 2
    assert eph_view.embed_color == EmbedColor.BLURPLE.hex_value
    eph_view.stop()

    # Public reply posts a non-pinging followup message with wait=True and captures view.message.
    pub_interaction = _make_interaction(guild_id=111, actor_id=222)
    sent_msg = MagicMock(spec=discord.Message)
    pub_interaction.followup.send = AsyncMock(return_value=sent_msg)
    with (
        patch(
            "handlers.user_characters.slash.load_unregistered_server_members",
            new=AsyncMock(return_value=snap),
        ),
        patch(
            "handlers.user_characters.slash.get_embed_color",
            new=AsyncMock(return_value=EmbedColor.GOLD.hex_value),
        ),
    ):
        await handle_slash_characters_noreg(interaction=pub_interaction, role=role, public=True)

    pub_interaction.response.defer.assert_awaited_once_with(ephemeral=False)
    pub_interaction.edit_original_response.assert_not_awaited()
    pub_kwargs = assert_allowed_mentions_none(pub_interaction.followup.send)
    assert pub_kwargs["wait"] is True
    pub_view = pub_kwargs["view"]
    assert isinstance(pub_view, UnregisteredMembersListView)
    assert pub_view.is_ephemeral is False
    assert pub_view.interaction is None
    assert pub_view.message is sent_msg
    assert pub_view.embed_color == EmbedColor.GOLD.hex_value
    pub_view.stop()

    # AdminPermissionError and DB/unexpected errors route to the right deferred error behavior for both modes.
    for is_public in (False, True):
        denied_ix = _make_interaction(guild_id=111, actor_id=222)
        with patch(
            "handlers.user_characters.slash.load_unregistered_server_members",
            new=AsyncMock(side_effect=AdminPermissionError()),
        ):
            await handle_slash_characters_noreg(interaction=denied_ix, role=role, public=is_public)
        assert get_command_metric_outcome(target=denied_ix) is MetricOutcome.REJECTED
        if is_public:
            denied_ix.delete_original_response.assert_awaited_once_with()
            denied_ix.followup.send.assert_awaited_once_with(ADMIN_PERMISSION_ERROR, ephemeral=True)
        else:
            denied_kwargs = assert_allowed_mentions_none(denied_ix.edit_original_response)
            assert denied_kwargs["content"] == ADMIN_PERMISSION_ERROR

        db_ix = _make_interaction(guild_id=111, actor_id=222)
        with patch(
            "handlers.user_characters.slash.load_unregistered_server_members",
            new=AsyncMock(side_effect=DatabaseUnavailableError("db down")),
        ):
            await handle_slash_characters_noreg(interaction=db_ix, role=role, public=is_public)
        assert get_command_metric_outcome(target=db_ix) is MetricOutcome.DB_ERROR
        if is_public:
            db_ix.delete_original_response.assert_awaited_once_with()
            db_ix.followup.send.assert_awaited_once_with(GENERIC_ERROR, ephemeral=True)
        else:
            db_kwargs = assert_allowed_mentions_none(db_ix.edit_original_response)
            assert db_kwargs["content"] == GENERIC_ERROR

    # Edit failure on ephemeral response and send failure on public response stop the view and propagate.
    eph_fail = _make_interaction(guild_id=111, actor_id=222)
    eph_fail.edit_original_response = AsyncMock(side_effect=RuntimeError("edit failed"))
    with (
        patch("handlers.user_characters.slash.load_unregistered_server_members", new=AsyncMock(return_value=snap)),
        patch(
            "handlers.user_characters.slash.get_embed_color",
            new=AsyncMock(return_value=EmbedColor.BLURPLE.hex_value),
        ),
        pytest.raises(RuntimeError, match="edit failed"),
    ):
        await handle_slash_characters_noreg(interaction=eph_fail)
    assert eph_fail.edit_original_response.await_args.kwargs["view"].is_finished() is True

    pub_fail = _make_interaction(guild_id=111, actor_id=222)
    pub_fail.followup.send = AsyncMock(side_effect=RuntimeError("send failed"))
    with (
        patch("handlers.user_characters.slash.load_unregistered_server_members", new=AsyncMock(return_value=snap)),
        patch(
            "handlers.user_characters.slash.get_embed_color",
            new=AsyncMock(return_value=EmbedColor.BLURPLE.hex_value),
        ),
        pytest.raises(RuntimeError, match="send failed"),
    ):
        await handle_slash_characters_noreg(interaction=pub_fail, public=True)
    assert pub_fail.followup.send.await_args is not None
    assert pub_fail.followup.send.await_args.kwargs["view"].is_finished() is True


async def test_handle_slash_characters_who_cases() -> None:
    # DM rejected before deferring.
    dm_ix = _make_interaction(guild_id=None)
    await handle_slash_characters_who(interaction=dm_ix, character_name="Hero")
    dm_ix.response.defer.assert_not_awaited()
    assert dm_ix.response.send_message.await_args.args == (GUILD_ONLY_ERROR,)
    assert dm_ix.response.send_message.await_args.kwargs["ephemeral"] is True
    assert get_command_metric_outcome(target=dm_ix) is MetricOutcome.REJECTED

    # Empty or overlong name fails ephemerally before deferring without waking the DB.
    for bad_name, expected_action in (
        ("   ", "who"),
        ("a" * 26, "who"),
    ):
        bad_ix = _make_interaction(guild_id=111, actor_id=222)
        with patch("handlers.user_characters.slash.lookup_server_character_owner", new=AsyncMock()) as mock_lookup:
            await handle_slash_characters_who(interaction=bad_ix, character_name=bad_name)
        mock_lookup.assert_not_awaited()
        bad_ix.response.defer.assert_not_awaited()
        assert bad_ix.response.send_message.await_args.kwargs["ephemeral"] is True
        assert get_command_metric_outcome(target=bad_ix) is MetricOutcome.REJECTED
        expected_err = (
            UserCharactersError.name_missing(action=expected_action)
            if not bad_name.strip()
            else UserCharactersError.name_too_long(name=bad_name, action=expected_action)
        )
        assert bad_ix.response.send_message.await_args.args == (
            format_user_characters_error_message(error=expected_err),
        )

    # Pre-deferred public=True invalid name deletes the public placeholder and sends an ephemeral followup.
    pre_deferred_ix = _make_interaction(guild_id=111, actor_id=222)
    pre_deferred_ix.response.is_done = MagicMock(return_value=True)
    set_interaction_deferred_mode(interaction=pre_deferred_ix, mode=DeferredNoticeMode.PUBLIC_THINKING)
    with patch("handlers.user_characters.slash.lookup_server_character_owner", new=AsyncMock()) as mock_lookup:
        await handle_slash_characters_who(interaction=pre_deferred_ix, character_name="   ", public=True)
    mock_lookup.assert_not_awaited()
    pre_deferred_ix.response.defer.assert_not_awaited()
    pre_deferred_ix.delete_original_response.assert_awaited_once_with()
    pre_deferred_ix.followup.send.assert_awaited_once_with(
        format_user_characters_error_message(error=UserCharactersError.name_missing(action="who")),
        ephemeral=True,
    )
    assert get_command_metric_outcome(target=pre_deferred_ix) is MetricOutcome.REJECTED

    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    found = CharacterOwnerLookupResult(
        character=UserCharacter(id=1, user_id=333, name="Grouchi", normalized_name="grouchi", created_at=t0),
        user_id=333,
        display_name="Alice",
    )

    # Default ephemeral success edits original deferred response with non-pinging masked link.
    eph_ix = _make_interaction(guild_id=111, actor_id=222)
    with patch(
        "handlers.user_characters.slash.lookup_server_character_owner",
        new=AsyncMock(return_value=found),
    ) as mock_lookup:
        await handle_slash_characters_who(interaction=eph_ix, character_name="grouchi")
    eph_ix.response.defer.assert_awaited_once_with(ephemeral=True)
    assert mock_lookup.await_args is not None
    assert mock_lookup.await_args.kwargs["raw_name"] == "grouchi"
    eph_kwargs = assert_allowed_mentions_none(eph_ix.edit_original_response)
    assert eph_kwargs["content"] == "Grouchi is [Alice](<https://discord.com/users/333>)"
    eph_ix.followup.send.assert_not_awaited()

    # public=True success sends public followup with non-pinging masked link.
    pub_ix = _make_interaction(guild_id=111, actor_id=222)
    with patch(
        "handlers.user_characters.slash.lookup_server_character_owner",
        new=AsyncMock(return_value=found),
    ):
        await handle_slash_characters_who(interaction=pub_ix, character_name="grouchi", public=True)
    pub_ix.response.defer.assert_awaited_once_with(ephemeral=False)
    pub_ix.edit_original_response.assert_not_awaited()
    pub_kwargs = assert_allowed_mentions_none(pub_ix.followup.send)
    assert pub_ix.followup.send.await_args.args == ("Grouchi is [Alice](<https://discord.com/users/333>)",)
    assert "allowed_mentions" in pub_kwargs

    # Slash command does not strip a leading "is" token.
    slash_is_ix = _make_interaction(guild_id=111, actor_id=222)
    with patch(
        "handlers.user_characters.slash.lookup_server_character_owner",
        new=AsyncMock(return_value=found),
    ) as mock_slash_is_lookup:
        await handle_slash_characters_who(interaction=slash_is_ix, character_name="is Hero")
    assert mock_slash_is_lookup.await_args is not None
    assert mock_slash_is_lookup.await_args.kwargs["raw_name"] == "is Hero"

    # CHARACTER_NOT_REGISTERED and unexpected errors route properly for both ephemeral and public modes.
    for is_public in (False, True):
        miss_ix = _make_interaction(guild_id=111, actor_id=222)
        with patch(
            "handlers.user_characters.slash.lookup_server_character_owner",
            new=AsyncMock(side_effect=UserCharactersError.character_not_registered()),
        ):
            await handle_slash_characters_who(interaction=miss_ix, character_name="Ghost", public=is_public)
        assert get_command_metric_outcome(target=miss_ix) is MetricOutcome.REJECTED
        if is_public:
            miss_ix.delete_original_response.assert_awaited_once_with()
            miss_ix.followup.send.assert_awaited_once_with("That character is not registered.", ephemeral=True)
        else:
            miss_kwargs = assert_allowed_mentions_none(miss_ix.edit_original_response)
            assert miss_kwargs["content"] == "That character is not registered."

        err_ix = _make_interaction(guild_id=111, actor_id=222)
        with patch(
            "handlers.user_characters.slash.lookup_server_character_owner",
            new=AsyncMock(side_effect=DatabaseUnavailableError("db down")),
        ):
            await handle_slash_characters_who(interaction=err_ix, character_name="Hero", public=is_public)
        assert get_command_metric_outcome(target=err_ix) is MetricOutcome.DB_ERROR
        if is_public:
            err_ix.delete_original_response.assert_awaited_once_with()
            err_ix.followup.send.assert_awaited_once_with(GENERIC_ERROR, ephemeral=True)
        else:
            err_kwargs = assert_allowed_mentions_none(err_ix.edit_original_response)
            assert err_kwargs["content"] == GENERIC_ERROR
